
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from '@/components/ui/card'
import { Construction } from 'lucide-react'
import { useState, type ReactNode } from 'react'
import { Button } from '@/components/ui/button'
import { useTradingMode, type OperationMode, type TradingEnvironment } from '@/hooks/use-trading-mode'

interface PlaceholderPageProps {
  title: string
  description: string
  settings?: boolean
  afterSettings?: ReactNode
}

export default function PlaceholderPage({
  title,
  description,
  settings = false,
  afterSettings,
}: PlaceholderPageProps) {
  if (settings) return <TradingSettings title={title} description={description} afterSettings={afterSettings} />

  return (
    <section className="mx-auto flex w-full max-w-6xl flex-col gap-8">
      <header className="space-y-2">
        <p className="text-xs font-semibold uppercase tracking-widest text-muted-foreground">
          Workspace
        </p>

        <h1 className="text-3xl font-semibold tracking-tight">{title}</h1>

        <p className="max-w-2xl text-sm text-muted-foreground">
          {description}
        </p>
      </header>

      <Card className="border-dashed shadow-none">
        <CardHeader className="items-center text-center">
          <div className="mb-2 flex size-12 items-center justify-center rounded-xl bg-muted">
            <Construction className="size-6 text-muted-foreground" />
          </div>

          <CardTitle className="text-lg">
            Coming in a later phase
          </CardTitle>

          <CardDescription>
            This section is part of the application structure.
          </CardDescription>
        </CardHeader>

        <CardContent className="pb-6 text-center text-sm text-muted-foreground">
          Its functionality will be implemented in the appropriate
          development phase.
        </CardContent>
      </Card>
    </section>
  )
}

