package com.antispeak.app.service

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Intent
import android.content.pm.ServiceInfo
import android.graphics.PixelFormat
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.view.Gravity
import android.view.WindowManager
import androidx.core.app.NotificationCompat
import com.antispeak.app.MainActivity
import com.antispeak.app.R
import com.antispeak.app.audio.VoiceAudioEngine
import com.antispeak.app.model.ProtocolMessage
import com.antispeak.app.model.ServerEvent
import com.antispeak.app.model.VoiceState
import com.antispeak.app.network.VoiceSocketClient
import com.antispeak.app.security.KeystoreTokenStore
import com.antispeak.app.ui.AntiGravityRibbonView
import com.antispeak.app.ui.OverlayTouchController

/** Foreground service hosting the floating AntiGravity ribbon overlay and full-duplex voice link. */
class VoiceOverlayService : Service() {
    private val mainHandler = Handler(Looper.getMainLooper())
    private lateinit var tokenStore: KeystoreTokenStore
    private lateinit var windowManager: WindowManager
    private lateinit var audioEngine: VoiceAudioEngine
    private var ribbonView: AntiGravityRibbonView? = null
    private var layoutParams: WindowManager.LayoutParams? = null
    private var socketClient: VoiceSocketClient? = null

    private var currentState: VoiceState = VoiceState.CONNECTING
    private var muted = false
    private var shuttingDown = false

