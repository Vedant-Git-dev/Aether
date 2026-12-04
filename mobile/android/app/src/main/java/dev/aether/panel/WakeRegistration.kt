package dev.aether.panel

internal class WakeRegistration(
    private val load: () -> String?,
    private val save: (String) -> Unit,
    private val generate: () -> String,
    private val subscribe: (String) -> Boolean,
    private val publish: (String) -> Boolean,
) {
    fun refresh(): Boolean {
        val topic = load() ?: generate().also(save)
        return subscribe(topic) && publish(topic)
    }
}
