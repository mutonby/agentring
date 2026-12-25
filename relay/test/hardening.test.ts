import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import type { AddressInfo } from "node:net";
import { PassThrough } from "node:stream";
import { afterEach, describe, expect, it, vi } from "vitest";
import WebSocket from "ws";
import Fastify, { type FastifyInstance } from "fastify";
import { buildApp, logSerializers, MAX_LISTS_IN_FLIGHT, MAX_LOGGED_URL } from "../src/app.js";
import { retentionDays } from "../src/config.js";
import type { Config } from "../src/config.js";
import { DatabaseSync } from "node:sqlite";
import { buildHub, type Hub, MAX_AGENT_TOKENS_PER_TENANT } from "../src/hub/hub.js";
import { Registry } from "../src/hub/registry.js";
import { DEFAULT_TENANT_LIMITS } from "../src/quota.js";
import { fitPage, MAX_PAGE_BYTES, maxInFlight, TokenBuckets } from "../src/rate-limit.js";
import { pruneOld } from "../src/retention.js";
import { CLOSE_UNAUTHORIZED, WsHub } from "../src/routes/ws.js";
import type { EventLog } from "../src/events.js";
import { AGENT, FakeLiveKit, FakePush, pairDevice, setup, testConfig } from "./helpers.js";

const ADMIN_TOKEN = "admin-token-0123456789-0123456789-abcdef";
const MCP_TOKEN = "mcp-token-0123456789-0123456789-abcdef-xyz";
const ADMIN = { authorization: `Bearer ${ADMIN_TOKEN}` };
const MCP = { authorization: `Bearer ${MCP_TOKEN}` };
const UNLIMITED_BODY = { max_devices: null, call_seconds_per_month: null, messages_per_day: null };

let dir: string | undefined;
let app: FastifyInstance | undefined;
let hub: Hub;
let url: string;

async function startHub(over: Partial<Config> = {}, mcpToken?: string) {
  dir = mkdtempSync(join(tmpdir(), "agentring-hard-"));
  ({ app, hub } = await buildHub(testConfig({ dataDir: dir, ...over }), {
    adminToken: ADMIN_TOKEN,
    mcpToken,
    logger: false,
    livekit: new FakeLiveKit(),
    pushProvider: new FakePush(),
  }));
  await app.listen({ host: "127.0.0.1", port: 0 });
  url = `http://127.0.0.1:${(app.server.address() as AddressInfo).port}`;
}

afterEach(async () => {
  vi.restoreAllMocks();
  await app?.close();
  app = undefined;
  if (dir) rmSync(dir, { recursive: true, force: true });
  dir = undefined;
});

async function createTenant(limits: Record<string, number | null> = UNLIMITED_BODY) {
  const r = await app!.inject({ method: "POST", url: "/admin/v1/tenants", headers: ADMIN, payload: { limits } });
  expect(r.statusCode).toBe(201);
  const body = r.json() as { tenant: { tenant_id: string }; api_key: string };
  return { tid: body.tenant.tenant_id, apiKey: body.api_key, auth: { authorization: `Bearer ${body.api_key}` } };
}

/** Fills a tenant's event log with ~12 MB (more than the loopback socket buffers), so a client that doesn't read stalls the replay. */
async function bigLog(tid: string) {
  const t = (await hub.tenant(tid))!;
  // Each event is a disk write: few and big, or a slow disk runs past the test's time limit.
  for (let i = 0; i < 300; i++) t.built.ctx.events.emit({ type: "msg.new", msg_id: `msg_${i}`, from: "agent", text: "x".repeat(40_000) });
  return t;
}

/** Opens an agent socket that stops reading as soon as it is upgraded (replay stays in progress). */
function stalledSocket(tid: string, auth: Record<string, string>) {
  const ws = new WebSocket(`${url.replace("http", "ws")}/t/${tid}/v1/ws?after_seq=0`, { headers: auth });
  const opened = new Promise<void>((resolve, reject) => {
    ws.once("upgrade", () => {
      ws.pause();
      resolve();
    });
    ws.once("error", reject);
  });
  const closed = new Promise<number>((resolve) => ws.once("close", (code) => resolve(code)));
  return { ws, opened, closed };
}

