package cn.shiying.workshop.engine

import android.os.SystemClock
import cn.shiying.workshop.Diagnostic
import cn.shiying.workshop.WorkshopException
import cn.shiying.workshop.redactDiagnostic
import cn.shiying.workshop.utf8Tail
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.withContext
import org.json.JSONObject
import java.io.BufferedWriter
import java.io.File
import java.io.InputStream
import java.net.URI
import java.util.concurrent.ArrayBlockingQueue
import java.util.concurrent.TimeUnit
import kotlin.concurrent.thread

class WorkerProcess(private val runtimeInstaller: RuntimeInstaller, private val proxies: ProxyResolver) {
    data class Event(val type: String, val payload: JSONObject)
    data class Result(val state: String, val result: JSONObject)

    class Control {
        @Volatile var action: String? = null
            private set
        fun pause() { if (action == null) action = "pause" }
        fun cancel() { action = "cancel" }
    }

    suspend fun run(jobId: String, attempt: Int, request: JSONObject, control: Control = Control(),
        onEvent: (Event) -> Unit = {}): Result {
        return withContext(Dispatchers.IO) {
            val operation = request.getString("operation")
            var stage = "ipc"
            val runtime = runtimeInstaller.runtime()
            if (operation in setOf("convert_local", "download_and_convert")) {
                val missing = listOf(runtime.ffmpeg, runtime.ffprobe).filterNot { it.canExecute() }
                if (missing.isNotEmpty()) {
                    val names = missing.joinToString { it.name }
                    throw WorkshopException("安装包里的转格式工具不完整，请安装完整版本。", "ENGINE",
                        Diagnostic(stage, "RuntimeUnavailable", "$names 无法执行。",
                            trace = listOf("检查 APK 内置的原生媒体工具")))
                }
            }
            val worker = File(runtime.root, "shared/engine/worker.py")
            val process = try {
                runtime.python(worker.path).start()
            } catch (e: java.io.IOException) {
                throw WorkshopException("手机没能启动解析工具，请重新安装应用后再试。", "ENGINE",
                    Diagnostic.fromFailure(stage, e, "启动 Python Worker"), e)
            }
            val lines = ArrayBlockingQueue<String>(128)
            val stdout = thread(isDaemon = true, name = "shiying-worker-stdout") {
                runCatching {
                    process.inputStream.bufferedReader(Charsets.UTF_8).useLines { stream ->
                        stream.forEach { lines.put(it) }
                    }
                }
            }
            val tail = StderrTail(request)
            val stderr = thread(isDaemon = true, name = "shiying-worker-stderr") {
                runCatching { tail.read(process.errorStream) }
            }
            val stdin = process.outputStream.bufferedWriter(Charsets.UTF_8)
            var activity = SystemClock.elapsedRealtime()
            var stopAt = Long.MAX_VALUE
            var ready = false
            var result: Result? = null
            var stopped = false
            fun stopWorker() {
                if (stopped) return
                stopped = true
                runCatching {
                    // Closing stdin lets the worker join its thread and release its tools.
                    stdin.close()
                    if (!process.waitFor(500, TimeUnit.MILLISECONDS)) {
                        process.destroy()
                        if (!process.waitFor(500, TimeUnit.MILLISECONDS)) {
                            process.destroyForcibly()
                            process.waitFor(300, TimeUnit.MILLISECONDS)
                        }
                    }
                }.onFailure { process.destroyForcibly() }
                stdout.interrupt()
                runCatching { stderr.join(300) }
                runCatching { process.inputStream.close() }
                runCatching { process.errorStream.close() }
                stderr.interrupt()
            }
            try {
                while (result == null) {
                    coroutineContext.ensureActive()
                    val now = SystemClock.elapsedRealtime()
                    val stop = control.action
                    if (stop != null && stopAt == Long.MAX_VALUE) {
                        if (!ready) break
                        send(stdin, stop, jobId, attempt)
                        stopAt = now + 2500
                    }
                    if (now >= stopAt) break
                    val limit = if (!ready) 20000 else if (operation == "probe_url") 90000 else 180000
                    if (now - activity > limit) throw WorkshopException("这一步等太久了，请检查网络后重试。", "TIMEOUT")
                    val line = lines.poll(150, TimeUnit.MILLISECONDS)
                    if (line == null) {
                        if (!process.isAlive && !stdout.isAlive && lines.isEmpty()) {
                            val exit = process.exitValue()
                            throw WorkshopException("解析工具提前退出了，请重试。", "ENGINE",
                                Diagnostic(stage, "WorkerExit", "Python Worker exit $exit",
                                    trace = listOf("子进程退出码：$exit")))
                        }
                        continue
                    }
                    if (line.length > 16 * 1024 * 1024) throw WorkshopException("解析结果太大了。")
                    val event = JSONObject(line)
                    val kind = event.getString("type")
                    val body = event.getJSONObject("payload")
                    if (!ready) {
                        if (kind != "ready" || body.optString("version") != "v1") {
                            throw WorkshopException("解析工具的版本和应用对不上，请重新安装。")
                        }
                        send(stdin, "start", jobId, attempt, JSONObject(request.toString())
                            .put("ffmpeg", runtime.ffmpeg.path).put("ffprobe", runtime.ffprobe.path))
                        ready = true
                        stage = when (operation) {
                            "probe_url", "download_and_convert" -> "extract"
                            "convert_local", "probe_file" -> "probe"
                            "download_file" -> "download"
                            "test_connection" -> "connection"
                            else -> "ipc"
                        }
                        activity = now
                        continue
                    }
                    if (event.optString("jobId") != jobId || event.optInt("attempt") != attempt) continue
                    activity = now
                    when (kind) {
                        "routeRequest" -> send(stdin, "routeResult", jobId, attempt,
                            JSONObject().put("route", proxies.route(body.getString("url")) ?: JSONObject.NULL),
                            event.getString("requestId"))
                        "metadata", "progress", "checkpoint" -> {
                            stage = body.optString("stage").ifBlank { stage }
                            onEvent(Event(kind, body))
                        }
                        "error" -> {
                            onEvent(Event(kind, body))
                            throw WorkshopException(body.optString("message", "处理失败，请重试。"),
                                body.optString("code", "ENGINE"),
                                body.optJSONObject("debug")?.let { Diagnostic.fromJson(it) }
                                    ?: Diagnostic(body.optString("stage").ifBlank { stage }, "WorkerError",
                                        redactDiagnostic(body.optString("message")), trace = listOf("Worker 报告处理失败")))
                        }
                        "done" -> result = Result(body.getString("state"), body.optJSONObject("result") ?: JSONObject())
                    }
                }
                val stop = control.action
                when {
                    stop == "cancel" -> Result("cancelled", JSONObject())
                    stop == "pause" -> Result("paused", JSONObject())
                    else -> checkNotNull(result)
                }
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                stopWorker()
                val original = (e as? WorkshopException)?.diagnostic
                    ?: Diagnostic.fromFailure(stage, e, "读取 Worker 事件")
                val trace = original.trace.ifEmpty { listOf("Worker 阶段：" + original.stage) }
                val captured = tail.text
                val diagnostic = original.copy(
                    stage = original.stage.ifBlank { stage },
                    trace = if (captured.isBlank()) trace else trace + listOf("子进程 stderr", captured)
                )
                throw WorkshopException(if (e is WorkshopException) e.message.orEmpty() else "解析工具运行失败，请重试。",
                    (e as? WorkshopException)?.code ?: "ENGINE", diagnostic, e)
            } finally {
                stopWorker()
            }
        }
    }

