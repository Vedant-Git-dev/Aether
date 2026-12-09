package dev.aether.panel

import android.app.KeyguardManager
import android.content.Context
import android.os.Build
import android.os.UserManager
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyInfo
import android.security.keystore.KeyProperties
import java.security.KeyFactory
import java.security.KeyPairGenerator
import java.security.PrivateKey
import java.security.KeyStore
import java.security.SecureRandom
import java.security.spec.ECGenParameterSpec
import java.util.Base64
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.Mac
import javax.crypto.SecretKey
import javax.crypto.SecretKeyFactory
import javax.crypto.spec.GCMParameterSpec
import javax.crypto.spec.SecretKeySpec
import org.bouncycastle.crypto.hpke.HPKE
import org.bouncycastle.crypto.hpke.HPKEContextWithEncapsulation
import org.bouncycastle.crypto.params.Ed25519PrivateKeyParameters
import org.bouncycastle.crypto.params.X25519PrivateKeyParameters
import org.bouncycastle.crypto.signers.Ed25519Signer
import org.json.JSONObject

/** Hardware custody for the device signer, vault master and local sealed state. */
class VaultCrypto(private val context: Context) {
    private val random = SecureRandom()

    fun availableAfterFirstUnlock(): Boolean =
        context.getSystemService(UserManager::class.java).isUserUnlocked &&
            context.getSystemService(KeyguardManager::class.java).isDeviceSecure

    private fun requireAvailable() {
        check(availableAfterFirstUnlock()) {
            "Set a screen lock and unlock this phone after restart to use the vault."
        }
    }

    internal fun ensureCustody() = synchronized(keyCreation) {
        requireAvailable()
        if (!keyStore().containsAlias(SIGNER_ALIAS)) createSigner()
        if (!keyStore().containsAlias(MASTER_ALIAS)) createAesKey(MASTER_ALIAS)
        if (!keyStore().containsAlias(STORE_ALIAS)) createAesKey(STORE_ALIAS)
        requireCustody()
    }

    internal fun requireCustody() {
        signer()
        aesKey(MASTER_ALIAS)
        aesKey(STORE_ALIAS)
    }

    fun signerPublic(): ByteArray {
        signer()
        val certificate = keyStore().getCertificate(SIGNER_ALIAS)
            ?: throw IllegalStateException("the device signer is not enrolled")
        val encoded = certificate.publicKey.encoded
        require(encoded.size >= 65 && encoded[encoded.size - 65] == 4.toByte()) {
            "the device signer is not a P-256 key"
        }
        return encoded.copyOfRange(encoded.size - 65, encoded.size)
    }

    private fun createSigner() {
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

    private fun signer(): PrivateKey {
        requireAvailable()
        val key = keyStore().getKey(SIGNER_ALIAS, null) as? PrivateKey
            ?: error("The phone vault signer is unavailable.")
        val info = KeyFactory.getInstance("EC", "AndroidKeyStore").getKeySpec(key, KeyInfo::class.java)
        requireHardware(info, key.encoded)
        check(info.keySize == 256 && info.purposes and KeyProperties.PURPOSE_SIGN != 0)
        return key
    }

    fun sealText(value: String, purpose: String): String {
        val plaintext = value.toByteArray(Charsets.UTF_8)
        val sealed = try {
            encrypt(aesKey(STORE_ALIAS), purpose.toByteArray(Charsets.UTF_8), plaintext)
        } finally {
            plaintext.fill(0)
        }
        return "v1." + b64u(sealed)
    }

    fun openText(value: String?, purpose: String, legacy: Boolean = false): String? {
        if (value == null) return null
        val prefixed = value.startsWith("v1.")
        require(prefixed || legacy) { "Invalid vault storage envelope." }
        val aad = if (prefixed) purpose.toByteArray(Charsets.UTF_8) else byteArrayOf()
        val plaintext = decrypt(aesKey(STORE_ALIAS), aad, unb64u(value.removePrefix("v1.")))
        return try {
            plaintext.toString(Charsets.UTF_8)
        } finally {
            plaintext.fill(0)
        }
    }

    private fun createAesKey(alias: String) {
        val generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore")
        generator.init(
            KeyGenParameterSpec.Builder(alias, KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT)
                .setKeySize(256)
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                .build(),
        )
        generator.generateKey()
    }

    private fun aesKey(alias: String): SecretKey {
        requireAvailable()
        val key = keyStore().getKey(alias, null) as? SecretKey
            ?: error("A phone vault storage key is unavailable.")
        val factory = SecretKeyFactory.getInstance("AES", "AndroidKeyStore")
        val info = factory.getKeySpec(key, KeyInfo::class.java) as KeyInfo
        requireHardware(info, key.encoded)
        check(info.keySize == 256 && KeyProperties.BLOCK_MODE_GCM in info.blockModes)
        return key
    }

    @Suppress("DEPRECATION")
    private fun requireHardware(info: KeyInfo, encoded: ByteArray?) {
        val hardwareBacked = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            info.securityLevel == KeyProperties.SECURITY_LEVEL_TRUSTED_ENVIRONMENT ||
                info.securityLevel == KeyProperties.SECURITY_LEVEL_STRONGBOX
        } else {
            info.isInsideSecureHardware
        }
        VaultPolicy.requireHardware(hardwareBacked && info.origin == KeyProperties.ORIGIN_GENERATED, encoded)
    }

