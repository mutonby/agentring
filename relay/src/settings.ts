import type { Config, VoiceOption } from "./config.js";
import { type Db, getMeta, setMeta } from "./db/database.js";
import { ApiError } from "./errors.js";

/** A voice id, as `VoiceId` in the protocol. */
export const VOICE_ID = /^[A-Za-z0-9_-]{1,40}$/;

/** The voice the user picked for calls; null = the agent's default. */
export function getVoice(db: Db): string | null {
  return getMeta(db, "voice") || null;
}

/**
 * Stores the user's voice (null clears it). With `voices` (the operator's list), only one
 * of their ids is accepted.
 */
export function setVoice(db: Db, voice: string | null, voices: VoiceOption[] | undefined): void {
  if (voice !== null) {
    if (!VOICE_ID.test(voice)) throw new ApiError(400, "invalid_request", "voice must be a voice id");
    if (voices && !voices.some((v) => v.id === voice)) {
      throw new ApiError(400, "invalid_request", `Unknown voice; use one of ${voices.map((v) => v.id).join(", ")}`);
    }
  }
  setMeta(db, "voice", voice ?? "");
}

export const offeredVoices = (cfg: Pick<Config, "voices">): VoiceOption[] | undefined =>
  cfg.voices && cfg.voices.length > 0 ? cfg.voices : undefined;
