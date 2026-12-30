import { Activity, CalendarClock, Clock3, ScanSearch, Star } from 'lucide-react'

import { ScannerOpportunities } from '@/components/ScannerOpportunities'
import { PaperPanel } from '@/components/PaperPanel'
import { Card, CardContent, CardDescription, CardHeader } from '@/components/ui/card'
import { useMarketData, type MarketConnection, type MarketPair } from '@/hooks/use-market-data'

const connectionLabels = {
  loading: 'Checking',
  starting: 'Starting',
  connected: 'Connected',
  reconnecting: 'Reconnecting',
  stale: 'Stale',
  unavailable: 'Unavailable',
} satisfies Record<MarketConnection | 'loading' | 'unavailable', string>

const utcDate = new Intl.DateTimeFormat('en-US', {
  month: 'short', day: 'numeric', year: 'numeric',
  hour: '2-digit', minute: '2-digit', hourCycle: 'h23', timeZone: 'UTC', timeZoneName: 'short',
})
const volumeFormatter = new Intl.NumberFormat('en-US', { maximumFractionDigits: 2 })

function dataAge(timestamp: string, now: number) {
  const seconds = Math.max(0, Math.floor((now - Date.parse(timestamp)) / 1_000))
  if (seconds < 60) return `${seconds}s ago`
  if (seconds < 3_600) return `${Math.floor(seconds / 60)}m ago`
  if (seconds < 86_400) return `${Math.floor(seconds / 3_600)}h ago`
  return `${Math.floor(seconds / 86_400)}d ago`
}

function RelativeTime({ timestamp, now }: { timestamp: string; now: number }) {
  return <time dateTime={timestamp} title={utcDate.format(new Date(timestamp))}>{dataAge(timestamp, now)}</time>
}

export default function MarketScannerPage({ onSessionExpired }: { onSessionExpired: () => void }) {
  const { data, now, readFailed, snapshotExpired, gateFailures } = useMarketData(onSessionExpired)
  const connection = data ? (readFailed || snapshotExpired ? 'stale' : data.connection) : readFailed ? 'unavailable' : 'loading'
  const connectionHealthy = connection === 'connected'
  const publishedAt = data?.published_at
  const heartbeatAt = data?.updated_at
  const pairs = data?.pairs ?? []

  let connectionMessage: string | null = null
  if (readFailed) connectionMessage = 'The scanner status could not be loaded. It will retry while this page is visible.'
  else if (snapshotExpired) connectionMessage = 'The scanner has not received a recent status update.'
  else if (connection === 'reconnecting') connectionMessage = 'The market data worker is reconnecting to Binance Spot.'
  else if (connection === 'stale') connectionMessage = 'The market data worker has stopped sending current updates.'
  else if (connection === 'starting' && publishedAt) connectionMessage = 'The market data worker is starting.'

  return (
    <section className="mx-auto flex w-full max-w-6xl min-w-0 flex-col gap-6" aria-labelledby="scanner-title">
      <header className="space-y-2">
        <h1 id="scanner-title" className="text-3xl font-semibold tracking-tight">Market Scanner</h1>
        <p className="text-sm text-muted-foreground">Binance Spot · USDT pairs</p>
      </header>

      <dl className="grid gap-3 lg:grid-cols-3">
        <Card className="gap-2 px-4">
          <dt className="flex items-center gap-2 text-muted-foreground">
            <Activity className="size-4" aria-hidden="true" /> Market feed
          </dt>
          <dd className="flex items-center gap-2 text-base font-semibold">
            <span aria-hidden="true" className={`size-2 rounded-full ${connectionHealthy ? 'bg-emerald-600' : connection === 'loading' ? 'bg-muted-foreground' : 'bg-amber-600'}`} />
            <span role="status">{connectionLabels[connection]}</span>
          </dd>
        </Card>
        <Card className="gap-2 px-4">
          <dt className="flex items-center gap-2 text-muted-foreground">
            <Clock3 className="size-4" aria-hidden="true" /> Worker heartbeat
          </dt>
          <dd className="text-base font-semibold tabular-nums">
            {heartbeatAt ? <RelativeTime timestamp={heartbeatAt} now={now} /> : 'No heartbeat yet'}
          </dd>
        </Card>
        <Card className="gap-2 px-4">
          <dt className="flex items-center gap-2 text-muted-foreground">
            <CalendarClock className="size-4" aria-hidden="true" /> Last lineup refresh
          </dt>
          <dd className="text-base font-semibold tabular-nums">
            {publishedAt ? <time dateTime={publishedAt}>{utcDate.format(new Date(publishedAt))}</time> : 'Awaiting first publication'}
          </dd>
        </Card>
      </dl>

      <div role="status" className="empty:hidden">
        {connectionMessage || data?.refresh_due ? (
          <div className="grid gap-1 rounded-lg border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-950 dark:border-amber-900 dark:bg-amber-950/30 dark:text-amber-100">
            {connectionMessage ? <p className="font-medium">{connectionMessage}</p> : null}
            {!connectionHealthy && publishedAt ? <p>Showing the last published lineup. Pair availability is unconfirmed.</p> : null}
            {data?.refresh_due ? <p>Daily lineup refresh is delayed.</p> : null}
          </div>
        ) : null}
      </div>

      <ScannerOpportunities onSessionExpired={onSessionExpired} marketGateFailures={gateFailures} />
      <PaperPanel view="approvals" onSessionExpired={onSessionExpired} />

      <Card className="gap-0 pb-0">
        <CardHeader className="pb-4">
          <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-1">
            <h2 className="text-base font-semibold">Published lineup</h2>
            {publishedAt ? <span className="text-xs font-medium tabular-nums text-muted-foreground">{pairs.length} of 20 pairs</span> : null}
          </div>
          <CardDescription>Refreshes daily after 00:00 UTC (08:00 Manila). Pair availability can change between refreshes.</CardDescription>
        </CardHeader>

        {publishedAt && pairs.length ? (
          <div className="overflow-x-auto border-t">
            <table className="w-full text-left text-sm" aria-label="Published Binance Spot pairs">
              <thead className="bg-muted/60 text-xs text-muted-foreground">
                <tr>
                  <th scope="col" className="w-14 px-3 py-2.5 text-center font-medium sm:px-4">Rank</th>
                  <th scope="col" className="px-3 py-2.5 font-medium sm:px-4">Pair</th>
                  <th scope="col" className="px-3 py-2.5 text-right font-medium sm:px-4">
                    30-day avg. daily volume <span className="block sm:inline">(USDT)</span>
                  </th>
                  <th scope="col" className="px-3 py-2.5 font-medium sm:w-[35%] sm:px-4">Availability</th>
                </tr>
              </thead>
              <tbody className="divide-y border-t">
                {pairs.map(pair => <PairRow key={pair.symbol} pair={pair} confirmed={connectionHealthy} now={now} />)}
              </tbody>
            </table>
          </div>
        ) : (
          <CardContent className="grid justify-items-center gap-2 border-t bg-muted/30 py-10 text-center" role="status">
            <div className="mb-1 rounded-lg border bg-card p-2.5">
              <ScanSearch className="size-5 text-muted-foreground" aria-hidden="true" />
            </div>
            <p className="font-semibold">
              {publishedAt ? 'No eligible pairs' : connection === 'loading' ? 'Loading the scanner…' : 'No lineup published yet'}
            </p>
            {publishedAt ? <p className="text-muted-foreground">The last daily refresh found no pairs that met the scanner criteria.</p> : null}
            {connection === 'starting' ? <p className="text-muted-foreground">The market data worker is preparing the first lineup.</p> : null}
          </CardContent>
        )}
      </Card>
    </section>
  )
}