const until = async (cond: () => boolean, ms = 3000) => {
  const end = Date.now() + ms;
  while (!cond()) {
    if (Date.now() > end) throw new Error("timed out");
    await new Promise((r) => setTimeout(r, 10));
  }
};

describe("API key rotation closes every agent socket", () => {
  it("WsHub.disconnectAgent closes replaying agent sockets too, not device sockets", () => {
    const hubWs = new WsHub({ emit: () => undefined } as unknown as EventLog);
    const fake = () => ({ close: vi.fn() }) as unknown as WebSocket & { close: ReturnType<typeof vi.fn> };
    const live = fake();
    const replaying = fake();
    const device = fake();
    hubWs.track(live, "agent");
    hubWs.track(replaying, "agent");
    hubWs.track(device, "device");
    hubWs.attachAgent(live);
    hubWs.disconnectAgent();
    expect(live.close).toHaveBeenCalledWith(CLOSE_UNAUTHORIZED, "API key rotated");
    expect(replaying.close).toHaveBeenCalledWith(CLOSE_UNAUTHORIZED, "API key rotated");
    expect(device.close).not.toHaveBeenCalled();
    hubWs.untrack(replaying);
    expect(hubWs.socketCount()).toBe(2);
  });

  it("closes a socket that is still replaying history when the key is rotated", async () => {
    await startHub();
    const a = await createTenant();
    const t = await bigLog(a.tid);
    const s = stalledSocket(a.tid, a.auth);
    await s.opened;
    await until(() => t.built.ctx.hub.socketCount() === 1);
    expect(t.built.ctx.hub.isAgentOnline()).toBe(false); // still replaying
    await app!.inject({ method: "POST", url: `/admin/v1/tenants/${a.tid}/api-key`, headers: ADMIN });
    s.ws.resume();
    expect(await s.closed).toBe(CLOSE_UNAUTHORIZED);
    expect(t.built.ctx.hub.isAgentOnline()).toBe(false);
  });

  it("checks the credential again before a replayed socket goes live", async () => {
    await startHub();
    const a = await createTenant();
    const t = await bigLog(a.tid);
    const s = stalledSocket(a.tid, a.auth);
    await s.opened;
    await until(() => t.built.ctx.hub.socketCount() === 1);
    // The key changes without the hub closing sockets (as if rotated in between).
    hub.registry.rotateKey(a.tid);
    t.record = hub.registry.get(a.tid)!;
    s.ws.resume();
    expect(await s.closed).toBe(CLOSE_UNAUTHORIZED);
    expect(t.built.ctx.hub.isAgentOnline()).toBe(false);
  });
});