    private fun encrypt(key: SecretKey, aad: ByteArray, plaintext: ByteArray): ByteArray {
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(Cipher.ENCRYPT_MODE, key)
        require(cipher.iv.size == IV_BYTES)
        cipher.updateAAD(aad)
        return cipher.iv + cipher.doFinal(plaintext)
    }

    private fun decrypt(key: SecretKey, aad: ByteArray, blob: ByteArray): ByteArray {
        require(blob.size > IV_BYTES + 16) { "Invalid vault ciphertext." }
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(Cipher.DECRYPT_MODE, key, GCMParameterSpec(128, blob, 0, IV_BYTES))
        if (aad.isNotEmpty()) cipher.updateAAD(aad)
        return cipher.doFinal(blob, IV_BYTES, blob.size - IV_BYTES)
    }

    internal fun wrap(header: Map<String, Any?>, key: ByteArray): Map<String, String> {
        require(key.size == KEY_BYTES)
        val aad = Jcs.encode(header)
        val prefix = wrapPrefix(aad)
        val encoded = Base64.getUrlEncoder().withoutPadding().encode(key)
        val plaintext = ByteArray(prefix.size + encoded.size + WRAP_SUFFIX.size)
        prefix.copyInto(plaintext)
        encoded.copyInto(plaintext, prefix.size)
        WRAP_SUFFIX.copyInto(plaintext, prefix.size + encoded.size)
        encoded.fill(0)
        return try {
            mapOf("alg" to WRAP_ALGORITHM, "blob" to b64u(encrypt(aesKey(MASTER_ALIAS), aad, plaintext)))
        } finally {
            plaintext.fill(0)
        }
    }

    internal fun openWrap(header: Map<String, Any?>, wrap: JSONObject): ByteArray {
        require(wrap.length() == 2 && wrap.getString("alg") == WRAP_ALGORITHM)
        val aad = Jcs.encode(header)
        val plaintext = decrypt(aesKey(MASTER_ALIAS), aad, unb64u(wrap.getString("blob")))
        val prefix = wrapPrefix(aad)
        try {
            require(plaintext.size == prefix.size + ENCODED_KEY_BYTES + WRAP_SUFFIX.size &&
                prefix.indices.all { plaintext[it] == prefix[it] } &&
                WRAP_SUFFIX.indices.all { plaintext[plaintext.size - WRAP_SUFFIX.size + it] == WRAP_SUFFIX[it] }) {
                "The wrapped vault key does not match its expected header."
            }
            val encoded = plaintext.copyOfRange(prefix.size, prefix.size + ENCODED_KEY_BYTES)
            return try {
                Base64.getUrlDecoder().decode(encoded)
            } finally {
                encoded.fill(0)
            }
        } finally {
            plaintext.fill(0)
        }
    }

    private fun wrapPrefix(aad: ByteArray): ByteArray =
        "{\"header\":".toByteArray(Charsets.US_ASCII) + aad + ",\"key\":\"".toByteArray(Charsets.US_ASCII)

    data class Recovery(val hpkePublic: ByteArray, val signPublic: ByteArray)

    fun envelopeJson(body: Map<String, Any?>): JSONObject =
        JSONObject(signedBytes(body).toString(Charsets.UTF_8))

    internal fun signedBytes(body: Map<String, Any?>): ByteArray =
        VaultWire.sign(body, signerPublic(), signer())

    fun bodyDigest(body: Any): String = VaultWire.digest(body)

    fun randomBytes(size: Int): ByteArray = ByteArray(size).also(random::nextBytes)

