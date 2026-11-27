package dev.audiobridge.app

import android.content.Context
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import dev.audiobridge.core.Proto
import java.net.DatagramSocket

class Prefs(context: Context) {
    private val p = context.getSharedPreferences("audiobridge", Context.MODE_PRIVATE)

    var host: String
        get() = p.getString("host", "") ?: ""
        set(v) = p.edit().putString("host", v).apply()
    var port: Int
        get() = p.getInt("port", Proto.DEFAULT_PORT)
        set(v) = p.edit().putInt("port", v).apply()
    var pin: String
        get() = p.getString("pin", "") ?: ""
        set(v) = p.edit().putString("pin", v).apply()
    var pcToPhone: Boolean
        get() = p.getBoolean("pc_to_phone", true)
        set(v) = p.edit().putBoolean("pc_to_phone", v).apply()
    var micToPc: Boolean
        get() = p.getBoolean("mic_to_pc", false)
        set(v) = p.edit().putBoolean("mic_to_pc", v).apply()
    var mediaToPc: Boolean
        get() = p.getBoolean("media_to_pc", false)
        set(v) = p.edit().putBoolean("media_to_pc", v).apply()
    var voiceProcessing: Boolean
        get() = p.getBoolean("voice_processing", true)
        set(v) = p.edit().putBoolean("voice_processing", v).apply()

    fun mask(projectionGranted: Boolean): Int {
        var m = 0
        if (pcToPhone) m = m or (1 shl Proto.STREAM_PC_OUT)
        if (micToPc) m = m or (1 shl Proto.STREAM_PHONE_MIC)
        if (mediaToPc && projectionGranted) m = m or (1 shl Proto.STREAM_PHONE_MEDIA)
        return m
    }
}

/**
 * Привязка сокета к Wi-Fi. Если у Wi-Fi нет интернета, Android делает основной сетью мобильную,
 * и без привязки пакеты на ПК в локальной сети ушли бы в сотовую сеть.
 */
object WifiBinding {
    @Suppress("DEPRECATION") // allNetworks заменён колбэками, но для разовой проверки он проще всего
    fun binder(context: Context): (DatagramSocket) -> Unit = { sock ->
        val cm = context.getSystemService(ConnectivityManager::class.java)
        val wifi = cm?.allNetworks?.firstOrNull { n ->
            cm.getNetworkCapabilities(n)?.hasTransport(NetworkCapabilities.TRANSPORT_WIFI) == true
        }
        if (wifi != null) {
            try { wifi.bindSocket(sock) } catch (_: Exception) {}
        }
    }
}
