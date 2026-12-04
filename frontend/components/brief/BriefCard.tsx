'use client'

import { ReactNode, useCallback, useEffect, useRef, useState } from 'react'
import { api, Brief, BriefItem } from '@/lib/api'
import { speak } from '@/lib/voice'

/**
 * Today's brief: what needs you, what is moving, and the top things to do next.
 *
 * Every line is a fact from the founder's own tasks, repos, memory and watches, and every line can
 * be opened to show the evidence it came from. The footer says what was read and what was NOT.
 * What the founder does here is recorded (viewed, opened, task added, dismissed, listened) because
 * that is the only honest measure of whether the brief is useful.
 *
 * If the backend has no brief route (an older deployment), `fallback` is shown instead.
 *
 * Presentation follows the instrument system (styles/globals.css): label lettering for the headline
 * and legends, Barlow for text, Plex Mono for readouts; square lamps; one hairline between rows.
 */

const SEVERITY: Record<BriefItem['severity'], { color: string; label: string }> = {
  high: { color: 'var(--color-signal)', label: 'Needs you now' },
  medium: { color: 'var(--color-arc-cyan)', label: 'Worth your attention' },
  low: { color: 'var(--color-n400)', label: 'Low priority' },
  info: { color: 'var(--color-n300)', label: 'For context' },
}

// The category column. Short, fixed vocabulary, so a person can scan down it.
const KIND: Record<string, string> = {
  task_overdue: 'Overdue', task_blocked: 'Blocked', task_stale: 'Idle', project_empty: 'Empty',
  watch_notice: 'Watch', repo_silent: 'Silent', repo_unmerged: 'Unmerged', repo_momentum: 'Moving',
  repo_dirty: 'Uncommitted', progress: 'Progress', no_progress: 'Stalled', activity_gap: 'Quiet', memory: 'Memory',
}
const kindLabel = (k: string) => KIND[k] ?? k.replace(/_/g, ' ')

const muted = { color: 'var(--color-n600)' } as const

function Legend({ title, count }: { title: string; count?: number }) {
  return (
    <div style={{ display: 'flex', alignItems: 'baseline', justifyContent: 'space-between', borderBottom: '1px solid var(--rule)', paddingBottom: 6 }}>
      <span className="legend">{title}</span>
      {count !== undefined && <span className="readout" style={{ color: 'var(--color-n600)' }}>{String(count).padStart(2, '0')}</span>}
    </div>
  )
}

function IconButton({ label, onClick, children, disabled }: {
  label: string; onClick: () => void; children: ReactNode; disabled?: boolean
}) {
  return (
    <button
      type="button" aria-label={label} title={label} onClick={onClick} disabled={disabled}
      style={{
        width: 32, height: 32, display: 'inline-flex', alignItems: 'center', justifyContent: 'center',
        background: 'transparent', border: '1px solid var(--rule)', borderRadius: 'var(--r-ctl)',
        cursor: disabled ? 'default' : 'pointer', color: 'var(--color-n600)', opacity: disabled ? 0.4 : 1,
      }}
    >
      {children}
    </button>
  )
}

function SmallButton({ children, onClick, primary, disabled }: {
  children: ReactNode; onClick: () => void; primary?: boolean; disabled?: boolean
}) {
  return (
    <button
      type="button" onClick={onClick} disabled={disabled}
      style={{
        padding: '6px 12px', fontFamily: 'var(--font-label)', fontSize: 13, fontWeight: 600, lineHeight: '16px',
        letterSpacing: '0.1em', textTransform: 'uppercase', borderRadius: 'var(--r-ctl)',
        cursor: disabled ? 'default' : 'pointer',
        border: primary ? '1px solid var(--color-arc-cyan)' : '1px solid var(--rule-strong)',
        background: primary ? 'var(--color-arc-cyan)' : 'transparent',
        color: primary ? '#06101C' : 'var(--color-ink)', opacity: disabled ? 0.55 : 1,
      }}
    >
      {children}
    </button>
  )
}

