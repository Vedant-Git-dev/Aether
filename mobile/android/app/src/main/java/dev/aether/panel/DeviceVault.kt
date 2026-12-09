package dev.aether.panel

import java.io.IOException
import java.util.concurrent.atomic.AtomicReference
import org.json.JSONObject

/** The phone's native enrollment, controls and Cloudflare key provisioning. */
class DeviceVault(private val store: ShellStore, private val crypto: VaultCrypto = store.crypto) {
    private val api = VaultApi({ store.origin }, { store.token })
    private fun issuing(epoch: Long): Boolean = store.whileIssuing(epoch) { true } == true

    internal fun delegateSetup(): JSONObject {
        check(renew())
        val reply = api.get("/api/v1/vault/delegate/setup", bearer = true)
        require(reply.code == 200)
        return checkNotNull(reply.body)
    }

    internal fun pendingCredentialPermit(): JSONObject {
        check(renew())
        val reply = api.get("/api/v1/vault/delegate/permit", bearer = true)
        require(reply.code == 200)
        return checkNotNull(reply.body)
    }

    internal fun confirmCredentialPermit(setup: JSONObject, fingerprint: String, call: VaultApi.Call) {
        val origin = setup.getString("origin")
        require(ShellPolicy.normalizedOrigin(origin) == origin)
        val signing = VaultWire.bytes(setup.getString("signer"), 65)
        val recipient = VaultWire.bytes(setup.getString("recipient"), 32)
        require(VaultWire.digest(listOf(origin, b64u(signing), b64u(recipient))) == fingerprint)
        val challenge = setup.getJSONObject("challenge")
        VaultWire.exact(challenge, setOf(
            "v", "vault", "device", "epoch", "manifest_digest", "grant", "sequence", "exp",
            "use_cases", "fingerprint",
        ))
        val selection = challenge.getJSONArray("use_cases")
        require(selection.length() == 1 && selection.getString(0) in
            setOf("panel.credential_set", "panel.credential_remove", "provider.oauth_callback"))
        val epoch = store.issuanceEpoch()
        val pin = checkNotNull(store.manifestPin())
        val vaultId = checkNotNull(store.vaultId)
        require(challenge.getLong("epoch") == epoch && challenge.getString("vault") == vaultId &&
            challenge.getString("device") == store.deviceId && challenge.getString("manifest_digest") == pin.digest)
        val issued = now()
        require(challenge.getLong("exp") - issued in 1..90)
        val entries = pin.signed.getJSONObject("body").getJSONArray("entries")
        val categories = setOf("credentials", "operations")
        val refs = (0 until entries.length()).map(entries::getJSONObject)
            .filter { it.getString("cat") in categories && it.getString("status") == "active" }
            .map { VaultKeyRef(it.getString("cat"), it.getLong("ver")) }.sortedBy { it.category }
        require(refs.map { it.category }.toSet() == categories)
        val header = challenge.keys().asSequence().associateWith(challenge::get) + mapOf(
            "type" to "delegate_permit", "audience" to origin, "server" to checkNotNull(store.serverKid()),
            "delegate_signer" to crypto.signerId(signing), "delegate_recipient" to crypto.signerId(recipient),
            "iat" to issued, "task_limit" to 1,
            "refs" to refs.map { mapOf("cat" to it.category, "ver" to it.version) },
        )
        check(delegateCall.compareAndSet(null, call))
        try {
            fun live() = call.live() && issuing(epoch) && now() < challenge.getLong("exp")
            val bytes = checkNotNull(prepareIssuance(epoch, pin.digest, refs, 30, live = ::live) { keys ->
                VaultDelegation.provision(header, recipient, refs, keys, crypto::signedBytes)
            })
            val envelope = VaultWire.parse(bytes.decodeToString())
            val reply = api.provision(origin, vaultId, bytes, call, permit = true, live = ::live)
            require(reply.code == 200)
            val receipt = VaultWire.verify(checkNotNull(reply.body), signing, crypto.signerId(signing))
            require(receipt.optString("grant") == challenge.getString("grant") &&
                receipt.optString("request_digest") == VaultWire.digest(envelope.getJSONObject("body")))
            check(live() && renew(call))
            val confirmation = api.post("/api/v1/vault/delegate/permit", envelope, bearer = true, call = call)
            require(confirmation.code == 204)
        } finally {
            delegateCall.compareAndSet(call, null)
        }
    }

    internal fun delegateStatus(): JSONObject {
        check(renew())
        val reply = api.get("/api/v1/vault/delegate/status", bearer = true)
        require(reply.code == 200)
        return checkNotNull(reply.body)
    }

