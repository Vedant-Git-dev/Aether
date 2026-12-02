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
    val locked: Boolean get() = prefs.getBoolean("locked", true)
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

    internal var foregroundConnection: Boolean
        get() = prefs.getBoolean("foreground_connection", false)
        set(value) { persist(prefs.edit().putBoolean("foreground_connection", value)) }

    internal fun wakeTopic(): String? = readSealed("wake_topic")
    internal fun storeWakeTopic(topic: String) =
        persist(prefs.edit().putString("wake_topic", crypto.sealText(topic, "wake_topic")))

    internal val wakeRegisteredAt: Long get() = prefs.getLong("wake_registered_at", 0)

    internal fun expireWakeRegistration() = synchronized(state) {
        persist(prefs.edit().remove("wake_registered_at"))
    }

    internal fun confirmWakeRegistration(epoch: Long) = whileIssuing(epoch) {
        persist(prefs.edit().putLong("wake_registered_at", System.currentTimeMillis()))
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
            .putLong("issuance_epoch", epoch + 1).remove("token_sealed").remove("token_expires"))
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
        val genesisEpoch = pending.getLong("epoch")
        require(digest == signed.getString("manifest_digest") &&
            body.getString("vault") == pending.getString("vault") &&
            body.getString("device") == pending.getString("device") &&
            body.getLong("epoch") == genesisEpoch && body.getLong("revision") == 1L &&
            body.has("previous_digest") && body.isNull("previous_digest")) {
            "The enrollment manifest could not be verified."
        }
        val pin = JSONObject().put("digest", digest).put("manifest", manifest)
        val origin = pending.getString("origin")
        val serverKid = pending.getString("server_kid")
        val serverPublic = pending.optString("server_public")
        require(ShellPolicy.normalizedOrigin(origin) == origin &&
            signed.getString("origin") == origin && signed.getString("server_kid") == serverKid)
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
            .putString("recovery_sealed", crypto.sealText(pending.getString("recovery"), "recovery_sealed"))
            .putString("manifest_sealed", crypto.sealText(pin.toString(), "manifest_sealed"))
            .putLong("epoch", genesisEpoch).putLong("issuance_epoch", genesisEpoch).putBoolean("locked", true)
            .putBoolean("remote_lock_pending", false)
            .putString("token_sealed", crypto.sealText(token, "token_sealed")).putLong("token_expires", expires)
            .remove("pending_sealed").remove("wake_topic").remove("wake_registered_at").remove("last_grant"))
    }

    internal data class ManifestPin(val digest: String, val signed: JSONObject)

    internal fun manifestPin(): ManifestPin? = readSealed("manifest_sealed")?.let {
        val pin = JSONObject(it)
        ManifestPin(pin.getString("digest"), pin.getJSONObject("manifest"))
    }

    fun pending(): JSONObject? = readSealed("pending_sealed", legacy = true)?.let(::JSONObject)

    fun setPending(value: JSONObject) =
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