describe("hub rate limits", () => {
  it("limits requests and WebSocket upgrades per tenant, with Retry-After", async () => {
    await startHub({ hubRatePerS: 1, hubRateBurst: 3 });
    const a = await createTenant();
    const b = await createTenant();
    for (let i = 0; i < 3; i++) expect((await fetch(`${url}/t/${a.tid}/v1/status`, { headers: a.auth })).status).toBe(200);
    const over = await fetch(`${url}/t/${a.tid}/v1/status`, { headers: a.auth });
    expect(over.status).toBe(429);
    expect(over.headers.get("retry-after")).toBe("1");
    expect(((await over.json()) as { error: { code: string } }).error.code).toBe("rate_limited");
    // The WebSocket upgrade is refused the same way.
    const ws = new WebSocket(`${url.replace("http", "ws")}/t/${a.tid}/v1/ws`, { headers: a.auth });
    const res = await new Promise<{ status?: number; retry?: string | string[] }>((resolve) =>
      ws.once("unexpected-response", (_req, r) => resolve({ status: r.statusCode, retry: r.headers["retry-after"] })),
    );
    expect(res).toEqual({ status: 429, retry: "1" });
    // Another tenant is unaffected.
    expect((await fetch(`${url}/t/${b.tid}/v1/status`, { headers: b.auth })).status).toBe(200);
    // Unknown tenants get no bucket.
    await fetch(`${url}/t/tnt_00000000000000000000000000/v1/status`);
    expect(hub.rate.size).toBe(2);
  });

  it("a phone may mark a full page of messages (200) as read at once", async () => {
    await startHub();
    const a = await createTenant();
    const statuses = await Promise.all(
      Array.from({ length: 200 }, async () => (await fetch(`${url}/t/${a.tid}/v1/messages/msg_x/read`, { method: "POST", headers: a.auth })).status),
    );
    expect(new Set(statuses)).toEqual(new Set([404]));
    expect((await fetch(`${url}/t/${a.tid}/v1/status`, { headers: a.auth })).status).toBe(200);
  });

  it("requests without a working credential don't spend what the tenant's agent and phones have", async () => {
    await startHub({ hubRatePerS: 0.01, hubRateBurst: 3 });
    const a = await createTenant();
    const b = await createTenant();
    const status = async (headers: Record<string, string>) => (await fetch(`${url}/t/${a.tid}/v1/status`, { headers })).status;
    const code = async () => {
      const t = await app!.inject({ method: "POST", url: `/admin/v1/tenants/${a.tid}/pairing-tokens`, headers: ADMIN });
      return (t.json() as { pairing_token: string }).pairing_token;
    };
    const pair = async (pairing_token: string, headers: Record<string, string> = {}) =>
      fetch(`${url}/t/${a.tid}/v1/pair`, {
        method: "POST",
        headers: { "content-type": "application/json", ...headers },
        body: JSON.stringify({ pairing_token, device_name: "Pixel", platform: "android" }),
      });
    const pick = async (r: Response) => ({ authorization: `Bearer ${((await r.json()) as { device_jwt: string }).device_jwt}` });
    // Pairing carries no credential: it takes from its client address's bucket.
    const gone = await pick(await pair(await code()));
    const phone = await pick(await pair(await code()));
    expect((await fetch(`${url}/t/${a.tid}/v1/device`, { method: "DELETE", headers: gone })).status).toBe(204);

    // A revoked phone, no credential, a made-up one and another tenant's key share what is left.
    expect(await status(gone)).toBe(401);
    for (const h of [gone, {}, { authorization: "Bearer nope" }, b.auth]) expect(await status(h as Record<string, string>)).toBe(429);
    // A new phone pairs from another address (what the proxy added, not what the client sent)...
    const token = await code();
    expect((await pair(token, { "x-forwarded-for": "198.51.100.7" })).status).toBe(201);
    for (let i = 0; i < 2; i++) expect(await status({ "x-forwarded-for": `203.0.113.${i}, 198.51.100.7` })).toBe(401);
    expect(await status({ "x-forwarded-for": "203.0.113.9, 198.51.100.7" })).toBe(429);
    // ...and the account still has its own.
    expect(await status(a.auth)).toBe(200);
    expect(await status(phone)).toBe(200);
    expect(await status(phone)).toBe(429);
  });

  it("TokenBuckets refills, bounds its keys and forgets full buckets", () => {
    const b = new TokenBuckets(2, 2, 3);
    expect(b.take("a", 0)).toBe(0);
    expect(b.take("a", 0)).toBe(0);
    expect(b.take("a", 0)).toBe(1);
    expect(b.wait("a", 0)).toBe(1);
    expect(b.take("a", 500)).toBe(0); // one token back after 0.5 s at 2/s
    for (const k of ["b", "c", "d"]) b.take(k, 500);
    expect(b.size).toBe(3); // "a" (least recently used) dropped
    b.prune(10_000);
    expect(b.size).toBe(0);
    expect(new TokenBuckets(0, 1).take("x")).toBe(0); // rate 0 = off
  });
});

