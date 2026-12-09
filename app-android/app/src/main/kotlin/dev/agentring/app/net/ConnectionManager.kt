package dev.agentring.app.net

import android.util.Log
import androidx.lifecycle.DefaultLifecycleObserver
import androidx.lifecycle.LifecycleOwner
import dev.agentring.app.Graph
import dev.agentring.core.Event
import dev.agentring.core.RelayApi
import dev.agentring.core.RelayException
import dev.agentring.core.RelaySocket
import dev.agentring.core.Status
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

/**
 * Keeps a live event stream open while the app is in the foreground. In the
 * background the phone relies on push (FCM) instead.
 */
class ConnectionManager : DefaultLifecycleObserver {
    private val _relayState = MutableStateFlow(RelaySocket.State.DISCONNECTED)
    val relayState: StateFlow<RelaySocket.State> = _relayState

    private val _agentOnline = MutableStateFlow<Boolean?>(null)
    val agentOnline: StateFlow<Boolean?> = _agentOnline

    private val _status = MutableStateFlow<Status?>(null)

    /**
     * The relay's last `GET /v1/status` (voice choice, call time left). Refreshed when the
     * app comes to the foreground and after a call ends; kept while in the background.
     */
    val status: StateFlow<Status?> = _status

    @Volatile private var socket: RelaySocket? = null
    private var foreground = false

    override fun onStart(owner: LifecycleOwner) {
        synchronized(this) { foreground = true }
        connect()
    }

    override fun onStop(owner: LifecycleOwner) {
        synchronized(this) { foreground = false }
        disconnect()
    }

    @Synchronized
    fun connect() {
        if (!foreground || socket != null) return
        // Read before the pairing: an unpair in between then makes this work stale, never current.
        val generation = Graph.messages.generation
        val stale = { generation != Graph.messages.generation }
        val p = Graph.pairing.current ?: return
        if (Graph.pairing.revoked.value) return
        val api = RelayApi(p.relayUrl, p.deviceJwt, userAgent = Graph.userAgent)
        var created: RelaySocket? = null
        val s = RelaySocket(api, { Graph.messages.lastSeq }, object : RelaySocket.Listener {
            override fun onEvent(event: Event) {
                if (stale()) return
                if (event is Event.AgentPresence) _agentOnline.value = event.online
                when (event) {
                    // The socket may replay an old invite: check it's still ringing first.
                    is Event.CallInvite -> Graph.calls.onInvite(event, verifyFirst = true)
                    is Event.CallAnswer, is Event.CallEnd, is Event.CallMissed -> Graph.calls.onCallEvent(event)
                    else -> Unit
                }
                // Call time left changes once a call is over (also one on another phone).
                if (event is Event.CallEnd) refreshStatusAfterCall()
                Graph.messages.apply(event, advanceSeq = true, generation = generation)
            }

            override fun onState(state: RelaySocket.State) {
                // A socket being torn down must not overwrite its replacement's state.
                if (socket === created) _relayState.value = state
            }

            override fun onUnauthorized() {
                Log.w(TAG, "relay rejected our credentials")
                if (!stale()) Graph.pairing.markRevoked()
            }

            override fun onWrongRelay(relayId: String) {
                Log.w(TAG, "disconnected: the server says it is relay $relayId, we are paired with ${p.relayId}")
            }
        }, expectedRelayId = p.relayId)
        created = s
        socket = s
        s.start()

        Graph.appScope.launch(Dispatchers.IO) {
            try {
                Graph.messages.refresh(api, generation)
                // A group call may be going on without this phone (missed ring, push lost): offer to join.
                val status = api.status()
                if (!stale()) {
                    _status.value = status
                    Graph.calls.onActiveCall(status.activeCall)
                }
            } catch (e: RelayException) {
                if (e.isUnauthorized && !stale()) Graph.pairing.markRevoked()
            } catch (e: Exception) {
                Log.w(TAG, "refresh failed", e)
            }
            Graph.push.ensureRegistered()
        }
    }

    @Synchronized
    fun disconnect() {
        socket?.stop()
        socket = null
        _relayState.value = RelaySocket.State.DISCONNECTED
        _agentOnline.value = null
    }

    @Volatile private var statusRefresh: Job? = null

    /**
     * Fetches the status again in the background (e.g. after a call ended). A newer request
     * replaces a pending one, so a burst of replayed `call.end` events makes one request.
     */
    fun refreshStatus(delayMs: Long = 0) {
        val generation = Graph.messages.generation
        if (Graph.pairing.revoked.value) return
        val api = Graph.api() ?: return
        statusRefresh?.cancel()
        statusRefresh = Graph.appScope.launch(Dispatchers.IO) {
            if (delayMs > 0) delay(delayMs)
            try {
                val status = api.status()
                if (generation == Graph.messages.generation) _status.value = status
            } catch (e: RelayException) {
                if (e.isUnauthorized && generation == Graph.messages.generation) Graph.pairing.markRevoked()
            } catch (e: CancellationException) {
                throw e // replaced by a newer refresh
            } catch (e: Exception) {
                Log.w(TAG, "status refresh failed", e)
            }
        }
    }

    /** Call time left changed: the relay counts it when the call ends, so wait a moment. */
    fun refreshStatusAfterCall() = refreshStatus(STATUS_AFTER_CALL_MS)

    /**
     * Picks the voice on calls (`null` = the agent's default) and updates [status].
     * Throws on failure; [status] then keeps the previous voice.
     */
    suspend fun setVoice(voice: String?) {
        val generation = Graph.messages.generation
        val api = Graph.api() ?: throw IllegalStateException("not paired")
        val settings = withContext(Dispatchers.IO) { api.updateSettings(voice) }
        if (generation == Graph.messages.generation) _status.value = _status.value?.copy(voice = settings.voice)
    }

    /** Forgets the last status (unpair or a new pairing). */
    fun clearStatus() {
        _status.value = null
    }

    fun reconnect() {
        disconnect()
        connect()
    }

    private companion object {
        const val TAG = "ConnectionManager"
        /** Give the relay a moment to count the call's time before asking for it. */
        const val STATUS_AFTER_CALL_MS = 1_500L
    }
}
