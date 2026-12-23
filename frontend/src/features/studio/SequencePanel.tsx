import { Archive, Copy, FileArchive, Film, ImagePlus, Loader2, Play, Timer, X } from 'lucide-react'
import { useEffect, useMemo, useRef, useState } from 'react'
import { toast } from 'sonner'

import { uploadWithProgress } from '@/api/client'
import { useAddJobs } from '@/api/mutations'
import { useEstimate, useStatus } from '@/api/queries'
import type { NewJobsBody, UploadResult } from '@/api/types'
import { NumberStepper } from '@/components/app/NumberStepper'
import { AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent, AlertDialogDescription,
  AlertDialogFooter, AlertDialogHeader, AlertDialogTitle } from '@/components/ui/alert-dialog'
import { Button } from '@/components/ui/button'
import { Label } from '@/components/ui/label'
import { Switch } from '@/components/ui/switch'
import { Textarea } from '@/components/ui/textarea'
import { useT } from '@/i18n'
import { imageUrl } from '@/lib/media'
import { fmtUsd } from '@/lib/format'
import { useDebouncedValue } from '@/lib/hooks'
import { cn } from '@/lib/utils'

import { ExtendSourceDialog } from './ExtendSourceDialog'
import { CreateHeader } from './CreateHeader'
import { useCompose, controlsError, controlsPayload } from './composeStore'
import { scriptTemplate, parseScript, stamp, timeline, qualities, outputSize, validSize, type CanvasSize } from './sequence'
import { StorySettings } from './StorySettings'
import { EffectsPicker, FineTuning } from './ComposePanel'
import { readSequenceFile, zipPrompt, type ScriptDraft } from './sequenceFile'
import { boardItems, boardPrompt, boardTimeline, toBoard, uploadBoardSource } from './storyboard'
import { StoryboardEditor } from './StoryboardEditor'

const durations = Array.from({ length: 8 }, (_, i) => i + 8)
const selectClass = 'rounded-md border bg-background px-2 py-1.5 text-sm tabular-nums'
const box = 'grid gap-3 rounded-lg border p-3'