    internal fun stopDelegate(call: VaultApi.Call): JSONObject {
        check(renew(call))
        val reply = api.post("/api/v1/vault/delegate/revoke", JSONObject(), bearer = true, call = call)
        require(reply.code == 200)
        return checkNotNull(reply.body)
    }

    internal fun cancelWaiting(call: VaultApi.Call) {
        check(renew(call))
        val reply = api.post("/api/v1/vault/delegate/cancel-waiting", JSONObject(), bearer = true, call = call)
        require(reply.code == 200)
    }

    internal fun provisionDelegate(
        setup: JSONObject, fingerprint: String, activities: Set<Int>, hours: Int, limit: Int?,
        call: VaultApi.Call,
    ): String {
        require(hours in 1..168 && (limit == null || limit in 1..100_000))
        val origin = setup.getString("origin")
        require(ShellPolicy.normalizedOrigin(origin) == origin)
        val signing = VaultWire.bytes(setup.getString("signer"), 65)
        val recipient = VaultWire.bytes(setup.getString("recipient"), 32)
        require(VaultWire.digest(listOf(origin, b64u(signing), b64u(recipient))) == fingerprint)
        val epoch = store.issuanceEpoch()
        val pin = checkNotNull(store.manifestPin())
        val selection = store.useCases.delegated(activities)
        val refs = pin.signed.getJSONObject("body").getJSONArray("entries").let { entries ->
            (0 until entries.length()).map(entries::getJSONObject)
                .filter { it.getString("cat") in selection.second }
                .map { VaultKeyRef(it.getString("cat"), it.getLong("ver")) }
                .sortedWith(compareBy(VaultKeyRef::category, VaultKeyRef::version))
        }
        val vaultId = checkNotNull(store.vaultId)
        val issued = now()
        val header = mapOf(
            "v" to 1, "type" to "delegate_authorization", "vault" to vaultId,
            "device" to checkNotNull(store.deviceId), "epoch" to epoch, "manifest_digest" to pin.digest,
            "grant" to b64u(crypto.randomBytes(16)), "sequence" to setup.getLong("sequence"),
            "audience" to origin, "server" to checkNotNull(store.serverKid()),
            "delegate_signer" to crypto.signerId(signing), "delegate_recipient" to crypto.signerId(recipient),
            "iat" to issued, "exp" to issued + hours * 3600L, "task_limit" to limit,
            "use_cases" to selection.first,
            "refs" to refs.map { mapOf("cat" to it.category, "ver" to it.version) },
        )
        check(delegateCall.compareAndSet(null, call))
        try {
            fun live() = call.live() && issuing(epoch)
            val bytes = checkNotNull(prepareIssuance(epoch, pin.digest, refs, 30, live = ::live) { keys ->
                VaultDelegation.provision(header, recipient, refs, keys, crypto::signedBytes)
            })
            check(live() && renew(call))
            val code = crypto.randomBytes(32)
            val prepared = api.post(
                "/api/v1/vault/delegate/prepare", JSONObject()
                    .put("authorization", VaultWire.parse(bytes.decodeToString()))
                    .put("revoke_digest", b64u(VaultCrypto.sha256(code))),
                bearer = true, call = call,
            )
            require(prepared.code == 200 && live())
            val response = api.provision(origin, vaultId, bytes, call, live = ::live)
            require(response.code == 200)
            val receipt = VaultWire.verify(checkNotNull(response.body), signing, crypto.signerId(signing))
            require(receipt.getString("grant") == header["grant"] &&
                receipt.getLong("sequence") == header["sequence"] &&
                receipt.getString("request_digest") == VaultWire.digest(
                    VaultWire.parse(bytes.decodeToString()).getJSONObject("body"),
                ) && receipt.getString("state") in setOf("active", "exhausted"))
            check(live())
            val confirmed = api.post("/api/v1/vault/delegate/confirm", JSONObject(), bearer = true, call = call)
            require(confirmed.code == 200 && confirmed.body?.optString("state") in setOf("active", "exhausted"))
            return b64u(code)
        } finally {
            delegateCall.compareAndSet(call, null)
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

    internal data class MigrationPin(
        val origin: String, val kid: String, val task: String, val cloudflare: String,
    )

    internal fun approveMigration(pin: MigrationPin, call: VaultApi.Call) {
        val epoch = store.epoch
        fun live() = call.live() && store.whileMaintaining(epoch) {
            store.locked && store.rotation() == null
        } == true
        require(live() && ShellPolicy.normalizedOrigin(pin.origin) == pin.origin &&
            pin.origin != store.origin && pin.kid != store.serverKid())
        VaultWire.bytes(pin.task, 16)
        val reply = api.migrationRequest(pin.origin, pin.task, call, ::live)
        if (reply.code != 200 || reply.body == null) throw trouble(reply)
        val signer = VaultWire.bytes(reply.body.getString("signer"), 65)
        val challenge = VaultWire.verify(reply.body.getJSONObject("request"), signer, pin.kid)
        VaultWire.exact(challenge, setOf(
            "v", "type", "vault", "device", "epoch", "manifest_digest", "grant", "sequence", "exp",
            "use_cases", "fingerprint", "refs", "audience", "server", "delegate_signer",
            "delegate_recipient", "task",
        ))
        val vaultId = checkNotNull(store.vaultId)
        val manifest = checkNotNull(store.manifestPin())
        val origin = challenge.getString("audience")
        val signing = VaultWire.bytes(challenge.getString("delegate_signer"), 65)
        val recipient = VaultWire.bytes(challenge.getString("delegate_recipient"), 32)
        require(ShellPolicy.normalizedOrigin(origin) == origin &&
            VaultWire.digest(listOf(origin, b64u(signing), b64u(recipient))) == pin.cloudflare)
        val issued = now()
        require(challenge.getInt("v") == 1 && challenge.getString("type") == "delegate_migration_request" &&
            challenge.getString("task") == pin.task && challenge.getString("server") == store.serverKid() &&
            challenge.getString("vault") == vaultId && challenge.getString("device") == store.deviceId &&
            challenge.getLong("epoch") == epoch && challenge.getString("manifest_digest") == manifest.digest &&
            challenge.getString("fingerprint") == VaultWire.digest(listOf(pin.origin, pin.task)) &&
            challenge.getLong("exp") - issued in 1..300 &&
            VaultWire.digest(challenge.getJSONArray("use_cases")) == VaultWire.digest(listOf("vault.migration")))
        val entries = manifest.signed.getJSONObject("body").getJSONArray("entries")
        require(manifest.signed.getJSONObject("body").getLong("revision") == 1L)
        val wraps = (0 until entries.length()).map(entries::getJSONObject)
            .filter { it.getString("status") == "active" && it.getString("cat") != "ingress" }
            .associate { VaultKeyRef(it.getString("cat"), it.getLong("ver")) to it.getJSONObject("wrap") }
        val refs = wraps.keys.sortedWith(compareBy(VaultKeyRef::category, VaultKeyRef::version))
        require(VaultWire.digest(challenge.getJSONArray("refs")) ==
            VaultWire.digest(refs.map { mapOf("cat" to it.category, "ver" to it.version) }))
        val header = challenge.keys().asSequence().associateWith(challenge::get).minus("task") + mapOf(
            "type" to "delegate_permit", "delegate_signer" to crypto.signerId(signing),
            "delegate_recipient" to crypto.signerId(recipient), "iat" to issued, "task_limit" to 1,
        )
        fun authorized() = live() && now() < challenge.getLong("exp")
        val keys = mutableListOf<ByteArray>()
        val bytes = try {
            crypto.requireCustody()
            for (ref in refs) {
                keys.add(checkNotNull(call.whileLive {
                    store.whileMaintaining(epoch) {
                        check(authorized())
                        crypto.openWrap(wrapHeader(vaultId, ref), wraps.getValue(ref))
                    }
                }))
            }
            VaultDelegation.provision(header, recipient, refs, keys, crypto::signedBytes)
        } finally {
            keys.forEach { it.fill(0) }
        }
        val envelope = VaultWire.parse(bytes.decodeToString())
        val provisioned = api.provision(origin, vaultId, bytes, call, permit = true, live = ::authorized)
        if (provisioned.code != 200 || provisioned.body == null) throw trouble(provisioned)
        val receipt = VaultWire.verify(provisioned.body, signing, crypto.signerId(signing))
        require(receipt.optString("grant") == challenge.getString("grant") &&
            receipt.optString("request_digest") == VaultWire.digest(envelope.getJSONObject("body")))
        val confirmed = api.migrationConfirm(pin.origin, bytes, call, ::authorized)
        if (confirmed.code != 204) throw trouble(confirmed)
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

    internal fun submitRotation(call: VaultApi.Call, fingerprint: String? = null): Boolean {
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
        val request = JSONObject().put("manifest", manifest)
        val first = api.rotate(request, session, call, ::live)
        if (first.code != 200 || first.body == null) throw trouble(first)
        if (first.body.optString("state") == "committed") {
            require(first.body.getString("digest") == digest)
            store.finishRotation(digest)
            return true
        }
        require(first.body.getString("state") == "prepared")
        val origin = first.body.getString("origin")
        require(ShellPolicy.normalizedOrigin(origin) == origin)
        val signing = VaultWire.bytes(first.body.getString("signer"), 65)
        val recipient = VaultWire.bytes(first.body.getString("recipient"), 32)
        require(VaultWire.digest(listOf(origin, b64u(signing), b64u(recipient))) == fingerprint)
        val challenge = first.body.getJSONObject("challenge")
        val vaultId = checkNotNull(store.vaultId)
        val category = draft.getString("category")
        val entries = body.getJSONArray("entries")
        val versions = (0 until entries.length()).map(entries::getJSONObject)
            .filter { it.getString("cat") == category }.takeLast(2)
        val refs = versions.map { VaultKeyRef(category, it.getLong("ver")) }
        val issued = now()
        require(challenge.getString("vault") == vaultId && challenge.getString("device") == store.deviceId &&
            challenge.getLong("epoch") == epoch && challenge.getString("manifest_digest") == current &&
            challenge.getString("fingerprint") == digest && challenge.getLong("exp") - issued in 1..90 &&
            VaultWire.digest(challenge.getJSONArray("use_cases")) == VaultWire.digest(listOf("vault.rotation")) &&
            VaultWire.digest(challenge.getJSONArray("refs")) ==
                VaultWire.digest(refs.map { mapOf("cat" to it.category, "ver" to it.version) }))
        val header = challenge.keys().asSequence().associateWith(challenge::get) + mapOf(
            "type" to "delegate_permit", "audience" to origin, "server" to checkNotNull(store.serverKid()),
            "delegate_signer" to crypto.signerId(signing), "delegate_recipient" to crypto.signerId(recipient),
            "iat" to issued, "task_limit" to 1,
        )
        fun authorized() = live() && now() < challenge.getLong("exp")
        val keys = mutableListOf<ByteArray>()
        val bytes = try {
            crypto.requireCustody()
            for ((index, entry) in versions.withIndex()) {
                keys.add(checkNotNull(call.whileLive {
                    store.whileMaintaining(epoch) {
                        check(authorized())
                        crypto.openWrap(wrapHeader(vaultId, refs[index]), entry.getJSONObject("wrap"))
                    }
                }))
            }
            VaultDelegation.provision(header, recipient, refs, keys, crypto::signedBytes)
        } finally {
            keys.forEach { it.fill(0) }
        }
        val envelope = VaultWire.parse(bytes.decodeToString())
        val provisioned = api.provision(origin, vaultId, bytes, call, permit = true, live = ::authorized)
        if (provisioned.code != 200 || provisioned.body == null) throw trouble(provisioned)
        val receipt = VaultWire.verify(provisioned.body, signing, crypto.signerId(signing))
        require(receipt.optString("grant") == challenge.getString("grant") &&
            receipt.optString("request_digest") == VaultWire.digest(envelope.getJSONObject("body")))
        val result = api.rotate(request.put("authorization", envelope), session, call, ::authorized)
        if (result.code != 200 || result.body == null) throw trouble(result)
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
        val live = { store.epoch == epoch && !store.remoteLockPending }
        val reply = if (store.rotation()?.optString("category") == "recovery") {
            val current = api.manifest(session, call)
            if (current.code != 200 || current.body == null) throw trouble(current)
            val signer = crypto.signerPublic()
            val head = VaultWire.verify(current.body, signer, crypto.signerId(signer))
            check(live())
            if (VaultWire.digest(head) == digest) {
                store.finishRotation(digest)
                return true
            }
            store.discardRotation(digest)
            return false
        } else api.rotate(JSONObject().put("manifest", manifest).put("cancel", true), session, call, live)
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
                runCatching { delegateCall.get()?.cancel() }
                runCatching { enableCall.get()?.cancel() }
                runCatching { consentCall.get()?.cancel() }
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
        private val delegateCall = AtomicReference<VaultApi.Call?>()
        private val enableCall = AtomicReference<VaultApi.Call?>()
        private val consentCall = AtomicReference<VaultApi.Call?>()

        fun transitionLock(base: Long, possibleEnable: Boolean, transition: (Long) -> Boolean): Boolean =
            transition(base) || possibleEnable && transition(base + 1)
    }
}
