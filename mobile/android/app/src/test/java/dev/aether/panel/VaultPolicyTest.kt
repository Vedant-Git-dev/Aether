package dev.aether.panel

import java.nio.file.Files
import java.nio.file.Path
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertThrows
import org.junit.Test

class VaultPolicyTest {
    private val policy = sharedPolicy()

    @Test
    fun ttlUsesPackagedPolicyAndRejectsOutOfRangeRequests() {
        policy.checkTtl(1)
        policy.checkTtl(300)
        assertThrows(IllegalArgumentException::class.java) { policy.checkTtl(0) }
        assertThrows(IllegalArgumentException::class.java) { policy.checkTtl(301) }
        assertThrows(IllegalArgumentException::class.java) { VaultPolicy.parse("""{"v":2}""") }
        assertThrows(IllegalArgumentException::class.java) {
            VaultPolicy.parse("""{"v":1,"grant_ttl_min_seconds":1,"grant_ttl_max_seconds":5,"grant_ceiling_seconds":3}""")
        }
    }

    @Test
    fun onlyTheRegistrysOwnEntriesAndOperationsAreAdmitted() {
        val registry = VaultUseCases(
            """{"v":1,"operations":{"credential_write":["credentials","operations"],"panel_write":["operations"]},"use_cases":{"panel.credential_set":{"operation":"credential_write","categories":["credentials","operations"]}}}""",
        )
        val credential = listOf(VaultKeyRef("credentials", 1), VaultKeyRef("operations", 1))
        // the entry's declared operation is what it authorizes
        assertEquals(true, registry.permits("credential_write", "panel.credential_set", credential))
        // routine panel work cannot ride a credential entry
        assertEquals(false, registry.permits("panel_write", "panel.credential_set", credential))
        // an entry this registry does not carry is refused outright
        assertEquals(false, registry.permits("credential_write", "provider.setup", credential))
        // and no entry authorizes a key outside its own categories
        assertEquals(
            false,
            registry.permits("credential_write", "panel.credential_set", listOf(VaultKeyRef("memory", 1))),
        )
    }

    @Test
    fun hardwarePolicyRejectsSoftwareAndExportableKeys() {
        VaultPolicy.requireHardware(true, null)
        assertThrows(IllegalStateException::class.java) { VaultPolicy.requireHardware(false, null) }
        assertThrows(IllegalStateException::class.java) { VaultPolicy.requireHardware(true, byteArrayOf(1)) }
    }

    @Test
    fun genesisRecoveryMatchesTheSharedPublicKeys() {
        val vectors = Path.of(System.getProperty("aether.vectors.dir"))
        val fixture = JSONObject(Files.readAllBytes(vectors.resolve("recovery.json")).toString(Charsets.UTF_8))
        val keys = VaultCrypto.recovery(
            VaultCrypto.unb64u(fixture.getString("vault")),
            VaultCrypto.unb64u(fixture.getString("entropy")),
        )
        assertEquals(fixture.getString("hpke_public"), VaultCrypto.b64u(keys.hpkePublic))
        assertEquals(fixture.getString("sign_public"), VaultCrypto.b64u(keys.signPublic))
    }
}