function TradingSettings({ title, description, afterSettings }: { title: string; description: string; afterSettings?: ReactNode }) {
  const { mode, available, loading, pending, error, refresh, transition } = useTradingMode()
  const [confirmation, setConfirmation] = useState<{
    environment: TradingEnvironment
    operationMode: OperationMode
    reason: 'environment' | 'automation'
    revision: string
  } | null>(null)
  const [confirmed, setConfirmed] = useState(false)
  const disabled = !available || loading || pending
  const currentConfirmation = available && confirmation?.revision === mode?.revision ? confirmation : null

  function askForConfirmation(environment: TradingEnvironment, operationMode: OperationMode, reason: 'environment' | 'automation') {
    if (!mode || disabled) return
    setConfirmed(false)
    setConfirmation({ environment, operationMode, reason, revision: mode.revision })
  }

  async function confirmChange() {
    if (!currentConfirmation || !confirmed || disabled) return
    const succeeded = await transition(currentConfirmation.environment, currentConfirmation.operationMode, currentConfirmation.revision)
    if (succeeded) setConfirmation(null)
    setConfirmed(false)
  }

  return (
    <section className="mx-auto flex w-full max-w-6xl flex-col gap-8">
      <header className="space-y-2">
        <p className="text-xs font-semibold uppercase tracking-widest text-muted-foreground">Workspace</p>
        <h1 className="text-3xl font-semibold tracking-tight">{title}</h1>
        <p className="max-w-2xl text-sm text-muted-foreground">{description}</p>
      </header>

      <Card>
        <CardHeader>
          <CardTitle>Trading mode</CardTitle>
          <CardDescription>Environment and entry behavior are saved by the server. Switching environments always selects Manual.</CardDescription>
        </CardHeader>
        <CardContent className="grid gap-5">
          {loading && !mode ? <p role="status">Loading current trading mode…</p> : null}
          {!available && !loading ? <div className="flex flex-wrap items-center gap-3"><p role="alert">{error ?? 'Trading mode is unavailable.'}</p><Button variant="outline" onClick={() => void refresh()}>Retry</Button></div> : null}
          {mode ? <>
            <div className="rounded-lg border bg-muted/40 p-4" aria-label="Current trading mode">
              <p className="text-sm text-muted-foreground">{available ? 'Current mode' : 'Last known mode'}</p>
              <p className="mt-1 text-lg font-semibold">{mode.environment === 'live' ? 'Live' : 'Paper'} · {mode.operation_mode === 'manual' ? 'Manual' : 'Automated'}</p>
            </div>

            <div className="grid gap-3 sm:grid-cols-2">
              <div className="rounded-lg border p-4">
                <h2 className="font-semibold">Environment</h2>
                <p className="mt-1 text-sm text-muted-foreground">Live uses real funds when later execution phases are available.</p>
                <div className="mt-4 flex flex-wrap gap-2">
                  <Button variant="outline" disabled={disabled || mode.environment === 'paper'} onClick={() => askForConfirmation('paper', 'manual', 'environment')}>Switch to Paper</Button>
                  <Button variant="outline" disabled={disabled || mode.environment === 'live'} onClick={() => askForConfirmation('live', 'manual', 'environment')}>Switch to Live</Button>
                </div>
              </div>
              <div className="rounded-lg border p-4">
                <h2 className="font-semibold">Operation mode</h2>
                <p className="mt-1 text-sm text-muted-foreground">Automated entry is available in Paper. Live Automated is locked until Phase 12.</p>
                <div className="mt-4 flex flex-wrap gap-2">
                  {mode.operation_mode === 'automated' ? <Button variant="outline" disabled={disabled} onClick={() => void transition(mode.environment, 'manual')}>Use Manual</Button> : <Button disabled={disabled || mode.environment === 'live'} onClick={() => askForConfirmation('paper', 'automated', 'automation')}>Enable Paper Automated</Button>}
                  <Button variant="outline" disabled title="Live Automated is locked until Phase 12">Live Automated — Locked</Button>
                </div>
              </div>
            </div>

            {currentConfirmation ? <div className="rounded-lg border border-amber-500/50 bg-amber-50 p-4 text-amber-950 dark:bg-amber-950/20 dark:text-amber-100" aria-labelledby="mode-confirm-heading">
              <h2 id="mode-confirm-heading" className="font-semibold">Confirm {currentConfirmation.reason === 'environment' ? `switch to ${currentConfirmation.environment === 'live' ? 'Live' : 'Paper'} Manual` : 'Paper Automated'}</h2>
              <p className="mt-1 text-sm">{currentConfirmation.reason === 'environment' ? `The environment will change to ${currentConfirmation.environment === 'live' ? 'Live' : 'Paper'} Manual.` : 'The worker will simulate buys automatically when current risk checks pass.'}</p>
              {currentConfirmation.environment === 'live' && mode.exchange_target === 'testnet' ? (
                <p className="mt-1 text-sm">Binance Spot Testnet uses virtual funds.</p>
              ) : null}
              {currentConfirmation.environment === 'live' && mode.exchange_target === 'production' ? (
                <p className="mt-1 text-sm">Approved buys and automatic exits use your Binance Spot account.</p>
              ) : null}
              <label className="mt-4 flex items-start gap-2 text-sm">
                <input type="checkbox" checked={confirmed} onChange={(event) => setConfirmed(event.target.checked)} className="mt-0.5 size-4 accent-amber-700 focus-visible:outline-2 focus-visible:outline-offset-2" />
                <span>I understand and confirm this change.</span>
              </label>
              <div className="mt-4 flex flex-wrap gap-2">
                <Button disabled={!confirmed || disabled} onClick={() => void confirmChange()}>{pending ? 'Applying…' : 'Confirm change'}</Button>
                <Button variant="outline" disabled={pending} onClick={() => { setConfirmation(null); setConfirmed(false) }}>Cancel</Button>
              </div>
            </div> : null}
            {available && error ? <p role="alert">{error}</p> : null}
          </> : null}
        </CardContent>
      </Card>
      {afterSettings}
    </section>
  )
}
