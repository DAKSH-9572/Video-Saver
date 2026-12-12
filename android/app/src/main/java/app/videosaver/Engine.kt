package app.videosaver

import android.content.ContentValues
import android.content.Context
import android.content.Intent
import android.media.MediaScannerConnection
import android.net.Uri
import android.os.Build
import android.os.Environment
import android.provider.MediaStore
import android.util.Log
import android.webkit.JavascriptInterface
import android.webkit.MimeTypeMap
import android.widget.Toast
import androidx.core.content.FileProvider
import com.yausername.ffmpeg.FFmpeg
import com.yausername.youtubedl_android.YoutubeDL
import com.yausername.youtubedl_android.YoutubeDLRequest
import org.json.JSONObject
import java.io.File
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.CountDownLatch
import java.util.concurrent.Executors

/** What the page can call (window.VSNative). Answers go back through window.__vs. */
class Engine(private val activity: MainActivity) {
    private val app: Context = activity.applicationContext
    private val pool = Executors.newCachedThreadPool()
    private val ready = CountDownLatch(1)
    private val cancelled = ConcurrentHashMap.newKeySet<String>()
    @Volatile private var initError: String? = null

    init {
        pool.execute {
            try {
                YoutubeDL.getInstance().init(app)
                FFmpeg.getInstance().init(app)
                // The bundled yt-dlp ages quickly, so refresh it once a day. Offline is fine: keep the old one.
                val prefs = app.getSharedPreferences("engine", Context.MODE_PRIVATE)
                if (System.currentTimeMillis() - prefs.getLong("updated", 0) > 86_400_000L) runCatching {
                    YoutubeDL.getInstance().updateYoutubeDL(app, YoutubeDL.UpdateChannel._STABLE)
                    prefs.edit().putLong("updated", System.currentTimeMillis()).apply()
                }.onFailure { Log.w(TAG, "engine update failed", it) }
                Log.i(TAG, "engine ready, yt-dlp ${version()}")
            } catch (e: Throwable) {
                initError = "The download engine could not start: ${e.message}"
            } finally {
                ready.countDown()
            }
        }
    }

    private fun reply(id: String, fill: JSONObject.() -> Unit) =
        activity.send(JSONObject().put("id", id).apply(fill))

    private fun task(id: String, work: () -> Any) = pool.execute {
        try {
            ready.await()
            initError?.let { error(it) }
            val data = work()
            reply(id) { put("data", data) }
        } catch (e: Throwable) {
            Log.w(TAG, e.message?.take(3000) ?: e.toString())
            reply(id) { put("error", clean(e.message)) }
        }
    }

    private fun clean(raw: String?): String {
        val lines = (raw ?: "").lines().map { it.trim() }.filter { it.isNotEmpty() && !it.startsWith("WARNING") }
        val line = lines.lastOrNull { it.startsWith("ERROR") } ?: lines.lastOrNull() ?: "Something went wrong."
        return line.removePrefix("ERROR:").trim().take(400)
    }

    @JavascriptInterface
    fun info(id: String, arg: String) = task(id) {
        val a = JSONObject(arg)
        val req = YoutubeDLRequest(a.getString("url"))
            .addOption("--dump-single-json")
        if (a.optBoolean("flat")) req.addOption("--flat-playlist").addOption("--playlist-end", 300)
        else req.addOption("--no-playlist")
        val res = YoutubeDL.getInstance().execute(req, id)
        if (res.err.isNotBlank()) Log.i(TAG, res.err.take(2000))
        JSONObject(res.out)
    }

