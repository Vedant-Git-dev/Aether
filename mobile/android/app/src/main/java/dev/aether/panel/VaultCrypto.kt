package dev.aether.panel

import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import java.security.KeyPairGenerator
import java.security.KeyStore
import java.security.SecureRandom
import java.security.Signature
import java.security.spec.ECGenParameterSpec
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.Mac
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec
import javax.crypto.spec.SecretKeySpec
import org.bouncycastle.crypto.hpke.HPKE
import org.bouncycastle.crypto.params.Ed25519PrivateKeyParameters
import org.bouncycastle.crypto.params.X25519PrivateKeyParameters

/**
 * The device's non-exportable signer and wrap key, RFC 9180 recovery wraps,
 * and the deterministic byte encodings the protocol signs. Every secret that
 * leaves this class is ciphertext or a public key.
 */
class VaultCrypto {
    private val random = SecureRandom()

    // -- device signer ------------------------------------------------------

    fun signerPublic(): ByteArray {
        val certificate = keyStore().getCertificate(SIGNER_ALIAS)
            ?: throw IllegalStateException("the device signer is not enrolled")
        val encoded = certificate.publicKey.encoded
        require(encoded.size >= 65 && encoded[encoded.size - 65] == 4.toByte()) {
            "the device signer is not a P-256 key"
        }
        return encoded.copyOfRange(encoded.size - 65, encoded.size)
    }

    fun createSigner() {
        val generator = KeyPairGenerator.getInstance(KeyProperties.KEY_ALGORITHM_EC, "AndroidKeyStore")
        val spec = KeyGenParameterSpec.Builder(
            SIGNER_ALIAS,
            KeyProperties.PURPOSE_SIGN or KeyProperties.PURPOSE_VERIFY,
        )
            .setAlgorithmParameterSpec(ECGenParameterSpec("secp256r1"))
            .setDigests(KeyProperties.DIGEST_SHA256)
            .build()
        generator.initialize(spec)
        generator.generateKeyPair()
    }

    fun signerId(public: ByteArray): String = b64u(sha256(public))

    fun sign(input: ByteArray): ByteArray {
        val key = keyStore().getKey(SIGNER_ALIAS, null) as? java.security.PrivateKey
            ?: throw IllegalStateException("the device signer is not enrolled")
        val signature = Signature.getInstance("SHA256withECDSA")
        signature.initSign(key)
        signature.update(input)
        return derToRaw(signature.sign())
    }

    // -- hardware master and device wraps -----------------------------------

    fun hasSigner(): Boolean = keyStore().containsAlias(SIGNER_ALIAS)

    fun hasMaster(): Boolean = keyStore().containsAlias(MASTER_ALIAS)

    /** App-private strings (device bearer, recovery entropy, pending
        enrollment) are sealed under a non-exportable keystore key. */
    fun sealText(value: String): String {
        val iv = ByteArray(12).also(random::nextBytes)
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(Cipher.ENCRYPT_MODE, storeKey(), GCMParameterSpec(128, iv))
        return b64u(iv + cipher.doFinal(value.toByteArray(Charsets.UTF_8)))
    }

    fun openText(value: String?): String? {
        if (value.isNullOrBlank()) return null
        return try {
            val blob = unb64u(value)
            val cipher = Cipher.getInstance("AES/GCM/NoPadding")
            cipher.init(Cipher.DECRYPT_MODE, storeKey(), GCMParameterSpec(128, blob.copyOfRange(0, 12)))
            String(cipher.doFinal(blob.copyOfRange(12, blob.size)), Charsets.UTF_8)
        } catch (_: Exception) {
            null
        }
    }

    fun createMaster() {
        val generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore")
        val spec = KeyGenParameterSpec.Builder(
            MASTER_ALIAS,
            KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT,
        )
            .setKeySize(256)
            .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
            .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
            .setRandomizedEncryptionRequired(false)
            .build()
        generator.init(spec)
        generator.generateKey()
    }

    private fun storeKey(): SecretKey {
        keyStore().getKey(STORE_ALIAS, null)?.let { return it as SecretKey }
        val generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore")
        generator.init(
            KeyGenParameterSpec.Builder(
                STORE_ALIAS,
                KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT,
            )
                .setKeySize(256)
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                .setRandomizedEncryptionRequired(false)
                .build()
        )
        return generator.generateKey()
    }

    private fun master(): SecretKey =
        keyStore().getKey(MASTER_ALIAS, null) as? SecretKey
            ?: throw IllegalStateException("the device wrap key is not enrolled")

    fun wrap(header: Map<String, Any?>, key: ByteArray): Map<String, String> {
        val aad = Jcs.encode(header)
        val plaintext = Jcs.encode(mapOf("header" to header, "key" to b64u(key)))
        val iv = ByteArray(12).also(random::nextBytes)
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(Cipher.ENCRYPT_MODE, master(), GCMParameterSpec(128, iv))
        cipher.updateAAD(aad)
        val ciphertext = cipher.doFinal(plaintext)
        return mapOf("alg" to "android-keystore-aes-gcm", "blob" to b64u(iv + ciphertext))
    }

    // -- recovery authority -------------------------------------------------

