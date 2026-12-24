package com.antispeak.app.ui

/** Resulting action emitted by PttTouchStateMachine for a Push-to-Talk ribbon gesture. */
sealed class PttTouchAction {
    data object None : PttTouchAction()
    data object StartCapture : PttTouchAction()
    data object EndCapture : PttTouchAction()
    data object CancelCapture : PttTouchAction()
    data object CancelAndOpenMenu : PttTouchAction()
    data object DismissMenu : PttTouchAction()
}

/** Pure state machine disambiguating hold-to-talk, tap-to-talk, double-tap menu, and drag. */
class PttTouchStateMachine {
    var capturing: Boolean = false
        private set
    var latched: Boolean = false
        private set
    var isDragging: Boolean = false
        private set

    private var downAtMs: Long = 0L
    private var lastLatchTapUpMs: Long = 0L
    private var startedFromDown: Boolean = false
    private var startedWhileAiSpeaking: Boolean = false
    private var consumedByMenu: Boolean = false

    companion object {
        const val HOLD_PTT_MIN_MS: Long = 260L
        const val DOUBLE_TAP_WINDOW_MS: Long = 350L
        const val PTT_DRAG_UNLOCK_MS: Long = 320L
        const val ACTIVE_HOLD_SLOP_MULTIPLIER: Float = 2.0f
    }

    /** Reset all pending gesture state when leaving PTT mode, muting, or disconnecting. */
    fun reset() {
        capturing = false
        latched = false
        isDragging = false
        downAtMs = 0L
        lastLatchTapUpMs = 0L
        startedFromDown = false
        startedWhileAiSpeaking = false
        consumedByMenu = false
    }

    /** Handle finger press-down on the floating ribbon in Push-to-Talk mode. */
    fun onDown(nowMs: Long, menuShowing: Boolean, aiSpeaking: Boolean): PttTouchAction {
        isDragging = false
        downAtMs = nowMs
        startedFromDown = false
        startedWhileAiSpeaking = aiSpeaking
        consumedByMenu = menuShowing
        if (menuShowing) return PttTouchAction.DismissMenu
        if (latched) return PttTouchAction.None
        capturing = true
        startedFromDown = true
        return PttTouchAction.StartCapture
    }

    /** Handle finger motion; returns CancelCapture if movement transitions into a ribbon drag. */
    fun onMove(nowMs: Long, totalMovePx: Float, dragSlopPx: Float): PttTouchAction {
        if (consumedByMenu || isDragging) return PttTouchAction.None
        val heldLong = capturing && (nowMs - downAtMs) > PTT_DRAG_UNLOCK_MS
        val effectiveSlop = if (heldLong) dragSlopPx * ACTIVE_HOLD_SLOP_MULTIPLIER else dragSlopPx
        if (totalMovePx <= effectiveSlop) return PttTouchAction.None
        isDragging = true
        if (!startedFromDown || !capturing) return PttTouchAction.None
        capturing = false
        latched = false
        startedFromDown = false
        return PttTouchAction.CancelCapture
    }

    /** Handle finger lift; emits EndCapture, CancelCapture, CancelAndOpenMenu, or latches. */
    fun onUp(nowMs: Long): PttTouchAction {
        if (consumedByMenu) {
            consumedByMenu = false
            return PttTouchAction.None
        }
        if (isDragging) {
            isDragging = false
            return PttTouchAction.None
        }
        if (latched) return finishLatchedTap(nowMs)
        if (!startedFromDown) return PttTouchAction.None
        return finishDownPress(nowMs)
    }

    /** Cancel any active press-down capture when the OS aborts the touch stream. */
    fun onCancel(): PttTouchAction {
        isDragging = false
        consumedByMenu = false
        if (!startedFromDown || !capturing) return PttTouchAction.None
        capturing = false
        latched = false
        startedFromDown = false
        return PttTouchAction.CancelCapture
    }

    private fun finishLatchedTap(nowMs: Long): PttTouchAction {
        val sinceFirstTap = nowMs - lastLatchTapUpMs
        latched = false
        capturing = false
        lastLatchTapUpMs = 0L
        if (sinceFirstTap <= DOUBLE_TAP_WINDOW_MS) {
            return PttTouchAction.CancelAndOpenMenu
        }
        return PttTouchAction.EndCapture
    }

    private fun finishDownPress(nowMs: Long): PttTouchAction {
        startedFromDown = false
        val heldMs = nowMs - downAtMs
        if (heldMs >= HOLD_PTT_MIN_MS) {
            capturing = false
            return PttTouchAction.EndCapture
        }
        if (startedWhileAiSpeaking) {
            capturing = false
            return PttTouchAction.CancelCapture
        }
        // Quick tap while idle latches Push-to-Talk until the user taps again.
        latched = true
        lastLatchTapUpMs = nowMs
        return PttTouchAction.None
    }
}