describe("device last_seen_at", () => {
  it("is written at most once a minute per device", async () => {
    const b = await setup();
    const dev = await pairDevice(b);
    const seen = () => (b.ctx.db.prepare("SELECT last_seen_at FROM devices WHERE device_id = ?").get(dev.device_id) as { last_seen_at: number }).last_seen_at;
    const t0 = Date.now();
    const now = vi.spyOn(Date, "now").mockReturnValue(t0 + 1000);
    await b.app.inject({ method: "GET", url: "/v1/status", headers: dev.headers });
    const first = seen();
    now.mockReturnValue(t0 + 30_000);
    await b.app.inject({ method: "GET", url: "/v1/status", headers: dev.headers });
    expect(seen()).toBe(first);
    now.mockReturnValue(t0 + 1000 + 60_000);
    await b.app.inject({ method: "GET", url: "/v1/status", headers: dev.headers });
    expect(seen()).toBe(t0 + 1000 + 60_000);
    await b.app.close();
  });
});

describe("tenant defaults", () => {
  it("a tenant created without limits gets small finite ones; null lifts a limit explicitly", async () => {
    await startHub();
    const none = await app!.inject({ method: "POST", url: "/admin/v1/tenants", headers: ADMIN });
    expect(none.json().tenant.limits).toEqual(DEFAULT_TENANT_LIMITS);
    for (const v of Object.values(DEFAULT_TENANT_LIMITS)) expect(v).not.toBeNull();
    const some = await app!.inject({ method: "POST", url: "/admin/v1/tenants", headers: ADMIN, payload: { limits: { max_devices: null } } });
    expect(some.json().tenant.limits).toEqual({ ...DEFAULT_TENANT_LIMITS, max_devices: null });
  });
});

describe("pairing at the device limit", () => {
  it("checks the token before the limit, and doesn't consume it when the limit refuses", async () => {
    await startHub();
    const a = await createTenant({ max_devices: 1 });
    const token = async () =>
      (await app!.inject({ method: "POST", url: `/admin/v1/tenants/${a.tid}/pairing-tokens`, headers: ADMIN })).json().pairing_token as string;
    const pair = (pairing_token: string) =>
      fetch(`${url}/t/${a.tid}/v1/pair`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ pairing_token, device_name: "P", platform: "android" }),
      });
    const first = await pair(await token());
    expect(first.status).toBe(201);
    const { device_id } = (await first.json()) as { device_id: string };
    // Full: a bad token still gets 401, so nobody without a token learns the tenant is full.
    expect((await pair("pt_bogus")).status).toBe(401);
    const kept = await token();
    expect((await pair(kept)).status).toBe(402);
    // Unpair the first phone: the same token still works.
    await app!.inject({ method: "DELETE", url: `/admin/v1/tenants/${a.tid}/devices/${device_id}`, headers: ADMIN });
    expect((await pair(kept)).status).toBe(201);
    expect((await pair(kept)).status).toBe(401); // and only once
  });
});

describe("agent tokens", () => {
  it("keeps at most MAX_AGENT_TOKENS_PER_TENANT live tokens per tenant, dropping the oldest", async () => {
    await startHub();
    const a = await createTenant();
    const b = await createTenant();
    const other = hub.issueAgentToken(b.tid).agent_token;
    const tokens = Array.from({ length: MAX_AGENT_TOKENS_PER_TENANT + 10 }, () => hub.issueAgentToken(a.tid).agent_token);
    expect(hub.agentTokenCount(a.tid)).toBe(MAX_AGENT_TOKENS_PER_TENANT);
    expect(hub.agentTokenTenant(tokens[0]!)).toBeUndefined();
    expect(hub.agentTokenTenant(tokens[9]!)).toBeUndefined();
    expect(hub.agentTokenTenant(tokens[10]!)).toBe(a.tid);
    expect(hub.agentTokenTenant(tokens.at(-1)!)).toBe(a.tid);
    expect(hub.agentTokenTenant(other)).toBe(b.tid); // another tenant's tokens are untouched
    await app!.inject({ method: "POST", url: `/admin/v1/tenants/${a.tid}/api-key`, headers: ADMIN });
    expect(hub.agentTokenCount(a.tid)).toBe(0);
    expect(hub.agentTokenTenant(tokens.at(-1)!)).toBeUndefined();
    expect(hub.agentTokenCount(b.tid)).toBe(1);
  });

  it("drops expired tokens when the tenant mints another and on the sweep", async () => {
    await startHub();
    const a = await createTenant();
    const t0 = Date.now();
    hub.issueAgentToken(a.tid, 30);
    hub.issueAgentToken(a.tid, 3600);
    const now = vi.spyOn(Date, "now").mockReturnValue(t0 + 60_000);
    hub.issueAgentToken(a.tid, 30);
    expect(hub.agentTokenCount(a.tid)).toBe(2);
    now.mockReturnValue(t0 + 2 * 60 * 60_000);
    await hub.sweep(t0 + 2 * 60 * 60_000);
    expect(hub.agentTokenCount(a.tid)).toBe(0);
  });
});

