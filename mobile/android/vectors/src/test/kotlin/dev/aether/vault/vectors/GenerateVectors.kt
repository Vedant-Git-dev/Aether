package dev.aether.vault.vectors

import java.security.MessageDigest
import org.json.JSONArray
import org.json.JSONObject

/**
 * Writes the Kotlin side of the public vectors. The Python suite verifies these
 * files, so a failure means the two implementations disagree on bytes.
 *
 * Run with: gradle :vectors:generateVectors
 */
fun main(args: Array<String>) {
    if (args.contentEquals(arrayOf("delegate"))) {
        generateDelegatePackage()
        return
    }
    generateHpke()
    generateEd25519()
    generateEs256()
    generateDelegatePackage()
    println("wrote Kotlin vectors under ${Vectors.dir.resolve("kotlin")}")
}

private fun generateHpke() {
    val fixture = Vectors.read("hpke_python.json")
    val recipientPrivate = unb64u(fixture.getString("recipient_private"))
    val recipientPublic = unb64u(fixture.getString("recipient_public"))
    val ephemeralPrivate = unb64u(fixture.getString("ephemeral_private"))
    val ephemeralPublic = unb64u(fixture.getString("ephemeral_public"))
    val info = fixture.getString("info").toByteArray(Charsets.UTF_8)
    val aad = fixtureAad(fixture)
    val plaintext = unb64u(fixture.getString("plaintext"))
    val (ct, enc) =
        Hpke.seal(recipientPublic, ephemeralPrivate, ephemeralPublic, info, aad, plaintext)
    val out =
        JSONObject()
            .put("usage", fixture.getString("usage"))
            .put("recipient_private", fixture.getString("recipient_private"))
            .put("recipient_public", fixture.getString("recipient_public"))
            .put("ephemeral_private", fixture.getString("ephemeral_private"))
            .put("ephemeral_public", fixture.getString("ephemeral_public"))
            .put("header", fixture.getJSONObject("header"))
            .put("info", fixture.getString("info"))
            .put("aad", b64u(aad))
            .put("plaintext", fixture.getString("plaintext"))
            .put("box", JSONObject().put("enc", b64u(enc)).put("ct", b64u(ct)))
    Vectors.write("kotlin/hpke_kotlin.json", out)
}

private fun generateEd25519() {
    val fixture = Vectors.read("ed25519_python.json")
    val seed = unb64u(fixture.getString("seed"))
    val public = unb64u(fixture.getString("public"))
    val body = fixtureJson(fixture.getJSONObject("body")).toByteArray(Charsets.UTF_8)
    val kid = fixture.getString("kid")
    val detached = Signing.signEd25519(body, seed, public, kid)
    val envelope =
        JSONObject()
            .put("body", fixture.getJSONObject("body"))
            .put("protected", detached.protected)
            .put("signature", detached.signature)
    val out =
        JSONObject()
            .put("seed", fixture.getString("seed"))
            .put("public", fixture.getString("public"))
            .put("kid", kid)
            .put("body", fixture.getJSONObject("body"))
            .put("body_b64", b64u(body))
            .put("envelope", envelope)
            .put("signing_input", detached.signingInput)
    Vectors.write("kotlin/ed25519_kotlin.json", out)
}

private fun generateEs256() {
    val fixture = Vectors.read("es256_python.json")
    val private = unb64u(fixture.getString("private"))
    val public = unb64u(fixture.getString("public"))
    val body = fixtureJson(fixture.getJSONObject("body")).toByteArray(Charsets.UTF_8)
    val kid = fixture.getString("kid")
    val detached = Signing.signEs256(body, private, public, kid)
    val envelope =
        JSONObject()
            .put("body", fixture.getJSONObject("body"))
            .put("protected", detached.protected)
            .put("signature", detached.signature)
    val out =
        JSONObject()
            .put("private", fixture.getString("private"))
            .put("public", fixture.getString("public"))
            .put("kid", kid)
            .put("body", fixture.getJSONObject("body"))
            .put("body_b64", b64u(body))
            .put("envelope", envelope)
            .put("signing_input", detached.signingInput)
    Vectors.write("kotlin/es256_kotlin.json", out)
}

private fun generateDelegatePackage() {
    val hpke = Vectors.read("hpke_python.json")
    val signing = Vectors.read("es256_python.json")
    val recipient = hpke.getString("recipient_public")
    val public = signing.getString("public")
    fun digest(encoded: String) = b64u(MessageDigest.getInstance("SHA-256").digest(unb64u(encoded)))
    val plaintext = unb64u(hpke.getString("plaintext"))
    val header = JSONObject()
        .put("v", 1).put("type", "delegate_authorization")
        .put("vault", b64u(ByteArray(16) { 1 }))
        .put("device", b64u(ByteArray(16) { 2 }))
        .put("grant", b64u(ByteArray(16) { 3 }))
        .put("epoch", 1).put("sequence", 1)
        .put("manifest_digest", b64u(ByteArray(32) { 4 }))
        .put("audience", "https://delegate.example")
        .put("server", digest(public)).put("delegate_signer", digest(public))
        .put("delegate_recipient", digest(recipient))
        .put("iat", 1_700_000_000).put("exp", 1_700_003_600)
        .put("task_limit", JSONObject.NULL)
        .put("use_cases", JSONArray(listOf("panel.people", "panel.tasks")))
        .put("refs", hpke.getJSONObject("header").getJSONArray("refs"))
    val (ct, enc) = Hpke.seal(
        unb64u(recipient), unb64u(hpke.getString("ephemeral_private")),
        unb64u(hpke.getString("ephemeral_public")),
        "aether/v1/delegate-package".toByteArray(), fixtureJson(header).toByteArray(), plaintext,
    )
    val body = JSONObject(header.toString())
        .put("box", JSONObject().put("enc", b64u(enc)).put("ct", b64u(ct)))
    val signature = Signing.signEs256(
        fixtureJson(body).toByteArray(), unb64u(signing.getString("private")), unb64u(public), digest(public),
    )
    val envelope = JSONObject().put("body", body)
        .put("protected", signature.protected).put("signature", signature.signature)
    Vectors.write("kotlin/delegate_package.json", JSONObject()
        .put("phone_public", public).put("recipient_private", hpke.getString("recipient_private"))
        .put("recipient_public", recipient).put("plaintext", b64u(plaintext)).put("envelope", envelope))
}
