import { Archive, ArrowLeft, Copy, Film, ImagePlus, Loader2, Play, Timer, X } from 'lucide-react'
import { useEffect, useMemo, useRef, useState } from 'react'
import { toast } from 'sonner'

import { uploadWithProgress } from '@/api/client'
import { useAddJobs } from '@/api/mutations'
import { useEstimate } from '@/api/queries'
import type { NewJobsBody, UploadResult } from '@/api/types'
import { NumberStepper } from '@/components/app/NumberStepper'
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
import { useCompose } from './composeStore'
import { grokPrompt, parseScript, stamp, timeline } from './sequence'

const durations = Array.from({ length: 8 }, (_, i) => i + 8)
const selectClass = 'rounded-md border bg-background px-2 py-1.5 text-sm tabular-nums'
const box = 'grid gap-3 rounded-lg border p-3'

export function SequencePanel() {
  const t = useT()
  const s = useCompose()
  const d = s.timing
  // Existing session drafts predate the quality selector.
  const quality = d.quality ?? 'sharp'
  const change = s.setTiming
  const add = useAddJobs()
  const sourceInput = useRef<HTMLInputElement>(null)
  const upload = useRef<AbortController | null>(null)
  const [archive, setArchive] = useState(false)
  const [progress, setProgress] = useState<number | null>(null)
  useEffect(() => () => upload.current?.abort(), [])
  const busy = progress !== null
  // An empty string marks an incomplete source, even after refreshing the tab.
  // Only an explicit removal may switch a failed upload back to text.
  const sourceFailed = !busy && d.opening === ''
  const setFile = async (file: File) => {
    if (upload.current) return
    const request = new AbortController()
    upload.current = request
    change({ opening: '' })
    setProgress(0)
    try {
      const result = await uploadWithProgress<UploadResult>('/api/upload/start-frame', file,
        p => setProgress(Math.round(100 * p)), request.signal)
      if (!request.signal.aborted && useCompose.getState().timing.opening === '' && result.key.endsWith('.png')) {
        change({ opening: result.key })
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
  const full = s.sequence !== 'preview'
  const { duration, take, lengths, count, style } = d
  const timing = useMemo(() => timeline({ duration, take, lengths, count, style }, !full),
    [duration, take, lengths, count, style, full])
  const { plan, ranges, seconds, visible } = timing
  const renders = plan.length
  const text = s.prompt.trim()
  const limit = d.scripted ? 800 : 1800
  const scenes = d.scripted ? ranges.map((_, i) => d.scenes[i]?.trim() ?? '') : []
  const tooMany = d.scripted && d.count > renders && d.scenes.slice(renders, d.count).some(v => v?.trim())
  const valid = !busy && !archive && !sourceFailed && text && s.prompt.length <= limit && !tooMany && scenes.every(v => v && v.length <= 900)
    && (!s.keepAudio || (s.sound.length <= 400 && s.music.length <= 400))
  // Estimate locally chosen lengths without transferring story text on every keystroke.
  const prices = useMemo<NewJobsBody>(() => ({
    prompts: 'Estimate', split: 'single', mode: 't2v', sequence: full ? 'custom' : 'preview',
    seconds, continuity: d.style, preset: quality, count: 1,
    ...(full ? { segment_seconds: d.take, segment_lengths: plan } : {}),
    ...(s.portrait ? { width: 768, height: 1344 } : {}),
  }), [seconds, full, d.style, d.take, plan, s.portrait, quality])
  const debounced = useDebouncedValue(prices, 250)
  const quote = useEstimate(debounced)
  const e = quote.data
  const pending = debounced !== prices || quote.isPlaceholderData || quote.isPending
  const ready = !pending && !quote.isError && e?.renders === renders && e.seconds === seconds
    && e.preset === quality && e.continuity === d.style && e.sequence_plan?.join() === plan.join() && e.visible_frames?.join() === visible.join()
  const submit = () => {
    if (!valid || !ready || add.isPending) return
    add.mutate({ ...prices, prompts: text, scenes, keep_audio: s.keepAudio,
      ...(d.opening ? { mode: 'i2v' as const, ref_images: [d.opening] } : {}),
      ...(s.keepAudio ? { music: s.music.trim(), sound: s.sound.trim() } : {}) })
  }
  const copy = async () => {
    const value = grokPrompt(timing, text, !!d.opening)
    try {
      await navigator.clipboard.writeText(value)
      showInstructions('')
      toast.success(t('seq.copied', { n: ranges.length }))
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
    <section className="flex min-h-0 flex-1 flex-col overflow-hidden rounded-xl border bg-card" aria-label={t('seq.title')}>
      <header className="flex h-12 shrink-0 items-center gap-2 border-b px-4">
        <Film className="size-4 text-primary" />
        <h2 className="text-sm font-semibold">{t('seq.title')}</h2>
        <Button size="sm" variant="ghost" className="ms-auto" onClick={() => s.setSequence(null)}>
          <ArrowLeft className="rtl:rotate-180" />{t('seq.back')}
        </Button>
      </header>
      <div className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto p-4">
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
                {busy ? (progress === 100 ? t('seq.extracting') : t('seq.reading', { n: progress })) : sourceFailed ? t('seq.sourceError')
                  : d.opening ? t('seq.startSet') : t('seq.textOnly')}
              </p>
            </div>
            {!busy && (d.opening || sourceFailed) && (
              <Button size="sm" variant="ghost" disabled={add.isPending} onClick={() => change({ opening: null })}>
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
          {archive && <ExtendSourceDialog open onOpenChange={setArchive} onFrame={opening => change({ opening })} />}
        </div>
        <div className={box}>
          <div className="flex flex-wrap items-baseline justify-between gap-2">
            <b className="text-lg tabular-nums" dir="ltr">{stamp(seconds * 24)}</b>
            <span className="text-xs text-muted-foreground">{t('seq.process', { n: renders })}</span>
          </div>
          <fieldset className="grid gap-1.5">
            <legend className="mb-1.5 text-xs font-medium">{t('seq.quality')}</legend>
            <div className="grid grid-cols-2 gap-2">
              {(['turbo', 'sharp'] as const).map(value => (
                <button type="button" key={value} aria-pressed={quality === value}
                  className={cn('rounded-md border px-3 py-2 text-sm font-medium hover:bg-muted',
                    quality === value && 'border-primary bg-primary/10 text-primary')}
                  onClick={() => change({ quality: value })}>
                  {t(value === 'turbo' ? 'seq.quick' : 'seq.sharp')}
                </button>
              ))}
            </div>
            {quality === 'turbo' && s.keepAudio &&
              <p role="status" className="text-xs text-amber-700 dark:text-amber-400">{t('seq.quickAudio')}</p>}
          </fieldset>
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
        <div className="grid gap-2">
          <Label htmlFor="compose-prompt">{t(d.scripted ? 'seq.fixed' : 'seq.prompt')}</Label>
          <Textarea id="compose-prompt" className="min-h-28 resize-y leading-relaxed" dir="auto"
            placeholder={t('seq.placeholder')} value={s.prompt} onChange={e => s.setPrompt(e.target.value)} maxLength={limit} />
          <div className="flex justify-between gap-3 text-xs text-muted-foreground">
            <p>{t('seq.tip')}</p>
            <span dir="ltr" className={cn('shrink-0 tabular-nums', s.prompt.length > limit && 'text-destructive')}>{s.prompt.length} / {limit}</span>
          </div>
        </div>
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
          <Button variant="outline" size="sm" onClick={copy}><Copy />{t('seq.copy', { n: ranges.length })}</Button>
          {instructions && <Textarea dir="ltr" readOnly onFocus={e => e.target.select()} value={instructions} aria-label="Grok" />}
          <details>
            <summary className="cursor-pointer text-sm text-primary">{t('seq.import')}</summary>
            <Textarea className="my-2" dir="ltr" aria-label={t('seq.import')} placeholder="CONTINUITY | …" value={paste}
              onChange={e => setPaste(e.target.value)} />
            <Button size="sm" disabled={!paste.trim()} onClick={importScenes}>{t('seq.apply')}</Button>
          </details>
        </div>
        <div className="grid gap-3">
          <div className="flex items-center justify-between gap-2">
            <Label htmlFor="seq-portrait">{t('seq.portrait')} · <b dir="ltr">{s.portrait ? '768 × 1344' : '1344 × 768'}</b></Label>
            <Switch id="seq-portrait" aria-label={t('seq.portrait')} checked={s.portrait} onCheckedChange={s.setPortrait} />
          </div>
          <div className="flex items-center justify-between gap-2">
            <Label htmlFor="seq-sound">{t('seq.sound')}</Label>
            <Switch id="seq-sound" checked={s.keepAudio} onCheckedChange={s.setKeepAudio} />
          </div>
          {s.keepAudio && <>
            <Label htmlFor="seq-music">{t('seq.music')}</Label>
            <Textarea id="seq-music" dir="auto" maxLength={400} value={s.music} onChange={e => s.setMusic(e.target.value)} />
            <Label htmlFor="seq-ambience">{t('seq.ambience')}</Label>
            <Textarea id="seq-ambience" dir="auto" maxLength={400} value={s.sound} onChange={e => s.setSound(e.target.value)} />
          </>}
          <p className="text-xs leading-relaxed text-muted-foreground">{t('seq.risk')}</p>
        </div>
      </div>
      <footer className="grid shrink-0 gap-2 border-t p-4">
        <div aria-live="polite" className="text-xs text-muted-foreground">
          {ready && e ? t('seq.quote', { min: Math.round(e.total_minutes), usd: fmtUsd(e.cost_usd) })
            : pending ? t('seq.wait') : t('seq.unavailable')}
          {!valid && !busy && !archive && !sourceFailed && <p className="mt-1">{t(tooMany ? 'seq.tooMany' : 'seq.enter')}</p>}
        </div>
        <Button className="h-10 w-full" disabled={!valid || !ready || add.isPending} onClick={submit}>
          {add.isPending ? <Loader2 className="animate-spin" /> : <Play />}
          {full ? t('seq.make', { time: stamp(seconds * 24) }) : t('seq.preview')}
        </Button>
      </footer>
    </section>
  )
}