    @JavascriptInterface
    fun download(id: String, arg: String) = task(id) {
        val a = JSONObject(arg)
        val dir = File(app.cacheDir, "dl/$id").apply { mkdirs() }
        DownloadService.begin(app)
        try {
            val req = YoutubeDLRequest(a.getString("url"))
                .addOption("--no-playlist").addOption("--no-warnings").addOption("--no-mtime")
                .addOption("--concurrent-fragments", 4)
                .addOption("-f", a.getString("format"))
                .addOption("-o", "${dir.absolutePath}/%(title).100B${a.optString("suffix")}.%(ext)s")
            a.optString("merge").takeIf { it.isNotEmpty() }?.let { req.addOption("--merge-output-format", it) }
            if (a.optBoolean("mp3")) req.addOption("-x").addOption("--audio-format", "mp3").addOption("--audio-quality", "0")
            if (id in cancelled) error("Cancelled")
            YoutubeDL.getInstance().execute(req, id) { percent, eta, line ->
                val processing = line.startsWith("[Merger]") || line.startsWith("[ExtractAudio]")
                reply(id) {
                    put("event", "progress").put("percent", percent.toDouble()).put("eta", eta).put("processing", processing)
                    SPEED.find(line)?.let { put("speed", it.groupValues[1]) }
                }
            }
            if (id in cancelled) error("Cancelled")
            val file = dir.listFiles()?.filter { it.isFile && it.extension !in setOf("part", "ytdl", "temp") }?.maxByOrNull { it.length() }
                ?: error("No file was created.")
            JSONObject().put("bytes", file.length()).put("uri", publish(file).toString())
        } finally {
            cancelled.remove(id)
            dir.deleteRecursively()
            DownloadService.end(app)
        }
    }

    /** Move the finished file to Downloads/VideoSaver, where Files and Gallery can see it. */
    private fun publish(file: File): Uri {
        val mime = mimeOf(file.name)
        if (Build.VERSION.SDK_INT >= 29) {
            val cr = app.contentResolver
            val values = ContentValues().apply {
                put(MediaStore.MediaColumns.DISPLAY_NAME, file.name)
                put(MediaStore.MediaColumns.MIME_TYPE, mime)
                put(MediaStore.MediaColumns.RELATIVE_PATH, Environment.DIRECTORY_DOWNLOADS + "/VideoSaver")
                put(MediaStore.MediaColumns.IS_PENDING, 1)
            }
            val uri = cr.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values) ?: error("Can't write to Downloads.")
            try {
                (cr.openOutputStream(uri) ?: error("Can't write to Downloads.")).use { out -> file.inputStream().use { it.copyTo(out, 1 shl 18) } }
                cr.update(uri, ContentValues().apply { put(MediaStore.MediaColumns.IS_PENDING, 0) }, null, null)
            } catch (e: Throwable) {
                cr.delete(uri, null, null)
                throw e
            }
            return uri
        }
        @Suppress("DEPRECATION")
        val folder = File(Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DOWNLOADS), "VideoSaver").apply { mkdirs() }
        var dest = File(folder, file.name)
        var n = 2
        while (dest.exists()) dest = File(folder, "${file.nameWithoutExtension} (${n++}).${file.extension}")
        file.copyTo(dest)
        MediaScannerConnection.scanFile(app, arrayOf(dest.absolutePath), arrayOf(mime), null)
        return FileProvider.getUriForFile(app, "app.videosaver.files", dest)
    }

    private fun mimeOf(name: String) = when (val ext = name.substringAfterLast('.', "").lowercase()) {
        "m4a" -> "audio/mp4"
        "mp3" -> "audio/mpeg"
        else -> MimeTypeMap.getSingleton().getMimeTypeFromExtension(ext) ?: "video/*"
    }

    @JavascriptInterface
    fun cancel(id: String) {
        cancelled.add(id)
        YoutubeDL.getInstance().destroyProcessById(id)
    }

    @JavascriptInterface
    fun play(uri: String) = activity.runOnUiThread {
        val u = Uri.parse(uri)
        val view = Intent(Intent.ACTION_VIEW).setDataAndType(u, app.contentResolver.getType(u) ?: "video/*")
            .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
        runCatching { activity.startActivity(Intent.createChooser(view, "Open with")) }
            .onFailure { Toast.makeText(app, "No app can open this file", Toast.LENGTH_SHORT).show() }
    }

    @JavascriptInterface
    fun remove(uri: String) { runCatching { app.contentResolver.delete(Uri.parse(uri), null, null) } }

    @JavascriptInterface
    fun version(): String = runCatching { YoutubeDL.getInstance().versionName(app) ?: YoutubeDL.getInstance().version(app) }.getOrNull() ?: ""

    @JavascriptInterface
    fun update(id: String, @Suppress("UNUSED_PARAMETER") arg: String) = task(id) {
        val status = YoutubeDL.getInstance().updateYoutubeDL(app, YoutubeDL.UpdateChannel._STABLE)
        JSONObject().put("message", if (status == YoutubeDL.UpdateStatus.DONE) "Engine updated" else "Already up to date")
    }

    private companion object {
        const val TAG = "VideoSaver"
        val SPEED = Regex("""at\s+([\d.]+\w+/s)""")
    }
}