describe("scoped MCP token", () => {
  it("reaches only the admin calls mcp-http makes", async () => {
    await startHub({}, MCP_TOKEN);
    const a = await createTenant();
    const inject = (method: string, path: string, payload?: object) =>
      app!.inject({ method: method as "GET", url: path, headers: MCP, ...(payload ? { payload } : {}) });

    expect((await inject("GET", `/admin/v1/tenants/${a.tid}`)).statusCode).toBe(200);
    const resolved = await inject("POST", "/admin/v1/resolve-key", { api_key: a.apiKey });
    expect(resolved.json().tenant_id).toBe(a.tid);
    expect((await inject("POST", `/admin/v1/tenants/${a.tid}/agent-tokens`, { ttl_s: 60 })).statusCode).toBe(201);

    const refused: Array<[string, string, object?]> = [
      ["POST", "/admin/v1/tenants", {}],
      ["PATCH", `/admin/v1/tenants/${a.tid}`, { disabled: true }],
      ["POST", `/admin/v1/tenants/${a.tid}/api-key`],
      ["POST", `/admin/v1/tenants/${a.tid}/pairing-tokens`, {}],
      ["GET", `/admin/v1/tenants/${a.tid}/devices`],
      ["DELETE", `/admin/v1/tenants/${a.tid}/devices/dev_x`],
      ["DELETE", `/admin/v1/tenants/${a.tid}`],
    ];
    for (const [method, path, body] of refused) {
      const r = await inject(method, path, body);
      expect(r.statusCode, `${method} ${path}`).toBe(401);
      expect(r.json().error.code).toBe("unauthorized");
    }
    // Nothing changed, and the admin token still does everything.
    const view = await app!.inject({ method: "GET", url: `/admin/v1/tenants/${a.tid}`, headers: ADMIN });
    expect(view.json().disabled).toBe(false);
    expect((await app!.inject({ method: "GET", url: `/admin/v1/tenants/${a.tid}/devices`, headers: ADMIN })).statusCode).toBe(200);
  });

  it("must be long and differ from the admin token", async () => {
    const opts = { adminToken: ADMIN_TOKEN, logger: false };
    await expect(buildHub(testConfig({ dataDir: ":memory:" }), { ...opts, mcpToken: "short" })).rejects.toThrow(/at least 32/);
    await expect(buildHub(testConfig({ dataDir: ":memory:" }), { ...opts, mcpToken: ADMIN_TOKEN })).rejects.toThrow(/differ/);
  });
});

describe("admin authentication failures", () => {
  it("are rate limited per source, also for the right token afterwards", async () => {
    await startHub();
    for (let i = 0; i < 10; i++) {
      const r = await app!.inject({ method: "GET", url: "/admin/v1/tenants/tnt_00000000000000000000000000", headers: { authorization: "Bearer nope" } });
      expect(r.statusCode).toBe(401);
    }
    const blocked = await app!.inject({ method: "POST", url: "/admin/v1/tenants", headers: ADMIN });
    expect(blocked.statusCode).toBe(429);
    expect(blocked.json().error.code).toBe("rate_limited");
    expect(Number(blocked.headers["retry-after"])).toBeGreaterThan(0);
  });

  it("authenticates before validating the body", async () => {
    await startHub();
    const r = await app!.inject({ method: "POST", url: "/admin/v1/tenants", headers: { authorization: "Bearer nope" }, payload: { bogus: 1 } });
    expect(r.statusCode).toBe(401);
  });
});

