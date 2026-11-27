package dev.audiobridge.app

import android.annotation.SuppressLint
import android.media.AudioAttributes
import android.media.AudioFormat
import android.media.AudioPlaybackCaptureConfiguration
import android.media.AudioRecord
import android.media.AudioTrack
import android.media.MediaRecorder
import android.media.projection.MediaProjection
import android.os.Process
import dev.audiobridge.core.Proto
import dev.audiobridge.core.RelayClient
import java.io.IOException

/**
 * Звук Android для ядра: AudioTrack на вывод, AudioRecord для микрофона
 * и для звука других приложений (AudioPlaybackCapture, Android 10+).
 */
class AndroidAudioIo(
    private val projection: () -> MediaProjection?,
    private val voiceProcessing: () -> Boolean,
) : RelayClient.AudioIo {

    override fun onAudioThread() {
        Process.setThreadPriority(Process.THREAD_PRIORITY_URGENT_AUDIO)
    }

    override fun openSink(frameSamples: Int): RelayClient.PcmSink {
        val format = AudioFormat.Builder()
            .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
            .setSampleRate(Proto.SAMPLE_RATE)
            .setChannelMask(AudioFormat.CHANNEL_OUT_STEREO)
            .build()
        val attrs = AudioAttributes.Builder()
            .setUsage(AudioAttributes.USAGE_MEDIA)
            .setContentType(AudioAttributes.CONTENT_TYPE_MUSIC)
            // Звук с ПК не должен попасть в захват звука приложений и уехать обратно на ПК.
            .setAllowedCapturePolicy(AudioAttributes.ALLOW_CAPTURE_BY_NONE)
            .build()
        val minBytes = AudioTrack.getMinBufferSize(
            Proto.SAMPLE_RATE, AudioFormat.CHANNEL_OUT_STEREO, AudioFormat.ENCODING_PCM_16BIT,
        )
        val track = AudioTrack.Builder()
            .setAudioAttributes(attrs)
            .setAudioFormat(format)
            .setTransferMode(AudioTrack.MODE_STREAM)
            .setPerformanceMode(AudioTrack.PERFORMANCE_MODE_LOW_LATENCY)
            .setBufferSizeInBytes(maxOf(minBytes, frameSamples * 4 * 2))
            .build()
        if (track.state != AudioTrack.STATE_INITIALIZED) {
            track.release()
            throw IOException("не удалось открыть вывод звука")
        }
        // Буфер держим маленьким: запас против рывков сети и так даёт jitter-буфер.
        track.bufferSizeInFrames = maxOf(frameSamples * 2, minBytes / 4)
        track.play()
        return object : RelayClient.PcmSink {
            override fun write(pcm: ShortArray, count: Int) {
                var off = 0
                while (off < count) {
                    val n = track.write(pcm, off, count - off, AudioTrack.WRITE_BLOCKING)
                    if (n < 0) throw IOException("ошибка вывода звука ($n)")
                    off += n
                }
            }

            override fun close() {
                try { track.pause(); track.flush(); track.stop() } catch (_: IllegalStateException) {}
                track.release()
            }
        }
    }

    @SuppressLint("MissingPermission") // разрешение проверяется до включения потоков
    override fun openSource(stream: Int, frameSamples: Int): RelayClient.PcmSource {
        val channels = Proto.channels(stream)
        val mask = if (channels == 2) AudioFormat.CHANNEL_IN_STEREO else AudioFormat.CHANNEL_IN_MONO
        val format = AudioFormat.Builder()
            .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
            .setSampleRate(Proto.SAMPLE_RATE)
            .setChannelMask(mask)
            .build()
        val minBytes = AudioRecord.getMinBufferSize(Proto.SAMPLE_RATE, mask, AudioFormat.ENCODING_PCM_16BIT)
        val bufBytes = maxOf(minBytes, frameSamples * channels * 2 * 4)

        val builder = AudioRecord.Builder().setAudioFormat(format).setBufferSizeInBytes(bufBytes)
        if (stream == Proto.STREAM_PHONE_MIC) {
            // VOICE_COMMUNICATION включает системные эхоподавление и шумодав:
            // это спасает, когда телефон одновременно играет звук ПК.
            builder.setAudioSource(
                if (voiceProcessing()) MediaRecorder.AudioSource.VOICE_COMMUNICATION
                else MediaRecorder.AudioSource.UNPROCESSED
            )
        } else {
            val mp = projection() ?: throw IOException("нет разрешения на захват звука приложений")
            val cfg = AudioPlaybackCaptureConfiguration.Builder(mp)
                .addMatchingUsage(AudioAttributes.USAGE_MEDIA)
                .addMatchingUsage(AudioAttributes.USAGE_GAME)
                .addMatchingUsage(AudioAttributes.USAGE_UNKNOWN)
                .excludeUid(Process.myUid())
                .build()
            builder.setAudioPlaybackCaptureConfig(cfg)
        }
        val rec = try {
            builder.build()
        } catch (e: UnsupportedOperationException) {
            if (stream != Proto.STREAM_PHONE_MIC) throw IOException("захват звука не поддерживается: ${e.message}")
            // UNPROCESSED есть не везде: откатываемся на обычный микрофон
            AudioRecord.Builder().setAudioFormat(format).setBufferSizeInBytes(bufBytes)
                .setAudioSource(MediaRecorder.AudioSource.MIC).build()
        }
        if (rec.state != AudioRecord.STATE_INITIALIZED) {
            rec.release()
            throw IOException(if (stream == Proto.STREAM_PHONE_MIC) "микрофон занят или недоступен" else "захват звука недоступен")
        }
        rec.startRecording()
        if (rec.recordingState != AudioRecord.RECORDSTATE_RECORDING) {
            rec.release()
            throw IOException("не удалось начать запись: устройство занято другим приложением?")
        }
        return object : RelayClient.PcmSource {
            override fun read(pcm: ShortArray, count: Int): Boolean {
                var off = 0
                while (off < count) {
                    val n = rec.read(pcm, off, count - off, AudioRecord.READ_BLOCKING)
                    if (n < 0) return false
                    off += n
                }
                return true
            }

            override fun close() {
                try { rec.stop() } catch (_: IllegalStateException) {}
                rec.release()
            }
        }
    }
}
