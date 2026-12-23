import { ArrowDown, ArrowUp, FileVideo, ImagePlus, Plus, Trash2 } from 'lucide-react'

import { Button } from '@/components/ui/button'
import { Textarea } from '@/components/ui/textarea'
import { useT } from '@/i18n'
import { imageUrl } from '@/lib/media'

import { stamp, speeds, qualities, type BoardRow } from './sequence'
import { boardTimeline, newRow } from './storyboard'

const field = 'rounded-md border bg-background p-2 text-sm tabular-nums w-full'
export function StoryboardEditor({ rows, change, upload, busy, quality }: {
  rows: BoardRow[]
  change: (next: BoardRow[]) => void
  upload: (i: number, file: File) => void
  busy: boolean
  quality: BoardRow['preset']
}) {
  const t = useT()
  const { ranges, seconds, renders, plan } = boardTimeline(rows)
  const update = (i: number, patch: Partial<BoardRow>) => change(rows.map((row, index) => i === index ? { ...row, ...patch } : row))
  const move = (i: number, target: number) => {
    const reordered = rows.slice()
    const item = reordered.splice(i, 1)[0]
    if (item) reordered.splice(target, 0, item)
    change(reordered)
  }
  return <fieldset className="grid min-w-0 gap-3" disabled={busy}>
    <div className="rounded-lg border bg-muted/30 p-3">
      <h3 className="text-sm font-semibold">{t('board.summary', { n: rows.length, time: stamp(seconds * 24), renders })}</h3>
      <div className="my-2 flex h-3 gap-0.5 overflow-hidden rounded" dir="ltr">
        {rows.map((r, i) => <button type="button" key={i}
          onClick={() => document.getElementById('board-scene-' + i)?.scrollIntoView({ block: 'nearest' })}
          aria-label={t('seq.scene', { n: i+1 }) + ' · ' + stamp(ranges[i]!.start*24)}
          style={{ flex: r.seconds }} className={r.kind === 'clip' ? 'min-w-1 bg-amber-500' : r.kind === 'image' ? 'min-w-1 bg-sky-500' : 'min-w-1 bg-primary'} />)}
      </div>
      <p className="text-xs leading-relaxed text-muted-foreground">{t('board.help')}</p>
      {(seconds > 600 || plan.length > 85) && <p role="alert" className="text-xs font-medium text-destructive">{t('board.limit')}</p>}
    </div>
    {rows.map((row, i) => {
      const range = ranges[i]!
      const clip = row.kind === 'clip'
      const n = i+1
      return <div className="grid gap-2 rounded-lg border p-3" key={i} id={'board-scene-' + i}>
        <div className="flex flex-wrap items-center gap-1">
          <label htmlFor={'board-text-' + i} className="font-semibold text-sm">{t('seq.scene', { n })}</label>
          <span dir="ltr" className="me-auto text-xs text-muted-foreground tabular-nums">{stamp(range.start*24)} – {stamp(range.end*24)}</span>
          <Button variant="ghost" size="icon" className="size-7" aria-label={t('board.up', { n })} disabled={i === 0} onClick={() => move(i,i-1)}><ArrowUp /></Button>
          <Button variant="ghost" size="icon" className="size-7" aria-label={t('board.down', { n })} disabled={i === rows.length-1} onClick={() => move(i,i+1)}><ArrowDown /></Button>
          <Button variant="ghost" size="icon" className="size-7" aria-label={t('board.delete', { n })} disabled={rows.length === 1} onClick={() => change(rows.filter((_, j) => j !== i))}><Trash2 /></Button>
        </div>
        <select className={field} value={row.kind} aria-label={t('board.source', { n })}
          onChange={e => update(i, { kind: e.target.value as BoardRow['kind'], file: undefined, source: null, available: undefined, sourceSize: undefined })}>
          <option value="generate">{t(i ? 'board.follow' : 'board.text')}</option>
          <option value="image">{t('board.image')}</option>
          <option value="clip">{t('board.clip')}</option>
        </select>
        {row.kind !== 'generate' && <div className="grid gap-1 rounded-md bg-muted/40 p-2 text-xs">
          <label className="flex cursor-pointer items-center gap-2 text-primary hover:underline">
            {!clip && row.source ? <img className="size-10 rounded object-contain" src={row.source.startsWith('blob:') ? row.source : imageUrl(row.source)} alt="" /> : clip ? <FileVideo className="size-4" /> : <ImagePlus className="size-4" />}
            {t(clip ? 'board.chooseClip' : 'board.chooseImage')}
            <input className="sr-only" type="file" accept={clip ? '.mp4,.mov,.m4v,.webm' : '.png,.jpg,.jpeg,.webp,.gif,.bmp,.tif,.tiff'}
              onChange={e => { const file = e.currentTarget.files?.[0]; if (file) upload(i,file); e.currentTarget.value = '' }} />
          </label>
          <span className={row.source ? 'break-all' : 'break-all text-destructive'}>{t(row.source ? 'board.ready' : 'board.missing')} {row.file}</span>
          {clip && row.source?.startsWith('blob:') && <video className="max-h-44 w-full rounded-md" controls preload="metadata" src={row.source} />}
          {clip && row.available && <span className={row.seconds > row.available ? 'text-destructive' : 'text-muted-foreground'}>{t('board.available', { n: row.available })}</span>}
        </div>}
        <div className="grid grid-cols-3 gap-2 text-xs">
          <label className="grid gap-1">{t('seq.seconds')}
            <input type="number" className={field} min={1} max={600} aria-label={t('board.duration', { n })} value={row.seconds || ''}
              onChange={e => update(i, { seconds: Math.max(0,Math.min(600,Math.floor(Number(e.target.value) || 0))) })} />
          </label>
          {!clip && <>
            <label className="grid gap-1">{t('seq.quality')}
              <select className={field} aria-label={t('board.quality', { n })} value={row.preset} onChange={e => update(i, { preset: e.target.value as BoardRow['preset'] })}>
                {speeds.map(q => <option key={q} value={q}>{qualities[q]}</option>)}
              </select>
            </label>
            <label className="grid gap-1">{t('board.take')}
              <select className={field} aria-label={t('board.takeFor', { n })} value={row.take} onChange={e => update(i, { take: Number(e.target.value) })}>
                {Array.from({ length: 8 }, (_, k) => <option key={k} value={8+k}>{8+k}s</option>)}
              </select>
            </label>
          </>}
        </div>
        {!clip && <p className="text-xs text-muted-foreground">{t('board.costParts', { n: range.count, seconds: Math.max(8*range.count, row.seconds) })}</p>}
        <Textarea id={'board-text-' + i} dir="auto" rows={2} maxLength={900}
          placeholder={t(clip ? 'board.clipNote' : 'board.action')} value={row.text}
          onChange={e => update(i, { text: e.target.value })} />
      </div>
    })}
    <Button variant="outline" size="sm" disabled={rows.length >= 85} onClick={() => change([...rows,newRow(quality)])}><Plus />{t('board.add')}</Button>
  </fieldset>
}
