import { screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { beforeEach, expect, test } from 'vitest'

import { renderWithProviders } from '@/test/render'
import { server } from '@/test/server'

import { LabPage } from './LabPage'

let posted: unknown[] = []
const lab = (status: string, label: string, i: number) => ({
  id: `j${i}`, status, label, prompt: 'a fox in snow', mode: 't2v', preset: 'lab_vdn', seconds: 5,
  created_at: 100 + i, video_url: status === 'done' ? `/api/video/j${i}` : null, poster_url: null, error: null,
})

beforeEach(() => {
  posted = []
  server.use(
    http.get('/api/me', () => HttpResponse.json({ id: 'u1', email: 'dev@h3.local', role: 'user', is_developer: true })),
    http.get('/api/jobs', () => HttpResponse.json({ jobs: [], counts: {} })),
    http.get('/api/lab/jobs', () =>
      HttpResponse.json({ jobs: [lab('done', 'Lab 3f9c · Balanced (today)', 1), lab('queued', 'Lab 3f9c · VDN', 2)] }),
    ),
    http.post('/api/lab/compare', async ({ request }) => {
      posted.push(await request.json())
      return HttpResponse.json({ run: 'abcd', created: ['x', 'y'], seed: 1 })
    }),
  )
})

test('one run shows its versions side by side, by name', async () => {
  renderWithProviders(<LabPage />)
  expect(await screen.findByText('Test 3f9c')).toBeInTheDocument()
  expect(screen.getByText('Balanced (today)', { selector: 'figcaption span' })).toBeInTheDocument()
  expect(screen.getByText('VDN', { selector: 'figcaption span' })).toBeInTheDocument()
  expect(screen.getByText('Waiting for the GPU')).toBeInTheDocument()
})

test('a comparison sends the words and only the versions picked', async () => {
  const user = userEvent.setup()
  renderWithProviders(<LabPage />)
  const make = await screen.findByRole('button', { name: 'Make 4 clips' })
  expect(make).toBeDisabled()
  expect(screen.getByRole('button', { name: 'Sharp+', pressed: false })).toBeInTheDocument()
  await user.type(screen.getByLabelText('What should happen'), 'a fox in snow')
  await user.click(screen.getByRole('button', { name: 'Sharp', pressed: true }))
  await user.click(screen.getByRole('button', { name: 'Make 3 clips' }))
  await waitFor(() => expect(posted).toHaveLength(1))
  expect(posted[0]).toEqual({
    prompt: 'a fox in snow', image: null, seconds: 5, versions: ['balanced', 'lab_vdn', 'lab_pika'], keep_audio: true,
  })
})

test('the Sharp comparison sets 13 seconds with sound and waits for explicit submission', async () => {
  const user = userEvent.setup()
  renderWithProviders(<LabPage />)
  await user.type(await screen.findByLabelText('What should happen'), 'a fox in snow')
  await user.click(screen.getByRole('switch', { name: 'Keep the sound' }))
  await user.click(screen.getByRole('button', { name: 'Select Sharp and Sharp+' }))
  expect(screen.getByRole('button', { name: 'Sharp+', pressed: true })).toBeInTheDocument()
  expect(screen.getByRole('button', { name: 'Sharp', pressed: true })).toBeInTheDocument()
  expect(screen.getByRole('switch', { name: 'Keep the sound' })).toBeChecked()
  expect(posted).toHaveLength(0)
  await user.click(screen.getByRole('button', { name: 'Make 2 clips' }))
  await waitFor(() => expect(posted).toEqual([{
    prompt: 'a fox in snow', image: null, seconds: 13, versions: ['sharp', 'sharp_plus'], keep_audio: true,
  }]))
})

test('each completed version reports elapsed time without counting its queue wait', async () => {
  server.use(http.get('/api/lab/jobs', () => HttpResponse.json({ jobs: [
    { ...lab('done', 'Lab abcd · Sharp', 1), started_at: 500, finished_at: 657 },
    { ...lab('done', 'Lab abcd · Sharp+', 2), started_at: 700, finished_at: 791 },
  ] })))
  renderWithProviders(<LabPage />)
  expect(await screen.findByText('Start to finish · 2m 37s')).toBeInTheDocument()
  expect(screen.getByText('Start to finish · 1m 31s')).toBeInTheDocument()
})

test('someone whose Developer switch went off sees why, not the tools', async () => {
  server.use(http.get('/api/me', () => HttpResponse.json({ id: 'u1', email: 'a@h3.local', role: 'user', is_developer: false })))
  renderWithProviders(<LabPage />)
  expect(await screen.findByText('The Lab is for developers')).toBeInTheDocument()
  expect(screen.queryByRole('button', { name: /Make/ })).not.toBeInTheDocument()
})
