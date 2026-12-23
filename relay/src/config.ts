import { readFileSync } from "node:fs";
import type { IncomingMessage } from "node:http";
import { join } from "node:path";
import { APNS_HOSTS, type ApnsConfig } from "./push/apns.js";

export interface FcmClientConfig {
  project_id: string;
  application_id: string;
  api_key: string;
  sender_id: string;
}

export interface Config {
  host: string;
  port: number;
  publicUrl: string;
  dataDir: string;
  agentName: string;
  /** Explicit API key from env; otherwise one is generated and persisted. */
  apiKey?: string;
  ringTimeoutS: number;
  /** Reverse proxies in front of the relay; the client address is read that many hops from the right of X-Forwarded-For. */
  trustedProxies?: number;
  insecureDev: boolean;
  livekit?: LiveKitConfig;
  fcm?: {
    serviceAccountFile: string;
    client: FcmClientConfig;
    /** Overridable for tests. */
    apiBase: string;
  };
  /** APNs for iPhones; only the app publisher's key can push to the App Store app (docs/ios.md). */
  apns?: ApnsConfig;
  /** Voices the user may pick for calls (`AGENTRING_VOICES`); none = apps offer no choice. */
  voices?: VoiceOption[];
  /** URL template of voice samples, with `{voice}` and `{lang}` (`AGENTRING_VOICE_SAMPLE_URL`). */
  voiceSampleUrl?: string;
  /** Delete messages, events and finished calls older than this many days (`AGENTRING_RETENTION_DAYS`); off when unset. */
  retentionDays?: number;
  /** Hub mode: requests per second each tenant may make on average (`AGENTRING_HUB_RATE_PER_S`; 0 = no limit). */
  hubRatePerS?: number;
  /** Hub mode: how many requests a tenant may make at once above that rate (`AGENTRING_HUB_RATE_BURST`). */
  hubRateBurst?: number;
}

export const DEFAULT_HUB_RATE_PER_S = 20;
/** Opening the iPhone app sends one "read" per unread message, up to 200 at once. */
export const DEFAULT_HUB_RATE_BURST = 300;

export interface VoiceOption {
  id: string;
  gender?: "female" | "male" | "neutral";
}

export interface LiveKitConfig {
  /** URL handed to clients (phone and daemon) to join rooms, e.g. wss://relay.example.com. */
  publicUrl: string;
  /** URL the relay uses for LiveKit's server API (room service). */
  apiUrl: string;
  apiKey: string;
  apiSecret: string;
}

export const ANDROID_PACKAGE = "dev.agentring.app";
export const IOS_BUNDLE_ID = "dev.agentring.app";

function env(name: string, fallback?: string): string | undefined {
  const v = process.env[name];
  return v === undefined || v === "" ? fallback : v;
}

/**
 * Extracts the public Firebase client values for our Android package from a
 * google-services.json downloaded from the Firebase console.
 */
export function parseGoogleServices(json: unknown, pkg = ANDROID_PACKAGE): FcmClientConfig {
  const j = json as {
    project_info?: { project_id?: string; project_number?: string };
    client?: Array<{
      client_info?: { mobilesdk_app_id?: string; android_client_info?: { package_name?: string } };
      api_key?: Array<{ current_key?: string }>;
    }>;
  };
  const client = j.client?.find((c) => c.client_info?.android_client_info?.package_name === pkg);
  if (!client) {
    throw new Error(`google-services.json has no Android app with package name "${pkg}"`);
  }
  const out = {
    project_id: j.project_info?.project_id ?? "",
    sender_id: j.project_info?.project_number ?? "",
    application_id: client.client_info?.mobilesdk_app_id ?? "",
    api_key: client.api_key?.[0]?.current_key ?? "",
  };
  for (const [k, v] of Object.entries(out)) {
    if (!v) throw new Error(`google-services.json is missing ${k}`);
  }
  return out;
}

/** Fastify's `trustProxy`: trust exactly that many hops, nearest first. */
export function trustedHops(cfg: Pick<Config, "trustedProxies">): (address: string, hop: number) => boolean {
  const hops = cfg.trustedProxies ?? 1;
  return (_address, hop) => hop < hops;
}

