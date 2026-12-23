import { t } from '@/i18n'

import { defaults, scriptTemplate, parseScript, timeline, parseSize, validSize, readQuality, qualityName, type BoardRow, type SequenceDraft } from './sequence'
import { boardTimeline } from './storyboard'

const format = 'h3-continuous-v1'
const maxBytes = 512 * 1024

export interface ScriptDraft {
  files?: Map<string, File>
  prompt: string
  music: string
  sound: string
  portrait?: boolean
  keepAudio?: boolean
  timing: SequenceDraft
}

function settings(d: SequenceDraft, portrait: boolean, keepAudio: boolean) {
  return {
    format, seconds: d.duration, segment_seconds: d.take,
    ...(d.lengths.length ? { segment_lengths: timeline(d, false).plan } : {}),
    preset: qualityName(d.quality ?? 'sharp'), resolution: d.resolution,
    continuity: d.style, portrait, keep_audio: keepAudio,
  }
}

export function zipPrompt(d: SequenceDraft, idea: string, portrait: boolean, keepAudio: boolean) {
  const schedule = timeline(d, false)
  const script = scriptTemplate(schedule, idea, !!d.opening).split('\n')
  const directions = script.slice(1, script.findIndex(line => line.startsWith('Return exactly')))
  const template = {
    ...settings(d, portrait, keepAudio),
    prompt: '[40–90 words, max 800 characters. Recurring subjects, setting, lighting and visual style.]',
    music: keepAudio ? '[One consistent score, instruments, tempo and mood. Max 400 characters.]' : '',
    sound: keepAudio ? '[Ambience, voices and sound effects. Max 400 characters.]' : '',
    scenes: schedule.ranges.map((_, i) => '[Scene ' + (i+1) + ', 40–95 words, max 900 characters. Action, camera movement and end pose.]'),
  }
  return [
    'Write a continuous H3 Studio video script in English.',
    ...directions,
    'Create a downloadable ZIP containing only sequence.json at the root, UTF-8 JSON. No other files or folders.',
    'If you cannot create a real ZIP, return sequence.json as a file or raw JSON only. Never invent a link.',
    'Use this exact object. Replace bracketed strings with the script. Keep the other settings, field names, order of scenes and scene count. Do not include timecodes, markdown, URLs or extra keys.',
    JSON.stringify(template, null, 2),
  ].join('\n')
}

function invalid(field: string): never {
  throw new Error(t('seq.fileField', { field }))
}

const fields = new Set(['format', 'seconds', 'segment_seconds', 'segment_lengths', 'preset',
  'continuity', 'portrait', 'resolution', 'keep_audio', 'prompt', 'music', 'sound', 'scenes'])

export function parseSequenceJSON(raw: string): ScriptDraft {
  let data: unknown
  try { data = JSON.parse(raw) } catch { invalid('JSON') }
  if (!data || typeof data !== 'object' || Array.isArray(data)) invalid('sequence.json')
  const row = data as Record<string, unknown>
  const boardMode = row.format === 'h3-storyboard-v1'
  if (!boardMode && row.format !== format) invalid('format')
  if (Object.keys(row).some(key => !fields.has(key))) throw new Error(t('seq.unknownSettings'))
  function integer(value: unknown, key: string, min: number, max: number): number {
    if (typeof value !== 'number' || !Number.isInteger(value) || value < min || value > max)
      invalid(key + ' (' + min + '–' + max + ')')
    return value
  }
  function string(value: unknown, key: string, max: number, required = true): string {
    if (!required && value === undefined) return ''
    if (typeof value !== 'string' || (required && !value.trim()) || value.trim().length > max)
      invalid(key + ' (≤ ' + max + ')')
    return value.trim()
  }
  const { preset, continuity, keep_audio, resolution, segment_lengths = [] } = row
  if (resolution !== undefined && typeof resolution !== 'string') invalid('resolution')
  const size = parseSize(resolution)
  if (resolution !== undefined && resolution !== 'source' && !validSize(size)) invalid('resolution')
  const portrait = row.portrait ?? (size ? size.height > size.width : resolution === 'source' ? false : undefined)
  if (size && portrait !== (size.height > size.width)) invalid('portrait / resolution')
  if (typeof keep_audio !== 'boolean') invalid('keep_audio')
  if (typeof portrait !== 'boolean') invalid('portrait')
  if (!Array.isArray(segment_lengths) || segment_lengths.length > 85) invalid('segment_lengths')
  if (!Array.isArray(row.scenes) || !row.scenes.length || row.scenes.length > 85) invalid('scenes')
  if (boardMode) {
    if (Object.keys(row).some(k => !['format','prompt','music','sound','keep_audio','portrait','scenes','resolution'].includes(k))) invalid('storyboard')
    const board = row.scenes.map((item, i): BoardRow => {
      const field = 'scenes #' + (i+1)
      if (!item || typeof item !== 'object' || Array.isArray(item)) invalid(field)
      const scene = item as Record<string, unknown>
      const { kind, file, preset, take } = scene
      if (kind !== 'image' && kind !== 'generate' && kind !== 'clip') invalid(field + ' kind')
      if (Object.keys(scene).some(k => !['kind','seconds','text','file','take','preset'].includes(k))) invalid(field)
      if (kind === 'clip' && (take !== undefined || preset !== undefined)) invalid(field + ' clip')
      if (kind !== 'clip' && !readQuality(preset)) invalid(field + ' preset')
      if (kind === 'generate' ? file !== undefined :
        typeof file !== 'string' || !safeName(file) || !(kind === 'clip' ? movie : picture).test(file)) invalid(field + ' file')
      return {
        kind, file: typeof file === 'string' ? file : undefined, text: string(scene.text, field, 900),
        take: integer(take === undefined ? 10 : take, field + ' take', 8, 15),
        seconds: integer(scene.seconds, field + ' seconds', 1, 600), preset: readQuality(preset) ?? 'sharp',
      }
    })
    const { seconds, plan } = boardTimeline(board)
    if (resolution === 'source' && board[0]?.kind === 'generate') invalid('resolution / scenes #1')
    if (seconds > 600 || plan.length > 85) invalid('600s / 85')
    return { prompt: string(row.prompt, 'prompt', 800), keepAudio: keep_audio, portrait,
      music: string(row.music, 'music', 400, false), sound: string(row.sound, 'sound', 400, false),
      timing: { ...defaults, resolution, duration: seconds, scripted: true, count: board.length, board, scenes: board.map(s => s.text) } }
  }
  const quality = readQuality(preset)
  if (!quality) invalid('preset (quick / balanced / sharp / best)')
  if (continuity !== 'frame' && continuity !== 'extend' && continuity !== 'reference') invalid('continuity')
  const timing: SequenceDraft = {
    duration: integer(row.seconds, 'seconds', 1, 600),
    take: integer(row.segment_seconds, 'segment_seconds', 8, 15),
    lengths: segment_lengths.map(n => integer(n, 'segment_lengths', 8, 15)),
    quality, resolution, style: continuity,
    scripted: true, count: row.scenes.length,
    scenes: row.scenes.map((v, i) => string(v, 'scenes #' + (i+1), 900)),
  }
  const { plan } = timeline(timing, false)
  if (timing.lengths.length > plan.length) invalid('segment_lengths')
  if (timing.count > plan.length) invalid('scenes (≤ ' + plan.length + ')')
  return {
    prompt: string(row.prompt, 'prompt', 800), timing, portrait, keepAudio: keep_audio,
    music: string(row.music, 'music', 400, false), sound: string(row.sound, 'sound', 400, false),
  }
}

