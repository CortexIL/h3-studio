import { screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { beforeEach, expect, test } from 'vitest'

import type { NewJobsBody } from '@/api/types'
import { renderWithProviders } from '@/test/render'
import { makeStatus } from '@/test/factories'
import { server } from '@/test/server'

import { SequencePanel } from './SequencePanel'
import { useCompose } from './composeStore'
import { defaults, scriptTemplate, parseScript, timeline } from './sequence'

beforeEach(() => {
  server.use(
    http.get('/api/status', () => HttpResponse.json(makeStatus())),
    http.get('/api/sequence/resources', () => HttpResponse.json({ pods: [] })),
  )
  useCompose.setState({ timing: defaults, sound: '', music: '', sequence: 'minute', prompt: 'red sailboat\nenters the bay', portrait: false, keepAudio: true, split: 'lines', takes: 8 })
})

test('submits one sequence despite old split, takes or duration settings', async () => {
  const sent: NewJobsBody[] = []
  server.use(
    http.post('/api/estimate', async ({ request }) => {
      const body = await request.json() as NewJobsBody
      const preview = body.sequence === 'preview'
      return HttpResponse.json({ clips: 1, renders: preview ? 2 : 6, total_minutes: 23, cost_usd: 1.02,
        continuity: 'frame', seconds: body.seconds, preset: body.preset,
        sequence_plan: preview ? [5, 5] : Array(6).fill(10),
        visible_frames: preview ? [120, 96] : Array(6).fill(240) })
    }),
    http.post('/api/jobs', async ({ request }) => {
      sent.push(await request.json() as NewJobsBody)
      return HttpResponse.json({ count: 1, created: ['j'] })
    }),
  )
  const user = userEvent.setup()
  renderWithProviders(<SequencePanel />)
  const submit = screen.getByRole('button', { name: 'Create video · 01:00' })
  await waitFor(() => expect(submit).toBeEnabled())
  await user.click(submit)
  await waitFor(() => expect(sent).toHaveLength(1))
  expect(sent[0]).toMatchObject({ count: 1, seconds: 60, mode: 't2v', preset: 'sharp', sequence: 'custom', segment_seconds: 10, continuity: 'frame', split: 'single', prompts: 'red sailboat\nenters the bay' })
  await user.selectOptions(screen.getByRole('combobox', { name: /quality/i }), 'turbo')
  expect(submit).toBeDisabled()
  expect(screen.getByText(/Quick can distort/)).toBeVisible()
  await user.click(screen.getByRole('button', { name: /Continuity test/ }))
  await user.click(screen.getByRole('button', { name: 'Portrait' }))
  const preview = screen.getByRole('button', { name: 'Create 9-second test' })
  await waitFor(() => expect(preview).toBeEnabled())
  await user.click(preview)
  await waitFor(() => expect(sent).toHaveLength(2))
  expect(sent[1]).toMatchObject({ count: 1, seconds: 9, width: 768, height: 1344, sequence: 'preview', preset: 'turbo' })
})

test('custom plans remain frame-exact with mixed durations and indexed scenes', () => {
  const long = timeline({ ...defaults, style: 'extend', duration: 600, take: 8, count: 85 }, false)
  expect(long.plan).toHaveLength(85)
  expect(long.ranges.at(-1)?.endTime).toBe('10:00')
  expect(long.visible.reduce((a,b) => a+b)).toBe(14400)
  const mixed = timeline({ ...defaults, style: 'extend', duration: 26, take: 15, lengths: [8,12], count: 2 }, false)
  expect(mixed.plan).toEqual([8,12,15])
  expect(mixed.ranges[0]).toEqual({ first: 1, end: 2, startTime: '00:00', endTime: '00:19.083' })
  expect(mixed.ranges[1]?.startTime).toBe('00:19.083')
  expect(scriptTemplate(mixed,'boat')).toContain('Scene 2 — 00:19.083 to 00:26')
  expect(parseScript('CONTINUITY | x\nMUSIC | y\nSOUND | z\nSCENE 2 | out of order', 2)).toBeNull()
})

test('edits take lengths and imports script directions into the individual scene fields', async () => {
  server.use(http.post('/api/estimate', () => HttpResponse.json({ clips: 1 })))
  const user = userEvent.setup()
  renderWithProviders(<SequencePanel />)
  await user.selectOptions(screen.getByRole('combobox', { name: 'Take length' }), '15')
  await user.click(screen.getByText('Adjust individual takes'))
  await user.selectOptions(screen.getByRole('combobox', { name: 'Take 1' }), '8')
  expect(useCompose.getState().timing.lengths.slice(0, 2)).toEqual([8, 15])
  await user.click(screen.getByText('Import script'))
  await user.click(screen.getByLabelText('Import script'))
  await user.paste('CONTINUITY | Blue boat\nMUSIC | piano\nSOUND | waves\nSCENE 1 | Leaves\nSCENE 2 | Returns')
  await user.click(screen.getByRole('button', { name: 'Replace story, sound and scenes' }))
  expect(screen.getByLabelText('Scene 1')).toHaveValue('Leaves')
  expect(screen.getByLabelText('Scene 2')).toHaveValue('Returns')
  expect(screen.getByLabelText('Music across all scenes')).toHaveValue('piano')
  expect(screen.getByLabelText('Atmosphere and voices')).toHaveValue('waves')
  expect(screen.getByLabelText('Scene count', { selector: 'input' })).toHaveValue('2')
})

test('a minute takes six renders with direct start frames', () => {
  const timing = timeline(defaults, false)
  expect(timing.visible).toEqual(Array(6).fill(240))
  expect(timing.ranges[2]?.startTime).toBe('00:40')
  expect(scriptTemplate(timing, 'boat', true)).toContain('supplied picture')
  expect(scriptTemplate(timing, 'boat')).not.toContain('22-frame overlap')
})

test('a file supplies one start frame and removing it restores text mode', async () => {
  const sent: NewJobsBody[] = []
  const key = 'uploads/u/last.frame.png'
  server.use(
    http.post('/api/estimate', () => HttpResponse.json({ renders: 6, continuity: 'frame', seconds: 60, preset: 'sharp',
      total_minutes: 20, cost_usd: 1, sequence_plan: Array(6).fill(10), visible_frames: Array(6).fill(240) })),
    http.post('/api/upload/start-frame', () => HttpResponse.json({ key })),
    http.post('/api/jobs', async ({ request }) => {
      sent.push(await request.json() as NewJobsBody)
      return HttpResponse.json({ count: 1, created: ['j'] })
    }),
  )
  const user = userEvent.setup()
  renderWithProviders(<SequencePanel />)
  const button = screen.getByRole('button', { name: 'Create video · 01:00' })
  const input = screen.getByLabelText('Image or video')
  await user.upload(input, new File(['test'], 'boat.mp4', { type: 'video/mp4' }))
  expect(await screen.findByAltText('Start frame')).toHaveAttribute('src', '/api/image/' + key)
  await waitFor(() => expect(button).toBeEnabled())
  await user.click(button)
  await waitFor(() => expect(sent).toHaveLength(1))
  expect(sent[0]).toMatchObject({ mode: 'i2v', ref_images: [key], continuity: 'frame' })
  await user.click(screen.getByRole('button', { name: 'Use text only' }))
  await user.click(button)
  await waitFor(() => expect(sent).toHaveLength(2))
  expect(sent[1]?.mode).toBe('t2v')
  expect(sent[1]?.ref_images).toBeUndefined()
  server.use(http.post('/api/upload/start-frame', () => new HttpResponse(null, { status: 400 })))
  await user.upload(input, new File(['bad'], 'bad.png', { type: 'image/png' }))
  await screen.findByText(/Could not prepare the frame/)
  expect(button).toBeDisabled()
})

test('using an archived clip requests its last frame and preserves the script', async () => {
  let query = ''
  server.use(
    http.post('/api/estimate', () => HttpResponse.json({ clips: 1 })),
    http.get('/api/archive', () => HttpResponse.json({
      clips: [{ id: 'old', video_url: '/video', prompt: 'Paper boat' }], total: 1,
    })),
    http.post('/api/jobs/old/extend-source', ({ request }) => {
      query = new URL(request.url).search
      return HttpResponse.json({ key: 'uploads/u/start.frame.png' })
    }),
  )
  const user = userEvent.setup()
  renderWithProviders(<SequencePanel />)
  await user.click(screen.getByRole('button', { name: 'Extend an existing clip' }))
  await user.click(await screen.findByRole('button', { name: 'Continue Paper boat' }))
  await waitFor(() => expect(useCompose.getState().timing.opening).toBe('uploads/u/start.frame.png'))
  expect(query).toBe('?last_frame=true')
  expect(useCompose.getState().prompt).toMatch(/red sailboat/)
  expect(useCompose.getState().sequence).toBe('minute')
})

test('a stale Sharp quote cannot start a Quick sequence', async () => {
  server.use(http.post('/api/estimate', () => HttpResponse.json({ renders: 6, continuity: 'frame', preset: 'sharp',
    seconds: 60, total_minutes: 20, cost_usd: 1, sequence_plan: Array(6).fill(10), visible_frames: Array(6).fill(240) })))
  const user = userEvent.setup()
  renderWithProviders(<SequencePanel />)
  const submit = screen.getByRole('button', { name: 'Create video · 01:00' })
  await waitFor(() => expect(submit).toBeEnabled())
  await user.selectOptions(screen.getByRole('combobox', { name: /quality/i }), 'turbo')
  expect(await screen.findByText(/Check the server version/)).toBeVisible()
  expect(submit).toBeDisabled()
})

test('an old server cannot silently charge for a short clip', async () => {
  server.use(http.post('/api/estimate', () => HttpResponse.json({ clips: 1, cost_usd: 0.2 })))
  renderWithProviders(<SequencePanel />)
  expect(await screen.findByText(/Check the server version/)).toBeVisible()
  expect(screen.getByRole('button', { name: 'Create video · 01:00' })).toBeDisabled()
})
