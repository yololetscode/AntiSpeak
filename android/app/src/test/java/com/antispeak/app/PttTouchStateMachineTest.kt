package com.antispeak.app

import com.antispeak.app.ui.PttTouchAction
import com.antispeak.app.ui.PttTouchStateMachine
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/** Unit tests covering Push-to-Talk hold, tap-latch, double-tap menu, drag, and barge-in. */
class PttTouchStateMachineTest {
    @Test
    fun holdToTalkStartsOnDownAndEndsOnRelease() {
        val machine = PttTouchStateMachine()
        assertEquals(
            PttTouchAction.StartCapture,
            machine.onDown(nowMs = 1000L, menuShowing = false, aiSpeaking = false),
        )
        assertTrue(machine.capturing)
        assertFalse(machine.latched)

        // Small jitter below drag slop does not cancel capture.
        assertEquals(
            PttTouchAction.None,
            machine.onMove(nowMs = 1200L, totalMovePx = 10f, dragSlopPx = 24f),
        )

        // Releasing after HOLD_PTT_MIN_MS finishes and dispatches capture.
        assertEquals(PttTouchAction.EndCapture, machine.onUp(nowMs = 1600L))
        assertFalse(machine.capturing)
        assertFalse(machine.latched)
    }

    @Test
    fun quickTapLatchesCaptureAndLaterTapEndsCapture() {
        val machine = PttTouchStateMachine()
        assertEquals(
            PttTouchAction.StartCapture,
            machine.onDown(nowMs = 1000L, menuShowing = false, aiSpeaking = false),
        )
        assertEquals(PttTouchAction.None, machine.onUp(nowMs = 1100L))
        assertTrue(machine.capturing)
        assertTrue(machine.latched)

        // Speaking for 2 seconds then tapping again ends and dispatches capture.
        assertEquals(
            PttTouchAction.None,
            machine.onDown(nowMs = 3100L, menuShowing = false, aiSpeaking = false),
        )
        assertEquals(PttTouchAction.EndCapture, machine.onUp(nowMs = 3180L))
        assertFalse(machine.capturing)
        assertFalse(machine.latched)
    }

    @Test
    fun doubleTapCancelsCaptureAndOpensActionMenu() {
        val machine = PttTouchStateMachine()
        assertEquals(
            PttTouchAction.StartCapture,
            machine.onDown(nowMs = 1000L, menuShowing = false, aiSpeaking = false),
        )
        assertEquals(PttTouchAction.None, machine.onUp(nowMs = 1070L))
        assertTrue(machine.latched)

        // Second quick tap within DOUBLE_TAP_WINDOW_MS cancels capture and opens menu.
        assertEquals(
            PttTouchAction.None,
            machine.onDown(nowMs = 1200L, menuShowing = false, aiSpeaking = false),
        )
        assertEquals(PttTouchAction.CancelAndOpenMenu, machine.onUp(nowMs = 1260L))
        assertFalse(machine.capturing)
        assertFalse(machine.latched)
    }

    @Test
    fun draggingCancelsInitialPressCapture() {
        val machine = PttTouchStateMachine()
        assertEquals(
            PttTouchAction.StartCapture,
            machine.onDown(nowMs = 1000L, menuShowing = false, aiSpeaking = false),
        )
        assertEquals(
            PttTouchAction.CancelCapture,
            machine.onMove(nowMs = 1090L, totalMovePx = 40f, dragSlopPx = 24f),
        )
        assertTrue(machine.isDragging)
        assertFalse(machine.capturing)
        assertEquals(PttTouchAction.None, machine.onUp(nowMs = 1400L))
        assertFalse(machine.isDragging)
    }

    @Test
    fun quickTapDuringAiSpeechInterruptsWithoutLatchingWhileHoldCaptures() {
        val machine = PttTouchStateMachine()
        // Quick tap while AI is speaking cancels playback without leaving mic open.
        assertEquals(
            PttTouchAction.StartCapture,
            machine.onDown(nowMs = 2000L, menuShowing = false, aiSpeaking = true),
        )
        assertEquals(PttTouchAction.CancelCapture, machine.onUp(nowMs = 2080L))
        assertFalse(machine.capturing)
        assertFalse(machine.latched)

        // Pressing and holding while AI is speaking interrupts and submits the spoken utterance.
        assertEquals(
            PttTouchAction.StartCapture,
            machine.onDown(nowMs = 4000L, menuShowing = false, aiSpeaking = true),
        )
        assertEquals(PttTouchAction.EndCapture, machine.onUp(nowMs = 5200L))
        assertFalse(machine.capturing)
    }

    @Test
    fun tapWhileMenuShowingDismissesMenuWithoutCapture() {
        val machine = PttTouchStateMachine()
        assertEquals(
            PttTouchAction.DismissMenu,
            machine.onDown(nowMs = 5000L, menuShowing = true, aiSpeaking = false),
        )
        assertFalse(machine.capturing)
        assertEquals(PttTouchAction.None, machine.onUp(nowMs = 5080L))
    }
}
