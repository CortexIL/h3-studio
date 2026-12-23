import { screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { afterEach, beforeEach, expect, test, vi } from 'vitest'

import type { Job } from '@/api/types'
import { renderWithProviders } from '@/test/render'
import { server } from '@/test/server'

import { TakeReview } from './TakeReview'

const job = {
  id: 'demo', status: 'running', sequence_done: 4, sequence_frames: Array(10).fill(240),
  can_make: true, can_manage: true, preset: 'turbo',
} as Job

const media = '/api/jobs/demo/takes/:n/preview'
const submit = '/api/jobs/demo/takes/2/repair'
const previews: string[] = []
beforeEach(() => {
  previews.length = 0
  URL.createObjectURL = vi.fn(() => 'blob:mock')
  URL.revokeObjectURL = vi.fn()
  server.use(http.get(media, ({ request }) => {
    previews.push(new URL(request.url).pathname + new URL(request.url).search)
    return new HttpResponse('video', { headers: { 'content-type': 'video/mp4' } })
  }))
})
afterEach(() => vi.restoreAllMocks())

test('latest take is protected and a repair needs a quote and an explicit action', async () => {
  const edits: unknown[] = [], quotes: unknown[] = []
  server.use(
    http.post('/api/estimate', async ({ request }) => {
      quotes.push(await request.json())
      return HttpResponse.json({ cost_usd: 0.08 })
    }),
    http.post(submit, async ({ request }) => {
      edits.push(await request.json())
      return HttpResponse.json({ ok: true })
    }),
  )
  const user = userEvent.setup()
  renderWithProviders(<TakeReview job={job} />)
  expect(previews).toHaveLength(0)
  await user.click(screen.getByRole('button', { name: /Watch saved/ }))
  expect(screen.getByText(/next part depends/i)).toBeInTheDocument()
  await waitFor(() => expect(previews).toContain('/api/jobs/demo/takes/4/preview'))
  await user.click(screen.getByRole('button', { name: 'Part 1' }))
  expect(screen.queryByRole('button', { name: /Repair/ })).toBeNull()
  await user.click(screen.getByRole('button', { name: 'Part 2' }))
  await user.click(screen.getByRole('button', { name: 'Repair part 2' }))
  await user.type(screen.getByRole('textbox'), 'Follow the red sailboat')
  expect(quotes).toEqual([expect.objectContaining({ seconds: 10, mode: 'flf2v', preset: 'turbo' })])
  expect(edits).toHaveLength(0)
  await user.click(await screen.findByRole('button', { name: /Render replacement/ }))
  await waitFor(() => expect(edits).toEqual([{ prompt: 'Follow the red sailboat' }]))
})

test('an imported clip or a read-only collaborator can only preview', async () => {
  const user = userEvent.setup()
  const board = Array.from({ length: 10 }, (_, i) => ({
    seconds: 10, take: 10, preset: 'sharp' as const, kind: i === 1 ? 'clip' as const : 'generate' as const,
  }))
  const { rerender } = renderWithProviders(<TakeReview job={{ ...job, sequence_board: board }} />)
  await user.click(screen.getByRole('button', { name: /Watch saved/ }))
  await user.click(screen.getByRole('button', { name: 'Part 2' }))
  expect(screen.getByText(/imported clip/i)).toBeInTheDocument()
  expect(screen.queryByRole('button', { name: /Repair/ })).toBeNull()
  rerender(<TakeReview job={{ ...job, can_manage: false }} />)
  expect(screen.queryByRole('button', { name: /Repair/ })).toBeNull()
})

test('can compare with original before assembly and restore without rendering', async () => {
  let restored = false
  server.use(http.delete(submit, () => {
    restored = true
    return HttpResponse.json({ ok: true })
  }))
  const user = userEvent.setup()
  renderWithProviders(<TakeReview job={{ ...job, sequence_fixed: [1] }} />)
  await user.click(screen.getByRole('button', { name: /Watch saved/ }))
  await user.click(screen.getByRole('button', { name: 'Part 2' }))
  await user.click(screen.getByRole('button', { name: 'Watch original' }))
  await waitFor(() => expect(previews).toContain('/api/jobs/demo/takes/2/preview?original=true'))
  await user.click(screen.getByRole('button', { name: 'Restore original' }))
  await waitFor(() => expect(restored).toBe(true))
})
