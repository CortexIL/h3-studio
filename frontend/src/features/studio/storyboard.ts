import { uploadWithProgress } from '@/api/client'
import type { BoardItem } from '@/api/types'
import type { BoardRow, SequenceDraft } from './sequence'
import { timeline, qualityName, type CanvasSize } from './sequence'

export function boardTimeline(rows: BoardRow[]) {
  const plan: number[] = [], visible: number[] = [], presets: Array<string | null> = []
  let seconds = 0
  const ranges = rows.map(row => {
    const start = seconds
    const clip = row.kind === 'clip'
    const count = clip ? 1 : Math.ceil(row.seconds / row.take)
    for (let i = 0; i < count; i++) {
      const n = Math.floor(row.seconds / count) + Number(i < row.seconds % count)
      plan.push(clip ? n : Math.max(8, n))
      visible.push(n * 24)
      presets.push(clip ? null : row.preset)
    }
    seconds += row.seconds
    return { start, end: seconds, count }
  })
  return { seconds, plan, visible, ranges, presets, renders: presets.filter(Boolean).length }
}

export function boardItems(rows: BoardRow[], includeSources: boolean): BoardItem[] {
  return rows.map(({ kind, seconds, take, preset, source }) => ({
    kind, seconds, take, preset, ...(includeSources && source ? { source } : {}),
  }))
}

export function newRow(quality: BoardRow['preset']): BoardRow {
  return { seconds: 10, take: 10, preset: quality, kind: 'generate', text: '' }
}

export function toBoard(d: SequenceDraft): BoardRow[] {
  const layout = timeline(d, false)
  let previous = 0
  return layout.ranges.map((r, i) => {
    const end = Math.round(layout.visible.slice(0, r.end).reduce((a,b) => a+b, 0) / 24)
    const seconds = end - previous
    previous = end
    const source = i === 0 ? d.opening : undefined
    return { ...newRow(d.quality ?? 'sharp'), seconds, take: d.take,
      kind: source ? 'image' : 'generate', source, sourceSize: source ? d.openingSize : undefined,
      text: d.scripted ? d.scenes[i] ?? '' : '' }
  })
}

export function boardPrompt(idea: string, rows: BoardRow[], portrait: boolean, keepAudio: boolean, resolution?: string) {
  const example = {
    format: 'h3-storyboard-v1', prompt: '[Visual continuity, subjects, wardrobe, setting and camera, max 800 characters]',
    portrait, resolution, keep_audio: keepAudio, music: keepAudio ? '[Score, max 400 characters]' : '',
    sound: keepAudio ? '[Atmosphere and voices, max 400 characters]' : '',
    scenes: rows.map((r,i) => ({
      kind: r.kind, seconds: r.seconds,
      ...(r.kind !== 'clip' ? { preset: qualityName(r.preset), take: r.take } : {}),
      ...(r.kind !== 'generate' ? { file: r.file || ('scene-' + (i+1) + (r.kind === 'image' ? '.png' : '.mp4')) } : {}),
      text: r.text || (r.kind === 'clip' ? '[Description of the supplied clip]' : '[Action, camera movement and precise ending pose, max 900 characters]'),
    })),
  }
  return [
    'Prepare a downloadable H3 Studio storyboard ZIP for this idea: ' + (idea.trim() || '[INSERT MY STORY IDEA HERE]'),
    'Return a real ZIP with one UTF-8 sequence.json at its root plus only referenced media files. If ZIP is unavailable, return the JSON file alone. No invented links.',
    'Use the schema below. Fill bracketed directions in English. Respect supplied beats and timing unless I ask you to plan freely.',
    'Choose quick, balanced, sharp or best per generated scene. Keep one resolution for the entire story, never inside scenes. With resolution source the first scene needs an image or clip. Keep the total within 600 seconds and 85 parts.',
    'Each scene has integer seconds (visible duration). For generated scenes choose take from 8 to 15 seconds. Parts = ceil(seconds / take), distributed evenly. Minimum 8 seconds rendered per part; excess is trimmed.',
    'generate continues from the previous final frame. image uses a new supplied first picture. clip inserts an existing video from its beginning, including audio if enabled, with no generation. Never invent a file. Use only provided media and bare filenames. A clip cannot exceed the supplied footage. Each insert counts as one part.',
    'No URLs, storage keys, paths, extra keys, markdown or commentary. Keep the shared visual description consistent. Sound direction applies to every generated scene.',
    JSON.stringify(example, null, 2),
  ].join('\n')
}

export async function uploadBoardSource(row: BoardRow, file: File, keepDuration: boolean, signal: AbortSignal): Promise<BoardRow> {
  const clip = row.kind === 'clip'
  const url = clip ? '/api/upload/scene-clip?fit=true' : '/api/upload/start-frame'
  const media = await uploadWithProgress<CanvasSize & {key: string; seconds?: number}>(url, file, undefined, signal)
  if (!media.key || (clip && !media.seconds)) throw new Error()
  return { ...row, file: file.name, source: media.key, available: media.seconds,
    sourceSize: { width: media.width, height: media.height },
    seconds: !keepDuration && clip && media.seconds ? media.seconds : row.seconds }
}
