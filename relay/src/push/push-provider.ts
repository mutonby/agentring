/**
 * Transport-agnostic push interface. FCM is the only implementation in F1;
 * UnifiedPush can be added later without touching the dispatcher.
 */
export interface PushTarget {
  deviceId: string;
  token: string;
}

/** String map delivered to the app (FCM `data`). See `PushData` in the OpenAPI. */
export type PushPayload = Record<string, string>;

export interface PushOptions {
  ttlSeconds: number;
  highPriority: boolean;
  collapseKey?: string;
}

/** `id`: the push service's id for the message (APNs `apns-id`), to trace it with Apple or Google. */
export type PushResult = { ok: true; id?: string } | { ok: false; unregistered: boolean; error: string };

export interface PushProvider {
  readonly name: string;
  send(target: PushTarget, payload: PushPayload, opts: PushOptions): Promise<PushResult>;
  /** Optional warm-up (e.g. fetch credentials) so the first real push is fast. */
  prepare?(): Promise<void>;
}
