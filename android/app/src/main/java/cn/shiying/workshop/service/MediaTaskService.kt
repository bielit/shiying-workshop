package cn.shiying.workshop.service

import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.IBinder
import androidx.core.content.ContextCompat
import cn.shiying.workshop.Diagnostic
import cn.shiying.workshop.DownloadDestination
import cn.shiying.workshop.downloadThreads
import cn.shiying.workshop.downloadRetries
import cn.shiying.workshop.WorkshopApp
import cn.shiying.workshop.WorkshopException
import cn.shiying.workshop.data.LocalJob
import cn.shiying.workshop.data.MediaPublisher
import cn.shiying.workshop.lan.RemoteAsset
import cn.shiying.workshop.number
import cn.shiying.workshop.text
import cn.shiying.workshop.engine.WorkerProcess
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import okhttp3.Call
import org.json.JSONObject
import java.io.File

class MediaTaskService : Service() {
    private val app get() = application as WorkshopApp
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)
    private lateinit var notices: TaskNotifications
    private var queue: Job? = null
    @Volatile private var active: Active? = null
    private var startId = 0
    private var foreground = false
    private var type = 0
    @Volatile private var timingOut = false

    private class Active(val job: LocalJob, val control: WorkerProcess.Control = WorkerProcess.Control()) {
        @Volatile var call: Call? = null
        fun stop(action: String) {
            if (action == "cancel") control.cancel() else control.pause()
            call?.cancel()
        }
        fun check() {
            if (control.action != null) throw WorkshopException("任务已停止。")
        }
    }

    override fun onCreate() {
        super.onCreate()
        notices = TaskNotifications(this)
        notices.setup()
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, id: Int): Int {
        startId = id
        if (timingOut) {
            stopSelf(id)
            return START_NOT_STICKY
        }
        val action = intent?.action
        val jobId = intent?.getStringExtra("jobId")
        if (action in setOf("pause", "cancel") && jobId != null) {
            if (!foreground) { stopSelf(id); return START_NOT_STICKY }
            val command = checkNotNull(action)
            active?.takeIf { it.job.id == jobId }?.stop(command)
            scope.launch(Dispatchers.IO) { app.repo.action(jobId, command) }
            return START_NOT_STICKY
        }
        if (!foreground) {
            val first = app.repo.jobs.value.lastOrNull { it.state == "queued" }
            val initialStage = if (first?.kind == "local") "convert" else "download"
            if (!foreground(initialStage, null)) {
                stopSelf(id)
                return START_NOT_STICKY
            }
        }
        if (queue?.isActive != true) {
            queue = scope.launch {
                try {
                    app.ready.await()
                    while (!timingOut) {
                        val next = withContext(Dispatchers.IO) { app.repo.claim() } ?: break
                        val running = Active(next)
                        active = running
                        try {
                            app.engineGate.withLock { execute(running) }
                        } finally {
                            active = null
                        }
                    }
                } finally {
                    stopForeground(STOP_FOREGROUND_REMOVE)
                    foreground = false
                    stopSelfResult(startId)
                }
            }
        }
        return START_NOT_STICKY
    }

    private suspend fun execute(active: Active) {
        val job = active.job
        val initial = when (job.kind) { "local" -> "probe"; "transfer", "file" -> "download"; else -> "extract" }
        var currentStage = initial
        var outcome = "failed"
        var message: String? = null
        var code: String? = null
        var diagnostic: Diagnostic? = null
        try {
            if (!foreground(if (job.kind == "local") "convert" else initial, job)) {
                active.stop("pause")
                message = "系统给后台处理的时间用完了，请打开应用后再继续。"
                return
            }
            withContext(Dispatchers.IO) {
                val current = app.repo.findJob(job.id)?.state
                if (current == "pausing") active.stop("pause")
                if (current == "cancelling") active.stop("cancel")
                active.check()
                val owner = job.options.text("owner") ?: job.id
                val existing = app.repo.asset(owner)
                if (existing != null && !existing.pending && existing.sha256.isNotEmpty()) {
                    val intact = runCatching {
                        contentResolver.openInputStream(android.net.Uri.parse(existing.uri))?.use {
                            MediaPublisher.checksum(it, active::check) == (existing.size to existing.sha256)
                        } == true
                    }.getOrDefault(false)
                    active.check()
                    if (intact) {
                        outcome = "completed"
                        return@withContext
                    }
                }
                report(active, JSONObject().put("stage", initial))
                val media: Output = if (job.kind == "transfer") transfer(active)
                    else process(active) { currentStage = it }
                active.check()
                currentStage = "publish"
                report(active, JSONObject().put("stage", "publish").put("percent", 99).put("mime", media.mime),
                    checkpoint = true)
                val destination = job.options.optJSONObject("fileDestination")?.let(DownloadDestination::fromJson)
                app.publisher.publish(owner, media.file, media.name, media.mime, media.size, media.sha,
                    media.duration, app.repo.settings.value["destination"] == "downloads", active::check,
                    destination, if (job.kind == "file") app.secrets.get("url-" + job.id) else null)
                outcome = "completed"
                // The verified output is now available at its public destination.
                media.file.delete()
            }
        } catch (e: CancellationException) {
            active.stop("pause")
            throw e
        } catch (e: Exception) {
            message = app.failure(e, if (job.kind == "transfer")
                "传输中断了，请确认电脑在线，再重试。" else "处理没完成，请检查网络、手机空间或文件格式，再重试。")
            code = (e as? WorkshopException)?.code ?: "ENGINE"
            diagnostic = (e as? WorkshopException)?.diagnostic
                ?: Diagnostic.fromFailure(currentStage, e, "本地任务阶段：$currentStage")
        } finally {
            withContext(NonCancellable + Dispatchers.IO) {
                val action = active.control.action
                val state = if (outcome == "completed") outcome else when (action) {
                    "pause" -> "paused"; "cancel" -> "cancelled"; else -> outcome
                }
                val reason = when {
                    timingOut -> "系统暂停了后台处理，打开应用后可以继续。"
                    state == "paused" -> if (foreground) "已保留处理进度。" else message
                    else -> message
                }
                app.repo.finish(job, state, reason, code, diagnostic)
                if (state == "completed" && job.kind == "local") {
                    app.publisher.discardInput(job.options.text("input"))
                }
            }
        }
    }

    private data class Output(val file: File, val name: String, val mime: String, val size: Long,
        val sha: String, val duration: Long?)

    private suspend fun process(active: Active, stage: (String) -> Unit): Output {
        val job = active.job
        val root = app.workDir.canonicalFile
        val local = job.kind == "local"
        val direct = job.kind == "file"
        if (local && job.options.text("input")?.let { File(it).isFile } != true) {
            throw WorkshopException("转换用的临时副本已清理，请重新选择原文件。")
        }
        val request = if (local) JSONObject().put("operation", "convert_local")
        else app.networkPayload(if (direct) "download_file" else "download_and_convert",
            app.secrets.get("url-" + job.id) ?: throw WorkshopException("原链接找不到了，请重新解析。"))
        job.options.keys().forEach { key ->
            if (key !in setOf("fileDestination", "audioOnly") && (!local || key != "filename")) request.put(key, job.options.get(key))
        }
        if (!local && !direct) {
            val settings = app.repo.settings.value
            request.put("threads", downloadThreads(settings)).put("retries", downloadRetries(settings))
        }
        request.put("workDir", root.path)
        val result = app.worker.run(job.id, job.attempt, request, active.control) { event ->
            if (event.type == "progress" || event.type == "checkpoint") {
                event.payload.text("stage")?.let(stage)
                report(active, event.payload, event.type == "checkpoint")
            }
        }
        active.check()
        stage(if (direct) "download" else "convert")
        if (result.state != "completed") throw WorkshopException("处理提前结束了。")
        val data = result.result
        val final = File(data.getString("path")).canonicalFile
        if (!final.path.startsWith(File(root, job.id).canonicalPath + File.separator)) {
            throw WorkshopException("结果文件不在这项任务的目录里。")
        }
        val name = if (direct) data.getString("filename") else
            (if (local && job.options.has("filename")) job.title.substringBeforeLast('.', job.title) else job.title) + "." + final.extension
        val mime = if (direct) data.getString("mime") else MediaPublisher.mime(final.extension, job.options.optBoolean("audioOnly"))
        return Output(final, name, mime,
            data.getLong("sizeBytes"), data.getString("sha256"), data.number("durationMs"))
    }

    private fun transfer(active: Active): Output {
        val opts = active.job.options
        val session = app.pairSession()?.takeIf { it.deviceId == opts.optString("deviceId") }
            ?: throw WorkshopException("请连接这件成品所属的电脑。")
        val asset = RemoteAsset.read(opts.getJSONObject("asset"))
        val file = app.transfers.download(session, asset, active::check, { call ->
            active.call = call
            if (active.control.action != null) call?.cancel()
        }) { done, total ->
            report(active, JSONObject().put("stage", "download").put("receivedBytes", done)
                .put("totalBytes", total).put("percent", (done.toDouble() / total * 100).toInt().coerceAtMost(99)))
        }
        return Output(file, asset.name, asset.mime, asset.size, asset.sha256, asset.duration)
    }

    private fun report(active: Active, patch: JSONObject, checkpoint: Boolean = false) {
        val job = active.job
        app.repo.progress(job, patch, checkpoint)
        val latest = app.repo.jobs.value.firstOrNull { it.id == job.id } ?: return
        scope.launch {
            if (this@MediaTaskService.active === active && !timingOut && foreground) {
                val stage = if (job.kind == "local") "convert" else latest.stage
                if (!foreground(stage, latest)) active.stop("pause")
            }
        }
    }

    private fun foreground(stage: String, job: LocalJob?): Boolean {
        val desired = if (stage == "convert" && Build.VERSION.SDK_INT >= 35)
            ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PROCESSING else ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC
        return try {
            if (!foreground || desired != type) {
                startForeground(TaskNotifications.ID, notices.notification(job), desired)
                type = desired
                foreground = true
            } else if (job != null) notices.show(job)
            true
        } catch (_: RuntimeException) {
            false
        }
    }

    override fun onTimeout(startId: Int, fgsType: Int) {
        timingOut = true
        val running = active
        running?.stop("pause")
        scope.launch {
            if (running != null) withContext(Dispatchers.IO) { app.repo.action(running.job.id, "pause") }
        }
        scope.launch {
            delay(2500)
            stopForeground(STOP_FOREGROUND_REMOVE)
            foreground = false
            stopSelf()
        }
    }

    override fun onDestroy() {
        active?.stop("pause")
        scope.cancel()
        super.onDestroy()
    }

    companion object {
        fun start(context: Context) {
            ContextCompat.startForegroundService(context, Intent(context, MediaTaskService::class.java))
        }

        fun stop(context: Context, action: String, id: String) {
            context.startService(Intent(context, MediaTaskService::class.java).setAction(action).putExtra("jobId", id))
        }
    }
}
