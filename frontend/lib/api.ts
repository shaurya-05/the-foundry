import { API_URL } from '@/lib/config'

function getAuthHeader(): Record<string, string> {
  if (typeof window === 'undefined') return {}
  const token = localStorage.getItem('foundry_token')
  return token ? { Authorization: `Bearer ${token}` } : {}
}

/** Extract workspace_id from the stored JWT payload. Falls back to empty string. */
function getWorkspaceId(): string {
  if (typeof window === 'undefined') return ''
  const token = localStorage.getItem('foundry_token')
  if (!token) return ''
  try {
    const payload = JSON.parse(atob(token.split('.')[1]))
    return payload.workspace_id || ''
  } catch {
    return ''
  }
}

async function req<T>(path: string, options?: RequestInit): Promise<T> {
  let res = await fetch(`${API_URL}${path}`, {
    headers: { 'Content-Type': 'application/json', ...getAuthHeader(), ...options?.headers },
    ...options,
  })

  // Auto-refresh token on 401 and retry once
  if (res.status === 401) {
    const refreshToken = typeof window !== 'undefined' ? localStorage.getItem('foundry_refresh_token') : null
    if (refreshToken) {
      try {
        const refreshRes = await fetch(`${API_URL}/api/auth/refresh`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ refresh_token: refreshToken }),
        })
        if (refreshRes.ok) {
          const data = await refreshRes.json()
          localStorage.setItem('foundry_token', data.access_token)
          // Retry original request with new token
          res = await fetch(`${API_URL}${path}`, {
            headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${data.access_token}`, ...options?.headers },
            ...options,
          })
        }
      } catch { /* refresh failed, will throw below */ }
    }
  }

  if (!res.ok) {
    const err = await res.text()
    throw new Error(err || `HTTP ${res.status}`)
  }
  return res.json()
}

// ─── Knowledge ───────────────────────────────────────────────────────────────
export const api = {
  access: {
    me: () => req<AccessMe>('/api/access/me'),
  },
  observability: {
    summary: (hours = 24) => req<ObsSummary>(`/api/observability/summary?hours=${hours}`),
    traces: (limit = 50, onlyErrors = false) =>
      req<{ traces: ObsTrace[] }>(`/api/observability/traces?limit=${limit}&only_errors=${onlyErrors}`),
    trace: (id: string) => req<ObsTraceDetail>(`/api/observability/traces/${id}`),
    metrics: (hours = 24) =>
      req<{ window_hours: number; metrics: Record<string, ObsMetricRow[]> }>(`/api/observability/metrics?hours=${hours}`),
  },
  knowledge: {
    list: () => req<KnowledgeItem[]>('/api/knowledge'),
    create: (data: KnowledgeCreate) => req<KnowledgeItem>('/api/knowledge', { method: 'POST', body: JSON.stringify(data) }),
    delete: (id: string) => req('/api/knowledge/' + id, { method: 'DELETE' }),
    search: (q: string, type?: string) => req<KnowledgeItem[]>(`/api/knowledge/search?q=${encodeURIComponent(q)}${type ? `&type=${type}` : ''}`),
  },
  projects: {
    list: () => req<Project[]>('/api/projects'),
    create: (data: { title: string }) => req<Project>('/api/projects', { method: 'POST', body: JSON.stringify(data) }),
    update: (id: string, data: Partial<Project>) => req<Project>('/api/projects/' + id, { method: 'PATCH', body: JSON.stringify(data) }),
    delete: (id: string) => req('/api/projects/' + id, { method: 'DELETE' }),
    related: (id: string) => req<RelatedItems>('/api/projects/' + id + '/related', { method: 'POST' }),
    export: (id: string) => req<{ title: string; status: string; plan: string; notes: string; tasks: { title: string; status: string; description: string; priority: string }[]; created_at: string }>('/api/projects/' + id + '/export'),
  },
  copilot: {
    history: (projectId?: string) => req<{ id: string; role: string; content: string; created_at: string }[]>('/api/copilot/history' + (projectId ? `?project_id=${projectId}` : '')),
  },
  tasks: {
    list: (params?: { project_id?: string; status?: string }) => {
      const qs = new URLSearchParams(params as Record<string, string>).toString()
      return req<Task[]>('/api/tasks' + (qs ? '?' + qs : ''))
    },
    create: (data: TaskCreate) => req<Task>('/api/tasks', { method: 'POST', body: JSON.stringify(data) }),
    update: (id: string, data: Partial<Task>) => req<Task>('/api/tasks/' + id, { method: 'PATCH', body: JSON.stringify(data) }),
    delete: (id: string) => req('/api/tasks/' + id, { method: 'DELETE' }),
    myTasks: () => req<Task[]>('/api/tasks/my'),
  },
  agents: {
    pipelines: () => Promise.resolve(PIPELINE_DEFS),
    getRunStatus: (runId: string) => req(`/api/agents/pipeline/${runId}`),
    suggest: (taskTitle: string, taskDescription?: string) =>
      req<{ suggested_agent: string; suggested_agent_name: string; confidence: string }>(`/api/agents/suggest?task_title=${encodeURIComponent(taskTitle)}&task_description=${encodeURIComponent(taskDescription || '')}`),
  },
  analytics: {
    velocity: () => req<{ completed_this_week: number; completed_last_week: number; created_this_week: number; created_last_week: number; velocity_ratio: number; trend: string }>('/api/analytics/velocity'),
    health: () => req<{ project_id: string; title: string; total_tasks: number; completed: number; blocked: number; overdue: number; health_score: number; health_label: string }[]>('/api/analytics/health'),
    attention: () => req<{ type: string; title: string; detail: string; entity_id: string; entity_type: string; severity: string }[]>('/api/analytics/attention'),
  },
  context: {
    insights: () => req<{ insights: string }>('/api/context/insights'),
    connections: () => req<{ connections: GraphConnection[] }>('/api/context/connections'),
    timeline: (limit = 50) => req<{ events: ActivityEvent[] }>(`/api/context/timeline?limit=${limit}`),
  },
  notifications: {
    list: () => req<AppNotification[]>('/api/notifications'),
    markRead: (id: string) => req('/api/notifications/' + id + '/read', { method: 'PATCH' }),
    markAllRead: () => req('/api/notifications/read-all', { method: 'PATCH' }),
    delete: (id: string) => req('/api/notifications/' + id, { method: 'DELETE' }),
  },
  watches: {
    list: () => req<WatchItem[]>('/api/watches'),
    notices: () => req<WatchNotice[]>('/api/watches/notices'),
    dismissNotice: (id: string) => req<{ ok: boolean }>('/api/watches/notices/' + id + '/dismiss', { method: 'POST' }),
    runCheck: (force = true) => req<{ checked: { id: string; status: string; notice?: string | null }[]; interval_s: number }>(
      `/api/watches/run-check?force=${force ? 'true' : 'false'}`,
      { method: 'POST' },
    ),
  },
  brief: {
    today: (refresh = false) =>
      req<Brief>(`/api/brief/today?refresh=${refresh ? 'true' : 'false'}&date=${localDateISO()}`),
    event: (id: string, event_type: BriefEventType, item_id?: string) =>
      req<{ ok: boolean }>(`/api/brief/${id}/events`, { method: 'POST', body: JSON.stringify({ event_type, item_id }) }),
    taskFromItem: (id: string, itemId: string) =>
      req<{ id: string; title: string; status: string; priority: string }>(
        `/api/brief/${id}/items/${encodeURIComponent(itemId)}/task`, { method: 'POST' }),
    sources: () => req<BriefSources>('/api/brief/sources'),
    setSources: (repos: string[]) =>
      req<BriefSources>('/api/brief/sources', { method: 'PUT', body: JSON.stringify({ repos }) }),
  },
  command: {
    parse: (raw_input: string) => req<ParsedCommand>('/api/command/parse', { method: 'POST', body: JSON.stringify({ raw_input }) }),
    history: () => req('/api/command/history'),
  },
  blueprint: {
    get: (workspaceId?: string) => {
      const wsId = workspaceId || getWorkspaceId()
      return req<{ nodes: BlueprintNode[]; edges: unknown[]; updated_at: string | null }>(`/api/blueprint?workspace_id=${wsId}`)
    },
    save: (nodes: BlueprintNode[], edges: unknown[] = [], workspaceId?: string) => {
      const wsId = workspaceId || getWorkspaceId()
      return req<{ ok: boolean; updated_at: string }>(`/api/blueprint?workspace_id=${wsId}`, {
        method: 'PATCH',
        body: JSON.stringify({ nodes, edges }),
      })
    },
    broadcastOp: (opType: string, payload: Record<string, unknown>, workspaceId?: string) => {
      const wsId = workspaceId || getWorkspaceId()
      return req<{ ok: boolean }>(`/api/blueprint/op?workspace_id=${wsId}`, {
        method: 'POST',
        body: JSON.stringify({ op_type: opType, payload }),
      })
    },
  },
  workspace: {
    members: (workspaceId?: string) => {
      const wsId = workspaceId || getWorkspaceId()
      return req<{ members: WorkspaceMember[] }>(`/api/workspace/members?workspace_id=${wsId}`)
    },
    invite: (email: string, role = 'member', workspaceId?: string) => {
      const wsId = workspaceId || getWorkspaceId()
      return req<{ id: string; token: string; invite_url: string; expires_at: string }>(
        `/api/workspace/invite?workspace_id=${wsId}`,
        { method: 'POST', body: JSON.stringify({ email, role }) },
      )
    },
    join: (token: string) =>
      req<{ user_id: string; workspace_id: string; role: string }>('/api/workspace/join', { method: 'POST', body: JSON.stringify({ token }) }),
    updateMemberRole: (userId: string, role: string) =>
      req<{ ok: boolean }>(`/api/workspace/members/${userId}/role`, { method: 'PATCH', body: JSON.stringify({ role }) }),
    removeMember: (userId: string) =>
      req<{ ok: boolean }>(`/api/workspace/members/${userId}`, { method: 'DELETE' }),
    setProjectVisibility: (id: string, visibility: string, clearanceLevel?: number) =>
      req<{ id: string; visibility: string; clearance_level: number }>(
        `/api/workspace/projects/${id}/visibility`,
        { method: 'PATCH', body: JSON.stringify({ visibility, clearance_level: clearanceLevel }) },
      ),
    setKnowledgeVisibility: (id: string, visibility: string) =>
      req<{ id: string; visibility: string }>(
        `/api/workspace/knowledge/${id}/visibility`,
        { method: 'PATCH', body: JSON.stringify({ visibility }) },
      ),
  },
}

// ─── Streaming URLs ──────────────────────────────────────────────────────────
export function streamUrl(path: string) {
  return `${API_URL}${path}`
}

// ─── Types ───────────────────────────────────────────────────────────────────
export interface KnowledgeItem {
  id: string
  title: string
  content: string
  summary?: string
  type: string
  tags?: string[]
  source_url?: string
  visibility: 'private' | 'team' | 'public'
  created_at: string
}

export interface KnowledgeCreate {
  title: string
  content: string
  type: string
  tags?: string[]
  source_url?: string
}

export interface Project {
  id: string
  title: string
  plan?: string
  notes?: string
  status: string
  visibility: 'private' | 'team' | 'public'
  clearance_level: number
  created_at: string
}

export interface Idea {
  id: string
  domains: string
  content: string
  visibility: 'private' | 'team' | 'public'
  clearance_level: number
  created_at: string
}

// ─── Daily brief ─────────────────────────────────────────────────────────────
export type BriefEventType = 'viewed' | 'item_opened' | 'task_created' | 'dismissed' | 'listened' | 'refreshed'
export interface BriefEvidence { label: string; ref: string; title?: string; detail?: string }
export interface BriefAction { type: string; title: string; priority?: string }
export interface BriefItem {
  id: string; kind: string; severity: 'high' | 'medium' | 'low' | 'info'
  text: string; detail: string; label: string; evidence: BriefEvidence[]; action: BriefAction | null
}
export interface BriefNext { id: string; text: string; why: string; signal_ids: string[]; action: BriefAction | null }
export interface BriefSection { key: 'needs' | 'moving' | 'remembered'; title: string; items: BriefItem[] }
export interface Brief {
  id: string; brief_date: string; created_at: string; headline: string; speech: string
  next_actions: BriefNext[]; sections: BriefSection[]; setup: { id: string; text: string; why: string }[]
  coverage: { sources: string[]; not_connected: string[]; repos_read?: string[]; repos_unreadable?: string[]; local_repos_enabled?: boolean }
  generated_by: 'deterministic' | 'llm'; throttled: boolean
}
export interface BriefSources { repos: string[]; local_repos_enabled: boolean; env_repos: string[] }

/** The user's own calendar day. The server accepts it within one day of UTC. */
export function localDateISO(): string {
  const d = new Date()
  const p = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`
}

export interface Task {
  id: string
  title: string
  description?: string
  status: string
  priority: string
  project_id?: string
  due_date?: string
  source: string
  created_at: string
  updated_at: string
}

export interface TaskCreate {
  title: string
  description?: string
  status?: string
  priority?: string
  project_id?: string
  due_date?: string
  source?: string
}

export interface GraphConnection {
  from_type: string
  from_id: string
  from_title: string
  rel_type: string
  score: number
  to_type: string
  to_id: string
  to_title: string
}

export interface ActivityEvent {
  id: string
  type: string
  title: string
  detail?: string
  entity_type?: string
  entity_id?: string
  created_at: string
}

export interface AppNotification {
  id: string
  type: string
  title: string
  body?: string
  read: boolean
  created_at: string
}

export interface WatchNotice {
  id: string
  query: string
  pending_notice: string
  notice_at: string | null
  created_at: string | null
}

export interface WatchItem {
  id: string
  query: string
  created_at: string | null
  last_checked_at: string | null
  pending_notice: string | null
  notice_at: string | null
  cancelled_at: string | null
}

export interface ParsedCommand {
  type: string
  path?: string
  param?: string
  raw: string
}

export interface RelatedItems {
  knowledge: { id: string; title: string; summary?: string; type: string }[]
  tasks: { id: string; title: string; status: string }[]
}

export interface BlueprintNode {
  id: string
  type: string
  title: string
  body?: string
  x: number
  y: number
  visibility: 'private' | 'team' | 'public'
}

export interface WorkspaceMember {
  id: string
  user_id: string
  email: string
  role: string
  joined_at: string
}

// ─── Pipeline definitions (client-side) ─────────────────────────────────────
export const PIPELINE_DEFS = [
  {
    id: 'deep_recon',
    name: 'Deep Recon',
    description: 'Research → Architecture. Deep technical analysis.',
    steps: ['Field Analyst', 'Systems Architect'],
    accent: '#3ABEFF',
  },
  {
    id: 'launch_readiness',
    name: 'Launch Readiness',
    description: 'Market sizing → Startup strategy. Full business validation.',
    steps: ['Market Scout', 'Launch Strategist'],
    accent: '#38D37A',
  },
  {
    id: 'full_forge',
    name: 'Full Forge Run',
    description: 'All 4 crew in sequence. Maximum intelligence depth.',
    steps: ['Field Analyst', 'Systems Architect', 'Market Scout', 'Launch Strategist'],
    accent: '#FF3B3B',
  },
  {
    id: 'blueprint_design',
    name: 'Blueprint Design',
    description: 'Architecture → Market fit. Design-first approach.',
    steps: ['Systems Architect', 'Market Scout'],
    accent: '#A78BFA',
  },
]

// ─── Observability (Stage 2) ─────────────────────────────────────────────────
export interface AccessMe {
  user_id: string
  workspace_id: string
  email: string
  permissions: string[]
  teams: { team_id: string; team_name: string; role_name: string }[]
}

export interface ObsTrace {
  trace_id: string
  started_at: string
  span_count: number
  error_count: number
  duration_ms: number | null
  root_name: string | null
  root_service: string | null
}

export interface ObsSpan {
  span_id: string
  parent_span_id: string | null
  service: string
  name: string
  started_at: string
  duration_ms: number | null
  status: string
  error: string | null
  attributes: Record<string, unknown>
  children: ObsSpan[]
}

export interface ObsTraceDetail {
  trace_id: string
  span_count: number
  root_count: number
  disconnected: boolean
  roots: ObsSpan[]
}

export interface ObsMetricRow {
  labels: Record<string, string | number>
  samples: number
  avg: number | null
  min: number | null
  max: number | null
}

export interface ObsSummary {
  window_hours: number
  spans: number
  traces: number
  errors: number
  slowest: { service: string; name: string; calls: number; avg_ms: number | null; max_ms: number | null }[]
  circuit_breakers: { connector: string; state: string; recent_failures?: number; cooldown_remaining_s?: number }[]
  retention: { policy_days: number; oldest_span: string | null; total_spans_all_workspaces: number }
}
