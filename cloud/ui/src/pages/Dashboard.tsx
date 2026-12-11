import { useEffect, useRef, useState, useCallback } from 'react';
import { Link } from 'react-router-dom';
import StatusBreakdown from './billing/StatusBreakdown';
import AppHeader from '../components/AppHeader';
import { LocalAgentCard } from '../components/LocalAgentCard';
import { LocalLunaList } from '../components/LocalLunaList';
import { CREDIT_COLORS } from './billing/api';
import type { BillingSummary, Grant } from './billing/api';
import { localActionError, showLocalSection } from './localAgents';
import type { LocalAgent, LocalAgentList } from './localAgents';
import {
  Bot, Laptop, Loader2, Plus, ExternalLink,
  RotateCcw, Square, Play, AlertTriangle, ChevronDown,
  Settings, ArrowUpCircle, ChevronRight, CheckCircle2, Sparkles, CreditCard,
} from 'lucide-react';

interface UserInfo {
  user: { id: string; email: string; name: string | null; avatar_url: string | null; is_admin?: boolean };
  account: { id: string; slug: string; name: string; plan: string } | null;
}

interface MacDownload {
  version: string | null;
  build: string | null;
  size: number | null;
  url: string;
}

interface AgentInfo {
  id: string;
  name: string;
  slug: string;
  color: string;
  status: string;
  runtime_kind: string | null;
  internal_url: string | null;
  image_version: string | null;
  latest_version: string | null;
  upgrade_available: boolean;
  error_message: string | null;
  error_at: string | null;
  created_at: string;
  last_active_at: string | null;
}

interface AgentIdentity {
  name: string | null;
  emoji: string | null;
  avatar_url: string | null;
}

interface AgentSpark {
  total: number;
  trend: { day: string; credits: number }[];
}

interface PluginStatus {
  name: string;
  installed_version?: string | null;
  status: string;
  upgrade_to?: string | null;
  reason?: string | null;
}

interface UpgradeCheck {
  upgradable: boolean;
  reason?: string;
  current_version?: string | null;
  target_version?: string;
  release_notes?: string | null;
  compat?: 'ok' | 'unavailable';
  verdict?: string;
  summary?: Record<string, number>;
  plugins?: PluginStatus[];
}

const STATUS_DOT: Record<string, string> = {
  running: '#22c55e',
  provisioning: '#facc15',
  pending: '#94a3b8',
  stopped: '#94a3b8',
  error: '#ef4444',
};

function timeAgo(iso: string): string {
  const diff = Date.now() - new Date(iso).getTime();
  const mins = Math.floor(diff / 60000);
  if (mins < 1) return 'just now';
  if (mins < 60) return `${mins}m ago`;
  const hrs = Math.floor(mins / 60);
  if (hrs < 24) return `${hrs}h ago`;
  const days = Math.floor(hrs / 24);
  return `${days}d ago`;
}

// The account's Macs for the "On your Mac" section. null = the request failed;
// the section then says so instead of hiding.
function fetchLocalAgents(): Promise<LocalAgentList | null> {
  return fetch('/api/local-agents').then(r => (r.ok ? r.json() : null)).catch(() => null);
}

