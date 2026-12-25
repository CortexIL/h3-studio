import { useQuery } from '@tanstack/react-query'
import { AlertTriangle, Cpu, Volume2, VolumeX, RectangleHorizontal, RectangleVertical, Square, Scan, ChevronDown } from 'lucide-react'
import { request } from '@/api/client'
import { Label } from '@/components/ui/label'
import { Textarea } from '@/components/ui/textarea'
import { cn } from '@/lib/utils'
import { useT } from '@/i18n'
import { useCompose } from './composeStore'
import { align, outputSize, sizes, parseSize, validSize, qualities, speeds, type Quality } from './sequence'

interface Pod {
  slot: number; busy: boolean; gpu?: string
  vram_free?: number; vram_total?: number; ram_free?: number; ram_total?: number
}
const gib = 1024 ** 3
const amount = (n?: number) => n == null ? '?' : (n / gib).toFixed(1)
const headroom = (free?: number, total?: number) => free != null && total != null && free < total * 0.1
const ratio = (w: number, h: number) => {
  let x = w, y = h
  while (y) [x, y] = [y, x % y]
  return w / x + ':' + h / x
}
const select = 'min-w-0 w-full rounded-md border bg-background p-2 text-sm'
export function StorySettings({ longest, busy }: { longest: number; busy: boolean }) {
  const t = useT()
  const s = useCompose()
  const d = s.timing
  const board = !d.simple && s.sequence === 'minute' ? d.board : undefined
  const chosen = outputSize(d, s.portrait)
  const auto = d.resolution === 'source'
  const tall = chosen ? chosen.height > chosen.width : s.portrait
  const w = chosen?.width ?? 0, h = chosen?.height ?? 0
  const shape = auto ? 'match' : w === h ? 'square' : tall ? 'vertical' : 'wide'
  const selected = w+'x'+h
  const list = shape === 'square' ? ['768x768','1024x1024','1280x1280']
    : sizes.filter(v => !v.endsWith('768x768') && v !== '1024x1024').map(v => tall ? v.split('x').reverse().join('x') : v)
  if (!auto && !list.includes(selected)) list.push(selected)
  const active = board?.filter(row => row.kind !== 'clip')
  const mixed = active?.some(row => row.preset !== active[0]?.preset)
  const apply = (id: string) => {
    s.setTiming({ resolution: id })
    const size = parseSize(id)
    if (size) s.setPortrait(size.height > size.width)
  }
  const info = useQuery({
    queryKey: ['sequence-resources'], queryFn: () => request<{ pods: Pod[] }>('/api/sequence/resources'),
    enabled: longest > 0, refetchInterval: 30_000, staleTime: 15_000, retry: false,
  })
  const pods = info.isError ? [] : info.data?.pods ?? []
  const heavy = align(w) * align(h) > 1344 * 768
  const limited = pods.some(p => headroom(p.vram_free, p.vram_total) || headroom(p.ram_free, p.ram_total))
  // A 32 GB card reports about 31.4 GiB, so 32 here warned about every RTX 5090.
  const small = pods.some(p => p.vram_total != null && p.vram_total < 31 * gib)
  const choices = [
    ['wide', RectangleHorizontal, 'story.wide'], ['vertical', RectangleVertical, 'story.vertical'],
    ['square', Square, 'story.square'], ['match', Scan, 'story.match'],
  ] as const
  const choose = (next: string) => {
    if (next === 'match') return apply('source')
    if (next === 'square') return apply(w && w === h ? selected : '768x768')
    const [long,short] = w && h && w !== h && !auto ? [Math.max(w,h),Math.min(w,h)] : [1344,768]
    apply(next === 'vertical' ? short+'x'+long : long+'x'+short)
  }
  const chip = (on:boolean) => cn('flex flex-1 items-center justify-center gap-1.5 rounded-md border px-1.5 py-2 text-xs font-medium transition-colors',
    on ? 'border-primary/60 bg-primary/10 text-primary' : 'border-transparent bg-muted/50 text-muted-foreground hover:bg-muted hover:text-foreground')
  return <fieldset disabled={busy} className="grid min-w-0 gap-3 rounded-xl border bg-background/35 p-3">
    <div className="flex items-center justify-between gap-2">
      <h3 className="text-sm font-semibold">{t('story.settings')}</h3>
      {validSize(chosen) && <b dir="ltr" className="text-sm tabular-nums text-primary">{w} × {h} · {ratio(w,h)}</b>}
    </div>
    <div className="grid grid-cols-4 gap-1.5">
      {choices.map(([id,Icon,title]) => <button type="button" key={id} aria-pressed={id===shape}
        className={cn(chip(id===shape), 'flex-col text-center')} onClick={() => choose(id)}>
        <Icon className="size-5" />{t(title)}
      </button>)}
    </div>
    <div className="grid grid-cols-2 items-end gap-3">
      <label className="grid min-w-0 gap-1 text-xs font-medium">
        {t('story.size')}
        <select className={select} dir="ltr" disabled={auto} value={auto ? 'source' : selected} onChange={e => apply(e.target.value)} aria-label={t('story.size')}>
          {auto && <option value="source">{w && h ? w+' × '+h : t('story.match')}</option>}
          {list.map(value => {
            const dim = parseSize(value)!
            return <option key={value} value={value}>{dim.width} × {dim.height} · {ratio(dim.width, dim.height)}</option>
          })}
        </select>
      </label>
      <label className="grid min-w-0 gap-1 text-xs font-medium">
        {t(board ? 'story.all' : 'seq.quality')}
        <select className={select} aria-label={t(board ? 'story.all' : 'seq.quality')} disabled={!!board && !active?.length} value={mixed ? '' : active?.[0]?.preset ?? d.quality} onChange={e => {
          const quality = e.target.value as Quality
          s.setTiming({quality, ...(board ? {board: board.map(row => row.kind === 'clip' ? row : {...row,preset:quality})} : {})})
        }}>
          <option value="" disabled>{t('story.mixed')}</option>
          {speeds.map(q => <option key={q} value={q}>{qualities[q]}</option>)}
        </select>
      </label>
    </div>
    {!validSize(chosen) && <p role="alert" className="text-xs text-destructive">{t(chosen ? 'story.limit' : 'story.noSource')}</p>}
    <div className="flex gap-1.5" role="group" aria-label={t('seq.sound')}>
      <button type="button" className={chip(s.keepAudio)} aria-pressed={s.keepAudio} onClick={() => s.setKeepAudio(true)}><Volume2 className="size-4"/>{t('story.audioOn')}</button>
      <button type="button" className={chip(!s.keepAudio)} aria-pressed={!s.keepAudio} onClick={() => s.setKeepAudio(false)}><VolumeX className="size-4"/>{t('story.audioOff')}</button>
    </div>
    {s.keepAudio && <details className="group text-xs">
      <summary className="flex cursor-pointer items-center justify-between gap-2 font-medium">
        {t('story.soundDetails')}<ChevronDown className="size-4 group-open:rotate-180"/>
      </summary>
      <div className="mt-3 grid gap-2">
        <Label htmlFor="seq-music">{t('seq.music')}</Label>
        <Textarea id="seq-music" dir="auto" maxLength={400} value={s.music} onChange={e=>s.setMusic(e.target.value)}/>
        <Label htmlFor="seq-ambience">{t('seq.ambience')}</Label>
        <Textarea id="seq-ambience" dir="auto" maxLength={400} value={s.sound} onChange={e=>s.setSound(e.target.value)}/>
      </div>
    </details>}
    {longest > 0 && <div className="grid gap-2 border-t pt-2 text-xs text-muted-foreground">
      <details className="group">
        <summary className="flex cursor-pointer items-center gap-2 font-medium"><Cpu className="size-4"/>{t('story.gpu', { n:longest })}<ChevronDown className="ms-auto size-4 group-open:rotate-180"/></summary>
        <div className="mt-2 grid gap-1.5">      {pods.length ? pods.map(p => <div key={p.slot} className="flex flex-wrap gap-x-2">
        <span dir="ltr">Pod {p.slot} · {p.gpu || 'GPU'}</span>
        <span>{t(p.busy ? 'story.busy' : 'story.idle')}</span>
        {p.vram_free != null || p.ram_free != null ? <span>{t('story.free')} <bdi dir="ltr">VRAM {amount(p.vram_free)}/{amount(p.vram_total)} · RAM {amount(p.ram_free)}/{amount(p.ram_total)} GiB</bdi></span> : t('story.unknown')}
      </div>) : <p>{t('story.unknown')}</p>}
      {pods.length > 0 && <p>{t('story.snapshot')}</p>}
        </div>
      </details>
      {(longest > 10 || heavy || limited || small) && <div role="status" className="flex gap-2 rounded-md bg-amber-500/10 p-2 leading-relaxed text-amber-700 dark:text-amber-300">
        <AlertTriangle className="size-4 shrink-0" />
        <div>{longest > 10 && <p>{t('story.long')}</p>}{heavy && <p>{t('story.large')}</p>}
          {limited && <p>{t('story.low')}</p>}{small && <p>{t('story.small')}</p>}</div>
      </div>}
    </div>}
  </fieldset>
}
