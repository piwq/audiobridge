package dev.audiobridge.app

import android.Manifest
import android.app.Activity
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.media.projection.MediaProjectionConfig
import android.media.projection.MediaProjectionManager
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.text.InputType
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.view.ViewGroup.LayoutParams.MATCH_PARENT
import android.view.ViewGroup.LayoutParams.WRAP_CONTENT
import android.widget.Button
import android.widget.CompoundButton
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.Switch
import android.widget.TextView
import dev.audiobridge.core.Discovery
import dev.audiobridge.R
import dev.audiobridge.core.Proto
import dev.audiobridge.core.RelayClient

/** Один экран без AndroidX: адрес и PIN, переключатели потоков, кнопка и статистика. */
class MainActivity : Activity() {

    private companion object {
        const val REQ_PERMS = 1
        const val REQ_PROJECTION = 2
    }

    private lateinit var prefs: Prefs
    private val main = Handler(Looper.getMainLooper())

    private lateinit var status: TextView
    private lateinit var details: TextView
    private lateinit var error: TextView
    private lateinit var hostEdit: EditText
    private lateinit var pinEdit: EditText
    private lateinit var foundList: LinearLayout
    private lateinit var findButton: Button
    private lateinit var connectButton: Button
    private lateinit var swPcToPhone: Switch
    private lateinit var swMic: Switch
    private lateinit var swMedia: Switch
    private lateinit var swVoice: Switch

    /** Что сделать, когда пользователь ответит на запрос разрешений. */
    private var afterPermissions: (() -> Unit)? = null
    private var discovering = false

    private val ticker = object : Runnable {
        override fun run() {
            refresh()
            main.postDelayed(this, 500)
        }
    }

