package dev.aether.panel

import android.content.Context
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.TextView
import kotlin.math.roundToInt

/**
 * The few pieces of the dialogs' own layout that a theme cannot express: a
 * quiet block on the surface, a heading and body label, the recovery word
 * list, and the one action that needs the primary variant. Every value comes
 * from the same resources the theme uses, so light and dark resolve on their
 * own and nothing here restates a colour or a size.
 *
 * The plain controls do not go through this class at all: @style/Aether styles
 * every Button, EditText and CheckBox in the app at construction, so a screen
 * that just wants the shared look does nothing.
 */
internal class VaultDialogStyle(private val context: Context) {
    fun dp(value: Int): Int = (value * context.resources.displayMetrics.density).roundToInt()

    private fun color(id: Int): Int = context.getColor(id)

    /** A quiet block on the surface, at the card radius or the inset one. */
    fun surface(
        radius: Int = R.dimen.aether_radius_card,
        fill: Int = R.color.aether_subtle,
    ) = GradientDrawable().apply {
        setColor(color(fill))
        cornerRadius = context.resources.getDimension(radius)
    }

    fun label(copy: CharSequence, size: Float = 14f, heading: Boolean = false) = TextView(context).apply {
        text = copy
        textSize = size
        setTextColor(color(if (heading) R.color.aether_ink else R.color.aether_ink_2))
        if (heading) typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
    }

    /** The web UI's primary variant: the ink ramp turned solid. */
    fun affirmative(button: Button): Button {
        button.background = context.getDrawable(R.drawable.aether_button_primary)
        button.setTextColor(context.getColorStateList(R.color.aether_button_text_primary))
        return button
    }

    fun action(label: Int, primary: Boolean = false, click: (Button) -> Unit) = Button(context).apply {
        setText(label)
        filterTouchesWhenObscured = true
        if (primary) affirmative(this)
        setOnClickListener { click(this) }
    }

    fun field(input: EditText) = with(input) {
        val origin = this@VaultDialogStyle.context
        setTextColor(origin.getColor(R.color.aether_ink))
        setHintTextColor(origin.getColor(R.color.aether_ink_3))
        val pad = origin.resources.getDimensionPixelSize(R.dimen.aether_field_padding)
        setPadding(pad, pad, pad, pad)
        background = origin.getDrawable(R.drawable.aether_field_background)
    }

    fun recoveryWords(words: List<String>) = LinearLayout(context).apply {
        setPadding(dp(12), dp(8), dp(12), dp(8))
        background = surface(radius = R.dimen.aether_radius_control)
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
