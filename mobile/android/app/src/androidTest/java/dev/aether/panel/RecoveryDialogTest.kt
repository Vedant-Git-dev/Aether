package dev.aether.panel

import android.app.AlertDialog
import android.app.Instrumentation
import android.content.Intent
import android.os.SystemClock
import android.view.KeyEvent
import android.view.View
import android.view.ViewGroup
import android.view.Window
import android.view.WindowManager.LayoutParams.FLAG_ALT_FOCUSABLE_IM
import android.view.WindowManager.LayoutParams.FLAG_SECURE
import android.view.inputmethod.EditorInfo
import android.widget.EditText
import android.widget.TextView
import androidx.lifecycle.Lifecycle
import androidx.test.core.app.ActivityScenario
import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith

@RunWith(AndroidJUnit4::class)
class RecoveryDialogTest {
    @Test
    fun onlyTheInitialWordsWindowAllowsCapture() {
        val instrumentation = InstrumentationRegistry.getInstrumentation()
        val monitor = instrumentation.addMonitor(RecoveryCaptureActivity::class.java.name, null, false)
        try {
            ActivityScenario.launch(MainActivity::class.java).use { scenario ->
                var verified = false
                lateinit var dialog: AlertDialog
                scenario.onActivity { activity ->
                    dialog = activity.showRecoveryDialog(RecoveryDialog(activity, "https://vault.example") {
                        verified = true
                        it.fill(0)
                    })
                    assertTrue(activity.window.attributes.flags and FLAG_SECURE != 0)
                }

                val capture = requireNotNull(monitor.waitForActivityWithTimeout(5000))
                instrumentation.waitForIdleSync()
                minimizeAndOpenFromLauncher(instrumentation, capture.window, allowsCapture = true)
                lateinit var words: List<String>
                instrumentation.runOnMainSync {
                    assertEquals(0, capture.window.attributes.flags and FLAG_SECURE)
                    val labels = capture.window.decorView.descendants().filterIsInstance<TextView>()
                        .filter { wordLabel.matches(it.text.toString()) }.toList()
                    words = labels.map { wordLabel.matchEntire(it.text.toString())!!.groupValues[2] }
                    assertEquals(VaultRecovery.WORD_COUNT, words.size)
                }

                instrumentation.runOnMainSync {
                    capture.window.decorView.press(capture.getString(R.string.recovery_confirm_words))
                    assertTrue(capture.window.attributes.flags and FLAG_SECURE != 0)
                }
                scenario.moveToState(Lifecycle.State.RESUMED)
                scenario.onActivity { activity ->
                    val window = requireNotNull(dialog.window)
                    val view = window.decorView
                    assertTrue(window.attributes.flags and FLAG_SECURE != 0)
                    assertEquals(0, window.attributes.flags and FLAG_ALT_FOCUSABLE_IM)
                    assertFalse(view.descendants().filterIsInstance<TextView>().any {
                        wordLabel.matches(it.text.toString())
                    })
                    val input = view.descendants().filterIsInstance<EditText>().single()
                    assertFalse(input.isSaveEnabled)
                    assertTrue(input.imeOptions and EditorInfo.IME_FLAG_NO_PERSONALIZED_LEARNING != 0)
                    input.setText(words.take(12).joinToString(" "))
                }
                minimizeAndOpenFromLauncher(instrumentation, requireNotNull(dialog.window))
                scenario.onActivity { activity ->
                    assertTrue("The recovery screen must still be open after switching apps", dialog.isShowing)
                    val window = requireNotNull(dialog.window)
                    val view = window.decorView
                    fun press(label: Int) = view.press(activity.getString(label))
                    val input = view.descendants().filterIsInstance<EditText>().single()
                    assertTrue(input.text.toString() == words.take(12).joinToString(" "))
                    press(R.string.recovery_review_words)
                    assertTrue(window.attributes.flags and FLAG_SECURE != 0)
                    press(R.string.recovery_confirm_words)
                    assertEquals(12, input.text.toString().split(' ').size)
                    input.setText(words.joinToString("\n"))
                    press(R.string.recovery_verify_words)
                    assertTrue(verified)
                    assertTrue(input.text.isEmpty())
                    assertFalse(dialog.isShowing)
                }
            }
        } finally {
            instrumentation.removeMonitor(monitor)
        }
    }

    private fun minimizeAndOpenFromLauncher(
        instrumentation: Instrumentation,
        window: Window,
        allowsCapture: Boolean = false,
    ) {
        waitForWindow(instrumentation, window, foreground = true, secure = !allowsCapture)
        instrumentation.sendKeyDownUpSync(KeyEvent.KEYCODE_HOME)
        waitForWindow(instrumentation, window, foreground = false, secure = true)
        val context = instrumentation.targetContext
        val launch = requireNotNull(context.packageManager.getLaunchIntentForPackage(context.packageName))
        context.startActivity(launch.addFlags(Intent.FLAG_ACTIVITY_RESET_TASK_IF_NEEDED))
        waitForWindow(instrumentation, window, foreground = true, secure = !allowsCapture)
    }

    private fun waitForWindow(instrumentation: Instrumentation, window: Window, foreground: Boolean, secure: Boolean) {
        val deadline = SystemClock.uptimeMillis() + 5000
        do {
            var ready = false
            instrumentation.runOnMainSync {
                val protected = window.attributes.flags and FLAG_SECURE != 0
                ready = window.decorView.hasWindowFocus() == foreground && protected == secure
            }
            if (ready) return
            SystemClock.sleep(50)
        } while (SystemClock.uptimeMillis() < deadline)
        fail(if (foreground) "The recovery window did not reopen" else "The recovery window did not minimize")
    }

    @Test
    fun restoreRejectsAnInvalidPhraseAndCancelClearsInput() {
        ActivityScenario.launch(MainActivity::class.java).use { scenario ->
            scenario.onActivity { activity ->
                val interaction = RecoveryDialog(activity, "https://vault.example", restore = true) {
                    fail("Invalid phrase was accepted")
                }
                val dialog = interaction.show()
                val window = requireNotNull(dialog.window)
                val views = window.decorView.descendants()
                val input = views.filterIsInstance<EditText>().single()
                input.setText(List(24) { "abandon" }.joinToString(" "))
                views.filterIsInstance<TextView>().single {
                    it.text.toString() == activity.getString(R.string.recovery_verify_words)
                }.performClick()
                assertTrue(dialog.isShowing)
                assertTrue(window.attributes.flags and FLAG_SECURE != 0)
                interaction.cancel()
                assertTrue(input.text.isEmpty())
            }
        }
    }

    private fun View.press(label: String) {
        check(descendants().filterIsInstance<TextView>().single { it.text.toString() == label }.performClick())
    }

    private fun View.descendants(): Sequence<View> = sequence {
        yield(this@descendants)
        if (this@descendants is ViewGroup) {
            for (index in 0 until childCount) yieldAll(getChildAt(index).descendants())
        }
    }

    private val wordLabel = Regex("""(\d+)\s+([a-z]+)""")
}
