import type { FastifyReply, FastifyRequest } from "fastify";
import { ApiError } from "./errors.js";

/**
 * Token buckets by key (a tenant id, a source address): each key may spend `burst` at
 * once and gets `ratePerS` back per second. Memory is bounded: at most `maxKeys` buckets,
 * the least recently used dropped first, and `prune()` forgets buckets that are full again.
 */
export class TokenBuckets {
  private readonly buckets = new Map<string, { tokens: number; at: number }>();

  constructor(
    private readonly ratePerS: number,
    private readonly burst: number,
    private readonly maxKeys = 100_000,
  ) {}

  get enabled(): boolean {
    return this.ratePerS > 0;
  }

  get size(): number {
    return this.buckets.size;
  }

  private refill(key: string, now: number): { tokens: number; at: number } {
    const b = this.buckets.get(key);
    if (!b) return { tokens: this.burst, at: now };
    return { tokens: Math.min(this.burst, b.tokens + ((now - b.at) / 1000) * this.ratePerS), at: now };
  }

  /** Seconds until `key` has a token again (0 = it has one now). Takes nothing. */
  wait(key: string, now = Date.now()): number {
    if (!this.enabled) return 0;
    const b = this.refill(key, now);
    return b.tokens >= 1 ? 0 : Math.ceil((1 - b.tokens) / this.ratePerS);
  }

  /** Takes a token: 0 when it had one, else the seconds to wait (and nothing is taken). */
  take(key: string, now = Date.now()): number {
    if (!this.enabled) return 0;
    const b = this.refill(key, now);
    if (b.tokens < 1) return Math.ceil((1 - b.tokens) / this.ratePerS);
    b.tokens -= 1;
    // Re-inserted last, so the Map stays ordered by last use.
    this.buckets.delete(key);
    this.buckets.set(key, b);
    if (this.buckets.size > this.maxKeys) this.buckets.delete(this.buckets.keys().next().value!);
    return 0;
  }

  /** Forgets buckets that have refilled completely (they behave like new ones). */
  prune(now = Date.now()): void {
    for (const [key] of this.buckets) if (this.refill(key, now).tokens >= this.burst) this.buckets.delete(key);
  }
}

/**
 * A preHandler that lets at most `max` requests through at once. Each counts until its
 * response has been sent or its connection is gone, so a client that asks for many large
 * pages and doesn't read them can't fill the memory.
 */
export function maxInFlight(max: number): (req: FastifyRequest, reply: FastifyReply) => Promise<void> {
  let n = 0;
  return async (_req, reply) => {
    // Already gone while it was authenticated: there will be no "close" to count it back.
    if (reply.raw.destroyed || reply.raw.closed) return;
    if (n >= max) {
      reply.header("retry-after", "1");
      throw new ApiError(429, "rate_limited", "Too many list requests at once; try again");
    }
    n++;
    reply.raw.once("close", () => n--);
  };
}

/** Largest list page, in bytes of JSON; a longer one is cut short and says there is more. */
export const MAX_PAGE_BYTES = 1024 * 1024;

/** How many of `sizes`, from the first, fit in a page: at least one, so a client always advances. */
export function fitPage(sizes: Iterable<number>, maxBytes = MAX_PAGE_BYTES): number {
  let n = 0;
  let total = 0;
  for (const size of sizes) {
    total += size;
    if (n > 0 && total > maxBytes) break;
    n++;
  }
  return n;
}
