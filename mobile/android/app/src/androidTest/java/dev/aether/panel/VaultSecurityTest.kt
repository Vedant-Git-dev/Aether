package dev.aether.panel

import android.app.KeyguardManager
import android.content.Context
import android.content.ContextWrapper
import android.content.SharedPreferences
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyInfo
import android.security.keystore.KeyProperties
import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import java.io.File
import java.security.KeyStore
import java.util.UUID
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKeyFactory
import javax.crypto.spec.GCMParameterSpec
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.After
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith

@RunWith(AndroidJUnit4::class)
class VaultSecurityTest {
    private val target = InstrumentationRegistry.getInstrumentation().targetContext
    private val name = "vault-instrumentation-${UUID.randomUUID()}"
    private val directory = File(target.noBackupFilesDir, name)
    private val context: Context = object : ContextWrapper(target) {
        override fun getApplicationContext(): Context = this
        override fun getSharedPreferences(name: String, mode: Int): SharedPreferences =
            target.getSharedPreferences(this@VaultSecurityTest.name, mode)

        override fun getFilesDir(): File = File(directory, "files").apply { mkdirs() }
        override fun getNoBackupFilesDir(): File = directory.apply { mkdirs() }
    }
    private val crypto = VaultCrypto(context)
    private val store = ShellStore(context, crypto)
    private val vault = DeviceVault(store, crypto)
    private val vaultId = VaultCrypto.b64u(ByteArray(16) { 1 })
    private val header = mapOf("v" to 1, "vault" to vaultId, "cat" to "memory", "ver" to 1)

    @Before
    fun useIsolatedEnrollment() {
        assertTrue("Set a device credential for custody instrumentation.",
            context.getSystemService(KeyguardManager::class.java).isDeviceSecure)
        crypto.ensureCustody()
    }

    @After
    fun removeTestData() {
        target.deleteSharedPreferences(name)
        directory.deleteRecursively()
    }

    @Test
    fun hardwareWrapAuthenticatesCategoryAndCiphertext() {
        val key = ByteArray(32) { 9 }
        val wrap = JSONObject(crypto.wrap(header, key))
        assertArrayEquals(key, crypto.openWrap(header, wrap))
        assertThrows(Exception::class.java) { crypto.openWrap(header + ("cat" to "media"), wrap) }

        val blob = VaultCrypto.unb64u(wrap.getString("blob"))
        blob[blob.lastIndex] = (blob.last().toInt() xor 1).toByte()
        wrap.put("blob", VaultCrypto.b64u(blob))
        assertThrows(Exception::class.java) { crypto.openWrap(header, wrap) }
    }

    @Test
    fun enrollmentRetryRetainsGenesisAndAuditUsesCiphertextOnly() {
        val pending = enrollment()
        val digest = pending.getJSONObject("request").getJSONObject("signed").getJSONObject("body").getString("manifest_digest")
        store.setPending(pending)
        assertNull(store.exportedEnrollment())
        assertFalse(store.markRecoveryExported("wrong digest", receiptOnly = false))
        assertTrue(store.markRecoveryExported(digest, receiptOnly = false))
        assertNull(store.exportedEnrollment())
        assertTrue(store.markRecoveryExported(digest, receiptOnly = true))
        val reopened = ShellStore(context, crypto)
        val afterRestart = reopened.exportedEnrollment()!!
        assertFalse(afterRestart.has("recovery"))
        assertEquals(pending.getJSONObject("request").toString(), afterRestart.getJSONObject("request").toString())
        reopened.finishEnrollment(afterRestart, "synthetic-test-bearer", Long.MAX_VALUE)
        assertEquals(pending.getJSONObject("request").getJSONObject("manifest").toString(), reopened.manifestPin()!!.signed.toString())

        val legacyLog = File(context.filesDir, "access.log")
        legacyLog.writeText("{\"at\":1,\"what\":\"panel sign-in\",\"decision\":\"approved\",\"epoch\":1}\n")
        reopened.record("memory", "granted", 15)
        val entries = JSONObject(reopened.accessLog(0)).getJSONArray("entries")
        assertFalse(legacyLog.exists())
        assertEquals(2, entries.length())
        assertEquals("approved", entries.getJSONObject(0).getString("decision"))
        assertEquals("memory", entries.getJSONObject(1).getString("category"))
        assertEquals(15, entries.getJSONObject(1).getInt("ttl"))
        val sealed = File(context.noBackupFilesDir, "vault-access.sealed").readText()
        assertFalse(sealed.contains("memory") || sealed.contains("approved"))
    }

