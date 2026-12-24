package com.antispeak.app.ui

import android.os.Handler
import android.os.Looper
import android.view.HapticFeedbackConstants
import android.view.MotionEvent
import android.view.View
import kotlin.math.hypot

/** Handles drag repositioning, tap-to-mute/barge-in, and long-press action menu gestures. */
class OverlayTouchController(
    private val view: View,
    private val onDrag: (dx: Int, dy: Int) -> Unit,
    private val onDragFinished: () -> Unit,
    private val onTap: () -> Unit,
    private val onLongPressProgress: (Float) -> Unit,
    private val onLongPress: () -> Unit,
) : View.OnTouchListener {
    private val handler = Handler(Looper.getMainLooper())
    private val dragSlopPx = 12f * view.resources.displayMetrics.density
    private var downRawX = 0f
    private var downRawY = 0f
    private var lastRawX = 0f
    private var lastRawY = 0f
    private var dragged = false
    private var closedByHold = false
    private var holdStartMs = 0L

    companion object {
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

    private fun cancelHold() {
        handler.removeCallbacks(progressRunnable)
        onLongPressProgress(0f)
    }

    override fun onTouch(v: View, event: MotionEvent): Boolean {
        return when (event.actionMasked) {
            MotionEvent.ACTION_DOWN -> {
                downRawX = event.rawX
                downRawY = event.rawY
                lastRawX = event.rawX
                lastRawY = event.rawY
                dragged = false
                closedByHold = false
                holdStartMs = System.currentTimeMillis()
                handler.postDelayed(progressRunnable, 120L)
                true
            }
            MotionEvent.ACTION_MOVE -> {
                val totalMove = hypot(event.rawX - downRawX, event.rawY - downRawY)
                if (!dragged && totalMove > dragSlopPx) {
                    dragged = true
                    cancelHold()
                }
                if (dragged) {
                    val dx = (event.rawX - lastRawX).toInt()
                    val dy = (event.rawY - lastRawY).toInt()
                    lastRawX = event.rawX
                    lastRawY = event.rawY
                    onDrag(dx, dy)
                }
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
}
