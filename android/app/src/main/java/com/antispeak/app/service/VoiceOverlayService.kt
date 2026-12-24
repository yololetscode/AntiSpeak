package com.antispeak.app.service

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Intent
import android.content.SharedPreferences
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
import com.antispeak.app.model.ApkUpdateInfo
import com.antispeak.app.model.ProtocolMessage
import com.antispeak.app.model.ServerEvent
import com.antispeak.app.model.VoiceState
import com.antispeak.app.network.ApkUpdateClient
import com.antispeak.app.network.VoiceSocketClient
import com.antispeak.app.security.KeystoreTokenStore
import com.antispeak.app.security.PairedConfig
import com.antispeak.app.ui.AntiGravityRibbonView
import com.antispeak.app.ui.OverlayActionMenu
import com.antispeak.app.ui.OverlayTouchController
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.launch
import java.io.File

/** Foreground service hosting the floating AntiGravity ribbon overlay and full-duplex voice link. */
class VoiceOverlayService : Service() {
    private val mainHandler = Handler(Looper.getMainLooper())
    private val serviceScope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private lateinit var tokenStore: KeystoreTokenStore
    private lateinit var windowManager: WindowManager
    private lateinit var audioEngine: VoiceAudioEngine
    private var ribbonView: AntiGravityRibbonView? = null
    private var layoutParams: WindowManager.LayoutParams? = null
    private var actionMenu: OverlayActionMenu? = null
    private var touchController: OverlayTouchController? = null
    private var socketClient: VoiceSocketClient? = null
    private var activeConfig: PairedConfig? = null
    private var pttPrefListener: SharedPreferences.OnSharedPreferenceChangeListener? = null

    @Volatile
    private var currentState: VoiceState = VoiceState.CONNECTING
    private var muted = false
    private var pushToTalkEnabled = false
    private var pttActive = false
    private var shuttingDown = false
    private var lastNotifiedApkHash: String? = null