/** The client's address, as `trustedHops` makes Fastify's `req.ip`, for code that runs before Fastify. */
export function clientAddress(req: IncomingMessage, cfg: Pick<Config, "trustedProxies">): string {
  const forwarded = String(req.headers["x-forwarded-for"] ?? "").split(",").map((a) => a.trim()).filter(Boolean).reverse();
  const hops = [req.socket.remoteAddress ?? "", ...forwarded];
  return hops[Math.min(cfg.trustedProxies ?? 1, forwarded.length)]!.slice(0, 64);
}

function trustedProxies(value: string): number {
  if (!/^\d+$/.test(value)) throw new Error(`AGENTRING_TRUSTED_PROXIES must be a number of proxies (got ${value})`);
  return Number(value);
}

function ringTimeoutS(value: string): number {
  if (!/^\d+$/.test(value) || Number(value) === 0) {
    throw new Error(`AGENTRING_RING_TIMEOUT_S must be a whole number of seconds above 0 (got ${value})`);
  }
  return Number(value);
}

/**
 * `AGENTRING_VOICES`: the voices users may pick for calls, comma-separated, each an id with
 * an optional gender, e.g. `ara:female,rex:male,sal:neutral`. They must be voices of the
 * voice provider the agents use (Grok here); the relay only stores the choice.
 */
export function parseVoices(value: string): VoiceOption[] {
  const out: VoiceOption[] = [];
  for (const item of value.split(",").map((s) => s.trim()).filter(Boolean)) {
    const [id = "", gender, ...rest] = item.split(":").map((s) => s.trim());
    if (!/^[A-Za-z0-9_-]{1,40}$/.test(id) || rest.length > 0) {
      throw new Error(`AGENTRING_VOICES: bad voice ${JSON.stringify(item)} (use id or id:female|male|neutral)`);
    }
    if (gender !== undefined && gender !== "female" && gender !== "male" && gender !== "neutral") {
      throw new Error(`AGENTRING_VOICES: gender of ${id} must be female, male or neutral`);
    }
    if (out.some((v) => v.id === id)) throw new Error(`AGENTRING_VOICES: ${id} is listed twice`);
    out.push(gender ? { id, gender } : { id });
  }
  return out;
}

function wholeNumber(name: string, value: string, min: number): number {
  if (!/^\d+$/.test(value) || Number(value) < min) throw new Error(`${name} must be a whole number of at least ${min} (got ${value})`);
  return Number(value);
}

/** `AGENTRING_RETENTION_DAYS`: unset or 0 = keep everything (the default). */
export function retentionDays(value: string | undefined): number | undefined {
  if (value === undefined) return undefined;
  const days = wholeNumber("AGENTRING_RETENTION_DAYS", value, 0);
  return days === 0 ? undefined : days;
}

export function voiceSampleUrl(value: string | undefined): string | undefined {
  if (value === undefined) return undefined;
  if (!value.startsWith("https://") || !value.includes("{voice}")) {
    throw new Error("AGENTRING_VOICE_SAMPLE_URL must be an https:// URL with {voice} (and optionally {lang})");
  }
  return value;
}