export default function BriefCard({ fallback }: { fallback?: ReactNode }) {
  const [brief, setBrief] = useState<Brief | null>(null)
  const [state, setState] = useState<'loading' | 'ready' | 'unavailable'>('loading')
  const [open, setOpen] = useState<string | null>(null)
  const [more, setMore] = useState(false)
  const [gone, setGone] = useState<Set<string>>(new Set())
  const [added, setAdded] = useState<Record<string, string>>({})
  const [busy, setBusy] = useState<string | null>(null)
  const [speaking, setSpeaking] = useState(false)
  const [repoPath, setRepoPath] = useState('')
  const [repoError, setRepoError] = useState<string | null>(null)
  const viewed = useRef<string | null>(null)
  const opened = useRef<Set<string>>(new Set())
  const stopSpeaking = useRef<() => void>(() => {})

  const note = useCallback((type: Parameters<typeof api.brief.event>[1], itemId?: string, id?: string) => {
    const briefId = id ?? brief?.id
    if (briefId) api.brief.event(briefId, type, itemId).catch(() => {})   // telemetry never blocks the page
  }, [brief?.id])

  const load = useCallback(async (refresh = false) => {
    try {
      const b = await api.brief.today(refresh)
      setBrief(b)
      setState('ready')
      if (viewed.current !== b.id) {
        viewed.current = b.id
        api.brief.event(b.id, 'viewed').catch(() => {})
      }
      if (refresh && !b.throttled) api.brief.event(b.id, 'refreshed').catch(() => {})
    } catch {
      setState((s) => (s === 'ready' ? s : 'unavailable'))
    }
  }, [])

  useEffect(() => { load(false); return () => stopSpeaking.current() }, [load])

  if (state === 'loading') {
    return (
      <div aria-busy="true" style={{ padding: 8 }}>
        {[70, 90, 55].map((w, i) => (
          <div key={i} style={{ height: 12, width: `${w}%`, margin: '14px 0', borderRadius: 'var(--r-ctl)', background: 'var(--color-n200)' }} />
        ))}
      </div>
    )
  }
  if (state === 'unavailable' || !brief) return <>{fallback ?? null}</>

  const toggle = (item: BriefItem) => {
    setOpen(open === item.id ? null : item.id)
    if (!opened.current.has(item.id)) { opened.current.add(item.id); note('item_opened', item.id) }
  }
  const dismiss = (id: string) => { setGone(new Set(gone).add(id)); note('dismissed', id) }
  const addTask = async (id: string) => {
    setBusy(id)
    try {
      const t = await api.brief.taskFromItem(brief.id, id)
      setAdded((a) => ({ ...a, [id]: t.title }))
    } catch { /* the button stays; nothing was created */ } finally { setBusy(null) }
  }
  const listen = () => {
    if (speaking) { stopSpeaking.current(); setSpeaking(false); return }
    setSpeaking(true)
    note('listened')
    stopSpeaking.current = speak(brief.speech, { onEnd: () => setSpeaking(false), onError: () => setSpeaking(false) })
  }
  const addRepo = async () => {
    setRepoError(null)
    try {
      const cur = await api.brief.sources()
      await api.brief.setSources([...cur.repos, repoPath.trim()])
      setRepoPath('')
      await load(true)
    } catch (e) {
      const raw = e instanceof Error ? e.message : ''
      try { setRepoError(JSON.parse(raw).detail || raw) } catch { setRepoError(raw || 'Could not add that folder.') }
    }
  }

  const needs = brief.sections.find((s) => s.key === 'needs')?.items.filter((i) => !gone.has(i.id)) ?? []
  const context = brief.sections.filter((s) => s.key !== 'needs').flatMap((s) => s.items).filter((i) => !gone.has(i.id))
  const next = brief.next_actions.filter((a) => !gone.has(a.id))
  const day = new Date(brief.brief_date + 'T12:00:00')
  const dateReadout = `${day.toLocaleDateString('en-US', { weekday: 'short' })} ${String(day.getDate()).padStart(2, '0')} ${day.toLocaleDateString('en-US', { month: 'short' })}`.toUpperCase()
  const askForRepo = brief.coverage.local_repos_enabled && (brief.coverage.repos_read?.length ?? 0) === 0

  return (
    <section aria-label="Today's brief" style={{ padding: '4px 4px 8px', color: 'var(--color-ink)' }}>
      <header style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
        <div style={{ flex: 1, minWidth: 0, display: 'flex', alignItems: 'baseline', gap: 12 }}>
          <span className="legend" style={{ color: 'var(--color-ink)' }}>Today</span>
          <span className="readout" style={{ color: 'var(--color-n600)' }}>{dateReadout}</span>
        </div>
        <IconButton label={speaking ? 'Stop reading' : 'Read it to me'} onClick={listen}>
          <svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round">
            <path d="M2.5 6v4h2.5L8.5 13V3L5 6H2.5z" />{speaking ? <path d="M11 5.5a3.5 3.5 0 010 5M12.8 3.8a6 6 0 010 8.4" /> : <path d="M11 6a3 3 0 010 4" />}
          </svg>
        </IconButton>
        <IconButton label="Refresh the brief" onClick={() => load(true)}>
          <svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" strokeLinejoin="round">
            <path d="M13 8a5 5 0 11-1.6-3.7M13 2.5v3h-3" />
          </svg>
        </IconButton>
      </header>

      <p style={{ fontFamily: 'var(--font-label)', fontSize: 28, lineHeight: '32px', fontWeight: 600, margin: '8px 0 12px', letterSpacing: '0' }}>
        {brief.headline}
      </p>

      {next.length > 0 && (
        <div style={{ marginBottom: 16 }}>
          <Legend title="Do next" count={next.length} />
          <ol style={{ listStyle: 'none', margin: 0, padding: 0 }}>
            {next.map((a, i) => (
              <li key={a.id} style={{ display: 'flex', gap: 16, padding: '10px 0', alignItems: 'center', borderTop: i ? '1px solid var(--rule)' : 'none' }}>
                <span className="readout" style={{ width: 32, height: 32, border: '1px solid var(--rule-strong)', borderRadius: 'var(--r-ctl)',
                  color: 'var(--color-ink)', display: 'inline-flex', alignItems: 'center', justifyContent: 'center', flexShrink: 0 }}>
                  {String(i + 1).padStart(2, '0')}
                </span>
                <div style={{ flex: 1, minWidth: 0 }}>
                  <div style={{ fontSize: 17, fontWeight: 500, lineHeight: '24px' }}>{a.text}</div>
                  {a.why && <div className="readout" style={{ ...muted, marginTop: 2 }}>{a.why}</div>}
                </div>
                <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexShrink: 0 }}>
                  {a.action && (added[a.id]
                    ? <span className="legend" style={{ color: 'var(--color-arc-cyan)' }}>Added to your tasks</span>
                    : <SmallButton primary disabled={busy === a.id} onClick={() => addTask(a.id)}>{busy === a.id ? 'Adding…' : 'Add as task'}</SmallButton>)}
                  <SmallButton onClick={() => dismiss(a.id)}>Not now</SmallButton>
                </div>
              </li>
            ))}
          </ol>
        </div>
      )}

      {needs.length > 0 && (
        <div style={{ marginBottom: 16 }}>
          <Legend title="Needs you" count={needs.length} />
          {needs.map((it) => <Row key={it.id} item={it} open={open === it.id} onToggle={() => toggle(it)} added={added[it.id]} busy={busy === it.id} onAdd={() => addTask(it.id)} />)}
        </div>
      )}

      {brief.setup.length > 0 && (
        <div style={{ marginBottom: 16 }}>
          <Legend title="To get started" count={brief.setup.length} />
          {brief.setup.map((s, i) => (
            <div key={s.id} style={{ padding: '12px 0', borderTop: i ? '1px solid var(--rule)' : 'none' }}>
              <div style={{ fontSize: 15, fontWeight: 500, lineHeight: '24px' }}>{s.text}</div>
              <div className="readout" style={{ ...muted, marginTop: 2 }}>{s.why}</div>
            </div>
          ))}
        </div>
      )}

      {askForRepo && (
        <div style={{ margin: '8px 0 12px' }}>
          <div style={{ display: 'flex', gap: 8 }}>
            <input
              value={repoPath} onChange={(e) => setRepoPath(e.target.value)} aria-label="Path to a git repository"
              placeholder="Path to a repo folder, e.g. C:\code\my-project"
              onKeyDown={(e) => { if (e.key === 'Enter' && repoPath.trim()) addRepo() }}
              style={{ flex: 1, minWidth: 0, padding: '8px 12px', fontFamily: 'var(--font-data)', fontSize: 12, lineHeight: '16px',
                borderRadius: 'var(--r-ctl)', background: 'transparent', border: '1px solid var(--rule-strong)', color: 'var(--color-ink)' }}
            />
            <SmallButton primary disabled={!repoPath.trim()} onClick={addRepo}>Add</SmallButton>
          </div>
          {repoError && <div role="alert" className="readout" style={{ color: 'var(--color-signal)', marginTop: 6 }}>{repoError}</div>}
        </div>
      )}

      {context.length > 0 && (
        <div style={{ marginBottom: 16 }}>
          <button type="button" onClick={() => setMore(!more)} aria-expanded={more} className="legend"
            style={{ background: 'none', border: 'none', padding: '4px 0', cursor: 'pointer' }}>
            {more ? '− Hide' : '+ Show'} what else I noticed ({context.length})
          </button>
          {more && context.map((it) => <Row key={it.id} item={it} open={open === it.id} onToggle={() => toggle(it)} added={added[it.id]} busy={busy === it.id} onAdd={() => addTask(it.id)} />)}
        </div>
      )}

      <footer style={{ borderTop: '1px solid var(--rule)', paddingTop: 10, marginTop: 4, display: 'grid',
        gridTemplateColumns: '88px 1fr', columnGap: 12, rowGap: 4 }}>
        <span className="legend">Read</span>
        <span className="readout" style={muted}>{brief.coverage.sources.join(' · ')}</span>
        {brief.coverage.not_connected.length > 0 && <>
          <span className="legend">Not read</span>
          <span className="readout" style={muted}>{brief.coverage.not_connected.join('; ')}</span>
        </>}
        {(brief.coverage.repos_unreadable?.length ?? 0) > 0 && <>
          <span className="legend">Unreadable</span>
          <span className="readout" style={muted}>{brief.coverage.repos_unreadable!.join(', ')}</span>
        </>}
        <span className="legend">Written by</span>
        <span className="readout" style={muted}>{brief.generated_by === 'llm' ? 'H3RO, checked against these facts' : 'rules, not a model'}</span>
      </footer>
    </section>
  )
}

