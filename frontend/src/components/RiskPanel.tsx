import { useState, type FormEvent } from 'react'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { useTradingMode } from '@/hooks/use-trading-mode'
import { useVisibleSnapshot } from '@/hooks/use-visible-snapshot'
import { isRiskStatus, marketStateLabels, riskExplanation, riskLabel, type RiskPolicy, type RiskStatus } from '@/lib/risk'

const fields = [
  { key: 'starting_php', label: 'Starting capital reference (PHP)' },
  { key: 'opening_usdt', label: 'Opening capital (USDT)' },
  { key: 'allocation_usdt', label: 'Trading allocation cap (USDT)' },
  { key: 'risk_per_trade', label: 'Risk per trade', fraction: true },
  { key: 'reserve', label: 'Cash reserve', fraction: true },
  { key: 'reinvestment', label: 'Profit reinvestment', fraction: true },
  { key: 'fee_bps', label: 'Estimated fee per side (bps)' },
  { key: 'slippage_bps', label: 'Estimated slippage per side (bps)' },
  { key: 'daily_cap', label: 'Daily loss cap (USDT)' },
  { key: 'weekly_cap', label: 'Weekly loss cap (USDT)' },
  { key: 'max_drawdown', label: 'Maximum drawdown', fraction: true },
] as const

const numberFields = fields.map(field => field.key)
type NumberField = (typeof numberFields)[number]
type Draft = Record<NumberField, string> & {
  fxRate: string; fxSource: string; fxAt: string; paperExtensions: boolean
}

function localDateTime(iso: string) {
  const date = new Date(iso)
  if (!Number.isFinite(date.getTime())) return ''
  return new Date(date.getTime() - date.getTimezoneOffset() * 60_000).toISOString().slice(0, 19)
}

function draftFrom(policy: RiskPolicy) {
  const values = Object.fromEntries(numberFields.map(key => [key, policy[key] ?? ''])) as Record<NumberField, string>
  return {
    ...values, fxRate: policy.fx?.php_per_usdt ?? '', fxSource: policy.fx?.source ?? '',
    fxAt: policy.fx ? localDateTime(policy.fx.observed_at) : '',
    paperExtensions: policy.paper_extensions ?? true,
  }
}

function displayAmount(value: string | null | undefined, unit = 'USDT') {
  return value == null ? 'Unavailable' : `${value} ${unit}`
}

export function RiskPanel({ onSessionExpired, settings = false }: {
  onSessionExpired: () => void
  settings?: boolean
}) {
  const { mode, available, pending } = useTradingMode()
  const snapshot = useVisibleSnapshot(available && !pending && mode ? '/api/risk' : null, isRiskStatus, onSessionExpired)
  const risk = !snapshot.readFailed && !snapshot.snapshotExpired && snapshot.data
    && snapshot.data.mode_revision === mode?.revision && snapshot.data.environment === mode.environment
    ? snapshot.data : null
  if (!risk) return <p role="status" className="text-sm text-muted-foreground">
    {snapshot.readFailed || snapshot.snapshotExpired ? 'Risk status is unavailable.' : 'Waiting for current risk status…'}
  </p>
  return <RiskContent key={risk.mode_revision} risk={risk} settings={settings} onSessionExpired={onSessionExpired}
    elapsedMs={Math.max(0, snapshot.now - (snapshot.requestedAt ?? snapshot.now))} />
}