    private class StderrTail(request: JSONObject) {
        private val secrets = buildSet {
            val cookie = request.optString("cookieText")
            cookie.lineSequence().filter { it.count { c -> c == '\t' } >= 6 }
                .forEach { add(it.substringAfterLast('\t')) }
            val proxy = request.optJSONObject("proxy")?.optString("url").orEmpty()
            runCatching { URI(proxy) }.getOrNull()?.let { uri ->
                for (userinfo in listOfNotNull(uri.userInfo, uri.rawUserInfo)) {
                    add(userinfo)
                    userinfo.split(':', limit = 2).forEach { add(it) }
                }
            }
        }

        @Volatile var text = ""
            private set

        fun read(input: InputStream) = input.reader(Charsets.UTF_8).buffered().use { reader ->
            val buffer = CharArray(2048)
            val line = StringBuilder()
            var clipped = false
            fun flush() {
                val safe = if (clipped) "[过长的 stderr 行已隐藏]" else redactDiagnostic(line.toString(), secrets)
                if (safe.isNotBlank()) text = utf8Tail((text + "\n" + safe).trimStart(), 2048)
                line.setLength(0)
                clipped = false
            }
            while (true) {
                val count = reader.read(buffer)
                if (count < 0) break
                for (index in 0 until count) {
                    val ch = buffer[index]
                    if (ch == '\n') flush()
                    else if (line.length < 8192) line.append(ch)
                    else clipped = true
                }
            }
            if (line.isNotEmpty() || clipped) flush()
        }
    }

    private fun send(out: BufferedWriter, type: String, job: String, attempt: Int,
        payload: JSONObject = JSONObject(), requestId: String? = null) {
        val message = JSONObject().put("type", type).put("jobId", job).put("attempt", attempt).put("payload", payload)
        if (requestId != null) message.put("requestId", requestId)
        out.write(message.toString())
        out.newLine()
        out.flush()
    }
}
