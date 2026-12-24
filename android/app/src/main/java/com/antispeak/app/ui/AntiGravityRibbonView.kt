package com.antispeak.app.ui

import android.animation.ValueAnimator
import android.content.Context
import android.graphics.BlurMaskFilter
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.LinearGradient
import android.graphics.Matrix
import android.graphics.Paint
import android.graphics.Path
import android.graphics.Shader
import android.view.View
import android.view.animation.LinearInterpolator
import com.antispeak.app.model.VoiceState
import kotlin.math.PI
import kotlin.math.sin

/** Floating AntiGravity glowing wave ribbon avatar rendered with hardware-accelerated paths. */
class AntiGravityRibbonView(context: Context) : View(context) {
    private val density = resources.displayMetrics.density
    private val gradientMatrix = Matrix()
    private val ribbonPath = Path()

    private val outerGlowPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.STROKE
        strokeCap = Paint.Cap.ROUND
        strokeJoin = Paint.Join.ROUND
        maskFilter = BlurMaskFilter(12f * density, BlurMaskFilter.Blur.NORMAL)
    }

    private val midRibbonPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.STROKE
        strokeCap = Paint.Cap.ROUND
        strokeJoin = Paint.Join.ROUND
    }

    private val coreFilamentPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.STROKE
        strokeCap = Paint.Cap.ROUND
        strokeJoin = Paint.Join.ROUND
        color = Color.WHITE
    }

    private var activeGradient: LinearGradient? = null
    private var state: VoiceState = VoiceState.CONNECTING
    private var pushToTalkStandby = false
    private var phase = 0f
    private var targetLevel = 0f
    private var smoothedLevel = 0f
    private var closeProgress = 0f

    private val animator = ValueAnimator.ofFloat(0f, (2.0 * PI).toFloat()).apply {
        duration = ANIMATION_CYCLE_MS
        repeatCount = ValueAnimator.INFINITE
        interpolator = LinearInterpolator()
        addUpdateListener {
            phase = it.animatedValue as Float
            smoothedLevel += (targetLevel - smoothedLevel) * LEVEL_SMOOTHING
            invalidate()
        }
    }

    companion object {
        const val WIDTH_DP = 156
        const val HEIGHT_DP = 54
        private const val ANIMATION_CYCLE_MS = 2800L
        private const val LEVEL_SMOOTHING = 0.22f
        private const val SAMPLE_SEGMENTS = 36

        // Exact AntiGravity icon spectrum gradient stops.
        private val SPECTRUM_COLORS = intArrayOf(
            Color.parseColor("#2D8CFF"),
            Color.parseColor("#34A853"),
            Color.parseColor("#FBBC04"),
            Color.parseColor("#EA4335"),
            Color.parseColor("#7B61FF"),
            Color.parseColor("#2D8CFF"),
        )
        private val SPECTRUM_POSITIONS = floatArrayOf(0f, 0.24f, 0.48f, 0.70f, 0.88f, 1f)
        private val MUTED_COLOR = Color.parseColor("#537FC4")
        private val PTT_STANDBY_COLOR = Color.parseColor("#7B61FF")
    }

    init {
        // Software layer ensures BlurMaskFilter renders cleanly on every Android GPU driver.
        setLayerType(LAYER_TYPE_SOFTWARE, null)
        contentDescription = "AntiSpeak glowing ribbon avatar"
    }

    /** Update the current voice state driving wave amplitude, speed, and color. */
    fun setVoiceState(newState: VoiceState) {
        state = newState
        invalidate()
    }

    /** Toggle calm violet standby rendering when Push-to-Talk is idle between presses. */
    fun setPushToTalkStandby(standby: Boolean) {
        if (pushToTalkStandby == standby) return
        pushToTalkStandby = standby
        invalidate()
    }

    /** Feed live normalized audio RMS (0f..1f) from mic or TTS playback. */
    fun setAudioLevel(level: Float) {
        targetLevel = level.coerceIn(0f, 1f)
    }

    /** Display subtle close progress feedback while the user holds a long press. */
    fun setCloseProgress(progress: Float) {
        closeProgress = progress.coerceIn(0f, 1f)
        scaleX = 1f - closeProgress * 0.14f
        scaleY = 1f - closeProgress * 0.14f
        alpha = 1f - closeProgress * 0.35f
        invalidate()
    }

    override fun onAttachedToWindow() {
        super.onAttachedToWindow()
        if (!animator.isStarted) animator.start()
    }

    override fun onDetachedFromWindow() {
        animator.cancel()
        super.onDetachedFromWindow()
    }

    override fun onSizeChanged(w: Int, h: Int, oldw: Int, oldh: Int) {
        super.onSizeChanged(w, h, oldw, oldh)
        if (w <= 0) return
        activeGradient = LinearGradient(
            0f,
            0f,
            w.toFloat(),
            0f,
            SPECTRUM_COLORS,
            SPECTRUM_POSITIONS,
            Shader.TileMode.REPEAT,
        )
    }

    override fun onDraw(canvas: Canvas) {
        super.onDraw(canvas)
        val widthF = width.toFloat()
        val heightF = height.toFloat()
        if (widthF <= 0f || heightF <= 0f) return

        val padX = 16f * density
        val centerY = heightF / 2f
        val spanX = (widthF - padX * 2f).coerceAtLeast(1f)
        val shift = (phase / (2.0 * PI).toFloat()) * widthF
        gradientMatrix.setTranslate(shift, 0f)
        val shader = activeGradient
        shader?.setLocalMatrix(gradientMatrix)

        val isMuted = state == VoiceState.MUTED
        val isPttStandby = pushToTalkStandby && state == VoiceState.LISTENING
        val solidColor = when {
            isMuted -> MUTED_COLOR
            isPttStandby -> PTT_STANDBY_COLOR
            else -> null
        }
        val amplitudePx = computeAmplitudePx(isPttStandby)
        val waveSpeed = if (state == VoiceState.THINKING) 2.2f else 1.0f

        outerGlowPaint.shader = if (solidColor != null) null else shader
        outerGlowPaint.color = solidColor ?: Color.WHITE
        outerGlowPaint.alpha = computeGlowAlpha(isMuted, isPttStandby)
        outerGlowPaint.strokeWidth = 10f * density

        midRibbonPaint.shader = if (solidColor != null) null else shader
        midRibbonPaint.color = solidColor ?: Color.WHITE
        midRibbonPaint.alpha = when {
            isMuted -> 140
            isPttStandby -> 195
            else -> 235
        }
        midRibbonPaint.strokeWidth = 4.2f * density

        coreFilamentPaint.alpha = when {
            isMuted -> 80
            isPttStandby -> 135
            else -> 195
        }
        coreFilamentPaint.strokeWidth = 1.6f * density

        // Draw three gently offset sinusoidal ribbon strands.
        drawWavePath(padX, spanX, centerY, amplitudePx, phase * waveSpeed, 1.8f, 0f)
        canvas.drawPath(ribbonPath, outerGlowPaint)

        drawWavePath(padX, spanX, centerY, amplitudePx * 0.72f, phase * waveSpeed + 1.3f, 2.3f, 0.25f)
        outerGlowPaint.alpha = computeGlowAlpha(isMuted, isPttStandby) / 2
        canvas.drawPath(ribbonPath, outerGlowPaint)

        drawWavePath(padX, spanX, centerY, amplitudePx, phase * waveSpeed, 1.8f, 0f)
        canvas.drawPath(ribbonPath, midRibbonPaint)

        drawWavePath(padX, spanX, centerY, amplitudePx * 0.55f, phase * waveSpeed - 0.6f, 2.0f, 0f)
        canvas.drawPath(ribbonPath, coreFilamentPaint)
    }

    private fun computeAmplitudePx(isPttStandby: Boolean): Float {
        if (isPttStandby) return 2.5f * density
        val base = when (state) {
            VoiceState.CONNECTING -> 2.4f
            VoiceState.LISTENING -> 3.6f
            VoiceState.USER_SPEAKING -> 6.0f + smoothedLevel * 10.5f
            VoiceState.THINKING -> 5.2f
            VoiceState.AI_SPEAKING -> 6.8f + smoothedLevel * 11.0f
            VoiceState.MUTED -> 1.8f
            VoiceState.CLOSING -> 2.0f
        }
        return base * density
    }

    private fun computeGlowAlpha(isMuted: Boolean, isPttStandby: Boolean): Int {
        if (isMuted) return 80
        val pulse = (sin(phase) * 0.5f + 0.5f)
        if (isPttStandby) return (110 + pulse * 35).toInt()
        return when (state) {
            VoiceState.CONNECTING -> (95 + pulse * 65).toInt()
            VoiceState.AI_SPEAKING, VoiceState.USER_SPEAKING -> (180 + smoothedLevel * 65).toInt().coerceAtMost(245)
            else -> (145 + pulse * 45).toInt()
        }
    }

    private fun drawWavePath(
        startX: Float,
        spanX: Float,
        centerY: Float,
        amplitudePx: Float,
        wavePhase: Float,
        cycles: Float,
        verticalOffsetRatio: Float,
    ) {
        ribbonPath.reset()
        for (step in 0..SAMPLE_SEGMENTS) {
            val t = step.toFloat() / SAMPLE_SEGMENTS
            val x = startX + t * spanX
            // Smooth sine envelope tapers both ends of the ribbon to zero cleanly.
            val envelope = sin(t * PI).toFloat()
            val y = centerY +
                sin(t * cycles * 2.0 * PI + wavePhase).toFloat() * amplitudePx * envelope +
                verticalOffsetRatio * amplitudePx * envelope
            if (step == 0) {
                ribbonPath.moveTo(x, y)
            } else {
                ribbonPath.lineTo(x, y)
            }
        }
    }
}
