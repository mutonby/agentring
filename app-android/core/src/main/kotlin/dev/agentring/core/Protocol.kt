package dev.agentring.core

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import java.net.URLEncoder

/**
 * Kotlin mirror of protocol/relay.openapi.yaml. Kept honest by
 * ProtocolFixturesTest, which round-trips every file in protocol/examples.
 */
val ProtocolJson = Json {
    ignoreUnknownKeys = true
    explicitNulls = false
    encodeDefaults = true
}

@Serializable
data class QrPayload(
    val v: Int,
    @SerialName("relay_url") val relayUrl: String,
    @SerialName("pairing_token") val pairingToken: String,
) {
    companion object {
        /** Parses the QR / pasted pairing code. Throws [IllegalArgumentException] with a user-facing reason. */
        fun parse(raw: String): QrPayload {
            val p = try {
                ProtocolJson.decodeFromString<QrPayload>(raw.trim())
            } catch (e: Exception) {
                throw IllegalArgumentException("This is not an agentring pairing code")
            }
            require(p.v == 1) { "Unsupported pairing code version ${p.v}; update the app" }
            require(p.pairingToken.startsWith("pt_")) { "Invalid pairing token" }
            RelayUrlPolicy.check(p.relayUrl)
            return p
        }
    }
}

@Serializable
data class PairRequest(
    @SerialName("pairing_token") val pairingToken: String,
    @SerialName("device_name") val deviceName: String,
    val platform: String = "android",
    @SerialName("app_version") val appVersion: String? = null,
    @SerialName("fcm_token") val fcmToken: String? = null,
)

@Serializable
data class FcmConfig(
    @SerialName("project_id") val projectId: String,
    @SerialName("application_id") val applicationId: String,
    @SerialName("api_key") val apiKey: String,
    @SerialName("sender_id") val senderId: String,
)

@Serializable
data class PushConfig(val provider: String, val fcm: FcmConfig)

@Serializable
data class PairResponse(
    @SerialName("device_id") val deviceId: String,
    @SerialName("device_jwt") val deviceJwt: String,
    @SerialName("push_secret") val pushSecret: String,
    @SerialName("relay_id") val relayId: String,
    @SerialName("agent_name") val agentName: String,
    @SerialName("push_config") val pushConfig: PushConfig? = null,
)

@Serializable
data class Message(
    @SerialName("msg_id") val msgId: String,
    val from: String,
    val text: String,
    @SerialName("reply_to") val replyTo: String? = null,
    @SerialName("client_msg_id") val clientMsgId: String? = null,
    @SerialName("device_id") val deviceId: String? = null,
    @SerialName("created_at") val createdAt: Long,
    @SerialName("read_at") val readAt: Long? = null,
) {
    val fromAgent: Boolean get() = from == FROM_AGENT

    companion object {
        const val FROM_AGENT = "agent"
        const val FROM_USER = "user"
    }
}

@Serializable
data class MessagePage(val messages: List<Message>, @SerialName("has_more") val hasMore: Boolean)

@Serializable
data class Status(
    @SerialName("relay_id") val relayId: String,
    val version: String,
    @SerialName("agent_name") val agentName: String,
    @SerialName("agent_online") val agentOnline: Boolean,
    @SerialName("push_provider") val pushProvider: String,
    /** The call currently ringing or active, if any. */
    @SerialName("active_call") val activeCall: Call? = null,
    /** The voice the user picked for calls; null = the agent's default. */
    val voice: String? = null,
    /** Voices the user can pick from; null or empty = no choice offered (hide the picker). */
    val voices: List<VoiceOption>? = null,
    /** URL template to hear each voice (`{voice}`, `{lang}`); see [VoiceSamples.sampleUrl]. Null = no samples. */
    @SerialName("voice_sample_url") val voiceSampleUrl: String? = null,
    /** This month's call time; null on relays/plans without a monthly limit. */
    @SerialName("call_time") val callTime: CallTime? = null,
)

