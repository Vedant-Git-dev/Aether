package dev.aether.panel

import android.content.Context
import java.io.File
import java.io.IOException
import org.json.JSONArray
import org.json.JSONObject

/**
 * App-private shell state: the pinned origin and identifiers, the sealed
 * device bearer, sealed recovery material and any interrupted enrollment,
 * plus the device-local access log. OS backup is disabled for all of it.
 */
class ShellStore(context: Context, private val crypto: VaultCrypto = VaultCrypto()) {
    private val prefs = context.getSharedPreferences("aether-shell", Context.MODE_PRIVATE)
    private val log = File(context.filesDir, "access.log")

    var origin: String?
        get() = prefs.getString("origin", null)
        set(value) = prefs.edit().putString("origin", value).apply()

    var vaultId: String?
        get() = prefs.getString("vault_id", null)
        set(value) = prefs.edit().putString("vault_id", value).apply()

    var deviceId: String?
        get() = prefs.getString("device_id", null)
        set(value) = prefs.edit().putString("device_id", value).apply()

    var serverKid: String?
        get() = prefs.getString("server_kid", null)
        set(value) = prefs.edit().putString("server_kid", value).apply()

    var epoch: Long
        get() = prefs.getLong("epoch", 0L)
        set(value) = prefs.edit().putLong("epoch", value).apply()

    val locked: Boolean
        get() = prefs.getBoolean("locked", true)

    val remoteLockPending: Boolean
        get() = prefs.getBoolean("remote_lock_pending", false)

    val tokenExpires: Long
        get() = prefs.getLong("token_expires", 0)

    val token: String?
        get() = crypto.openText(prefs.getString("token_sealed", null))

    fun setSession(token: String, expires: Long) {
        persist(prefs.edit().putString("token_sealed", crypto.sealText(token))
            .putLong("token_expires", expires))
    }

    @Synchronized
    fun beginLock() {
        persist(prefs.edit().putBoolean("locked", true).putBoolean("remote_lock_pending", true)
            .remove("token_sealed").remove("token_expires"))
    }

    @Synchronized
    fun confirmControl(epoch: Long, locked: Boolean) {
        val keepPendingLock = !locked && remoteLockPending
        persist(prefs.edit().putLong("epoch", epoch).putBoolean("locked", locked || keepPendingLock)
            .putBoolean("remote_lock_pending", keepPendingLock)
            .remove("token_sealed").remove("token_expires"))
    }

    fun finishEnrollment(pending: JSONObject, token: String, expires: Long) {
        persist(prefs.edit().putString("origin", pending.getString("origin"))
            .putString("vault_id", pending.getString("vault"))
            .putString("device_id", pending.getString("device"))
            .putString("server_kid", pending.getString("server_kid"))
            .putString("recovery_sealed", crypto.sealText(pending.getString("recovery")))
            .putLong("epoch", pending.getLong("epoch")).putBoolean("locked", true)
            .putBoolean("remote_lock_pending", false)
            .putString("token_sealed", crypto.sealText(token)).putLong("token_expires", expires)
            .remove("pending_sealed"))
    }

    private fun persist(edit: android.content.SharedPreferences.Editor) {
        if (!edit.commit()) throw IOException("Could not save the vault state.")
    }

    var recovery: String?
        get() = crypto.openText(prefs.getString("recovery_sealed", null))
        set(value) = putSealed("recovery_sealed", value)

    fun pending(): JSONObject? =
        crypto.openText(prefs.getString("pending_sealed", null))?.let {
            runCatching { JSONObject(it) }.getOrNull()
        }

    fun setPending(value: JSONObject?) = putSealed("pending_sealed", value?.toString())

    private fun putSealed(key: String, value: String?) {
        val edit = prefs.edit()
        if (value == null) edit.remove(key) else edit.putString(key, crypto.sealText(value))
        persist(edit)
    }

    val paired: Boolean
        get() = !vaultId.isNullOrBlank() && !deviceId.isNullOrBlank() && !origin.isNullOrBlank()

    fun clear() {
        prefs.edit().clear().apply()
        log.delete()
    }

    /** One line per owner action: when, what, the decision and the epoch. */
    fun record(what: String, decision: String) {
        val entry = JSONObject()
            .put("at", System.currentTimeMillis() / 1000)
            .put("what", what)
            .put("decision", decision)
            .put("epoch", epoch)
        log.appendText(entry.toString() + "\n")
    }

    fun accessLog(cursor: Int): String {
        if (!log.isFile) return JSONArray().toString()
        val lines = log.readLines()
        val start = cursor.coerceIn(0, lines.size)
        val out = JSONArray()
        for (index in start until lines.size) {
            try {
                out.put(JSONObject(lines[index]))
            } catch (_: Exception) {
                /* a torn line is skipped, never shown raw */
            }
        }
        return JSONObject().put("entries", out).put("cursor", lines.size).toString()
    }
}