package app.videosaver

import android.Manifest
import android.annotation.SuppressLint
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebView
import android.webkit.WebViewClient
import androidx.activity.addCallback
import androidx.appcompat.app.AppCompatActivity
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat
import androidx.webkit.WebViewAssetLoader
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL

class MainActivity : AppCompatActivity() {
    private lateinit var web: WebView
    private var pageReady = false
    private var shared: String? = null

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        if (Build.VERSION.SDK_INT <= 28) requestPermissions(arrayOf(Manifest.permission.WRITE_EXTERNAL_STORAGE), 1)

        val loader = WebViewAssetLoader.Builder().addPathHandler("/static/", WebViewAssetLoader.AssetsPathHandler(this).let { assets ->
            WebViewAssetLoader.PathHandler { path -> assets.handle("static/$path") }
        }).build()

        web = WebView(this)
        web.settings.javaScriptEnabled = true
        web.settings.domStorageEnabled = true
        web.webViewClient = object : WebViewClient() {
            override fun shouldInterceptRequest(view: WebView, request: WebResourceRequest): WebResourceResponse? {
                val url = request.url
                if (url.host != HOST) return null
                return if (url.path == "/api/thumbproxy") thumbnail(url.getQueryParameter("u")) else loader.shouldInterceptRequest(url)
            }

            // Only our own page may run inside the app, because it can reach the download engine.
            override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
                if (request.url.host == HOST) return false
                runCatching { startActivity(Intent(Intent.ACTION_VIEW, request.url)) }
                return true
            }

            override fun onPageFinished(view: WebView, url: String) {
                pageReady = true
                deliverShared()
            }
        }
        web.addJavascriptInterface(Engine(this), "VSNative")
        setContentView(web)
        ViewCompat.setOnApplyWindowInsetsListener(web) { v, insets ->
            val b = insets.getInsets(WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.ime())
            v.setPadding(0, 0, 0, 0)
            (v.layoutParams as android.view.ViewGroup.MarginLayoutParams).setMargins(b.left, b.top, b.right, b.bottom)
            v.requestLayout()
            WindowInsetsCompat.CONSUMED
        }
        onBackPressedDispatcher.addCallback(this) { moveTaskToBack(true) }

        if (savedInstanceState == null) takeShared(intent)
        web.loadUrl("https://$HOST/static/index.html")
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        takeShared(intent)
        deliverShared()
    }

    /** "Share → Video Saver" from YouTube or Instagram drops the link straight in. */
    private fun takeShared(intent: Intent?) {
        if (intent?.action == Intent.ACTION_SEND) shared = intent.getStringExtra(Intent.EXTRA_TEXT)
    }

    private fun deliverShared() {
        val text = shared ?: return
        if (!pageReady) return
        shared = null
        web.evaluateJavascript("window.vsShare && window.vsShare(${JSONObject.quote(text)})", null)
    }

    fun send(message: JSONObject) = runOnUiThread {
        if (!isDestroyed) web.evaluateJavascript("window.__vs($message)", null)
    }

    private fun thumbnail(address: String?): WebResourceResponse? = runCatching {
        val uri = Uri.parse(address)
        val host = uri.host.orEmpty()
        require(uri.scheme == "https" && THUMB_HOSTS.any { host == it || host.endsWith(".$it") })
        val c = URL(address).openConnection() as HttpURLConnection
        c.connectTimeout = 10_000
        c.readTimeout = 10_000
        WebResourceResponse(c.contentType?.substringBefore(';') ?: "image/jpeg", null, c.inputStream)
    }.getOrElse { WebResourceResponse("text/plain", null, 404, "Not found", null, null) }

    private companion object {
        const val HOST = WebViewAssetLoader.DEFAULT_DOMAIN
        val THUMB_HOSTS = listOf("ytimg.com", "ggpht.com", "googleusercontent.com", "cdninstagram.com", "fbcdn.net")
    }
}