export function loadConfig(): Config {
  const dataDir = env("AGENTRING_DATA_DIR", "./data")!;
  const port = Number(env("PORT", "8080"));
  const publicUrl = env("AGENTRING_PUBLIC_URL", `http://localhost:${port}`)!.replace(/\/+$/, "");
  const insecureDev = env("AGENTRING_INSECURE_DEV") === "1";
  if (!publicUrl.startsWith("https://") && !insecureDev) {
    throw new Error(
      `AGENTRING_PUBLIC_URL must be https:// (got ${publicUrl}). Set AGENTRING_INSECURE_DEV=1 for local development only.`,
    );
  }

  let fcm: Config["fcm"];
  const saFile = env("FCM_SERVICE_ACCOUNT_FILE");
  const gsFile = env("FCM_GOOGLE_SERVICES_FILE");
  if (saFile || gsFile) {
    if (!saFile || !gsFile) {
      throw new Error("Set both FCM_SERVICE_ACCOUNT_FILE and FCM_GOOGLE_SERVICES_FILE to enable push");
    }
    fcm = {
      serviceAccountFile: saFile,
      client: parseGoogleServices(JSON.parse(readFileSync(gsFile, "utf8"))),
      apiBase: env("FCM_API_BASE", "https://fcm.googleapis.com")!,
    };
  }

  let apns: ApnsConfig | undefined;
  const apnsKeyFile = env("APNS_KEY_FILE");
  const apnsKeyId = env("APNS_KEY_ID");
  const apnsTeamId = env("APNS_TEAM_ID");
  if (apnsKeyFile || apnsKeyId || apnsTeamId) {
    if (!apnsKeyFile || !apnsKeyId || !apnsTeamId) {
      throw new Error("Set APNS_KEY_FILE, APNS_KEY_ID and APNS_TEAM_ID to enable iPhone push");
    }
    apns = {
      keyFile: apnsKeyFile,
      keyId: apnsKeyId,
      teamId: apnsTeamId,
      topic: env("APNS_TOPIC", IOS_BUNDLE_ID)!,
      hosts: {
        production: env("APNS_HOST", APNS_HOSTS.production)!.replace(/\/+$/, ""),
        sandbox: env("APNS_SANDBOX_HOST", APNS_HOSTS.sandbox)!.replace(/\/+$/, ""),
      },
    };
  }

  let livekit: LiveKitConfig | undefined;
  const lkKey = env("LIVEKIT_API_KEY");
  // Prefer a file (mounted read-only) so the secret never sits in the environment,
  // where `docker inspect` and deploy tooling would show it.
  const lkSecretFile = env("LIVEKIT_API_SECRET_FILE");
  const lkSecret = lkSecretFile ? readFileSync(lkSecretFile, "utf8").trim() : env("LIVEKIT_API_SECRET");
  if (lkKey || lkSecret) {
    if (!lkKey || !lkSecret) throw new Error("Set LIVEKIT_API_KEY and LIVEKIT_API_SECRET (or LIVEKIT_API_SECRET_FILE) to enable calls");
    // Anyone holding the secret can mint tokens for any call room.
    if (lkSecret.length < 32) throw new Error("LIVEKIT_API_SECRET must be at least 32 characters (generate one with: openssl rand -base64 32)");
    // By default LiveKit is served on the relay's own hostname (Caddy routes /rtc to it).
    const lkPublic = env("LIVEKIT_URL", publicUrl.replace(/^http/, "ws"))!.replace(/\/+$/, "");
    livekit = {
      publicUrl: lkPublic,
      apiUrl: env("LIVEKIT_API_URL", lkPublic.replace(/^ws/, "http"))!.replace(/\/+$/, ""),
      apiKey: lkKey,
      apiSecret: lkSecret,
    };
  }

  return {
    host: env("HOST", "0.0.0.0")!,
    port,
    publicUrl,
    dataDir,
    agentName: env("AGENTRING_AGENT_NAME", "Agent")!,
    apiKey: env("AGENTRING_API_KEY"),
    ringTimeoutS: ringTimeoutS(env("AGENTRING_RING_TIMEOUT_S", "30")!),
    trustedProxies: trustedProxies(env("AGENTRING_TRUSTED_PROXIES", "1")!),
    insecureDev,
    fcm,
    apns,
    livekit,
    voices: parseVoices(env("AGENTRING_VOICES", "")!),
    voiceSampleUrl: voiceSampleUrl(env("AGENTRING_VOICE_SAMPLE_URL")),
    retentionDays: retentionDays(env("AGENTRING_RETENTION_DAYS")),
    hubRatePerS: wholeNumber("AGENTRING_HUB_RATE_PER_S", env("AGENTRING_HUB_RATE_PER_S", String(DEFAULT_HUB_RATE_PER_S))!, 0),
    hubRateBurst: wholeNumber("AGENTRING_HUB_RATE_BURST", env("AGENTRING_HUB_RATE_BURST", String(DEFAULT_HUB_RATE_BURST))!, 1),
  };
}

export function dbPath(cfg: Config): string {
  return cfg.dataDir === ":memory:" ? ":memory:" : join(cfg.dataDir, "relay.db");
}
