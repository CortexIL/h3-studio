import { fireEvent, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { beforeEach, expect, test } from 'vitest'
import { Uint8ArrayReader, Uint8ArrayWriter, ZipWriter } from '@zip.js/zip.js/index-native.js'

import type { NewJobsBody } from '@/api/types'
import { renderWithProviders } from '@/test/render'
import { makeStatus } from '@/test/factories'
import { server } from '@/test/server'
import { SequencePanel } from './SequencePanel'
import { StorySettings } from './StorySettings'
import { useCompose } from './composeStore'
import { defaults, outputSize } from './sequence'
import { parseSequenceJSON, readSequenceFile } from './sequenceFile'
import { boardTimeline, boardPrompt, toBoard } from './storyboard'

const sample = {
  format: 'h3-storyboard-v1', prompt: 'Red sailboat', keep_audio: true, portrait: false,
  music: 'Piano', sound: 'Waves',
  scenes: [
    { kind: 'generate', text: 'Depart', seconds: 5, preset: 'quick' },
    { kind: 'image', text: 'Turn', seconds: 11, preset: 'sharp', take: 12, file: 'boat.png' },
    { kind: 'clip', text: 'Harbor', seconds: 3, file: 'bay.mp4' },
    { kind: 'generate', text: 'Arrive', seconds: 17, preset: 'quick' },
  ],
}
async function zip(data: unknown, names: string[] = []) {
  const writer = new ZipWriter(new Uint8ArrayWriter(), { useWebWorkers: false })
  await writer.add('sequence.json', new Uint8ArrayReader(new TextEncoder().encode(JSON.stringify(data))))
  for (const name of names) await writer.add(name, new Uint8ArrayReader(new Uint8Array([1,2,3])))
  return new File([await writer.close()], 'story.zip')
}

beforeEach(() => {
  useCompose.setState({ sequence: 'minute', prompt: '', timing: defaults, keepAudio: true, portrait: false, music: '', sound: '' })
  server.use(
    http.post('/api/estimate', () => HttpResponse.json({ clips: 1 })),
    http.get('/api/status', () => HttpResponse.json(makeStatus())),
    http.get('/api/sequence/resources', () => HttpResponse.json({ pods: [] })),
  )
})

test('one output size per story, including reloaded mixed quality and first-frame mode', () => {
  const rows = [{ ...sample.scenes[0], preset: 'best' }, { ...sample.scenes[1], preset: 'balanced' }]
  const load = (attrs: object) => parseSequenceJSON(JSON.stringify({ ...sample, ...attrs }))
  const parsed = load({ resolution: '720x1280', portrait: true, scenes: rows, keep_audio: false })
  expect(parsed.timing.resolution).toBe('720x1280')
  expect(parsed.keepAudio).toBe(false)
  expect(parsed.timing.board?.map(r => r.preset)).toEqual(['final', 'balanced'])
  expect(() => load({ resolution: '720x1280' })).toThrow()
  expect(() => load({ scenes: [{ ...rows[0], resolution: '720x1280' }] })).toThrow()
  expect(() => load({ resolution: 'source' })).toThrow()
  expect(load({ resolution: 'source', scenes: [rows[1]] }).timing.resolution).toBe('source')
  const draft = { ...defaults, resolution: 'source', opening: 'frame.png', openingSize: { width: 720, height: 1280 } }
  expect(outputSize({ ...draft, board: toBoard(draft) }, false)).toEqual(draft.openingSize)
})

test('whole-story controls update generated shots, preserve inserts and warn on low free memory', async () => {
  const draft = parseSequenceJSON(JSON.stringify(sample))
  useCompose.setState({ timing: draft.timing })
  server.use(http.get('/api/sequence/resources', () => HttpResponse.json({
    pods: [{ slot: 1, vram_free: 1024 ** 3, vram_total: 31.4 * 1024 ** 3, busy: true }],
  })))
  const user = userEvent.setup()
  renderWithProviders(<StorySettings longest={10} busy={false} />)
  expect(await screen.findByText(/Under 10% free/)).toBeInTheDocument()
  expect(screen.queryByText(/under 32 GiB/)).not.toBeInTheDocument()  // what an RTX 5090 reports
  await user.click(screen.getByRole('button', { name: 'Portrait' }))
  await user.selectOptions(screen.getByLabelText('Resolution'), '720x1280')
  await user.selectOptions(screen.getByLabelText('Quality for all scenes'), 'final')
  await user.click(screen.getByRole('button', { name: 'Silent' }))
  expect(screen.queryByText('Music & voices')).not.toBeInTheDocument()
  expect(useCompose.getState()).toMatchObject({ portrait: true, keepAudio: false, timing: { resolution: '720x1280' } })
  expect(useCompose.getState().timing.board?.map(r => r.preset)).toEqual(['final','final',draft.timing.board![2]!.preset,'final'])
  await user.click(screen.getByRole('button', { name: 'Match first' }))
  expect(screen.getByLabelText('Resolution')).toBeDisabled()
  expect(screen.getByRole('alert')).toHaveTextContent(/opening image or clip/)
})

test('unzips a storyboard locally and locks its boundaries to the same frames as the worker', async () => {
  const draft = await readSequenceFile(await zip(sample,['boat.png','bay.mp4']))
  expect(draft.files?.size).toBe(2)
  const rows = draft.timing.board!
  expect(boardTimeline(rows)).toMatchObject({ seconds: 36, renders: 4, plan: [8,11,3,9,8],
    visible: [120,264,72,216,192], presets: ['turbo','sharp',null,'turbo','turbo'] })
  expect(boardPrompt(draft.prompt,rows,false,true)).toContain('h3-storyboard-v1')
  await expect(readSequenceFile(await zip(sample,['unused.png']))).rejects.toThrow()
  await expect(readSequenceFile(await zip(sample,['../boat.png']))).rejects.toThrow()
})

test('rejects untrusted keys, bad settings and excess duration without truncation', () => {
  const parse = (value: object) => parseSequenceJSON(JSON.stringify({ ...sample, ...value }))
  for (const scene of [{ source: 'uploads/x' }, { seconds: 601 }, { take: 7 }, { text: 'x'.repeat(901) }, { file: 'https://example.com/x' }])
    expect(() => parse({ scenes: [{ ...sample.scenes[0], ...scene }] })).toThrow()
  expect(() => parse({ scenes: Array(11).fill({ ...sample.scenes[0], seconds: 60 }) })).toThrow()
  expect(() => parse({ jobs: [] })).toThrow()
})

test('drop fills one draft, prepares only referenced media and requires a click before submission', async () => {
  const sent: NewJobsBody[] = []
  const quoted: NewJobsBody[] = []
  server.use(
    http.post('/api/estimate', async ({request}) => {
      const b = await request.json() as NewJobsBody
      quoted.push(b)
      return HttpResponse.json({ clips: 1, renders: 4, preset: 'sharp', continuity: 'frame', seconds: 36,
        sequence_plan: [8,11,3,9,8], visible_frames: [120,264,72,216,192],
        board_presets: ['turbo','sharp',null,'turbo','turbo'], cost_usd: 0.6, total_minutes: 14 })
    }),
    http.post('/api/upload/start-frame', () => HttpResponse.json({ key: 'uploads/u/x.frame.png' })),
    http.post('/api/upload/scene-clip', () => HttpResponse.json({ key: 'uploads/u/x.l.4.scene.mp4', seconds: 4 })),
    http.post('/api/jobs', async ({request}) => {
      sent.push(await request.json() as NewJobsBody)
      return HttpResponse.json({ count: 1, created: ['j'] })
    }),
  )
  const user = userEvent.setup()
  renderWithProviders(<SequencePanel />)
  fireEvent.drop(screen.getByRole('region', { name: 'Continuous video' }),
    { dataTransfer: { files: [await zip(sample,['boat.png','bay.mp4'])] } })
  await waitFor(() => expect(useCompose.getState().timing.board?.[2]?.source).toMatch(/scene.mp4/), { timeout: 4000 })
  expect(screen.getByRole('textbox',{ name: 'Scene 2' })).toHaveValue('Turn')
  expect(screen.getByLabelText('Scene 3 source')).toHaveValue('clip')
  const button = screen.getByRole('button',{ name:'Create video · 00:36' })
  await waitFor(() => expect(button).toBeEnabled())
  expect(JSON.stringify(quoted)).not.toMatch(/uploads|Depart|Red sailboat/)
  expect(sent).toHaveLength(0)
  await user.click(button)
  await waitFor(() => expect(sent).toHaveLength(1))
  expect(sent[0]?.storyboard?.[1]?.source).toBe('uploads/u/x.frame.png')
  expect(sent[0]?.scenes).toEqual(['Depart','Turn','Harbor','Arrive'])
  await user.click(screen.getByRole('button', { name: 'Move scene 3 up' }))
  expect(screen.getByLabelText('Scene 2 source')).toHaveValue('clip')
  await user.selectOptions(screen.getByLabelText('Scene 1 quality'),'sharp')
  expect(button).toBeDisabled()
})

test('replacement is explicit and missing attachments cannot submit', async () => {
  useCompose.setState({ prompt: 'Keep this idea' })
  const user = userEvent.setup()
  renderWithProviders(<SequencePanel />)
  const file = await zip(sample)
  const drop = () => fireEvent.drop(screen.getByRole('region',{ name:'Continuous video' }), { dataTransfer: { files: [file] } })
  drop()
  await user.click(await screen.findByRole('button', { name: 'Cancel' }))
  expect(useCompose.getState().prompt).toBe('Keep this idea')
  drop()
  await user.click(await screen.findByRole('button', { name: 'Replace draft' }))
  expect(screen.getAllByText(/File required/)).toHaveLength(2)
  expect(screen.getByRole('button',{name:'Create video · 00:36'})).toBeDisabled()
})
