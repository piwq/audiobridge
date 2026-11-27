package dev.audiobridge.app

import android.app.Activity
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.media.projection.MediaProjection
import android.media.projection.MediaProjectionManager
import android.net.wifi.WifiManager
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.PowerManager
import dev.audiobridge.R
import dev.audiobridge.core.Proto
import dev.audiobridge.core.RelayClient

/**
 * Сервис переднего плана: держит соединение, Wi-Fi и процессор бодрыми, пока экран выключен.
 * Интерфейс общается с ним через интенты и читает состояние из [RelayService.current].
 */
class RelayService : Service(), RelayClient.Listener {

    companion object {
        const val ACTION_START = "dev.audiobridge.START"
        const val ACTION_STOP = "dev.audiobridge.STOP"
        const val ACTION_UPDATE = "dev.audiobridge.UPDATE"       // поменялись переключатели
        const val ACTION_PROJECTION = "dev.audiobridge.PROJECTION" // пришло согласие на захват звука
        const val EXTRA_RESULT_CODE = "code"
        const val EXTRA_RESULT_DATA = "data"

        private const val CHANNEL = "relay"
        private const val NOTIFICATION_ID = 1

        /** Работающий сервис, если он есть. Читается из интерфейса. */
        @Volatile var current: RelayService? = null
            private set

        /** Последняя ошибка отдельного потока, чтобы показать её в интерфейсе. */
        @Volatile var lastStreamError: String? = null

        fun send(context: Context, action: String, extras: Intent.() -> Unit = {}) {
            val i = Intent(context, RelayService::class.java).setAction(action).apply(extras)
            if (action == ACTION_START || action == ACTION_PROJECTION) context.startForegroundService(i)
            else context.startService(i)
        }
    }

    private lateinit var prefs: Prefs
    private val main = Handler(Looper.getMainLooper())
    private var client: RelayClient? = null
    @Volatile private var projection: MediaProjection? = null
    private var wifiLock: WifiManager.WifiLock? = null
    private var wakeLock: PowerManager.WakeLock? = null
    private var fgTypes = -1
    private var lastText = ""

