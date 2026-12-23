import { randomBytes } from "node:crypto";
import { chmodSync, existsSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import websocket from "@fastify/websocket";
import Fastify, { type FastifyInstance, type FastifyRequest, type FastifyServerOptions } from "fastify";
import { Auth, sha256 } from "./auth.js";
import { type Config, dbPath, trustedHops } from "./config.js";
import type { Ctx } from "./context.js";
import { type Db, metaOrInit, openDatabase } from "./db/database.js";
import { ApiError } from "./errors.js";
import { EventLog } from "./events.js";
import { newId, randomToken } from "./ids.js";
import { LiveKitServer, type LiveKitService } from "./livekit.js";
import type { PushConfig } from "./protocol.js";
import { type Limits, UNLIMITED } from "./quota.js";
import { maxInFlight } from "./rate-limit.js";
import { PushDispatcher } from "./push/dispatcher.js";
import { pruneOld, RETENTION_EVERY_MS } from "./retention.js";
import { ApnsProvider, type ApnsSender } from "./push/apns.js";
import { FcmProvider } from "./push/fcm.js";
import type { PushProvider } from "./push/push-provider.js";
import { Calls, callRoutes, targetsOf } from "./routes/calls.js";
import { messageRoutes } from "./routes/messages.js";
import { pairingRoutes } from "./routes/pairing.js";
import { systemRoutes } from "./routes/system.js";
import { WsHub, wsRoutes } from "./routes/ws.js";

/** Longest URL and Host written to the log: a client picks both, and must not pick the log's size. */
export const MAX_LOGGED_URL = 512;

/** Fastify's own fields for a request, with the client-chosen ones cut. */
export const logSerializers = {
  req: (req: FastifyRequest) => ({
    method: req.method,
    url: req.url.slice(0, MAX_LOGGED_URL),
    host: req.host?.slice(0, MAX_LOGGED_URL),
    remoteAddress: req.ip,
    remotePort: req.socket?.remotePort,
  }),
};

/** List pages (messages, events, calls) being built or sent at once, per relay or tenant. */
export const MAX_LISTS_IN_FLIGHT = 32;

export interface BuildOptions {
  logger?: FastifyServerOptions["logger"];
  /** Inject a push provider (tests). Defaults to FCM when configured. */
  pushProvider?: PushProvider;
  /** APNs for iPhones; the hub shares one across tenants. */
  apnsSender?: ApnsSender;
  /** Inject LiveKit (tests). Defaults to the configured server, if any. */
  livekit?: LiveKitService;
  /** A pino-compatible logger to use instead of creating one (hub mode: a child per tenant). */
  loggerInstance?: FastifyServerOptions["loggerInstance"];
  /** Set by the hub: this relay is one tenant of a multi-tenant relay (docs/cloud.md). */
  tenant?: TenantOptions;
}

export interface TenantOptions {
  /** SHA-256 of the tenant's current API key (the hub stores only the hash; keys rotate). */
  apiKeyHash: () => Buffer;
  limits: () => Limits;
  /** Whether a short-lived agent token (by its SHA-256) is currently valid for this tenant. */
  agentToken?: (hash: Buffer) => number | undefined;
  /** LiveKit room name prefix, "{tenant_id}.". */
  roomPrefix: string;
}

export interface BuiltApp {
  app: FastifyInstance;
  ctx: Ctx;
  /** Empty in hub mode (the hub holds the key). */
  apiKey: string;
  /** True when the API key was generated on this start (print it once). */
  apiKeyGenerated: boolean;
}

/**
 * The API key comes from AGENTRING_API_KEY or is generated on first start and
 * persisted in the database's meta table and in DATA_DIR/api_key (mode 0600), so
 * the operator can read it once. Requests are checked against its hash.
 */
function resolveApiKey(cfg: Config, db: Db): { apiKey: string; generated: boolean } {
  if (cfg.apiKey) {
    if (!cfg.apiKey.startsWith("ak_")) throw new Error("AGENTRING_API_KEY must start with ak_");
    return { apiKey: cfg.apiKey, generated: false };
  }
  let generated = false;
  const apiKey = metaOrInit(db, "api_key", () => {
    generated = true;
    return randomToken("ak");
  });
  if (cfg.dataDir !== ":memory:") {
    const file = join(cfg.dataDir, "api_key");
    if (!existsSync(file)) {
      writeFileSync(file, apiKey + "\n", { mode: 0o600 });
      chmodSync(file, 0o600);
    }
  }
  return { apiKey, generated };
}

export async function buildApp(cfg: Config, opts: BuildOptions = {}): Promise<BuiltApp> {
  const db = openDatabase(dbPath(cfg));
  const relayId = metaOrInit(db, "relay_id", () => newId("rly"));
  const jwtSecret = metaOrInit(db, "jwt_secret", () => randomBytes(32).toString("base64url"));
  let apiKey = "";
  let generated = false;
  let apiKeyHash: () => Buffer;
  if (opts.tenant) {
    apiKeyHash = opts.tenant.apiKeyHash;
  } else {
    ({ apiKey, generated } = resolveApiKey(cfg, db));
    const hash = sha256(apiKey);
    apiKeyHash = () => hash;
  }

  const app = Fastify({
    ...(opts.loggerInstance ? { loggerInstance: opts.loggerInstance } : { logger: opts.logger ?? { serializers: logSerializers } }),
    // A hop count, not `true`: the left of X-Forwarded-For is whatever the client sent.
    trustProxy: trustedHops(cfg),
    bodyLimit: 64 * 1024,
  });
  await app.register(websocket, { options: { maxPayload: 64 * 1024 } });
  // Messages and credentials: an HTTP client (the iPhone's URL cache) must not keep them on disk.
  app.addHook("onRequest", async (_req, reply) => {
    reply.header("cache-control", "no-store");
  });

  const provider: PushProvider | undefined =
    opts.pushProvider ?? (cfg.fcm ? new FcmProvider(cfg.fcm.serviceAccountFile, cfg.fcm.apiBase) : undefined);
  const pushConfig: PushConfig = cfg.fcm ? { provider: "fcm", fcm: cfg.fcm.client } : null;
  const apns: ApnsSender | undefined = opts.apnsSender ?? (cfg.apns ? new ApnsProvider(cfg.apns) : undefined);
  const apnsPushConfig: PushConfig = apns ? { provider: "apns", apns: { topic: apns.topic } } : null;
  if (!provider && !opts.tenant) app.log.warn("Push is not configured: the phone will only get events while the app is open");

  const events = new EventLog(db);
  const ctx: Ctx = {
    cfg,
    log: app.log,
    db,
    auth: new Auth(db, apiKeyHash, jwtSecret, relayId, opts.tenant?.agentToken),
    events,
    relayId,
    pushConfig,
    apnsPushConfig,
    pushProviderName: provider?.name ?? "none",
    hub: new WsHub(events),
    livekit: opts.livekit ?? (cfg.livekit ? new LiveKitServer(cfg.livekit) : undefined),
    limits: opts.tenant?.limits ?? (() => UNLIMITED),
    roomPrefix: opts.tenant?.roomPrefix ?? "",
    hosted: opts.tenant !== undefined,
    listGate: maxInFlight(MAX_LISTS_IN_FLIGHT),
  };
  if (!ctx.livekit && !opts.tenant) app.log.warn("LiveKit is not configured: calls are disabled");
  const calls = new Calls(ctx);
  ctx.calls = calls;
  events.setVisibility((e, p) => calls.eventVisibleTo(e, p));

  const dispatcher = new PushDispatcher(
    db,
    provider,
    relayId,
    app.log,
    (id) => {
      const c = calls.get(id);
      return c && { direction: c.direction, device_ids: targetsOf(c) };
    },
    apns,
    cfg.agentName,
  );
  events.onEvent((e) => dispatcher.handle(e));

  app.setErrorHandler((err, req, reply) => {
    if (err instanceof ApiError) {
      return reply.code(err.statusCode).send({ error: { code: err.code, message: err.message } });
    }
    const e = err as { validation?: unknown; statusCode?: number; message: string };
    if (e.validation || e.statusCode === 400) {
      return reply.code(400).send({ error: { code: "invalid_request", message: e.message } });
    }
    if (e.statusCode && e.statusCode < 500) {
      return reply.code(e.statusCode).send({ error: { code: "invalid_request", message: e.message } });
    }
    req.log.error({ err }, "unhandled error");
    return reply.code(500).send({ error: { code: "internal", message: "Internal error" } });
  });
  app.setNotFoundHandler((req, reply) =>
    reply.code(404).send({ error: { code: "not_found", message: `${req.method} ${req.url} not found` } }),
  );

  systemRoutes(app, ctx);
  pairingRoutes(app, ctx);
  messageRoutes(app, ctx);
  callRoutes(app, ctx, calls);
  calls.resume();
  // Fetch the FCM access token now so the first call's push doesn't wait for it.
  void provider?.prepare?.().catch((err: unknown) => app.log.warn({ err }, "push provider warm-up failed"));
  wsRoutes(app, ctx);

  // Optional retention (off by default): now, then every hour while this relay or tenant is loaded.
  let retention: NodeJS.Timeout | undefined;
  if (cfg.retentionDays) {
    const days = cfg.retentionDays;
    const prune = () => {
      try {
        const n = pruneOld(db, days);
        if (n.events || n.messages || n.calls) app.log.info({ ...n, days }, "old messages, events and calls deleted");
      } catch (err) {
        app.log.warn({ err }, "retention prune failed");
      }
    };
    prune();
    retention = setInterval(prune, RETENTION_EVERY_MS);
    retention.unref();
  }

  app.addHook("onClose", async () => {
    clearInterval(retention);
    calls.stop();
    ctx.hub.closeAll();
    db.close();
  });

  return { app, ctx, apiKey, apiKeyGenerated: generated };
}
