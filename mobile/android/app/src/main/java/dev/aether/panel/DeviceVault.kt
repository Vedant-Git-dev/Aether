package dev.aether.panel

import java.io.IOException
import org.json.JSONObject

/**
 * The phone's side of enrollment, owner consent and controls.
 *
 * Keystore custody: a non-exportable P-256 signer, a non-exportable wrap key
 * and a non-exportable storage key. The device bearer, recovery entropy and
 * any interrupted enrollment are sealed under the storage key. The protected
 * hardware master, the encrypted access log and the native pending verifier
 * belong to the later vault work.
 */
class DeviceVault(private val store: ShellStore, private val crypto: VaultCrypto = VaultCrypto()) {
    private val api = VaultApi(store) { store.token }

    data class Enrollment(
        val origin: String,
        val vaultId: String,
        val ticket: String,
        val serverKid: String,
    )

    fun enrolled(): Boolean = store.paired

    fun statusJson(): String {
        val state =
            when {
                !store.paired -> "unpaired"
                store.locked -> "locked"
                else ->
                    try {
                        val reply = api.get("/api/v1/vault/status", bearer = true)
                        if (reply.code == 200 && reply.body != null) {
                            reply.body.optString("state", "locked")
                        } else {
                            "locked"
                        }
                    } catch (_: Exception) {
                        "offline"
                    }
            }
        return JSONObject()
            .put("paired", store.paired)
            .put("state", state)
            .put("origin", store.origin ?: "")
            .put("epoch", store.epoch)
            .put("locked", store.locked)
            .put("remote_lock_pending", store.remoteLockPending)
            .toString()
    }

    // -- enrollment --------------------------------------------------------

    fun enrol(input: Enrollment): String {
        if (store.paired) throw IllegalStateException("this phone is already paired")
        val origin = ShellPolicy.normalizedOrigin(input.origin)
            ?: throw IllegalArgumentException("the server address must be an https origin")
        val vaultId = decodeField(input.vaultId, VaultCrypto.ID_BYTES, "vault id")
        decodeField(input.ticket, VaultCrypto.NONCE_BYTES, "ticket")
        if (!ShellPolicy.isSignerFingerprint(input.serverKid)) {
            throw IllegalArgumentException("the server key id is not valid")
        }
        val vault = b64u(vaultId)

        val expectedSigner = input.serverKid.trim()
        val existing = store.pending()
        if (existing != null) {
            require(existing.optString("vault") == vault && existing.optString("origin") == origin &&
                existing.optString("server_kid") == expectedSigner) {
                "Finish the interrupted enrollment with its original server and code."
            }
            if (reconcile()) return "Paired. The earlier reply was recovered."
        }
        verifySigner(origin, expectedSigner)
        val pending = existing ?: build(origin, vault, input).also(store::setPending)

        val request = pending.getJSONObject("request")
        val reply = api.postAt(origin, "/api/v1/vault/pair", request)
        if (reply.code == 200 && reply.body != null) {
            finalize(pending, reply.body)
            return "Paired. Enable the vault here before signing the panel in."
        }
        if (reconcile()) {
            return "Paired. The earlier reply was lost; the session was recovered."
        }
        throw trouble(reply)
    }

    /**
     * Recover an enrollment whose response was lost, using the pinned signer
     * and a signed challenge. Never regenerates keys.
     */
    fun reconcile(): Boolean {
        val pending = store.pending() ?: return false
        if (store.paired && store.token != null) return true
        val epoch = pending.optLong("epoch", 1)
        return try {
            val challenge = api.postAt(
                pending.getString("origin"),
                "/api/v1/vault/challenge",
                JSONObject()
                    .put("vault", pending.getString("vault"))
                    .put("device", pending.getString("device"))
                    .put("purpose", "device_session"),
            )
            val raw = challenge.body?.optString("challenge").orEmpty()
            if (challenge.code != 200 || raw.isBlank()) return false
            val body =
                mapOf(
                    "v" to 1,
                    "type" to "device_session",
                    "vault" to pending.getString("vault"),
                    "device" to pending.getString("device"),
                    "epoch" to epoch,
                    "challenge" to raw,
                    "iat" to now(),
                )
            val reply = api.postAt(
                pending.getString("origin"),
                "/api/v1/vault/device-session",
                crypto.envelopeJson(body),
            )
            if (reply.code != 200 || reply.body == null) return false
            finalize(pending, reply.body)
            true
        } catch (_: Exception) {
            false
        }
    }

