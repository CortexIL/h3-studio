import { Eraser, Film, Video } from 'lucide-react'

import { Button } from '@/components/ui/button'
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'
import { useT } from '@/i18n'
import { cn } from '@/lib/utils'

import { useCompose } from './composeStore'

const modes = [
  { id: null, label: 'seq.back', icon: Video },
  { id: 'minute', label: 'seq.open', icon: Film },
] as const

export function CreateHeader({ onClear, disabled }: { onClear?: () => void; disabled: boolean }) {
  const t = useT()
  const continuous = useCompose(s => s.sequence !== null)
  const setSequence = useCompose(s => s.setSequence)
  return (
    <header className="shrink-0 px-4">
      <div className="flex h-11 items-center justify-between gap-2">
        <h2 className="text-sm font-semibold">{t('compose.title')}</h2>
        {onClear && <Tooltip>
          <TooltipTrigger asChild>
            <Button type="button" size="sm" variant="ghost" className="-me-2 text-xs text-muted-foreground"
              onClick={onClear} disabled={disabled}>
              <Eraser className="size-3.5" />{t('compose.clearForm')}
            </Button>
          </TooltipTrigger>
          <TooltipContent>{t('compose.clearTip')}</TooltipContent>
        </Tooltip>}
      </div>
      <div role="group" aria-label={t('compose.videoType')}
        className="grid grid-cols-2 gap-1 rounded-xl border bg-background/70 p-1">
        {modes.map(({ id, label, icon: Icon }) => {
          const selected = (id !== null) === continuous
          return (
            <button key={label} type="button" aria-pressed={selected} disabled={disabled}
              onClick={() => { if (!selected) setSequence(id) }}
              className={cn('flex min-h-10 min-w-0 items-center justify-center gap-2 rounded-lg border px-1.5 py-2 text-center text-sm font-medium leading-tight transition-colors focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-60',
                selected ? 'border-primary/40 bg-primary/10 text-primary' : 'border-transparent text-foreground/85 hover:bg-muted hover:text-foreground')}>
              <Icon aria-hidden className="size-4 shrink-0" />
              {t(label)}
            </button>
          )
        })}
      </div>
    </header>
  )
}