export function SequencePanel() {
  const t = useT()
  const s = useCompose()
  const d = s.timing
  const board = !d.simple && s.sequence === 'minute' ? d.board : undefined
  const layout = useMemo(() => board ? boardTimeline(board) : null, [board])
  const [preparing, setPreparing] = useState(0)
  const status = useStatus()
  const canvas = outputSize(d, s.portrait)
  const width = canvas?.width
  const height = canvas?.height
  const vertical = canvas ? canvas.height > canvas.width : s.portrait
  const tuneError = d.advanced ? controlsError({ ...s, width: null, height: null }) : null
  // Existing session drafts predate the quality selector.
  const quality = d.quality ?? 'sharp'
  const change = s.setTiming
  const add = useAddJobs()
  const sourceInput = useRef<HTMLInputElement>(null)
  const upload = useRef<AbortController | null>(null)
  const [archive, setArchive] = useState(false)
  const [progress, setProgress] = useState<number | null>(null)
  useEffect(() => () => upload.current?.abort(), [])
  const busy = progress !== null || preparing > 0
  // An empty string marks an incomplete source, even after refreshing the tab.
  // Only an explicit removal may switch a failed upload back to text.
  const sourceFailed = !board && !busy && d.opening === ''
  const setFile = async (file: File) => {
    if (upload.current) return
    const request = new AbortController()
    upload.current = request
    change({ opening: '', openingSize: undefined })
    setProgress(0)
    try {
      const result = await uploadWithProgress<UploadResult & CanvasSize>('/api/upload/start-frame', file,
        p => setProgress(Math.round(100 * p)), request.signal)
      if (!request.signal.aborted && useCompose.getState().timing.opening === '' && result.key.endsWith('.png')) {
        change({ opening: result.key, openingSize: { width: result.width, height: result.height } })
      }
    } catch {
      // The incomplete source stays visible as an inline error on this draft.
    } finally {
      upload.current = null
      if (!request.signal.aborted) setProgress(null)
    }
  }
  const [paste, setPaste] = useState('')
  const [instructions, showInstructions] = useState('')
  const scriptInput = useRef<HTMLInputElement>(null)
  const [reading, setReading] = useState(false)
  const [dragDepth, setDragDepth] = useState(0)
  const [replacement, setReplacement] = useState<ScriptDraft | null>(null)
  const [scriptError, setScriptError] = useState('')
  const [imported, setImported] = useState(false)
  const readToken = useRef(0)
  useEffect(() => () => { readToken.current++ }, [])
  const prepareMedia = async (files: Map<number, File>, keepDuration: boolean) => {
    if (upload.current) return
    const request = new AbortController()
    upload.current = request
    setScriptError('')
    try {
      for (const [index, file] of files) {
        const state = useCompose.getState()
        const rows = state.timing.board
        const row = rows?.[index]
        if (!rows || !row || request.signal.aborted) break
        setPreparing(index + 1)
        try {
          const ready = await uploadBoardSource(row, file, keepDuration, request.signal)
          if (useCompose.getState().timing.board !== rows || request.signal.aborted) break
          change({ board: rows.map((item, i) => i === index ? ready : item) })
        } catch {
          if (!request.signal.aborted) {
            change({ board: rows.map((item, i) => i === index ? { ...item, source: null, file: file.name } : item) })
            setScriptError(t('board.failed', { n: index+1 }))
          }
        }
      }
    } finally {
      upload.current = null
      if (!request.signal.aborted) setPreparing(0)
    }
  }
  const applyFile = ({ files, ...draft }: ScriptDraft) => {
    // One store update keeps the quote and the saved draft in sync. Media is
    // selected by the user; a script cannot point at a URL or a storage key.
    useCompose.setState(state => ({
      ...draft, sequence: 'minute', timing: { ...draft.timing, opening: draft.timing.board ? null : state.timing.opening,
        openingSize: draft.timing.board ? undefined : state.timing.openingSize },
    }))
    setPaste('')
    showInstructions('')
    setImported(true)
    setReplacement(null)
    toast.success(t('seq.imported', { n: draft.timing.count }))
    if (files?.size) {
      const media = new Map<number, File>()
      draft.timing.board?.forEach((row,i) => {
        const file = row.file && files.get(row.file)
        if (file) media.set(i, file)
      })
      if (media.size) void prepareMedia(media, true)
    }
  }
  const readFiles = async (files: FileList) => {
    if (busy || archive || add.isPending || replacement || reading) return
    setScriptError('')
    setImported(false)
    if (files.length !== 1 || !files[0]) return setScriptError(t('seq.fileFormat'))
    const token = ++readToken.current
    setReading(true)
    try {
      const draft = await readSequenceFile(files[0], d)
      if (token !== readToken.current) return
      const current = useCompose.getState()
      if (current.prompt || current.sound || current.music || current.timing.scenes.some(Boolean) || paste.trim()
          || current.timing.board || (current.timing.opening && draft.timing.board))
        setReplacement(draft)
      else applyFile(draft)
    } catch (error) {
      if (token === readToken.current) setScriptError(error instanceof Error ? error.message : t('seq.fileFormat'))
    } finally {
      if (token === readToken.current) setReading(false)
    }
  }
  const full = s.sequence !== 'preview'
  const { duration, take, lengths, count, style } = d
  const timing = useMemo(() => timeline({ duration, take, lengths, count, style }, !full),
    [duration, take, lengths, count, style, full])
  const { ranges } = timing
  const { plan, seconds, visible } = layout ?? timing
  const renders = layout?.renders ?? plan.length
  const text = s.prompt.trim()
  const limit = board || d.scripted ? 800 : 1800
  const scenes = board ? board.map(r => r.text.trim() || (r.kind === 'clip' ? 'Inserted clip' : ''))
    : d.scripted ? ranges.map((_, i) => d.scenes[i]?.trim() ?? '') : []
  const tooMany = !board && d.scripted && d.count > renders && d.scenes.slice(renders, d.count).some(v => v?.trim())
  const longest = Math.max(0, ...plan.map((n,i) => layout?.presets[i] === null ? 0 : n))
  const invalidPlan = !validSize(canvas) || !!tuneError || (d.advanced && s.seed != null && (!Number.isSafeInteger(s.seed) || s.seed < 0))
    || (board && (seconds > 600 || plan.length > 85 || board.some(r => r.seconds < 1)))
  const missing = board?.some(r => r.kind !== 'generate' && (!r.source || (r.available != null && r.seconds > r.available)))
  const valid = !invalidPlan && !missing && !reading && !replacement && !busy && !archive && !sourceFailed && text && s.prompt.length <= limit && !tooMany && scenes.every(v => v && v.length <= 900)
    && (!s.keepAudio || (s.sound.length <= 400 && s.music.length <= 400))
  // Estimate locally chosen lengths without transferring story text on every keystroke.
  const prices = useMemo<NewJobsBody>(() => ({
    prompts: 'Estimate', split: 'single', mode: 't2v', sequence: full ? 'custom' : 'preview',
    seconds, continuity: board ? 'frame' : d.style, preset: quality, count: 1,
    ...(board ? { storyboard: boardItems(board, false) } : full ? { segment_seconds: d.take, segment_lengths: plan } : {}),
    width, height,
    ...(d.advanced ? controlsPayload({ steps:s.steps, shiftVideo:s.shiftVideo, shiftAudio:s.keepAudio ? s.shiftAudio : null,
      width:null, height:null, seed:null }, 1) : {}),
  }), [seconds, full, d.style, d.take, plan, width, height, quality, board, d.advanced, s.steps, s.shiftVideo, s.shiftAudio, s.keepAudio])
  const debounced = useDebouncedValue(prices, 250)
  const quote = useEstimate(invalidPlan ? null : debounced)
  const e = quote.data
  const pending = debounced !== prices || quote.isPlaceholderData || quote.isPending
  const ready = !pending && !quote.isError && e?.renders === renders && e.seconds === seconds
    && e.preset === quality && e.continuity === prices.continuity && e.sequence_plan?.join() === plan.join() && e.visible_frames?.join() === visible.join()
    && (!layout || e.board_presets?.join() === layout.presets.join())
  const submit = () => {
    if (!valid || !ready || add.isPending) return
    add.mutate({ ...prices, prompts: text, scenes, keep_audio: s.keepAudio,
      ...(d.advanced ? { seed: s.seed ?? undefined, effects: s.effects } : {}),
      ...(board ? { storyboard: boardItems(board, true) } : d.opening ? { mode: 'i2v' as const, ref_images: [d.opening] } : {}),
      ...(s.keepAudio ? { music: s.music.trim(), sound: s.sound.trim() } : {}) })
  }
  const copy = async (zip = false) => {
    const value = board ? boardPrompt(text, board, vertical, s.keepAudio, d.resolution)
      : zip ? zipPrompt(d, text, vertical, s.keepAudio) : scriptTemplate(timing, text, !!d.opening)
    try {
      await navigator.clipboard.writeText(value)
      showInstructions('')
      toast.success(t(zip ? 'seq.zipCopied' : 'seq.copied', { n: ranges.length }))
    } catch {
      showInstructions(value)
    }
  }
  const importScenes = () => {
    const result = parseScript(paste, renders)
    if (!result) return toast.error(t('seq.badImport', { n: renders }))
    s.setPrompt(result.prompt)
    s.setMusic(result.music)
    s.setSound(result.sound)
    change({ scripted: true, scenes: result.scenes, count: result.scenes.length })
    setPaste('')
    toast.success(t('seq.imported', { n: result.scenes.length }))
  }
  const minutes = Math.floor(d.duration / 60)
  return (
    <section className="relative flex min-h-0 flex-1 flex-col overflow-hidden rounded-xl border bg-card" aria-label={t('seq.title')}
      onDragEnter={e => { if (e.dataTransfer.types.includes('Files')) setDragDepth(n => n + 1) }}
      onDragLeave={() => setDragDepth(n => Math.max(0, n - 1))}
      onDragOver={e => { if (e.dataTransfer.types.includes('Files')) e.preventDefault() }}
      onDrop={e => {
        setDragDepth(0)
        if (!e.dataTransfer.files.length) return
        e.preventDefault()
        e.stopPropagation()
        void readFiles(e.dataTransfer.files)
      }}>
      {dragDepth > 0 && <div className="pointer-events-none absolute inset-1 z-20 grid place-items-center rounded-lg border-2 border-dashed border-primary bg-background/95 p-4 text-center text-sm font-semibold">{t('seq.dropScript')}</div>}
      {replacement && <AlertDialog open onOpenChange={open => { if (!open) setReplacement(null) }}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t('seq.replaceTitle')}</AlertDialogTitle>
            <AlertDialogDescription>{replacement.timing.board ? t('board.sourceHint') : t('seq.replaceHelp', { n: replacement.timing.count, time: stamp(replacement.timing.duration * 24) })}</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{t('common.cancel')}</AlertDialogCancel>
            <AlertDialogAction onClick={() => applyFile(replacement)}>{t('seq.replace')}</AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>}
      <CreateHeader disabled={reading || busy || add.isPending} />
      <div className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto p-4">
        <div className="grid gap-2 rounded-lg border border-dashed border-primary/50 bg-primary/5 p-3">
          <div className="flex items-center gap-2 text-sm font-semibold">
            <FileArchive className="size-4 shrink-0 text-primary" />
            {reading ? t('seq.readScript') : t('seq.dropScript')}
          </div>
          <p className="text-xs leading-relaxed text-muted-foreground">{t('board.mediaHelp')}</p>
          <input ref={scriptInput} type="file" hidden aria-label={t('seq.pickScript')} accept=".zip,.json,.txt"
            onChange={e => {
              if (e.currentTarget.files?.length) void readFiles(e.currentTarget.files)
              e.currentTarget.value = ''
            }} />
          <div className="flex flex-wrap gap-2">
            <Button variant="outline" size="sm" disabled={busy || reading || add.isPending} onClick={() => scriptInput.current?.click()}>{t('seq.pickScript')}</Button>
            {full && <Button variant="ghost" size="sm" onClick={() => copy(true)}><Copy />{t('seq.copyZip')}</Button>}
          </div>
          {scriptError && <p role="alert" className="text-xs text-destructive">{scriptError}</p>}
          {instructions && <Textarea dir="ltr" readOnly onFocus={e => e.target.select()} value={instructions} aria-label={t('seq.copyZip')} />}
          {!!preparing && <p role="status" className="text-xs">{t('board.upload', { n: preparing })}</p>}
          {imported && full && !board && d.scripted && <p role="status" className="text-xs font-medium">{t('seq.loaded', {
            n: ranges.length, time: stamp(seconds * 24), quality: qualities[quality],
          })}</p>}
        </div>
        <Button disabled={busy || reading || add.isPending || sourceFailed} variant={board ? 'outline' : 'default'} size="sm" onClick={() => {
          s.setSequence('minute')
          change({ simple: !!board, board: d.board ?? toBoard(d) })
        }}>{t(board ? 'board.simple' : 'board.open')}</Button>
        {d.simple && d.board && <p className="text-xs text-muted-foreground">{t('board.simpleHelp')}</p>}
        <StorySettings longest={longest} busy={busy || reading || add.isPending} />
        {!board && <>
        <div className="grid grid-cols-2 gap-2">
          {(['minute', 'preview'] as const).map((kind) => (
            <button key={kind} type="button" onClick={() => s.setSequence(kind)} aria-pressed={s.sequence === kind}
              className={cn('grid gap-1 rounded-lg border p-3 text-start transition-colors hover:bg-muted', s.sequence === kind && 'border-primary bg-primary/5')}>
              <span className="flex items-center gap-2 text-sm font-medium">
                {kind === 'minute' ? <Film className="size-4" /> : <Timer className="size-4" />}
                {t(kind === 'minute' ? 'seq.minute' : 'seq.test')}
              </span>
              <span className="text-xs text-muted-foreground">{t(kind === 'minute' ? 'seq.long' : 'seq.short')}</span>
            </button>
          ))}
        </div>
        <div className={box}>
          <div className="flex items-center gap-3">
            {d.opening && <img src={imageUrl(d.opening)} className="h-14 w-20 rounded border object-contain" alt={t('seq.start')} />}
            <div className="min-w-0 flex-1">
              <h3 className="text-sm font-semibold">{t('seq.start')}</h3>
              <p className={cn('text-xs text-muted-foreground', sourceFailed && 'text-destructive')} aria-live="polite">
                {progress !== null ? (progress === 100 ? t('seq.extracting') : t('seq.reading', { n: progress })) : sourceFailed ? t('seq.sourceError')
                  : d.opening ? t('seq.startSet') : t('seq.textOnly')}
              </p>
            </div>
            {!busy && (d.opening || sourceFailed) && (
              <Button size="sm" variant="ghost" disabled={add.isPending} onClick={() => change({ opening: null, openingSize: undefined })}>
                <X />{t('seq.remove')}
              </Button>
            )}
          </div>
          <input ref={sourceInput} type="file" hidden aria-label={t('seq.file')}
            accept=".png,.jpg,.jpeg,.webp,.bmp,.gif,.tif,.tiff,.mp4,.m4v,.mov,.webm"
            onChange={e => {
              const file = e.currentTarget.files?.[0]
              e.currentTarget.value = ''
              if (file) void setFile(file)
            }} />
          <div className="flex flex-wrap gap-2">
            <Button size="sm" variant="outline" disabled={busy || add.isPending} onClick={() => sourceInput.current?.click()}>
              {busy ? <Loader2 className="animate-spin" /> : <ImagePlus />}{t('seq.file')}
            </Button>
            <Button size="sm" variant="outline" disabled={busy || add.isPending} onClick={() => setArchive(true)}>
              <Archive />{t('seq.archive')}
            </Button>
          </div>
          <p className="text-xs text-muted-foreground">{t('seq.videoHelp')}</p>
          {archive && <ExtendSourceDialog open onOpenChange={setArchive} onFrame={(opening, openingSize) => change({ opening, openingSize })} />}
        </div>
        <div className={box}>
          <div className="flex flex-wrap items-baseline justify-between gap-2">
            <b className="text-lg tabular-nums" dir="ltr">{stamp(seconds * 24)}</b>
            <span className="text-xs text-muted-foreground">{t('seq.process', { n: renders })}</span>
          </div>
          {full && (
            <>
              <div className="flex flex-wrap items-end gap-3">
                <div className="grid min-w-24 flex-1 gap-1.5 text-xs">
                  {t('seq.minutes')}
                  <NumberStepper label={t('seq.minutes')} min={0} max={10} value={minutes}
                    onChange={v => change({ duration: Math.min(600, Math.max(1, v * 60 + d.duration % 60)) })} />
                </div>
                <div className="grid min-w-24 flex-1 gap-1.5 text-xs">
                  {t('seq.seconds')}
                  <NumberStepper label={t('seq.seconds')} min={minutes ? 0 : 1} max={minutes === 10 ? 0 : 59}
                    value={d.duration % 60} onChange={v => change({ duration: minutes * 60 + v })} />
                </div>
                <label className="grid flex-1 gap-1.5 text-xs">
                  {t('seq.length')}
                  <select className={selectClass} aria-label={t('seq.length')} value={d.take}
                    onChange={e => change({ take: Number(e.target.value), lengths: [] })}>
                    {durations.map(n => <option value={n} key={n}>{t('time.seconds', { n })}</option>)}
                  </select>
                </label>
              </div>
              <details className="text-xs">
                <summary className="cursor-pointer font-medium text-primary">{t('seq.customLengths')}</summary>
                <div className="mt-3 grid max-h-52 grid-cols-2 gap-2 overflow-y-auto">
                  {plan.map((n, i) => (
                    <label key={i} className="flex flex-wrap items-center justify-between gap-1 rounded-md bg-muted/40 p-1.5">
                      {t('seq.part', { n: i+1 })}
                      <select className={selectClass} aria-label={t('seq.part', { n: i+1 })} value={n}
                        onChange={e => {
                          const lengths = [...plan]
                          lengths[i] = Number(e.target.value)
                          change({ lengths })
                        }}>
                        {durations.map(v => <option key={v} value={v}>{t('time.seconds', { n: v })}</option>)}
                      </select>
                    </label>
                  ))}
                </div>
                <Button className="mt-2" variant="outline" size="sm" onClick={() => change({ lengths: [] })}>{t('seq.reset', { n: d.take })}</Button>
              </details>
            </>
          )}
          <div dir="ltr" className="flex h-2 gap-px overflow-hidden rounded-sm" aria-hidden>
            {visible.map((n, i) => (
              <div key={i} style={{ flex: n }} className={cn('min-w-px', i % 2 ? 'bg-primary/45' : 'bg-primary')} />
            ))}
          </div>
          <p className="text-xs text-muted-foreground">{t(d.style === 'frame' ? 'seq.frameTrim' : 'seq.trim')}</p>
          {plan.some(n => n > 10) && <p className="text-xs text-amber-600 dark:text-amber-400">{t('seq.memory')}</p>}
        </div>
        <div className="grid gap-2">
          <Label htmlFor="style">{t('seq.method')}</Label>
          <select id="style" className={selectClass} value={d.style}
            onChange={e => change({ style: e.target.value === 'reference' ? 'reference' : e.target.value === 'extend' ? 'extend' : 'frame' })}>
            <option value="frame">{t('seq.frame')}</option>
            <option value="extend">{t('seq.extend')}</option>
            <option value="reference">{t('seq.reference')}</option>
          </select>
          <p className="text-xs leading-relaxed text-muted-foreground">{t(d.style === 'frame' ? 'seq.frameHelp' : d.style === 'extend' ? 'seq.explain' : 'seq.refHelp')}
            {d.style === 'reference' && quality === 'sharp' && ' ' + t('seq.refSharp')}</p>
        </div>
        </>}
        <div className="grid gap-2">
          <Label htmlFor="compose-prompt">{t(board || d.scripted ? 'seq.fixed' : 'seq.prompt')}</Label>
          <Textarea id="compose-prompt" className="min-h-28 resize-y leading-relaxed" dir="auto"
            placeholder={t('seq.placeholder')} value={s.prompt} onChange={e => s.setPrompt(e.target.value)} maxLength={limit} />
          <div className="flex justify-between gap-3 text-xs text-muted-foreground">
            <p>{board ? t('board.portrait') : t('seq.tip')}</p>
            <span dir="ltr" className={cn('shrink-0 tabular-nums', s.prompt.length > limit && 'text-destructive')}>{s.prompt.length} / {limit}</span>
          </div>
        </div>
        {board ? <StoryboardEditor rows={board} busy={busy || reading || add.isPending} quality={quality}
          change={rows => change({ board: rows })} upload={(i, file) => void prepareMedia(new Map([[i,file]]), false)} /> :
        <div className={box}>
          <div className="flex items-center justify-between gap-2">
            <Label htmlFor="seq-scripted">{t('seq.scripted')}</Label>
            <Switch id="seq-scripted" checked={d.scripted} onCheckedChange={scripted => change({ scripted })} />
          </div>
          {d.scripted && (
            <>
              <div className="flex items-center justify-between gap-2 text-sm">
                {t('seq.count')}
                <NumberStepper label={t('seq.count')} min={1} max={renders} value={ranges.length} onChange={count => change({ count })} className="w-32" />
              </div>
              <p className="text-xs text-muted-foreground">{t('seq.sceneHelp', { n: renders })}</p>
              {tooMany && <Button size="sm" variant="outline" onClick={() => change({ count: renders })}>{t('seq.truncate', { n: renders })}</Button>}
              {ranges.map((r, i) => (
                <div key={i} className="grid gap-1.5">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <Label htmlFor={'scene-' + i}>{t('seq.scene', { n: i+1 })}</Label>
                    <span dir="ltr" className="text-xs text-muted-foreground tabular-nums">{r.startTime} – {r.endTime}</span>
                  </div>
                  <Textarea dir="auto" id={'scene-' + i} rows={3} maxLength={900} value={d.scenes[i] ?? ''}
                    placeholder={t('seq.action', { a: r.first, b: r.end })}
                    onChange={e => {
                      const scenes = [...d.scenes]
                      scenes[i] = e.target.value
                      change({ scenes })
                    }} />
                </div>
              ))}
            </>
          )}
          <Button variant="outline" size="sm" onClick={() => copy()}><Copy />{t('seq.copy', { n: ranges.length })}</Button>
          <details>
            <summary className="cursor-pointer text-sm text-primary">{t('seq.import')}</summary>
            <p className="my-2 text-xs text-muted-foreground">{t('review.scriptHint')}</p>
            {!paste && <Button type="button" variant="outline" size="sm" onClick={() => setPaste(
              ['CONTINUITY | ', 'MUSIC | ', 'SOUND | ', ...ranges.map((_, i) => 'SCENE ' + (i + 1) + ' | ')].join('\n')
            )}>{t('review.blank')}</Button>}
            <Textarea className="my-2" dir="ltr" aria-label={t('seq.import')} placeholder="CONTINUITY | …" value={paste}
              onChange={e => setPaste(e.target.value)} />
            <Button size="sm" disabled={!paste.trim()} onClick={importScenes}>{t('seq.apply')}</Button>
          </details>
        </div>}
        <div className="grid gap-3">
          <div className="flex items-center justify-between gap-2">
            <Label htmlFor="seq-tune">{t('story.advanced')}</Label>
            <Switch id="seq-tune" checked={!!d.advanced} onCheckedChange={advanced => change({advanced})} />
          </div>
          {d.advanced && <div className="grid gap-2">
            <p className="text-xs text-muted-foreground">{t('story.tuningHint')}</p>
            <EffectsPicker />
            <div><FineTuning sequence preset={status.data?.config.presets[quality]} quickMode={!board && quality === 'turbo'} /></div>
            {tuneError && <p role="alert" className="text-xs text-destructive">{tuneError}</p>}
          </div>}
          {s.keepAudio && (board ? board.some(row => row.kind !== 'clip' && row.preset === 'turbo') : quality === 'turbo') &&
            <p role="status" className="text-xs text-amber-700 dark:text-amber-400">{t('seq.quickAudio')}</p>}
          <p className="text-xs leading-relaxed text-muted-foreground">{t('seq.risk')}</p>
        </div>
      </div>
      <footer className="grid shrink-0 gap-2 border-t p-4">
        <div className="flex flex-wrap items-center justify-between gap-1.5 text-xs">
          <b dir="ltr">{validSize(canvas) ? width+' × '+height : '—'} · {stamp(seconds*24)}</b>
          <span>{t(s.keepAudio ? 'story.audioOn' : 'story.audioOff')}</span>
        </div>
        <div aria-live="polite" className="text-xs text-muted-foreground">
          {invalidPlan ? t('board.review') : ready && e ? renders === 0 ? t('board.noGpu') : t('seq.quote', { min: Math.round(e.total_minutes), usd: fmtUsd(e.cost_usd) })
            : pending ? t('seq.wait') : t('seq.unavailable')}
          {!valid && !invalidPlan && !busy && !archive && !sourceFailed && <p className="mt-1">{t(board ? 'board.review' : tooMany ? 'seq.tooMany' : 'seq.enter')}</p>}
        </div>
        <Button className="h-10 w-full" disabled={!valid || !ready || add.isPending} onClick={submit}>
          {add.isPending ? <Loader2 className="animate-spin" /> : <Play />}
          {full ? t('seq.make', { time: stamp(seconds * 24) }) : t('seq.preview')}
        </Button>
      </footer>
    </section>
  )
}