export default function Dashboard() {
  const [data, setData] = useState<UserInfo | null>(null);
  const [agents, setAgents] = useState<AgentInfo[]>([]);
  const [billing, setBilling] = useState<BillingSummary | null>(null);
  const [grants, setGrants] = useState<Grant[] | null>(null);
  const [macDownload, setMacDownload] = useState<MacDownload | null>(null);
  const [sparklines, setSparklines] = useState<Record<string, AgentSpark>>({});
  const [loading, setLoading] = useState(true);
  const [creating, setCreating] = useState(false);
  const [showCreate, setShowCreate] = useState(false);
  const [newName, setNewName] = useState('My Luna');
  const [createError, setCreateError] = useState<string | null>(null);
  const [actionLoading, setActionLoading] = useState<string | null>(null);
  // Lunas on the user's Macs (GET /api/local-agents — /api/agents leaves them
  // out). localNow is when the list arrived: Connected/Idle is measured from it.
  const [localList, setLocalList] = useState<LocalAgentList | null>(null);
  const [localFailed, setLocalFailed] = useState(false);
  const [localNow, setLocalNow] = useState(0);
  const [localRetrying, setLocalRetrying] = useState(false);

  const applyLocal = useCallback((list: LocalAgentList | null) => {
    setLocalFailed(list === null);
    if (list) {
      setLocalList(list);
      setLocalNow(Date.now());
    }
  }, []);

  const fetchData = useCallback(async () => {
    try {
      const [me, ag, local] = await Promise.all([
        fetch('/api/auth/me').then(r => r.ok ? r.json() : Promise.reject()),
        fetch('/api/agents').then(r => r.ok ? r.json() : []),
        fetchLocalAgents(),
      ]);
      setData(me);
      setAgents(ag);
      applyLocal(local);
      // Best-effort — the credits bar just doesn't render if billing is off.
      fetch('/api/billing/summary').then(r => r.ok ? r.json() : null).then(setBilling).catch(() => {});
      fetch('/api/billing/grants').then(r => r.ok ? r.json() : null).then(setGrants).catch(() => {});
      // Luna for Mac download (plan 084) — shown only here, after sign-in.
      fetch('/api/downloads/mac').then(r => r.ok ? r.json() : null).then(setMacDownload).catch(() => {});
      // Per-Luna 7-day spend for the card sparklines — one batched request.
      fetch('/api/billing/usage/sparklines?range=7d')
        .then(r => r.ok ? r.json() : null)
        .then(d => { if (d?.agents) setSparklines(d.agents); })
        .catch(() => {});
    } catch {
      window.location.href = '/';
    } finally {
      setLoading(false);
    }
  }, [applyLocal]);

  useEffect(() => { fetchData(); }, [fetchData]);

  // The agent's self-chosen identity (name it gave itself, emoji/avatar) lives
  // on the machine — fetch it through the /a/{slug}/ proxy for running agents.
  const [identities, setIdentities] = useState<Record<string, AgentIdentity>>({});
  // Track *attempted* fetches, not resolved ones: a failed fetch (agent
  // unreachable) must not be retried on every agents/identities change —
  // that fan-out used to hammer dead agents with 35 s requests.
  const identityAttempted = useRef<Set<string>>(new Set());
  useEffect(() => {
    agents
      .filter(a => a.status === 'running' && a.slug && !identityAttempted.current.has(a.id))
      .forEach(a => {
        identityAttempted.current.add(a.id);
        fetch(`/a/${a.slug}/api/p/plugin-identity/`)
          .then(r => r.ok ? r.json() : null)
          .then(idn => {
            if (idn) setIdentities(prev => ({ ...prev, [a.id]: { name: idn.name || null, emoji: idn.emoji || null, avatar_url: idn.avatar_url || null } }));
          })
          .catch(() => { /* best-effort — card falls back to the machine name */ });
      });
  }, [agents]);

  // Poll for provisioning agents
  useEffect(() => {
    const hasProvisioning = agents.some(a => a.status === 'provisioning');
    if (!hasProvisioning) return;
    const interval = setInterval(() => {
      fetch('/api/agents').then(r => r.ok ? r.json() : []).then(setAgents);
    }, 3000);
    return () => clearInterval(interval);
  }, [agents]);

  const handleCreate = async () => {
    setCreating(true);
    setCreateError(null);
    try {
      const res = await fetch('/api/agents', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name: newName.trim() || 'My Luna' }),
      });
      if (res.ok) {
        const agent = await res.json();
        setAgents(prev => [...prev, agent]);
        setShowCreate(false);
        setNewName('My Luna');
      } else {
        // detail is either a string or {code, message} (e.g. 402 billing blocks)
        const err = await res.json().catch(() => null);
        const detail = err?.detail;
        setCreateError(
          (typeof detail === 'string' ? detail : detail?.message)
          || 'Could not create the agent. Please try again.'
        );
      }
    } catch {
      setCreateError('Could not create the agent. Please try again.');
    } finally {
      setCreating(false);
    }
  };

  const handleAction = async (agentId: string, action: 'start' | 'stop' | 'retry') => {
    setActionLoading(agentId);
    try {
      const res = await fetch(`/api/agents/${agentId}/${action}`, { method: 'POST' });
      if (res.ok) {
        const updated = await res.json();
        setAgents(prev => prev.map(a => a.id === agentId ? updated : a));
      }
    } finally {
      setActionLoading(null);
    }
  };

  // Upgrade with an explicit mode (used by the upgrade tray). Returns an error
  // string on failure so the tray can surface it inline.
  const handleUpgrade = async (
    agentId: string,
    mode: 'upgrade_only' | 'update_plugins_then_upgrade',
  ): Promise<string | null> => {
    const res = await fetch(`/api/agents/${agentId}/upgrade`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ mode }),
    });
    if (res.ok) {
      const updated = await res.json();
      setAgents(prev => prev.map(a => a.id === agentId ? updated : a));
      return null;
    }
    const err = await res.json().catch(() => ({ detail: res.statusText }));
    return err.detail || res.statusText || 'Upgrade failed';
  };

  const retryLocal = async () => {
    setLocalRetrying(true);
    applyLocal(await fetchLocalAgents());
    setLocalRetrying(false);
  };

  // Mac actions return an error string on failure so the card can show it
  // inline — same convention as handleUpgrade.
  const localAction = async (
    url: string,
    init: RequestInit,
    fallback: string,
    apply: (agents: LocalAgent[], body: unknown) => LocalAgent[],
  ): Promise<string | null> => {
    try {
      const res = await fetch(url, init);
      if (!res.ok) return await localActionError(res, fallback);
      const body: unknown = await res.json().catch(() => null);
      setLocalList(prev => prev && { ...prev, agents: apply(prev.agents, body) });
      return null;
    } catch {
      return fallback;
    }
  };

  const handleLocalRename = (id: string, name: string) => localAction(
    `/api/local-agents/${id}`,
    { method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ name }) },
    'Could not rename this Mac. Names are 1 to 64 characters.',
    // The answer is the whole renamed agent.
    (list, body) => list.map(a => (a.id === id ? (body as LocalAgent) ?? a : a)),
  );

  const handleLocalDisconnect = (id: string) => localAction(
    `/api/local-agents/${id}/revoke`,
    { method: 'POST' },
    'Could not disconnect this Mac. Please try again.',
    // Every sign-in of that Mac is revoked by now.
    list => list.map(a => (a.id === id ? { ...a, status: 'unlinked', tokens: [] } : a)),
  );

  const handleLocalRemove = (id: string) => localAction(
    `/api/agents/${id}`,
    { method: 'DELETE' },
    'Could not remove this Mac. Please try again.',
    list => list.filter(a => a.id !== id),
  );

  if (loading) {
    return (
      <div className="min-h-screen flex items-center justify-center" style={{ background: 'var(--ink)' }}>
        <Loader2 className="animate-spin" size={32} style={{ color: 'var(--moon)' }} />
      </div>
    );
  }

  if (!data) return null;
  const { user } = data;

  return (
    <div className="min-h-screen" style={{ background: 'var(--ink)' }}>
      <AppHeader user={user} />

      <main className="max-w-4xl mx-auto px-6 py-10">
        {billing && <CreditsBar billing={billing} grants={grants} />}

        {macDownload && (
          <a
            href={macDownload.url}
            className="flex items-center justify-between gap-3 rounded-xl px-4 py-3 mb-8 border text-sm transition-colors hover:opacity-90"
            style={{ background: 'var(--surface)', borderColor: 'var(--ink-lighter)', color: 'var(--text)' }}
            data-testid="mac-download"
          >
            <span className="flex items-center gap-2">
              <Laptop size={16} style={{ color: 'var(--moon)' }} />
              Download Luna for Mac{macDownload.version ? ` (${macDownload.version})` : ''}
            </span>
            <span className="text-xs tabular-nums" style={{ color: 'var(--text-dim)' }}>
              {macDownload.build ? `build ${macDownload.build}` : ''}
              {macDownload.size ? ` · ${Math.round(macDownload.size / 1048576)} MB` : ''}
            </span>
          </a>
        )}

        {/* Title bar */}
        <div className="flex items-center justify-between mb-8">
          <h2 className="text-2xl font-bold" style={{ color: 'var(--text)' }}>My Agents</h2>
          <button
            onClick={() => setShowCreate(true)}
            className="flex items-center gap-2 px-5 py-2.5 rounded-xl text-sm font-semibold transition-all hover:scale-105"
            style={{ background: 'var(--moon)', color: 'var(--ink)' }}
          >
            <Plus size={18} />
            New Agent
          </button>
        </div>

        {/* Create dialog */}
        {showCreate && (
          <div
            className="rounded-2xl p-6 border mb-6"
            style={{ background: 'var(--surface)', borderColor: 'var(--moon)', boxShadow: '0 0 30px rgba(250, 204, 21, 0.08)' }}
          >
            <h3 className="text-lg font-semibold mb-4" style={{ color: 'var(--text)' }}>Create a new agent</h3>
            <div className="flex gap-3">
              <input
                type="text"
                value={newName}
                onChange={e => setNewName(e.target.value)}
                placeholder="Agent name"
                className="flex-1 px-4 py-2.5 rounded-xl text-sm outline-none"
                style={{ background: 'var(--ink)', color: 'var(--text)', border: '1px solid var(--ink-lighter)' }}
                onKeyDown={e => e.key === 'Enter' && handleCreate()}
                autoFocus
              />
              <button
                onClick={handleCreate}
                disabled={creating}
                className="flex items-center gap-2 px-6 py-2.5 rounded-xl text-sm font-semibold transition-all hover:scale-105 disabled:opacity-50"
                style={{ background: 'var(--moon)', color: 'var(--ink)' }}
              >
                {creating ? <Loader2 className="animate-spin" size={16} /> : <Plus size={16} />}
                Create
              </button>
              <button
                onClick={() => { setShowCreate(false); setNewName('My Luna'); setCreateError(null); }}
                className="px-4 py-2.5 rounded-xl text-sm transition-colors hover:opacity-80"
                style={{ color: 'var(--text-dim)' }}
              >
                Cancel
              </button>
            </div>
            {createError && (
              <p className="mt-3 text-sm" style={{ color: 'var(--error, #f87171)' }}>
                {createError}
              </p>
            )}
          </div>
        )}

        {/* Empty state */}
        {agents.length === 0 && !showCreate && (
          <div
            className="rounded-2xl p-12 border text-center"
            style={{ background: 'var(--surface)', borderColor: 'var(--ink-lighter)' }}
          >
            <Bot size={56} className="mx-auto mb-4" style={{ color: 'var(--moon)', opacity: 0.5 }} />
            <h3 className="text-xl font-semibold mb-2" style={{ color: 'var(--text)' }}>No agents yet</h3>
            <p className="text-sm mb-6" style={{ color: 'var(--text-dim)' }}>
              Create your first Luna agent to get started. Each agent runs in its own isolated environment.
            </p>
            <button
              onClick={() => setShowCreate(true)}
              className="inline-flex items-center gap-2 px-8 py-3 rounded-xl text-sm font-semibold transition-all hover:scale-105"
              style={{ background: 'var(--moon)', color: 'var(--ink)' }}
            >
              <Plus size={18} />
              Create Agent
            </button>
          </div>
        )}

        {/* Agent list */}
        {agents.length > 0 && (
          <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
            {agents.map(agent => (
              <AgentCard
                key={agent.id}
                agent={agent}
                identity={identities[agent.id] || null}
                spark={sparklines[agent.id] || null}
                isLoading={actionLoading === agent.id}
                noCredits={billing != null && billing.posted_balance_credits <= 0}
                onAction={handleAction}
                onUpgrade={handleUpgrade}
              />
            ))}
          </div>
        )}

        {/* On your Mac — Lunas running in the Luna for Mac app. Hidden while
            the account has no Mac and cannot link one (feature off). */}
        {showLocalSection(localList, localFailed) && (
          <section className="mt-12">
            <div className="flex items-baseline justify-between gap-3 flex-wrap mb-1">
              <h2 className="text-2xl font-bold" style={{ color: 'var(--text)' }}>On your Mac</h2>
              {localList && localList.limit > 0 && (
                <span className="text-xs tabular-nums" style={{ color: 'var(--text-dim)' }}>
                  {localList.agents.length} of {localList.limit} Macs
                </span>
              )}
            </div>
            <p className="text-sm mb-6" style={{ color: 'var(--text-dim)' }}>
              Lunas running in the Luna for Mac app. They use this account's credits.
            </p>

            {localFailed && (
              <div className="rounded-xl px-4 py-3 border text-sm mb-4" style={{
                background: 'rgba(255,107,107,0.08)', borderColor: 'rgba(255,107,107,0.4)', color: '#ff6b6b',
              }}>
                Could not load your Macs.{' '}
                <button onClick={retryLocal} disabled={localRetrying} className="hover:underline disabled:opacity-50" style={{ color: 'var(--moon)' }}>
                  Try again
                </button>
                {localRetrying && <Loader2 className="inline animate-spin ml-2" size={14} style={{ color: 'var(--moon)' }} />}
              </div>
            )}

            {localList && !localList.enabled && localList.agents.length > 0 && (
              <div className="rounded-xl px-4 py-3 border text-sm mb-4" style={{
                background: 'rgba(250,204,21,0.1)', borderColor: 'rgba(250,204,21,0.3)', color: '#facc15',
              }}>
                Luna for Mac is switched off right now. These Macs can't use credits until it is back on.
              </div>
            )}

            {localList && localList.agents.length === 0 && !localFailed && (
              <div
                className="rounded-2xl p-8 border text-center"
                style={{ background: 'var(--surface)', borderColor: 'var(--ink-lighter)' }}
              >
                <Laptop size={40} className="mx-auto mb-3" style={{ color: 'var(--moon)', opacity: 0.5 }} />
                <h3 className="text-lg font-semibold mb-2" style={{ color: 'var(--text)' }}>No Macs yet</h3>
                <p className="text-sm" style={{ color: 'var(--text-dim)' }}>
                  A Mac shows up here once Luna for Mac is signed in with this account.
                </p>
              </div>
            )}

            {localList && localList.enabled && localList.agents.length > 0 && <LocalLunaList />}

            {localList && localList.agents.length > 0 && (
              <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
                {localList.agents.map(agent => (
                  <LocalAgentCard
                    key={agent.id}
                    agent={agent}
                    now={localNow}
                    noCredits={billing != null && billing.posted_balance_credits <= 0}
                    onRename={handleLocalRename}
                    onDisconnect={handleLocalDisconnect}
                    onRemove={handleLocalRemove}
                  />
                ))}
              </div>
            )}
          </section>
        )}
      </main>
    </div>
  );
}

