package dev.aether.panel

import android.content.Context
import android.content.SharedPreferences
import android.util.AtomicFile
import java.io.File
import java.io.FileNotFoundException
import java.io.IOException
import org.json.JSONObject

/** Credential-protected state shared by the shell and native vault. */
class ShellStore(
    context: Context,
    internal val crypto: VaultCrypto = VaultCrypto(context.applicationContext),
) {
    private val app = context.applicationContext
    private val prefs by lazy { app.getSharedPreferences("aether-shell", Context.MODE_PRIVATE) }
    private val legacyLog get() = File(app.filesDir, "access.log")
    private val log get() = AtomicFile(File(app.noBackupFilesDir, "vault-access.sealed"))
    internal val policy by lazy {
        app.assets.open("policy.v1.json").bufferedReader().use { VaultPolicy.parse(it.readText()) }
    }

    internal val useCases by lazy {
        app.assets.open("use_cases.v1.json").bufferedReader().use { VaultUseCases(it.readText()) }
    }

    private fun pairPins(): JSONObject? = readSealed("pair_pins_sealed")?.let(::JSONObject)

    val origin: String? get() = pairPins()?.getString("origin")
        ?: ShellPolicy.normalizedOrigin(prefs.getString("origin", null))
    internal fun serverKid(): String? = pairPins()?.getString("server_kid") ?: prefs.getString("server_kid", null)
    internal fun serverPublic(): String? = pairPins()?.optString("server_public")?.takeIf(String::isNotEmpty)
    val vaultId: String? get() = prefs.getString("vault_id", null)
    val deviceId: String? get() = prefs.getString("device_id", null)
    val epoch: Long get() = prefs.getLong("epoch", 0L)
    internal val recoveryConfirmed: Boolean get() = prefs.getBoolean("recovery_confirmed", false)
    val locked: Boolean get() = !recoveryConfirmed || prefs.getBoolean("locked", true)
    val remoteLockPending: Boolean get() = prefs.getBoolean("remote_lock_pending", false)
    val tokenExpires: Long get() = prefs.getLong("token_expires", 0)
    val token: String? get() = readSealed("token_sealed", legacy = true)
    val paired: Boolean get() = !vaultId.isNullOrBlank() && !deviceId.isNullOrBlank() && !prefs.getString("origin", null).isNullOrBlank()

    internal fun bootCount(): Int = android.provider.Settings.Global.getInt(
        app.contentResolver, android.provider.Settings.Global.BOOT_COUNT,
    )

    internal fun issuanceEpoch(): Long = prefs.getLong("issuance_epoch", epoch)

    internal fun <T> whileIssuing(expectedEpoch: Long, action: () -> T): T? = synchronized(state) {
        if (!crypto.availableAfterFirstUnlock() || !paired || locked || issuanceEpoch() != expectedEpoch) null
        else action()
    }

    fun setSession(expectedEpoch: Long, token: String, expires: Long): Boolean =
        whileIssuing(expectedEpoch) {
            persist(prefs.edit().putString("token_sealed", crypto.sealText(token, "token_sealed"))
                .putLong("token_expires", expires))
            true
        } ?: false

    internal fun expireSession(epoch: Long) = whileIssuing(epoch) {
        persist(prefs.edit().remove("token_expires"))
    }

    internal fun panelSession(): String? = whileIssuing(epoch) { readSealed("panel_session") }

    internal fun rememberPanelSession(token: String) = whileIssuing(epoch) {
        VaultWire.bytes(token, 32)
        persist(prefs.edit().putString("panel_session", crypto.sealText(token, "panel_session")))
    }

    internal fun delegateFingerprint(): String? = readSealed("delegate_fingerprint")

    internal fun rememberDelegateFingerprint(epoch: Long, fingerprint: String) = whileIssuing(epoch) {
        persist(prefs.edit().putString("delegate_fingerprint", crypto.sealText(fingerprint, "delegate_fingerprint")))
    }

    internal fun forgetPanelSession() = synchronized(state) {
        if (prefs.contains("panel_session")) persist(prefs.edit().remove("panel_session"))
    }

    internal var foregroundConnection: Boolean
        get() = prefs.getBoolean("foreground_connection", false)
        set(value) { persist(prefs.edit().putBoolean("foreground_connection", value)) }

    internal fun markWakePermissionRequested(): Boolean = synchronized(state) {
        if (prefs.getBoolean("wake_permission_requested", false)) return@synchronized false
        persist(prefs.edit().putBoolean("wake_permission_requested", true))
        true
    }

    internal fun wakeTopic(): String? = readSealed("wake_topic")
    internal fun storeWakeTopic(topic: String) =
        persist(prefs.edit().putString("wake_topic", crypto.sealText(topic, "wake_topic")))

    internal val wakeRegisteredAt: Long get() = prefs.getLong("wake_device_registered_at", 0)
    internal val registeredWakeNotices: Boolean get() = prefs.getBoolean("wake_registered_notices", false)

    internal fun expireWakeRegistration() = synchronized(state) {
        persist(prefs.edit().remove("wake_device_registered_at"))
    }

    internal fun confirmWakeRegistration(epoch: Long, notices: Boolean) = whileIssuing(epoch) {
        persist(prefs.edit().putLong("wake_device_registered_at", System.currentTimeMillis())
            .putBoolean("wake_registered_notices", notices))
    }

    private var statusListener: SharedPreferences.OnSharedPreferenceChangeListener? = null

    internal fun observeStatus(listener: () -> Unit) {
        val observer = SharedPreferences.OnSharedPreferenceChangeListener { _, key ->
            if (key in setOf("locked", "remote_lock_pending", "last_grant", "device_id", "foreground_connection")) {
                listener()
            }
        }
        statusListener = observer
        prefs.registerOnSharedPreferenceChangeListener(observer)
    }

    internal fun rememberGrant() =
        persist(prefs.edit().putString("last_grant", crypto.sealText(
            System.currentTimeMillis().toString(), "last_grant",
        )))

    internal fun lastGrant(): Long? = readSealed("last_grant")?.toLongOrNull()

    fun beginLock() = synchronized(state) {
        if (!paired || remoteLockPending) return@synchronized false
        persist(prefs.edit().putBoolean("locked", true).putBoolean("remote_lock_pending", true)
            .putLong("issuance_epoch", epoch + 1).remove("token_sealed").remove("token_expires")
            .remove("panel_session"))
        true
    }

    internal fun possibleEnable(): Boolean = prefs.getBoolean("enable_uncertain", false)

    internal fun recordControl(signed: JSONObject, enable: Boolean, base: Long): Boolean {
        val history = controlHistory()
        history.append(JSONObject().put("sequence", history.cursor + 1).put("signed", signed))
        val sealed = crypto.sealText(history.encode(), "control_history_sealed")
        return synchronized(state) {
            if (enable && (remoteLockPending || epoch != base)) return@synchronized false
            val edit = prefs.edit().putString("control_history_sealed", sealed).remove("control_sealed")
            if (enable) edit.putBoolean("enable_uncertain", true)
            persist(edit)
            true
        }
    }

    fun confirmControl(epoch: Long, locked: Boolean, receipt: JSONObject? = null) {
        val sealed = receipt?.let {
            val history = controlHistory()
            history.latest().put("receipt", it)
            crypto.sealText(history.encode(), "control_history_sealed")
        }
        synchronized(state) {
            val keepPendingLock = !locked && remoteLockPending
            val edit = prefs.edit().putLong("epoch", epoch)
                .putLong("issuance_epoch", if (keepPendingLock) epoch + 1 else epoch)
                .putBoolean("locked", locked || keepPendingLock)
                .putBoolean("remote_lock_pending", keepPendingLock)
                .remove("token_sealed").remove("token_expires").remove("enable_uncertain")
                .remove("panel_session")
            if (sealed != null) edit.putString("control_history_sealed", sealed).remove("control_sealed")
            persist(edit)
        }
    }

    private fun controlHistory(): VaultHistory {
        val saved = readSealed("control_history_sealed")
        val history = VaultHistory(saved, 64)
        if (saved == null) {
            readSealed("control_sealed")?.let { history.append(JSONObject(it).put("sequence", 1)) }
        }
        return history
    }

    internal fun leaseLedger() = LeaseLedger(
        policy,
        { readSealed("lease_ledger_sealed") },
        { persist(prefs.edit().putString("lease_ledger_sealed", crypto.sealText(it, "lease_ledger_sealed"))) },
    )

    fun finishEnrollment(pending: JSONObject, token: String, expires: Long) = synchronized(state) {
        val request = pending.getJSONObject("request")
        val signed = request.getJSONObject("signed").getJSONObject("body")
        val manifest = request.getJSONObject("manifest")
        val body = manifest.getJSONObject("body")
        val digest = crypto.bodyDigest(body)
        require(exportedEnrollment()?.let(::pendingDigest) == digest) { "Save the recovery kit and receipt first." }
        val genesisEpoch = pending.getLong("epoch")
        require(digest == signed.getString("manifest_digest") &&
            body.getString("vault") == pending.getString("vault") &&
            body.getString("device") == pending.getString("device") &&
            body.getLong("epoch") == genesisEpoch && body.getLong("revision") == 1L &&
            body.has("previous_digest") && body.isNull("previous_digest")) {
            "The enrollment manifest could not be verified."
        }
        require(signed.getString("origin") == pending.getString("origin") &&
            signed.getString("server_kid") == pending.getString("server_kid"))
        finishPairing(pending, manifest, digest, genesisEpoch, token, expires)
    }

    internal fun restoration(): JSONObject? = readSealed("restoration_sealed")?.let(::JSONObject)

    internal fun exportedRestoration(): JSONObject? = restoration()?.takeIf { draft ->
        val digest = VaultWire.digest(draft.getJSONObject("manifest").getJSONObject("body"))
        VaultRecovery.exported(draft, digest)
    }

    internal fun markRestorationExported(digest: String, receiptOnly: Boolean): Boolean = synchronized(state) {
        val draft = restoration() ?: return@synchronized false
        if (VaultWire.digest(draft.getJSONObject("manifest").getJSONObject("body")) != digest) return@synchronized false
        saveRestoration(draft.put(if (receiptOnly) "receipt_digest" else "kit_digest", digest))
        true
    }

    internal fun <T> whileMaintaining(expectedEpoch: Long, action: () -> T): T? = synchronized(state) {
        if (!paired || !recoveryConfirmed || remoteLockPending || epoch != expectedEpoch) null else action()
    }

    internal fun saveRestoration(draft: JSONObject) = synchronized(state) {
        check(!paired && pending() == null)
        persist(prefs.edit().putString("restoration_sealed", crypto.sealText(draft.toString(), "restoration_sealed")))
    }

    internal fun finishRestoration(draft: JSONObject, token: String, expires: Long) = synchronized(state) {
        check(!paired && exportedRestoration()?.toString() == draft.toString())
        val manifest = draft.getJSONObject("manifest")
        val body = manifest.getJSONObject("body")
        val digest = crypto.bodyDigest(body)
        require(body.getString("vault") == draft.getString("vault") &&
            body.getString("device") == draft.getString("device") && body.getLong("epoch") == draft.getLong("epoch"))
        finishPairing(draft, manifest, digest, body.getLong("epoch"), token, expires)
    }

    private fun finishPairing(
        pending: JSONObject, manifest: JSONObject, digest: String, epoch: Long, token: String, expires: Long,
    ) {
        val pin = JSONObject().put("digest", digest).put("manifest", manifest)
        val origin = pending.getString("origin")
        val serverKid = pending.getString("server_kid")
        val serverPublic = pending.optString("server_public")
        require(ShellPolicy.normalizedOrigin(origin) == origin)
        if (serverPublic.isNotEmpty()) {
            require(crypto.signerId(VaultWire.bytes(serverPublic, 65)) == serverKid)
        }
        val pairPins = JSONObject().put("origin", origin).put("server_kid", serverKid)
            .put("server_public", serverPublic)
        persist(prefs.edit().putString("origin", pending.getString("origin"))
            .putString("vault_id", pending.getString("vault"))
            .putString("device_id", pending.getString("device"))
            .putString("server_kid", pending.getString("server_kid"))
            .putString("pair_pins_sealed", crypto.sealText(pairPins.toString(), "pair_pins_sealed"))
            .putBoolean("recovery_confirmed", true).remove("recovery_sealed")
            .putString("manifest_sealed", crypto.sealText(pin.toString(), "manifest_sealed"))
            .putLong("epoch", epoch).putLong("issuance_epoch", epoch).putBoolean("locked", true)
            .putBoolean("remote_lock_pending", false)
            .putString("token_sealed", crypto.sealText(token, "token_sealed")).putLong("token_expires", expires)
            .remove("panel_session").remove("delegate_fingerprint")
            .remove("pending_sealed").remove("restoration_sealed").remove("wake_topic").remove("wake_device_registered_at").remove("last_grant"))
    }

    internal data class ManifestPin(val digest: String, val signed: JSONObject)

    internal fun manifestPin(): ManifestPin? = readSealed("manifest_sealed")?.let {
        val pin = JSONObject(it)
        ManifestPin(pin.getString("digest"), pin.getJSONObject("manifest"))
    }

    internal fun rotation(): JSONObject? = readSealed("rotation_sealed")?.let(::JSONObject)

    internal fun saveRotation(epoch: Long, draft: JSONObject) = synchronized(state) {
        require(paired && recoveryConfirmed && this.epoch == epoch && !remoteLockPending)
        val body = draft.getJSONObject("manifest").getJSONObject("body")
        require(body.getString("previous_digest") == manifestPin()?.digest)
        persist(prefs.edit().putString("rotation_sealed", crypto.sealText(draft.toString(), "rotation_sealed")))
    }

    internal fun markRotationExported(digest: String, receiptOnly: Boolean) = synchronized(state) {
        val draft = rotation() ?: return@synchronized false
        require(VaultWire.digest(draft.getJSONObject("manifest").getJSONObject("body")) == digest)
        val field = if (receiptOnly) "receipt_digest" else "kit_digest"
        persist(prefs.edit().putString("rotation_sealed", crypto.sealText(draft.put(field, digest).toString(), "rotation_sealed")))
        true
    }

    internal fun discardRotation(digest: String) = synchronized(state) {
        val body = checkNotNull(rotation()).getJSONObject("manifest").getJSONObject("body")
        require(VaultWire.digest(body) == digest)
        persist(prefs.edit().remove("rotation_sealed"))
    }

    internal fun finishRotation(digest: String) = synchronized(state) {
        val draft = checkNotNull(rotation())
        val signed = draft.getJSONObject("manifest")
        val body = signed.getJSONObject("body")
        val current = checkNotNull(manifestPin())
        require(VaultWire.digest(body) == digest && body.getString("vault") == vaultId &&
            body.getString("device") == deviceId && body.getLong("epoch") <= epoch &&
            body.getString("previous_digest") == current.digest &&
            body.getLong("revision") == current.signed.getJSONObject("body").getLong("revision") + 1 &&
            VaultRecovery.exported(draft, digest))
        val pin = JSONObject().put("digest", digest).put("manifest", signed)
        persist(prefs.edit().putString("manifest_sealed", crypto.sealText(pin.toString(), "manifest_sealed"))
            .remove("rotation_sealed"))
    }

    fun pending(): JSONObject? = readSealed("pending_sealed", legacy = true)?.let(::JSONObject)

    internal fun recoveryEnrollment(): JSONObject? = pending()?.takeIf { it.optBoolean("confirmed") && !it.has("recovery") }

    internal fun exportedEnrollment(): JSONObject? = recoveryEnrollment()?.takeIf {
        val digest = pendingDigest(it)
        VaultRecovery.exported(it, digest)
    }

    internal fun setPending(value: JSONObject) = synchronized(state) {
        check(!paired && pending() == null && restoration() == null && !value.has("recovery"))
        savePending(value.put("confirmed", true))
    }

    internal fun markRecoveryExported(digest: String, receiptOnly: Boolean): Boolean = synchronized(state) {
        val draft = recoveryEnrollment() ?: return@synchronized false
        if (pendingDigest(draft) != digest) return@synchronized false
        savePending(draft.put(if (receiptOnly) "receipt_digest" else "kit_digest", digest))
        true
    }

    internal fun markPairAttempted(updated: JSONObject): Boolean = synchronized(state) {
        val draft = exportedEnrollment() ?: return@synchronized false
        if (pendingDigest(draft) != pendingDigest(updated)) return@synchronized false
        savePending(updated.put("pair_attempted", true))
        true
    }

    private fun pendingDigest(value: JSONObject): String =
        value.getJSONObject("request").getJSONObject("signed").getJSONObject("body").getString("manifest_digest")

    private fun savePending(value: JSONObject) =
        persist(prefs.edit().putString("pending_sealed", crypto.sealText(value.toString(), "pending_sealed")))

    private fun readSealed(key: String, legacy: Boolean = false): String? =
        crypto.openText(prefs.getString(key, null), key, legacy)

    private fun persist(edit: SharedPreferences.Editor) {
        if (!edit.commit()) throw IOException("Could not save the vault state.")
    }

    internal fun migrateAccessLog() = synchronized(audit) {
        if (legacyLog.isFile) readAccessLog()
    }

    internal fun record(category: String, decision: String, ttl: Int = 0) =
        record(listOf(category), decision, ttl)

    internal fun record(categories: List<String>, decision: String, ttl: Int) = synchronized(audit) {
        val entries = readAccessLog()
        val timestamp = System.currentTimeMillis() / 1000
        for (category in categories) {
            entries.append(accessEntry(timestamp, category, decision, ttl))
        }
        writeAccessLog(entries)
    }

    fun accessLog(cursor: Long): String = synchronized(audit) {
        val entries = readAccessLog()
        JSONObject().put("entries", entries.page(cursor)).put("cursor", entries.cursor).toString()
    }

    private fun accessEntry(at: Long, category: String, decision: String, ttl: Int) =
        JSONObject().put("at", at).put("category", category).put("decision", decision).put("ttl", ttl)

    private fun readAccessLog(): VaultHistory {
        val sealed = try {
            log.readFully().toString(Charsets.UTF_8)
        } catch (_: FileNotFoundException) {
            null
        }
        val entries = VaultHistory(crypto.openText(sealed, "device-access-log"), 256)
        val old = legacyLog
        if (old.isFile) {
            if (sealed == null) {
                old.forEachLine { line ->
                    val item = runCatching { JSONObject(line) }.getOrNull()
                    if (item != null) entries.append(accessEntry(item.optLong("at"), item.optString("what"),
                        item.optString("decision"), 0))
                }
                writeAccessLog(entries)
            }
            if (!old.delete()) throw IOException("Could not remove the previous vault access log.")
        }
        return entries
    }

    private fun writeAccessLog(entries: VaultHistory) {
        val sealed = crypto.sealText(entries.encode(), "device-access-log").toByteArray(Charsets.UTF_8)
        val file = log
        val stream = file.startWrite()
        try {
            stream.write(sealed)
            stream.fd.sync()
            file.finishWrite(stream)
        } catch (error: IOException) {
            file.failWrite(stream)
            throw error
        }
        if (!file.readFully().contentEquals(sealed)) throw IOException("Could not save the vault access log.")
    }

    private companion object {
        val state = Any()
        val audit = Any()
    }
}
