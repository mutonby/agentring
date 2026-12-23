import type { FastifyInstance } from "fastify";
import { type Ctx, principal, requireAuth } from "../context.js";
import type { Schemas } from "../protocol.js";
import { callMsThisMonth, monthStart } from "../quota.js";
import { getVoice, offeredVoices, setVoice } from "../settings.js";
import { callFromRow, canSee } from "./calls.js";

export const VERSION = "0.2.0";

export function systemRoutes(app: FastifyInstance, ctx: Ctx): void {
  const auth = requireAuth(ctx, "agent", "device");
  const deviceAuth = requireAuth(ctx, "device");

  app.get("/healthz", async () => ({ ok: true }));

  app.get("/v1/status", { preHandler: auth }, async (req) => {
    const body: Schemas["Status"] = {
      relay_id: ctx.relayId,
      version: VERSION,
      agent_name: ctx.cfg.agentName,
      agent_online: ctx.hub.isAgentOnline(),
      push_provider: ctx.pushProviderName,
      active_call: (() => {
        const open = ctx.calls?.open();
        return open && canSee(open, principal(req)) ? callFromRow(open) : null;
      })(),
    };
    body.voice = getVoice(ctx.db);
    const voices = offeredVoices(ctx.cfg);
    if (voices) {
      body.voices = voices;
      if (ctx.cfg.voiceSampleUrl) body.voice_sample_url = ctx.cfg.voiceSampleUrl;
    }
    const limit = ctx.limits().call_seconds_per_month;
    if (limit !== null) {
      const now = Date.now();
      const next = new Date(monthStart(now));
      next.setUTCMonth(next.getUTCMonth() + 1);
      body.call_time = {
        used_s: Math.min(limit, Math.floor(callMsThisMonth(ctx.db, now) / 1000)),
        limit_s: limit,
        resets_at: next.getTime(),
      };
    }
    if (principal(req).kind === "agent") {
      const row = ctx.db.prepare("SELECT COUNT(*) AS n FROM devices WHERE revoked_at IS NULL").get() as { n: number };
      body.device_count = row.n;
    }
    return body;
  });

  app.patch<{ Body: Schemas["Settings"] }>(
    "/v1/settings",
    {
      preHandler: deviceAuth,
      schema: {
        body: {
          type: "object",
          additionalProperties: false,
          required: ["voice"],
          properties: { voice: { type: ["string", "null"], maxLength: 40 } },
        },
      },
    },
    async (req) => {
      setVoice(ctx.db, req.body.voice, offeredVoices(ctx.cfg));
      req.log.info({ voice: req.body.voice }, "voice changed");
      return { voice: getVoice(ctx.db) } satisfies Schemas["Settings"];
    },
  );

  app.get<{ Querystring: { after_seq?: number; limit?: number } }>(
    "/v1/events",
    {
      preHandler: [auth, ctx.listGate],
      schema: {
        querystring: {
          type: "object",
          properties: {
            after_seq: { type: "integer", minimum: 0, default: 0 },
            limit: { type: "integer", minimum: 1, maximum: 500, default: 100 },
          },
        },
      },
    },
    async (req) => {
      const page = ctx.events.list(req.query.after_seq ?? 0, req.query.limit ?? 100, principal(req));
      return { events: page.events, last_seq: page.lastSeq, has_more: page.hasMore, next_after_seq: page.nextAfterSeq };
    },
  );
}
