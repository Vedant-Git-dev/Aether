package dev.aether.panel

import android.app.Activity
import android.app.AlertDialog
import android.os.Build
import android.view.View
import android.view.WindowManager
import android.widget.Button
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView

/** Keeps phrase display and confirmation in native views with no system text input. */
internal class RecoveryDialog(
    private val activity: Activity,
    private val origin: String,
    private val restore: Boolean = false,
    private val verified: (ByteArray) -> Unit,
) {
    private val ceremony = if (restore) null else VaultRecovery.Confirmation()
    private val entered = mutableListOf<String>()
    private val phrase = TextView(activity).apply {
        text = ceremony?.reveal()?.mapIndexed { index, word -> "${index + 1}. $word" }?.joinToString("\n").orEmpty()
        textSize = 18f
        setTextIsSelectable(false)
        importantForAccessibility = View.IMPORTANT_FOR_ACCESSIBILITY_NO
    }
    private val content = LinearLayout(activity).apply {
        orientation = LinearLayout.VERTICAL
        setPadding(40, 16, 40, 16)
        isSaveFromParentEnabled = false
        importantForAutofill = View.IMPORTANT_FOR_AUTOFILL_NO_EXCLUDE_DESCENDANTS
        if (Build.VERSION.SDK_INT >= 29) {
            importantForContentCapture = View.IMPORTANT_FOR_CONTENT_CAPTURE_NO_EXCLUDE_DESCENDANTS
        }
        addView(TextView(activity).apply { text = activity.getString(R.string.recovery_write_words, origin) })
        addView(phrase)
        addView(button(activity.getString(R.string.recovery_confirm_words)) { confirmWords() })
    }
    private val dialog = AlertDialog.Builder(activity)
        .setTitle(R.string.recovery_title)
        .setView(ScrollView(activity).apply { addView(content) })
        .setNegativeButton(android.R.string.cancel, null)
        .create().apply {
            setOnDismissListener { clear() }
            window?.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
            if (Build.VERSION.SDK_INT >= 31) window?.setHideOverlayWindows(true)
        }

    fun show() {
        if (restore) confirmWords()
        dialog.show()
    }

    fun cancel() {
        clear()
        dialog.dismiss()
    }

    private fun clear() {
        ceremony?.close()
        entered.clear()
        phrase.text = ""
        content.removeAllViews()
    }

    private fun confirmWords() {
        phrase.text = ""
        content.removeAllViews()
        val prompt = TextView(activity)
        val choices = LinearLayout(activity).apply { orientation = LinearLayout.VERTICAL }
        var prefix = ""
        var retry = false

        fun refresh() {
            prompt.text = if (retry) activity.getString(R.string.recovery_words_mismatch) else
                activity.getString(R.string.recovery_enter_word, entered.size + 1, prefix)
            choices.removeAllViews()
            for (word in VaultRecovery.suggestions(prefix)) {
                choices.addView(button(word) {
                    entered.add(word)
                    prefix = ""
                    if (entered.size == VaultRecovery.WORD_COUNT) {
                        val entropy = if (restore) runCatching { VaultRecovery.entropy(entered) }.getOrNull()
                            else ceremony?.confirm(entered)
                        entered.clear()
                        if (entropy != null) {
                            cancel()
                            verified(entropy)
                            return@button
                        }
                        retry = true
                    }
                    refresh()
                }.apply { importantForAccessibility = View.IMPORTANT_FOR_ACCESSIBILITY_NO })
            }
        }

        if (restore) content.addView(TextView(activity).apply {
            text = activity.getString(R.string.recovery_restore_words, origin)
        })
        content.addView(prompt)
        for (letters in ('a'..'z').chunked(6)) {
            val row = LinearLayout(activity)
            for (letter in letters) {
                row.addView(button(letter.toString()) {
                    retry = false
                    if (prefix.length < 8) prefix += letter
                    refresh()
                }, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
            }
            content.addView(row)
        }
        content.addView(button(activity.getString(R.string.recovery_erase_letter)) {
            retry = false
            prefix = prefix.dropLast(1)
            refresh()
        })
        content.addView(choices)
        prompt.importantForAccessibility = View.IMPORTANT_FOR_ACCESSIBILITY_NO
        refresh()
        (content.parent as? ScrollView)?.scrollTo(0, 0)
    }

    private fun button(label: String, action: () -> Unit) = Button(activity).apply {
        text = label
        filterTouchesWhenObscured = true
        setOnClickListener { action() }
    }
}
