package dev.agentring.app.ui

import android.text.format.DateFormat
import android.widget.Toast
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.selection.selectable
import androidx.compose.foundation.selection.selectableGroup
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.RadioButton
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalConfiguration
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.res.painterResource
import androidx.compose.ui.res.pluralStringResource
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.unit.dp
import dev.agentring.app.Graph
import dev.agentring.app.R
import dev.agentring.core.CallTime
import dev.agentring.core.Status
import dev.agentring.core.VoiceOption
import dev.agentring.core.VoiceSamples
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import java.time.Instant
import java.time.ZoneOffset
import java.time.format.DateTimeFormatter
import java.util.Locale

/**
 * This month's call minutes on a plan with a limit (hosted relays). Information only:
 * Google Play's payments policy rules out any way to buy more from inside the app.
 */
@Composable
fun CallTimeCard(time: CallTime) {
    val left = time.minutesLeft
    val none = left == 0L
    val locale = LocalConfiguration.current.locales[0] ?: Locale.getDefault()
    // The relay's month is the UTC calendar month: show the day it starts, not the local time.
    val resets = remember(time.resetsAt, locale) {
        DateTimeFormatter.ofPattern(DateFormat.getBestDateTimePattern(locale, "dMMM"), locale)
            .format(Instant.ofEpochMilli(time.resetsAt).atZone(ZoneOffset.UTC))
    }
    val scheme = MaterialTheme.colorScheme
    BrandCard(Modifier.testTag("call_time")) {
        Column(Modifier.padding(horizontal = 20.dp, vertical = 16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
            Text(
                if (none) {
                    stringResource(R.string.call_minutes_none_left)
                } else {
                    pluralStringResource(R.plurals.call_minutes_left, left.coerceAtMost(Int.MAX_VALUE.toLong()).toInt(), left, time.minutesLimit)
                },
                style = MaterialTheme.typography.bodyLarge,
                color = if (none) scheme.error else scheme.onSurface,
                modifier = Modifier.testTag("call_time_left"),
            )
            LinearProgressIndicator(
                progress = { time.fractionLeft },
                color = if (none) scheme.error else scheme.primary,
                trackColor = scheme.surfaceContainerHighest,
                drawStopIndicator = {},
                modifier = Modifier.fillMaxWidth(),
            )
            Text(
                stringResource(R.string.call_minutes_resets, resets),
                style = MaterialTheme.typography.bodySmall,
                color = scheme.onSurfaceVariant,
            )
        }
    }
}

/** "Voice on calls": shown only when the relay offers a choice of voices. */
@Composable
fun VoiceSetting(status: Status) {
    val voices = status.voices.orEmpty()
    if (voices.isEmpty()) return
    val ctx = LocalContext.current.applicationContext
    var choosing by remember { mutableStateOf(false) }
    var saving by remember { mutableStateOf(false) }
    val current = status.voice
    val currentLabel = when (current) {
        null -> stringResource(R.string.settings_voice_default)
        else -> voiceLabel(voices.firstOrNull { it.id == current } ?: VoiceOption(current))
    }

    fun select(voice: String?) {
        choosing = false
        if (voice == current) return
        saving = true
        // Not the composition's scope: leaving the screen must not drop the answer.
        Graph.appScope.launch(Dispatchers.Main.immediate) {
            try {
                Graph.connection.setVoice(voice)
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                Toast.makeText(ctx, R.string.settings_voice_error, Toast.LENGTH_LONG).show()
            } finally {
                saving = false
            }
        }
    }

    BrandCard(onClick = { if (!saving) choosing = true }, modifier = Modifier.testTag("voice_setting")) {
        Row(Modifier.padding(20.dp), verticalAlignment = Alignment.CenterVertically) {
            Column(Modifier.weight(1f)) {
                Text(stringResource(R.string.settings_voice), style = MaterialTheme.typography.bodyLarge)
                Text(
                    currentLabel,
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                    modifier = Modifier.testTag("voice_current"),
                )
            }
            if (saving) CircularProgressIndicator(Modifier.size(20.dp), strokeWidth = 2.dp)
        }
    }

    if (choosing) {
        val lang = VoiceSamples.lang(LocalConfiguration.current.locales[0]?.language)
        // Lives as long as the dialog: closing it or leaving the screen releases the player.
        val player = remember { VoiceSamplePlayer { Toast.makeText(ctx, R.string.voice_sample_error, Toast.LENGTH_SHORT).show() } }
        DisposableEffect(player) { onDispose { player.release() } }
        AlertDialog(
            onDismissRequest = { choosing = false },
            title = { Text(stringResource(R.string.settings_voice)) },
            text = {
                Column(Modifier.selectableGroup().verticalScroll(rememberScrollState())) {
                    VoiceRow(stringResource(R.string.settings_voice_default), current == null, "voice_option_default", onClick = { select(null) })
                    for (v in voices) {
                        val url = VoiceSamples.sampleUrl(status.voiceSampleUrl, v.id, lang)
                        VoiceRow(voiceLabel(v), current == v.id, "voice_option_${v.id}", onClick = { select(v.id) }) {
                            if (url != null) SampleButton(v.id, player.playing == v.id) { player.toggle(v.id, url) }
                        }
                    }
                }
            },
            confirmButton = { TextButton(onClick = { choosing = false }) { Text(stringResource(R.string.cancel)) } },
        )
    }
}

@Composable
private fun VoiceRow(
    label: String,
    selected: Boolean,
    tag: String,
    onClick: () -> Unit,
    trailing: @Composable () -> Unit = {},
) {
    Row(
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.spacedBy(8.dp),
        modifier = Modifier
            .fillMaxWidth()
            .heightIn(min = 48.dp)
            .selectable(selected = selected, onClick = onClick, role = Role.RadioButton)
            .testTag(tag),
    ) {
        RadioButton(selected = selected, onClick = null)
        Text(label, style = MaterialTheme.typography.bodyLarge, modifier = Modifier.weight(1f))
        trailing()
    }
}

/** Play / stop a voice's sample; separate from the row, so tapping it doesn't pick the voice. */
@Composable
private fun SampleButton(voiceId: String, playing: Boolean, onClick: () -> Unit) {
    val name = voiceId.replaceFirstChar { it.titlecase(Locale.ROOT) }
    IconButton(onClick = onClick, modifier = Modifier.testTag("voice_sample_$voiceId")) {
        Icon(
            painterResource(if (playing) R.drawable.ic_stop else R.drawable.ic_play),
            stringResource(if (playing) R.string.voice_sample_stop else R.string.voice_sample_play, name),
            tint = MaterialTheme.colorScheme.primary,
        )
    }
}

/** "Ara · female": the capitalized id plus the localized gender, when known. */
@Composable
private fun voiceLabel(v: VoiceOption): String {
    val name = v.id.replaceFirstChar { it.titlecase(Locale.ROOT) }
    val gender = when (v.gender) {
        "female" -> R.string.voice_gender_female
        "male" -> R.string.voice_gender_male
        "neutral" -> R.string.voice_gender_neutral
        else -> null
    }
    return if (gender == null) name else stringResource(R.string.settings_voice_option, name, stringResource(gender))
}
