"""Deterministic Spot entry assessment with explicit evidence and time."""

from datetime import date, datetime, time, timedelta
from decimal import Context, Decimal, localcontext
from enum import StrEnum
from typing import Annotated
from zoneinfo import ZoneInfo

from app.services.risk_filters import EntryIntent, SpotRules, filter_size
from app.services.trading import Environment
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

D = Decimal
ZERO = D(0)
BPS = D(10_000)
RISK_CONTEXT = Context(prec=80)
FX_MAX_AGE = timedelta(hours=24)
MANILA = ZoneInfo("Asia/Manila")
PositiveAmount = Annotated[D, Field(gt=0, max_digits=30, decimal_places=18)]
NonnegativeAmount = Annotated[D, Field(ge=0, max_digits=30, decimal_places=18)]
Fraction = Annotated[D, Field(ge=0, le=1, max_digits=9, decimal_places=8)]
PositiveFraction = Annotated[D, Field(gt=0, le=1, max_digits=9, decimal_places=8)]
FeeBps = Annotated[D, Field(ge=0, lt=BPS, max_digits=10, decimal_places=6)]


class RiskModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)


class FxQuote(RiskModel):
    php_per_usdt: PositiveAmount
    source: Annotated[str, Field(min_length=1, max_length=120, pattern=r"\S")]
    observed_at: AwareDatetime

    def current(self, now: datetime) -> bool:
        return self.observed_at <= now < self.observed_at + FX_MAX_AGE

    def convert(self, php: Decimal, now: datetime) -> Decimal | None:
        if not self.current(now):
            return None
        with localcontext(RISK_CONTEXT):
            return (php / self.php_per_usdt).quantize(D("1e-18"), rounding="ROUND_DOWN")


class Policy(RiskModel):
    starting_php: PositiveAmount = D(1000)
    opening_usdt: PositiveAmount | None = None
    allocation_usdt: PositiveAmount | None = None
    reinvestment: Fraction = ZERO
    risk_per_trade: PositiveFraction = D("0.01")
    reserve: Annotated[D, Field(ge=0, lt=1, max_digits=8, decimal_places=8)] = D("0.20")
    fee_bps: FeeBps = D(10)
    slippage_bps: FeeBps = D(5)
    paper_extensions: bool = True
    daily_cap: PositiveAmount | None = None
    weekly_cap: PositiveAmount | None = None
    max_drawdown: PositiveFraction | None = None
    fx: FxQuote | None = None

    def missing_limits(self) -> tuple[str, ...]:
        return tuple(
            field
            for field in ("daily_cap", "weekly_cap", "max_drawdown")
            if getattr(self, field) is None
        )


class Account(RiskModel):
    environment: Environment
    source: str
    revision: str
    observed_at: AwareDatetime
    expires_at: AwareDatetime
    reconciled: bool
    free_usdt: NonnegativeAmount
    net_deposits: Decimal
    realized_gains: NonnegativeAmount
    realized_losses: NonnegativeAmount
    reinvested_profit: NonnegativeAmount
    withdrawable_profit: NonnegativeAmount
    equity: NonnegativeAmount
    adjusted_equity: Decimal
    high_water_equity: PositiveAmount
    day: date
    week: date
    daily_net: Decimal
    weekly_net: Decimal
    open_positions: Annotated[int, Field(ge=0)]
    unresolved_entries: Annotated[int, Field(ge=0)]
    entry_fee_bps: FeeBps
    exit_fee_bps: FeeBps
    open_symbol_orders: Annotated[int, Field(ge=0)] | None = None
    open_exchange_orders: Annotated[int, Field(ge=0)] | None = None
    symbol_exposure: NonnegativeAmount | None = None
    max_asset_base_quantity: NonnegativeAmount | None = None
    max_asset_quote_notional: NonnegativeAmount | None = None

    def current(self, now: datetime, environment: Environment) -> bool:
        day, week = loss_windows(now)
        return (
            self.reconciled
            and self.environment == environment
            and self.observed_at <= now < self.expires_at
            and (self.day, self.week) == (day, week)
        )


class Regime(StrEnum):
    NORMAL = "normal"
    CAUTION = "caution"
    HIGH_RISK = "high_risk"
    UNAVAILABLE = "unavailable"


class MarketMetric(RiskModel):
    value: Decimal | None
    measured: int
    required: int
    caution: Decimal
    high: Decimal


