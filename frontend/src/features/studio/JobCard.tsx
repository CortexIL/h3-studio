import {
  AlertTriangle,
  Ban,
  Clock,
  Download,
  Expand,
  MoreHorizontal,
  Repeat,
  RotateCcw,
  RotateCw,
  Maximize2,
  Trash2,
  X,
  EyeOff,
} from 'lucide-react'
import { memo } from 'react'
import { toast } from 'sonner'

import { useCancelJob, useDeleteClip, useRemoveFromFeed, useRetryJob, useRunAgain, useUpscale } from '@/api/mutations'
import type { Job } from '@/api/types'
import { useConfirm } from '@/components/app/confirm'
import { Elapsed } from '@/components/app/Elapsed'
import { LazyVideo } from '@/components/app/LazyVideo'
import { RefThumb } from '@/components/app/RefThumb'
import { StatusBadge } from '@/components/app/StatusBadge'
import { Button } from '@/components/ui/button'
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu'
import { useMadeByOther } from '@/features/projects/useMadeByOther'
import { useClipViewer } from '@/features/viewer/useClipViewer'
import { useT } from '@/i18n'
import { modeLabel, presetLabel } from '@/lib/format'
import { downloadUrl } from '@/lib/media'
import { cn } from '@/lib/utils'

import { useCompose } from './composeStore'
import { TakeReview } from './TakeReview'

function Stage({ job, onRetry }: { job: Job; onRetry?: () => void }) {
  const t = useT()
  const { open } = useClipViewer()
  if (job.status === 'done' && job.video_url) {
    return (
      <div className="relative grid place-items-center bg-black">
        <LazyVideo src={job.video_url} poster={job.poster_url} label={t('job.clipLabel', { prompt: job.prompt.slice(0, 80) })} />
        <Button
          size="icon"
          variant="secondary"
          className="absolute top-2 end-2 size-8 bg-black/60 hover:bg-black/80"
          aria-label={t('job.openViewer')}
          onClick={() => open(job.id)}
        >
          <Expand className="size-4" />
        </Button>
      </div>
    )
  }
  const firstRef = job.ref_images[0]
  const saved = job.sequence_done ?? 0
  const total = job.sequence_plan?.length ?? 0
  const repair = job.sequence_repair
  return (
    // Nothing to watch yet, so no need for a full 16:9 box: short when
    // stacked, and as tall as the details beside it otherwise.
    <div className="relative grid aspect-[12/5] place-items-center overflow-hidden bg-background @lg:aspect-auto @lg:min-h-36">
      {firstRef ? <RefThumb objectKey={firstRef} className="absolute inset-0 size-full opacity-20" /> : null}
      {job.status === 'running' ? (
        <div className="absolute inset-0 animate-pulse bg-gradient-to-r from-transparent via-info/10 to-transparent" />
      ) : null}
      <div className="relative grid justify-items-center gap-1.5 px-4 text-center">
        {job.status === 'queued' ? (
          <>
            <Clock className="size-5 text-muted-foreground" />
            <p className="text-sm font-medium">{saved ? t('review.resume') : t('job.waiting')}</p>
            <p className="text-xs text-muted-foreground">
              {job.queue_position === 0
                ? t('job.nextUp')
                : job.queue_position
                  ? t('job.ahead', { n: job.queue_position })
                  : t('job.inQueue')}{' '}
              {!saved && t('job.notCharged')}
            </p>
          </>
        ) : job.status === 'running' ? (
          <>
            <RotateCw className="size-5 animate-spin text-info" />
            <p className="text-sm font-medium">
              {repair?.state === 'running' ? t('review.running', { n: repair.index + 1 })
                : !total ? t('job.generating') : saved >= total ? t('seq.joining')
                : t('review.making', { n: saved + 1, total })}
            </p>
            <p className="text-xs text-muted-foreground">{job.started_at ? <Elapsed since={job.started_at} /> : t('job.starting')}</p>
          </>
        ) : job.status === 'failed' ? (
          <>
            <AlertTriangle className="size-5 text-destructive" />
            <p className="text-sm font-medium">{t('job.failed')}</p>
            {job.error ? <p className="line-clamp-2 max-w-xs text-xs text-muted-foreground">{job.error}</p> : null}
            {onRetry ? (
              <Button size="sm" variant="outline" className="mt-1" onClick={onRetry}>
                <RotateCw /> {t('common.retry')}
              </Button>
            ) : null}
          </>
        ) : job.status === 'cancelled' ? (
          <>
            <Ban className="size-5 text-muted-foreground" />
            <p className="text-sm font-medium text-muted-foreground">{t('job.cancelled')}</p>
          </>
        ) : (
          <p className="text-sm text-muted-foreground">{t('job.gone')}</p>
        )}
      </div>
    </div>
  )
}