    companion object {
        private val keyCreation = Any()
        private const val IV_BYTES = 12
        private const val ENCODED_KEY_BYTES = 43
        private const val WRAP_ALGORITHM = "android-keystore-aes-gcm"
        private val WRAP_SUFFIX = "\"}".toByteArray(Charsets.US_ASCII)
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

        internal fun ingressPublic(privateKey: ByteArray): ByteArray =
            X25519PrivateKeyParameters(privateKey, 0).generatePublicKey().encoded

        internal class RecoveryAccess(
            val pins: Recovery,
            val open: (Map<String, Any?>, JSONObject) -> ByteArray,
        )

        internal fun signRestore(vaultId: ByteArray, entropy: ByteArray, body: Map<String, Any?>): JSONObject {
            val seed = hkdf(entropy, vaultId, "aether/v1/recovery-sign")
            try {
                val private = Ed25519PrivateKeyParameters(seed, 0)
                val kid = b64u(sha256(private.generatePublicKey().encoded))
                val protected = b64u(Jcs.encode(mapOf("alg" to "Ed25519", "kid" to kid)))
                val message = "$protected.${b64u(Jcs.encode(body))}".toByteArray(Charsets.US_ASCII)
                val signer = Ed25519Signer()
                signer.init(true, private)
                signer.update(message, 0, message.size)
                return JSONObject().put("body", JSONObject(body)).put("protected", protected)
                    .put("signature", b64u(signer.generateSignature()))
            } finally {
                seed.fill(0)
            }
        }

        internal fun recovery(vaultId: ByteArray, entropy: ByteArray): Recovery =
            recoveryAccess(vaultId, entropy) { it.pins }

        internal fun <T> recoveryAccess(vaultId: ByteArray, entropy: ByteArray, use: (RecoveryAccess) -> T): T {
            require(vaultId.size == ID_BYTES && entropy.size == KEY_BYTES)
            val hpkeSeed = hkdf(entropy, vaultId, "aether/v1/recovery-hpke")
            val hpke = hpkeSuite()
            val pair = try {
                hpke.deriveKeyPair(hpkeSeed)
            } finally {
                hpkeSeed.fill(0)
            }
            val signSeed = hkdf(entropy, vaultId, "aether/v1/recovery-sign")
            val sign = try {
                Ed25519PrivateKeyParameters(signSeed, 0).generatePublicKey().encoded
            } finally {
                signSeed.fill(0)
            }
            val pins = Recovery(hpke.serializePublicKey(pair.public), sign)
            return use(RecoveryAccess(pins) { header, backup ->
                val expected = setOf("enc", "ct")
                VaultWire.exact(backup, expected)
                val enc = VaultWire.bytes(backup.getString("enc"), KEY_BYTES)
                val ciphertext = VaultWire.bytes(backup.getString("ct"), KEY_BYTES + 16)
                val context = hpke.setupBaseR(enc, pair, recoveryInfo)
                context.open(Jcs.encode(header), ciphertext)
            })
        }

        private val recoveryInfo = "aether/v1/recovery".toByteArray(Charsets.UTF_8)

        fun backupWrap(recoveryPublic: ByteArray, header: Map<String, Any?>, key: ByteArray): Map<String, String> {
            val hpke = hpkeSuite()
            val recipient = hpke.deserializePublicKey(recoveryPublic)
            val context = hpke.setupBaseS(recipient, recoveryInfo)
            val ciphertext = context.seal(Jcs.encode(header), key)
            return mapOf("enc" to b64u(context.encapsulation), "ct" to b64u(ciphertext))
        }

        internal fun hpkeSuite() = HPKE(
            HPKE.mode_base,
            HPKE.kem_X25519_SHA256,
            HPKE.kdf_HKDF_SHA256,
            HPKE.aead_AES_GCM256,
        )

        internal fun grantContext(recipient: ByteArray): HPKEContextWithEncapsulation {
            val hpke = hpkeSuite()
            return hpke.setupBaseS(hpke.deserializePublicKey(recipient), "aether/v1/grant".toByteArray(Charsets.US_ASCII))
        }

        internal fun grantBox(
            context: HPKEContextWithEncapsulation,
            header: Map<String, Any?>,
            refs: List<VaultKeyRef>,
            keys: List<ByteArray>,
        ): Map<String, String> {
            val plaintext = VaultWire.grantPlaintext(refs, keys)
            return try {
                mapOf("enc" to b64u(context.encapsulation), "ct" to b64u(context.seal(Jcs.encode(header), plaintext)))
            } finally {
                plaintext.fill(0)
            }
        }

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
            previous.fill(0)
            prk.fill(0)
            return output
        }

    }
}
