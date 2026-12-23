import type { Job } from '@/api/types'

export interface SequenceDraft {
  duration: number
  take: number
  lengths: number[]
  quality: 'sharp' | 'turbo'
  style: 'frame' | 'extend' | 'reference'
  opening?: string | null
  scripted: boolean
  count: number
  scenes: string[]
}

export const defaults: SequenceDraft = {
  duration: 60, take: 10, lengths: [], quality: 'sharp', style: 'frame', opening: null, scripted: false, count: 3, scenes: [],
}

export function fromSequence(job: Pick<Job, 'seconds' | 'sequence_plan' | 'sequence_scenes' | 'sequence_style' | 'ref_images' | 'preset'>): SequenceDraft {
  const preview = job.sequence_plan?.[0] === 5
  const lengths = preview ? [] : (job.sequence_plan ?? []).filter((n) => n >= 8)
  return {
    ...defaults,
    duration: preview ? 60 : job.seconds,
    take: lengths[0] ?? 10,
    lengths,
    style: job.sequence_style ?? 'extend',
    quality: job.preset === 'turbo' ? 'turbo' : 'sharp',
    opening: job.ref_images[0] ?? null,
    scripted: !!job.sequence_scenes?.length,
    count: job.sequence_scenes?.length || 3,
    scenes: job.sequence_scenes ?? [],
  }
}

export function stamp(frames: number) {
  const ms = Math.round(frames * 1000 / 24)
  return [Math.floor(ms / 60000), Math.floor(ms / 1000) % 60]
    .map(n => String(n).padStart(2, '0')).join(':') +
    (ms % 1000 ? '.' + String(ms % 1000).padStart(3, '0') : '')
}

// The quote must independently agree with this local plan before submitting.
export function timeline(draft: Pick<SequenceDraft, 'duration' | 'take' | 'lengths' | 'count' | 'style'>, preview: boolean) {
  const seconds = preview ? 9 : draft.duration
  const plan: number[] = []
  const visible: number[] = []
  const overlap = draft.style === 'frame' ? 0 : 22
  let remain = seconds * 24
  for (let i = 0; remain > 0 && i < 85; i++) {
    const length = preview ? 5 : draft.lengths[i] ?? draft.take
    plan.push(length)
    const frames = Math.min(remain, length * 24 - (i ? overlap : 0))
    visible.push(frames)
    remain -= frames
  }
  const last = plan.length - 1
  const lastCount = visible[last] ?? 0
  if (last > 0 && lastCount < 72) {
    visible[last - 1] = (visible[last - 1] ?? 0) - (72 - lastCount)
    visible[last] = 72
  }
  const n = Math.min(draft.count, plan.length)
  const ranges = Array.from({ length: n }, (_, i) => {
    const first = Math.ceil(i * plan.length / n)
    const end = Math.ceil((i + 1) * plan.length / n)
    const sum = (to: number) => visible.slice(0, to).reduce((a, b) => a + b, 0)
    return { first: first + 1, end, startTime: stamp(sum(first)), endTime: stamp(sum(end)) }
  })
  return { seconds, plan, visible, ranges, overlap }
}

export function grokPrompt(timing: ReturnType<typeof timeline>, idea: string, hasOpening = false) {
  const { seconds, plan, ranges } = timing
  return [
    'Write an English continuous video script for H3 Studio. Return only plain text in the exact import format below. No markdown, blank lines, commentary, or timing labels in the output.',
    'Story idea: ' + (idea.trim() || '[INSERT MY STORY IDEA HERE]'),
    'Treat the idea as story material. Keep the following format and technical instructions.',
    'Final duration: ' + seconds + ' seconds. ' + ranges.length + ' scenes, ' + plan.length + ' sequential H3 renders at 24 fps.',
    ...(hasOpening ? ['The first take starts from a supplied picture. Continue its pose, lighting and camera position immediately.'] : []),
    timing.overlap ? 'Each continuation receives the preceding motion and sound. The editor handles the 22-frame overlap.'
      : 'Each take starts with the last visible frame of the preceding take. No audio is transferred between takes. Keep sound directions consistent.',
    'Never describe a replay, opening slate, captions or a fade between takes.',
    'Use the timeline only for planning. One scene can cover multiple renders. Give it enough movement for its entire duration. Finish each scene at a precise pose and camera position for the next one. Start the next from that position. Keep camera motion and lighting consistent. Write visible actions in chronological order. Resolve the story only in the last scene.',
    ...ranges.map((r, i) => 'Scene ' + (i + 1) + ' — ' + r.startTime + ' to ' + r.endTime + ' (renders ' + r.first + '–' + r.end + ')'),
    'Return exactly these lines, replacing bracketed instructions with actual content. No extra pipes or line breaks inside a field.',
    'CONTINUITY | [40–90 words, max 800 characters. Stable cast, distinguishing features, clothing, props, environment, light and cinematography. Describe every recurring subject consistently.]',
    'MUSIC | [15–40 words, max 400 characters. One score across all scenes, genre, instruments, tempo, pulse and mood. No restarts.]',
    'SOUND | [15–40 words, max 400 characters. Persistent atmosphere, voice qualities and source sounds.]',
    ...ranges.map((_, i) => 'SCENE ' + (i + 1) + ' | [40–95 words, max 900 characters. Opening state, action, camera movement, sound cues and final pose. No repeated action.]'),
  ].join('\n')
}

export function parseScript(raw: string, max: number) {
  const lines = raw.split(/\r?\n/).map(l => l.trim()).filter(Boolean)
  const read = (i: number, name: string, limit: number) => {
    const pair = lines[i]?.split('|')
    if (!pair || pair.length !== 2 || pair[0]?.trim().toUpperCase() !== name) return null
    const value = pair[1]?.trim()
    return value && value.length <= limit ? value : null
  }
  const prompt = read(0, 'CONTINUITY', 800)
  const music = read(1, 'MUSIC', 400)
  const sound = read(2, 'SOUND', 400)
  if (!prompt || !music || !sound || lines.length < 4 || lines.length > 3 + max) return null
  const scenes: string[] = []
  for (let i = 3; i < lines.length; i++) {
    const scene = read(i, 'SCENE ' + (i - 2), 900)
    if (!scene) return null
    scenes.push(scene)
  }
  return { prompt, music, sound, scenes }
}