@Serializable
data class VoiceOption(
    val id: String,
    /** `female`, `male` or `neutral`; kept as a string so a new value doesn't break decoding. */
    val gender: String? = null,
)

object VoiceSamples {
    /** The `{lang}` for a sample: `es` for a Spanish app, `en` for anything else. */
    fun lang(language: String?): String = if (language.equals("es", ignoreCase = true)) "es" else "en"

    /**
     * Fills the relay's `voice_sample_url` template for one voice. Returns null when there is
     * no template or the result isn't https (http only on a private network, like the relay).
     */
    fun sampleUrl(template: String?, voiceId: String, lang: String): String? {
        if (template.isNullOrBlank()) return null
        val url = template
            .replace("{voice}", URLEncoder.encode(voiceId, "UTF-8"))
            .replace("{lang}", URLEncoder.encode(lang, "UTF-8"))
        return url.takeIf { runCatching { RelayUrlPolicy.check(it) }.isSuccess }
    }
}

/** Body and response of `PATCH /v1/settings`. */
@Serializable
data class Settings(val voice: String? = null)

@Serializable
data class CallTime(
    @SerialName("used_s") val usedS: Long,
    @SerialName("limit_s") val limitS: Long,
    /** Epoch ms of the start of the next UTC month, when [usedS] goes back to 0. */
    @SerialName("resets_at") val resetsAt: Long,
) {
    /** Whole minutes left this month (rounded down, never negative). */
    val minutesLeft: Long get() = maxOf(0L, limitS - usedS) / 60

    /** Whole minutes in the monthly allowance. */
    val minutesLimit: Long get() = maxOf(0L, limitS) / 60

    /** Share of the allowance left, 0..1. */
    val fractionLeft: Float
        get() = if (limitS <= 0) 0f else (maxOf(0L, limitS - usedS).toFloat() / limitS).coerceIn(0f, 1f)
}

@Serializable
data class Call(
    @SerialName("call_id") val callId: String,
    val direction: String,
    val state: String,
    val reason: String? = null,
    val priority: String,
    @SerialName("agent_name") val agentName: String,
    @SerialName("created_at") val createdAt: Long,
    @SerialName("answered_at") val answeredAt: Long? = null,
    @SerialName("ended_at") val endedAt: Long? = null,
    @SerialName("ended_by") val endedBy: String? = null,
    @SerialName("end_reason") val endReason: String? = null,
    @SerialName("duration_ms") val durationMs: Long? = null,
    @SerialName("device_id") val deviceId: String? = null,
) {
    val isRinging: Boolean get() = state == "ringing"
    val isActive: Boolean get() = state == "active"

    /** A group call from the agent that is in progress: a phone not on it may join. */
    val isJoinable: Boolean get() = isActive && direction == "agent_to_user"
}

@Serializable
data class JoinInfo(
    @SerialName("livekit_url") val livekitUrl: String,
    @SerialName("livekit_token") val livekitToken: String,
    val room: String,
    val identity: String,
    @SerialName("expires_at") val expiresAt: Long,
)

@Serializable
data class CallWithJoin(val call: Call, val join: JoinInfo)

@Serializable
data class ApiErrorBody(val error: Detail) {
    @Serializable
    data class Detail(val code: String, val message: String)
}

/** Relay events. Unknown types decode to [Event.Unknown] so old apps keep working. */
sealed interface Event {
    val type: String
    val id: String
    val ts: Long
    val seq: Long?

    @Serializable
    data class CallInvite(
        override val type: String, override val id: String, override val ts: Long, override val seq: Long? = null,
        @SerialName("call_id") val callId: String,
        val direction: String,
        @SerialName("agent_name") val agentName: String,
        val reason: String,
        val priority: String,
        @SerialName("expires_at") val expiresAt: Long,
    ) : Event