describe("retention", () => {
  it("is off unless AGENTRING_RETENTION_DAYS is a whole number of days", () => {
    expect(retentionDays(undefined)).toBeUndefined();
    expect(retentionDays("0")).toBeUndefined();
    expect(retentionDays("30")).toBe(30);
    expect(() => retentionDays("1.5")).toThrow();
    expect(() => retentionDays("-1")).toThrow();
  });

  it("deletes old messages, events and finished calls, but keeps this month's answered calls and the seq", async () => {
    const b = await setup();
    const { db } = b.ctx;
    const DAY = 86_400_000;
    const now = Date.UTC(2026, 11, 20, 12);
    const msg = (id: string, at: number) =>
      db.prepare("INSERT INTO messages (msg_id, sender, text, created_at) VALUES (?, 'agent', 'x', ?)").run(id, at);
    msg("msg_old", now - 40 * DAY);
    msg("msg_new", now - 2 * DAY);
    const ev = (id: string, ts: number) => db.prepare("INSERT INTO events (id, type, ts, body) VALUES (?, 'msg.new', ?, '{}')").run(id, ts);
    ev("evt_old", now - 40 * DAY);
    ev("evt_new", now - 2 * DAY);
    const call = (id: string, created: number, answered: number | null, ended: number, state = "ended") =>
      db
        .prepare(
          `INSERT INTO calls (call_id, direction, state, priority, agent_name, created_at, expires_at, answered_at, ended_at)
           VALUES (?, 'agent_to_user', ?, 'normal', 'A', ?, ?, ?, ?)`,
        )
        .run(id, state, created, created + 30_000, answered, ended);
    call("call_old", now - 40 * DAY, now - 40 * DAY, now - 40 * DAY + 60_000);
    // 10 days old with a 7-day retention, but answered this month: it counts against the plan.
    call("call_month", now - 10 * DAY, now - 10 * DAY, now - 10 * DAY + 60_000);
    db.prepare("INSERT INTO call_participants (call_id, device_id, state, updated_at) VALUES ('call_old', 'dev_x', 'left', 0)").run();
    const seqBefore = b.ctx.events.lastSeq();

    expect(pruneOld(db, 7, now)).toEqual({ events: 1, messages: 1, calls: 1 });
    const ids = (sql: string) => (db.prepare(sql).all() as Array<{ id: string }>).map((r) => r.id);
    expect(ids("SELECT msg_id AS id FROM messages")).toEqual(["msg_new"]);
    expect(ids("SELECT id FROM events")).toEqual(["evt_new"]);
    expect(ids("SELECT call_id AS id FROM calls")).toEqual(["call_month"]);
    expect(ids("SELECT call_id AS id FROM call_participants")).toEqual([]);

    // Even with every event gone, the seq does not go back.
    pruneOld(db, 1, now + 30 * DAY);
    expect(ids("SELECT id FROM events")).toEqual([]);
    expect(b.ctx.events.lastSeq()).toBe(seqBefore);
    const page = await b.app.inject({ method: "GET", url: "/v1/events?after_seq=0", headers: AGENT });
    expect(page.json()).toMatchObject({ events: [], last_seq: seqBefore });
    await b.app.close();
  });

  it("prunes when the relay starts", async () => {
    const d = mkdtempSync(join(tmpdir(), "agentring-ret-"));
    try {
      const first = await buildApp(testConfig({ dataDir: d }), { logger: false, pushProvider: new FakePush() });
      first.ctx.db.prepare("INSERT INTO messages (msg_id, sender, text, created_at) VALUES ('msg_old', 'agent', 'x', 1)").run();
      await first.app.close();
      const second = await buildApp(testConfig({ dataDir: d, retentionDays: 30 }), { logger: false, pushProvider: new FakePush() });
      expect((second.ctx.db.prepare("SELECT COUNT(*) AS n FROM messages").get() as { n: number }).n).toBe(0);
      await second.app.close();
    } finally {
      rmSync(d, { recursive: true, force: true });
    }
  });
});

