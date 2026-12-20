import type { Db } from "./db/database.js";
import { monthStart } from "./quota.js";

/** How often a relay (each loaded tenant, in hub mode) prunes old rows when retention is on. */
export const RETENTION_EVERY_MS = 60 * 60_000;
const DAY_MS = 86_400_000;

export interface Pruned {
  events: number;
  messages: number;
  calls: number;
}

/**
 * Deletes messages, events and finished calls older than `days` days
 * (`AGENTRING_RETENTION_DAYS`; off by default, docs/cloud.md).
 *
 * Calls answered this UTC month are kept whatever their age: they count against the
 * plan's call minutes, and deleting them would hand the time back. Today's messages are
 * always kept too (`days` is at least 1), for the same reason. The event log's `seq` keeps
 * growing after a prune (AUTOINCREMENT), so clients resuming with `after_seq` are fine.
 */
export function pruneOld(db: Db, days: number, now = Date.now()): Pruned {
  if (!Number.isInteger(days) || days < 1) throw new Error("retention must be a whole number of days, at least 1");
  const cutoff = now - days * DAY_MS;
  // An hour earlier than the events: a call's last events are stamped a moment after it ends.
  const callCutoff = Math.min(cutoff, monthStart(now)) - 60 * 60_000;
  db.exec("BEGIN");
  try {
    // Events first, in the same transaction as the calls they describe: a targeted call's
    // events must never outlive its row (without the row every phone could see them).
    const events = Number(db.prepare("DELETE FROM events WHERE ts < ?").run(cutoff).changes);
    const messages = Number(db.prepare("DELETE FROM messages WHERE created_at < ?").run(cutoff).changes);
    const old = `SELECT call_id FROM calls WHERE state NOT IN ('ringing','active') AND COALESCE(ended_at, created_at) < ?`;
    db.prepare(`DELETE FROM call_participants WHERE call_id IN (${old})`).run(callCutoff);
    const calls = Number(db.prepare(`DELETE FROM calls WHERE call_id IN (${old})`).run(callCutoff).changes);
    db.exec("COMMIT");
    return { events, messages, calls };
  } catch (err) {
    db.exec("ROLLBACK");
    throw err;
  }
}
