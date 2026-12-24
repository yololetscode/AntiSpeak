package com.antispeak.app.ui

import android.os.Handler
import android.os.Looper
import android.view.HapticFeedbackConstants
import android.view.MotionEvent
import android.view.View
import kotlin.math.hypot

/** Handles drag repositioning, Always-Listening tap/long-press, and Push-to-Talk gestures. */
class OverlayTouchController(
    private val view: View,
    private val onDrag: (dx: Int, dy: Int) -> Unit,
    private val onDragFinished: () -> Unit,
    private val onTap: () -> Unit,
    private val onLongPressProgress: (Float) -> Unit,
    private val onLongPress: () -> Unit,
    private val isPushToTalkMode: () -> Boolean = { false },
    private val isMenuShowing: () -> Boolean = { false },
    private val isAiSpeaking: () -> Boolean = { false },
    private val onPttStart: () -> Unit = {},
    private val onPttEnd: () -> Unit = {},
    private val onPttCancel: () -> Unit = {},
    private val onDismissMenu: () -> Unit = {},
) : View.OnTouchListener {
    private val handler = Handler(Looper.getMainLooper())
    private val dragSlopPx = DRAG_SLOP_DP * view.resources.displayMetrics.density
    private val pttMachine = PttTouchStateMachine()
    private var downRawX = 0f
    private var downRawY = 0f
    private var lastRawX = 0f
    private var lastRawY = 0f
    private var dragged = false
    private var closedByHold = false
    private var holdStartMs = 0L

    companion object {
        private const val DRAG_SLOP_DP = 12f
        private const val LONG_PRESS_DELAY_MS = 120L
        private const val LONG_PRESS_MS = 550L
        private const val PROGRESS_TICK_MS = 32L
    }

    private val progressRunnable = object : Runnable {
        override fun run() {
            val elapsed = System.currentTimeMillis() - holdStartMs
            val progress = (elapsed.toFloat() / LONG_PRESS_MS).coerceIn(0f, 1f)
            onLongPressProgress(progress)
            if (progress >= 1f) {
                closedByHold = true
                onLongPressProgress(0f)
                view.performHapticFeedback(HapticFeedbackConstants.LONG_PRESS)
                onLongPress()
                return
            }
            handler.postDelayed(this, PROGRESS_TICK_MS)
        }
    }

    /** Reset any latched Push-to-Talk gesture state when mode, mute, or connection changes. */
    fun resetPttState() {
        pttMachine.reset()
        cancelHold()
    }

    private fun cancelHold() {
        handler.removeCallbacks(progressRunnable)
        onLongPressProgress(0f)
    }

    override fun onTouch(v: View, event: MotionEvent): Boolean {
        if (isPushToTalkMode()) {
            return handlePushToTalkTouch(v, event)
        }
        return handleAlwaysListeningTouch(v, event)
    }

    private fun handlePushToTalkTouch(v: View, event: MotionEvent): Boolean {
        val nowMs = System.currentTimeMillis()
        return when (event.actionMasked) {
            MotionEvent.ACTION_DOWN -> {
                recordDownCoordinates(event)
                dispatchPttAction(v, pttMachine.onDown(nowMs, isMenuShowing(), isAiSpeaking()))
                true
            }
            MotionEvent.ACTION_MOVE -> {
                val totalMove = hypot(event.rawX - downRawX, event.rawY - downRawY)
                dispatchPttAction(v, pttMachine.onMove(nowMs, totalMove, dragSlopPx))
                if (pttMachine.isDragging) {
                    applyDragDelta(event)
                }
                true
            }
            MotionEvent.ACTION_UP -> {
                val wasDragging = pttMachine.isDragging
                dispatchPttAction(v, pttMachine.onUp(nowMs))
                if (wasDragging) onDragFinished()
                true
            }
            MotionEvent.ACTION_CANCEL -> {
                dispatchPttAction(v, pttMachine.onCancel())
                true
            }
            else -> false
        }
    }

    private fun dispatchPttAction(v: View, action: PttTouchAction) {
        when (action) {
            PttTouchAction.None -> Unit
            PttTouchAction.StartCapture -> {
                v.performHapticFeedback(HapticFeedbackConstants.VIRTUAL_KEY)
                onPttStart()
            }
            PttTouchAction.EndCapture -> {
                v.performHapticFeedback(HapticFeedbackConstants.VIRTUAL_KEY)
                onPttEnd()
            }
            PttTouchAction.CancelCapture -> onPttCancel()
            PttTouchAction.CancelAndOpenMenu -> {
                v.performHapticFeedback(HapticFeedbackConstants.LONG_PRESS)
                onPttCancel()
                onLongPress()
            }
            PttTouchAction.DismissMenu -> onDismissMenu()
        }
    }

    private fun handleAlwaysListeningTouch(v: View, event: MotionEvent): Boolean {
        return when (event.actionMasked) {
            MotionEvent.ACTION_DOWN -> {
                recordDownCoordinates(event)
                dragged = false
                closedByHold = false
                holdStartMs = System.currentTimeMillis()
                handler.postDelayed(progressRunnable, LONG_PRESS_DELAY_MS)
                true
            }
            MotionEvent.ACTION_MOVE -> {
                val totalMove = hypot(event.rawX - downRawX, event.rawY - downRawY)
                if (!dragged && totalMove > dragSlopPx) {
                    dragged = true
                    cancelHold()
                }
                if (dragged) applyDragDelta(event)
                true
            }
            MotionEvent.ACTION_UP -> {
                cancelHold()
                if (closedByHold) return true
                if (dragged) {
                    onDragFinished()
                    return true
                }
                v.performHapticFeedback(HapticFeedbackConstants.VIRTUAL_KEY)
                onTap()
                true
            }
            MotionEvent.ACTION_CANCEL -> {
                cancelHold()
                true
            }
            else -> false
        }
    }

    private fun recordDownCoordinates(event: MotionEvent) {
        downRawX = event.rawX
        downRawY = event.rawY
        lastRawX = event.rawX
        lastRawY = event.rawY
    }

    private fun applyDragDelta(event: MotionEvent) {
        val dx = (event.rawX - lastRawX).toInt()
        val dy = (event.rawY - lastRawY).toInt()
        lastRawX = event.rawX
        lastRawY = event.rawY
        onDrag(dx, dy)
    }
}
