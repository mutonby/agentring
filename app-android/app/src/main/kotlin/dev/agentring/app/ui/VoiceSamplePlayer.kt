package dev.agentring.app.ui

import android.media.AudioAttributes
import android.media.MediaPlayer
import android.util.Log
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue

/**
 * Streams one voice sample at a time for the voice picker. [playing] is the voice id being
 * prepared or played (Compose state). Main thread only; call [release] when the picker closes.
 */
class VoiceSamplePlayer(private val onError: () -> Unit) {
    var playing: String? by mutableStateOf(null)
        private set

    private var player: MediaPlayer? = null

    /** Plays [url] for [voiceId], stopping whatever was playing; a second tap on the same voice stops it. */
    fun toggle(voiceId: String, url: String) {
        val wasThis = playing == voiceId
        stop()
        if (wasThis) return
        val mp = MediaPlayer()
        player = mp
        playing = voiceId
        try {
            mp.setAudioAttributes(
                AudioAttributes.Builder()
                    .setUsage(AudioAttributes.USAGE_MEDIA)
                    .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                    .build(),
            )
            mp.setOnPreparedListener { if (player === it) it.start() }
            mp.setOnCompletionListener { if (player === it) stop() }
            mp.setOnErrorListener { p, what, extra ->
                Log.w(TAG, "sample $voiceId failed: $what/$extra")
                if (player === p) fail()
                true
            }
            mp.setDataSource(url)
            mp.prepareAsync()
        } catch (e: Exception) {
            Log.w(TAG, "sample $voiceId failed", e)
            fail()
        }
    }

    fun stop() {
        val mp = player ?: return
        player = null
        playing = null
        runCatching { mp.reset() }
        mp.release()
    }

    fun release() = stop()

    private fun fail() {
        stop()
        onError()
    }

    private companion object {
        const val TAG = "VoiceSamplePlayer"
    }
}
