import AVFoundation
import Foundation
import Observation
import os

private let log = Logger(subsystem: "dev.agentring.app", category: "voice-sample")

/// Plays a voice sample (an https mp3) so the user can hear a voice before picking it.
/// Never while a call is on: CallKit owns the audio session then.
@MainActor
@Observable
final class VoiceSamplePlayer {
    static let shared = VoiceSamplePlayer()

    /// The voice whose sample is playing (or loading).
    private(set) var playing: String?

    @ObservationIgnored private var player: AVPlayer?
    @ObservationIgnored private var statusObservation: NSKeyValueObservation?
    @ObservationIgnored private var endObservers: [NSObjectProtocol] = []
    /// We activated the audio session and must give it back.
    @ObservationIgnored private var ownsSession = false
    /// Called with a user-facing message when a sample can't play.
    @ObservationIgnored var onError: ((String) -> Void)?

    /// Plays `voice`'s sample, stopping any other. Returns false (and plays nothing) during a call.
    @discardableResult
    func play(_ voice: String, url: URL) -> Bool {
        stop()
        guard CallController.shared.phase == nil else { return false }
        do {
            let s = AVAudioSession.sharedInstance()
            try s.setCategory(.playback, mode: .default)
            try s.setActive(true)
            ownsSession = true
        } catch {
            log.error("audio session: \(error.localizedDescription, privacy: .public)")
            fail()
            return false
        }
        let item = AVPlayerItem(url: url)
        statusObservation = item.observe(\.status) { item, _ in
            guard item.status == .failed else { return }
            let why = item.error?.localizedDescription ?? "?"
            Task { @MainActor in
                log.error("sample \(voice, privacy: .public) failed: \(why, privacy: .public)")
                VoiceSamplePlayer.shared.fail(voice)
            }
        }
        let nc = NotificationCenter.default
        endObservers = [
            nc.addObserver(forName: AVPlayerItem.didPlayToEndTimeNotification, object: item, queue: .main) { _ in
                Task { @MainActor in VoiceSamplePlayer.shared.finished(voice) }
            },
            nc.addObserver(forName: AVPlayerItem.failedToPlayToEndTimeNotification, object: item, queue: .main) { _ in
                Task { @MainActor in VoiceSamplePlayer.shared.fail(voice) }
            },
        ]
        let p = AVPlayer(playerItem: item)
        player = p
        playing = voice
        p.play()
        return true
    }

    /// Stops playback and gives the audio session back (other apps' audio resumes).
    func stop() {
        teardown()
        guard ownsSession else { return }
        ownsSession = false
        // During a call the session is CallKit's: never deactivate it then.
        guard CallController.shared.phase == nil else { return }
        do {
            try AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
        } catch {
            log.info("audio session off: \(error.localizedDescription, privacy: .public)")
        }
    }

    /// A call is starting: stop at once and leave the session alone (CallKit reconfigures
    /// and activates it; `AudioGate.prepareSession` sets the call category).
    func stopForCall() {
        guard player != nil || ownsSession else { return }
        teardown()
        ownsSession = false
    }

    private func finished(_ voice: String) {
        if playing == voice { stop() }
    }

    private func fail(_ voice: String? = nil) {
        if let voice, playing != voice { return }
        stop()
        onError?(L("voice_sample_failed"))
    }

    private func teardown() {
        player?.pause()
        player = nil
        statusObservation?.invalidate()
        statusObservation = nil
        endObservers.forEach { NotificationCenter.default.removeObserver($0) }
        endObservers = []
        playing = nil
    }
}