describe("tenant priority", () => {
  it("is false by default, set only with the admin token, and returned in the tenant JSON", async () => {
    await startHub({}, MCP_TOKEN);
    const plain = await app!.inject({ method: "POST", url: "/admin/v1/tenants", headers: ADMIN });
    expect(plain.json().tenant.priority).toBe(false);
    const created = await app!.inject({ method: "POST", url: "/admin/v1/tenants", headers: ADMIN, payload: { priority: true } });
    expect(created.statusCode).toBe(201);
    const tid = created.json().tenant.tenant_id as string;
    expect(created.json().tenant.priority).toBe(true);

    const off = await app!.inject({ method: "PATCH", url: `/admin/v1/tenants/${tid}`, headers: ADMIN, payload: { priority: false } });
    expect(off.json().priority).toBe(false);
    expect((await app!.inject({ method: "PATCH", url: `/admin/v1/tenants/${tid}`, headers: ADMIN, payload: { priority: "yes" } })).statusCode).toBe(400);

    // The MCP token reads it but can't set it.
    expect((await app!.inject({ method: "PATCH", url: `/admin/v1/tenants/${tid}`, headers: MCP, payload: { priority: true } })).statusCode).toBe(401);
    expect((await app!.inject({ method: "POST", url: "/admin/v1/tenants", headers: MCP, payload: { priority: true } })).statusCode).toBe(401);
    const read = await app!.inject({ method: "GET", url: `/admin/v1/tenants/${tid}`, headers: MCP });
    expect(read.json().priority).toBe(false);

    // Kept across a restart.
    await app!.inject({ method: "PATCH", url: `/admin/v1/tenants/${tid}`, headers: ADMIN, payload: { priority: true } });
    await app!.close();
    ({ app, hub } = await buildHub(testConfig({ dataDir: dir! }), { adminToken: ADMIN_TOKEN, logger: false, pushProvider: new FakePush() }));
    expect((await app.inject({ method: "GET", url: `/admin/v1/tenants/${tid}`, headers: ADMIN })).json().priority).toBe(true);
  });

  it("migrates an existing registry: old tenants get priority false", async () => {
    const d = mkdtempSync(join(tmpdir(), "agentring-reg-"));
    try {
      const file = join(d, "hub.db");
      const old = new DatabaseSync(file);
      old.exec(`
        CREATE TABLE schema_version (version INTEGER NOT NULL);
        INSERT INTO schema_version (version) VALUES (1);
        CREATE TABLE tenants (
          tenant_id TEXT PRIMARY KEY, api_key_hash TEXT NOT NULL UNIQUE, agent_name TEXT NOT NULL,
          limits TEXT NOT NULL, disabled INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL
        );
        INSERT INTO tenants VALUES ('tnt_00000000000000000000000001', 'ab', 'A', '{}', 0, 1);
      `);
      old.close();
      const reg = new Registry(file);
      expect(reg.get("tnt_00000000000000000000000001")?.priority).toBe(false);
      reg.update("tnt_00000000000000000000000001", { priority: true });
      expect(reg.get("tnt_00000000000000000000000001")?.priority).toBe(true);
      reg.close();
    } finally {
      rmSync(d, { recursive: true, force: true });
    }
  });
});

