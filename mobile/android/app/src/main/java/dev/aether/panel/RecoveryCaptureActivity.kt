package dev.aether.panel

import android.app.Activity
import android.content.Intent
import android.os.Build
import android.os.Bundle
import android.view.View
import android.view.WindowManager.LayoutParams.FLAG_SECURE
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.ScrollView

/** An opaque window for saving the initial words while the vault window stays secure. */
internal class RecoveryCaptureActivity : Activity() {
    private var request: Request? = null
    private var content: LinearLayout? = null

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        window.addFlags(FLAG_SECURE)
        if (Build.VERSION.SDK_INT >= 33) setRecentsScreenshotEnabled(false)
        if (Build.VERSION.SDK_INT >= 31) window.setHideOverlayWindows(true)
        val incoming = pending.also { pending = null }
        if (incoming == null || incoming.words.isEmpty()) {
            finish()
            return
        }
        request = incoming
        incoming.dismiss = {
            hideWords()
            finish()
        }
    }

    override fun onResume() {
        super.onResume()
        val incoming = request ?: return
        val style = VaultDialogStyle(this)
        val body = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            isSaveFromParentEnabled = false
            importantForAutofill = View.IMPORTANT_FOR_AUTOFILL_NO_EXCLUDE_DESCENDANTS
            if (Build.VERSION.SDK_INT >= 29) {
                importantForContentCapture = View.IMPORTANT_FOR_CONTENT_CAPTURE_NO_EXCLUDE_DESCENDANTS
            }
            setPadding(style.dp(24), style.dp(24), style.dp(24), style.dp(24))
            fun add(view: View, gap: Int) {
                val params = LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT,
                )
                addView(view, params.apply {
                    topMargin = style.dp(gap)
                })
            }
            add(ImageView(this@RecoveryCaptureActivity).apply {
                setImageResource(R.drawable.ic_aether_mark)
                contentDescription = null
            }, 0)
            add(style.label(getString(R.string.recovery_title), 24f, heading = true), 8)
            add(style.label(getString(R.string.recovery_write_words, incoming.origin)), 8)
            add(style.recoveryWords(incoming.words), 16)
            add(style.label(getString(R.string.recovery_capture_notice)), 12)
            add(style.action(R.string.recovery_confirm_words, primary = true) {
                setResult(RESULT_OK)
                hideWords()
                finish()
            }, 16)
        }
        content = body
        setContentView(ScrollView(this).apply {
            // Opaque and from the theme: this screen sits over the window
            // background, and a fixed white left it white in dark mode.
            setBackgroundColor(getColor(R.color.aether_surface))
            fitsSystemWindows = true
            addView(body)
        })
        window.clearFlags(FLAG_SECURE)
    }

    override fun onPause() {
        hideWords()
        super.onPause()
    }

    override fun onDestroy() {
        request?.dismiss = null
        request = null
        super.onDestroy()
    }

    private fun hideWords() {
        window.addFlags(FLAG_SECURE)
        content?.removeAllViews()
        content = null
    }

    class Request(val origin: String, var words: List<String>) {
        var dismiss: (() -> Unit)? = null

        fun cancel() {
            if (pending === this) pending = null
            words = emptyList()
            dismiss?.invoke()
        }
    }

    companion object {
        const val REQUEST_CODE = 45
        private var pending: Request? = null

        fun launch(activity: Activity, request: Request) {
            check(pending == null)
            pending = request
            try {
                activity.startActivityForResult(Intent(activity, RecoveryCaptureActivity::class.java), REQUEST_CODE)
            } catch (error: RuntimeException) {
                request.cancel()
                throw error
            }
        }
    }
}
