package dev.aether.panel

import android.app.Activity
import android.app.AlertDialog
import android.app.KeyguardManager
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.view.View
import android.view.ViewGroup
import android.view.WindowManager
import android.view.inputmethod.EditorInfo
import android.webkit.CookieManager
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Button
import android.widget.CheckBox
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import android.widget.Toast
import androidx.webkit.WebViewAssetLoader
import androidx.webkit.WebViewCompat
import androidx.webkit.WebViewFeature
import java.io.ByteArrayInputStream
import java.util.concurrent.Executors
import org.json.JSONObject

/**
 * One WebView over signed local assets. Only the packaged document loads, the
 * only other network destination is the pinned API origin (exact host, port
 * and path), and the bridge validates the calling origin and frame. Owner consent, enrollment and reenabling require the device
 * credential first.
 */
class MainActivity : Activity() {
    private lateinit var store: ShellStore
    private lateinit var vault: DeviceVault
    private lateinit var background: VaultBackground
    private lateinit var loader: WebViewAssetLoader
    private lateinit var webView: WebView
    private val worker = Executors.newSingleThreadExecutor()
    private val lockWorker = Executors.newSingleThreadExecutor()
    private val main = Handler(Looper.getMainLooper())
    private var vaultDialog: AlertDialog? = null
    private var pendingOwner: (() -> Unit)? = null

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        window.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) setRecentsScreenshotEnabled(false)
        background = VaultBackground.get(this)
        store = background.store
        vault = background.vault
        loader =
            WebViewAssetLoader.Builder()
                .setDomain(ShellPolicy.HOST)
                .addPathHandler("/assets/", WebViewAssetLoader.AssetsPathHandler(this))
                .build()
        webView = WebView(this)
        setContentView(webView)
        configure()
        installBridge()
        load()
        worker.execute {
            runCatching { store.migrateAccessLog() }
            runCatching { vault.reconcile() }
        }
    }

    private fun configure() {
        with(webView.settings) {
            javaScriptEnabled = true
            allowFileAccess = false
            allowContentAccess = false
            domStorageEnabled = true
            databaseEnabled = false
            setGeolocationEnabled(false)
            setSupportMultipleWindows(false)
            javaScriptCanOpenWindowsAutomatically = false
            mediaPlaybackRequiresUserGesture = true
            mixedContentMode = WebSettings.MIXED_CONTENT_NEVER_ALLOW
            cacheMode = WebSettings.LOAD_NO_CACHE
            setSaveFormData(false)
        }
        CookieManager.getInstance().setAcceptThirdPartyCookies(webView, false)
        WebView.setWebContentsDebuggingEnabled(false)
        webView.clearCache(true)
        webView.webChromeClient = WebChromeClient()
        webView.webViewClient =
            object : WebViewClient() {
                override fun shouldInterceptRequest(
                    view: WebView,
                    request: WebResourceRequest,
                ): WebResourceResponse? = intercept(request)

                @Deprecated("Deprecated in Java")
                override fun shouldOverrideUrlLoading(
                    view: WebView,
                    request: WebResourceRequest,
                ): Boolean = !request.isForMainFrame || navigate(request.url.toString())

            }
    }

    private fun load() = webView.loadUrl(ShellPolicy.INDEX)

    private fun intercept(request: WebResourceRequest): WebResourceResponse? {
        val url = request.url
        if (request.isForMainFrame && !ShellPolicy.isPanelDocument(url.toString())) return blocked()
        val path = url.path ?: return blocked()
        if (url.scheme == "https" && url.host == ShellPolicy.HOST) {
            if (path == "/assets/origin.js") {
                val origin = store.origin
                val script =
                    buildString {
                        append("window.__AETHER_SHELL__=true;")
                        if (origin != null) {
                            append("window.__AETHER_ORIGIN__=${JSONObject.quote(origin)};")
                        }
                    }
                return text("application/javascript", script.toByteArray(Charsets.UTF_8))
            }
            if (path == "/assets/index.html" || path == "/assets/") {
                val html =
                    runCatching {
                        assets.open("index.html").use { it.readBytes().toString(Charsets.UTF_8) }
                    }.getOrNull() ?: return blocked()
                return text(
                    "text/html",
                    ShellPolicy.indexWithPolicy(html, store.origin).toByteArray(Charsets.UTF_8),
                )
            }
            // A missing packaged asset is denied, never fetched from the net.
            return loader.shouldInterceptRequest(url) ?: blocked()
        }
        if (ShellPolicy.isApiUrl(url.toString(), store.origin)) return null
        return blocked()
    }

    private fun navigate(target: String): Boolean {
        if (ShellPolicy.isPanelDocument(target)) return false
        if (ShellPolicy.isHttps(target)) {
            runCatching { startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(target))) }
        }
        return true
    }

    override fun onResume() {
        super.onResume()
        background.schedule()
        background.startConnection()
        worker.execute {
            vault.renew()
            if (store.remoteLockPending) vault.retryPendingLock()
        }
    }

    override fun onBackPressed() {
        if (webView.canGoBack()) webView.goBack() else super.onBackPressed()
    }

    override fun onDestroy() {
        vaultDialog?.dismiss()
        worker.shutdown()
        lockWorker.shutdown()
        webView.destroy()
        super.onDestroy()
    }

    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        super.onActivityResult(requestCode, resultCode, data)
        if (requestCode != OWNER_REQUEST) return
        val action = pendingOwner
        pendingOwner = null
        if (resultCode == RESULT_OK && action != null) {
            action()
        } else if (resultCode != RESULT_OK) {
            Toast.makeText(this, "Not confirmed. Nothing changed.", Toast.LENGTH_SHORT).show()
        }
    }

    /** Pairing, consent and reenabling wait for the device credential. */
    private fun requireOwner(what: String, action: () -> Unit) {
        if (pendingOwner != null) return
        val keyguard = getSystemService(KeyguardManager::class.java)
        if (keyguard == null || !keyguard.isDeviceSecure) {
            Toast.makeText(
                this,
                "Set a screen lock on this phone before $what.",
                Toast.LENGTH_LONG,
            ).show()
            return
        }
        val intent = keyguard.createConfirmDeviceCredentialIntent("Confirm it's you", "Aether: $what")
        if (intent == null) {
            Toast.makeText(this, "This phone cannot confirm the owner.", Toast.LENGTH_LONG).show()
            return
        }
        pendingOwner = action
        startActivityForResult(intent, OWNER_REQUEST)
    }

    private fun text(mime: String, body: ByteArray): WebResourceResponse =
        WebResourceResponse(mime, "utf-8", ByteArrayInputStream(body))

    private fun blocked(): WebResourceResponse =
        WebResourceResponse(
            "text/plain",
            "utf-8",
            403,
            "Forbidden",
            emptyMap(),
            ByteArrayInputStream(ByteArray(0)),
        )

    private fun ui(block: () -> Unit) = main.post(block)

    private fun work(block: () -> String, then: (() -> Unit)? = null) {
        worker.execute {
            var line: String
            var ok = false
            try {
                line = block()
                ok = true
            } catch (error: Exception) {
                line = error.message ?: "The action failed."
            }
            ui {
                Toast.makeText(this, line, Toast.LENGTH_LONG).show()
                if (ok) then?.invoke()
            }
        }
    }

    private fun installBridge() {
        if (!WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER)) return
        WebViewCompat.addWebMessageListener(webView, "aether", setOf("https://${ShellPolicy.HOST}")) {
                view, message, origin, mainFrame, reply ->
            if (!mainFrame || origin.toString() != "https://${ShellPolicy.HOST}" ||
                !ShellPolicy.isPanelDocument(view.url)) return@addWebMessageListener
            val data = message.data ?: return@addWebMessageListener
            if (data.length > 256) return@addWebMessageListener
            val request = runCatching { JSONObject(data) }.getOrNull() ?: return@addWebMessageListener
            when (request.optString("method")) {
                "pair" -> {
                    val code = request.optString("intent", "")
                    if (code.isEmpty() || ShellPolicy.validIntentCode(code)) showVaultDialog(code)
                }
                "lockEverything" -> {
                    lockEverything()
                    reply.postMessage(JSONObject().put("locked", store.locked)
                        .put("remote", if (store.remoteLockPending) "pending" else "confirmed").toString())
                }
                "status" -> worker.execute {
                    val status = vault.statusJson()
                    ui { reply.postMessage(status) }
                }
                "accessLog" -> requireOwner("opening the access log") {
                    worker.execute {
                        val cursor = request.optLong("cursor", 0).coerceAtLeast(0)
                        val log = runCatching { vault.accessLog(cursor) }.getOrNull()
                        if (log != null) ui { reply.postMessage(log) }
                    }
                }
            }
        }
    }

    private fun lockEverything(refresh: () -> Unit = {}) {
        val saved = runCatching { vault.lockLocal() }
        background.stopConnection()
        background.schedule()
        load()
        refresh()
        if (saved.isFailure) Toast.makeText(this, "Could not save the vault lock.", Toast.LENGTH_LONG).show()
        lockWorker.execute {
            val result = vault.retryPendingLock()
            ui {
                if (result != null) Toast.makeText(this, result, Toast.LENGTH_LONG).show()
                refresh()
            }
        }
        if (saved.getOrDefault(false)) worker.execute { vault.recordLocalLock() }
    }

    private fun showVaultDialog(prefill: String) {
        vaultDialog?.dismiss()
        val box = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(48, 24, 48, 0)
        }
        val status = TextView(this)
        box.addView(status)

        val connection = CheckBox(this).apply {
            setText(R.string.vault_connection_option)
            isChecked = store.foregroundConnection
        }
        connection.setOnCheckedChangeListener { _, checked ->
            store.foregroundConnection = checked
            if (checked) {
                if (Build.VERSION.SDK_INT >= 33 &&
                    checkSelfPermission(android.Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED
                ) requestPermissions(arrayOf(android.Manifest.permission.POST_NOTIFICATIONS), 2)
                background.startConnection()
            } else {
                background.stopConnection()
            }
        }

        var visible = false
        var revision = 0
        fun refresh() {
            if (!visible) return
            val current = ++revision
            val state = when {
                !vault.enrolled() -> R.string.vault_setup_needed
                store.remoteLockPending -> R.string.vault_revoke_pending
                store.locked -> R.string.vault_enable_needed
                !background.online() -> R.string.vault_offline
                background.serverDelayed -> R.string.vault_waiting
                store.foregroundConnection && !background.connectionRunning -> R.string.vault_background_retry
                else -> R.string.vault_available
            }
            status.setText(state)
            if (vault.enrolled()) worker.execute {
                val last = runCatching { store.lastGrant() }.getOrNull()
                val grant = if (last == null) getString(R.string.vault_no_grant) else getString(
                    R.string.vault_last_grant, java.text.DateFormat.getDateTimeInstance().format(java.util.Date(last)),
                )
                ui {
                    if (visible && current == revision) {
                        status.text = listOf(getString(state), grant).joinToString("\n")
                    }
                }
            }
        }
        worker.execute {
            runCatching { vault.reconcile() }
            vault.renew()
            vault.retryPendingLock()
            ui { refresh() }
        }

        if (!vault.enrolled()) {
            val origin = field(box, "Server address (https://...)", "")
            val vaultId = field(box, "Vault id", "")
            val ticket = field(box, "Enrollment ticket", "")
            val serverKid = field(box, "Server key id", "")
            val pair = Button(this).apply { text = "Pair this phone" }
            box.addView(pair)
            pair.setOnClickListener {
                val input =
                    DeviceVault.Enrollment(
                        origin = origin.text.toString(),
                        vaultId = vaultId.text.toString(),
                        ticket = ticket.text.toString(),
                        serverKid = serverKid.text.toString(),
                    )
                requireOwner("pairing this phone") {
                    work({ vault.enrol(input) }) {
                        refresh()
                        load()
                    }
                }
            }
        } else {
            val code = field(box, "Panel sign-in code", prefill)
            val approve = Button(this).apply { text = "Approve sign-in" }
            val enable = Button(this).apply { text = "Enable the vault" }
            val lock = Button(this).apply { text = "Lock the vault" }
            box.addView(approve)
            box.addView(connection)
            box.addView(enable)
            box.addView(lock)
            approve.setOnClickListener {
                val approvedCode = code.text.toString()
                val approvalEpoch = store.issuanceEpoch()
                requireOwner("approving a sign-in") {
                    work({ vault.approveIntent(approvedCode, approvalEpoch) }) { refresh() }
                }
            }
            enable.setOnClickListener {
                requireOwner("enabling the vault") {
                    work({ vault.enable() }) {
                        background.schedule()
                        background.startConnection()
                        refresh()
                    }
                }
            }
            lock.setOnClickListener { lockEverything(::refresh) }
        }

        vaultDialog = AlertDialog.Builder(this)
            .setTitle("Phone vault")
            .setView(ScrollView(this).apply { addView(box) })
            .setNegativeButton("Close") { dialog, _ -> dialog.dismiss() }
            .create().apply {
                val unsubscribe = background.observeStatus { ui { refresh() } }
                setOnDismissListener {
                    visible = false
                    unsubscribe()
                }
                window?.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
                show()
                visible = true
                refresh()
            }
    }

    private fun field(parent: LinearLayout, hint: String, value: String): EditText {
        val input = EditText(this)
        input.hint = hint
        input.importantForAutofill = View.IMPORTANT_FOR_AUTOFILL_NO
        input.isSaveEnabled = false
        input.imeOptions = EditorInfo.IME_FLAG_NO_PERSONALIZED_LEARNING
        input.setText(value)
        input.layoutParams =
            LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            )
        parent.addView(input)
        return input
    }

    companion object {
        private const val OWNER_REQUEST = 41
    }
}