    data class Recovery(val hpkePublic: ByteArray, val signPublic: ByteArray)

    fun recovery(vaultId: ByteArray, entropy: ByteArray): Recovery {
        val hpkeSeed = hkdf(entropy, vaultId, "aether/v1/recovery-hpke")
        val signSeed = hkdf(entropy, vaultId, "aether/v1/recovery-sign")
        val hpke = X25519PrivateKeyParameters(hpkeSeed, 0).generatePublicKey().encoded
        val sign = Ed25519PrivateKeyParameters(signSeed, 0).generatePublicKey().encoded
        return Recovery(hpke, sign)
    }

    fun backupWrap(recoveryPublic: ByteArray, header: Map<String, Any?>, key: ByteArray): Map<String, String> {
        val hpke = HPKE(
            HPKE.mode_base,
            HPKE.kem_X25519_SHA256,
            HPKE.kdf_HKDF_SHA256,
            HPKE.aead_AES_GCM256,
        )
        val recipient = hpke.deserializePublicKey(recoveryPublic)
        val context = hpke.setupBaseS(recipient, "aether/v1/recovery".toByteArray(Charsets.UTF_8))
        val ciphertext = context.seal(Jcs.encode(header), key)
        return mapOf("enc" to b64u(context.encapsulation), "ct" to b64u(ciphertext))
    }

    // -- encodings ----------------------------------------------------------

    fun envelopeJson(body: Map<String, Any?>): org.json.JSONObject =
        org.json.JSONObject.wrap(envelope(body)) as org.json.JSONObject

    fun envelope(body: Map<String, Any?>): Map<String, Any> {
        val protected = b64u(Jcs.encode(mapOf("alg" to "ES256", "kid" to signerId(signerPublic()))))
        val input = "$protected.${b64u(Jcs.encode(body))}"
        return mapOf(
            "body" to body,
            "protected" to protected,
            "signature" to b64u(sign(input.toByteArray(Charsets.US_ASCII))),
        )
    }

    fun bodyDigest(body: Map<String, Any?>): String = b64u(sha256(Jcs.encode(body)))

    fun randomBytes(size: Int): ByteArray = ByteArray(size).also(random::nextBytes)

    fun x25519Public(privateKey: ByteArray): ByteArray =
        X25519PrivateKeyParameters(privateKey, 0).generatePublicKey().encoded

    companion object {
        private const val SIGNER_ALIAS = "aether-signer-v1"
        private const val MASTER_ALIAS = "aether-master-v1"
        private const val STORE_ALIAS = "aether-store-v1"
        const val ID_BYTES = 16
        const val KEY_BYTES = 32
        const val NONCE_BYTES = 32

        val CATEGORIES = listOf("credentials", "ingress", "media", "memory", "operations", "workspace")

        private fun keyStore(): KeyStore =
            KeyStore.getInstance("AndroidKeyStore").apply { load(null) }

        fun b64u(raw: ByteArray): String =
            java.util.Base64.getUrlEncoder().withoutPadding().encodeToString(raw)

        fun unb64u(value: String): ByteArray = java.util.Base64.getUrlDecoder().decode(value)

        fun sha256(raw: ByteArray): ByteArray =
            java.security.MessageDigest.getInstance("SHA-256").digest(raw)

        fun hkdf(ikm: ByteArray, salt: ByteArray, info: String, length: Int = 32): ByteArray {
            val mac = Mac.getInstance("HmacSHA256")
            mac.init(SecretKeySpec(salt, "HmacSHA256"))
            val prk = mac.doFinal(ikm)
            mac.init(SecretKeySpec(prk, "HmacSHA256"))
            val output = ByteArray(length)
            var previous = ByteArray(0)
            var offset = 0
            var counter = 1
            while (offset < length) {
                mac.update(previous)
                mac.update(info.toByteArray(Charsets.UTF_8))
                mac.update(counter.toByte())
                previous = mac.doFinal()
                val take = minOf(previous.size, length - offset)
                previous.copyInto(output, offset, 0, take)
                offset += take
                counter += 1
            }
            return output
        }

        /** P-256 DER signatures become the JWS raw r || s form. */
        fun derToRaw(der: ByteArray): ByteArray {
            require(der.size >= 8 && der[0] == 0x30.toByte()) { "not a DER signature" }
            var index = 2
            if (der[1].toInt() and 0x80 != 0) {
                index = 2 + (der[1].toInt() and 0x7f)
            }
            require(der[index] == 0x02.toByte()) { "not a DER integer" }
            val rLength = der[index + 1].toInt()
            val r = der.copyOfRange(index + 2, index + 2 + rLength)
            index += 2 + rLength
            require(der[index] == 0x02.toByte()) { "not a DER integer" }
            val sLength = der[index + 1].toInt()
            val s = der.copyOfRange(index + 2, index + 2 + sLength)
            return leftPad(r) + leftPad(s)
        }

        private fun leftPad(value: ByteArray): ByteArray {
            val trimmed = if (value.size > 32 && value[0] == 0.toByte()) value.copyOfRange(1, value.size) else value
            require(trimmed.size <= 32) { "signature component too long" }
            val out = ByteArray(32)
            trimmed.copyInto(out, 32 - trimmed.size)
            return out
        }
    }
}