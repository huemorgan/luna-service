// "Open from here" (plan 085) — the Lunas on the user's Macs that can be
// opened from this browser or a phone, through the tunnel. Shown only when
// remote access is on for the account and at least one Mac reported a Luna.
// Whether a phone or a browser gets in is decided at the Mac, not here.

import { useEffect, useState } from 'react';
import { ExternalLink, Smartphone } from 'lucide-react';

export interface LocalLuna {
  id: string;
  slug: string;
  name: string;
  device: { id: string; label: string | null };
  online: boolean;
  remote_enabled: boolean;
  last_seen_at: string | null;
  url: string;
}

/** What the row says about a Luna, and whether it can be opened now. */
function localLunaState(luna: LocalLuna): { text: string; color: string; open: boolean } {
  if (!luna.online) return { text: 'Mac is not connected', color: 'var(--text-dim)', open: false };
  if (!luna.remote_enabled) return { text: 'Phone access is off on the Mac', color: 'var(--text-dim)', open: false };
  return { text: 'Reachable', color: '#34d399', open: true };
}

export function LocalLunaList() {
  const [lunas, setLunas] = useState<LocalLuna[]>([]);

  useEffect(() => {
    let live = true;
    const load = () => fetch('/api/local-lunas')
      .then(r => (r.ok ? r.json() : null))
      .then(body => { if (live && body?.enabled) setLunas(body.lunas ?? []); })
      .catch(() => {});
    load();
    const timer = window.setInterval(load, 15000);
    return () => { live = false; window.clearInterval(timer); };
  }, []);

  if (lunas.length === 0) return null;
  return (
    <div className="rounded-2xl border mb-4" style={{ background: 'var(--surface)', borderColor: 'var(--ink-lighter)' }}>
      <div className="flex items-center gap-2 px-4 pt-3 pb-2 text-sm font-medium" style={{ color: 'var(--text)' }}>
        <Smartphone size={15} style={{ color: 'var(--moon)' }} />
        Open from here or from your phone
      </div>
      {lunas.map(luna => {
        const state = localLunaState(luna);
        return (
          <div key={luna.id} className="flex items-center gap-3 px-4 py-3" style={{ borderTop: '1px solid var(--ink-lighter)' }}>
            <span className="inline-block rounded-full" style={{ width: 8, height: 8, background: state.color }} />
            <div className="min-w-0 flex-1">
              <div className="text-sm truncate" style={{ color: 'var(--text)' }}>{luna.name}</div>
              <div className="text-xs truncate" style={{ color: 'var(--text-dim)' }}>
                {luna.device.label ?? 'Mac'} · {state.text}
              </div>
            </div>
            {state.open && (
              <a
                href={luna.url}
                className="flex items-center gap-1.5 px-3 py-2 rounded-lg text-xs"
                style={{ color: 'var(--text)', border: '1px solid var(--ink-lighter)' }}
              >
                <ExternalLink size={13} /> Open
              </a>
            )}
          </div>
        );
      })}
      <div className="px-4 py-2 text-xs" style={{ color: 'var(--text-dim)', borderTop: '1px solid var(--ink-lighter)' }}>
        The first time, the Mac asks whether to allow this device.
      </div>
    </div>
  );
}
