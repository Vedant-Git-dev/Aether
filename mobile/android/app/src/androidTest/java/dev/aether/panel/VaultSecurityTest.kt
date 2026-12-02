package dev.aether.panel

import android.app.KeyguardManager
import android.content.Context
import android.content.ContextWrapper
import android.content.SharedPreferences
import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import java.io.File
import java.util.UUID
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
        store.setPending(pending)
        val reopened = ShellStore(context, crypto)
        val afterRestart = reopened.pending()!!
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
    fun headlessIssuanceUsesPinnedWrapsAndDiscardsLateResultOnLock() {
        store.finishEnrollment(enrollment(), "synthetic-test-bearer", Long.MAX_VALUE)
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

        store.finishEnrollment(enrollment(), "synthetic-test-bearer", Long.MAX_VALUE)
        store.confirmControl(2, locked = false)
        assertNull(vault.prepareIssuance(2, "wrong", refs, 12) { fail("opened unpinned keys"); byteArrayOf() })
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

    private fun enrollment(): JSONObject =
        vault.buildGenesis("https://vault.example", vaultId, "synthetic-ticket", "synthetic-server-kid")
}
