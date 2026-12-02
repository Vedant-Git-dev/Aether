package dev.aether.panel

import android.os.SystemClock
import java.io.IOException
import java.security.GeneralSecurityException
import java.util.concurrent.atomic.AtomicReference
import org.json.JSONObject

/** The phone's native enrollment, controls and local key issuance boundary. */
class DeviceVault(private val store: ShellStore, private val crypto: VaultCrypto = store.crypto) {
    private val api = VaultApi({ store.origin }, { store.token })
    private val exchange by lazy {
        val ledger = store.leaseLedger()
        LeaseExchange(
            policy = store.policy,
            consume = { marker, stamp ->
                issuanceCall.get()?.whileLive {
                    store.whileIssuing(marker.epoch) { ledger.consume(marker, stamp) }
                }
            },
            clock = ::leaseTime,
            active = ::issuing,
            fetch = ::fetchPending,
            verify = ::verifyPending,
            record = { request, decision ->
                store.record(request.refs.map(VaultKeyRef::category).distinct(), decision, request.ttl)
            },
            prepare = ::prepareGrant,
            deny = { request, reason, at -> crypto.signedBytes(request.denial(at, reason)) },
            post = { epoch, path, bytes, live ->
                val call = issuanceCall.get()
                val accepted = call != null && api.callback(path, bytes, call) { issuing(epoch) && live() }.code == 204
                if (accepted && path.endsWith("/grant")) runCatching { store.rememberGrant() }
                accepted
            },
        )
    }

    /** One native fetch. Wake delivery and scheduling are independent of the request contents. */
    internal fun processPending(call: VaultApi.Call = VaultApi.Call()): LeaseExchange.Poll {
        if (!issuanceCall.compareAndSet(null, call)) return LeaseExchange.Poll.BUSY
        return try {
            val epoch = store.issuanceEpoch()
            when {
                !call.live() || !issuing(epoch) -> LeaseExchange.Poll.IDLE
                !renew() -> LeaseExchange.Poll.RETRY
                else -> exchange.poll(epoch, call::live)
            }
        } finally {
            issuanceCall.compareAndSet(call, null)
        }
    }

    private fun issuing(epoch: Long): Boolean = store.whileIssuing(epoch) { true } == true

    private fun leaseTime(): LeaseExchange.Time {
        val millis = System.currentTimeMillis()
        return LeaseExchange.Time(
            millis / 1000, LeaseLedger.Stamp(store.bootCount(), SystemClock.elapsedRealtime()),
            SystemClock.uptimeMillis(), millis,
        )
    }

    private fun fetchPending(epoch: Long): JSONObject? {
        val call = issuanceCall.get() ?: return null
        val reply = api.pending(call) { issuing(epoch) }
        return when (reply.code) {
            204 -> null
            200 -> checkNotNull(reply.body)
            else -> {
                if (reply.code == 401) store.expireSession(epoch)
                throw trouble(reply)
            }
        }
    }

    internal fun registerPush(epoch: Long, topic: String, call: VaultApi.Call): Boolean {
        if (!call.live() || !issuing(epoch) || !renew()) return false
        val vault = checkNotNull(store.vaultId)
        val device = checkNotNull(store.deviceId)
        val challenge = api.post(
            "/api/v1/vault/challenge",
            JSONObject().put("vault", vault).put("device", device).put("purpose", "push_registration"),
        )
        val body = mapOf(
            "v" to 1, "type" to "push_registration", "vault" to vault, "device" to device,
            "epoch" to epoch, "challenge" to readChallenge(challenge), "iat" to now(),
            "provider" to "fcm", "registration" to topic,
        )
        return api.registerPush(crypto.signedBytes(body), call) { issuing(epoch) }.code == 204
    }

    private fun verifyPending(envelope: JSONObject): LeaseRequest {
        val kid = checkNotNull(store.serverKid())
        val public = VaultWire.bytes(checkNotNull(store.serverPublic()), 65)
        val request = VaultWire.request(VaultWire.verify(envelope, public, kid))
        require(request.matches(store.vaultId, store.deviceId, store.epoch))
        return request
    }

