package com.antispeak.app.ui

import android.content.Context
import android.graphics.Color
import android.graphics.PixelFormat
import android.graphics.drawable.GradientDrawable
import android.util.TypedValue
import android.view.Gravity
import android.view.MotionEvent
import android.view.View
import android.view.WindowManager
import android.widget.LinearLayout
import android.widget.TextView
import com.antispeak.app.R

/** Compact floating overlay menu shown on long press of the ribbon avatar. */
class OverlayActionMenu(
    private val context: Context,
    private val windowManager: WindowManager,
    private val onToggleMute: () -> Unit,
    private val onTogglePushToTalk: () -> Unit,
    private val onOpenSettings: () -> Unit,
    private val onClose: () -> Unit,
) {
    private var menuView: View? = null

    companion object {
        private const val CORNER_RADIUS_DP = 14f
        private const val BORDER_WIDTH_DP = 1f
        private const val PADDING_H_DP = 10f
        private const val PADDING_V_DP = 8f
        private const val BUTTON_PADDING_H_DP = 14f
        private const val BUTTON_MIN_HEIGHT_DP = 44f
        private const val GAP_DP = 6f
        private const val ANCHOR_OFFSET_DP = 8f
        private const val MENU_ESTIMATED_HEIGHT_DP = 216f
        private const val MENU_ESTIMATED_WIDTH_DP = 176f
        private const val LABEL_TEXT_SP = 14f

        private val SURFACE_COLOR = Color.parseColor("#EB111827")
        private val BORDER_COLOR = Color.parseColor("#38FFFFFF")
        private val ACTIVE_TEXT_COLOR = Color.parseColor("#F8FAFC")
        private val MUTED_TINT_COLOR = Color.parseColor("#F59E0B")
        private val PTT_TINT_COLOR = Color.parseColor("#A78BFA")
        private val CLOSE_RED_COLOR = Color.parseColor("#EA4335")
        private val BUTTON_BG_COLOR = Color.parseColor("#1FFFFFFF")
        private val CLOSE_BG_COLOR = Color.parseColor("#24EA4335")
    }

    /** Return true while the floating menu window is currently attached. */
    fun isShowing(): Boolean = menuView != null

    /** Dismiss the floating menu if visible. */
    fun dismiss() {
        val current = menuView ?: return
        menuView = null
        runCatching { windowManager.removeView(current) }
    }

    /** Show the Mute/Unmute, Input Mode, Settings, and Close action menu anchored to the ribbon. */
    fun show(anchorParams: WindowManager.LayoutParams, isMuted: Boolean, pushToTalk: Boolean = false) {
        dismiss()
        val container = buildMenuView(isMuted, pushToTalk)
        val density = context.resources.displayMetrics.density
        val screenWidth = context.resources.displayMetrics.widthPixels
        val screenHeight = context.resources.displayMetrics.heightPixels
        val estWidth = (MENU_ESTIMATED_WIDTH_DP * density).toInt()
        val estHeight = (MENU_ESTIMATED_HEIGHT_DP * density).toInt()
        val offsetPx = (ANCHOR_OFFSET_DP * density).toInt()

        val belowY = anchorParams.y + anchorParams.height + offsetPx
        val aboveY = anchorParams.y - estHeight - offsetPx
        val targetY = if (belowY + estHeight <= screenHeight) belowY else aboveY.coerceAtLeast(0)
        val centeredX = anchorParams.x + (anchorParams.width - estWidth) / 2
        val targetX = centeredX.coerceIn(0, (screenWidth - estWidth).coerceAtLeast(0))

        val params = WindowManager.LayoutParams(
            WindowManager.LayoutParams.WRAP_CONTENT,
            WindowManager.LayoutParams.WRAP_CONTENT,
            WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY,
            WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE or
                WindowManager.LayoutParams.FLAG_WATCH_OUTSIDE_TOUCH or
                WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN,
            PixelFormat.TRANSLUCENT,
        ).apply {
            gravity = Gravity.TOP or Gravity.START
            x = targetX
            y = targetY
        }

        menuView = container
        runCatching { windowManager.addView(container, params) }
            .onFailure { menuView = null }
    }

    private fun dp(value: Float): Int = (value * context.resources.displayMetrics.density).toInt()

    private fun buildMenuView(isMuted: Boolean, pushToTalk: Boolean): View {
        val root = LinearLayout(context).apply {
            orientation = LinearLayout.VERTICAL
            minimumWidth = dp(MENU_ESTIMATED_WIDTH_DP)
            setPadding(dp(PADDING_H_DP), dp(PADDING_V_DP), dp(PADDING_H_DP), dp(PADDING_V_DP))
            background = GradientDrawable().apply {
                shape = GradientDrawable.RECTANGLE
                cornerRadius = CORNER_RADIUS_DP * context.resources.displayMetrics.density
                setColor(SURFACE_COLOR)
                setStroke(dp(BORDER_WIDTH_DP).coerceAtLeast(1), BORDER_COLOR)
            }
            setOnTouchListener { _, event ->
                if (event.actionMasked == MotionEvent.ACTION_OUTSIDE) {
                    dismiss()
                    true
                } else {
                    false
                }
            }
        }

        val muteLabel = context.getString(
            if (isMuted) R.string.action_unmute_mic else R.string.action_mute_mic,
        )
        val muteButton = buildActionButton(
            label = muteLabel,
            textColor = if (isMuted) MUTED_TINT_COLOR else ACTIVE_TEXT_COLOR,
            backgroundColor = BUTTON_BG_COLOR,
        ) {
            dismiss()
            onToggleMute()
        }
        val modeLabel = context.getString(
            if (pushToTalk) R.string.action_mode_always_listen else R.string.action_mode_ptt,
        )
        val modeButton = buildActionButton(
            label = modeLabel,
            textColor = if (pushToTalk) PTT_TINT_COLOR else ACTIVE_TEXT_COLOR,
            backgroundColor = BUTTON_BG_COLOR,
        ) {
            dismiss()
            onTogglePushToTalk()
        }
        val settingsButton = buildActionButton(
            label = context.getString(R.string.action_settings),
            textColor = ACTIVE_TEXT_COLOR,
            backgroundColor = BUTTON_BG_COLOR,
        ) {
            dismiss()
            onOpenSettings()
        }
        val closeButton = buildActionButton(
            label = context.getString(R.string.action_close),
            textColor = CLOSE_RED_COLOR,
            backgroundColor = CLOSE_BG_COLOR,
        ) {
            dismiss()
            onClose()
        }

        fun makeMarginParams(): LinearLayout.LayoutParams = LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT,
            LinearLayout.LayoutParams.WRAP_CONTENT,
        ).apply { topMargin = dp(GAP_DP) }

        root.addView(
            muteButton,
            LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT,
            ),
        )
        root.addView(modeButton, makeMarginParams())
        root.addView(settingsButton, makeMarginParams())
        root.addView(closeButton, makeMarginParams())
        return root
    }

    private fun buildActionButton(
        label: String,
        textColor: Int,
        backgroundColor: Int,
        onClick: () -> Unit,
    ): TextView {
        return TextView(context).apply {
            text = label
            setTextColor(textColor)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, LABEL_TEXT_SP)
            gravity = Gravity.CENTER
            minHeight = dp(BUTTON_MIN_HEIGHT_DP)
            setPadding(dp(BUTTON_PADDING_H_DP), 0, dp(BUTTON_PADDING_H_DP), 0)
            background = GradientDrawable().apply {
                shape = GradientDrawable.RECTANGLE
                cornerRadius = (CORNER_RADIUS_DP - 4f) * context.resources.displayMetrics.density
                setColor(backgroundColor)
            }
            setOnClickListener { onClick() }
        }
    }
}