describe("list pages", () => {
  /** Messages (and their events) of the largest size the API takes: every character needs an escape. */
  async function fill(b: Awaited<ReturnType<typeof setup>>, n: number, text = "\u0001".repeat(4000)) {
    for (let i = 0; i < n; i++) {
      const r = await b.app.inject({ method: "POST", url: "/v1/messages", headers: AGENT, payload: { text } });
      expect(r.statusCode).toBe(201);
    }
  }

  it("are cut at MAX_PAGE_BYTES, and has_more leads through everything", async () => {
    const b = await setup();
    app = b.app;
    await fill(b, 100);
    for (const [path, key, cursor] of [
      ["/v1/messages", "messages", "after"],
      ["/v1/events", "events", "after_seq"],
    ] as const) {
      let after = "";
      let seen = 0;
      let pages = 0;
      for (;;) {
        const r = await b.app.inject({ method: "GET", url: `${path}?limit=500${after}`, headers: AGENT });
        expect(r.statusCode).toBe(200);
        expect(r.payload.length).toBeLessThan(MAX_PAGE_BYTES + 1024);
        const page = r.json();
        seen += page[key].length;
        pages++;
        if (!page.has_more) break;
        after = `&${cursor}=${cursor === "after" ? page.messages.at(-1).msg_id : page.next_after_seq}`;
      }
      expect(seen).toBe(100);
      expect(pages).toBeGreaterThan(1);
    }
  });

  it("of 200 plain messages of full length still come whole (what the apps ask for)", async () => {
    const b = await setup();
    app = b.app;
    await fill(b, 200, "x".repeat(4000));
    const page = (await b.app.inject({ method: "GET", url: "/v1/messages?limit=200", headers: AGENT })).json();
    expect(page.messages).toHaveLength(200);
    expect(page.has_more).toBe(false);
  });

  it("always hold at least one item", () => {
    expect(fitPage([], 10)).toBe(0);
    expect(fitPage([50, 1], 10)).toBe(1);
    expect(fitPage([4, 6, 1], 10)).toBe(2);
  });

  it("don't add up once they are sent", async () => {
    const b = await setup();
    app = b.app;
    await b.app.listen({ host: "127.0.0.1", port: 0 });
    const port = (b.app.server.address() as AddressInfo).port;
    for (const path of ["/v1/messages", "/v1/events", "/v1/calls"]) {
      for (let i = 0; i < MAX_LISTS_IN_FLIGHT + 5; i++) {
        const r = await fetch(`http://127.0.0.1:${port}${path}`, { headers: AGENT });
        await r.arrayBuffer();
        expect(r.status).toBe(200);
      }
    }
  });

  it("are limited at once; a client that leaves without reading gives its place back", async () => {
    app = Fastify({ forceCloseConnections: true });
    // A response that is never finished, like one nobody reads.
    app.get("/stuck", { preHandler: maxInFlight(2) }, async (_req, reply) => {
      const body = new PassThrough();
      body.write("x");
      return reply.send(body);
    });
    await app.listen({ host: "127.0.0.1", port: 0 });
    const port = (app.server.address() as AddressInfo).port;
    const open = async () => {
      const abort = new AbortController();
      const r = await fetch(`http://127.0.0.1:${port}/stuck`, { signal: abort.signal });
      return { status: r.status, retryAfter: r.headers.get("retry-after"), leave: () => abort.abort() };
    };
    const [a, b] = [await open(), await open()];
    expect([a.status, b.status]).toEqual([200, 200]);
    const refused = await open();
    expect([refused.status, refused.retryAfter]).toEqual([429, "1"]);
    a.leave();
    await vi.waitFor(async () => {
      const again = await open();
      expect(again.status).toBe(200);
      again.leave();
    });
    b.leave();
  });
});

describe("request log", () => {
  it("cuts the URL a client chose, not a normal one", async () => {
    const lines: Array<{ msg: string; req?: { url: string; method: string } }> = [];
    const stream = { write: (l: string) => void lines.push(JSON.parse(l)) };
    const b = await buildApp(testConfig(), { logger: { stream, serializers: logSerializers }, pushProvider: new FakePush() });
    app = b.app;
    await app.inject({ method: "GET", url: "/v1/events?after_seq=12&limit=500", headers: AGENT });
    await app.inject({ method: "GET", url: `/${"a".repeat(15_000)}` });
    const urls = lines.filter((l) => l.msg === "incoming request").map((l) => l.req!.url);
    expect(urls[0]).toBe("/v1/events?after_seq=12&limit=500");
    expect(urls[1]).toHaveLength(MAX_LOGGED_URL);
  });
});