class MarketRisk(RiskModel):
    state: Regime = Regime.UNAVAILABLE
    complete: bool = False
    observed_at: AwareDatetime
    expires_at: AwareDatetime
    triggered: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()
    metrics: dict[str, MarketMetric] = Field(default_factory=dict)
    version: int = 1

    def current(self, now: datetime) -> bool:
        return self.observed_at <= now < self.expires_at


class Protection(RiskModel):
    day: date | None = None
    week: date | None = None
    daily_limit: Decimal | None = None
    daily_loss: Decimal | None = None
    weekly_limit: Decimal | None = None
    weekly_loss: Decimal | None = None
    drawdown: bool = False
    drawdown_limit: Decimal | None = None
    drawdown_value: Decimal | None = None


class Reason(RiskModel):
    code: str
    value: Decimal | None = None
    limit: Decimal | None = None
    fields: tuple[str, ...] = ()


class Capital(RiskModel):
    eligible: Decimal
    reserve: Decimal
    spendable: Decimal
    risk_budget: Decimal


class Proposal(RiskModel):
    identifier: str
    symbol: str
    revision: str
    expires_at: AwareDatetime
    ready: bool
    quote_at: AwareDatetime | None = None
    bid: PositiveAmount | None = None
    ask: PositiveAmount | None = None
    stop: Decimal | None = None
    target: Decimal | None = None
    trigger_price: Decimal | None = None
    max_drift: Decimal | None = None
    min_reward_risk: Decimal = ZERO
    intent: EntryIntent = EntryIntent.PRICED_BUY


class Sizing(RiskModel):
    quantity: Decimal
    entry_limit: Decimal | None
    stop: Decimal
    target: Decimal
    buy_fill: Decimal
    target_fill: Decimal
    stop_fill: Decimal
    buy_cost: Decimal
    entry_fee: Decimal
    target_fee: Decimal
    stop_fee: Decimal
    spread_bps: Decimal
    slippage_bps: Decimal
    gross_target: Decimal
    net_target: Decimal
    stop_loss: Decimal
    reward_risk: Decimal


class Decision(RiskModel):
    approved: bool
    reasons: tuple[Reason, ...]
    evaluated_at: AwareDatetime
    expires_at: AwareDatetime
    environment: Environment
    proposal_id: str
    symbol: str
    proposal_revision: str
    policy_revision: int
    account_revision: str | None
    market_at: AwareDatetime
    filters_at: AwareDatetime | None
    intent: EntryIntent
    capital: Capital | None
    sizing: Sizing | None


def loss_windows(now: datetime) -> tuple[date, date]:
    day = now.astimezone(MANILA).date()
    return day, day - timedelta(days=day.weekday())


def next_loss_boundary(now: datetime) -> datetime:
    return datetime.combine(
        now.astimezone(MANILA).date() + timedelta(days=1), time(), MANILA
    )


def drawdown(account: Account) -> Decimal:
    with localcontext(RISK_CONTEXT):
        return max(
            ZERO,
            (account.high_water_equity - account.adjusted_equity)
            / account.high_water_equity,
        )


def loss_latch(
    period: date,
    loss: Decimal,
    cap: Decimal | None,
    previous: tuple[date | None, Decimal | None, Decimal | None],
    clear_elapsed: bool,
) -> tuple[date | None, Decimal | None, Decimal | None]:
    previous_period, previous_limit, _ = previous
    if (
        cap is not None
        and loss >= cap
        and (previous_period != period or previous_limit is None)
    ):
        return period, cap, loss
    if clear_elapsed and previous_period != period:
        return None, None, None
    return previous


def assess_protection(
    now: datetime,
    policy: Policy,
    account: Account | None,
    prior: Protection,
    environment: Environment,
    *,
    clear_elapsed: bool = False,
) -> Protection:
    if account is None or not account.current(now, environment):
        return prior
    day, week = loss_windows(now)
    limit = prior.drawdown_limit
    trigger_drawdown = prior.drawdown_value
    measured_drawdown = drawdown(account)
    if (
        policy.max_drawdown is not None
        and measured_drawdown >= policy.max_drawdown
        and (limit is None or policy.max_drawdown < limit)
    ):
        limit, trigger_drawdown = policy.max_drawdown, measured_drawdown
    daily_latch, daily_limit, daily_loss = loss_latch(
        day,
        account.daily_net.copy_negate(),
        policy.daily_cap,
        (prior.day, prior.daily_limit, prior.daily_loss),
        clear_elapsed,
    )
    weekly_latch, weekly_limit, weekly_loss = loss_latch(
        week,
        account.weekly_net.copy_negate(),
        policy.weekly_cap,
        (prior.week, prior.weekly_limit, prior.weekly_loss),
        clear_elapsed,
    )
    return Protection(
        day=daily_latch,
        week=weekly_latch,
        daily_limit=daily_limit,
        daily_loss=daily_loss,
        weekly_limit=weekly_limit,
        weekly_loss=weekly_loss,
        drawdown=prior.drawdown or limit is not None,
        drawdown_limit=limit,
        drawdown_value=trigger_drawdown,
    )