    /** A fresh device bearer from the pinned signer once the old one lapsed. */
    fun renew(): Boolean {
        if (!store.paired || store.locked) return false
        if (store.tokenExpires > now() + 30 && store.token != null) return true
        return try {
            val challenge = api.post(
                "/api/v1/vault/challenge",
                JSONObject()
                    .put("vault", store.vaultId)
                    .put("device", store.deviceId)
                    .put("purpose", "device_session"),
            )
            val raw = challenge.body?.optString("challenge").orEmpty()
            if (challenge.code != 200 || raw.isBlank()) return false
            val body =
                mapOf(
                    "v" to 1,
                    "type" to "device_session",
                    "vault" to store.vaultId,
                    "device" to store.deviceId,
                    "epoch" to store.epoch,
                    "challenge" to raw,
                    "iat" to now(),
                )
            val reply = api.post("/api/v1/vault/device-session", crypto.envelopeJson(body))
            if (reply.code != 200 || reply.body == null) return false
            store.setSession(reply.body.getString("token"), reply.body.getLong("expires"))
            true
        } catch (_: Exception) {
            false
        }
    }

    private fun build(origin: String, vault: String, input: Enrollment): JSONObject {
        if (!crypto.hasSigner()) crypto.createSigner()
        if (!crypto.hasMaster()) crypto.createMaster()
        val deviceId = crypto.randomBytes(VaultCrypto.ID_BYTES)
        val public = crypto.signerPublic()
        val device = b64u(deviceId)
        val recoveryEntropy = crypto.randomBytes(32)
        val recovery = crypto.recovery(decodeField(vault, VaultCrypto.ID_BYTES, "vault"), recoveryEntropy)
        val keys = VaultCrypto.CATEGORIES.associateWith { crypto.randomBytes(VaultCrypto.KEY_BYTES) }
        val entries =
            VaultCrypto.CATEGORIES.map { category ->
                val header = mapOf("v" to 1, "vault" to vault, "cat" to category, "ver" to 1)
                mapOf(
                    "cat" to category,
                    "ver" to 1,
                    "status" to "active",
                    "wrap" to crypto.wrap(header, keys.getValue(category)),
                    "backup" to
                        crypto.backupWrap(recovery.hpkePublic, header, keys.getValue(category)),
                )
            }
        val manifest =
            mapOf(
                "v" to 1,
                "type" to "manifest",
                "vault" to vault,
                "device" to device,
                "epoch" to 1,
                "revision" to 1,
                "previous_digest" to null,
                "ingress_public" to
                    listOf(
                        mapOf(
                            "ver" to 1,
                            "public" to b64u(crypto.x25519Public(keys.getValue("ingress"))),
                        )
                    ),
                "recovery_public" to b64u(recovery.hpkePublic),
                "recovery_verify" to b64u(recovery.signPublic),
                "entries" to entries,
            )
        val pairBody =
            mapOf(
                "v" to 1,
                "type" to "pair",
                "vault" to vault,
                "device" to device,
                "epoch" to 1,
                "origin" to origin,
                "server_kid" to input.serverKid.trim(),
                "phone_pub" to b64u(public),
                "manifest_digest" to crypto.bodyDigest(manifest),
                "nonce" to b64u(crypto.randomBytes(VaultCrypto.NONCE_BYTES)),
                "iat" to now(),
            )
        val request =
            JSONObject()
                .put("ticket", input.ticket.trim())
                .put("signed", crypto.envelopeJson(pairBody))
                .put("manifest", crypto.envelopeJson(manifest))
        return JSONObject()
            .put("origin", origin)
            .put("vault", vault)
            .put("device", device)
            .put("server_kid", input.serverKid.trim())
            .put("epoch", 1)
            .put("request", request)
            .put("recovery", b64u(recoveryEntropy))
    }

    private fun finalize(pending: JSONObject, reply: JSONObject) {
        store.finishEnrollment(pending, reply.getString("token"), reply.getLong("expires"))
        store.record("paired", "accepted")
    }

    private fun verifySigner(origin: String, expected: String) {
        val reply =
            try {
                api.getAt(origin, "/api/v1/vault/status")
            } catch (error: IOException) {
                throw IllegalStateException("could not reach the server", error)
            }
        if (reply.code != 200) throw IllegalStateException("the server did not answer the setup check")
        val public = decodeField(reply.body?.optString("server_public").orEmpty(), 65, "server key")
        if (public[0] != 4.toByte() || crypto.signerId(public) != expected.trim()) {
            throw IllegalStateException("the server key does not match the enrollment code")
        }
    }