function CreditsBar({ billing, grants }: {
  billing: BillingSummary;
  grants: Grant[] | null;
}) {
  const [showStatus, setShowStatus] = useState(false);
  // Show the real balance — a negative (overdrawn) account must read as
  // negative, not 0. Only the bar geometry clamps at zero.
  const total = billing.posted_balance_credits;
  const barTotal = Math.max(0, total);
  const segments = Object.entries(billing.balances)
    .filter(([, v]) => v > 0)
    .map(([k, v]) => ({ key: k, credits: v, ...(CREDIT_COLORS[k] ?? { color: '#94a3b8', label: k }) }));

  // The month's pool = original size of the currently usable lots; the fill
  // fraction is what's left of it. Under 20% → time to buy more.
  const now = Date.now();
  const usable = (grants ?? []).filter(g =>
    g.status === 'active' && g.remaining_credits > 0
    && (!g.expires_at || new Date(g.expires_at).getTime() > now));
  const monthTotal = usable.reduce((s, g) => s + g.original_credits, 0);
  const fillPct = monthTotal > 0 ? Math.min(100, (barTotal / monthTotal) * 100) : (barTotal > 0 ? 100 : 0);
  const lowCredits = total <= 0 || (monthTotal > 0 && fillPct <= 20);

  return (
    <div
      className="rounded-2xl p-4 border mb-6"
      style={{
        background: 'linear-gradient(135deg, rgba(250,204,21,0.05), var(--surface) 60%)',
        borderColor: 'rgba(250,204,21,0.35)',
      }}
    >
      <div className="flex items-center justify-between gap-3 flex-wrap mb-2">
        <div className="flex items-baseline gap-2">
          <span className="text-sm font-semibold" style={{ color: 'var(--text)' }}>Total Account Credits</span>
          <span className="text-sm font-bold tabular-nums" style={{ color: total < 0 ? '#ff6b6b' : 'var(--moon)' }}>
            {total.toLocaleString()}
          </span>
        </div>
        <div className="flex items-center gap-3">
          {lowCredits && (
            <Link
              to="/dashboard/billing"
              className="px-3 py-1.5 rounded-lg text-xs font-semibold transition-all hover:scale-105"
              style={{ background: 'var(--moon)', color: 'var(--ink)' }}
            >
              Get more credits
            </Link>
          )}
          <Link
            to="/dashboard/usage"
            className="text-xs transition-colors hover:opacity-80"
            style={{ color: 'var(--moon)' }}
          >
            See full usage review →
          </Link>
        </div>
      </div>
      <div className="relative w-full rounded-md overflow-hidden" style={{ height: '1rem', background: '#000' }}>
        {barTotal > 0 && (
          <div className="absolute inset-y-0 left-0 flex" style={{ width: `${fillPct}%` }}>
            {segments.map(s => (
              <div key={s.key} title={s.label} className="h-full"
                style={{ width: `${(s.credits / barTotal) * 100}%`, background: s.color }} />
            ))}
          </div>
        )}
      </div>
      {monthTotal > 0 && (
        <div className="flex justify-end mt-1">
          <span className="text-xs tabular-nums" style={{ color: 'var(--text-dim)' }}>
            {barTotal.toLocaleString()}cr / {monthTotal.toLocaleString()}cr left
          </span>
        </div>
      )}

      {/* Account & payment status — full-bleed tray docked to the box's bottom
          edge, mirroring the agent-card upgrade tray but in a faint yellow. */}
      <div
        className="mt-4 -mx-4 -mb-4 rounded-b-2xl overflow-hidden"
        style={{
          borderTop: '1px solid rgba(250,204,21,0.2)',
          background: 'linear-gradient(180deg, rgba(250,204,21,0.06), rgba(250,204,21,0.015))',
        }}
      >
        <button
          onClick={() => setShowStatus(s => !s)}
          className="w-full flex items-center justify-between px-5 py-3 text-left transition-colors hover:bg-[rgba(250,204,21,0.06)]"
        >
          <span className="flex items-center gap-2 text-sm font-medium" style={{ color: '#facc15' }}>
            <CreditCard size={15} />
            Account &amp; payment status
          </span>
          <span className="flex items-center gap-1 text-xs" style={{ color: 'var(--text-dim)' }}>
            Details
            {showStatus ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
          </span>
        </button>
        {showStatus && (
          <div className="px-5 pb-5 pt-1">
            <StatusBreakdown summary={billing} grants={grants} />
          </div>
        )}
      </div>
    </div>
  );
}

// Tiny 7-day credit-spend bar chart that lives inside the usage button. Bars
// are self-scaled to this Luna's own peak day; zero days keep a faint sliver so
// the shape reads as a chart, not an empty box.
function Sparkline({ trend, color }: { trend?: { day: string; credits: number }[]; color: string }) {
  const vals = (trend && trend.length ? trend : Array.from({ length: 7 }, () => ({ credits: 0 }))).map(t => t.credits);
  const max = Math.max(1, ...vals);
  return (
    <div className="flex items-end gap-[2px] h-4 w-14">
      {vals.map((v, i) => (
        <div
          key={i}
          className="flex-1"
          style={{ height: `${Math.max(8, (v / max) * 100)}%`, background: color, opacity: v > 0 ? 0.9 : 0.3 }}
        />
      ))}
    </div>
  );
}

function AgentCard({
  agent, identity, spark, isLoading, noCredits, onAction, onUpgrade,
}: {
  agent: AgentInfo;
  identity: AgentIdentity | null;
  spark: AgentSpark | null;
  isLoading: boolean;
  noCredits: boolean;
  onAction: (id: string, action: 'start' | 'stop' | 'retry') => void;
  onUpgrade: (id: string, mode: 'upgrade_only' | 'update_plugins_then_upgrade') => Promise<string | null>;
}) {
  const dotColor = STATUS_DOT[agent.status] || '#94a3b8';
  const accent = agent.color || '#8b5cf6';
  const stuckProvisioning = agent.status === 'provisioning' && agent.created_at
    && (Date.now() - new Date(agent.created_at).getTime()) > 5 * 60 * 1000;

  return (
    <div
      className="rounded-2xl p-4 border transition-all h-full flex flex-col"
      style={{
        background: `linear-gradient(135deg, ${accent}10, var(--surface) 60%)`,
        borderColor: `${accent}99`,
      }}
    >
      <div className="flex items-start justify-between gap-2">
        <div>
            <span className="inline-flex items-center gap-1.5 font-semibold" style={{ color: 'var(--text)' }}>
              {identity?.name || agent.name}
              {identity?.name && (
                identity.emoji
                  ? <span>{identity.emoji}</span>
                  : identity.avatar_url
                    ? <img src={`/a/${agent.slug}${identity.avatar_url}`} alt="" className="w-4 h-4 rounded-full" />
                    : null
              )}
            </span>
            {/* Machine name lives here permanently — the title above swaps to the
                agent's self-chosen identity once it loads, this line never moves. */}
            <div className="text-xs" style={{ color: 'var(--text-dim)', opacity: 0.7 }}>
              {agent.name}
            </div>
            <div className="flex items-center gap-3 mt-1">
              <span className="text-xs capitalize" style={{ color: stuckProvisioning ? '#facc15' : 'var(--text-dim)' }}>
                {agent.status === 'provisioning' && !stuckProvisioning && (
                  <span className="inline-flex items-center gap-1">
                    <Loader2 className="animate-spin" size={10} />
                    Setting up...
                  </span>
                )}
                {stuckProvisioning && (
                  <span className="inline-flex items-center gap-1">
                    <AlertTriangle size={10} />
                    Setup failed
                  </span>
                )}
                {agent.status !== 'provisioning' && agent.status}
              </span>
              {agent.created_at && (
                <span className="text-xs" style={{ color: 'var(--text-dim)', opacity: 0.6 }}>
                  Created {timeAgo(agent.created_at)}
                </span>
              )}
              {agent.image_version && (
                <span className="text-xs font-mono" style={{ color: 'var(--text-dim)', opacity: 0.6 }}>
                  v{agent.image_version}
                </span>
              )}
            </div>
            {noCredits && (
              <Link
                to="/dashboard/billing"
                className="inline-flex items-center gap-1.5 mt-2 rounded-lg px-2.5 py-1 text-xs font-medium transition-colors hover:opacity-80"
                style={{ background: 'rgba(250,204,21,0.1)', border: '1px solid rgba(250,204,21,0.3)', color: '#facc15' }}
              >
                <CreditCard size={11} />
                No credits — this agent can't work
              </Link>
            )}
            {(agent.status === 'error' || stuckProvisioning) && agent.error_message && (
              <div
                className="flex items-start gap-2 mt-2 rounded-lg px-3 py-2 text-xs"
                style={{ background: 'rgba(239,68,68,0.08)', border: '1px solid rgba(239,68,68,0.15)' }}
              >
                <AlertTriangle size={12} className="flex-shrink-0 mt-0.5" style={{ color: '#ef4444' }} />
                <span style={{ color: '#fca5a5' }}>{agent.error_message}</span>
              </div>
            )}
        </div>
        {/* Status dot — fixed to the card's top-right corner */}
        <div
          className="w-3 h-3 rounded-full flex-shrink-0 mt-1.5"
          style={{ background: dotColor }}
          title={agent.status}
        />
      </div>

      {/* Error message */}
      {agent.status === 'error' && agent.error_message && (
        <div
          className="mt-3 flex items-start gap-2 px-4 py-3 rounded-xl text-xs"
          style={{ background: 'rgba(239, 68, 68, 0.1)', border: '1px solid rgba(239, 68, 68, 0.2)' }}
        >
          <AlertTriangle size={14} className="flex-shrink-0 mt-0.5" style={{ color: '#ef4444' }} />
          <span style={{ color: '#fca5a5' }}>{agent.error_message}</span>
        </div>
      )}

      {/* Actions — pinned to the card bottom so rows of cards stay even */}
      <div className="flex items-center gap-2 flex-wrap mt-auto pt-3">
          {isLoading && <Loader2 className="animate-spin" size={16} style={{ color: 'var(--moon)' }} />}

          {agent.status === 'running' && agent.slug && (
            <a
              href={`/a/${agent.slug}/`}
              target="_blank"
              rel="noopener noreferrer"
              className="flex items-center gap-1.5 px-4 py-2 rounded-lg text-sm font-medium transition-all hover:scale-105"
              style={{ background: 'var(--moon)', color: 'var(--ink)' }}
            >
              <ExternalLink size={14} />
              Open
            </a>
          )}

          <Link
            to={`/dashboard/usage?agent=${agent.id}`}
            className="flex items-center px-3 py-2 rounded-lg transition-all hover:bg-[var(--ink-light)]"
            style={{ border: '1px solid var(--ink-lighter)' }}
            title={spark
              ? `Last 7 days: ${spark.total.toLocaleString()} credits — view usage`
              : "View this Luna's usage"}
          >
            <Sparkline trend={spark?.trend} color={accent} />
          </Link>

          {agent.status === 'running' && (
            <button
              onClick={() => onAction(agent.id, 'stop')}
              disabled={isLoading}
              className="flex items-center gap-1.5 px-3 py-2 rounded-lg text-xs transition-all hover:bg-[var(--ink-light)] disabled:opacity-50"
              style={{ color: 'var(--text-dim)', border: '1px solid var(--ink-lighter)' }}
              title="Stop agent"
            >
              <Square size={12} />
              Stop
            </button>
          )}

          {agent.status === 'stopped' && (
            <button
              onClick={() => onAction(agent.id, 'start')}
              disabled={isLoading}
              className="flex items-center gap-1.5 px-3 py-2 rounded-lg text-xs transition-all hover:bg-[var(--ink-light)] disabled:opacity-50"
              style={{ color: 'var(--text-dim)', border: '1px solid var(--ink-lighter)' }}
              title="Start agent"
            >
              <Play size={12} />
              Start
            </button>
          )}

          {agent.status === 'error' && (
            <button
              onClick={() => onAction(agent.id, 'retry')}
              disabled={isLoading}
              className="flex items-center gap-1.5 px-4 py-2 rounded-lg text-xs font-medium transition-all hover:bg-[rgba(250,204,21,0.1)] disabled:opacity-50"
              style={{ color: '#facc15', border: '1px solid rgba(250,204,21,0.3)' }}
              title="Retry provisioning"
            >
              <RotateCcw size={12} />
              Retry
            </button>
          )}

          {stuckProvisioning && (
            <button
              onClick={() => onAction(agent.id, 'retry')}
              disabled={isLoading}
              className="flex items-center gap-1.5 px-3 py-2 rounded-lg text-xs font-medium transition-all hover:bg-[rgba(250,204,21,0.1)] disabled:opacity-50"
              style={{ color: '#facc15', border: '1px solid rgba(250,204,21,0.3)' }}
              title="Retry provisioning"
            >
              <RotateCcw size={12} />
              Retry
            </button>
          )}

          <Link
            to={`/dashboard/agents/${agent.id}`}
            className="flex items-center gap-1.5 px-3 py-2 rounded-lg text-xs transition-all hover:bg-[var(--ink-light)]"
            style={{ color: 'var(--text-dim)', border: '1px solid var(--ink-lighter)' }}
            title="Settings & config (rename, upgrade, delete)"
          >
            <Settings size={12} />
            Config
          </Link>
      </div>

      {/* Upgrade tray — full-bleed bar docked to the card's bottom edge */}
      {agent.upgrade_available && <UpgradeTray agent={agent} onUpgrade={onUpgrade} />}
    </div>
  );
}

const VERDICT_STYLE: Record<string, { color: string; bg: string; label: string }> = {
  ok: { color: '#22c55e', bg: 'rgba(34,197,94,0.12)', label: 'Compatible' },
  upgrade_with_changes: { color: '#facc15', bg: 'rgba(250,204,21,0.12)', label: 'Updates needed' },
  blocked: { color: '#ef4444', bg: 'rgba(239,68,68,0.12)', label: 'Some plugins unsupported' },
};

const PLUGIN_STATUS_STYLE: Record<string, { color: string; label: (p: PluginStatus) => string }> = {
  compatible: { color: '#22c55e', label: () => 'compatible' },
  baked: { color: '#22c55e', label: () => 'built in' },
  needs_upgrade: { color: '#facc15', label: (p) => `update available${p.upgrade_to ? ` → v${p.upgrade_to}` : ''}` },
  unsupported: { color: '#ef4444', label: () => 'unsupported — will be disabled' },
  unknown: { color: '#94a3b8', label: () => 'unverified' },
};

function UpgradeTray({
  agent, onUpgrade,
}: {
  agent: AgentInfo;
  onUpgrade: (id: string, mode: 'upgrade_only' | 'update_plugins_then_upgrade') => Promise<string | null>;
}) {
  const [open, setOpen] = useState(false);
  const [check, setCheck] = useState<UpgradeCheck | null>(null);
  const [loadingCheck, setLoadingCheck] = useState(false);
  const [upgrading, setUpgrading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const targetLabel = agent.latest_version ? `v${agent.latest_version}` : 'a new version';

  const expand = async () => {
    const next = !open;
    setOpen(next);
    if (next && !check && !loadingCheck) {
      setLoadingCheck(true);
      try {
        const res = await fetch(`/api/agents/${agent.id}/upgrade-check`);
        setCheck(res.ok ? await res.json() : { upgradable: true, compat: 'unavailable', reason: 'Couldn’t load the compatibility report.' });
      } catch {
        setCheck({ upgradable: true, compat: 'unavailable', reason: 'Couldn’t load the compatibility report.' });
      } finally {
        setLoadingCheck(false);
      }
    }
  };

  const doUpgrade = async (mode: 'upgrade_only' | 'update_plugins_then_upgrade') => {
    setUpgrading(true);
    setError(null);
    const err = await onUpgrade(agent.id, mode);
    setUpgrading(false);
    if (err) setError(err);
  };

  const verdict = check?.verdict;
  const verdictStyle = verdict ? VERDICT_STYLE[verdict] : null;
  const notes = (check?.release_notes || '')
    .split('\n')
    .map(l => l.replace(/^[-*]\s*/, '').trim())
    .filter(Boolean);

  return (
    <div
      className="mt-3 -mx-4 -mb-4 rounded-b-2xl overflow-hidden"
      style={{ borderTop: '1px solid var(--ink-lighter)', background: 'rgba(201,184,255,0.05)' }}
    >
      {/* Collapsed bar */}
      <button
        onClick={expand}
        className="w-full flex items-center justify-between px-5 py-3 text-left transition-colors hover:bg-[rgba(201,184,255,0.06)]"
      >
        <span className="flex items-center gap-2 text-sm font-medium" style={{ color: 'var(--moon)' }}>
          <ArrowUpCircle size={15} />
          New version available — {targetLabel}
        </span>
        <span className="flex items-center gap-1 text-xs" style={{ color: 'var(--text-dim)' }}>
          Details
          {open ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
        </span>
      </button>

      {/* Expanded drawer */}
      {open && (
        <div className="px-5 pb-5 pt-1 space-y-4">
          {/* What's new */}
          <div>
            <div className="flex items-center gap-1.5 mb-1.5 text-xs font-semibold uppercase tracking-wide" style={{ color: 'var(--text-dim)' }}>
              <Sparkles size={12} /> What's new in {targetLabel}
            </div>
            {loadingCheck && !check ? (
              <div className="flex items-center gap-2 text-xs" style={{ color: 'var(--text-dim)' }}>
                <Loader2 className="animate-spin" size={12} /> Loading…
              </div>
            ) : notes.length > 0 ? (
              <ul className="space-y-0.5 text-xs" style={{ color: 'var(--text)' }}>
                {notes.slice(0, 8).map((n, i) => (
                  <li key={i} className="flex gap-1.5">
                    <span style={{ color: 'var(--moon)' }}>•</span>
                    <span>{n}</span>
                  </li>
                ))}
              </ul>
            ) : (
              <p className="text-xs" style={{ color: 'var(--text-dim)' }}>No release notes recorded for this version.</p>
            )}
          </div>

          {/* Compatibility */}
          <div>
            <div className="text-xs font-semibold uppercase tracking-wide mb-1.5" style={{ color: 'var(--text-dim)' }}>
              Compatibility
            </div>
            {loadingCheck && !check ? (
              <div className="flex items-center gap-2 text-xs" style={{ color: 'var(--text-dim)' }}>
                <Loader2 className="animate-spin" size={12} /> Checking your plugins…
              </div>
            ) : check?.compat === 'ok' ? (
              <div>
                {verdictStyle && (
                  <span
                    className="inline-flex items-center gap-1.5 px-2 py-1 rounded-md text-xs font-medium mb-2"
                    style={{ background: verdictStyle.bg, color: verdictStyle.color }}
                  >
                    {verdict === 'ok' ? <CheckCircle2 size={12} /> : <AlertTriangle size={12} />}
                    {verdictStyle.label}
                  </span>
                )}
                {check.plugins && check.plugins.length > 0 ? (
                  <ul className="space-y-1 text-xs">
                    {check.plugins.map((p) => {
                      const s = PLUGIN_STATUS_STYLE[p.status] || PLUGIN_STATUS_STYLE.unknown;
                      return (
                        <li key={p.name} className="flex items-center justify-between gap-2">
                          <span style={{ color: 'var(--text)' }}>
                            {p.name}
                            {p.installed_version && (
                              <span className="font-mono ml-1.5" style={{ color: 'var(--text-dim)', opacity: 0.6 }}>v{p.installed_version}</span>
                            )}
                          </span>
                          <span style={{ color: s.color }}>{s.label(p)}</span>
                        </li>
                      );
                    })}
                  </ul>
                ) : (
                  <p className="text-xs" style={{ color: 'var(--text-dim)' }}>No installed plugins to check.</p>
                )}
                <p className="text-[10px] mt-2" style={{ color: 'var(--text-dim)', opacity: 0.7 }}>
                  Based on declared SDK compatibility — not a runtime guarantee.
                </p>
              </div>
            ) : (
              <p className="text-xs" style={{ color: 'var(--text-dim)' }}>
                {check?.reason || 'Compatibility couldn’t be verified for this machine.'}
              </p>
            )}
          </div>

          {error && (
            <div className="flex items-start gap-2 px-3 py-2 rounded-lg text-xs" style={{ background: 'rgba(239,68,68,0.1)', border: '1px solid rgba(239,68,68,0.2)' }}>
              <AlertTriangle size={12} className="flex-shrink-0 mt-0.5" style={{ color: '#ef4444' }} />
              <span style={{ color: '#fca5a5' }}>{error}</span>
            </div>
          )}

          {/* Actions */}
          <div className="flex flex-wrap items-center gap-2 pt-1">
            {verdict === 'upgrade_with_changes' && (
              <button
                onClick={() => doUpgrade('update_plugins_then_upgrade')}
                disabled={upgrading}
                className="flex items-center gap-1.5 px-4 py-2 rounded-lg text-xs font-semibold transition-all hover:scale-105 disabled:opacity-50"
                style={{ background: 'var(--moon)', color: 'var(--ink)' }}
              >
                {upgrading ? <Loader2 className="animate-spin" size={14} /> : <ArrowUpCircle size={14} />}
                Update plugins & upgrade
              </button>
            )}
            <button
              onClick={() => doUpgrade('upgrade_only')}
              disabled={upgrading}
              className="flex items-center gap-1.5 px-4 py-2 rounded-lg text-xs font-medium transition-all hover:scale-105 disabled:opacity-50"
              style={
                verdict === 'blocked'
                  ? { background: 'rgba(239,68,68,0.12)', color: '#fca5a5', border: '1px solid rgba(239,68,68,0.4)' }
                  : verdict === 'upgrade_with_changes'
                    ? { color: 'var(--text-dim)', border: '1px solid var(--ink-lighter)' }
                    : { background: 'var(--moon)', color: 'var(--ink)' }
              }
            >
              {upgrading ? <Loader2 className="animate-spin" size={14} /> : <ArrowUpCircle size={14} />}
              {verdict === 'ok' || !verdict ? 'Upgrade' : 'Upgrade anyway'}
            </button>
            <button
              onClick={() => setOpen(false)}
              disabled={upgrading}
              className="px-3 py-2 rounded-lg text-xs transition-colors hover:opacity-80 disabled:opacity-50"
              style={{ color: 'var(--text-dim)' }}
            >
              Cancel
            </button>
          </div>
          {verdict === 'blocked' && (
            <p className="text-[10px]" style={{ color: '#fca5a5', opacity: 0.85 }}>
              Unsupported plugins will come back disabled after the upgrade. You can update or remove them first.
            </p>
          )}
        </div>
      )}
    </div>
  );
}