function Row({ item, open, onToggle, added, busy, onAdd }: {
  item: BriefItem; open: boolean; onToggle: () => void; added?: string; busy?: boolean; onAdd: () => void
}) {
  const sev = SEVERITY[item.severity]
  return (
    <div style={{ borderTop: '1px solid var(--rule)' }}>
      <button
        type="button" onClick={onToggle} aria-expanded={open}
        style={{ display: 'grid', gridTemplateColumns: '6px 1fr 96px', columnGap: 16, width: '100%', textAlign: 'left',
          background: 'none', border: 'none', padding: '6px 0', cursor: 'pointer', color: 'var(--color-ink)', alignItems: 'start' }}
      >
        <span className="led" aria-label={sev.label} title={sev.label} style={{ background: sev.color, marginTop: 9 }} />
        <span style={{ fontSize: 15, lineHeight: '24px', fontWeight: 500 }}>{item.text}</span>
        <span className="legend" style={{ textAlign: 'right', marginTop: 4, color: item.severity === 'high' ? 'var(--color-signal)' : undefined }}>
          {kindLabel(item.kind)}
        </span>
      </button>
      {open && (
        <div style={{ margin: '0 0 16px 22px' }}>
          {item.detail && <div className="readout" style={{ ...muted, marginBottom: 8 }}>{item.detail}</div>}
          <div className="legend" style={{ marginBottom: 8 }}>Where this comes from</div>
          <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
            {item.evidence.length === 0 && <span className="readout" style={muted}>the rows in your workspace</span>}
            {item.evidence.map((e, i) => {
              const short = e.ref.length > 14 && /^[0-9a-f-]{20,}$/i.test(e.ref) ? e.ref.slice(0, 8) + '…' : e.ref
              // A receipt says WHAT it is. Evidence without a title (older stored briefs) keeps the compact chip.
              if (!e.title) {
                return (
                  <span key={i} className="readout" style={{ alignSelf: 'flex-start', padding: '2px 8px', borderRadius: 'var(--r-ctl)',
                    border: '1px solid var(--rule)', color: 'var(--color-n600)' }}>
                    {e.label}: {short}
                  </span>
                )
              }
              return (
                <div key={i} style={{ padding: '8px 12px', background: 'var(--panel-fill-3)', border: '1px solid var(--rule)',
                  borderLeft: '2px solid var(--color-signal)', borderRadius: 'var(--r-ctl)' }}>
                  <div style={{ fontSize: 15, fontWeight: 600, lineHeight: '24px', color: 'var(--color-ink)' }}>{e.title}</div>
                  {e.detail && <div className="readout" style={{ ...muted, marginTop: 2 }}>{e.detail}</div>}
                  <div className="readout" style={{ marginTop: 6, fontSize: 11, opacity: 0.65 }}>
                    {e.label} · {short}
                  </div>
                </div>
              )
            })}
          </div>
          {item.action && (
            <div style={{ marginTop: 12 }}>
              {added
                ? <span className="legend" style={{ color: 'var(--color-arc-cyan)' }}>Added to your tasks</span>
                : <SmallButton primary disabled={busy} onClick={onAdd}>{busy ? 'Adding…' : 'Add as task'}</SmallButton>}
            </div>
          )}
        </div>
      )}
    </div>
  )
}