def risk_capital(policy: Policy, account: Account) -> Capital:
    with localcontext(RISK_CONTEXT):
        reinvested = min(
            account.reinvested_profit, account.realized_gains * policy.reinvestment
        )
        eligible = max(
            ZERO, account.net_deposits + reinvested - account.realized_losses
        )
        cap = min(eligible, policy.allocation_usdt or policy.opening_usdt or ZERO)
        reserve = cap * policy.reserve
        return Capital(
            eligible=cap,
            reserve=reserve,
            spendable=max(ZERO, min(cap, account.free_usdt) - reserve),
            risk_budget=cap * policy.risk_per_trade,
        )


def entry_reasons(
    now: datetime,
    environment: Environment,
    policy: Policy,
    account: Account | None,
    market: MarketRisk,
    protection: Protection,
) -> tuple[Reason, ...]:
    reasons = []
    if missing := policy.missing_limits():
        reasons.append(Reason(code="risk_settings_incomplete", fields=missing))
    if policy.opening_usdt is None and policy.allocation_usdt is None:
        reasons.append(Reason(code="capital_unconfigured"))
    if (
        not market.current(now)
        or not market.complete
        or market.state == Regime.UNAVAILABLE
    ):
        reasons.append(
            Reason(code="market_evidence_unavailable", fields=market.missing)
        )
    if market.current(now) and market.state in (Regime.CAUTION, Regime.HIGH_RISK):
        reasons.append(Reason(code=f"market_{market.state}", fields=market.triggered))
    if account is None or not account.current(now, environment):
        reasons.append(Reason(code="account_evidence_unavailable"))
    elif account.open_positions or account.unresolved_entries:
        reasons.append(Reason(code="entry_slot_unavailable"))
    effective = assess_protection(now, policy, account, protection, environment)
    if effective.day is not None:
        reasons.append(
            Reason(
                code="daily_loss_limit",
                value=effective.daily_loss,
                limit=effective.daily_limit,
            )
        )
    if effective.week is not None:
        reasons.append(
            Reason(
                code="weekly_loss_limit",
                value=effective.weekly_loss,
                limit=effective.weekly_limit,
            )
        )
    if effective.drawdown:
        reasons.append(
            Reason(
                code="capital_protection",
                value=effective.drawdown_value,
                limit=effective.drawdown_limit,
            )
        )
    if account is not None and account.current(now, environment):
        capital = risk_capital(policy, account)
        if capital.spendable <= 0 or capital.risk_budget <= 0:
            reasons.append(Reason(code="insufficient_capital", value=capital.spendable))
    return tuple(reasons)


