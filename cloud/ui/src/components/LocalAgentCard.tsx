// "On your Mac" — one card per Luna running in the Luna for Mac app. It has no
// machine, so none of the hosted actions (open, start, stop, retry, upgrade,
// config) belong here: the service refuses every one of them for a Mac.

import { useState } from 'react';
import { Link } from 'react-router-dom';
import {
  AlertTriangle, Check, Copy, CreditCard, Gauge, Laptop, Loader2, Pencil, Trash2, Unplug, X,
} from 'lucide-react';
import { fmtDate } from '../pages/billing/api';
import {
  LOCAL_NAME_MAX, LOCAL_STATE, creditsToday, lastUsed, localAgentState, signInExpiry,
} from '../pages/localAgents';
import type { LocalAgent } from '../pages/localAgents';

// Each action resolves to an error string on failure (shown inline on the
// card) or null when it worked — the upgrade tray's convention.
type ActionResult = Promise<string | null>;

const actionCls = 'flex items-center gap-1.5 px-3 py-2 rounded-lg text-xs transition-all hover:bg-[var(--ink-light)] disabled:opacity-50';
const actionStyle = { color: 'var(--text-dim)', border: '1px solid var(--ink-lighter)' } as const;
const trayStyle = { borderTop: '1px solid rgba(239,68,68,0.25)', background: 'rgba(239,68,68,0.04)' } as const;

