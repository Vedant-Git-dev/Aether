package dev.aether.panel

internal object VaultDelegation {
    fun provision(
        header: Map<String, Any?>,
        recipient: ByteArray,
        refs: List<VaultKeyRef>,
        keys: List<ByteArray>,
        sign: (Map<String, Any?>) -> ByteArray,
    ): ByteArray {
        require(header["v"] == 1 && header["type"] in setOf("delegate_authorization", "delegate_permit"))
        require(VaultCrypto.b64u(VaultCrypto.sha256(recipient)) == header["delegate_recipient"])
        require(refs.size in 1..64 && keys.size == refs.size)
        require(header["refs"] == refs.map { mapOf("cat" to it.category, "ver" to it.version) })
        val hpke = VaultCrypto.hpkeSuite()
        val context = hpke.setupBaseS(
            hpke.deserializePublicKey(recipient),
            "aether/v1/delegate-package".toByteArray(Charsets.US_ASCII),
        )
        val box = VaultCrypto.grantBox(context, header, refs, keys)
        return sign(header + ("box" to box))
    }
}