    companion object {
        const val ACTION_STOP = "com.antispeak.app.action.STOP"
        private const val CHANNEL_ID = "antispeak_overlay"
        private const val UPDATE_CHANNEL_ID = "antispeak_updates"
        private const val NOTIFICATION_ID = 4101
        private const val UPDATE_NOTIFICATION_ID = 4102
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        tokenStore = KeystoreTokenStore(this)
        pushToTalkEnabled = tokenStore.isPushToTalkEnabled()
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
        pttPrefListener = tokenStore.registerPushToTalkListener { enabled ->
            mainHandler.post { applyPushToTalkMode(enabled) }
        }
        syncMicGate()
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
        activeConfig = config
        applyPushToTalkMode(tokenStore.isPushToTalkEnabled())
        if (ribbonView == null) attachOverlay()
        if (socketClient == null) {
            audioEngine.start()
            syncMicGate()
            socketClient = VoiceSocketClient(
                config = config,
                onConnected = {
                    syncInputModeToServer()
                    if (muted) socketClient?.sendControl(ProtocolMessage.encodeMute(true))
                    updateVoiceState(if (muted) VoiceState.MUTED else VoiceState.LISTENING)
                },
                onDisconnected = {
                    resetPttCaptureLocal()
                    updateVoiceState(VoiceState.CONNECTING)
                },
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
        view.setPushToTalkStandby(pushToTalkEnabled && !pttActive && !muted)
        actionMenu = OverlayActionMenu(
            context = this,
            windowManager = windowManager,
            onToggleMute = { setMuted(!muted) },
            onTogglePushToTalk = { tokenStore.savePushToTalkEnabled(!pushToTalkEnabled) },
            onOpenSettings = ::openAppSettings,
            onClose = ::shutdownGracefully,
        )
        val controller = OverlayTouchController(
            view = view,
            onDrag = { dx, dy ->
                actionMenu?.dismiss()
                moveOverlayBy(dx, dy)
            },
            onDragFinished = {
                layoutParams?.let { tokenStore.saveOverlayPosition(it.x, it.y) }
            },
            onTap = ::handleRibbonTap,
            onLongPressProgress = { progress -> view.setCloseProgress(progress) },
            onLongPress = ::toggleActionMenu,
            isPushToTalkMode = { pushToTalkEnabled },
            isMenuShowing = { actionMenu?.isShowing() == true },
            isAiSpeaking = { currentState == VoiceState.AI_SPEAKING },
            onPttStart = ::startPttCapture,
            onPttEnd = ::finishPttCapture,
            onPttCancel = ::cancelPttCapture,
            onDismissMenu = { actionMenu?.dismiss() },
        )
        touchController = controller
        view.setOnTouchListener(controller)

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

    private fun toggleActionMenu() {
        val menu = actionMenu ?: return
        val params = layoutParams ?: return
        if (menu.isShowing()) {
            menu.dismiss()
        } else {
            menu.show(params, muted, pushToTalkEnabled)
        }
    }

    private fun syncMicGate() {
        audioEngine.setMuted(muted || (pushToTalkEnabled && !pttActive))
        mainHandler.post { ribbonView?.setPushToTalkStandby(pushToTalkEnabled && !pttActive && !muted) }
    }

    private fun syncInputModeToServer() {
        socketClient?.sendControl(ProtocolMessage.encodeInputMode(pushToTalkEnabled))
    }

    private fun resetPttCaptureLocal() {
        pttActive = false
        mainHandler.post { touchController?.resetPttState() }
        syncMicGate()
    }

    private fun applyPushToTalkMode(enabled: Boolean) {
        if (pushToTalkEnabled == enabled) {
            syncMicGate()
            return
        }
        pushToTalkEnabled = enabled
        resetPttCaptureLocal()
        syncInputModeToServer()
        if (!muted && currentState != VoiceState.AI_SPEAKING && currentState != VoiceState.THINKING) {
            updateVoiceState(VoiceState.LISTENING)
        }
    }

    private fun setMuted(nextMuted: Boolean) {
        muted = nextMuted
        resetPttCaptureLocal()
        socketClient?.sendControl(ProtocolMessage.encodeMute(muted))
        updateVoiceState(if (muted) VoiceState.MUTED else VoiceState.LISTENING)
    }

    private fun startPttCapture() {
        if (muted) {
            muted = false
            socketClient?.sendControl(ProtocolMessage.encodeMute(false))
        }
        if (currentState == VoiceState.AI_SPEAKING) {
            audioEngine.flushPlayback(dropUntilNextStart = true)
        }
        pttActive = true
        syncMicGate()
        socketClient?.sendControl(ProtocolMessage.encodePttStart())
        updateVoiceState(VoiceState.USER_SPEAKING)
    }

    private fun finishPttCapture() {
        if (!pttActive) return
        pttActive = false
        syncMicGate()
        socketClient?.sendControl(ProtocolMessage.encodePttEnd())
    }

    private fun cancelPttCapture() {
        if (!pttActive) return
        pttActive = false
        syncMicGate()
        socketClient?.sendControl(ProtocolMessage.encodePttCancel())
        updateVoiceState(if (muted) VoiceState.MUTED else VoiceState.LISTENING)
    }

    private fun handleRibbonTap() {
        if (actionMenu?.isShowing() == true) {
            actionMenu?.dismiss()
            return
        }
        if (currentState == VoiceState.AI_SPEAKING) {
            // Drop any in-flight PCM chunks immediately until the next server tts_start.
            audioEngine.flushPlayback(dropUntilNextStart = true)
            socketClient?.sendControl(ProtocolMessage.encodeBargeIn())
            updateVoiceState(VoiceState.LISTENING)
            return
        }
        setMuted(!muted)
    }

    private fun handleServerEvent(event: ServerEvent) {
        when (event) {
            is ServerEvent.StateChanged -> {
                if (event.state != VoiceState.USER_SPEAKING && pttActive) {
                    resetPttCaptureLocal()
                }
                updateVoiceState(event.state)
            }
            is ServerEvent.SessionReady -> {
                audioEngine.preparePlayback(event.ttsSampleRate)
                syncInputModeToServer()
                event.latestApk?.let(::handleApkUpdateAvailable)
            }
            is ServerEvent.TtsStart -> audioEngine.preparePlayback(event.sampleRate)
            is ServerEvent.ApkUpdate -> handleApkUpdateAvailable(event.info)
            ServerEvent.TtsCancel -> audioEngine.flushPlayback(dropUntilNextStart = true)
            ServerEvent.TtsEnd -> mainHandler.post { ribbonView?.setAudioLevel(0f) }
            is ServerEvent.ErrorNotice, ServerEvent.Ignored -> Unit
        }
    }

    private fun handleApkUpdateAvailable(info: ApkUpdateInfo) {
        val config = activeConfig ?: return
        if (info.versionCode <= ApkUpdateClient.currentVersionCode(this)) return
        if (info.sha256 == lastNotifiedApkHash) return
        lastNotifiedApkHash = info.sha256
        serviceScope.launch {
            val downloaded = ApkUpdateClient.downloadAndVerify(this@VoiceOverlayService, config, info.sha256)
            downloaded.onSuccess { apkFile ->
                postUpdateNotification(info, apkFile)
            }.onFailure {
                // Allow a later push or reconnect to retry if download failed.
                lastNotifiedApkHash = null
            }
        }
    }

    private fun postUpdateNotification(info: ApkUpdateInfo, apkFile: File) {
        val manager = getSystemService(NotificationManager::class.java)
        val channel = NotificationChannel(
            UPDATE_CHANNEL_ID,
            getString(R.string.update_notif_channel_name),
            NotificationManager.IMPORTANCE_HIGH,
        )
        manager.createNotificationChannel(channel)

        val tapIntent = if (ApkUpdateClient.hasInstallPermission(this)) {
            ApkUpdateClient.buildInstallIntent(this, apkFile)
        } else {
            Intent(this, MainActivity::class.java)
                .putExtra(MainActivity.EXTRA_OPEN_SETTINGS, true)
                .putExtra(MainActivity.EXTRA_INSTALL_APK_PATH, apkFile.absolutePath)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP)
        }
        val pending = PendingIntent.getActivity(
            this,
            UPDATE_NOTIFICATION_ID,
            tapIntent,
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
        )
        val notification = NotificationCompat.Builder(this, UPDATE_CHANNEL_ID)
            .setSmallIcon(R.drawable.ic_launcher_ribbon)
            .setContentTitle(getString(R.string.update_notif_title, info.versionName))
            .setContentText(getString(R.string.update_notif_text))
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .setAutoCancel(true)
            .setContentIntent(pending)
            .build()
        manager.notify(UPDATE_NOTIFICATION_ID, notification)
    }

    private fun updateVoiceState(next: VoiceState) {
        currentState = next
        mainHandler.post { ribbonView?.setVoiceState(next) }
    }

    private fun openAppSettings() {
        val intent = Intent(this, MainActivity::class.java)
            .putExtra(MainActivity.EXTRA_OPEN_SETTINGS, true)
            .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP)
        startActivity(intent)
    }

    private fun shutdownGracefully() {
        if (shuttingDown) return
        shuttingDown = true
        actionMenu?.dismiss()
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
        pttPrefListener?.let { tokenStore.unregisterListener(it) }
        pttPrefListener = null
        serviceScope.cancel()
        actionMenu?.dismiss()
        socketClient?.close()
        audioEngine.stop()
        ribbonView?.let { runCatching { windowManager.removeView(it) } }
        ribbonView = null
        super.onDestroy()
    }
}
