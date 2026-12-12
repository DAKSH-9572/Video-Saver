package app.videosaver

import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.Handler
import android.os.Looper
import androidx.core.app.NotificationCompat
import androidx.core.app.ServiceCompat
import androidx.core.content.ContextCompat
import java.util.concurrent.atomic.AtomicInteger

/** Keeps downloads alive while the app is in the background. */
class DownloadService : Service() {
    override fun onBind(intent: Intent?) = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (Build.VERSION.SDK_INT >= 26) getSystemService(NotificationManager::class.java)
            .createNotificationChannel(NotificationChannel("downloads", "Downloads", NotificationManager.IMPORTANCE_LOW))
        val note = NotificationCompat.Builder(this, "downloads")
            .setSmallIcon(android.R.drawable.stat_sys_download)
            .setContentTitle("Saving your video").setOngoing(true).build()
        ServiceCompat.startForeground(this, 1, note,
            if (Build.VERSION.SDK_INT >= 29) ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC else 0)
        if (active.get() == 0) stopSelf()
        return START_NOT_STICKY
    }

    override fun onTimeout(startId: Int, fgsType: Int) = stopSelf()

    companion object {
        private val active = AtomicInteger()

        fun begin(c: Context) {
            active.incrementAndGet()
            // Android may refuse this when the app is already in the background; the download still runs.
            runCatching { ContextCompat.startForegroundService(c, Intent(c, DownloadService::class.java)) }
        }

        fun end(c: Context) {
            active.decrementAndGet()
            // Stopping before the service has shown its notification would crash the app, so wait a moment.
            Handler(Looper.getMainLooper()).postDelayed({
                if (active.get() == 0) c.stopService(Intent(c, DownloadService::class.java))
            }, 2000)
        }
    }
}