function RiskContent({ risk, settings, elapsedMs, onSessionExpired }: {
  risk: RiskStatus
  settings: boolean
  elapsedMs: number
  onSessionExpired: () => void
}) {
  const [saved, setSaved] = useState<RiskStatus | null>(null)
  const [pending, setPending] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [message, setMessage] = useState<string | null>(null)
  const [edit, setEdit] = useState<{ draft: Draft; revision: number } | null>(null)
  const [conflictRevision, setConflictRevision] = useState<number | null>(null)
  const [fundingEdit, setFundingEdit] = useState<{ value: string; revision: number } | null>(null)
  const current = saved && saved.policy_revision > risk.policy_revision ? saved : risk
  const draft = edit?.draft ?? draftFrom(current.policy)
  const draftRevision = edit?.revision ?? conflictRevision
  const staleDraft = draftRevision !== null && draftRevision !== current.policy_revision
  const marketCurrent = Date.parse(risk.server_time) + elapsedMs < Date.parse(risk.market.expires_at)
  const marketState = marketCurrent ? marketStateLabels[risk.market.state] : 'Unavailable'
  const fxCurrent = current.fx_current && current.policy.fx !== null
    && Date.parse(risk.server_time) + elapsedMs < Date.parse(current.policy.fx.observed_at) + 86_400_000
  const entryPaused = !marketCurrent || current.reasons.length > 0
  const paperFunded = current.environment === 'paper' && current.account?.source === 'paper_ledger'

  function changeField<K extends keyof Draft>(key: K, value: Draft[K]) {
    setEdit({ draft: { ...draft, [key]: value }, revision: edit?.revision ?? current.policy_revision })
    setMessage(null)
  }

  async function mutate(
    path: string, method: 'PUT' | 'POST', values: Record<string, unknown>,
    success: string, expectedRevision = current.policy_revision,
  ) {
    if (pending) return
    setPending(true)
    setError(null)
    setMessage(null)
    try {
      const response = await fetch(`/api/risk/${path}`, {
        method, credentials: 'same-origin', cache: 'no-store', redirect: 'error',
        signal: AbortSignal.timeout(10_000),
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ...values, expected_mode_revision: current.mode_revision, expected_policy_revision: expectedRevision }),
      })
      if (response.status === 401) {
        onSessionExpired()
        return
      }
      const result: unknown = await response.json()
      if (!response.ok) {
        if (path === 'settings' && response.status === 409) setConflictRevision(expectedRevision)
        const adjustmentTooLarge = response.status === 409 && typeof result === 'object'
          && result !== null && 'detail' in result && typeof result.detail === 'object'
          && result.detail !== null && 'code' in result.detail
          && result.detail.code === 'paper_funding_exceeds_free_cash'
        setError(adjustmentTooLarge ? 'The reduction exceeds the unreserved Paper balance.' : response.status === 409
          ? 'The risk state changed or the requested action is unavailable. Review the current settings and try again.'
          : 'Review the risk values and FX observation time.')
        return
      }
      if (!isRiskStatus(result) || result.mode_revision !== current.mode_revision) {
        throw new Error('Risk settings are unavailable.')
      }
      setSaved(result)
      setEdit(null)
      setConflictRevision(null)
      if (path === 'confirm-paper-funding' || path === 'confirm-budget') setFundingEdit(null)
      setMessage(success)
    } catch {
      setError('Risk settings are unavailable.')
    } finally {
      setPending(false)
    }
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (staleDraft || conflictRevision !== null) return
    const fxEntered = Boolean(draft.fxRate || draft.fxSource || draft.fxAt)
    if (fxEntered && (!draft.fxRate || !draft.fxSource.trim() || !draft.fxAt)) {
      setError('Enter a rate, source and observation time for the FX quote.')
      return
    }
    const policy = Object.fromEntries(numberFields.map(key => [key, draft[key] || null]))
    const fx = fxEntered ? {
      php_per_usdt: draft.fxRate, source: draft.fxSource.trim(), observed_at: new Date(draft.fxAt).toISOString(),
    } : null
    if (paperFunded) policy.opening_usdt = current.policy.opening_usdt
    void mutate('settings', 'PUT', {
      policy: { ...policy, fx, paper_extensions: draft.paperExtensions },
    }, 'Risk settings saved.', edit?.revision)
  }

  if (!settings) return <Card>
    <CardHeader>
      <CardTitle>Entry risk</CardTitle>
      <CardDescription>{current.environment === 'paper' ? 'Paper' : 'Live'} · {entryPaused ? 'Entries paused' : 'Market and account checks pass'}</CardDescription>
    </CardHeader>
    <CardContent className="grid gap-4">
      <dl className="grid gap-3 sm:grid-cols-3">
        <div><dt className="text-sm text-muted-foreground">Market</dt><dd className="font-medium">{marketState}</dd></div>
        <div><dt className="text-sm text-muted-foreground">Spendable capital</dt><dd className="font-medium">
          {displayAmount(current.capital?.spendable)}
          {fxCurrent && current.spendable_php ? <span className="block text-sm text-muted-foreground">{displayAmount(current.spendable_php, 'PHP')}</span> : null}
        </dd></div>
        <div><dt className="text-sm text-muted-foreground">Available USDT</dt><dd className="font-medium">{displayAmount(current.account?.free_usdt)}</dd></div>
      </dl>
      {current.account && current.capital ? <dl className="grid gap-3 text-sm sm:grid-cols-3">
        <div><dt>Deposited capital</dt><dd>{displayAmount(current.account.net_deposits)}</dd></div>
        <div><dt>Realized net P/L</dt><dd>{displayAmount(current.realized_net_usdt)}</dd></div>
        <div><dt>Reserve</dt><dd>{displayAmount(current.capital.reserve)}</dd></div>
        <div><dt>Reinvested profit</dt><dd>{displayAmount(current.account.reinvested_profit)}</dd></div>
        <div><dt>Withdrawable profit</dt><dd>{displayAmount(current.account.withdrawable_profit)}</dd></div>
      </dl> : null}
      {current.reasons.length ? <ul className="list-disc space-y-1 pl-5 text-sm">
        {current.reasons.map(reason => <li key={reason.code}>{riskExplanation(reason)}</li>)}
      </ul> : null}
      {current.exposure_assessment_required ? <p className="text-sm font-medium">Review existing exposure while entries are paused.</p> : null}
      {marketCurrent && risk.market.triggered.length ? <dl className="grid gap-2 text-sm sm:grid-cols-2">
        {risk.market.triggered.map(code => <div key={code}>
          <dt>{riskLabel(code)}</dt><dd>{Number(risk.market.metrics[code]?.value).toLocaleString(undefined, { style: 'percent', maximumFractionDigits: 2 })}</dd>
        </div>)}
      </dl> : null}
      <p className="text-sm text-muted-foreground">
        {fxCurrent && current.policy.fx ? <>PHP/USDT {current.policy.fx.php_per_usdt} · {current.policy.fx.source} · <time dateTime={current.policy.fx.observed_at}>{new Date(current.policy.fx.observed_at).toLocaleString()}</time></> : 'Current PHP conversion is unavailable.'}
      </p>
      {current.can_acknowledge ? <Button variant="outline" disabled={pending} className="justify-self-start"
        onClick={() => void mutate('acknowledge-protection', 'POST', {}, 'Capital protection acknowledged.')}>Acknowledge capital protection</Button> : null}
      {error ? <p role="alert" className="text-sm text-destructive">{error}</p> : null}
      {message ? <p role="status" className="text-sm">{message}</p> : null}
    </CardContent>
  </Card>

  return <Card>
    <CardHeader>
      <CardTitle>{current.environment === 'paper' ? 'Paper' : 'Live'} risk settings</CardTitle>
      <CardDescription>Set the loss caps and drawdown threshold to enable risk approval in this environment.</CardDescription>
    </CardHeader>
    <CardContent className="grid gap-4">
      {current.reasons.some(reason => reason.code === 'risk_settings_incomplete') ? <p className="text-sm" role="status">
        Risk settings incomplete. {current.reasons.find(reason => reason.code === 'risk_settings_incomplete')?.fields.map(riskLabel).join(', ')}
      </p> : null}
      <form className="grid gap-4" onSubmit={submit}>
        <fieldset disabled={pending} className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
          <legend className="mb-2 text-sm font-medium">Capital, costs and limits</legend>
          {fields.map(field => <label key={field.key} className="grid gap-1 text-sm">
            {field.label}{'fraction' in field ? ' (fraction, e.g. 0.01 for 1%)' : ''}
            <Input type="number" inputMode="decimal" min="0" step="any"
              required={['starting_php', 'reinvestment', 'reserve', 'risk_per_trade', 'fee_bps', 'slippage_bps'].includes(field.key)}
              readOnly={field.key === 'opening_usdt' && paperFunded}
              value={field.key === 'opening_usdt' && paperFunded ? current.policy.opening_usdt ?? '' : draft[field.key]}
              onChange={event => changeField(field.key, event.target.value)} />
          </label>)}
        </fieldset>
        <fieldset disabled={pending} className="grid gap-3 sm:grid-cols-3">
          <legend className="mb-2 text-sm font-medium">Manual PHP/USDT quote</legend>
          <label className="grid gap-1 text-sm">PHP per USDT<Input type="number" inputMode="decimal" min="0" step="any" value={draft.fxRate} onChange={event => changeField('fxRate', event.target.value)} /></label>
          <label className="grid gap-1 text-sm">FX source<Input maxLength={120} value={draft.fxSource} onChange={event => changeField('fxSource', event.target.value)} /></label>
          <label className="grid gap-1 text-sm">FX observation time (local)<Input type="datetime-local" step="1" value={draft.fxAt} onChange={event => changeField('fxAt', event.target.value)} /></label>
        </fieldset>
        {current.environment === 'paper' ? <label className="flex items-center gap-2 text-sm">
          <input type="checkbox" checked={draft.paperExtensions} disabled={pending}
            onChange={event => changeField('paperExtensions', event.target.checked)} />
          Enable qualified take-profit extensions
        </label> : null}
        <Button type="submit" className="justify-self-start" disabled={pending || staleDraft || conflictRevision !== null}>{pending ? 'Saving…' : 'Save risk settings'}</Button>
      </form>
      {paperFunded ? <form className="flex flex-wrap items-end gap-3 border-t pt-4" onSubmit={event => {
        event.preventDefault()
        if (fundingEdit?.value && fundingEdit.revision === current.policy_revision) {
          void mutate('confirm-paper-funding', 'POST', { confirmed_usdt: fundingEdit.value },
            'Paper funding adjustment recorded.', fundingEdit.revision)
        }
      }}>
        <label className="grid gap-1 text-sm">New funded capital (USDT)
          <Input type="number" inputMode="decimal" min="0.000000000000000001" step="any"
            required value={fundingEdit?.value ?? ''} disabled={pending}
            onChange={event => setFundingEdit({ value: event.target.value, revision: current.policy_revision })} />
        </label>
        <Button type="submit" variant="outline" disabled={pending || !fundingEdit?.value
          || fundingEdit.revision !== current.policy_revision}>Confirm Paper funding adjustment</Button>
        {fundingEdit && fundingEdit.revision !== current.policy_revision ? <p role="status" className="text-sm">Paper funding changed. Review the current amount and reenter your adjustment.</p> : null}
      </form> : null}
      {staleDraft || conflictRevision !== null ? <div className="grid gap-2 justify-items-start">
        <p className="text-sm" role="status">{staleDraft
          ? 'Risk settings changed. Load the current values, then reapply your edits.'
          : 'Waiting for the current risk settings…'}</p>
        <Button type="button" variant="outline" disabled={!staleDraft || pending} onClick={() => {
          setEdit(null)
          setConflictRevision(null)
          setError(null)
          setMessage('Current risk settings loaded.')
        }}>Load current risk settings</Button>
      </div> : null}
      {current.funding_fx ? <p className="text-sm text-muted-foreground">Budget quote from {current.funding_fx.source} · <time dateTime={current.funding_fx.observed_at}>{new Date(current.funding_fx.observed_at).toLocaleString()}</time></p> : null}
      {fxCurrent && current.conversion_preview && !edit ? <div className="flex flex-wrap items-center gap-3">
        <p className="text-sm">{current.policy.starting_php} PHP converts to {current.conversion_preview} USDT.</p>
        <Button variant="outline" disabled={pending} onClick={() => void mutate('confirm-budget', 'POST',
          { confirmed_usdt: current.conversion_preview }, 'USDT opening capital confirmed.')}>Confirm USDT opening capital</Button>
      </div> : <p className="text-sm text-muted-foreground">{fxCurrent ? 'Save your changes to refresh the PHP conversion.' : 'Enter a current FX quote to convert the PHP budget.'}</p>}
      {error ? <p role="alert" className="text-sm text-destructive">{error}</p> : null}
      {message ? <p role="status" className="text-sm">{message}</p> : null}
    </CardContent>
  </Card>
}
