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
 */

const SEVERITY: Record<BriefItem['severity'], { color: string; label: string }> = {
  high: { color: 'var(--color-signal)', label: 'Needs you now' },
  medium: { color: 'var(--color-arc-cyan-deep)', label: 'Worth your attention' },
  low: { color: 'var(--color-n400)', label: 'Low priority' },
  info: { color: 'var(--color-n300)', label: 'For context' },
}

const muted = { color: 'var(--color-n600)' } as const

function IconButton({ label, onClick, children, disabled }: {
  label: string; onClick: () => void; children: ReactNode; disabled?: boolean
}) {
  return (
    <button
      type="button" aria-label={label} title={label} onClick={onClick} disabled={disabled}
      style={{
        width: 30, height: 30, display: 'inline-flex', alignItems: 'center', justifyContent: 'center',
        background: 'transparent', border: 'none', borderRadius: 8, cursor: disabled ? 'default' : 'pointer',
        color: 'var(--color-n600)', opacity: disabled ? 0.4 : 1,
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
        padding: '5px 11px', fontSize: 12, fontWeight: 600, borderRadius: 8, cursor: disabled ? 'default' : 'pointer',
        border: primary ? 'none' : '1px solid var(--border-strong)',
        background: primary ? 'var(--color-arc-cyan)' : 'transparent',
        color: primary ? '#fff' : 'var(--color-ink)', opacity: disabled ? 0.55 : 1,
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
          <div key={i} style={{ height: 12, width: `${w}%`, margin: '14px 0', borderRadius: 6, background: 'var(--color-n200)' }} />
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
  const date = new Date(brief.brief_date + 'T12:00:00').toLocaleDateString(undefined, { weekday: 'long', month: 'long', day: 'numeric' })
  const askForRepo = brief.coverage.local_repos_enabled && (brief.coverage.repos_read?.length ?? 0) === 0

  return (
    <section aria-label="Today's brief" style={{ padding: '2px 4px 8px', color: 'var(--color-ink)' }}>
      <header style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
        <div style={{ flex: 1, minWidth: 0 }}>
          <div style={{ fontSize: 13, fontWeight: 600 }}>Today</div>
          <div style={{ fontSize: 12, ...muted }}>{date}</div>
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

      <p style={{ fontSize: 17, lineHeight: 1.4, fontWeight: 500, margin: '10px 0 14px', letterSpacing: '-0.01em' }}>{brief.headline}</p>

      {next.length > 0 && (
        <div style={{ marginBottom: 16 }}>
          <div style={{ fontSize: 12, fontWeight: 600, ...muted, marginBottom: 6 }}>Do next</div>
          <ol style={{ listStyle: 'none', margin: 0, padding: 0 }}>
            {next.map((a, i) => (
              <li key={a.id} style={{ display: 'flex', gap: 10, padding: '9px 0', borderTop: i ? '1px solid var(--border)' : 'none' }}>
                <span style={{ width: 20, height: 20, borderRadius: 10, background: 'var(--color-arc-soft)', color: 'var(--color-arc-cyan-deep)',
                  fontSize: 11, fontWeight: 700, display: 'inline-flex', alignItems: 'center', justifyContent: 'center', flexShrink: 0, marginTop: 1 }}>{i + 1}</span>
                <div style={{ flex: 1, minWidth: 0 }}>
                  <div style={{ fontSize: 14, fontWeight: 500, lineHeight: 1.35 }}>{a.text}</div>
                  {a.why && <div style={{ fontSize: 12, ...muted, marginTop: 2 }}>{a.why}</div>}
                  <div style={{ display: 'flex', gap: 8, marginTop: 7, alignItems: 'center' }}>
                    {a.action && (added[a.id]
                      ? <span style={{ fontSize: 12, color: 'var(--color-arc-cyan-deep)', fontWeight: 600 }}>Added to your tasks</span>
                      : <SmallButton primary disabled={busy === a.id} onClick={() => addTask(a.id)}>{busy === a.id ? 'Adding…' : 'Add as task'}</SmallButton>)}
                    <SmallButton onClick={() => dismiss(a.id)}>Not now</SmallButton>
                  </div>
                </div>
              </li>
            ))}
          </ol>
        </div>
      )}

      {needs.length > 0 && (
        <div style={{ marginBottom: 12 }}>
          <div style={{ fontSize: 12, fontWeight: 600, ...muted, marginBottom: 4 }}>Needs you</div>
          {needs.map((it) => <Row key={it.id} item={it} open={open === it.id} onToggle={() => toggle(it)} added={added[it.id]} busy={busy === it.id} onAdd={() => addTask(it.id)} />)}
        </div>
      )}

      {brief.setup.length > 0 && (
        <div style={{ marginBottom: 12 }}>
          <div style={{ fontSize: 12, fontWeight: 600, ...muted, marginBottom: 6 }}>To get started</div>
          {brief.setup.map((s) => (
            <div key={s.id} style={{ padding: '8px 0', borderTop: '1px solid var(--border)' }}>
              <div style={{ fontSize: 14, fontWeight: 500 }}>{s.text}</div>
              <div style={{ fontSize: 12, ...muted, marginTop: 2 }}>{s.why}</div>
            </div>
          ))}
        </div>
      )}

      {askForRepo && (
        <div style={{ margin: '4px 0 14px' }}>
          <div style={{ display: 'flex', gap: 8 }}>
            <input
              value={repoPath} onChange={(e) => setRepoPath(e.target.value)} aria-label="Path to a git repository"
              placeholder="Path to a repo folder, e.g. C:\code\my-project"
              onKeyDown={(e) => { if (e.key === 'Enter' && repoPath.trim()) addRepo() }}
              style={{ flex: 1, minWidth: 0, padding: '7px 10px', fontSize: 13, borderRadius: 8, background: 'transparent',
                border: '1px solid var(--border-strong)', color: 'var(--color-ink)' }}
            />
            <SmallButton primary disabled={!repoPath.trim()} onClick={addRepo}>Add</SmallButton>
          </div>
          {repoError && <div role="alert" style={{ fontSize: 12, color: 'var(--color-signal)', marginTop: 5 }}>{repoError}</div>}
        </div>
      )}

      {context.length > 0 && (
        <div style={{ marginBottom: 10 }}>
          <button type="button" onClick={() => setMore(!more)} aria-expanded={more}
            style={{ background: 'none', border: 'none', padding: 0, cursor: 'pointer', fontSize: 12, fontWeight: 600, ...muted }}>
            {more ? 'Hide' : 'Show'} what else I noticed ({context.length})
          </button>
          {more && context.map((it) => <Row key={it.id} item={it} open={open === it.id} onToggle={() => toggle(it)} added={added[it.id]} busy={busy === it.id} onAdd={() => addTask(it.id)} />)}
        </div>
      )}

      <footer style={{ fontSize: 11.5, lineHeight: 1.5, ...muted, borderTop: '1px solid var(--border)', paddingTop: 8, marginTop: 6 }}>
        <div>Based on {brief.coverage.sources.join(' · ')}. Written by {brief.generated_by === 'llm' ? 'H3RO, checked against these facts' : 'rules, not a model'}.</div>
        {brief.coverage.not_connected.length > 0 && <div>Not read: {brief.coverage.not_connected.join('; ')}.</div>}
        {(brief.coverage.repos_unreadable?.length ?? 0) > 0 && <div>Could not read: {brief.coverage.repos_unreadable!.join(', ')}.</div>}
      </footer>
    </section>
  )
}

function Row({ item, open, onToggle, added, busy, onAdd }: {
  item: BriefItem; open: boolean; onToggle: () => void; added?: string; busy?: boolean; onAdd: () => void
}) {
  const sev = SEVERITY[item.severity]
  return (
    <div style={{ borderTop: '1px solid var(--border)' }}>
      <button
        type="button" onClick={onToggle} aria-expanded={open}
        style={{ display: 'flex', gap: 10, width: '100%', textAlign: 'left', background: 'none', border: 'none', padding: '9px 0',
          cursor: 'pointer', color: 'var(--color-ink)', alignItems: 'flex-start' }}
      >
        <span aria-label={sev.label} title={sev.label}
          style={{ width: 8, height: 8, borderRadius: 4, background: sev.color, marginTop: 6, flexShrink: 0 }} />
        <span style={{ flex: 1, fontSize: 13.5, lineHeight: 1.4 }}>{item.text}</span>
      </button>
      {open && (
        <div style={{ margin: '0 0 10px 18px', fontSize: 12, ...muted }}>
          {item.detail && <div style={{ marginBottom: 4 }}>{item.detail}</div>}
          <div>Where this comes from:</div>
          <div style={{ display: 'flex', flexDirection: 'column', gap: 6, marginTop: 4 }}>
            {item.evidence.length === 0 && <span>the rows in your workspace</span>}
            {item.evidence.map((e, i) => {
              const short = e.ref.length > 14 && /^[0-9a-f-]{20,}$/i.test(e.ref) ? e.ref.slice(0, 8) + '…' : e.ref
              // A receipt says WHAT it is. Evidence without a title (older stored briefs) keeps the compact chip.
              if (!e.title) {
                return (
                  <span key={i} style={{ alignSelf: 'flex-start', padding: '2px 8px', borderRadius: 6, background: 'var(--color-n200)', fontFamily: 'ui-monospace, monospace', fontSize: 11 }}>
                    {e.label}: {short}
                  </span>
                )
              }
              return (
                <div key={i} style={{ padding: '6px 10px', borderRadius: 8, background: 'var(--color-n200)', borderLeft: '2px solid var(--color-arc-cyan-deep)' }}>
                  <div style={{ fontSize: 12, fontWeight: 600, color: 'var(--color-ink)' }}>{e.title}</div>
                  {e.detail && <div style={{ fontSize: 11.5, marginTop: 1 }}>{e.detail}</div>}
                  <div style={{ fontFamily: 'ui-monospace, monospace', fontSize: 10.5, marginTop: 3, opacity: 0.7 }}>
                    {e.label} · {short}
                  </div>
                </div>
              )
            })}
          </div>
          {item.action && (
            <div style={{ marginTop: 9 }}>
              {added
                ? <span style={{ fontSize: 12, color: 'var(--color-arc-cyan-deep)', fontWeight: 600 }}>Added to your tasks</span>
                : <SmallButton primary disabled={busy} onClick={onAdd}>{busy ? 'Adding…' : 'Add as task'}</SmallButton>}
            </div>
          )}
        </div>
      )}
    </div>
  )
}
