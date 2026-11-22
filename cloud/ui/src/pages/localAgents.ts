// Local agents — shared types + pure helpers for the dashboard's "On your Mac"
// section. A local agent is a Luna running in the Luna for Mac app on the
// user's own machine: no hosted machine, no web address, the same credits.
// Everything here is free of React and of the clock (callers pass `now`), so
// the rules can be checked on their own.

export interface LocalAgentToken {
  token_id: string;
  label: string | null;
  created_at: string | null;
  last_used_at: string | null;
  expires_at: string | null;
}

export interface LocalAgent {
  id: string;
  name: string;
  slug: string;
  status: string; // "linked" | "unlinked"
  device: {
    label: string | null;
    platform: string | null;
    os_version: string | null;
    app_version: string | null;
    arch: string | null;
  };
  created_at: string | null;
  linked_at: string | null;
  last_used_at: string | null;
  tokens: LocalAgentToken[]; // live sign-ins only; never a token value
  limits: { daily_limit_credits: number | null; monthly_limit_credits: number | null };
  usage: { today_credits: number; month_credits: number };
}

/** GET /api/local-agents. `enabled` is the service-wide switch, `limit` the
 * most Macs this account may hold (disconnected ones count). */
export interface LocalAgentList {
  enabled: boolean;
  limit: number;
  agents: LocalAgent[];
}

export type LocalAgentState = 'connected' | 'idle' | 'disconnected';

/** A Mac counts as connected while it made a request in the last 10 minutes. */
export const CONNECTED_WINDOW_MS = 10 * 60 * 1000;

/** Longest name the rename endpoint takes. */
export const LOCAL_NAME_MAX = 64;

const parseTime = (iso: string | null | undefined): number | null => {
  if (!iso) return null;
  const t = new Date(iso).getTime();
  return Number.isNaN(t) ? null : t;
};

/** Disconnected = the service unlinked it (from here or from the Mac).
 * Connected = last used within CONNECTED_WINDOW_MS of `now`. Idle = the rest,
 * a Mac that never made a request included. */
export function localAgentState(
  agent: Pick<LocalAgent, 'status' | 'last_used_at'>,
  now: number,
): LocalAgentState {
  if (agent.status === 'unlinked') return 'disconnected';
  const used = parseTime(agent.last_used_at);
  if (used !== null && now - used <= CONNECTED_WINDOW_MS) return 'connected';
  return 'idle';
}

/** Label + dot per state. The dot colors are the hosted cards' own: green as
 * "running", grey as "stopped"; a disconnected Mac gets a hollow grey dot. */
export const LOCAL_STATE: Record<LocalAgentState, { label: string; dot: string; hollow: boolean }> = {
  connected: { label: 'Connected', dot: '#22c55e', hollow: false },
  idle: { label: 'Idle', dot: '#94a3b8', hollow: false },
  disconnected: { label: 'Disconnected', dot: '#94a3b8', hollow: true },
};

/** The section is hidden when the account has no Mac and cannot link one:
 * the feature is off, or this account's limit is 0. An account that has a
 * Mac always sees it. A failed request shows the section (with the error) so
 * a problem is never silent. */
export function showLocalSection(list: LocalAgentList | null, failed: boolean): boolean {
  if (failed) return true;
  if (!list) return false;
  if (list.agents.length > 0) return true;
  return list.enabled && list.limit > 0;
}

/** "Last used 5m ago", in the dashboard's own short form, measured from `now`. */
export function lastUsed(agent: Pick<LocalAgent, 'last_used_at'>, now: number): string {
  const used = parseTime(agent.last_used_at);
  if (used === null) return 'Not used yet';
  const mins = Math.floor((now - used) / 60000);
  if (mins < 1) return 'Last used just now';
  if (mins < 60) return `Last used ${mins}m ago`;
  const hrs = Math.floor(mins / 60);
  if (hrs < 24) return `Last used ${hrs}h ago`;
  return `Last used ${Math.floor(hrs / 24)}d ago`;
}

/** Today's credits against the daily limit, worded like the Spend card. */
export function creditsToday(agent: Pick<LocalAgent, 'usage' | 'limits'>): {
  used: string;
  limit: string;
  reached: boolean;
} {
  const used = agent.usage.today_credits;
  const cap = agent.limits.daily_limit_credits;
  return {
    used: `${used.toLocaleString()} cr`,
    limit: cap != null ? `of ${cap.toLocaleString()} cr limit` : 'no limit',
    reached: cap != null && used >= cap,
  };
}

/** When this Mac's sign-in runs out: the latest expiry over its live
 * sign-ins (there are two for a few minutes after a refresh).
 * - `none`: a disconnected Mac, or a sign-in without an expiry — nothing to show.
 * - `expired`: still linked but no live sign-in is left.
 * - `expires`: the ISO time it runs out. */
export function signInExpiry(
  agent: Pick<LocalAgent, 'status' | 'tokens'>,
): { kind: 'none' } | { kind: 'expired' } | { kind: 'expires'; at: string } {
  if (agent.status === 'unlinked') return { kind: 'none' };
  if (agent.tokens.length === 0) return { kind: 'expired' };
  let latest: { at: string; t: number } | null = null;
  for (const token of agent.tokens) {
    const t = parseTime(token.expires_at);
    if (t === null || !token.expires_at) return { kind: 'none' };
    if (!latest || t > latest.t) latest = { at: token.expires_at, t };
  }
  return latest ? { kind: 'expires', at: latest.at } : { kind: 'none' };
}

/** The message of a refused action. The local-agent routes answer
 * {detail: {code, message}}, the older routes {detail: "text"}; anything else
 * (a validation list, no body, a server error) falls back to `fallback`. */
export async function localActionError(res: Response, fallback: string): Promise<string> {
  if (res.status >= 500) return fallback;
  const body = await res.json().catch(() => null);
  const detail = body?.detail;
  if (typeof detail === 'string' && detail) return detail;
  if (detail && typeof detail.message === 'string' && detail.message) return detail.message;
  return fallback;
}