    @Test
    fun exportedKitRecoversTheOriginalKeysUnderAFreshHardwareMaster() {
        val entropy = ByteArray(32) { (it + 1).toByte() }
        val serverPublic = crypto.signerPublic()
        val input = DeviceVault.Enrollment("https://vault.example", vaultId, "synthetic-ticket",
            crypto.signerId(serverPublic), VaultCrypto.b64u(serverPublic))
        val cancelled = VaultApi.Call().apply { cancel() }
        assertThrows(Exception::class.java) { vault.prepareEnrollment(input, entropy, cancelled) }
        assertNull(store.pending())
        assertThrows(Exception::class.java) { vault.enrol("", VaultApi.Call()) }

        vault.prepareEnrollment(input, entropy, VaultApi.Call())
        val draft = store.recoveryEnrollment()!!
        val kit = vault.recoveryKit()
        val words = VaultRecovery.words(entropy)
        for (artifact in listOf(draft.toString(), kit.bytes().decodeToString(), kit.receiptBytes().decodeToString())) {
            assertFalse(artifact.contains(VaultCrypto.b64u(entropy)))
            assertFalse(artifact.contains(words.joinToString(" ")))
        }
        val alias = "aether-recovery-test-${UUID.randomUUID()}"
        val keystore = KeyStore.getInstance("AndroidKeyStore").apply { load(null) }
        try {
            val master = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore").apply {
                init(KeyGenParameterSpec.Builder(alias, KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT)
                    .setKeySize(256).setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                    .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE).build())
            }.generateKey()
            val info = SecretKeyFactory.getInstance(KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore")
                .getKeySpec(master, KeyInfo::class.java) as KeyInfo
            assertTrue(info.isInsideSecureHardware)
            assertNull(master.encoded)
            val recovered = VaultRecovery.read(kit.bytes())
            val receipt = VaultRecovery.parseReceipt(kit.receiptBytes())
            recovered.recover(receipt, VaultRecovery.entropy(words)) { keys ->
                assertEquals(VaultCrypto.CATEGORIES.size, keys.size)
                for (item in keys) {
                    val aad = Jcs.encode(item.header)
                    val encrypt = Cipher.getInstance("AES/GCM/NoPadding").apply {
                        init(Cipher.ENCRYPT_MODE, master)
                        updateAAD(aad)
                    }
                    val ciphertext = encrypt.doFinal(item.key)
                    val decrypt = Cipher.getInstance("AES/GCM/NoPadding").apply {
                        init(Cipher.DECRYPT_MODE, master, GCMParameterSpec(128, encrypt.iv))
                        updateAAD(aad)
                    }
                    assertArrayEquals(item.key, decrypt.doFinal(ciphertext))
                }
            }
        } finally {
            keystore.deleteEntry(alias)
        }
    }

    @Test
    fun headlessIssuanceUsesPinnedWrapsAndDiscardsLateResultOnLock() {
        finishTestEnrollment()
        store.confirmControl(2, locked = false)
        val pin = store.manifestPin()!!
        val digest = pin.digest
        val entries = pin.signed.getJSONObject("body").getJSONArray("entries")
        val memory = (0 until entries.length()).map(entries::getJSONObject)
            .single { it.getString("cat") == "memory" }
        val source = crypto.openWrap(header, memory.getJSONObject("wrap"))
        val refs = listOf(VaultKeyRef("memory", 1))

        val ciphertext = vault.prepareIssuance(2, digest, refs, 12) { keys ->
            assertArrayEquals(source, keys.single())
            byteArrayOf(42)
        }
        assertArrayEquals(byteArrayOf(42), ciphertext)

        val late = vault.prepareIssuance(2, digest, refs, 12) {
            DeviceVault(ShellStore(context, crypto), crypto).lockLocal()
            byteArrayOf(42)
        }
        assertNull(late)
        assertTrue(ShellStore(context, crypto).locked)
        assertTrue(store.remoteLockPending)
        assertEquals(3L, store.issuanceEpoch())
        assertNull(vault.prepareIssuance(2, digest, refs, 12) { fail("opened after lock"); byteArrayOf() })

        store.confirmControl(3, locked = false)
        assertTrue(store.locked)
        assertEquals(4L, store.issuanceEpoch())
    }

    @Test
    fun legacyPairingWithoutManifestAndWrongDigestCannotOpenKeys() {
        context.getSharedPreferences("aether-shell", 0).edit()
            .putString("origin", "https://vault.example")
            .putString("vault_id", vaultId)
            .putString("device_id", vaultId)
            .putLong("epoch", 2)
            .putBoolean("locked", false)
            .commit()
        val refs = listOf(VaultKeyRef("memory", 1))
        assertNull(vault.prepareIssuance(2, "missing", refs, 12) { fail("opened unpinned keys"); byteArrayOf() })

        assertTrue(context.getSharedPreferences("aether-shell", 0).edit().clear().commit())
        finishTestEnrollment()
        store.confirmControl(2, locked = false)
        assertNull(vault.prepareIssuance(2, "wrong", refs, 12) { fail("opened unpinned keys"); byteArrayOf() })
    }

    @Test
    fun migrationGrantBindsOwnerPinAndRejectsReplayAndLocalLock() {
        finishTestEnrollment()
        val origin = "https://operator.example"
        val task = VaultCrypto.b64u(ByteArray(16) { 2 })
        val operator = java.security.KeyPairGenerator.getInstance("EC").apply { initialize(256) }.generateKeyPair()
        val encoded = operator.public.encoded
        val signer = encoded.copyOfRange(encoded.size - 65, encoded.size)
        val pin = DeviceVault.MigrationPin(origin, crypto.signerId(signer), task)
        val boot = VaultCrypto.b64u(ByteArray(16) { 3 })
        val now = System.currentTimeMillis() / 1000
        val body = mapOf(
            "v" to 1, "type" to "lease_request", "vault" to store.vaultId,
            "device" to store.deviceId, "epoch" to store.epoch, "boot" to boot,
            "task" to task, "operation" to "maintenance", "use_case" to "vault.migration",
            "request" to VaultCrypto.b64u(ByteArray(16) { 4 }),
            "nonce" to VaultCrypto.b64u(VaultCrypto.sha256(Jcs.encode(listOf(origin, boot, task)))),
            "iat" to now, "accept_until" to now + store.policy.acceptWindow,
            "refs" to listOf(mapOf("cat" to "memory", "ver" to 1)),
            "ttl" to 60, "epk" to VaultCrypto.b64u(ByteArray(32) { 5 }),
            "manifest_digest" to store.manifestPin()!!.digest,
        )
        val signed = JSONObject(VaultWire.sign(body, signer, operator.private).toString(Charsets.UTF_8))
        val wire = JSONObject().put("signer", VaultCrypto.b64u(signer)).put("request", signed)
        assertThrows(Exception::class.java) {
            vault.migrationGrant(pin.copy(origin = "https://other.example"), wire, VaultApi.Call())
        }
        assertThrows(Exception::class.java) {
            vault.migrationGrant(pin.copy(task = vaultId), wire, VaultApi.Call())
        }
        assertThrows(Exception::class.java) {
            vault.migrationGrant(pin.copy(kid = crypto.signerId(crypto.signerPublic())), wire, VaultApi.Call())
        }
        assertNotNull(vault.migrationGrant(pin, wire, VaultApi.Call()))
        assertThrows(Exception::class.java) { vault.migrationGrant(pin, wire, VaultApi.Call()) }
        assertTrue(vault.lockLocal())
        assertThrows(Exception::class.java) { vault.migrationGrant(pin, wire, VaultApi.Call()) }
    }

    @Test
    fun replayLedgerMetadataIsHardwareSealedAndSurvivesReopening() {
        val marker = LeaseLedger.Marker(2, "synthetic-private-request", "synthetic-private-nonce", "synthetic-private-digest")
        val stamp = LeaseLedger.Stamp(1, 1000)
        assertEquals(LeaseLedger.Result.ACCEPTED, store.leaseLedger().consume(marker, stamp))
        val reopened = ShellStore(context, crypto)
        assertEquals(LeaseLedger.Result.REPLAY, reopened.leaseLedger().consume(marker, stamp))
        val persisted = context.getSharedPreferences("aether-shell", 0).all
        assertEquals(setOf("lease_ledger_sealed"), persisted.keys)
        val envelope = persisted.getValue("lease_ledger_sealed") as String
        assertTrue(envelope.startsWith("v1."))
        assertFalse(envelope.contains("synthetic-private"))
        assertThrows(Exception::class.java) { crypto.openText(envelope, "other-purpose") }
    }

    private fun finishTestEnrollment() {
        val draft = enrollment()
        store.setPending(draft)
        val digest = draft.getJSONObject("request").getJSONObject("signed").getJSONObject("body").getString("manifest_digest")
        assertTrue(store.markRecoveryExported(digest, receiptOnly = false))
        assertNull(store.exportedEnrollment())
        assertTrue(store.markRecoveryExported(digest, receiptOnly = true))
        store.finishEnrollment(draft, "synthetic-test-bearer", Long.MAX_VALUE)
    }

    private fun enrollment(): JSONObject =
        vault.buildGenesis(
            "https://vault.example", vaultId, VaultCrypto.b64u(ByteArray(32) { 7 }),
            crypto.signerId(crypto.signerPublic()), ByteArray(32),
        )
}
