/** The Lab: developers try add-ons before they reach the studio.
 *
 * Two experiments, both made of ordinary clips in the developer's own
 * "My clips", labelled "Lab <run> · <version>" by the server:
 *  - Compare: one picture and one description, rendered once per version with
 *    the same seed, so the only difference between the clips is the version.
 *  - 1080p: a finished clip redrawn at Full HD, beside today's enlargement.
 * Results are grouped by run and shown side by side.
 */
import { FlaskConical, ImagePlus, Loader2, X } from 'lucide-react'
import { useMemo, useRef, useState, type ReactNode } from 'react'

import { uploadWithProgress } from '@/api/client'
import { useLabCompare, useLabRedraw } from '@/api/mutations'
import { useJobs, useLabJobs, useMe } from '@/api/queries'
import type { Job, UploadResult } from '@/api/types'
import { EmptyState } from '@/components/app/EmptyState'
import { LazyVideo } from '@/components/app/LazyVideo'
import { Page } from '@/components/app/Page'
import { StatusBadge } from '@/components/app/StatusBadge'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Switch } from '@/components/ui/switch'
import { Textarea } from '@/components/ui/textarea'
import { ToggleGroup, ToggleGroupItem } from '@/components/ui/toggle-group'
import { errorMessage } from '@/lib/errors'
import { fmtDuration } from '@/lib/format'
import { useDocumentTitle } from '@/lib/hooks'
import { useT, type Key } from '@/i18n'

/** The server's order and names (app/routes/lab.py VERSIONS). */
const VERSIONS: { id: string; name: Key; what: Key }[] = [
  { id: 'balanced', name: 'lab.v.balanced', what: 'lab.v.balancedWhat' },
  { id: 'sharp', name: 'lab.v.sharp', what: 'lab.v.sharpWhat' },
  { id: 'sharp_plus', name: 'lab.v.sharpPlus', what: 'lab.v.sharpPlusWhat' },
  { id: 'lab_vdn', name: 'lab.v.vdn', what: 'lab.v.vdnWhat' },
  { id: 'lab_pika', name: 'lab.v.pika', what: 'lab.v.pikaWhat' },
]
// New experiments must not add a paid clip to an existing comparison by default.
const DEFAULT_VERSIONS = ['balanced', 'sharp', 'lab_vdn', 'lab_pika']
const LENGTHS = [5, 10, 13, 15]

/** "Lab 3f9c · VDN" -> ["3f9c", "VDN"]. */
function splitLabel(label: string | null): [string, string] {
  const rest = (label ?? '').replace(/^Lab /, '')
  const at = rest.indexOf(' · ')
  return at < 0 ? [rest, ''] : [rest.slice(0, at), rest.slice(at + 3)]
}

/** A labelled group of controls. Not the app's Field: that one wraps a single input. */
function Group({ label, hint, children }: { label: string; hint?: string; children: ReactNode }) {
  return (
    <div className="grid gap-1.5">
      <p className="text-sm font-medium">{label}</p>
      {children}
      {hint ? <p className="text-xs text-muted-foreground">{hint}</p> : null}
    </div>
  )
}

