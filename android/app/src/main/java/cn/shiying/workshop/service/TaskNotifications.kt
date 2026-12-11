package cn.shiying.workshop.service

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import cn.shiying.workshop.BuildConfig
import cn.shiying.workshop.MainActivity
import cn.shiying.workshop.R
import cn.shiying.workshop.data.LocalJob
import cn.shiying.workshop.number
import cn.shiying.workshop.stateLabel
import cn.shiying.workshop.ui.formatBytes

class TaskNotifications(private val context: Context) {
    private val channel = "shiying.media.tasks"
    private val manager = context.getSystemService(NotificationManager::class.java)

    fun setup() {
        manager.createNotificationChannel(NotificationChannel(channel, "下载和转格式", NotificationManager.IMPORTANCE_LOW)
            .apply { description = "显示当前进度，可以暂停或取消正在处理的任务。" })
    }

    fun notification(job: LocalJob? = null): Notification {
        val launch = PendingIntent.getActivity(context, 0, Intent(context, MainActivity::class.java)
            .setAction(SHOW_QUEUE)
            .addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)
        val phase = job?.let {
            val details = it.details
            listOfNotNull(stateLabel(it.stage.ifBlank { it.state }),
                details.number("bytesPerSecond")?.let { speed -> formatBytes(speed) + "/秒" },
                details.number("threads")?.let { threads -> "$threads 线程" }).joinToString(" · ")
        } ?: "正在准备任务"
        val brand = context.getString(R.string.app_name)
        return Notification.Builder(context, channel).setSmallIcon(R.drawable.ic_zhicun_status)
            .setContentTitle(job?.let { "$brand · ${it.title}" } ?: brand)
            .setContentText(phase).setContentIntent(launch).setOnlyAlertOnce(true).setOngoing(true).apply {
                if (job != null) {
                    val percent = job.details.number("percent")?.coerceIn(0, 99)?.toInt()
                    setProgress(100, percent ?: 0, percent == null)
                    addAction(button("暂停", "pause", job.id, 1))
                    addAction(button("取消", "cancel", job.id, 2))
                }
            }.build()
    }

    fun show(job: LocalJob) { manager.notify(ID, notification(job)) }

    private fun button(title: String, action: String, jobId: String, code: Int): Notification.Action {
        val intent = Intent(context, MediaTaskService::class.java).setAction(action).putExtra("jobId", jobId)
        val pending = PendingIntent.getService(context, code, intent,
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)
        return Notification.Action.Builder(android.graphics.drawable.Icon.createWithResource(context, R.drawable.ic_task),
            title, pending).build()
    }

    companion object {
        const val ID = 1201
        internal const val SHOW_QUEUE = BuildConfig.APPLICATION_ID + ".SHOW_QUEUE"
    }
}
