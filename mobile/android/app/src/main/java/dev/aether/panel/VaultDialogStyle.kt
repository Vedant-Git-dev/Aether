package dev.aether.panel

import android.content.Context
import android.content.res.ColorStateList
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.graphics.drawable.RippleDrawable
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.TextView
import kotlin.math.roundToInt

internal class VaultDialogStyle(private val context: Context) {
    private val ink = Color.rgb(22, 24, 28)
    private val muted = Color.rgb(79, 84, 93)
    private val subtle = Color.rgb(240, 241, 244)
    private val brass = Color.rgb(138, 90, 0)

    fun dp(value: Int): Int = (value * context.resources.displayMetrics.density).roundToInt()

    fun surface(radius: Int = 16, fill: Int = subtle) = GradientDrawable().apply {
        setColor(fill)
        cornerRadius = dp(radius).toFloat()
    }

    fun label(copy: CharSequence, size: Float = 14f, heading: Boolean = false) = TextView(context).apply {
        text = copy
        textSize = size
        setTextColor(if (heading) ink else muted)
        if (heading) typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
    }

    fun action(label: Int, primary: Boolean = false, click: (Button) -> Unit) = Button(context).apply {
        setText(label)
        isAllCaps = false
        textSize = 14f
        setTextColor(if (primary) Color.WHITE else ink)
        minHeight = dp(48)
        setPadding(dp(16), dp(8), dp(16), dp(8))
        background = RippleDrawable(
            ColorStateList.valueOf(if (primary) 0x33FFFFFF else 0x2216181C),
            surface(radius = 8, fill = if (primary) ink else subtle),
            null,
        )
        filterTouchesWhenObscured = true
        setOnClickListener { click(this) }
    }

    fun field(input: EditText) = with(input) {
        setTextColor(ink)
        setHintTextColor(muted)
        setPadding(dp(12), dp(12), dp(12), dp(12))
        background = surface(radius = 8, fill = Color.WHITE).apply {
            setStroke(dp(1), 0x3816181C)
        }
        setOnFocusChangeListener { _, focused ->
            (background as GradientDrawable).setStroke(dp(1), if (focused) brass else 0x3816181C)
        }
    }

    fun recoveryWords(words: List<String>) = LinearLayout(context).apply {
        setPadding(dp(12), dp(8), dp(12), dp(8))
        background = surface()
        importantForAccessibility = android.view.View.IMPORTANT_FOR_ACCESSIBILITY_NO_HIDE_DESCENDANTS
        val rows = VaultRecovery.WORD_COUNT / 2
        for ((column, entries) in words.chunked(rows).withIndex()) {
            val list = LinearLayout(context).apply { orientation = LinearLayout.VERTICAL }
            for ((row, word) in entries.withIndex()) {
                list.addView(label(context.getString(R.string.recovery_word_item, column * rows + row + 1, word)).apply {
                    typeface = Typeface.MONOSPACE
                    setPadding(0, dp(2), 0, dp(2))
                })
            }
            addView(list, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
        }
    }
}
