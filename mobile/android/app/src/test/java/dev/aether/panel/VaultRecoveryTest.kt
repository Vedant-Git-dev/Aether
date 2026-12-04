package dev.aether.panel

import java.io.ByteArrayInputStream
import java.security.KeyPairGenerator
import java.security.spec.ECGenParameterSpec
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.spec.GCMParameterSpec
import javax.crypto.spec.SecretKeySpec
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class VaultRecoveryTest {
    private val entropy = ByteArray(32) { it.toByte() }
    private val vaultId = ByteArray(16) { it.toByte() }
    private val vault = VaultCrypto.b64u(vaultId)
    private val device = VaultCrypto.b64u(ByteArray(16) { 1 })
    private val serverKid = VaultCrypto.b64u(ByteArray(32) { 2 })
    private val signer = KeyPairGenerator.getInstance("EC").apply { initialize(ECGenParameterSpec("secp256r1")) }.generateKeyPair()
    private val public = signer.public.encoded.takeLast(65).toByteArray()
    private val origin = "https://vault.example"

    @Test
    fun bip39ChecksumAndRecoveryKeysMatchPublicVectors() {
        val zero = List(23) { "abandon" } + "art"
        assertEquals(zero, VaultRecovery.words(ByteArray(32)))
        assertArrayEquals(ByteArray(32), VaultRecovery.entropy(zero))
        assertThrows(Exception::class.java) { VaultRecovery.entropy(List(24) { "abandon" }) }
        assertThrows(Exception::class.java) { VaultRecovery.entropy(zero.dropLast(1)) }

        val fixture = vaultVector("recovery.json")
        val decoded = VaultRecovery.entropy(VaultRecovery.words(entropy))
        val keys = VaultCrypto.recovery(vaultId, decoded)
        assertEquals(fixture.getString("hpke_public"), VaultCrypto.b64u(keys.hpkePublic))
        assertEquals(fixture.getString("sign_public"), VaultCrypto.b64u(keys.signPublic))
    }

    @Test
    fun confirmationRejectsWrongWordsAndCancellationClearsEntropy() {
        val source = entropy.copyOf()
        val ceremony = VaultRecovery.Confirmation(source)
        val words = ceremony.reveal()
        assertNull(ceremony.confirm(VaultRecovery.words(ByteArray(32))))
        assertArrayEquals(entropy, ceremony.confirm(words))
        assertTrue(source.all { it == 0.toByte() })
        assertNull(ceremony.confirm(words))

        val cancelledSource = entropy.copyOf()
        val cancelled = VaultRecovery.Confirmation(cancelledSource)
        cancelled.reveal()
        cancelled.close()
        assertTrue(cancelledSource.all { it == 0.toByte() })
        assertNull(cancelled.confirm(words))
    }

    @Test
    fun exportVerificationRejectsPartialChangedAndAppendedContent() {
        val bytes = kit().bytes()
        VaultRecovery.verifyExport(bytes, ByteArrayInputStream(bytes))
        val changed = bytes.copyOf().apply { this[30] = 0 }
        for (saved in listOf(bytes.copyOf(bytes.size - 1), changed, bytes + 0.toByte())) {
            assertThrows(Exception::class.java) { VaultRecovery.verifyExport(bytes, ByteArrayInputStream(saved)) }
        }
    }

    @Test
    fun opensPythonBackupAndRejectsWrongHeader() {
        val fixture = vaultVector("wraps.json")
        val id = VaultCrypto.unb64u(fixture.getString("vault"))
        val backup = fixture.getJSONObject("backup")
        val header = VaultRecovery.categoryHeader(fixture.getString("vault"), fixture.getString("cat"), fixture.getInt("ver").toLong())
        assertArrayEquals(VaultCrypto.unb64u(fixture.getString("key")), VaultCrypto.recoveryAccess(id, entropy) {
            it.open(header, backup)
        })
        assertThrows(Exception::class.java) {
            VaultCrypto.recoveryAccess(id, entropy) { it.open(header + ("cat" to "workspace"), backup) }
        }
    }

    @Test
    fun restoresAllKeysAndRotationUsesOnlyPinnedPublicKey() {
        val fixture = kit()
        val receipt = VaultRecovery.parseReceipt(fixture.receiptBytes())
        val newMaster = KeyGenerator.getInstance("AES").apply { init(256) }.generateKey()
        val plaintext = "synthetic vault content".toByteArray()
        val initialKey = key(4)
        val encrypted = Cipher.getInstance("AES/GCM/NoPadding").apply {
            init(Cipher.ENCRYPT_MODE, SecretKeySpec(initialKey, "AES"))
        }
        val ciphertext = encrypted.doFinal(plaintext)
        var restored: List<VaultRecovery.RecoveredKey> = emptyList()
        VaultRecovery.read(fixture.bytes()).recover(receipt, entropy) { keys ->
            restored = keys
            assertEquals(8, keys.size)
            for (item in keys) {
                val encrypt = Cipher.getInstance("AES/GCM/NoPadding").apply { init(Cipher.ENCRYPT_MODE, newMaster) }
                encrypt.updateAAD(Jcs.encode(item.header))
                val wrapped = encrypt.doFinal(item.key)
                val decrypt = Cipher.getInstance("AES/GCM/NoPadding").apply {
                    init(Cipher.DECRYPT_MODE, newMaster, GCMParameterSpec(128, encrypt.iv))
                }
                decrypt.updateAAD(Jcs.encode(item.header))
                assertArrayEquals(item.key, decrypt.doFinal(wrapped))
            }
            val historical = keys.single { it.header["domain"] == "focus.chat" }
            assertArrayEquals(key(8), historical.key)
            val rotated = keys.single { it.header["cat"] == "memory" && it.header["ver"] == 2L }
            assertArrayEquals(key(7), rotated.key)
            val old = keys.single { it.header["cat"] == "memory" && it.header["ver"] == 1L }
            val decrypt = Cipher.getInstance("AES/GCM/NoPadding").apply {
                init(Cipher.DECRYPT_MODE, SecretKeySpec(old.key, "AES"), GCMParameterSpec(128, encrypted.iv))
            }
            assertArrayEquals(plaintext, decrypt.doFinal(ciphertext))
        }
        assertTrue(restored.all { item -> item.key.all { it == 0.toByte() } })
    }

    @Test
    fun rejectsIncompleteCorruptAndMismatchedKitBeforeDeliveringAnyKeys() {
        val original = kit()
        val cases = listOf({ kit(dropActive = true).bytes() }, { kit(corrupt = true).bytes() })
        cases.forEach { bytes ->
            assertThrows(Exception::class.java) {
                val candidate = VaultRecovery.read(bytes())
                candidate.recover(VaultRecovery.parseReceipt(candidate.receiptBytes()), entropy) { fail("partial restore") }
            }
        }
        val valid = VaultRecovery.read(original.bytes())
        val receipt = VaultRecovery.parseReceipt(original.receiptBytes())
        val altered = JSONObject(original.bytes().decodeToString()).put("origin", "https://changed.example")
        assertThrows(Exception::class.java) {
            VaultRecovery.read(Jcs.encode(altered)).recover(receipt, entropy) { fail("wrong pin") }
        }
        assertThrows(Exception::class.java) {
            valid.recover(receipt, ByteArray(32)) { fail("wrong phrase") }
        }
        assertFalse(original.bytes().decodeToString().contains(VaultCrypto.b64u(entropy)))
    }

    @Test
    fun replacementRetainsEveryBackupAndBindsIndependentReceipt() {
        val kit = kit()
        val receipt = VaultRecovery.parseReceipt(kit.receiptBytes())
        val device = VaultCrypto.b64u(ByteArray(16) { 33 })
        val body = kit.replacement(receipt, entropy, device, 5) { header, bytes ->
            mapOf("alg" to "android-keystore-aes-gcm", "blob" to VaultCrypto.b64u(Jcs.encode(header) + bytes.size.toByte()))
        }
        val before = JSONObject(kit.bytes().decodeToString()).getJSONObject("manifest").getJSONObject("body")
        assertEquals(receipt.digest, body["previous_digest"])
        assertEquals(5L, body["epoch"])
        assertEquals(3L, body["revision"])
        assertEquals(device, body["device"])
        for (field in listOf("entries", "historical_lookups")) {
            val rewrapped = body[field] as org.json.JSONArray
            val original = before.getJSONArray(field)
            for (index in 0 until original.length()) {
                assertEquals(original.getJSONObject(index).getJSONObject("backup").toString(),
                    rewrapped.getJSONObject(index).getJSONObject("backup").toString())
            }
        }
        assertThrows(Exception::class.java) {
            kit.replacement(receipt.copy(revision = 1), entropy, device, 5) { _, _ -> error("wrong receipt") }
        }
    }

    @Test
    fun successorRequiresBothReadbacksForTheSameDigest() {
        val draft = JSONObject()
        assertFalse(VaultRecovery.exported(draft, "successor"))
        draft.put("kit_digest", "successor")
        assertFalse(VaultRecovery.exported(draft, "successor"))
        draft.put("receipt_digest", "previous")
        assertFalse(VaultRecovery.exported(draft, "successor"))
        draft.put("receipt_digest", "successor")
        assertTrue(VaultRecovery.exported(draft, "successor"))
        assertFalse(VaultRecovery.exported(draft, "rebased"))
    }

    private fun key(marker: Int) = ByteArray(32) { marker.toByte() }

    private fun kit(dropActive: Boolean = false, corrupt: Boolean = false): VaultRecovery.Kit {
        val pins = VaultCrypto.recovery(vaultId, entropy)
        val dummyDeviceWrap = mapOf("alg" to "android-keystore-aes-gcm", "blob" to VaultCrypto.b64u(ByteArray(64)))
        val entries = VaultCrypto.CATEGORIES.mapIndexedNotNull { index, category ->
            if (dropActive && category == "workspace") return@mapIndexedNotNull null
            val header = VaultRecovery.categoryHeader(vault, category, 1)
            mapOf("cat" to category, "ver" to 1, "status" to if (category == "memory") "read_only" else "active",
                "wrap" to dummyDeviceWrap, "backup" to VaultCrypto.backupWrap(pins.hpkePublic, header, key(index + 1)))
        }.toMutableList()
        val nextHeader = VaultRecovery.categoryHeader(vault, "memory", 2)
        entries.add(4, mapOf("cat" to "memory", "ver" to 2, "status" to "active", "wrap" to dummyDeviceWrap,
            "backup" to VaultCrypto.backupWrap(pins.hpkePublic, nextHeader, key(7))))
        val lookup = VaultRecovery.lookupHeader(vault, "focus.chat", device)
        val lookupBackup = VaultCrypto.backupWrap(pins.hpkePublic, if (corrupt) lookup + ("domain" to "event.dedup") else lookup, key(8))
        val ingress = org.bouncycastle.crypto.params.X25519PrivateKeyParameters(key(2), 0).generatePublicKey().encoded
        val body = mapOf("v" to 1, "vault" to vault, "device" to device, "epoch" to 1, "type" to "manifest",
            "revision" to 2, "previous_digest" to VaultCrypto.b64u(ByteArray(32)),
            "recovery_public" to VaultCrypto.b64u(pins.hpkePublic), "recovery_verify" to VaultCrypto.b64u(pins.signPublic),
            "entries" to entries, "ingress_public" to listOf(mapOf("ver" to 1, "public" to VaultCrypto.b64u(ingress))),
            "historical_lookups" to listOf(mapOf("domain" to "focus.chat", "id" to device,
                "wrap" to dummyDeviceWrap, "backup" to lookupBackup)))
        val manifest = VaultWire.parse(VaultWire.sign(body, public, signer.private).decodeToString())
        return VaultRecovery.create(origin, serverKid, public, manifest)
    }
}
