package dev.aether.panel

import android.os.SystemClock
import java.io.IOException
import java.security.GeneralSecurityException
import java.util.concurrent.atomic.AtomicReference
import org.json.JSONObject

/** The phone's native enrollment, controls and local key issuance boundary. */
class DeviceVault(private val store: ShellStore, private val crypto: VaultCrypto = store.crypto) {
    private val api = VaultApi({ store.origin }, { store.token })
    private var batchedPending = false
    private val ledger by lazy { store.leaseLedger() }
    private val exchange by lazy {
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
                val reply = call?.let { api.callback(path, bytes, it) { issuing(epoch) && live() } }
                if (reply?.code == 204 && path.endsWith("/grant")) runCatching { store.rememberGrant() }
                reply?.leaseCallbackSettled() == true
            },
            postBatch = { epoch, bodies, live ->
                val call = checkNotNull(issuanceCall.get())
                val reply = api.callbacks(bodies, call) { issuing(epoch) && live() }
                val settled = reply.body?.optJSONArray("settled")
                if (reply.code == 200 && settled?.length() == bodies.size) {
                    if (reply.body.optBoolean("granted")) runCatching { store.rememberGrant() }
                    List(bodies.size) { settled.getBoolean(it) }
                } else List(bodies.size) { false }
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
                !renew(call) -> LeaseExchange.Poll.RETRY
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

    private fun fetchPending(epoch: Long, skip: String?): List<JSONObject> {
        val call = issuanceCall.get() ?: return emptyList()
        val reply = api.pending(call, skip, warm = batchedPending && call.followUpPoll) { issuing(epoch) }
        return when (reply.code) {
            204 -> emptyList()
            200 -> {
                val body = checkNotNull(reply.body)
                val requests = body.optJSONArray("requests")
                batchedPending = requests != null
                if (requests == null) listOf(body) else {
                    require(requests.length() in 1..6)
                    List(requests.length()) { requests.getJSONObject(it) }
                }
            }
            else -> {
                if (reply.code == 401) store.expireSession(epoch)
                throw trouble(reply)
            }
        }
    }

    internal fun registerPush(
        epoch: Long, target: String, notices: Boolean, call: VaultApi.Call, direct: Boolean = false,
    ): Int {
        if (!call.live() || !issuing(epoch) || !renew(call)) return 0
        val vault = checkNotNull(store.vaultId)
        val device = checkNotNull(store.deviceId)
        val challenge = api.post(
            "/api/v1/vault/challenge",
            JSONObject().put("vault", vault).put("device", device).put("purpose", "push_registration"),
            call = call,
        )
        val body = mapOf(
            "v" to 1, "type" to "push_registration", "vault" to vault, "device" to device,
            "epoch" to epoch, "challenge" to readChallenge(challenge), "iat" to now(),
            "registration" to target,
        )
        fun publish(provider: String) = api.registerPush(
            crypto.signedBytes(body + ("provider" to provider)), call,
        ) { issuing(epoch) }.code
        if (direct) return publish(if (notices) "fcm-device-notify" else "fcm-device")
        if (!notices) return publish("fcm")
        val code = publish("fcm-notify")
        return if (code == 400) publish("fcm") else code
    }

    private fun verifyPending(envelope: JSONObject): LeaseRequest {
        val kid = checkNotNull(store.serverKid())
        val public = VaultWire.bytes(checkNotNull(store.serverPublic()), 65)
        val request = VaultWire.request(VaultWire.verify(envelope, public, kid))
        require(request.matches(store.vaultId, store.deviceId, store.epoch))
        return request
    }

    private fun prepareGrant(request: LeaseRequest, at: Long): ByteArray? {
        if (request.operation == "maintenance" || !store.useCases.permits(request.operation, request.useCase, request.refs)) {
            throw LeaseExchange.Denied("bad_scope")
        }
        val call = issuanceCall.get() ?: return null
        if (!call.live()) return null
        val pin = store.whileIssuing(request.epoch, store::manifestPin) ?: return null
        if (pin.digest != request.manifest) throw LeaseExchange.Denied("manifest")
        if (request.operation == "credential_write") {
            val consent = credentialConsent.getAndSet(null)
            if (consent == null || consent.first != request.epoch ||
                SystemClock.elapsedRealtime() >= consent.second
            ) throw LeaseExchange.Denied("user_required")
        }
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

    /**
     * Arm one credential save. Every credential write — a bot token, a
     * provider key, the first model — is a raw secret being stored, so each
     * one is opened by the owner here and not by the server asking twice.
     * The window is short by design: the save has to follow the tap.
     */
    internal fun approveCredentialSave(epoch: Long): Boolean =
        store.whileIssuing(epoch) {
            credentialConsent.set(epoch to SystemClock.elapsedRealtime() + 60_000)
            audit("credential save", "approved")
            true
        } == true

    internal data class MigrationPin(val origin: String, val kid: String, val task: String)

    private fun migrationLive(epoch: Long): Boolean =
        store.whileMaintaining(epoch) { store.locked && store.rotation() == null } == true

    internal fun approveMigration(pin: MigrationPin, call: VaultApi.Call) {
        val epoch = store.epoch
        fun live() = call.live() && migrationLive(epoch)
        require(live() && pin.origin != store.origin)
        val reply = api.migrationRequest(pin.origin, pin.task, call, ::live)
        require(reply.code == 200)
        val grant = migrationGrant(pin, checkNotNull(reply.body), call)
        require(api.migrationGrant(pin.origin, grant, call, ::live).code == 204)
        audit("migration", "accepted")
    }

    internal fun migrationGrant(pin: MigrationPin, wire: JSONObject, call: VaultApi.Call): ByteArray {
        require(ShellPolicy.normalizedOrigin(pin.origin) == pin.origin && pin.origin != store.origin)
        require(pin.kid != store.serverKid())
        VaultWire.bytes(pin.task, 16)
        VaultWire.exact(wire, setOf("signer", "request"))
        val signer = VaultWire.bytes(wire.getString("signer"), 65)
        val request = VaultWire.request(VaultWire.verify(wire.getJSONObject("request"), signer, pin.kid))
        require(request.operation == "maintenance" && request.useCase == "vault.migration")
        require(request.identity["task"] == pin.task)
        require(request.identity["nonce"] == VaultWire.digest(listOf(pin.origin, request.identity["boot"], pin.task)))
        require(request.refs.all { it.category != "ingress" })
        val pinManifest = checkNotNull(store.manifestPin())
        require(request.manifest == pinManifest.digest && request.matches(store.vaultId, store.deviceId, store.epoch))
        val deviceSigner = crypto.signerPublic()
        val body = VaultWire.verify(pinManifest.signed, deviceSigner, crypto.signerId(deviceSigner))
        require(VaultWire.digest(body) == pinManifest.digest && body.getLong("revision") == 1L)
        val entries = body.getJSONArray("entries")
        val wraps = (0 until entries.length()).map(entries::getJSONObject)
            .filter { it.getString("status") == "active" }
            .associate { VaultKeyRef(it.getString("cat"), it.getLong("ver")) to it.getJSONObject("wrap") }
        require(wraps.keys.containsAll(request.refs))
        val received = leaseTime()
        fun live(): Boolean {
            val current = leaseTime()
            return call.live() && migrationLive(request.epoch) && current.continuesFrom(received) &&
                request.fresh(current.wall, store.policy) && current.wall < request.expires(received.wall)
        }
        store.policy.checkTtl(request.ttl)
        require(call.whileLive {
            store.whileMaintaining(request.epoch) {
                check(live())
                ledger.consume(request.marker, received.stamp)
            }
        } == LeaseLedger.Result.ACCEPTED)
        val keys = mutableListOf<ByteArray>()
        try {
            for (ref in request.refs) {
                keys.add(checkNotNull(call.whileLive {
                    store.whileMaintaining(request.epoch) {
                        check(live())
                        crypto.openWrap(wrapHeader(checkNotNull(store.vaultId), ref), wraps.getValue(ref))
                    }
                }))
            }
            val header = request.grantHeader(b64u(crypto.randomBytes(VaultCrypto.ID_BYTES)), received.wall)
            val box = VaultCrypto.grantBox(VaultCrypto.grantContext(request.recipient), header, request.refs, keys)
            return checkNotNull(call.whileLive {
                store.whileMaintaining(request.epoch) {
                    check(live())
                    crypto.signedBytes(header + ("box" to box))
                }
            })
        } finally {
            keys.forEach { it.fill(0) }
        }
    }

    data class Enrollment(
        val origin: String,
        val vaultId: String,
        val ticket: String,
        val serverKid: String,
        val serverPublic: String? = null,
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

    internal fun verifyEnrollment(input: Enrollment, call: VaultApi.Call): Enrollment {
        check(!store.paired && store.pending() == null && store.restoration() == null)
        val origin = ShellPolicy.normalizedOrigin(input.origin)
            ?: throw IllegalArgumentException("Enter a valid HTTPS server address.")
        val vault = b64u(decodeField(input.vaultId, VaultCrypto.ID_BYTES, "vault id"))
        decodeField(input.ticket, VaultCrypto.NONCE_BYTES, "ticket")
        val kid = input.serverKid.trim()
        require(ShellPolicy.isSignerFingerprint(kid)) { "Enter a valid server key ID." }
        val serverPublic = verifySigner(origin, kid, call)
        return Enrollment(origin, vault, input.ticket.trim(), kid, b64u(serverPublic))
    }

    internal fun prepareEnrollment(input: Enrollment, entropy: ByteArray, call: VaultApi.Call) {
        check(call.live())
        val draft = buildGenesis(input.origin, input.vaultId, input.ticket, input.serverKid, entropy)
            .put("server_public", checkNotNull(input.serverPublic))
        kitFor(draft).verifyDeviceWraps(entropy, crypto)
        check(call.whileLive { store.setPending(draft); true } == true)
    }

    internal fun recoveryKit(): VaultRecovery.Kit {
        if (!store.paired) return kitFor(checkNotNull(store.recoveryEnrollment()))
        check(store.recoveryConfirmed) { "This enrollment has no verified recovery kit." }
        val pin = checkNotNull(store.manifestPin())
        return VaultRecovery.create(checkNotNull(store.origin), checkNotNull(store.serverKid()),
            crypto.signerPublic(), pin.signed).also { check(it.receipt.digest == pin.digest) }
    }

    private fun kitFor(draft: JSONObject): VaultRecovery.Kit = VaultRecovery.create(
        draft.getString("origin"), draft.getString("server_kid"), crypto.signerPublic(),
        draft.getJSONObject("request").getJSONObject("manifest"),
    )

    internal fun enrol(replacementTicket: String, call: VaultApi.Call): String {
        check(!store.paired)
        val pending = checkNotNull(store.exportedEnrollment()) { "Save and verify the recovery kit and receipt first." }
        if (reconcile(call)) return "Paired. The earlier reply was recovered."
        val origin = pending.getString("origin")
        val serverPublic = verifySigner(origin, pending.getString("server_kid"), call)
        val request = pending.getJSONObject("request")
        val ticket = replacementTicket.trim().ifEmpty { request.getString("ticket") }
        decodeField(ticket, VaultCrypto.NONCE_BYTES, "ticket")
        val original = request.getJSONObject("signed").getJSONObject("body")
        val fields = original.keys().asSequence().associateWith(original::get)
        val refreshed = fields + ("nonce" to b64u(crypto.randomBytes(VaultCrypto.NONCE_BYTES))) + ("iat" to now())
        request.put("ticket", ticket).put("signed", crypto.envelopeJson(refreshed))
        pending.put("server_public", b64u(serverPublic))
        check(call.whileLive { store.markPairAttempted(pending) } == true)

        val reply = api.postAt(origin, "/api/v1/vault/pair", request, call)
        if (reply.code == 200 && reply.body != null) {
            finalize(pending, reply.body)
            return "Paired. Enable the vault here before signing the panel in."
        }
        if (reconcile(call)) return "Paired. The earlier reply was lost; the session was recovered."
        throw trouble(reply)
    }

    internal fun restore(
        kit: VaultRecovery.Kit, receipt: VaultRecovery.Receipt, entropy: ByteArray, call: VaultApi.Call,
    ): Boolean {
        check(!store.paired && store.pending() == null)
        require(kit.receipt == receipt)
        val prior = store.restoration()
        if (prior != null) {
            require(prior.getString("vault") == receipt.vault && prior.getString("origin") == receipt.origin &&
                prior.getString("server_kid") == receipt.serverKid)
            if (reconcile(call)) return true
        }
        crypto.ensureCustody()
        val device = prior?.getString("device") ?: b64u(crypto.randomBytes(VaultCrypto.ID_BYTES))
        val challenge = api.postAt(receipt.origin, "/api/v1/vault/challenge",
            JSONObject().put("vault", receipt.vault).put("device", device).put("purpose", "restore"), call)
        require(challenge.code == 200)
        val head = checkNotNull(challenge.body)
        VaultWire.exact(head, setOf("challenge", "expires", "epoch", "revision", "digest", "server_public"))
        val epoch = VaultWire.number(head, "epoch", 1)
        require(VaultWire.number(head, "expires", 1) > now())
        require(VaultWire.number(head, "revision", 1) == receipt.revision &&
            head.getString("digest") == receipt.digest) { "The server and the latest receipt differ." }
        val server = VaultWire.bytes(head.getString("server_public"), 65)
        VaultWire.publicKey(server)
        require(crypto.signerId(server) == receipt.serverKid)
        val phone = crypto.signerPublic()
        require(b64u(phone) != receipt.phonePublic)
        val priorManifest = prior?.getJSONObject("manifest")?.takeIf {
            val body = it.getJSONObject("body")
            body.getLong("epoch") == epoch + 1 && body.getString("previous_digest") == receipt.digest
        }
        val manifest = if (priorManifest != null) {
            VaultRecovery.create(receipt.origin, receipt.serverKid, phone, priorManifest).verifyDeviceWraps(entropy, crypto)
            priorManifest
        } else crypto.envelopeJson(kit.replacement(receipt, entropy, device, epoch + 1, ::checkedWrap))
        val draft = JSONObject().put("vault", receipt.vault).put("device", device).put("epoch", epoch + 1)
            .put("origin", receipt.origin).put("server_kid", receipt.serverKid)
            .put("server_public", b64u(server)).put("manifest", manifest)
        if (priorManifest == null) {
            check(call.whileLive { store.saveRestoration(draft); true } == true)
            return false
        }
        val exported = store.exportedRestoration() ?: return false
        require(VaultWire.digest(exported.getJSONObject("manifest").getJSONObject("body")) ==
            VaultWire.digest(manifest.getJSONObject("body")))
        val proof = mapOf(
            "v" to 1, "type" to "restore", "vault" to receipt.vault, "device" to device,
            "epoch" to epoch, "challenge" to head.getString("challenge").also { VaultWire.bytes(it, 32) },
            "previous_digest" to receipt.digest, "new_phone_pub" to b64u(phone),
            "new_manifest_digest" to VaultWire.digest(manifest.getJSONObject("body")), "iat" to now(),
        )
        val request = JSONObject().put("manifest", manifest).put("signed", crypto.envelopeJson(proof))
            .put("recovery", VaultCrypto.signRestore(VaultWire.bytes(receipt.vault, 16), entropy, proof))
        val reply = api.postAt(receipt.origin, "/api/v1/vault/restore", request, call)
        if (reply.code != 200 || reply.body == null) {
            if (reconcile(call)) return true
            throw trouble(reply)
        }
        val (token, expires) = readSession(reply.body)
        store.finishRestoration(exported, token, expires)
        return true
    }

    internal fun restorationKit(): VaultRecovery.Kit {
        val draft = checkNotNull(store.restoration())
        return VaultRecovery.create(draft.getString("origin"), draft.getString("server_kid"),
            crypto.signerPublic(), draft.getJSONObject("manifest"))
    }

    /**
     * Recover an enrollment whose response was lost, using the pinned signer
     * and a signed challenge. Never regenerates keys.
     */
    internal fun reconcile(call: VaultApi.Call? = null): Boolean {
        val restoration = store.exportedRestoration()
        val pending = restoration ?: store.exportedEnrollment()?.takeIf { it.optBoolean("pair_attempted") }
            ?: return false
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
                call,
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
                call,
            )
            if (reply.code != 200 || reply.body == null) return false
            if (restoration == null) finalize(pending, reply.body)
            else {
                val (token, expires) = readSession(reply.body)
                store.finishRestoration(restoration, token, expires)
            }
            true
        } catch (_: Exception) {
            false
        }
    }

    /** A fresh device bearer from the pinned signer once the old one lapsed. */
    internal fun renew(call: VaultApi.Call? = null): Boolean {
        if (!store.paired || store.locked) return false
        val epoch = store.epoch
        return try {
            if (store.tokenExpires > now() + 30 && store.token != null) return true
            val reply = deviceSession(epoch, call)
            if (reply.code != 200 || reply.body == null) return false
            val (token, expires) = readSession(reply.body)
            if (call == null) store.setSession(epoch, token, expires)
            else call.whileLive { store.setSession(epoch, token, expires) } == true
        } catch (_: Exception) {
            false
        }
    }

    private fun deviceSession(epoch: Long, call: VaultApi.Call? = null): VaultApi.Reply {
        val vault = checkNotNull(store.vaultId)
        val device = checkNotNull(store.deviceId)
        val challenge = api.post(
            "/api/v1/vault/challenge",
            JSONObject().put("vault", vault).put("device", device).put("purpose", "device_session"),
            call = call,
        )
        val body = mapOf(
            "v" to 1, "type" to "device_session", "vault" to vault, "device" to device,
            "epoch" to epoch, "challenge" to readChallenge(challenge), "iat" to now(),
        )
        return api.post("/api/v1/vault/device-session", crypto.envelopeJson(body), call = call)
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

    internal fun buildGenesis(
        origin: String, vault: String, ticket: String, serverKid: String, recoveryEntropy: ByteArray,
    ): JSONObject {
        crypto.ensureCustody()
        val deviceId = crypto.randomBytes(VaultCrypto.ID_BYTES)
        val public = crypto.signerPublic()
        val device = b64u(deviceId)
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
                    "backup" to VaultCrypto.backupWrap(recovery.hpkePublic, header, key),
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
                    mapOf("ver" to 1, "public" to b64u(VaultCrypto.ingressPublic(keys.getValue("ingress")))),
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
        } finally {
            keys.values.forEach { it.fill(0) }
        }
    }

    private fun wrapHeader(vault: String, ref: VaultKeyRef): Map<String, Any> =
        VaultRecovery.categoryHeader(vault, ref.category, ref.version.toLong())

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
            body.getLong("epoch") > epoch
        ) return null
        VaultRecovery.create(checkNotNull(store.origin), checkNotNull(store.serverKid()), deviceSigner, pin.signed)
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