    private fun prepareGrant(request: LeaseRequest, at: Long): ByteArray? {
        if (!store.useCases.permits(request.operation, request.useCase, request.refs)) {
            throw LeaseExchange.Denied("bad_scope")
        }
        val call = issuanceCall.get() ?: return null
        if (!call.live()) return null
        val pin = store.whileIssuing(request.epoch, store::manifestPin) ?: return null
        if (pin.digest != request.manifest) throw LeaseExchange.Denied("manifest")
        val header = request.grantHeader(b64u(crypto.randomBytes(VaultCrypto.ID_BYTES)), at)
        return try {
            val context = VaultCrypto.grantContext(request.recipient)
            val grant = prepareIssuance(
                request.epoch, request.manifest, request.refs, request.ttl, request.operation, call::live,
            ) { keys ->
                val box = VaultCrypto.grantBox(context, header, request.refs, keys)
                crypto.signedBytes(header + ("box" to box))
            }
            if (grant == null && issuing(request.epoch)) throw LeaseExchange.Denied("unavailable")
            grant
        } catch (error: GeneralSecurityException) {
            throw LeaseExchange.Denied("unavailable")
        } catch (error: IllegalArgumentException) {
            throw LeaseExchange.Denied("unavailable")
        } catch (error: IllegalStateException) {
            throw LeaseExchange.Denied("unavailable")
        }
    }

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
            .put("state", if (store.paired && store.locked) "locked" else state)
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
        val serverPublic = verifySigner(origin, expectedSigner)
        val pending = (existing ?: buildGenesis(origin, vault, input.ticket.trim(), expectedSigner))
            .put("server_public", b64u(serverPublic)).also(store::setPending)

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
        if (store.paired) return true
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
            val raw = readChallenge(challenge)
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
        val epoch = store.epoch
        return try {
            if (store.tokenExpires > now() + 30 && store.token != null) return true
            val reply = deviceSession(epoch)
            if (reply.code != 200 || reply.body == null) return false
            val (token, expires) = readSession(reply.body)
            store.setSession(epoch, token, expires)
        } catch (_: Exception) {
            false
        }
    }

    private fun deviceSession(epoch: Long): VaultApi.Reply {
        val vault = checkNotNull(store.vaultId)
        val device = checkNotNull(store.deviceId)
        val challenge = api.post(
            "/api/v1/vault/challenge",
            JSONObject().put("vault", vault).put("device", device).put("purpose", "device_session"),
        )
        val body = mapOf(
            "v" to 1, "type" to "device_session", "vault" to vault, "device" to device,
            "epoch" to epoch, "challenge" to readChallenge(challenge), "iat" to now(),
        )
        return api.post("/api/v1/vault/device-session", crypto.envelopeJson(body))
    }

    private fun controlSession(base: Long): String {
        var reply = deviceSession(base)
        if (stale(reply) && store.possibleEnable() && !store.remoteLockPending) {
            reply = deviceSession(base + 1)
        }
        if (reply.code != 200 || reply.body == null) throw trouble(reply)
        return readSession(checkNotNull(reply.body)).first
    }

    private fun stale(reply: VaultApi.Reply): Boolean =
        reply.code == 409 && reply.body?.optString("code") == "stale_generation"

    internal fun buildGenesis(origin: String, vault: String, ticket: String, serverKid: String): JSONObject {
        crypto.ensureCustody()
        val deviceId = crypto.randomBytes(VaultCrypto.ID_BYTES)
        val public = crypto.signerPublic()
        val device = b64u(deviceId)
        val recoveryEntropy = crypto.randomBytes(32)
        val keys = VaultCrypto.CATEGORIES.associateWith { crypto.randomBytes(VaultCrypto.KEY_BYTES) }
        try {
            val recovery = VaultCrypto.recovery(decodeField(vault, VaultCrypto.ID_BYTES, "vault"), recoveryEntropy)
            val entries = keys.map { (category, key) ->
                val header = wrapHeader(vault, VaultKeyRef(category, 1))
                mapOf(
                    "cat" to category,
                    "ver" to 1,
                    "status" to "active",
                    "wrap" to crypto.wrap(header, key),
                    "backup" to crypto.backupWrap(recovery.hpkePublic, header, key),
                )
            }
            val manifest = mapOf(
                "v" to 1,
                "type" to "manifest",
                "vault" to vault,
                "device" to device,
                "epoch" to 1,
                "revision" to 1,
                "previous_digest" to null,
                "ingress_public" to listOf(
                    mapOf("ver" to 1, "public" to b64u(crypto.x25519Public(keys.getValue("ingress")))),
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
                    "server_kid" to serverKid,
                    "phone_pub" to b64u(public),
                    "manifest_digest" to crypto.bodyDigest(manifest),
                    "nonce" to b64u(crypto.randomBytes(VaultCrypto.NONCE_BYTES)),
                    "iat" to now(),
                )
            val request =
                JSONObject()
                    .put("ticket", ticket)
                    .put("signed", crypto.envelopeJson(pairBody))
                    .put("manifest", crypto.envelopeJson(manifest))
            return JSONObject()
                .put("origin", origin)
                .put("vault", vault)
                .put("device", device)
                .put("server_kid", serverKid)
                .put("epoch", 1)
                .put("request", request)
                .put("recovery", b64u(recoveryEntropy))
        } finally {
            keys.values.forEach { it.fill(0) }
            recoveryEntropy.fill(0)
        }
    }

    private fun wrapHeader(vault: String, ref: VaultKeyRef): Map<String, Any> =
        mapOf("v" to 1, "vault" to vault, "cat" to ref.category, "ver" to ref.version)

    /**
     * For an already admitted request, use only local pinned wraps. The encoder runs off the
     * state lock and returns an encrypted result. A concurrent local lock discards that result.
     */
    internal fun prepareIssuance(
        epoch: Long,
        manifestDigest: String,
        refs: List<VaultKeyRef>,
        ttl: Int,
        operation: String = "panel_read",
        live: () -> Boolean = { true },
        encrypt: (List<ByteArray>) -> ByteArray,
    ): ByteArray? {
        if (!live()) return null
        val pin = store.whileIssuing(epoch, store::manifestPin) ?: return null
        if (pin.digest != manifestDigest) return null
        store.policy.checkTtl(ttl)
        require(refs.isNotEmpty() && refs == refs.distinct().sortedWith(
            compareBy(VaultKeyRef::category, VaultKeyRef::version),
        )) { "The requested vault keys must be in canonical order." }

        val deviceSigner = crypto.signerPublic()
        val body = VaultWire.verify(pin.signed, deviceSigner, crypto.signerId(deviceSigner))
        val vaultId = store.vaultId ?: return null
        if (crypto.bodyDigest(body) != pin.digest || body.getString("vault") != vaultId ||
            body.getString("device") != store.deviceId ||
            body.getLong("revision") != 1L || !body.has("previous_digest") || !body.isNull("previous_digest")
        ) return null
        val entries = body.getJSONArray("entries")
        val wraps = (0 until entries.length()).map(entries::getJSONObject).filter { entry ->
            val status = entry.getString("status")
            status == "active" || status == "read_only" && operation in setOf("drain", "panel_read")
        }.associate { entry ->
            VaultKeyRef(entry.getString("cat"), entry.getLong("ver")) to entry.getJSONObject("wrap")
        }
        if (!wraps.keys.containsAll(refs) || body.has("historical_lookups")) return null

        val keys = mutableListOf<ByteArray>()
        try {
            crypto.requireCustody()
            for (ref in refs) {
                val key = store.whileIssuing(epoch) {
                    if (!live()) return@whileIssuing null
                    crypto.openWrap(wrapHeader(vaultId, ref), wraps.getValue(ref))
                } ?: return null
                keys.add(key)
            }
            if (!live()) return null
            val result = encrypt(keys)
            return store.whileIssuing(epoch) { result.takeIf { live() } }
        } finally {
            keys.forEach { it.fill(0) }
        }
    }

    private fun finalize(pending: JSONObject, reply: JSONObject) {
        val (token, expires) = readSession(reply)
        store.finishEnrollment(pending, token, expires)
        audit("pairing", "accepted")
    }

    private fun verifySigner(origin: String, expected: String): ByteArray {
        val reply =
            try {
                api.getAt(origin, "/api/v1/vault/status")
            } catch (error: IOException) {
                throw IllegalStateException("could not reach the server", error)
            }
        if (reply.code != 200) throw IllegalStateException("the server did not answer the setup check")
        val public = decodeField(reply.body?.optString("server_public").orEmpty(), 65, "server key")
        if (crypto.signerId(public) != expected.trim()) {
            throw IllegalStateException("the server key does not match the enrollment code")
        }
        VaultWire.publicKey(public)
        return public
    }

    // -- owner actions -----------------------------------------------------

    internal fun approveIntent(code: String, epoch: Long): String {
        require(store.paired) { "pair this phone first" }
        check(issuing(epoch)) { "The vault is locked on this phone." }
        val trimmed = code.trim()
        require(ShellPolicy.validIntentCode(trimmed)) { "that is not a sign-in code" }
        val call = VaultApi.Call()
        check(consentCall.compareAndSet(null, call)) { "A sign-in approval is already in progress." }
        try {
            check(issuing(epoch)) { "The vault is locked on this phone." }
            val body = mapOf(
                "v" to 1, "type" to "panel_consent", "vault" to store.vaultId, "device" to store.deviceId,
                "epoch" to epoch, "intent" to ShellPolicy.intentFromCode(trimmed),
                "challenge_hash" to trimmed, "iat" to now(),
            )
            val reply = api.consent(crypto.signedBytes(body), call) { issuing(epoch) }
            if (reply.code != 204) throw trouble(reply)
            audit("panel sign-in", "approved")
            return "Approved. The panel can open now."
        } finally {
            consentCall.compareAndSet(call, null)
        }
    }

    fun enable(): String {
        require(store.paired) { "pair this phone first" }
        crypto.requireCustody()
        controlReply("enable")
        if (store.remoteLockPending) {
            retryPendingLock()
            return "Locked on this phone."
        }
        renew()
        audit("vault control", "enabled")
        return "The vault is open."
    }

    /**
     * Lock is two steps by design: local issuance stops first and durably,
     * then the signed transition is attempted, and an unconfirmed remote
     * side is retried rather than reported as done.
     */
    fun lockLocal(): Boolean {
        return try {
            store.beginLock()
        } finally {
            if (store.locked) {
                runCatching { issuanceCall.get()?.cancel() }
                runCatching { enableCall.get()?.cancel() }
                runCatching { consentCall.get()?.cancel() }
                exchange.cancel()
            }
        }
    }

    internal fun recordLocalLock() = audit("vault control", "locked")

    private fun audit(category: String, decision: String) {
        runCatching { store.record(category, decision) }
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

    fun accessLog(cursor: Long): String = store.accessLog(cursor)

    private fun controlReply(op: String) = synchronized(controls) {
        if (op == "lock") {
            if (store.remoteLockPending) {
                check(transitionLock(store.epoch, store.possibleEnable()) { sendControl(op, it) }) {
                    "The server did not confirm the lock."
                }
            }
        } else {
            check(!store.remoteLockPending && sendControl(op, store.epoch)) {
                "The server did not confirm the enable request."
            }
        }
    }

    private fun sendControl(op: String, baseEpoch: Long): Boolean {
        val vault = checkNotNull(store.vaultId)
        val device = checkNotNull(store.deviceId)
        val enabling = op == "enable"
        val session = if (enabling) controlSession(baseEpoch) else null
        val request = JSONObject().put("vault", vault).put("device", device).put("purpose", "control")
        val raw = readChallenge(api.post("/api/v1/vault/challenge", request))
        val body = VaultWire.control(vault, device, baseEpoch, op, raw, now())
        val signed = crypto.signedBytes(body)
        if (!store.recordControl(VaultWire.parse(signed.toString(Charsets.UTF_8)), enabling, baseEpoch)) return false
        val call = if (enabling) VaultApi.Call() else null
        if (call != null) check(enableCall.compareAndSet(null, call))
        val reply = try {
            api.control(signed, session, call) { !enabling || !store.remoteLockPending && store.epoch == baseEpoch }
        } finally {
            if (call != null) enableCall.compareAndSet(call, null)
        }
        val receipt = reply.body
        if (stale(reply)) return false
        if (reply.code != 200 || receipt == null) throw trouble(reply)
        VaultWire.exact(receipt, setOf("state", "epoch"))
        val expectedState = if (enabling) "available" else "locked"
        val epoch = VaultWire.number(receipt, "epoch", 1)
        require(receipt.getString("state") == expectedState && epoch == baseEpoch + 1) {
            "The server did not confirm the requested transition."
        }
        store.confirmControl(epoch, !enabling, receipt)
        return true
    }

    private fun readChallenge(reply: VaultApi.Reply): String {
        val body = reply.body
        if (reply.code != 200 || body == null) throw trouble(reply)
        VaultWire.exact(body, setOf("challenge", "expires"))
        val now = now()
        require(VaultWire.number(body, "expires") in (now + 1)..(now + store.policy.challengeSeconds + store.policy.clockSkew))
        return body.getString("challenge").also { VaultWire.bytes(it, 32) }
    }

    private fun readSession(body: JSONObject): Pair<String, Long> {
        VaultWire.exact(body, setOf("token", "expires"))
        val token = body.getString("token")
        VaultWire.bytes(token, 32)
        val expires = VaultWire.number(body, "expires")
        val now = now()
        require(expires in (now + 1)..(now + store.policy.deviceSessionSeconds + store.policy.clockSkew))
        return token to expires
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

    internal companion object {
        private val controls = Any()
        private val issuanceCall = AtomicReference<VaultApi.Call?>()
        private val enableCall = AtomicReference<VaultApi.Call?>()
        private val consentCall = AtomicReference<VaultApi.Call?>()

        fun transitionLock(base: Long, possibleEnable: Boolean, transition: (Long) -> Boolean): Boolean =
            transition(base) || possibleEnable && transition(base + 1)
    }
}
