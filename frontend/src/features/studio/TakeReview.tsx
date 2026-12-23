import { useQueryClient } from '@tanstack/react-query'
import { Check, Film, LoaderCircle } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import { toast } from 'sonner'

import { request } from '@/api/client'
import { keys } from '@/api/keys'
import { useEstimate } from '@/api/queries'
import type { Job } from '@/api/types'
import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { Textarea } from '@/components/ui/textarea'
import { useT } from '@/i18n'
import { errorMessage } from '@/lib/errors'
import { fmtUsd } from '@/lib/format'

import { align, stamp, readQuality } from './sequence'
import { boardTimeline } from './storyboard'

function Player({ path, final, start, end }: {
  path: string; final: string | null; start: number; end: number
}) {
  const t = useT()
  const [source, setSource] = useState(final)
  const [failed, setFailed] = useState(false)
  useEffect(() => {
    if (final) return
    const ctrl = new AbortController()
    let url: string | undefined
    // Fetch once per selection. The player's range requests then stay local.
    void fetch(path, { signal: ctrl.signal, cache: 'no-store' }).then(async res => {
      if (!res.ok) throw new Error('preview')
      const blob = await res.blob()
      if (ctrl.signal.aborted) return
      url = URL.createObjectURL(blob)
      setSource(url)
    }).catch(() => { if (!ctrl.signal.aborted) setFailed(true) })
    return () => {
      ctrl.abort()
      if (url) URL.revokeObjectURL(url)
    }
  }, [path, final])
  return (
    <div className="grid min-h-36 place-items-center overflow-hidden rounded-lg bg-black text-sm text-white">
      {failed ? <p role="alert">{t('review.unavailable')}</p> : source ? (
        <video className="max-h-[40vh] w-full" controls playsInline src={source}
          onError={() => setFailed(true)}
          onLoadedMetadata={e => { if (final) e.currentTarget.currentTime = start / 24 }}
          onPlay={e => {
            const v = e.currentTarget
            if (final && (v.currentTime >= end / 24 || v.currentTime < start / 24)) v.currentTime = start / 24
          }}
          onTimeUpdate={e => {
            const v = e.currentTarget
            if (final && v.currentTime >= end / 24 && !v.paused) v.pause()
          }} />
      ) : <LoaderCircle className="size-5 animate-spin" />}
    </div>
  )
}

