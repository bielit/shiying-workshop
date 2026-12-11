package cn.shiying.workshop.torrent

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.IBinder
import androidx.core.app.NotificationCompat
import androidx.core.content.ContextCompat
import cn.shiying.workshop.BuildConfig
import cn.shiying.workshop.MainActivity
import cn.shiying.workshop.R
import cn.shiying.workshop.WorkshopApp
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.flow.combine
import kotlinx.coroutines.launch
import java.util.Locale

class TorrentService : Service() {
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)
    private val coordinator get() = (application as WorkshopApp).torrents
    private val notifications get() = getSystemService(NotificationManager::class.java)
    private var foreground = false
    @Volatile private var finished = false

    override fun onCreate() {
        super.onCreate()
        notifications.createNotificationChannel(NotificationChannel(CHANNEL, "磁力下载与做种", NotificationManager.IMPORTANCE_LOW))
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (!foreground) {
            try {
                startForeground(NOTIFICATION, notification(coordinator.serviceTaskCount.value, emptyMap()),
                    ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC)
                foreground = true
            } catch (_: IllegalStateException) {
                coordinator.serviceEnded(this, timeout = false)
                finishIdle()
                return START_NOT_STICKY
            } catch (_: SecurityException) {
                coordinator.serviceEnded(this, timeout = false)
                finishIdle()
                return START_NOT_STICKY
            }
            scope.launch {
                coordinator.serviceReady(this@TorrentService)
                combine(coordinator.serviceTaskCount, coordinator.liveStats, ::notification).collect {
                    if (!finished && coordinator.serviceTaskCount.value > 0) notifications.notify(NOTIFICATION, it)
                }
            }
        }
        if (intent?.action == PAUSE) scope.launch { coordinator.pauseAll() }
        return START_NOT_STICKY
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onTimeout(startId: Int, fgsType: Int) {
        coordinator.serviceEnded(this, timeout = true)
        // A native checkpoint runs off the main thread. Release the system service before its deadline.
        finishIdle()
    }

    override fun onDestroy() {
        if (!finished) coordinator.serviceEnded(this, timeout = false)
        scope.cancel()
        super.onDestroy()
    }

    internal fun finishIdle() {
        if (finished) return
        finished = true
        ContextCompat.getMainExecutor(this).execute {
            stopForeground(STOP_FOREGROUND_REMOVE)
            stopSelf()
        }
    }

    private fun notification(count: Int, stats: Map<String, TorrentLiveStats>): Notification {
        val open = PendingIntent.getActivity(this, NOTIFICATION, Intent(this, MainActivity::class.java)
            .setAction(SHOW_QUEUE).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)
        val pause = PendingIntent.getService(this, NOTIFICATION + 1, Intent(this, TorrentService::class.java).setAction(PAUSE),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)
        val down = speed(stats.values.sumOf { it.downloadRate.toLong() })
        val up = speed(stats.values.sumOf { it.uploadRate.toLong() })
        return NotificationCompat.Builder(this, CHANNEL)
            .setSmallIcon(R.drawable.ic_zhicun_status)
            .setContentTitle("${getString(R.string.app_name)} · 磁力任务 $count 项")
            .setContentText("下载 $down · 做种 $up")
            .setContentIntent(open)
            .addAction(android.R.drawable.ic_media_pause, "暂停磁力任务", pause)
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .setForegroundServiceBehavior(NotificationCompat.FOREGROUND_SERVICE_IMMEDIATE)
            .build()
    }

    private fun speed(bytes: Long): String = String.format(Locale.CHINA, "%.1f 千字节/秒", bytes / 1000.0)

    companion object {
        internal const val SHOW_QUEUE = BuildConfig.APPLICATION_ID + ".SHOW_TORRENT_QUEUE"
        private const val CHANNEL = "workshop_torrents"
        private const val NOTIFICATION = 4802
        private const val PAUSE = BuildConfig.APPLICATION_ID + ".PAUSE_TORRENTS"

        internal fun launch(context: Context) =
            ContextCompat.startForegroundService(context, Intent(context, TorrentService::class.java))
    }
}
