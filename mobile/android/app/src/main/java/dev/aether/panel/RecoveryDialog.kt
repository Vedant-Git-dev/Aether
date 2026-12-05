package dev.aether.panel

import android.app.Activity
import android.app.AlertDialog
import android.os.Build
import android.text.InputType
import android.view.Gravity
import android.view.View
import android.view.WindowManager
import android.view.inputmethod.EditorInfo
import android.view.inputmethod.InputMethodManager
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.Toast
import java.util.Locale

internal class RecoveryDialog(
    private val activity: Activity,
    private val origin: String,
    private val restore: Boolean = false,
    private val verified: (ByteArray) -> Unit,
) {
    private val style = VaultDialogStyle(activity)
    private val ceremony = if (restore) null else VaultRecovery.Confirmation()
    private var words = ceremony?.reveal().orEmpty()
    private var capture: RecoveryCaptureActivity.Request? = null
    private val input = object : EditText(activity) {
        override fun onTextContextMenuItem(id: Int): Boolean = false
    }.apply {
        inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_VISIBLE_PASSWORD or
            InputType.TYPE_TEXT_FLAG_MULTI_LINE or InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS
        imeOptions = EditorInfo.IME_FLAG_NO_PERSONALIZED_LEARNING or EditorInfo.IME_FLAG_NO_EXTRACT_UI
        importantForAccessibility = View.IMPORTANT_FOR_ACCESSIBILITY_NO
        isSaveEnabled = false
        isLongClickable = false
        filterTouchesWhenObscured = true
        setHint(R.string.recovery_input_hint)
        textSize = 16f
        gravity = Gravity.TOP or Gravity.START
        minLines = 4
        style.field(this)
    }
    private val error = style.label("", 14f).apply {
        setTextColor(activity.getColor(R.color.aether_danger))
        accessibilityLiveRegion = View.ACCESSIBILITY_LIVE_REGION_POLITE
    }
    private val content = LinearLayout(activity).apply {
        orientation = LinearLayout.VERTICAL
        setPadding(style.dp(24), style.dp(8), style.dp(24), style.dp(16))
        isFocusableInTouchMode = true
        isSaveFromParentEnabled = false
        importantForAutofill = View.IMPORTANT_FOR_AUTOFILL_NO_EXCLUDE_DESCENDANTS
        if (Build.VERSION.SDK_INT >= 29) {
            importantForContentCapture = View.IMPORTANT_FOR_CONTENT_CAPTURE_NO_EXCLUDE_DESCENDANTS
        }
    }
    private val scroll = ScrollView(activity).apply { addView(content) }
    private val dialog = AlertDialog.Builder(activity)
        .setTitle(R.string.recovery_title)
        .setIconAttribute(android.R.attr.alertDialogIcon)
        .setView(scroll)
        .setNegativeButton(android.R.string.cancel, null)
        .create().apply {
            setOnDismissListener { clear() }
            window?.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
            window?.setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_ADJUST_RESIZE)
            if (Build.VERSION.SDK_INT >= 31) window?.setHideOverlayWindows(true)
        }

    fun show(): AlertDialog {
        if (restore) {
            showConfirmation()
        } else {
            val request = RecoveryCaptureActivity.Request(origin, words)
            capture = request
            if (runCatching { RecoveryCaptureActivity.launch(activity, request) }.isFailure) {
                cancel()
                Toast.makeText(activity, R.string.recovery_prepare_failed, Toast.LENGTH_LONG).show()
            }
        }
        return dialog
    }

    fun captureFinished() {
        val request = capture ?: return
        capture = null
        request.cancel()
        showConfirmation()
    }

    private fun showConfirmation() {
        confirmWords()
        dialog.show()
        dialog.window?.clearFlags(WindowManager.LayoutParams.FLAG_ALT_FOCUSABLE_IM)
    }

    fun cancel() {
        clear()
        dialog.dismiss()
    }

    private fun secure() {
        dialog.window?.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
    }

    private fun clear() {
        secure()
        capture?.cancel()
        capture = null
        ceremony?.close()
        words = emptyList()
        input.text.clear()
        content.removeAllViews()
    }

    private fun add(view: View, gap: Int = 8) {
        content.addView(view, LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT,
        ).apply { topMargin = style.dp(gap) })
    }

    private fun reviewWords() {
        secure()
        activity.getSystemService(InputMethodManager::class.java)
            ?.hideSoftInputFromWindow(input.windowToken, 0)
        dialog.window?.addFlags(WindowManager.LayoutParams.FLAG_ALT_FOCUSABLE_IM)
        content.removeAllViews()
        add(style.label(activity.getString(R.string.recovery_write_words, origin)), gap = 0)
        add(style.recoveryWords(words), gap = 12)
        add(style.action(R.string.recovery_confirm_words, primary = true) { confirmWords() })
        resetScroll()
    }

    private fun confirmWords() {
        secure()
        dialog.window?.clearFlags(WindowManager.LayoutParams.FLAG_ALT_FOCUSABLE_IM)
        content.removeAllViews()
        add(style.label(activity.getString(
            if (restore) R.string.recovery_restore_words else R.string.recovery_enter_words,
            origin,
        )), gap = 0)
        add(input, gap = 12)
        add(error)
        add(style.action(R.string.recovery_verify_words, primary = true) { verify() })
        if (!restore) add(style.action(R.string.recovery_review_words) { reviewWords() })
        resetScroll()
    }

    private fun resetScroll() {
        content.requestFocus()
        scroll.scrollTo(0, 0)
    }

    private fun verify() {
        val entered = input.text.toString().trim().lowercase(Locale.ROOT).split(Regex("\\s+"))
        val entropy = if (restore) runCatching { VaultRecovery.entropy(entered) }.getOrNull()
            else ceremony?.confirm(entered)
        if (entropy == null) {
            error.setText(if (entered.size == VaultRecovery.WORD_COUNT) R.string.recovery_words_mismatch
                else R.string.recovery_word_count)
            return
        }
        cancel()
        verified(entropy)
    }
}