    @Serializable
    data class CallRinging(
        override val type: String, override val id: String, override val ts: Long, override val seq: Long? = null,
        @SerialName("call_id") val callId: String,
        @SerialName("device_id") val deviceId: String,
    ) : Event

    /** call.accept and call.decline share a shape. */
    @Serializable
    data class CallAnswer(
        override val type: String, override val id: String, override val ts: Long, override val seq: Long? = null,
        @SerialName("call_id") val callId: String,
        val by: String,
        @SerialName("device_id") val deviceId: String? = null,
    ) : Event

    @Serializable
    data class CallEnd(
        override val type: String, override val id: String, override val ts: Long, override val seq: Long? = null,
        @SerialName("call_id") val callId: String,
        val by: String,
        val reason: String,
        @SerialName("duration_ms") val durationMs: Long? = null,
    ) : Event

    @Serializable
    data class CallMissed(
        override val type: String, override val id: String, override val ts: Long, override val seq: Long? = null,
        @SerialName("call_id") val callId: String,
    ) : Event

    @Serializable
    data class MsgNew(
        override val type: String, override val id: String, override val ts: Long, override val seq: Long? = null,
        @SerialName("msg_id") val msgId: String,
        val from: String,
        val text: String,
        @SerialName("reply_to") val replyTo: String? = null,
        val truncated: Boolean? = null,
    ) : Event {
        fun toMessage() = Message(msgId = msgId, from = from, text = text, replyTo = replyTo, createdAt = ts)
    }

    @Serializable
    data class MsgRead(
        override val type: String, override val id: String, override val ts: Long, override val seq: Long? = null,
        @SerialName("msg_id") val msgId: String,
        val by: String,
    ) : Event

    @Serializable
    data class AgentPresence(
        override val type: String, override val id: String, override val ts: Long, override val seq: Long? = null,
        val online: Boolean,
    ) : Event

    @Serializable
    data class WsHello(
        override val type: String, override val id: String, override val ts: Long, override val seq: Long? = null,
        @SerialName("relay_id") val relayId: String,
        @SerialName("last_seq") val lastSeq: Long,
        @SerialName("server_ts") val serverTs: Long,
    ) : Event

    data class Unknown(
        override val type: String, override val id: String, override val ts: Long, override val seq: Long?,
        val raw: JsonObject,
    ) : Event

    companion object {
        fun parse(json: String): Event = parse(ProtocolJson.parseToJsonElement(json).jsonObject)

        fun parse(obj: JsonObject): Event {
            val type = obj["type"]?.jsonPrimitive?.content ?: throw IllegalArgumentException("event without type")
            val j = ProtocolJson
            return when (type) {
                "call.invite" -> j.decodeFromJsonElement(CallInvite.serializer(), obj)
                "call.ringing" -> j.decodeFromJsonElement(CallRinging.serializer(), obj)
                "call.accept", "call.decline" -> j.decodeFromJsonElement(CallAnswer.serializer(), obj)
                "call.end" -> j.decodeFromJsonElement(CallEnd.serializer(), obj)
                "call.missed" -> j.decodeFromJsonElement(CallMissed.serializer(), obj)
                "msg.new" -> j.decodeFromJsonElement(MsgNew.serializer(), obj)
                "msg.read" -> j.decodeFromJsonElement(MsgRead.serializer(), obj)
                "agent.presence" -> j.decodeFromJsonElement(AgentPresence.serializer(), obj)
                "ws.hello" -> j.decodeFromJsonElement(WsHello.serializer(), obj)
                else -> Unknown(
                    type = type,
                    id = obj["id"]?.jsonPrimitive?.content ?: "",
                    ts = obj["ts"]?.jsonPrimitive?.content?.toLongOrNull() ?: 0L,
                    seq = obj["seq"]?.jsonPrimitive?.content?.toLongOrNull(),
                    raw = obj,
                )
            }
        }
    }
}
