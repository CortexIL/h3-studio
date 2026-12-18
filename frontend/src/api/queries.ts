import { keepPreviousData, useInfiniteQuery, useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useRef } from 'react'

import { useProjectId } from '@/features/projects/useProjectId'

import { request, withProject } from './client'
import { keys } from './keys'
import type {
  AdminActivity,
  AdminStatus,
  AdminUser,
  ArchivePage,
  Estimate,
  Job,
  JobsPage,
  KeyState,
  Me,
  NewJobsBody,
  Project,
  ProjectSummary,
  Run,
  Status,
} from './types'

/** How much of the feed the studio asks for at first, and how much each press
 *  of "load more" adds. The server has its own, larger ceiling. */
export const FEED_PAGE = 300
/** The server refuses more than this, so the studio stops asking there. */
export const MAX_FEED_PAGE = 2000

export function useMe() {
  return useQuery({
    queryKey: keys.me,
    queryFn: () => request<Me>('/api/me'),
    staleTime: Infinity,
  })
}

export function useStatus() {
  return useQuery({
    queryKey: keys.status,
    queryFn: () => request<Status>('/api/status'),
    refetchInterval: 3_000,
  })
}

const isActive = (job: Job) => job.status === 'queued' || job.status === 'running'

/**
 * The feed, at a page size the caller can grow.
 *
 * One growing request rather than an infinite query: this polls every couple of
 * seconds, and an infinite query re-fetches every page it holds on each poll.
 * A bigger single page costs one request; five pages cost five, forever.
 */
export function useJobs(limit: number = FEED_PAGE) {
  const qc = useQueryClient()
  const project = useProjectId()
  const query = useQuery({
    queryKey: keys.jobList(limit, project),
    queryFn: () => request<JobsPage>(withProject(`/api/jobs?limit=${limit}`, project)),
    // Asking for more is a different query; keeping the smaller page on screen
    // until the bigger one lands stops "load more" blanking the list.
    placeholderData: keepPreviousData,
    // Poll fast only while something is actually moving.
    refetchInterval: (query) => (query.state.data?.jobs.some(isActive) ? 2_500 : 15_000),
  })
  // When a clip finishes, the Archive is out of date: mark it stale so it
  // refetches the moment someone looks at it.
  const done = query.data?.jobs.filter((j) => j.status === 'done').map((j) => j.id).join(',')
  const seen = useRef(done)
  useEffect(() => {
    if (done !== undefined && seen.current !== undefined && done !== seen.current) {
      void qc.invalidateQueries({ queryKey: keys.archiveAll })
    }
    seen.current = done
  }, [done, qc])
  return query
}

export function useJob(id: string | null) {
  return useQuery({
    queryKey: keys.job(id ?? ''),
    queryFn: () => request<Job>(`/api/jobs/${id}`),
    enabled: id !== null,
    refetchInterval: (query) => {
      const job = query.state.data
      return job && !isActive(job) ? false : 2_500
    },
  })
}

export interface ArchiveFilters {
  q?: string
  preset?: string
  mode?: string
}

function cleanFilters(filters: ArchiveFilters): ArchiveFilters {
  const out: ArchiveFilters = {}
  if (filters.q?.trim()) out.q = filters.q.trim()
  if (filters.preset) out.preset = filters.preset
  if (filters.mode) out.mode = filters.mode
  return out
}

export function useArchive(filters: ArchiveFilters) {
  const clean = cleanFilters(filters)
  const project = useProjectId()
  return useInfiniteQuery({
    queryKey: keys.archive(clean, project),
    queryFn: ({ pageParam }) => {
      const params = new URLSearchParams(clean as Record<string, string>)
      if (pageParam) params.set('cursor', pageParam)
      return request<ArchivePage>(withProject(`/api/archive?${params.toString()}`, project))
    },
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor ?? undefined,
    placeholderData: keepPreviousData,
    staleTime: 30_000,
  })
}

export function useProjects() {
  return useQuery({
    queryKey: keys.projects,
    queryFn: () => request<{ projects: ProjectSummary[] }>('/api/projects').then((r) => r.projects),
  })
}

export function useProject(id: string | undefined) {
  return useQuery({
    queryKey: keys.project(id ?? ''),
    queryFn: () => request<Project>(`/api/projects/${encodeURIComponent(id ?? '')}`),
    enabled: id !== undefined,
  })
}

/** Emails to offer in the Share box. Asked only with two or more letters,
 *  and only by someone who may add people (the server refuses anyone else). */
export function usePeopleSuggestions(projectId: string, q: string, enabled: boolean) {
  const typed = q.trim()
  return useQuery({
    queryKey: keys.peopleSuggestions(projectId, typed),
    queryFn: () =>
      request<{ people: { email: string }[] }>(
        `/api/projects/${encodeURIComponent(projectId)}/people?q=${encodeURIComponent(typed)}`,
      ),
    enabled: enabled && typed.length >= 2,
    placeholderData: keepPreviousData,
    staleTime: 30_000,
  })
}

export function useEstimate(body: NewJobsBody | null) {
  return useQuery({
    queryKey: keys.estimate(body),
    queryFn: () => request<Estimate>('/api/estimate', { method: 'POST', json: body }),
    enabled: body !== null && body.prompts.trim() !== '',
    placeholderData: keepPreviousData,
    staleTime: 5 * 60_000,
  })
}

// ---------------- admin ----------------

/** My Lab clips, newest first. Polls fast while any is still moving. */
export function useLabJobs(enabled = true) {
  return useQuery({
    queryKey: keys.lab,
    queryFn: () => request<{ jobs: Job[] }>('/api/lab/jobs'),
    enabled,
    refetchInterval: (query) => (query.state.data?.jobs.some(isActive) ? 3_000 : 20_000),
  })
}

export function useAdminUsers() {
  return useQuery({
    queryKey: keys.admin.users,
    queryFn: () => request<{ users: AdminUser[] }>('/api/admin/users'),
    refetchInterval: 30_000,
  })
}

export function useAdminActivity() {
  return useQuery({
    queryKey: keys.admin.activity,
    queryFn: () => request<AdminActivity>('/api/admin/activity'),
    // Faster than the users table and slower than the pod view: someone
    // arriving or leaving is worth seeing within a few seconds, and every
    // duration on the page is re-read from the server on each poll.
    refetchInterval: 10_000,
  })
}

export function useAdminStatus() {
  return useQuery({
    queryKey: keys.admin.status,
    queryFn: () => request<AdminStatus>('/api/admin/status'),
    refetchInterval: 5_000,
  })
}

export function useAdminRuns() {
  return useQuery({
    queryKey: keys.admin.runs,
    queryFn: () => request<{ runs: Run[]; total_cost_usd: number }>('/api/admin/runs'),
    refetchInterval: 15_000,
  })
}

export function useKeyState() {
  return useQuery({
    queryKey: keys.admin.keyState,
    queryFn: () => request<KeyState>('/api/admin/key-state'),
  })
}

export function usePromptKeyState() {
  return useQuery({
    queryKey: keys.admin.promptKeyState,
    queryFn: () => request<KeyState>('/api/admin/prompt-key-state'),
  })
}

export function useHfKeyState() {
  return useQuery({
    queryKey: keys.admin.hfKeyState,
    queryFn: () => request<KeyState>('/api/admin/hf-key-state'),
  })
}
