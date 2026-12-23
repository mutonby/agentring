import { mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, describe, expect, it } from "vitest";
import { loadConfig, parseVoices, voiceSampleUrl } from "../src/config.js";

const saved = { ...process.env };
afterEach(() => {
  process.env = { ...saved };
});

function baseEnv() {
  process.env.AGENTRING_PUBLIC_URL = "https://relay.test";
  process.env.AGENTRING_DATA_DIR = ":memory:";
  delete process.env.LIVEKIT_API_KEY;
  delete process.env.LIVEKIT_API_SECRET;
  delete process.env.LIVEKIT_API_SECRET_FILE;
  delete process.env.LIVEKIT_URL;
  delete process.env.LIVEKIT_API_URL;
}

describe("LiveKit config", () => {
  it("reads the secret from a file and defaults the URLs to the relay's host", () => {
    baseEnv();
    const dir = mkdtempSync(join(tmpdir(), "agentring-"));
    writeFileSync(join(dir, "secret"), "s".repeat(40) + "\n");
    process.env.LIVEKIT_API_KEY = "lk_test";
    process.env.LIVEKIT_API_SECRET_FILE = join(dir, "secret");
    const lk = loadConfig().livekit!;
    expect(lk.apiSecret).toBe("s".repeat(40));
    expect(lk.publicUrl).toBe("wss://relay.test");
    expect(lk.apiUrl).toBe("https://relay.test");
  });

  it("rejects weak or half-configured secrets and leaves calls off without LiveKit", () => {
    baseEnv();
    expect(loadConfig().livekit).toBeUndefined();
    process.env.LIVEKIT_API_KEY = "lk_test";
    expect(() => loadConfig()).toThrow(/LIVEKIT_API_SECRET/);
    process.env.LIVEKIT_API_SECRET = "short";
    expect(() => loadConfig()).toThrow(/at least 32/);
  });
});

describe("ring timeout", () => {
  it("defaults to 30 s and rejects values that would break or instantly expire calls", () => {
    baseEnv();
    delete process.env.AGENTRING_RING_TIMEOUT_S;
    expect(loadConfig().ringTimeoutS).toBe(30);
    process.env.AGENTRING_RING_TIMEOUT_S = "45";
    expect(loadConfig().ringTimeoutS).toBe(45);
    for (const bad of ["30s", "0", "-5", "1.5", "abc"]) {
      process.env.AGENTRING_RING_TIMEOUT_S = bad;
      expect(() => loadConfig(), bad).toThrow(/AGENTRING_RING_TIMEOUT_S/);
    }
  });
});

describe("AGENTRING_VOICES", () => {
  it("parses ids with optional genders and rejects bad lists", () => {
    expect(parseVoices("ara:female, rex:male,sal")).toEqual([{ id: "ara", gender: "female" }, { id: "rex", gender: "male" }, { id: "sal" }]);
    expect(parseVoices("")).toEqual([]);
    expect(() => parseVoices("ara:robot")).toThrow(/gender/);
    expect(() => parseVoices("a b")).toThrow(/bad voice/);
    expect(() => parseVoices("ara,ara")).toThrow(/twice/);
  });
});

describe("AGENTRING_VOICE_SAMPLE_URL", () => {
  it("must be an https template with {voice}", () => {
    expect(voiceSampleUrl(undefined)).toBeUndefined();
    expect(voiceSampleUrl("https://x.test/{voice}-{lang}.mp3")).toBe("https://x.test/{voice}-{lang}.mp3");
    expect(() => voiceSampleUrl("http://x.test/{voice}.mp3")).toThrow();
    expect(() => voiceSampleUrl("https://x.test/a.mp3")).toThrow();
  });
});

describe("hub rate and retention config", () => {
  it("defaults to 20/s with a burst of 300 and no retention, and rejects bad values", () => {
    baseEnv();
    delete process.env.AGENTRING_HUB_RATE_PER_S;
    delete process.env.AGENTRING_HUB_RATE_BURST;
    delete process.env.AGENTRING_RETENTION_DAYS;
    expect(loadConfig()).toMatchObject({ hubRatePerS: 20, hubRateBurst: 300, retentionDays: undefined });
    process.env.AGENTRING_HUB_RATE_PER_S = "0";
    process.env.AGENTRING_RETENTION_DAYS = "90";
    expect(loadConfig()).toMatchObject({ hubRatePerS: 0, retentionDays: 90 });
    process.env.AGENTRING_HUB_RATE_BURST = "0";
    expect(() => loadConfig()).toThrow(/AGENTRING_HUB_RATE_BURST/);
    process.env.AGENTRING_HUB_RATE_BURST = "10";
    process.env.AGENTRING_HUB_RATE_PER_S = "fast";
    expect(() => loadConfig()).toThrow(/AGENTRING_HUB_RATE_PER_S/);
  });
});