    // ------------------------------------------------------------------ экран
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        prefs = Prefs(this)
        setContentView(buildUi())
        hostEdit.setText(if (prefs.port == Proto.DEFAULT_PORT) prefs.host else "${prefs.host}:${prefs.port}")
        pinEdit.setText(prefs.pin)
        swPcToPhone.isChecked = prefs.pcToPhone
        swMic.isChecked = prefs.micToPc
        swMedia.isChecked = prefs.mediaToPc
        swVoice.isChecked = prefs.voiceProcessing
        swPcToPhone.setOnCheckedChangeListener { _, on -> prefs.pcToPhone = on; pushUpdate() }
        swVoice.setOnCheckedChangeListener { _, on -> prefs.voiceProcessing = on; pushUpdate() }
        swMic.setOnCheckedChangeListener(::onMicToggled)
        swMedia.setOnCheckedChangeListener(::onMediaToggled)
    }

    override fun onResume() {
        super.onResume()
        main.post(ticker)
    }

    override fun onPause() {
        main.removeCallbacks(ticker)
        saveAddress()
        super.onPause()
    }

    private fun dp(v: Int) = TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_DIP, v.toFloat(), resources.displayMetrics).toInt()

    private fun buildUi(): View {
        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(20), dp(24), dp(20), dp(24))
        }
        fun header(text: String) = TextView(this).apply {
            this.text = text
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            typeface = Typeface.DEFAULT_BOLD
            alpha = 0.7f
            setPadding(0, dp(20), 0, dp(6))
        }.also { root.addView(it) }

        root.addView(TextView(this).apply {
            text = getString(R.string.app_name)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 26f)
            typeface = Typeface.DEFAULT_BOLD
        })

        // карточка состояния
        val card = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(16), dp(14), dp(16), dp(14))
            background = GradientDrawable().apply {
                cornerRadius = dp(14).toFloat()
                setColor(0x1A808080)
            }
        }
        status = TextView(this).apply { setTextSize(TypedValue.COMPLEX_UNIT_SP, 18f); typeface = Typeface.DEFAULT_BOLD }
        details = TextView(this).apply { setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f); alpha = 0.8f; setPadding(0, dp(4), 0, 0) }
        error = TextView(this).apply { setTextColor(Color.rgb(0xE5, 0x48, 0x4D)); setPadding(0, dp(6), 0, 0); visibility = View.GONE }
        card.addView(status); card.addView(details); card.addView(error)
        root.addView(card, LinearLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT).apply { topMargin = dp(16) })

        header("КОМПЬЮТЕР")
        hostEdit = EditText(this).apply {
            hint = "Адрес ПК, например 192.168.1.10"
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI
            isSingleLine = true
        }
        root.addView(hostEdit)
        findButton = Button(this).apply {
            text = "Найти в сети"
            setOnClickListener { discover() }
        }
        root.addView(findButton, LinearLayout.LayoutParams(WRAP_CONTENT, WRAP_CONTENT))
        foundList = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL }
        root.addView(foundList)
        pinEdit = EditText(this).apply {
            hint = "PIN (показывает демон на ПК)"
            inputType = InputType.TYPE_CLASS_NUMBER or InputType.TYPE_NUMBER_VARIATION_PASSWORD
            isSingleLine = true
        }
        root.addView(pinEdit)

        header("ЗВУК")
        swPcToPhone = Switch(this).apply { text = "Звук ПК → на телефон" }
        swMic = Switch(this).apply { text = "Микрофон телефона → на ПК" }
        swMedia = Switch(this).apply { text = "Звук приложений телефона → на ПК" }
        swVoice = Switch(this).apply { text = "Шумодав и эхоподавление микрофона" }
        for (sw in listOf(swPcToPhone, swMic, swMedia, swVoice)) {
            sw.setPadding(0, dp(10), 0, dp(10))
            root.addView(sw, LinearLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT))
        }

        connectButton = Button(this).apply {
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 17f)
            setOnClickListener { onConnectClicked() }
        }
        root.addView(connectButton, LinearLayout.LayoutParams(MATCH_PARENT, dp(56)).apply { topMargin = dp(24) })

        root.addView(TextView(this).apply {
            text = "На ПК запусти: python3 -m audiobridge\nОн покажет адрес и PIN."
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            alpha = 0.6f
            gravity = Gravity.CENTER_HORIZONTAL
            setPadding(0, dp(16), 0, 0)
        })

        return ScrollView(this).apply {
            fitsSystemWindows = true
            addView(root)
        }
    }

    // ---------------------------------------------------------------- действия
    private fun running() = RelayService.current != null

    private fun saveAddress() {
        val raw = hostEdit.text.toString().trim()
        val idx = raw.lastIndexOf(':')
        // "хост:порт", но IPv6 без скобок трогать не будем
        if (idx > 0 && raw.count { it == ':' } == 1) {
            prefs.host = raw.substring(0, idx)
            prefs.port = raw.substring(idx + 1).toIntOrNull()?.takeIf { it in 1..65535 } ?: Proto.DEFAULT_PORT
        } else {
            prefs.host = raw
            prefs.port = Proto.DEFAULT_PORT
        }
        prefs.pin = pinEdit.text.toString().trim()
    }

    private fun onConnectClicked() {
        if (running()) {
            RelayService.send(this, RelayService.ACTION_STOP)
            return
        }
        saveAddress()
        if (prefs.host.isEmpty()) { showError("Укажи адрес ПК или нажми «Найти в сети»"); return }
        if (prefs.pin.isEmpty()) { showError("Введи PIN, который показал демон на ПК"); return }
        showError(null)
        RelayService.lastStreamError = null
        withPermissions(needAudio = prefs.micToPc || prefs.mediaToPc) {
            if (!hasAudioPermission()) {
                // без разрешения подключаемся только на воспроизведение
                prefs.micToPc = false; prefs.mediaToPc = false
                swMic.isChecked = false; swMedia.isChecked = false
            }
            if (prefs.mediaToPc) requestProjection() else RelayService.send(this, RelayService.ACTION_START)
        }
    }

    private fun onMicToggled(b: CompoundButton, on: Boolean) {
        if (!on) { prefs.micToPc = false; pushUpdate(); return }
        withPermissions(needAudio = true) {
            if (hasAudioPermission()) { prefs.micToPc = true; pushUpdate() }
            else { b.isChecked = false; showError("Нет разрешения на микрофон") }
        }
    }

    private fun onMediaToggled(b: CompoundButton, on: Boolean) {
        if (!on) { prefs.mediaToPc = false; pushUpdate(); return }
        withPermissions(needAudio = true) {
            if (!hasAudioPermission()) { b.isChecked = false; showError("Нужно разрешение на запись звука"); return@withPermissions }
            prefs.mediaToPc = true
            if (running() && RelayService.current?.projectionGranted != true) requestProjection() else pushUpdate()
        }
    }

    private fun pushUpdate() {
        if (running()) RelayService.send(this, RelayService.ACTION_UPDATE)
    }

    private fun requestProjection() {
        val mpm = getSystemService(MediaProjectionManager::class.java)
        // Android 14+: просим именно весь экран, иначе система предложит «одно приложение».
        val intent = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE)
            mpm.createScreenCaptureIntent(MediaProjectionConfig.createConfigForDefaultDisplay())
        else mpm.createScreenCaptureIntent()
        @Suppress("DEPRECATION")
        startActivityForResult(intent, REQ_PROJECTION)
    }

    @Deprecated("Activity без AndroidX")
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        @Suppress("DEPRECATION")
        super.onActivityResult(requestCode, resultCode, data)
        if (requestCode != REQ_PROJECTION) return
        if (resultCode != RESULT_OK || data == null) {
            prefs.mediaToPc = false
            swMedia.isChecked = false
            showError("Без разрешения на захват экрана Android не отдаёт звук других приложений")
            if (!running()) RelayService.send(this, RelayService.ACTION_START)
            return
        }
        RelayService.send(this, RelayService.ACTION_PROJECTION) {
            putExtra(RelayService.EXTRA_RESULT_CODE, resultCode)
            putExtra(RelayService.EXTRA_RESULT_DATA, data)
        }
    }

    private fun hasAudioPermission() = checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED

    private fun withPermissions(needAudio: Boolean, then: () -> Unit) {
        val want = ArrayList<String>()
        if (needAudio && !hasAudioPermission()) want += Manifest.permission.RECORD_AUDIO
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU &&
            checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED
        ) want += Manifest.permission.POST_NOTIFICATIONS
        if (want.isEmpty()) { then(); return }
        afterPermissions = then
        requestPermissions(want.toTypedArray(), REQ_PERMS)
    }

    override fun onRequestPermissionsResult(requestCode: Int, permissions: Array<out String>, grantResults: IntArray) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        if (requestCode == REQ_PERMS) {
            val next = afterPermissions
            afterPermissions = null
            next?.invoke()
        }
    }

    private fun discover() {
        if (discovering) return
        discovering = true
        findButton.isEnabled = false
        findButton.text = "Ищу…"
        foundList.removeAllViews()
        val port = prefs.port
        val binder = WifiBinding.binder(this)
        Thread({
            val found = try { Discovery.find(port, bindSocket = binder) } catch (e: Exception) { emptyList() }
            main.post {
                discovering = false
                findButton.isEnabled = true
                findButton.text = "Найти в сети"
                if (found.isEmpty()) {
                    showError("ПК не найден. Демон запущен? Телефон и ПК в одной сети? Порт ${port}/udp открыт?")
                    return@post
                }
                showError(null)
                for (f in found) {
                    foundList.addView(Button(this).apply {
                        text = "${f.name}  ·  ${f.address}"
                        isAllCaps = false
                        setOnClickListener {
                            hostEdit.setText(if (port == Proto.DEFAULT_PORT) f.address else "${f.address}:$port")
                            foundList.removeAllViews()
                            pinEdit.requestFocus()
                        }
                    })
                }
                if (found.size == 1 && hostEdit.text.isBlank()) foundList.getChildAt(0).performClick()
            }
        }, "ab-discover").start()
    }

    // ---------------------------------------------------------------- статус
    private fun showError(msg: String?) {
        error.text = msg ?: ""
        error.visibility = if (msg.isNullOrEmpty()) View.GONE else View.VISIBLE
    }

    private fun refresh() {
        val svc = RelayService.current
        val snap = svc?.snapshot()
        connectButton.text = if (svc != null) "Отключить" else "Подключить"
        hostEdit.isEnabled = svc == null
        pinEdit.isEnabled = svc == null
        findButton.isEnabled = svc == null && !discovering

        RelayService.lastStreamError?.let { showError(it) }
        if (snap == null) {
            status.text = "Не подключено"
            details.text = ""
            return
        }
        status.text = snap.message
        if (snap.state != RelayClient.State.CONNECTED) {
            details.text = ""
            return
        }
        val lines = ArrayList<String>()
        lines += "Пинг ${snap.rttMs} мс · кадр ${snap.frameMs} мс"
        val jb = snap.playback
        if (snap.wantMask and (1 shl Proto.STREAM_PC_OUT) != 0 && jb != null) {
            lines += if (jb.playing) "С ПК: буфер ${jb.depthMs.toInt()} мс, потери %.1f%%, провалы ${jb.underruns}".format(jb.lossPct)
            else "С ПК: тишина или ждём звук"
        }
        fun out(stream: Int, name: String) {
            if (snap.wantMask and (1 shl stream) == 0) return
            val onPc = snap.serverMask and (1 shl stream) != 0
            val failed = snap.failedMask and (1 shl stream) != 0
            lines += when {
                failed -> "$name: ошибка, выключи и включи снова"
                !onPc -> "$name: ПК не принимает (смотри лог демона)"
                else -> "$name: отправлено ${snap.sentPackets[stream]} пакетов"
            }
        }
        out(Proto.STREAM_PHONE_MIC, "Микрофон")
        out(Proto.STREAM_PHONE_MEDIA, "Звук приложений")
        details.text = lines.joinToString("\n")
    }
}