function ComparePanel() {
  const t = useT()
  const compare = useLabCompare()
  const fileInput = useRef<HTMLInputElement>(null)
  const [prompt, setPrompt] = useState('')
  const [image, setImage] = useState<UploadResult | null>(null)
  const [uploading, setUploading] = useState(false)
  const [uploadError, setUploadError] = useState<string | null>(null)
  const [seconds, setSeconds] = useState(5)
  const [versions, setVersions] = useState<string[]>(DEFAULT_VERSIONS)
  const [sound, setSound] = useState(true)

  const pick = (file: File | undefined) => {
    if (!file) return
    setUploading(true)
    setUploadError(null)
    uploadWithProgress<UploadResult>('/api/upload', file)
      .then(setImage)
      .catch((err: unknown) => setUploadError(errorMessage(err)))
      .finally(() => setUploading(false))
  }

  const blocked = !prompt.trim() ? t('lab.needWords') : versions.length === 0 ? t('lab.needVersion') : null

  return (
    <Card>
      <CardHeader>
        <CardTitle>{t('lab.compareTitle')}</CardTitle>
        <CardDescription>{t('lab.compareDesc')}</CardDescription>
      </CardHeader>
      <CardContent className="grid gap-4">
        <Group label={t('lab.picture')} hint={t('lab.pictureHint')}>
          <div className="flex items-center gap-2">
            <input
              ref={fileInput}
              type="file"
              accept="image/*"
              className="hidden"
              onChange={(e) => pick(e.target.files?.[0])}
            />
            <Button type="button" variant="outline" disabled={uploading} onClick={() => fileInput.current?.click()}>
              {uploading ? <Loader2 className="animate-spin" /> : <ImagePlus />}
              {image ? t('lab.pictureChange') : t('lab.pictureAdd')}
            </Button>
            {image ? (
              <span className="inline-flex min-w-0 items-center gap-1 text-sm text-muted-foreground">
                <span className="truncate">{image.name}</span>
                <Button size="icon" variant="ghost" className="size-7" aria-label={t('lab.pictureRemove')} onClick={() => setImage(null)}>
                  <X className="size-4" />
                </Button>
              </span>
            ) : null}
          </div>
          {uploadError ? <p role="alert" className="text-sm text-destructive">{uploadError}</p> : null}
        </Group>
        <Group label={t('lab.words')}>
          <Textarea aria-label={t('lab.words')} value={prompt} onChange={(e) => setPrompt(e.target.value)} rows={3} placeholder={t('lab.wordsPlaceholder')} />
        </Group>
        <div className="flex flex-wrap items-center gap-2">
          <Button
            type="button"
            size="sm"
            variant="outline"
            onClick={() => {
              setVersions(['sharp', 'sharp_plus'])
              setSeconds(13)
              setSound(true)
            }}
          >
            {t('lab.sharpPair')}
          </Button>
          <span className="text-xs text-muted-foreground">{t('lab.sharpPairHint')}</span>
        </div>
        <Group label={t('lab.length')}>
          <ToggleGroup type="single" variant="outline" value={String(seconds)} onValueChange={(v) => v && setSeconds(Number(v))}>
            {LENGTHS.map((s) => (
              <ToggleGroupItem key={s} value={String(s)}>
                {t('lab.seconds', { n: s })}
              </ToggleGroupItem>
            ))}
          </ToggleGroup>
        </Group>
        <Group label={t('lab.versions')} hint={t('lab.versionsHint')}>
          <ToggleGroup type="multiple" variant="outline" value={versions} onValueChange={setVersions} spacing={1} className="flex-wrap justify-start">
            {VERSIONS.map((v) => (
              <ToggleGroupItem key={v.id} value={v.id} title={t(v.what)}>
                <bdi>{t(v.name)}</bdi>
              </ToggleGroupItem>
            ))}
          </ToggleGroup>
          <ul className="mt-2 space-y-1 text-xs text-muted-foreground">
            {VERSIONS.filter((v) => versions.includes(v.id)).map((v) => (
              <li key={v.id}>
                <bdi className="font-medium text-foreground">{t(v.name)}</bdi> · {t(v.what)}
              </li>
            ))}
          </ul>
        </Group>
        <label className="flex items-center gap-2 text-sm">
          <Switch checked={sound} onCheckedChange={setSound} />
          {t('lab.sound')}
        </label>
        <div className="flex flex-wrap items-center gap-3">
          <Button
            disabled={Boolean(blocked) || uploading || compare.isPending}
            onClick={() =>
              compare.mutate({ prompt, image: image?.key ?? null, seconds, versions, keep_audio: sound })
            }
          >
            {compare.isPending ? <Loader2 className="animate-spin" /> : <FlaskConical />}
            {t('lab.makeN', { n: versions.length })}
          </Button>
          {blocked ? <p className="text-sm text-muted-foreground">{blocked}</p> : null}
        </div>
      </CardContent>
    </Card>
  )
}