function JobCardImpl({ job }: { job: Job }) {
  const t = useT()
  const confirm = useConfirm()
  const { open } = useClipViewer()
  const cancel = useCancelJob()
  const remove = useRemoveFromFeed()
  const retry = useRetryJob()
  const again = useRunAgain()
  const upscale = useUpscale()
  const deleteClip = useDeleteClip()
  const byOther = useMadeByOther(job.made_by)
  // A retry renders again, so the server wants both rights.
  const canRetry = job.can_manage && job.can_make

  const useAgain = () => {
    useCompose.getState().loadFromJob(job)
    document.getElementById('compose-prompt')?.focus()
    toast.success(t('clip.copiedToForm'))
  }

  const onCancel = () => {
    if (job.status !== 'running') {
      cancel.mutate(job.id)
      return
    }
    void confirm({
      title: t('job.cancelTitle'),
      description: t('job.cancelDesc'),
      confirmLabel: t('job.cancelConfirm'),
      cancelLabel: t('job.keepIt'),
      destructive: true,
      action: () => cancel.mutateAsync(job.id),
    })
  }

  const onDelete = () =>
    void confirm({
      title: t('clip.deleteTitle'),
      description: t('clip.deleteDesc'),
      confirmLabel: t('clip.deleteConfirm'),
      destructive: true,
      action: () => deleteClip.mutateAsync(job.id),
    })

  const renders = job.sequence_plan?.length ?? (job.seconds === 60 ? 7 : 2)
  const qualities = job.sequence_board
    ? [...new Set(job.sequence_board.filter(row => row.kind !== 'clip').map(row => presetLabel(row.preset)))]
    : [presetLabel(job.preset)]
  const isDone = job.status === 'done' && Boolean(job.video_url)
  const active = job.status === 'queued' || job.status === 'running'

  return (
    <article
      className={cn(
        'grid overflow-hidden rounded-lg border bg-card @lg:grid-cols-[minmax(200px,42%)_1fr]',
        job.status === 'running' && 'border-info/35',
      )}
    >
      <Stage job={job} onRetry={canRetry ? () => retry.mutate(job.id) : undefined} />
      <div className="flex min-w-0 flex-col gap-3 p-3.5">
        <div className="grid gap-1">
          {job.label && (
            <p className="truncate font-mono text-xs font-semibold" dir="auto">
              {job.label}
            </p>
          )}
          <p className="line-clamp-4 text-sm leading-relaxed whitespace-pre-wrap">{job.prompt}</p>
        </div>
        <div className="flex flex-wrap items-center gap-1.5 text-2xs text-muted-foreground">
          <StatusBadge status={job.status} />
            {job.status === 'running' && job.rendering_slot && (
              <span dir="ltr" className="rounded-full border border-info/40 px-2 py-0.5 font-medium text-info">Pod {job.rendering_slot}</span>
            )}
          <span className="rounded-full border px-2 py-0.5">{t('time.seconds', { n: job.seconds })}</span>
          {qualities.length > 0 && <span className="rounded-full border px-2 py-0.5">{qualities.join(' + ')}</span>}
          <span className="rounded-full border px-2 py-0.5">{job.sequence_done == null ? modeLabel(job.mode) : t('seq.title')}</span>
          {byOther ? <span className="rounded-full border px-2 py-0.5">{t('clip.by', { name: byOther })}</span> : null}
        </div>
        {job.sequence_done != null && !isDone && (
          <div className="grid gap-1 text-xs text-muted-foreground" aria-live="polite">
            <span>{t('seq.progress', { n: job.sequence_done, total: renders })}</span>
            <progress className="h-1 w-full accent-primary" max={renders} value={job.sequence_done} />
          </div>
        )}
        {Boolean(job.sequence_done && job.sequence_frames?.length) && <TakeReview job={job} />}
        {job.ref_images.length ? (
          <div className="flex gap-1.5">
            {job.ref_images.slice(0, 4).map((key) => (
              <RefThumb key={key} objectKey={key} className="size-9 rounded border" />
            ))}
          </div>
        ) : null}
        <div className="mt-auto flex flex-wrap items-center gap-1.5">
          {job.can_make ? (
            <Button size="sm" variant="outline" onClick={useAgain}>
              <RotateCcw /> {t('job.useAgain')}
            </Button>
          ) : null}
          {isDone && job.video_url ? (
            <Button size="sm" variant="ghost" asChild>
              <a href={downloadUrl(job.video_url)} download>
                <Download /> {t('common.download')}
              </a>
            </Button>
          ) : null}
          {active && job.can_manage ? (
            <Button size="sm" variant="ghost" onClick={onCancel} disabled={cancel.isPending}>
              <X /> {t('common.cancel')}
            </Button>
          ) : null}
          <div className="flex-1" />
          {job.status !== 'running' ? (
            <DropdownMenu>
              <DropdownMenuTrigger asChild>
                <Button size="icon" variant="ghost" className="size-8" aria-label={t('job.more')}>
                  <MoreHorizontal className="size-4" />
                </Button>
              </DropdownMenuTrigger>
              <DropdownMenuContent align="end" className="w-52">
                {isDone ? (
                  <>
                    <DropdownMenuItem onSelect={() => open(job.id)}>
                      <Expand /> {t('common.open')}
                    </DropdownMenuItem>
                    {job.can_make ? (
                      <DropdownMenuItem onSelect={() => again.mutate(job.id)}>
                        <Repeat /> {t('clip.runAgain')}
                      </DropdownMenuItem>
                    ) : null}
                    {job.can_make && job.mode !== 'upscale' ? (
                      <>
                        <DropdownMenuItem onSelect={() => upscale.mutate({ id: job.id, deliver: '2x' })}>
                          <Maximize2 /> {t('job.upscale2x')}
                        </DropdownMenuItem>
                        <DropdownMenuItem onSelect={() => upscale.mutate({ id: job.id, deliver: '1080p' })}>
                          <Maximize2 /> {t('job.upscale1080')}
                        </DropdownMenuItem>
                      </>
                    ) : null}
                    {job.can_manage ? <DropdownMenuSeparator /> : null}
                  </>
                ) : null}
                {canRetry && (job.status === 'failed' || job.status === 'cancelled') ? (
                  <DropdownMenuItem onSelect={() => retry.mutate(job.id)}>
                    <RotateCw /> {t('common.retry')}
                  </DropdownMenuItem>
                ) : null}
                {job.can_manage ? (
                  <DropdownMenuItem onSelect={() => remove.mutate(job.id)}>
                    <EyeOff /> {t(job.status === 'queued' ? 'job.removeQueue' : 'job.removeList')}
                  </DropdownMenuItem>
                ) : null}
                {isDone && job.can_manage ? (
                  <DropdownMenuItem variant="destructive" onSelect={onDelete}>
                    <Trash2 /> {t('clip.delete')}
                  </DropdownMenuItem>
                ) : null}
              </DropdownMenuContent>
            </DropdownMenu>
          ) : null}
        </div>
      </div>
    </article>
  )
}

/**
 * Memoised on the job object itself. React Query keeps an unchanged job the
 * same object across polls, so a card - and the video playing in it - is left
 * alone unless its own job changed.
 */
export const JobCard = memo(JobCardImpl)