export function LocalAgentCard({
  agent, now, noCredits, onRename, onDisconnect, onRemove,
}: {
  agent: LocalAgent;
  now: number; // when the list was loaded — state and "last used" are measured from it
  noCredits: boolean;
  onRename: (id: string, name: string) => ActionResult;
  onDisconnect: (id: string) => ActionResult;
  onRemove: (id: string) => ActionResult;
}) {
  const [mode, setMode] = useState<'view' | 'rename' | 'disconnect' | 'remove'>('view');
  const [nameDraft, setNameDraft] = useState('');
  const [removeDraft, setRemoveDraft] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [nameCopied, setNameCopied] = useState(false);

  const state = localAgentState(agent, now);
  const look = LOCAL_STATE[state];
  const today = creditsToday(agent);
  const expiry = signInExpiry(agent);
  const removeArmed = removeDraft.trim() === agent.name;

  const show = (next: typeof mode) => {
    setError(null);
    setNameDraft(agent.name);
    setRemoveDraft('');
    setMode(prev => (prev === next ? 'view' : next));
  };

  const run = async (action: () => ActionResult) => {
    setBusy(true);
    setError(null);
    const err = await action();
    setBusy(false);
    if (err) setError(err); else setMode('view');
  };

  const saveName = () => {
    const name = nameDraft.trim();
    if (!name || name === agent.name) { setMode('view'); return; }
    run(() => onRename(agent.id, name));
  };

  const handleCopyName = async () => {
    try {
      await navigator.clipboard.writeText(agent.name);
      setNameCopied(true);
      setTimeout(() => setNameCopied(false), 1500);
    } catch { /* clipboard unavailable — nothing to do */ }
  };

  return (
    <div
      className="rounded-2xl p-4 border transition-all h-full flex flex-col"
      style={{ background: 'var(--surface)', borderColor: 'var(--ink-lighter)' }}
    >
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0 flex-1">
          {mode === 'rename' ? (
            <>
              <span className="flex items-center gap-2">
                <input
                  autoFocus
                  value={nameDraft}
                  onChange={e => setNameDraft(e.target.value)}
                  onKeyDown={e => {
                    if (e.key === 'Enter') saveName();
                    if (e.key === 'Escape') setMode('view');
                  }}
                  disabled={busy}
                  maxLength={LOCAL_NAME_MAX}
                  className="min-w-0 flex-1 px-2 py-1 rounded-lg text-sm font-semibold outline-none disabled:opacity-60"
                  style={{ background: 'var(--ink)', color: 'var(--text)', border: '1px solid var(--moon)' }}
                />
                <button onClick={saveName} disabled={busy} title="Save" className="p-1.5 rounded-lg transition-colors hover:opacity-80 disabled:opacity-50" style={{ color: 'var(--moon)' }}>
                  {busy ? <Loader2 className="animate-spin" size={16} /> : <Check size={16} />}
                </button>
                <button onClick={() => setMode('view')} disabled={busy} title="Cancel" className="p-1.5 rounded-lg transition-colors hover:opacity-80 disabled:opacity-50" style={{ color: 'var(--text-dim)' }}>
                  <X size={16} />
                </button>
              </span>
              <p className="text-[10px] mt-1" style={{ color: 'var(--text-dim)', opacity: 0.7 }}>
                The Mac's own name comes back the next time it signs in.
              </p>
            </>
          ) : (
            <div className="flex items-center gap-1.5">
              <span className="font-semibold truncate" style={{ color: 'var(--text)' }} title={agent.name}>
                {agent.name}
              </span>
              {/* Rename — the pencil beside the name, as on the agent page */}
              <button
                onClick={() => show('rename')}
                disabled={busy}
                title="Rename"
                aria-label="Rename"
                className="flex-shrink-0 p-1 rounded-lg transition-colors hover:bg-[var(--ink-light)] disabled:opacity-50"
                style={{ color: 'var(--text-dim)' }}
              >
                <Pencil size={13} />
              </button>
            </div>
          )}
          <div className="flex items-center gap-1.5 text-xs" style={{ color: 'var(--text-dim)', opacity: 0.7 }}>
            <Laptop size={12} />
            Runs on your Mac
          </div>
          <div className="flex items-center gap-3 mt-1 flex-wrap">
            <span className="text-xs" style={{ color: 'var(--text-dim)' }}>{look.label}</span>
            <span className="text-xs" style={{ color: 'var(--text-dim)', opacity: 0.6 }}>
              {lastUsed(agent, now)}
            </span>
          </div>
          <div className="flex items-center gap-x-3 gap-y-1 mt-1 flex-wrap">
            <span className="text-xs tabular-nums" style={{ color: 'var(--text-dim)' }}>
              Today{' '}
              <span style={{ color: today.reached ? '#ff6b6b' : 'var(--text)' }}>{today.used}</span>
              {' '}<span style={{ opacity: 0.7 }}>{today.limit}</span>
            </span>
            {expiry.kind === 'expires' && (
              <span className="text-xs" style={{ color: 'var(--text-dim)', opacity: 0.6 }}>
                Sign-in expires {fmtDate(expiry.at)}
              </span>
            )}
            {expiry.kind === 'expired' && (
              <span className="text-xs" style={{ color: '#facc15' }}>Sign-in expired</span>
            )}
          </div>
          {noCredits && state !== 'disconnected' && (
            <Link
              to="/dashboard/billing"
              className="inline-flex items-center gap-1.5 mt-2 rounded-lg px-2.5 py-1 text-xs font-medium transition-colors hover:opacity-80"
              style={{ background: 'rgba(250,204,21,0.1)', border: '1px solid rgba(250,204,21,0.3)', color: '#facc15' }}
            >
              <CreditCard size={11} />
              No credits — this agent can't work
            </Link>
          )}
        </div>
        {/* State dot — same corner as the hosted cards' status dot */}
        <div
          className="w-3 h-3 rounded-full flex-shrink-0 mt-1.5"
          style={look.hollow ? { border: `2px solid ${look.dot}` } : { background: look.dot }}
          title={look.label}
        />
      </div>

      {error && (
        <div className="mt-3 flex items-start gap-2 px-3 py-2 rounded-lg text-xs" style={{ background: 'rgba(239,68,68,0.1)', border: '1px solid rgba(239,68,68,0.2)' }}>
          <AlertTriangle size={12} className="flex-shrink-0 mt-0.5" style={{ color: '#ef4444' }} />
          <span style={{ color: '#fca5a5' }}>{error}</span>
        </div>
      )}

      {/* Actions — pinned to the card bottom so rows of cards stay even */}
      <div className="flex items-center gap-2 flex-wrap mt-auto pt-3">
        <Link
          to={`/dashboard/usage?agent=${agent.id}&limits=1`}
          className={actionCls}
          style={actionStyle}
          title="Set this Mac's daily and monthly credit limits"
        >
          <Gauge size={12} />
          Edit limit
        </Link>
        {state !== 'disconnected' && (
          <button onClick={() => show('disconnect')} disabled={busy} className={actionCls} style={actionStyle} title="Sign this Mac out">
            <Unplug size={12} />
            Disconnect
          </button>
        )}
        <button onClick={() => show('remove')} disabled={busy} className={actionCls} style={actionStyle} title="Remove this Mac from your account">
          <Trash2 size={12} />
          Remove
        </button>
      </div>

      {/* Disconnect — a second click confirms, in a tray docked like the upgrade tray */}
      {mode === 'disconnect' && (
        <div className="mt-3 -mx-4 -mb-4 rounded-b-2xl overflow-hidden px-5 py-4" style={trayStyle}>
          <p className="text-xs mb-3 break-words" style={{ color: 'var(--text-dim)' }}>
            Disconnecting <strong style={{ color: 'var(--text)' }}>{agent.name}</strong> signs
            Luna out on that Mac, and it stops using your credits. Nothing on the Mac is deleted.
            To connect it again, sign in from the Luna app on that Mac.
          </p>
          <div className="flex flex-wrap items-center gap-2">
            <button
              onClick={() => run(() => onDisconnect(agent.id))}
              disabled={busy}
              className="flex items-center gap-1.5 px-4 py-2 rounded-lg text-xs font-medium transition-all disabled:opacity-50"
              style={{ background: '#ef4444', color: 'white', border: '1px solid rgba(239,68,68,0.4)' }}
            >
              {busy ? <Loader2 className="animate-spin" size={14} /> : <Unplug size={14} />}
              Disconnect
            </button>
            <button onClick={() => setMode('view')} disabled={busy} className="px-3 py-2 rounded-lg text-xs transition-colors hover:opacity-80 disabled:opacity-50" style={{ color: 'var(--text-dim)' }}>
              Cancel
            </button>
          </div>
        </div>
      )}

      {/* Remove — the agent page's type-the-name failsafe */}
      {mode === 'remove' && (
        <div className="mt-3 -mx-4 -mb-4 rounded-b-2xl overflow-hidden px-5 py-4" style={trayStyle}>
          <p className="text-xs mb-3 break-words" style={{ color: 'var(--text-dim)' }}>
            Removing <strong style={{ color: 'var(--text)' }}>{agent.name}</strong>
            <button
              onClick={handleCopyName}
              title={nameCopied ? 'Copied!' : 'Copy name'}
              className="inline-flex align-middle ml-1 mr-0.5 p-0.5 rounded transition-colors hover:bg-[var(--ink-light)]"
              style={{ color: nameCopied ? '#22c55e' : 'var(--text-dim)' }}
            >
              {nameCopied ? <Check size={12} /> : <Copy size={12} />}
            </button>
            {' '}signs Luna out on that Mac and takes it off your account. This cannot be undone.
            Nothing on the Mac is deleted. Type the Mac's name to confirm.
          </p>
          <input
            type="text"
            value={removeDraft}
            onChange={e => setRemoveDraft(e.target.value)}
            onKeyDown={e => { if (e.key === 'Enter' && removeArmed) run(() => onRemove(agent.id)); }}
            placeholder={agent.name}
            disabled={busy}
            className="w-full px-3 py-2 rounded-lg text-xs outline-none disabled:opacity-60 mb-2"
            style={{ background: 'var(--ink)', color: 'var(--text)', border: '1px solid var(--ink-lighter)' }}
          />
          <div className="flex flex-wrap items-center gap-2">
            <button
              onClick={() => run(() => onRemove(agent.id))}
              disabled={busy || !removeArmed}
              className="flex items-center gap-1.5 px-4 py-2 rounded-lg text-xs font-medium transition-all disabled:opacity-40 disabled:cursor-not-allowed"
              style={{ background: removeArmed ? '#ef4444' : 'transparent', color: removeArmed ? 'white' : 'var(--text-dim)', border: '1px solid rgba(239,68,68,0.4)' }}
            >
              {busy ? <Loader2 className="animate-spin" size={14} /> : <Trash2 size={14} />}
              Remove Mac
            </button>
            <button onClick={() => setMode('view')} disabled={busy} className="px-3 py-2 rounded-lg text-xs transition-colors hover:opacity-80 disabled:opacity-50" style={{ color: 'var(--text-dim)' }}>
              Cancel
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