    // -- owner actions -----------------------------------------------------

    fun approveIntent(code: String): String {
        require(store.paired) { "pair this phone first" }
        require(!store.locked) { "the vault is locked on this phone" }
        val trimmed = code.trim()
        require(ShellPolicy.validIntentCode(trimmed)) { "that is not a sign-in code" }
        val body =
            mapOf(
                "v" to 1,
                "type" to "panel_consent",
                "vault" to store.vaultId,
                "device" to store.deviceId,
                "epoch" to store.epoch,
                "intent" to ShellPolicy.intentFromCode(trimmed),
                "challenge_hash" to trimmed,
                "iat" to now(),
            )
        val reply = api.post("/api/v1/vault/panel-consent", crypto.envelopeJson(body))
        if (reply.code != 204) throw trouble(reply)
        store.record("panel sign-in", "approved")
        return "Approved. The panel can open now."
    }

    fun enable(): String {
        require(store.paired) { "pair this phone first" }
        require(!store.remoteLockPending) { "Wait for the server to confirm the lock before enabling." }
        controlReply("enable")
        if (store.remoteLockPending) {
            retryPendingLock()
            return "Locked on this phone."
        }
        renew()
        store.record("enabled", "available")
        return "The vault is open."
    }

    /**
     * Lock is two steps by design: local issuance stops first and durably,
     * then the signed transition is attempted, and an unconfirmed remote
     * side is retried rather than reported as done.
     */
    fun lockLocal() {
        store.beginLock()
        store.record("lock", "local")
    }

    fun lockEverything(): String {
        lockLocal()
        return try {
            controlReply("lock")
            "The vault is locked here and on the server."
        } catch (_: Exception) {
            "Locked on this phone. The server has not confirmed yet; it retries automatically."
        }
    }

    fun retryPendingLock(): String? {
        if (!store.remoteLockPending) return null
        return try {
            controlReply("lock")
            "The server confirmed the lock."
        } catch (_: Exception) {
            null
        }
    }

    fun accessLog(cursor: Int): String = store.accessLog(cursor)

    private fun controlReply(op: String): JSONObject {
        val request =
            JSONObject()
                .put("vault", store.vaultId)
                .put("device", store.deviceId)
                .put("purpose", "control")
        val challenge = api.post("/api/v1/vault/challenge", request)
        val raw = challenge.body?.optString("challenge").orEmpty()
        if (challenge.code != 200 || raw.isBlank()) throw trouble(challenge)
        val body =
            mapOf(
                "v" to 1,
                "type" to "control",
                "vault" to store.vaultId,
                "device" to store.deviceId,
                "epoch" to store.epoch,
                "op" to op,
                "next_epoch" to store.epoch + 1,
                "challenge" to raw,
                "iat" to now(),
            )
        val reply = api.post("/api/v1/vault/control", crypto.envelopeJson(body))
        if (reply.code != 200 || reply.body == null) throw trouble(reply)
        val expectedState = if (op == "lock") "locked" else "available"
        val epoch = reply.body.getLong("epoch")
        require(reply.body.getString("state") == expectedState && epoch == store.epoch + 1) {
            "The server did not confirm the requested transition."
        }
        store.confirmControl(epoch, op == "lock")
        return reply.body
    }

    private fun trouble(reply: VaultApi.Reply): Exception {
        val code = reply.body?.optString("code").orEmpty()
        val text =
            when (code) {
                "conflict" -> "This pairing code was already used. Ask the operator for a new one."
                "bad_signature" -> "The server key does not match the enrollment code."
                "bad_field", "malformed" -> "One of the enrollment values is not valid."
                "rate_limited" -> "Too many attempts. Wait a minute."
                "locked" -> "The vault is locked on the server."
                "stale_generation" -> "That action belongs to an older state. Try again."
                "expired_challenge", "expired_request" -> "The request expired. Try again."
                "unauthorized", "unavailable", "unpaired" -> "The server did not accept this phone."
                else -> "The request failed (${reply.code})."
            }
        return IllegalStateException(text)
    }

    private fun decodeField(value: String, length: Int, where: String): ByteArray {
        val raw =
            runCatching { VaultCrypto.unb64u(value.trim()) }
                .getOrElse { throw IllegalArgumentException("the $where is not base64url") }
        require(raw.size == length) { "the $where has the wrong length" }
        return raw
    }

    private fun b64u(raw: ByteArray): String = VaultCrypto.b64u(raw)

    private fun now(): Long = System.currentTimeMillis() / 1000
}