function PairRow({ pair, confirmed, now }: { pair: MarketPair; confirmed: boolean; now: number }) {
  const symbol = pair.symbol === `${pair.base_asset}USDT` ? `${pair.base_asset}/USDT` : pair.symbol
  const pairStatus = confirmed ? (pair.available ? 'Available' : 'Unavailable') : 'Unconfirmed'

  return (
    <tr className="align-top">
      <td className="px-3 py-3 text-center tabular-nums text-muted-foreground sm:px-4">{pair.rank}</td>
      <th scope="row" className="px-3 py-3 font-semibold sm:px-4">
        <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
          <span>{symbol}</span>
          {pair.favorite ? (
            <span className="inline-flex items-center gap-1 rounded-md bg-muted px-1.5 py-0.5 text-xs font-medium">
              <Star className="size-3 fill-amber-300 text-amber-700 dark:text-amber-400" aria-hidden="true" /> Favorite
            </span>
          ) : null}
        </div>
      </th>
      <td className="px-3 py-3 text-right tabular-nums sm:px-4">{volumeFormatter.format(Number(pair.average_quote_volume))}</td>
      <td className="px-3 py-3 sm:px-4">
        <span className={`inline-flex items-center rounded-md px-2 py-0.5 text-xs font-medium ${confirmed && pair.available ? 'bg-emerald-50 text-emerald-900 dark:bg-emerald-950/50 dark:text-emerald-100' : 'bg-muted text-foreground'}`}>
          {pairStatus}
        </span>
        {pair.reason ? <p className="mt-1 text-xs text-muted-foreground">{!confirmed && 'Last report: '}{pair.reason}</p> : null}
        <p className="mt-1 text-xs tabular-nums text-muted-foreground">
          {pair.observed_at ? <>Last observation <RelativeTime timestamp={pair.observed_at} now={now} /></> : 'No observation reported'}
        </p>
      </td>
    </tr>
  )
}