    private fun verifySigner(origin: String, expected: String, call: VaultApi.Call): ByteArray {
        val reply =
            try {
                api.getAt(origin, "/api/v1/vault/status", call)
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

    internal fun prepareRecoveryAuthority(entropy: ByteArray, call: VaultApi.Call) {
        check(store.rotation() == null)
        val epoch = store.epoch
        val manifest = crypto.envelopeJson(recoveryKit().replaceAuthority(epoch, entropy, crypto))
        val origin = checkNotNull(store.origin)
        val kid = checkNotNull(store.serverKid())
        VaultRecovery.create(origin, kid, crypto.signerPublic(), manifest).verifyDeviceWraps(entropy, crypto)
        val draft = JSONObject().put("category", "recovery").put("manifest", manifest)
        check(call.whileLive { store.saveRotation(epoch, draft); true } == true)
    }

    internal fun prepareRotation(category: String, call: VaultApi.Call) {
        check(store.rotation() == null)
        val epoch = store.epoch
        val key = crypto.randomBytes(VaultCrypto.KEY_BYTES)
        try {
            val manifest = crypto.envelopeJson(recoveryKit().rotate(category, epoch, key, ::checkedWrap))
            val draft = JSONObject().put("category", category).put("manifest", manifest)
            check(call.whileLive { store.saveRotation(epoch, draft); true } == true)
        } finally {
            key.fill(0)
        }
    }

    internal fun rotationKit(): VaultRecovery.Kit {
        val draft = checkNotNull(store.rotation())
        return VaultRecovery.create(checkNotNull(store.origin), checkNotNull(store.serverKid()),
            crypto.signerPublic(), draft.getJSONObject("manifest"))
    }

    internal fun submitRotation(call: VaultApi.Call): Boolean {
        val draft = checkNotNull(store.rotation())
        val manifest = draft.getJSONObject("manifest")
        val body = manifest.getJSONObject("body")
        val digest = VaultWire.digest(body)
        require(VaultRecovery.exported(draft, digest))
        val epoch = store.epoch
        val session = controlSession(epoch)
        fun live() = call.live() && store.epoch == epoch && !store.remoteLockPending
        check(live())
        val verified = api.manifest(session, call)
        val phone = crypto.signerPublic()
        require(verified.code == 200)
        val head = VaultWire.verify(checkNotNull(verified.body), phone, crypto.signerId(phone))
        val current = VaultWire.digest(head)
        if (current == digest) {
            store.finishRotation(digest)
            return true
        }
        require(current == body.getString("previous_digest"))
        if (body.getLong("epoch") != epoch) {
            body.put("epoch", epoch)
            val values = body.keys().asSequence().associateWith(body::get)
            val rebased = JSONObject().put("category", draft.getString("category"))
                .put("manifest", crypto.envelopeJson(values))
            check(call.whileLive { store.saveRotation(epoch, rebased); true } == true)
            return false
        }
        if (draft.getString("category") == "recovery") {
            val reply = api.replaceRecoveryAuthority(manifest, session, call, ::live)
            if (reply.code != 200 || reply.body == null) throw trouble(reply)
            require(reply.body.getString("state") == "committed" && reply.body.getString("digest") == digest)
            store.finishRotation(digest)
            return true
        }
        val requestBody = JSONObject().put("manifest", manifest)
        val started = leaseTime()
        val first = api.rotate(requestBody, session, call, ::live)
        if (first.code != 200 || first.body == null) throw trouble(first)
        if (first.body.optString("state") == "committed") {
            check(first.body.getString("digest") == digest)
            store.finishRotation(digest)
            return true
        }
        VaultWire.exact(first.body, setOf("state", "request"))
        require(first.body.getString("state") == "prepared")
        val server = VaultWire.bytes(checkNotNull(store.serverPublic()), 65)
        val request = VaultWire.request(VaultWire.verify(first.body.getJSONObject("request"), server, checkNotNull(store.serverKid())))
        val category = draft.getString("category")
        val entries = body.getJSONArray("entries")
        val versions = (0 until entries.length()).map(entries::getJSONObject)
            .filter { it.getString("cat") == category }.takeLast(2)
        val refs = versions.map { VaultKeyRef(category, it.getLong("ver")) }
        val received = leaseTime()
        val now = received.wall
        require(received.continuesFrom(started))
        require(request.matches(store.vaultId, store.deviceId, epoch) && request.operation == "maintenance" &&
            request.useCase == "vault.rotation" && request.manifest == digest && request.refs == refs)
        require(request.fresh(now, store.policy) && request.expires(now) > now)
        store.policy.checkTtl(request.ttl)
        require(call.whileLive {
            store.whileMaintaining(epoch) { ledger.consume(request.marker, received.stamp) }
        } == LeaseLedger.Result.ACCEPTED)
        val keys = mutableListOf<ByteArray>()
        try {
            for ((index, entry) in versions.withIndex()) {
                val header = wrapHeader(body.getString("vault"), refs[index])
                keys.add(checkNotNull(call.whileLive {
                    check(live())
                    crypto.openWrap(header, entry.getJSONObject("wrap"))
                }))
            }
            val header = request.grantHeader(b64u(crypto.randomBytes(VaultCrypto.ID_BYTES)), now)
            val box = VaultCrypto.grantBox(VaultCrypto.grantContext(request.recipient), header, refs, keys)
            requestBody.put("grant", crypto.envelopeJson(header + ("box" to box)))
        } finally {
            keys.forEach { it.fill(0) }
        }
        fun authorized(): Boolean {
            val current = leaseTime()
            return live() && current.continuesFrom(received) && request.fresh(current.wall, store.policy) &&
                current.wall < request.expires(now)
        }
        check(authorized())
        val result = api.rotate(requestBody, session, call, ::live)
        if (result.code != 200 || result.body == null) throw trouble(result)
        VaultWire.exact(result.body, setOf("state", "digest"))
        require(result.body.getString("digest") == digest)
        if (result.body.getString("state") == "progress") return false
        require(result.body.getString("state") == "committed")
        store.finishRotation(digest)
        return true
    }

    internal fun discardRotation(call: VaultApi.Call): Boolean {
        val manifest = checkNotNull(store.rotation()).getJSONObject("manifest")
        val digest = VaultWire.digest(manifest.getJSONObject("body"))
        val epoch = store.epoch
        val session = controlSession(epoch)
        val reply = api.rotate(JSONObject().put("manifest", manifest).put("cancel", true),
            session, call) { store.epoch == epoch && !store.remoteLockPending }
        if (reply.code != 200 || reply.body == null) throw trouble(reply)
        return when (reply.body.getString("state")) {
            "committed" -> {
                require(reply.body.getString("digest") == digest)
                store.finishRotation(digest)
                true
            }
            "discarded" -> {
                store.discardRotation(digest)
                false
            }
            else -> error("The server returned an invalid rotation state.")
        }
    }

    private fun checkedWrap(header: Map<String, Any>, key: ByteArray): Map<String, String> =
        crypto.wrap(header, key).also { wrap ->
            val opened = crypto.openWrap(header, JSONObject(wrap))
            try {
                check(java.security.MessageDigest.isEqual(key, opened))
            } finally {
                opened.fill(0)
            }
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
        require(store.paired && store.recoveryConfirmed) { "Complete verified recovery setup first." }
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
        private val credentialConsent = AtomicReference<Pair<Long, Long>?>()

        fun transitionLock(base: Long, possibleEnable: Boolean, transition: (Long) -> Boolean): Boolean =
            transition(base) || possibleEnable && transition(base + 1)
    }
}