function RedrawPanel() {
  const t = useT()
  const feed = useJobs()
  const redraw = useLabRedraw()
  const finished = (feed.data?.jobs ?? [])
    .filter((j) => j.status === 'done' && j.mode !== 'upscale' && j.video_url)
    .slice(0, 8)
  return (
    <Card>
      <CardHeader>
        <CardTitle>{t('lab.redrawTitle')}</CardTitle>
        <CardDescription>{t('lab.redrawDesc')}</CardDescription>
      </CardHeader>
      <CardContent>
        {finished.length === 0 ? (
          <p className="text-sm text-muted-foreground">{t('lab.redrawNone')}</p>
        ) : (
          <ul className="grid gap-3 sm:grid-cols-2">
            {finished.map((j) => (
              <li key={j.id} className="grid gap-2 rounded-md border p-2">
                <LazyVideo src={j.video_url!} poster={j.poster_url} label={j.label ?? j.prompt} className="aspect-video w-full rounded" />
                <p className="line-clamp-2 text-xs text-muted-foreground">{j.label ?? j.prompt}</p>
                <Button size="sm" variant="outline" disabled={redraw.isPending} onClick={() => redraw.mutate(j.id)}>
                  {t('lab.redrawButton')}
                </Button>
              </li>
            ))}
          </ul>
        )}
      </CardContent>
    </Card>
  )
}

function ResultTile({ job, name }: { job: Job; name: string }) {
  const t = useT()
  return (
    <figure className="grid content-start gap-1.5">
      <figcaption className="flex items-center justify-between gap-2 text-sm font-medium">
        <span className="truncate" dir="auto">{name}</span>
        <StatusBadge status={job.status} />
      </figcaption>
      {job.status === 'done' && job.video_url ? (
        <LazyVideo src={job.video_url} poster={job.poster_url} label={name} className="aspect-video w-full rounded-md bg-muted" />
      ) : (
        <div className="grid aspect-video place-items-center rounded-md border border-dashed p-3 text-center text-xs text-muted-foreground">
          {job.status === 'failed' ? (job.error ?? t('lab.failed')) : job.status === 'running' ? t('lab.making') : t('lab.waiting')}
        </div>
      )}
      {job.status === 'done' && job.started_at != null && job.finished_at != null && job.finished_at >= job.started_at ? (
        <p className="text-xs tabular-nums text-muted-foreground">
          {t('lab.elapsed', { time: fmtDuration(job.finished_at - job.started_at) })}
        </p>
      ) : null}
    </figure>
  )
}

function Results() {
  const t = useT()
  const lab = useLabJobs()
  const runs = useMemo(() => {
    const byRun = new Map<string, Job[]>()
    for (const job of lab.data?.jobs ?? []) {
      const [run] = splitLabel(job.label)
      byRun.set(run, [...(byRun.get(run) ?? []), job])
    }
    // Inside a run, the order the versions were made in.
    return [...byRun.entries()].map(([run, jobs]) => [run, [...jobs].sort((a, b) => a.created_at - b.created_at)] as const)
  }, [lab.data])

  if (lab.isPending) return null
  if (runs.length === 0) {
    return <EmptyState icon={FlaskConical} title={t('lab.emptyTitle')} description={t('lab.emptyDesc')} />
  }
  return (
    <section className="grid gap-4">
      <h2 className="text-lg font-semibold">{t('lab.results')}</h2>
      {runs.map(([run, jobs]) => (
        <Card key={run}>
          <CardHeader>
            <CardTitle className="flex flex-wrap items-center gap-2 text-base">
              <Badge variant="outline">{t('lab.run', { run })}</Badge>
              <span className="line-clamp-1 font-normal text-muted-foreground">{(jobs[0]?.prompt ?? '').replace(/^(1080p redraw|Upscale ×2) · /, '')}</span>
            </CardTitle>
          </CardHeader>
          <CardContent className={jobs.length > 2 ? 'grid gap-4 sm:grid-cols-2 xl:grid-cols-4' : 'grid gap-4 sm:grid-cols-2'}>
            {jobs.map((job) => (
              <ResultTile key={job.id} job={job} name={splitLabel(job.label)[1]} />
            ))}
          </CardContent>
        </Card>
      ))}
    </section>
  )
}

export function LabPage() {
  const t = useT()
  useDocumentTitle(t('lab.docTitle'))
  const me = useMe()
  if (me.data && !me.data.is_developer) {
    // The server already refuses /lab to everyone else; this covers a switch
    // turned off while the page was open.
    return <EmptyState icon={FlaskConical} title={t('lab.notForYou')} description={t('lab.notForYouDesc')} />
  }
  return (
    <Page title={t('lab.title')} description={t('lab.desc')} width="wide">
      <p className="rounded-md border border-warn/40 bg-warn/5 px-3 py-2 text-sm">{t('lab.banner')}</p>
      <div className="grid gap-4 lg:grid-cols-2">
        <ComparePanel />
        <RedrawPanel />
      </div>
      <Results />
    </Page>
  )
}