    companion object {
        const val ACTION_STOP = "com.antispeak.app.action.STOP"
        private const val CHANNEL_ID = "antispeak_overlay"
        private const val NOTIFICATION_ID = 4101
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        tokenStore = KeystoreTokenStore(this)
        windowManager = getSystemService(WINDOW_SERVICE) as WindowManager
        audioEngine = VoiceAudioEngine(
            context = this,
            onMicFrame = { pcm -> socketClient?.sendAudioFrame(pcm) },
            onMicLevel = { level ->
                if (currentState != VoiceState.AI_SPEAKING) {
                    mainHandler.post { ribbonView?.setAudioLevel(level) }
                }
            },
            onSpeakerLevel = { level ->
                mainHandler.post { ribbonView?.setAudioLevel(level) }
            },
        )
        startForegroundNotification()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent?.action == ACTION_STOP) {
            shutdownGracefully()
            return START_NOT_STICKY
        }
        val config = tokenStore.loadPairing()
        if (config == null) {
            shutdownGracefully()
            return START_NOT_STICKY
        }
        if (ribbonView == null) attachOverlay()
        if (socketClient == null) {
            audioEngine.start()
            socketClient = VoiceSocketClient(
                config = config,
                onConnected = { updateVoiceState(VoiceState.LISTENING) },
                onDisconnected = { updateVoiceState(VoiceState.CONNECTING) },
                onEvent = ::handleServerEvent,
                onAudioChunk = { pcm -> audioEngine.playChunk(pcm) },
            ).also { it.connect() }
        }
        return START_STICKY
    }

    private fun startForegroundNotification() {
        val manager = getSystemService(NotificationManager::class.java)
        val channel = NotificationChannel(
            CHANNEL_ID,
            getString(R.string.notif_channel_name),
            NotificationManager.IMPORTANCE_LOW,
        )
        manager.createNotificationChannel(channel)

        val settingsIntent = Intent(this, MainActivity::class.java)
            .putExtra(MainActivity.EXTRA_OPEN_SETTINGS, true)
            .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        val settingsPending = PendingIntent.getActivity(
            this,
            0,
            settingsIntent,
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
        )
        val stopIntent = Intent(this, VoiceOverlayService::class.java).setAction(ACTION_STOP)
        val stopPending = PendingIntent.getService(
            this,
            1,
            stopIntent,
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
        )

        val notification: Notification = NotificationCompat.Builder(this, CHANNEL_ID)
            .setSmallIcon(R.drawable.ic_launcher_ribbon)
            .setContentTitle(getString(R.string.notif_title))
            .setContentText(getString(R.string.notif_text))
            .setOngoing(true)
            .setPriority(NotificationCompat.PRIORITY_LOW)
            .addAction(0, getString(R.string.action_settings), settingsPending)
            .addAction(0, getString(R.string.action_close), stopPending)
            .build()

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            startForeground(
                NOTIFICATION_ID,
                notification,
                ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE,
            )
        } else {
            startForeground(NOTIFICATION_ID, notification)
        }
    }

    private fun attachOverlay() {
        val density = resources.displayMetrics.density
        val viewWidth = (AntiGravityRibbonView.WIDTH_DP * density).toInt()
        val viewHeight = (AntiGravityRibbonView.HEIGHT_DP * density).toInt()
        val screenWidth = resources.displayMetrics.widthPixels
        val savedPos = tokenStore.loadOverlayPosition()
        val startX = savedPos?.first ?: ((screenWidth - viewWidth) / 2)
        val startY = savedPos?.second ?: (80 * density).toInt()

        val params = WindowManager.LayoutParams(
            viewWidth,
            viewHeight,
            WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY,
            WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE or WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN,
            PixelFormat.TRANSLUCENT,
        ).apply {
            gravity = Gravity.TOP or Gravity.START
            x = startX
            y = startY
        }

        val view = AntiGravityRibbonView(this)
        view.setVoiceState(currentState)
        view.setOnTouchListener(
            OverlayTouchController(
                view = view,
                onDrag = { dx, dy -> moveOverlayBy(dx, dy) },
                onDragFinished = {
                    layoutParams?.let { tokenStore.saveOverlayPosition(it.x, it.y) }
                },
                onTap = ::handleRibbonTap,
                onLongPressProgress = { progress -> view.setCloseProgress(progress) },
                onLongPressClose = ::shutdownGracefully,
            ),
        )

        layoutParams = params
        ribbonView = view
        windowManager.addView(view, params)
    }

    private fun moveOverlayBy(dx: Int, dy: Int) {
        val params = layoutParams ?: return
        val view = ribbonView ?: return
        val maxX = (resources.displayMetrics.widthPixels - params.width).coerceAtLeast(0)
        val maxY = (resources.displayMetrics.heightPixels - params.height).coerceAtLeast(0)
        params.x = (params.x + dx).coerceIn(0, maxX)
        params.y = (params.y + dy).coerceIn(0, maxY)
        runCatching { windowManager.updateViewLayout(view, params) }
    }

    private fun handleRibbonTap() {
        if (currentState == VoiceState.AI_SPEAKING) {
            audioEngine.flushPlayback()
            socketClient?.sendControl(ProtocolMessage.encodeBargeIn())
            updateVoiceState(VoiceState.LISTENING)
            return
        }
        muted = !muted
        audioEngine.setMuted(muted)
        socketClient?.sendControl(ProtocolMessage.encodeMute(muted))
        updateVoiceState(if (muted) VoiceState.MUTED else VoiceState.LISTENING)
    }

    private fun handleServerEvent(event: ServerEvent) {
        when (event) {
            is ServerEvent.StateChanged -> updateVoiceState(event.state)
            is ServerEvent.SessionReady -> audioEngine.preparePlayback(event.ttsSampleRate)
            is ServerEvent.TtsStart -> audioEngine.preparePlayback(event.sampleRate)
            ServerEvent.TtsCancel -> audioEngine.flushPlayback()
            ServerEvent.TtsEnd -> mainHandler.post { ribbonView?.setAudioLevel(0f) }
            is ServerEvent.ErrorNotice, ServerEvent.Ignored -> Unit
        }
    }

    private fun updateVoiceState(next: VoiceState) {
        currentState = next
        mainHandler.post { ribbonView?.setVoiceState(next) }
    }

    private fun shutdownGracefully() {
        if (shuttingDown) return
        shuttingDown = true
        updateVoiceState(VoiceState.CLOSING)
        socketClient?.close()
        socketClient = null
        audioEngine.stop()
        mainHandler.postDelayed(
            {
                ribbonView?.let { runCatching { windowManager.removeView(it) } }
                ribbonView = null
                stopForeground(STOP_FOREGROUND_REMOVE)
                stopSelf()
            },
            180L,
        )
    }

    override fun onDestroy() {
        socketClient?.close()
        audioEngine.stop()
        ribbonView?.let { runCatching { windowManager.removeView(it) } }
        ribbonView = null
        super.onDestroy()
    }
}