function Browser({ job }: { job: Job }) {
  const t = useT()
  const cache = useQueryClient()
  const frames = job.sequence_frames ?? []
  const done = Math.min(job.sequence_done ?? 0, frames.length)
  const [selected, setSelected] = useState(done - 1)
  const i = Math.min(selected, done - 1)
  const rail = useRef<HTMLDivElement>(null)
  useEffect(() => {
    rail.current?.children[i]?.scrollIntoView?.({ block: 'nearest', inline: 'nearest' })
  }, [i])
  const [original, setOriginal] = useState(false)
  const [editing, setEditing] = useState(false)
  const [prompt, setPrompt] = useState('')
  const [sending, setSending] = useState(false)
  const final = job.status === 'done'
  const fixed = job.sequence_fixed?.includes(i)
  const repair = job.sequence_repair
  const busy = repair?.state === 'pending' || repair?.state === 'running'
  const quality = job.sequence_board
    ? boardTimeline(job.sequence_board.map(row => ({ ...row, text: '' }))).presets[i] : job.preset
  const active = (job.status === 'running' || job.status === 'queued') && done < frames.length
  const manage = active && job.can_manage && job.can_make
  const editable = manage && !busy && i > 0 && i < done - 1 && quality != null
  const start = frames.slice(0, i).reduce((a, b) => a + b, 0)
  const count = frames[i] ?? 0
  const end = start + count
  const root = '/api/jobs/' + encodeURIComponent(job.id) + '/takes/' + (i + 1)
  const path = root + '/preview' + (fixed && original ? '?original=true' : '')
  const quote = useEstimate(editing && editable && !fixed ? {
    prompts: 'Estimate', split: 'single', mode: 'flf2v', count: 1,
    seconds: Math.max(4, Math.ceil(count / 24)), preset: readQuality(quality) ?? 'sharp',
    width: job.width ? align(job.width) : undefined, height: job.height ? align(job.height) : undefined,
    steps: job.steps ?? undefined,
  } : null)
  const estimate = quote.isPlaceholderData ? undefined : quote.data
  async function save(restore: boolean) {
    if (!editable || sending || (!restore && (!prompt.trim() || !estimate || fixed))) return
    setSending(true)
    try {
      await request(root + '/repair', restore ? { method: 'DELETE' } : { method: 'POST', json: { prompt: prompt.trim() } })
      setEditing(false)
      setPrompt('')
      setOriginal(false)
      toast.success(t(restore ? 'review.restored' : 'review.accepted'))
    } catch (error) {
      toast.error(errorMessage(error))
    } finally {
      await cache.invalidateQueries({ queryKey: keys.jobs })
      setSending(false)
    }
  }
  return (
    <>
      <DialogHeader>
        <DialogTitle>{t('review.part', { n: i + 1 })} <span className="font-normal text-muted-foreground" dir="ltr">{stamp(start)} – {stamp(end)}</span></DialogTitle>
        <DialogDescription>{t('seq.progress', { n: done, total: frames.length })}</DialogDescription>
      </DialogHeader>
      <Player key={String(final) + path + String(fixed)} path={path} final={final ? job.video_url : null} start={start} end={end} />
      <div ref={rail} className="flex min-w-0 gap-1.5 overflow-x-auto p-1">
        {frames.slice(0, done).map((count, k) => (
          <Button key={k} size="sm" variant={i === k ? 'default' : 'outline'} className="shrink-0"
            aria-pressed={i === k} aria-label={t('review.part', { n: k + 1 })} disabled={sending}
            onClick={() => {
              if (i === k) return
              setSelected(k); setEditing(false); setOriginal(false); setPrompt('')
            }}>
            {job.sequence_fixed?.includes(k) && <Check className="size-3" />}
            {k + 1} <span dir="ltr" className="text-xs opacity-75">{stamp(count)}</span>
          </Button>
        ))}
      </div>
      {fixed && !final && <div className="flex flex-wrap gap-2">
        <Button size="sm" variant="outline" onClick={() => setOriginal(!original)}>
          {t(original ? 'review.corrected' : 'review.original')}
        </Button>
        {editable && <Button size="sm" variant="secondary" disabled={sending} onClick={() => save(true)}>{t('review.restore')}</Button>}
      </div>}
      {busy && <p className="text-sm" role="status">{t(repair.state === 'pending' ? 'review.pending' : 'review.running', { n: repair.index + 1 })}</p>}
      {manage && !busy && !editable && <p className="text-sm text-muted-foreground">
        {t(quality == null ? 'review.clip' : i === done - 1 ? 'review.locked' : 'review.first')}
      </p>}
      {editable && !fixed && (!editing
        ? <Button variant="outline" onClick={() => setEditing(true)}>{t('review.edit', { n: i + 1 })}</Button>
        : <div className="grid gap-2">
          <p className="text-sm text-muted-foreground">{t('review.hint', { prev: i, next: i + 2 })}</p>
          <Textarea dir="auto" maxLength={900} aria-label={t('review.action')} placeholder={t('review.action')}
            value={prompt} disabled={sending} onChange={e => setPrompt(e.target.value)} />
          <div className="flex flex-wrap items-center justify-between gap-2">
            <Button variant="ghost" disabled={sending} onClick={() => setEditing(false)}>{t('common.cancel')}</Button>
            <Button disabled={!prompt.trim() || !estimate || sending} onClick={() => save(false)}>
              {estimate ? t('review.pay', { usd: fmtUsd(estimate.cost_usd) }) : quote.isError ? t('review.noQuote') : '…'}
            </Button>
          </div>
        </div>)}
    </>
  )
}

export function TakeReview({ job }: { job: Job }) {
  const [open, setOpen] = useState(false)
  const repair = job.sequence_repair
  const t = useT()
  return (
    <div className="grid gap-1">
      <Button size="sm" variant="outline" className="justify-self-start" onClick={() => setOpen(true)}>
        <Film className="size-4" />{t('review.open', { n: job.sequence_done ?? 0 })}
      </Button>
      {repair && repair.state !== 'applied' && <span className="text-xs text-muted-foreground" role="status">
        {t(repair.state === 'pending' ? 'review.pending' : repair.state === 'running' ? 'review.running' : 'review.failed', { n: repair.index + 1 })}
      </span>}
      <Dialog open={open} onOpenChange={setOpen}>
        {open && <DialogContent className="max-h-[90dvh] min-w-0 grid-cols-[minmax(0,1fr)] overflow-y-auto sm:max-w-2xl">
          <Browser job={job} />
        </DialogContent>}
      </Dialog>
    </div>
  )
}