const picture = /\.(png|jpe?g|webp|bmp|gif|tiff?)$/i
const movie = /\.(mp4|mov|m4v|webm)$/i
const safeName = (name: string) => name.length <= 180 && !/[\\/:<>|?*"\p{Cc}]/u.test(name) && !name.includes('..')
const mb = 1024 * 1024
async function unzip(file: File) {
  const { BlobReader, ZipReader } = await import('@zip.js/zip.js/index-native.js')
  const reader = new ZipReader(new BlobReader(file), { useWebWorkers: false, strictness: 'strict', normalizeFilename: name => name })
  try {
    const files = new Map<string, File>()
    let total = 0, raw = ''
    for await (const entry of reader.getEntriesGenerator()) {
      const name = entry.filename
      const limit = name === 'sequence.json' ? maxBytes : movie.test(name) ? 128*mb : picture.test(name) ? 32*mb : 0
      total += entry.uncompressedSize
      if (!safeName(name) || entry.directory || entry.encrypted || !entry.uncompressedSize ||
          (entry.compressionMethod !== 0 && entry.compressionMethod !== 8) ||
          entry.uncompressedSize > limit || total > 256*mb || files.has(name) || files.size > 85) throw new Error()
      const result = new Uint8Array(entry.uncompressedSize)
      let offset = 0
      await entry.getData(new WritableStream<Uint8Array>({
        write(chunk) {
          result.set(chunk, offset)
          offset += chunk.byteLength
        },
      }), { checkSignature: true })
      if (offset !== result.length) throw new Error()
      if (name === 'sequence.json') {
        if (raw) throw new Error()
        raw = new TextDecoder('utf-8', { fatal: true }).decode(result)
      } else files.set(name, new File([result], name))
    }
    if (!raw) throw new Error()
    return { raw, files }
  } finally { await reader.close() }
}

export async function readSequenceFile(file: File, current: SequenceDraft = defaults): Promise<ScriptDraft> {
  const packed = /\.zip$/i.test(file.name)
  if (file.size > (packed ? 256*mb : maxBytes) || !/\.(zip|json|txt)$/i.test(file.name)) throw new Error(t('seq.fileFormat'))
  let raw: string
  let files: Map<string, File> | undefined
  try {
    if (packed) ({ raw, files } = await unzip(file))
    else raw = new TextDecoder('utf-8', { fatal: true }).decode(await file.arrayBuffer())
  } catch {
    throw new Error(t('seq.fileFormat'))
  }
  if (/\.txt$/i.test(file.name)) return textScript(raw, current)
  const draft = parseSequenceJSON(raw)
  if (files?.size) {
    const wanted = new Set(draft.timing.board?.map(row => row.file).filter(Boolean))
    if ([...files.keys()].some(name => !wanted.has(name))) invalid('ZIP')
    draft.files = files
  }
  return draft
}

function textScript(raw: string, current: SequenceDraft) {
  const renders = timeline(current, false).plan.length
  const script = parseScript(raw, renders)
  if (!script) throw new Error(t('seq.badImport', { n: renders }))
  return {
    prompt: script.prompt, music: script.music, sound: script.sound,
    timing: { ...current, board: undefined, simple: false, scripted: true, scenes: script.scenes, count: script.scenes.length },
  }
}