    val projectionGranted: Boolean get() = projection != null
    fun snapshot(): RelayClient.Snapshot? = client?.snapshot()

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        prefs = Prefs(this)
        val nm = getSystemService(NotificationManager::class.java)
        nm.createNotificationChannel(
            NotificationChannel(CHANNEL, getString(R.string.channel_name), NotificationManager.IMPORTANCE_LOW)
        )
        current = this
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_START -> {
                updateForeground(getString(R.string.status_connecting))
                startClient()
            }
            ACTION_PROJECTION -> {
                val code = intent.getIntExtra(EXTRA_RESULT_CODE, Activity.RESULT_CANCELED)
                @Suppress("DEPRECATION")
                val data: Intent? = intent.getParcelableExtra(EXTRA_RESULT_DATA)
                // Android 14+: сервис обязан уже быть в режиме mediaProjection ДО getMediaProjection.
                val ok = code == Activity.RESULT_OK && data != null
                updateForeground(lastText.ifEmpty { getString(R.string.status_connecting) }, withProjection = ok)
                if (ok) acceptProjection(code, data!!)
                if (client == null) startClient() else applyPrefs()
            }
            ACTION_UPDATE -> if (client != null) applyPrefs()
            ACTION_STOP -> {
                shutdown()
                return START_NOT_STICKY
            }
            else -> {
                // Система перезапустила сервис после убийства процесса: без интерфейса
                // не получить ни согласие на захват, ни разрешение на микрофон, поэтому просто выходим.
                if (client == null) {
                    updateForeground(getString(R.string.status_stopped))
                    shutdown()
                }
            }
        }
        return START_NOT_STICKY
    }

    private fun startClient() {
        client?.stop()
        lastStreamError = null
        val host = prefs.host.trim()
        val c = RelayClient(
            host = host, port = prefs.port, pin = prefs.pin.trim(),
            deviceName = "${Build.MANUFACTURER} ${Build.MODEL}".trim(),
            io = AndroidAudioIo({ projection }, { prefs.voiceProcessing }),
            listener = this,
            bindSocket = WifiBinding.binder(this),
        )
        client = c
        acquireLocks()
        applyPrefs()
        c.start()
    }

    private fun applyPrefs() {
        val c = client ?: return
        updateForeground(lastText.ifEmpty { getString(R.string.status_connecting) })
        c.wantMask = prefs.mask(projectionGranted)
        if (!prefs.mediaToPc) releaseProjection()
    }

    private fun acceptProjection(code: Int, data: Intent) {
        releaseProjection()
        val mpm = getSystemService(MediaProjectionManager::class.java)
        val mp = try { mpm.getMediaProjection(code, data) } catch (e: SecurityException) { null } ?: return
        mp.registerCallback(object : MediaProjection.Callback() {
            override fun onStop() {
                // Пользователь отозвал захват (например, кнопкой в шторке на Android 15).
                main.post {
                    if (projection === mp) {
                        projection = null
                        client?.wantMask = prefs.mask(false)
                        updateForeground(lastText)
                    }
                }
            }
        }, main)
        projection = mp
    }

    private fun releaseProjection() {
        val mp = projection ?: return
        projection = null
        client?.wantMask = prefs.mask(false)
        try { mp.stop() } catch (_: Exception) {}
    }

    // ------------------------------------------------------- foreground и блокировки
    private fun foregroundTypes(withProjection: Boolean): Int {
        var t = ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PLAYBACK
        if ((withProjection || projection != null) && prefs.mediaToPc) {
            t = t or ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PROJECTION
        }
        if (prefs.micToPc && Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            t = t or ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE
        }
        return t
    }

    private fun buildNotification(text: String): Notification {
        val open = PendingIntent.getActivity(
            this, 0, Intent(this, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP),
            PendingIntent.FLAG_IMMUTABLE,
        )
        val stop = PendingIntent.getService(
            this, 1, Intent(this, RelayService::class.java).setAction(ACTION_STOP), PendingIntent.FLAG_IMMUTABLE,
        )
        val parts = ArrayList<String>()
        if (prefs.pcToPhone) parts += getString(R.string.short_pc_to_phone)
        if (prefs.micToPc) parts += getString(R.string.short_mic)
        if (prefs.mediaToPc && projection != null) parts += getString(R.string.short_media)
        val b = Notification.Builder(this, CHANNEL)
            .setSmallIcon(R.drawable.ic_stat_bridge)
            .setContentTitle(text)
            .setContentText(parts.joinToString(" · ").ifEmpty { getString(R.string.no_streams) })
            .setContentIntent(open)
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .addAction(Notification.Action.Builder(null, getString(R.string.disconnect), stop).build())
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            b.setForegroundServiceBehavior(Notification.FOREGROUND_SERVICE_IMMEDIATE)
        }
        return b.build()
    }

    private fun updateForeground(text: String, withProjection: Boolean = false) {
        lastText = text
        val types = foregroundTypes(withProjection)
        val n = buildNotification(text)
        if (types != fgTypes) {
            try {
                startForeground(NOTIFICATION_ID, n, types)
                fgTypes = types
            } catch (e: Exception) {
                // Например, микрофон включили, когда приложение уже в фоне (Android 14 запрещает).
                fgTypes = -1
                lastStreamError = getString(R.string.err_fg, e.message ?: "")
                startForeground(NOTIFICATION_ID, n, ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PLAYBACK)
            }
        } else {
            getSystemService(NotificationManager::class.java).notify(NOTIFICATION_ID, n)
        }
    }

    @Suppress("DEPRECATION")
    private fun acquireLocks() {
        if (wifiLock == null) {
            val wm = applicationContext.getSystemService(WifiManager::class.java)
            // Без этого Wi-Fi уходит в энергосбережение и пакеты приходят пачками раз в 100-300 мс.
            val mode = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) WifiManager.WIFI_MODE_FULL_LOW_LATENCY
            else WifiManager.WIFI_MODE_FULL_HIGH_PERF
            wifiLock = wm.createWifiLock(mode, "audiobridge").apply { setReferenceCounted(false); acquire() }
            // Второй замок: LOW_LATENCY работает только при включённом экране, HIGH_PERF подстраховывает при выключенном.
            wm.createWifiLock(WifiManager.WIFI_MODE_FULL_HIGH_PERF, "audiobridge-hp")
                .apply { setReferenceCounted(false); acquire() }.also { hpLock = it }
        }
        if (wakeLock == null) {
            val pm = getSystemService(PowerManager::class.java)
            wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "audiobridge:relay")
                .apply { setReferenceCounted(false); acquire() }
        }
    }

    private var hpLock: WifiManager.WifiLock? = null

    private fun releaseLocks() {
        wifiLock?.release(); wifiLock = null
        hpLock?.release(); hpLock = null
        wakeLock?.release(); wakeLock = null
    }

    private fun shutdown() {
        val c = client
        client = null
        // stop() ждёт сетевой поток до 1.5 с (он прощается с ПК), поэтому не на главном потоке.
        Thread({
            c?.stop()
            main.post {
                if (client != null) return@post  // пока останавливались, пользователь снова нажал «Подключить»
                releaseProjection()
                releaseLocks()
                fgTypes = -1
                stopForeground(STOP_FOREGROUND_REMOVE)
                stopSelf()
            }
        }, "ab-stop").start()
    }

    override fun onDestroy() {
        client?.stop()
        client = null
        releaseProjection()
        releaseLocks()
        if (current === this) current = null
        super.onDestroy()
    }

    // ------------------------------------------------------------ RelayClient.Listener
    override fun onState(state: RelayClient.State, message: String) {
        main.post {
            if (client == null) return@post
            updateForeground(message)
            if (state == RelayClient.State.FAILED) {
                // Неверный PIN и т.п.: дальше пробовать бессмысленно, интерфейс покажет причину.
                lastStreamError = message
                shutdown()
            }
        }
    }

    override fun onStreamError(stream: Int, message: String) {
        val name = when (stream) {
            Proto.STREAM_PC_OUT -> getString(R.string.short_pc_to_phone)
            Proto.STREAM_PHONE_MIC -> getString(R.string.short_mic)
            else -> getString(R.string.short_media)
        }
        lastStreamError = "$name: $message"
    }
}
