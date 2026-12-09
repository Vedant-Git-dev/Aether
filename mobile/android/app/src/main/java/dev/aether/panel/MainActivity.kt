package dev.aether.panel

import android.app.Activity
import android.app.AlertDialog
import android.app.KeyguardManager
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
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
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import android.widget.Toast
import androidx.core.content.ContextCompat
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
    private var recoveryDialog: RecoveryDialog? = null
    private var recoveryCall: VaultApi.Call? = null
    private var recoveryExport: RecoveryExport? = null
    private var restoreKit: VaultRecovery.Kit? = null
    private val screenOff = object : BroadcastReceiver() {
        override fun onReceive(context: Context, intent: Intent) {
            endRecoveryInteraction()
        }
    }

    private data class RecoveryExport(
        val bytes: ByteArray, val pendingDigest: String?, val receiptOnly: Boolean, val rotation: Boolean, val restoration: Boolean,
    )

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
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
        // The panel paints its own background, but not until its first frame.
        // Without this the window's surface shows through as a flash of the
        // wrong theme while the bundle loads.
        webView.setBackgroundColor(getColor(R.color.aether_surface))
        setContentView(webView)
        configure()
        installBridge()
        ContextCompat.registerReceiver(this, screenOff, IntentFilter(Intent.ACTION_SCREEN_OFF),
            ContextCompat.RECEIVER_NOT_EXPORTED)
        load()
        if (intent.getBooleanExtra("vault_access", false)) showVaultDialog("")
        worker.execute {
            runCatching { store.migrateAccessLog() }
            if (runCatching { vault.reconcile() }.getOrDefault(false)) ui {
                if (!isDestroyed) load()
            }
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
        webView.evaluateJavascript("window.dispatchEvent(new Event('aether-panel-resume'))", null)
        prepareWakeNotifications()
        background.schedule()
        worker.execute {
            if (store.remoteLockPending) vault.retryPendingLock()
        }
    }

    private fun prepareWakeNotifications() {
        if (!background.canRegisterWakes()) return
        if (Build.VERSION.SDK_INT >= 33 &&
            store.markWakePermissionRequested() &&
            checkSelfPermission(android.Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED &&
            !shouldShowRequestPermissionRationale(android.Manifest.permission.POST_NOTIFICATIONS)
        ) {
            requestPermissions(arrayOf(android.Manifest.permission.POST_NOTIFICATIONS), 3)
        } else {
            background.register()
        }
    }

    override fun onPause() {
        webView.evaluateJavascript("window.dispatchEvent(new Event('aether-panel-pause'))", null)
        cancelRecoveryWork()
        super.onPause()
    }

    override fun onRequestPermissionsResult(code: Int, permissions: Array<out String>, results: IntArray) {
        super.onRequestPermissionsResult(code, permissions, results)
        if (code == 3) background.register(force = true)
    }

    override fun onBackPressed() {
        if (webView.canGoBack()) webView.goBack() else super.onBackPressed()
    }

    override fun onDestroy() {
        unregisterReceiver(screenOff)
        endRecoveryInteraction()
        vaultDialog?.dismiss()
        worker.shutdown()
        lockWorker.shutdown()
        webView.destroy()
        super.onDestroy()
    }

    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        super.onActivityResult(requestCode, resultCode, data)
        if (requestCode == RecoveryCaptureActivity.REQUEST_CODE) {
            if (resultCode == RESULT_OK) recoveryDialog?.captureFinished()
            else endRecoveryInteraction()
            return
        }
        if (requestCode == RECOVERY_EXPORT_REQUEST) {
            val export = recoveryExport
            recoveryExport = null
            val uri = data?.data
            if (resultCode == RESULT_OK && export != null && uri?.scheme == "content") saveRecoveryExport(uri, export)
            return
        }
        if (requestCode == RESTORE_KIT_REQUEST || requestCode == RESTORE_RECEIPT_REQUEST) {
            val uri = data?.data
            if (resultCode == RESULT_OK && uri?.scheme == "content") readRecoveryDocument(uri, requestCode)
            else restoreKit = null
            return
        }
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

    private fun endRecoveryInteraction() {
        recoveryDialog?.cancel()
        recoveryDialog = null
        cancelRecoveryWork()
    }

    private fun cancelRecoveryWork() {
        recoveryCall?.cancel()
        recoveryCall = null
    }

    internal fun showRecoveryDialog(dialog: RecoveryDialog): AlertDialog {
        recoveryDialog?.cancel()
        recoveryDialog = dialog
        return dialog.show()
    }

    private fun <T> recoveryWork(
        failed: Int, cleanup: () -> Unit = {}, block: (VaultApi.Call) -> T, done: (T) -> Unit,
    ) {
        val call = VaultApi.Call()
        recoveryCall?.cancel()
        recoveryCall = call
        worker.execute {
            val result = try {
                runCatching { block(call) }
            } finally {
                cleanup()
            }
            ui {
                if (recoveryCall !== call) return@ui
                recoveryCall = null
                result.fold(done) { Toast.makeText(this, failed, Toast.LENGTH_LONG).show() }
            }
        }
    }

    private fun beginRecovery(input: DeviceVault.Enrollment) {
        requireOwner(getString(R.string.recovery_title)) {
            recoveryWork(R.string.recovery_check_failed, block = { vault.verifyEnrollment(input, it) }) { verified ->
                showRecoveryDialog(RecoveryDialog(this, verified.origin) { entropy ->
                    recoveryDialog = null
                    recoveryWork(R.string.recovery_prepare_failed, cleanup = { entropy.fill(0) },
                        block = { vault.prepareEnrollment(verified, entropy, it) }) {
                        showVaultDialog("")
                    }
                })
            }
        }
    }

    private fun selectRecoveryDocument(request: Int) {
        val intent = Intent(Intent.ACTION_OPEN_DOCUMENT).apply {
            addCategory(Intent.CATEGORY_OPENABLE)
            type = "application/json"
            putExtra(Intent.EXTRA_TITLE, getString(
                if (request == RESTORE_KIT_REQUEST) R.string.recovery_choose_kit else R.string.recovery_choose_receipt,
            ))
        }
        if (runCatching { startActivityForResult(intent, request) }.isFailure) {
            restoreKit = null
            Toast.makeText(this, R.string.recovery_restore_failed, Toast.LENGTH_LONG).show()
        }
    }

    private fun readRecoveryDocument(uri: Uri, request: Int) {
        fun read(): ByteArray = checkNotNull(contentResolver.openInputStream(uri)).use { input ->
            val output = java.io.ByteArrayOutputStream()
            val buffer = ByteArray(4096)
            while (true) {
                val count = input.read(buffer)
                if (count < 0) break
                require(output.size() + count <= VaultWire.MAX_BYTES)
                output.write(buffer, 0, count)
            }
            output.toByteArray()
        }
        if (request == RESTORE_KIT_REQUEST) {
            recoveryWork(R.string.recovery_restore_failed, block = { VaultRecovery.read(read()) }) { kit ->
                restoreKit = kit
                selectRecoveryDocument(RESTORE_RECEIPT_REQUEST)
            }
            return
        }
        val kit = restoreKit ?: return
        restoreKit = null
        recoveryWork(R.string.recovery_restore_failed, block = {
            VaultRecovery.parseReceipt(read()).also { require(it == kit.receipt) }
        }) { receipt ->
            requireOwner(getString(R.string.recovery_restore)) {
                showRecoveryDialog(RecoveryDialog(this, receipt.origin, restore = true) { entropy ->
                    recoveryDialog = null
                    recoveryWork(R.string.recovery_restore_failed, cleanup = { entropy.fill(0) },
                        block = { vault.restore(kit, receipt, entropy, it) }) { committed ->
                        if (committed) load()
                        showVaultDialog("")
                        Toast.makeText(this, if (committed) R.string.recovery_restore_done else R.string.recovery_restore_save,
                            Toast.LENGTH_LONG).show()
                    }
                })
            }
        }
    }

    private fun selectRecoveryExport(receiptOnly: Boolean, enrollment: Boolean = false, rotation: Boolean = false, restoration: Boolean = false) {
        if (recoveryExport != null) return
        requireOwner(getString(R.string.recovery_title)) {
            recoveryWork(R.string.recovery_export_failed, block = {
                when {
                    restoration -> vault.restorationKit()
                    rotation -> vault.rotationKit()
                    else -> vault.recoveryKit()
                }
            }) { kit ->
                val name = if (receiptOnly) "aether-recovery-receipt" else "aether-recovery-kit"
                recoveryExport = RecoveryExport(if (receiptOnly) kit.receiptBytes() else kit.bytes(),
                    kit.receipt.digest.takeIf { enrollment || rotation || restoration }, receiptOnly, rotation, restoration)
                val intent = Intent(Intent.ACTION_CREATE_DOCUMENT).apply {
                    addCategory(Intent.CATEGORY_OPENABLE)
                    type = "application/json"
                    putExtra(Intent.EXTRA_TITLE, "$name-${kit.receipt.revision}.json")
                }
                if (runCatching { startActivityForResult(intent, RECOVERY_EXPORT_REQUEST) }.isFailure) {
                    recoveryExport = null
                    Toast.makeText(this, R.string.recovery_export_failed, Toast.LENGTH_LONG).show()
                }
            }
        }
    }

    private fun saveRecoveryExport(uri: Uri, export: RecoveryExport) {
        worker.execute {
            val saved = runCatching {
                checkNotNull(contentResolver.openOutputStream(uri, "wt")).use { it.write(export.bytes) }
                checkNotNull(contentResolver.openInputStream(uri)).use { VaultRecovery.verifyExport(export.bytes, it) }
                export.pendingDigest?.let {
                    check(when {
                        export.restoration -> store.markRestorationExported(it, export.receiptOnly)
                        export.rotation -> store.markRotationExported(it, export.receiptOnly)
                        else -> store.markRecoveryExported(it, export.receiptOnly)
                    })
                }
            }.isSuccess
            ui {
                if (isFinishing || isDestroyed) return@ui
                Toast.makeText(this, if (saved) R.string.recovery_export_saved else R.string.recovery_export_failed,
                    Toast.LENGTH_LONG).show()
                if (saved && export.pendingDigest != null && vaultDialog?.isShowing == true) showVaultDialog("")
            }
        }
    }

    private fun recoveryButton(label: Int, action: () -> Unit) = Button(this).apply {
        setText(label)
        filterTouchesWhenObscured = true
        setOnClickListener { action() }
    }

    private fun showCredentialPermit() {
        recoveryWork(R.string.vault_credential_pending_missing, block = { vault.pendingCredentialPermit() }) { setup ->
            val box = LinearLayout(this).apply {
                orientation = LinearLayout.VERTICAL
                setPadding(48, 24, 48, 0)
            }
            val trusted = vault.trustedDelegateFingerprint(setup)
            val fingerprint = if (trusted == null) field(box, getString(R.string.vault_delegate_fingerprint), "") else null
            AlertDialog.Builder(this)
                .setTitle(R.string.vault_credential_approve)
                .setMessage(getString(R.string.vault_credential_scope,
                    setup.getString("label"), setup.getString("origin")))
                .setView(box)
                .setNegativeButton(android.R.string.cancel, null)
                .setPositiveButton(R.string.vault_credential_approve) { _, _ ->
                    val pin = trusted ?: fingerprint?.text?.toString().orEmpty().trim()
                    requireOwner(getString(R.string.vault_credential_approve)) {
                        recoveryWork(R.string.vault_delegate_unavailable, block = {
                            vault.confirmCredentialPermit(setup, pin, it)
                        }) {
                            Toast.makeText(this, R.string.vault_credential_repeat, Toast.LENGTH_LONG).show()
                        }
                    }
                }.show()
        }
    }

    private fun showDelegateConsent(refresh: () -> Unit) {
        recoveryWork(R.string.vault_delegate_unavailable, block = { vault.delegateSetup() }) { setup ->
            val body = LinearLayout(this).apply {
                orientation = LinearLayout.VERTICAL
                setPadding(48, 24, 48, 0)
            }
            val trusted = vault.trustedDelegateFingerprint(setup)
            val fingerprint = if (trusted == null) field(body, getString(R.string.vault_delegate_fingerprint), "") else null
            val duration = field(body, getString(R.string.vault_delegate_duration), "8")
            val tasks = field(body, getString(R.string.vault_delegate_tasks), "")
            val origin = setup.getString("origin")
            AlertDialog.Builder(this)
                .setTitle(R.string.vault_delegate_authorize)
                .setMessage(getString(R.string.vault_delegate_custody, origin))
                .setView(body)
                .setNegativeButton(android.R.string.cancel, null)
                .setPositiveButton(R.string.vault_delegate_authorize) { _, _ ->
                    val hours = duration.text.toString().toIntOrNull()
                    val cap = tasks.text.toString().trim()
                    val count = cap.toIntOrNull()
                    if (hours == null || hours !in 1..168 ||
                        (cap.isNotEmpty() && (count == null || count !in 1..100_000))
                    ) {
                        Toast.makeText(this, R.string.vault_delegate_invalid, Toast.LENGTH_LONG).show()
                    } else {
                        val pin = trusted ?: fingerprint?.text?.toString().orEmpty().trim()
                        requireOwner(getString(R.string.vault_delegate_authorize)) {
                            recoveryWork(R.string.vault_delegate_unavailable, block = {
                                vault.provisionDelegate(setup, pin, hours, count, it)
                            }) { refresh() }
                        }
                    }
                }.show()
        }
    }

    private fun delegateSummary(status: JSONObject): String {
        val state = when (status.optString("state")) {
            "active" -> R.string.vault_delegate_active
            "exhausted" -> R.string.vault_delegate_exhausted
            "expired" -> R.string.vault_delegate_expired
            "revoked" -> R.string.vault_delegate_revoked
            "revoking" -> R.string.vault_delegate_revoking
            "pending" -> R.string.vault_delegate_pending
            "setup_required" -> R.string.vault_delegate_setup
            else -> R.string.vault_delegate_unavailable
        }
        val currentGrant = status.optString("state") in setOf("active", "exhausted")
        val date = java.text.DateFormat.getDateTimeInstance()
        return buildList {
            add(getString(state))
            if (currentGrant && !status.isNull("expires_at")) add(getString(
                R.string.vault_delegate_end, date.format(java.util.Date(status.getLong("expires_at") * 1000)),
            ))
            if (currentGrant && !status.isNull("used")) {
                if (!status.isNull("remaining")) add(getString(R.string.vault_delegate_remaining, status.getLong("remaining")))
                else add(getString(R.string.vault_delegate_no_limit))
                add(getString(R.string.vault_delegate_used, status.getLong("used")))
            }
            if (!status.isNull("last_verified")) add(getString(
                R.string.vault_delegate_verified, date.format(java.util.Date(status.getLong("last_verified") * 1000)),
            ))
            add(getString(R.string.vault_delegate_waiting, status.optLong("waiting")))
            val reasons = status.optJSONArray("waiting_reasons")
            if (reasons != null) {
                for (index in 0 until reasons.length()) {
                    val entry = reasons.getJSONArray(index)
                    add(getString(R.string.vault_delegate_waiting_detail, entry.getString(0), entry.getLong(1)))
                }
            }
            val covered = status.optJSONArray("covered")
            if (currentGrant && covered != null && covered.length() > 0) {
                add((0 until covered.length()).joinToString(", ") { covered.getString(it) })
            }
            if (currentGrant && !background.noticesEnabled()) add(getString(R.string.vault_delegate_notifications_off))
            val inbox = status.optJSONArray("inbox")
            if (inbox != null && inbox.length() > 0) {
                val recent = inbox.getJSONObject(0)
                val text = if (recent.optString("transition") == "expired") R.string.vault_delegate_expired
                    else R.string.vault_delegate_exhausted
                add(getString(R.string.vault_delegate_notice, getString(text),
                    date.format(java.util.Date(recent.getLong("received") * 1000))))
            }
        }.joinToString("\n")
    }

    private fun showMigrationConsent() {
        val box = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(48, 24, 48, 0)
        }
        val origin = field(box, getString(R.string.migration_origin), "")
        val signer = field(box, getString(R.string.migration_signer), "")
        val task = field(box, getString(R.string.migration_job), "")
        val cloudflare = field(box, getString(R.string.vault_delegate_fingerprint), "")
        AlertDialog.Builder(this)
            .setTitle(R.string.migration_approve)
            .setIconAttribute(android.R.attr.alertDialogIcon)
            .setMessage(R.string.migration_explanation)
            .setView(box)
            .setNegativeButton(android.R.string.cancel, null)
            .setPositiveButton(R.string.migration_approve) { _, _ ->
                val pin = DeviceVault.MigrationPin(
                    origin.text.toString().trim(), signer.text.toString().trim(), task.text.toString().trim(),
                    cloudflare.text.toString().trim(),
                )
                requireOwner(getString(R.string.migration_confirm, pin.origin)) {
                    recoveryWork(R.string.migration_failed, block = { vault.approveMigration(pin, it) }) {
                        Toast.makeText(this, R.string.migration_approved, Toast.LENGTH_LONG).show()
                    }
                }
            }
            .create().apply {
                window?.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
                show()
            }
    }


    private fun addRotationControls(box: LinearLayout) {
        val draft = store.rotation()
        if (draft == null) {
            box.addView(recoveryButton(R.string.vault_rotate) {
                val categories = VaultCrypto.CATEGORIES.filter { it != "ingress" } + "ingress"
                val labels = listOf(R.string.vault_key_credentials, R.string.vault_key_media,
                    R.string.vault_key_memory, R.string.vault_key_operations, R.string.vault_key_workspace,
                    R.string.vault_key_ingress).map(::getString).toTypedArray()
                AlertDialog.Builder(this).setTitle(R.string.vault_rotate)
                    .setIconAttribute(android.R.attr.alertDialogIcon)
                    .setItems(labels) { _, index ->
                        requireOwner(getString(R.string.vault_rotate)) {
                            recoveryWork(R.string.vault_rotation_failed,
                                block = { vault.prepareRotation(categories[index], it) }) { showVaultDialog("") }
                        }
                    }.setNegativeButton(android.R.string.cancel, null).show()
            })
            box.addView(recoveryButton(R.string.recovery_authority_replace) {
                requireOwner(getString(R.string.recovery_authority_replace)) {
                    val origin = checkNotNull(store.origin)
                    showRecoveryDialog(RecoveryDialog(this, origin) { entropy ->
                        recoveryDialog = null
                        recoveryWork(R.string.vault_rotation_failed, cleanup = { entropy.fill(0) },
                            block = { vault.prepareRecoveryAuthority(entropy, it) }) { showVaultDialog("") }
                    })
                }
            })
            return
        }
        val digest = VaultWire.digest(draft.getJSONObject("manifest").getJSONObject("body"))
        box.addView(TextView(this).apply { setText(R.string.vault_rotation_save) })
        box.addView(recoveryButton(R.string.recovery_save_kit) { selectRecoveryExport(receiptOnly = false, rotation = true) })
        box.addView(recoveryButton(R.string.recovery_save_receipt) { selectRecoveryExport(receiptOnly = true, rotation = true) })
        val category = draft.getString("category")
        if (category == "memory" || category == "operations") {
            box.addView(TextView(this).apply { setText(R.string.vault_rotation_retention) })
        }
        val authority = category == "recovery"
        val applyLabel = if (authority) R.string.recovery_authority_apply else R.string.vault_rotation_apply
        fun apply(fingerprint: String? = null) {
            requireOwner(getString(applyLabel)) {
                recoveryWork(R.string.vault_rotation_failed, block = { vault.submitRotation(it, fingerprint) }) { committed ->
                    showVaultDialog("")
                    if (committed) background.schedule()
                    val message = if (!committed) R.string.vault_rotation_pending
                        else if (authority) R.string.recovery_authority_done else R.string.vault_rotation_done
                    Toast.makeText(this, message, Toast.LENGTH_LONG).show()
                }
            }
        }
        box.addView(recoveryButton(applyLabel) {
            if (authority) {
                apply()
            } else {
                val fields = LinearLayout(this).apply {
                    orientation = LinearLayout.VERTICAL
                    setPadding(48, 24, 48, 0)
                }
                val fingerprint = field(fields, getString(R.string.vault_delegate_fingerprint), "")
                AlertDialog.Builder(this).setTitle(applyLabel).setView(fields)
                    .setNegativeButton(android.R.string.cancel, null)
                    .setPositiveButton(applyLabel) { _, _ -> apply(fingerprint.text.toString().trim()) }
                    .show()
            }
        }.apply { isEnabled = VaultRecovery.exported(draft, digest) })
        box.addView(recoveryButton(R.string.vault_rotation_discard) {
            requireOwner(getString(R.string.vault_rotation_discard)) {
                recoveryWork(R.string.vault_rotation_failed, block = { vault.discardRotation(it) }) { committed ->
                    showVaultDialog("")
                    if (committed) Toast.makeText(this, R.string.vault_rotation_done, Toast.LENGTH_LONG).show()
                }
            }
        })
    }

    private fun addEnrollmentControls(box: LinearLayout) {
        val pending = runCatching { store.pending() }.getOrElse {
            box.addView(TextView(this).apply { setText(R.string.recovery_setup_unavailable) })
            return
        }
        if (pending == null) {
            val restoring = store.restoration() != null
            if (restoring) {
                box.addView(TextView(this).apply { setText(R.string.recovery_restore_save) })
                box.addView(recoveryButton(R.string.recovery_save_kit) {
                    selectRecoveryExport(receiptOnly = false, restoration = true)
                })
                box.addView(recoveryButton(R.string.recovery_save_receipt) {
                    selectRecoveryExport(receiptOnly = true, restoration = true)
                })
            }
            box.addView(recoveryButton(if (restoring) R.string.recovery_restore_apply else R.string.recovery_restore) {
                restoreKit = null
                selectRecoveryDocument(RESTORE_KIT_REQUEST)
            }.apply { isEnabled = !restoring || store.exportedRestoration() != null })
            if (restoring) return
            val origin = field(box, "Server address (https://...)", "")
            val vaultId = field(box, "Vault id", "")
            val ticket = field(box, "Enrollment ticket", "")
            val serverKid = field(box, "Server key id", "")
            box.addView(recoveryButton(R.string.recovery_start) {
                beginRecovery(DeviceVault.Enrollment(origin.text.toString(), vaultId.text.toString(),
                    ticket.text.toString(), serverKid.text.toString()))
            })
            return
        }
        if (store.recoveryEnrollment() == null) {
            box.addView(TextView(this).apply { setText(R.string.recovery_setup_unavailable) })
            return
        }
        box.addView(TextView(this).apply { text = getString(R.string.recovery_ready_to_save, pending.getString("origin")) })
        box.addView(recoveryButton(R.string.recovery_save_kit) { selectRecoveryExport(receiptOnly = false, enrollment = true) })
        box.addView(recoveryButton(R.string.recovery_save_receipt) { selectRecoveryExport(receiptOnly = true, enrollment = true) })
        if (store.exportedEnrollment() != null) {
            val ticket = field(box, getString(R.string.recovery_replacement_ticket), "")
            box.addView(recoveryButton(R.string.recovery_pair) {
                val replacementTicket = ticket.text.toString()
                requireOwner(getString(R.string.recovery_pair)) {
                    recoveryWork(R.string.recovery_pair_failed, block = { vault.enrol(replacementTicket, it) }) { message ->
                        Toast.makeText(this, message, Toast.LENGTH_LONG).show()
                        showVaultDialog("")
                        load()
                    }
                }
            })
        }
    }

    private fun installBridge() {
        if (!WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER)) return
        WebViewCompat.addWebMessageListener(webView, "aetherSession", setOf("https://${ShellPolicy.HOST}")) {
                view, message, origin, mainFrame, reply ->
            if (!mainFrame || origin.toString() != "https://${ShellPolicy.HOST}" ||
                !ShellPolicy.isPanelDocument(view.url)) return@addWebMessageListener
            val data = message.data ?: return@addWebMessageListener
            if (data.length > 128) return@addWebMessageListener
            val request = runCatching { JSONObject(data) }.getOrNull() ?: return@addWebMessageListener
            when (request.optString("method")) {
                "restore" -> reply.postMessage(runCatching { store.panelSession() }.getOrNull().orEmpty())
                "remember" -> runCatching { store.rememberPanelSession(request.getString("token")) }
                "forget" -> runCatching { store.forgetPanelSession() }
            }
        }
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
        pendingOwner = null
        endRecoveryInteraction()
        val saved = runCatching { vault.lockLocal() }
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
        endRecoveryInteraction()
        vaultDialog?.dismiss()
        val style = VaultDialogStyle(this)
        val box = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(style.dp(24), style.dp(8), style.dp(24), style.dp(16))
            isFocusableInTouchMode = true
        }
        val status = TextView(this)
        box.addView(status)
        val accessStatus = TextView(this).apply { accessibilityLiveRegion = View.ACCESSIBILITY_LIVE_REGION_POLITE }
        val refreshStatus = TextView(this)
        var checkAccess: Button? = null
        var authorizeAccess: Button? = null
        var approveCredential: Button? = null
        var cancelWaiting: Button? = null

        var visible = false
        var checking = false
        fun refresh() {
            if (!visible) return
            val state = when {
                !vault.enrolled() -> R.string.vault_setup_needed
                store.remoteLockPending -> R.string.vault_revoke_pending
                !store.recoveryConfirmed -> R.string.recovery_setup_unavailable
                store.locked -> R.string.vault_enable_needed
                !background.online() -> R.string.vault_offline
                else -> R.string.vault_available
            }
            status.setText(state)
            val canCheck = !store.locked && !store.remoteLockPending
            checkAccess?.isEnabled = canCheck && !checking
            val canAuthorize = canCheck && store.rotation() == null
            authorizeAccess?.visibility = if (canAuthorize) View.VISIBLE else View.GONE
            approveCredential?.visibility = if (canAuthorize) View.VISIBLE else View.GONE
            if (!canCheck) {
                accessStatus.setText(if (store.remoteLockPending) R.string.vault_delegate_lock_pending else R.string.vault_delegate_locked)
                refreshStatus.visibility = View.GONE
                cancelWaiting?.visibility = View.GONE
                return
            }
            if (checkAccess == null || checking) return
            checking = true
            checkAccess?.isEnabled = false
            if (accessStatus.text.isEmpty()) {
                refreshStatus.setText(R.string.vault_delegate_checking)
                refreshStatus.visibility = View.VISIBLE
            }
            worker.execute {
                val access = runCatching { vault.delegateStatus() }.getOrNull()
                ui {
                    if (!visible) return@ui
                    checking = false
                    if (store.locked || store.remoteLockPending) {
                        refresh()
                        return@ui
                    }
                    checkAccess?.isEnabled = true
                    refreshStatus.text = if (access == null) getString(R.string.vault_delegate_unavailable) else ""
                    refreshStatus.visibility = if (refreshStatus.text.isEmpty()) View.GONE else View.VISIBLE
                    if (access != null) {
                        accessStatus.text = delegateSummary(access)
                        cancelWaiting?.visibility = if (access.optLong("waiting") > 0) View.VISIBLE else View.GONE
                    }
                }
            }
        }
        worker.execute {
            val reconciled = runCatching { vault.reconcile() }.getOrDefault(false)
            vault.renew()
            vault.retryPendingLock()
            ui {
                if (visible && reconciled) {
                    load()
                    showVaultDialog(prefill)
                } else {
                    refresh()
                }
            }
        }

        if (!vault.enrolled()) {
            addEnrollmentControls(box)
        } else if (!store.recoveryConfirmed) {
            box.addView(recoveryButton(R.string.recovery_lock) { lockEverything(::refresh) })
        } else {
            val signIn = LinearLayout(this).apply {
                orientation = LinearLayout.VERTICAL
                background = style.surface()
                setPadding(style.dp(16), style.dp(16), style.dp(16), style.dp(16))
            }
            box.addView(signIn, LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT,
            ).apply { setMargins(0, style.dp(16), 0, style.dp(16)) })
            signIn.addView(style.label(getString(R.string.vault_approve_sign_in), 18f, heading = true))
            signIn.addView(style.label(getString(R.string.vault_sign_in_help)))
            val code = field(signIn, getString(R.string.vault_sign_in_code), prefill).apply {
                inputType = android.text.InputType.TYPE_CLASS_TEXT or android.text.InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS
                setSingleLine(true)
                (layoutParams as LinearLayout.LayoutParams).topMargin = style.dp(12)
                style.field(this)
            }
            signIn.addView(style.action(R.string.vault_sign_in_approve, primary = true) {
                val approvedCode = code.text.toString().trim()
                if (!ShellPolicy.validIntentCode(approvedCode)) {
                    code.error = getString(R.string.vault_sign_in_invalid)
                } else {
                    val approvalEpoch = store.issuanceEpoch()
                    requireOwner("approving a sign-in") {
                        if (visible) work({ vault.approveIntent(approvedCode, approvalEpoch) }) {
                            if (visible && code.text.toString().trim() == approvedCode) code.text.clear()
                            refresh()
                        }
                    }
                }
            }, LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT,
            ).apply { topMargin = style.dp(8) })
            box.addView(style.label(getString(R.string.vault_delegate_channel), 18f, heading = true))
            box.addView(accessStatus)
            box.addView(refreshStatus)
            checkAccess = recoveryButton(R.string.vault_delegate_check) { refresh() }.also(box::addView)
            authorizeAccess = recoveryButton(R.string.vault_delegate_authorize) { showDelegateConsent(::refresh) }.also(box::addView)
            approveCredential = recoveryButton(R.string.vault_credential_approve) { showCredentialPermit() }.also(box::addView)
            cancelWaiting = recoveryButton(R.string.vault_delegate_cancel_waiting) {
                requireOwner(getString(R.string.vault_delegate_cancel_waiting)) {
                    recoveryWork(R.string.vault_delegate_unavailable, block = { vault.cancelWaiting(it) }) {
                        refresh()
                    }
                }
            }.apply { visibility = View.GONE }.also(box::addView)
            if (store.rotation() == null) {
                box.addView(recoveryButton(R.string.recovery_save_kit) { selectRecoveryExport(receiptOnly = false) })
                box.addView(recoveryButton(R.string.recovery_save_receipt) { selectRecoveryExport(receiptOnly = true) })
            }
            addRotationControls(box)
            if (store.locked) box.addView(recoveryButton(R.string.migration_approve) { showMigrationConsent() })
            val enable = style.affirmative(Button(this).apply { text = "Enable the vault" })
            val lock = Button(this).apply { setText(R.string.recovery_lock) }
            box.addView(enable)
            box.addView(lock)
            enable.setOnClickListener {
                requireOwner("enabling the vault") {
                    work({ vault.enable() }) {
                        prepareWakeNotifications()
                        background.schedule()
                        refresh()
                    }
                }
            }
            lock.setOnClickListener {
                code.text.clear()
                lockEverything(::refresh)
            }
        }

        vaultDialog = AlertDialog.Builder(this)
            .setTitle("Phone vault")
            .setIconAttribute(android.R.attr.alertDialogIcon)
            .setView(ScrollView(this).apply { addView(box) })
            .setNegativeButton("Close") { dialog, _ -> dialog.dismiss() }
            .create().apply {
                val unsubscribe = background.observeStatus { ui { refresh() } }
                setOnDismissListener { dismissed ->
                    visible = false
                    unsubscribe()
                    if (vaultDialog === dismissed) endRecoveryInteraction()
                }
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
        private const val RECOVERY_EXPORT_REQUEST = 42
        private const val RESTORE_KIT_REQUEST = 43
        private const val RESTORE_RECEIPT_REQUEST = 44
    }
}