def size_proposal(
    proposal: Proposal,
    rules: SpotRules,
    account: Account,
    policy: Policy,
    capital: Capital,
    now: datetime,
) -> Sizing | Reason:
    bid, ask, stop, target = proposal.bid, proposal.ask, proposal.stop, proposal.target
    if (
        bid is None
        or ask is None
        or stop is None
        or target is None
        or not 0 < stop < bid < ask < target
    ):
        return Reason(code="invalid_trade_geometry")
    stop = rules.price_ceil(stop)
    target = rules.price_floor(target)
    slip = policy.slippage_bps / BPS
    half_spread = (ask - bid) / 2
    buy_fill = rules.price_ceil(ask * (1 + slip))
    if proposal.trigger_price is not None and proposal.max_drift is not None:
        drift = max(
            abs(ask - proposal.trigger_price), abs(buy_fill - proposal.trigger_price)
        )
        if drift > proposal.max_drift:
            return Reason(
                code="entry_price_drift", value=drift, limit=proposal.max_drift
            )
    target_fill = (target - half_spread) * (1 - slip)
    stop_fill = (stop - half_spread) * (1 - slip)
    if not 0 < stop_fill < buy_fill < target_fill or stop >= bid:
        return Reason(code="invalid_trade_geometry")
    for price in (stop, target):
        if rejection := rules.price_failure(price):
            return Reason(
                code=rejection.code, value=rejection.value, limit=rejection.limit
            )
    if account.environment == Environment.PAPER:
        fee_in = fee_out = policy.fee_bps / BPS
    else:
        fee_in, fee_out = account.entry_fee_bps / BPS, account.exit_fee_bps / BPS
    buy_unit = buy_fill * (1 + fee_in)
    risk_unit = buy_unit - stop_fill * (1 - fee_out)
    reward_unit = target_fill * (1 - fee_out) - buy_unit
    if reward_unit <= 0 or reward_unit < proposal.min_reward_risk * risk_unit:
        return Reason(
            code="net_reward_too_low",
            value=reward_unit / risk_unit,
            limit=proposal.min_reward_risk,
        )
    ceiling = min(capital.spendable / buy_unit, capital.risk_budget / risk_unit)
    if account.max_asset_base_quantity is not None:
        ceiling = min(ceiling, account.max_asset_base_quantity)
    if account.max_asset_quote_notional is not None:
        ceiling = min(ceiling, account.max_asset_quote_notional / buy_fill)
    quantity, rejection = filter_size(
        rules,
        proposal.intent,
        buy_fill,
        ceiling,
        now,
        account.open_symbol_orders,
        account.open_exchange_orders,
        account.symbol_exposure,
    )
    if rejection is not None:
        return Reason(code=rejection.code, value=rejection.value, limit=rejection.limit)
    assert quantity is not None
    for measured, budget in (
        (quantity * buy_unit, capital.spendable),
        (quantity * risk_unit, capital.risk_budget),
    ):
        if measured > budget:
            return Reason(code="size_exceeds_budget", value=measured, limit=budget)
    return Sizing(
        quantity=quantity,
        entry_limit=buy_fill if proposal.intent == EntryIntent.PRICED_BUY else None,
        stop=stop,
        target=target,
        buy_fill=buy_fill,
        target_fill=target_fill,
        stop_fill=stop_fill,
        buy_cost=quantity * buy_unit,
        entry_fee=quantity * buy_fill * fee_in,
        target_fee=quantity * target_fill * fee_out,
        stop_fee=quantity * stop_fill * fee_out,
        spread_bps=(ask - bid) * BPS / ((ask + bid) / 2),
        slippage_bps=policy.slippage_bps,
        gross_target=quantity * (target - (ask + bid) / 2),
        net_target=quantity * reward_unit,
        stop_loss=quantity * risk_unit,
        reward_risk=reward_unit / risk_unit,
    )


def evaluate_entry(
    now: datetime,
    environment: Environment,
    policy: Policy,
    policy_revision: int,
    account: Account | None,
    market: MarketRisk,
    protection: Protection,
    proposal: Proposal,
    rules: SpotRules | None,
) -> Decision:
    reasons = list(entry_reasons(now, environment, policy, account, market, protection))
    if proposal.intent in (EntryIntent.MARKET_SELL, EntryIntent.PRICED_SELL):
        reasons.append(Reason(code="exchange_intent_unavailable"))
    if not proposal.ready or now >= proposal.expires_at:
        reasons.append(Reason(code="proposal_not_current"))
    if (
        proposal.quote_at is None
        or not proposal.quote_at <= now < proposal.quote_at + timedelta(seconds=30)
    ):
        reasons.append(Reason(code="quote_unavailable"))
    if rules is None or rules.symbol != proposal.symbol or not rules.current(now):
        reasons.append(Reason(code="exchange_rules_unavailable"))
    capital = (
        risk_capital(policy, account)
        if account is not None and account.current(now, environment)
        else None
    )
    sizing = None
    until = now
    if not reasons:
        assert account is not None and rules is not None and capital is not None
        assert proposal.quote_at is not None
        with localcontext(RISK_CONTEXT):
            result = size_proposal(proposal, rules, account, policy, capital, now)
        if isinstance(result, Reason):
            reasons.append(result)
        else:
            sizing = result
            until = min(
                proposal.expires_at,
                proposal.quote_at + timedelta(seconds=30),
                rules.valid_until(proposal.intent),
                market.expires_at,
                account.expires_at,
                next_loss_boundary(now),
            )
    return Decision(
        approved=not reasons,
        reasons=tuple(reasons),
        evaluated_at=now,
        expires_at=until,
        environment=environment,
        proposal_id=proposal.identifier,
        symbol=proposal.symbol,
        proposal_revision=proposal.revision,
        policy_revision=policy_revision,
        account_revision=account.revision if account else None,
        market_at=market.observed_at,
        filters_at=rules.observed_at if rules else None,
        capital=capital,
        sizing=sizing,
        intent=proposal.intent,
    )
