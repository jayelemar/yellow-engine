from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, localcontext
from uuid import uuid4

from app.core.market_constants import MarketSettings
from app.models.schema import (
    market_candles,
    market_instruments,
    market_pair_status,
    market_universes,
    market_worker_status,
    signals,
    strategy_versions,
    trade_plans,
)
from app.services.audit import append_audit
from app.services.market_rules import INTERVAL_MS, MAX_SCANNER_PAIRS, Candle
from app.services.market_store import (
    PAIR_STALE_AFTER,
    WORKER_STALE_AFTER,
    PublishedPair,
    ScannerPublicationExpired,
    epoch_ms,
    utc_from_ms,
)
from app.services.risk_engine import (
    RISK_CONTEXT,
    ZERO,
    Proposal,
    assess_protection,
    entry_reasons,
    evaluate_entry,
)
from app.services.risk_engine import Decision as RiskDecision
from app.services.risk_engine import Reason as RiskReason
from app.services.risk_market import MarketSample, PairEvidence, market_assessment
from app.services.risk_store import (
    RiskStatus,
    publish_risk_transitions,
    published_proposal_decisions,
    record_public_risk,
    risk_status,
)
from app.services.strategy_analysis import (
    MAX_ATR_SHARE,
    MIN_REWARD_RISK,
    SCENARIO,
    STRATEGY_VERSION,
    Decision,
    MarketInput,
    MarketRegime,
    Quote,
    Regime,
    Scenario,
    State,
    Strategy,
    TradePlan,
    evaluate,
    market_regime,
    rank_key,
    window_return,
)
from app.services.strategy_indicators import (
    INTERVALS,
    WINDOW,
    IndicatorWindow,
    close_boundary,
    indicators,
)
from app.services.trading import Environment, set_trading_environment
from app.services.trading_modes import TradingModeState, read_mode_state
from pydantic import BaseModel
from sqlalchemy import Row, and_, select, true, union_all
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

MAX_OPPORTUNITIES = MAX_SCANNER_PAIRS * len(Strategy)
ENTRY_STEP = INTERVAL_MS["15m"]


class Evidence(BaseModel):
    version: int = 1
    evaluated_at: datetime
    cutoff: datetime
    valid_until: datetime
    timeframes: dict[str, datetime]
    quote: Quote
    regime: MarketRegime
    decision: Decision
    scenario: Scenario = SCENARIO
    plan_evaluated_at: datetime | None = None


class OpportunitySummary(BaseModel):
    id: str
    symbol: str
    strategy: Strategy
    state: State
    reason: str
    evaluated_at: datetime
    cutoff: datetime
    valid_until: datetime
    has_plan: bool
    rank: int | None = None
    score: Decimal | None = None
    risk_approved: bool | None = None
    risk_reasons: tuple[str, ...] = ()
    risk_expires_at: datetime | None = None
    risk_evaluated_at: datetime | None = None
    risk_policy_revision: int | None = None
    risk_proposal_revision: str | None = None
    risk_publication_id: int | None = None


class OpportunitySnapshot(BaseModel):
    environment: Environment
    mode_revision: datetime
    server_time: datetime
    market_snapshot_at: datetime | None
    published_at: datetime | None
    regime: MarketRegime | None
    risk_policy_revision: int | None = None
    risk_publication_id: int | None = None
    opportunities: list[OpportunitySummary]


class OpportunityDetail(BaseModel):
    environment: Environment
    mode_revision: datetime
    server_time: datetime
    market_snapshot_at: datetime | None
    published_at: datetime
    regime: MarketRegime | None
    opportunity: OpportunitySummary
    evidence: Evidence
    risk_policy_revision: int
    risk_publication_id: int | None
    risk: RiskDecision | None = None


@dataclass(frozen=True, slots=True)
class Publication:
    day: date
    published_at: datetime
    pairs: tuple[PublishedPair, ...]

    def identity(self, cutoff: int, mode: TradingModeState) -> str:
        return (
            f"{utc_from_ms(cutoff).isoformat(timespec='microseconds')}|"
            f"{self.day.isoformat()}|{self.published_at.astimezone(UTC).isoformat(timespec='microseconds')}|"
            f"{mode.revision.astimezone(UTC).isoformat(timespec='microseconds')}"
        )


async def latest_publication(
    db: AsyncConnection, *, before: date | None = None
) -> Publication | None:
    query = select(
        market_universes.c.utc_date,
        market_universes.c.published_at,
        market_universes.c.pairs,
    )
    if before is not None:
        query = query.where(market_universes.c.utc_date < before)
    row = (
        await db.execute(query.order_by(market_universes.c.utc_date.desc()).limit(1))
    ).first()
    if row is None:
        return None
    return Publication(
        row.utc_date,
        row.published_at,
        tuple(PublishedPair.model_validate(pair) for pair in row.pairs),
    )


def version_catalog():
    strategy_code = strategy_versions.c.scanner_strategy
    return select(strategy_versions.c.id, strategy_code.label("name")).where(
        strategy_code.in_(tuple(Strategy)),
        strategy_versions.c.version == STRATEGY_VERSION,
    )


async def lineup_instruments(db: AsyncConnection, symbols: list[str]) -> dict[str, int]:
    return dict(
        (
            await db.execute(
                select(market_instruments.c.symbol, market_instruments.c.id).where(
                    market_instruments.c.symbol.in_(symbols)
                )
            )
        )
        .tuples()
        .all()
    )


class ClosedWindows:
    """Only complete, immutable Phase 4 windows are cached between ticks."""

    def __init__(self) -> None:
        self.windows: dict[tuple[int, str], IndicatorWindow] = {}

    async def read(
        self, db: AsyncConnection, instrument_ids: list[int], cutoff: int
    ) -> dict[int, dict[str, IndicatorWindow]]:
        current = {
            (instrument, interval): window
            for (instrument, interval), window in self.windows.items()
            if instrument in instrument_ids
            and window.close_ms == close_boundary(cutoff, interval)
            and (
                interval != "1h" or window.points[-1].candle.taker_buy_quote is not None
            )
        }
        queries = []
        for interval in INTERVALS:
            missing = [
                instrument
                for instrument in instrument_ids
                if (instrument, interval) not in current
            ]
            if missing:
                end = close_boundary(cutoff, interval)
                start = end - WINDOW * INTERVAL_MS[interval]
                queries.append(
                    select(market_candles).where(
                        market_candles.c.instrument_id.in_(missing),
                        market_candles.c.interval == interval,
                        market_candles.c.opened_at >= utc_from_ms(start),
                        market_candles.c.opened_at < utc_from_ms(end),
                    )
                )
        if queries:
            query = queries[0] if len(queries) == 1 else union_all(*queries)
            rows: dict[tuple[int, str], list[Candle]] = defaultdict(list)
            for row in await db.execute(
                query.order_by("instrument_id", "interval", "opened_at")
            ):
                rows[row.instrument_id, row.interval].append(
                    Candle(
                        epoch_ms(row.opened_at),
                        row.open,
                        row.high,
                        row.low,
                        row.close,
                        row.volume,
                        row.quote_volume,
                        row.taker_buy_quote,
                    )
                )
            for key, candles in rows.items():
                window = indicators(tuple(candles), key[1], cutoff)
                if window is not None:
                    current[key] = window
        self.windows = current
        result: dict[int, dict[str, IndicatorWindow]] = defaultdict(dict)
        for (instrument, interval), window in current.items():
            result[instrument][interval] = window
        return result


def no_quote() -> Quote:
    return Quote(
        price=None,
        ticker_at=None,
        book_at=None,
        spread_bps=None,
        bid_depth=None,
        ask_depth=None,
        expires_at=None,
        reason="Current market evidence is unavailable",
    )


def latest_decisions(environment: Environment, instrument_ids: list[int]):
    catalog = version_catalog().subquery()
    latest = (
        select(
            signals.c.id,
            signals.c.state,
            signals.c.details,
            signals.c.evaluation_identity,
        )
        .where(
            signals.c.environment == environment,
            signals.c.instrument_id == market_instruments.c.id,
            signals.c.strategy_version_id == catalog.c.id,
            signals.c.evaluation_identity.is_not(None),
        )
        .order_by(signals.c.evaluation_identity.desc())
        .limit(1)
        .correlate(market_instruments, catalog)
        .lateral()
    )
    return (
        select(
            market_instruments.c.id.label("instrument_id"),
            catalog.c.id.label("version_id"),
            catalog.c.name,
            latest,
        )
        .select_from(market_instruments.join(catalog, true()).outerjoin(latest, true()))
        .where(market_instruments.c.id.in_(instrument_ids))
    )


def plan_values(plan: TradePlan) -> dict:
    return {
        "entry_price": plan.reference,
        "quantity": plan.quantity,
        "stop_price": plan.stop,
        "target_price": plan.target,
    }


def assess_proposal(
    status: RiskStatus,
    identifier: str,
    symbol: str,
    identity: str,
    publication_id: int | None,
    state: State,
    evidence: Evidence,
    pair: PairEvidence | None,
    now: datetime,
) -> RiskDecision:
    plan = evidence.decision.plan
    account = status.account
    if account is not None and status.environment == Environment.PAPER:
        account = account.model_copy(
            update={"symbol_exposure": status.paper_exposure.get(symbol, ZERO)}
        )
    return evaluate_entry(
        now,
        status.environment,
        status.policy,
        status.policy_revision,
        account,
        status.market,
        status.protection,
        Proposal(
            identifier=identifier,
            symbol=symbol,
            revision=f"{identity}|{evidence.evaluated_at.isoformat()}|{publication_id}",
            expires_at=evidence.valid_until,
            ready=state == State.READY and plan is not None,
            quote_at=pair.book_at if pair else None,
            bid=pair.bid if pair else None,
            ask=pair.ask if pair else None,
            stop=plan.stop if plan else None,
            target=plan.target if plan else None,
            trigger_price=plan.trigger_close if plan else None,
            max_drift=plan.max_drift if plan else None,
            min_reward_risk=MIN_REWARD_RISK,
        ),
        pair.rules if pair else None,
    )


def risk_samples(
    inputs: dict[int, MarketInput],
    pairs: dict[int, PairEvidence],
    captured_at: datetime,
    settings: MarketSettings,
) -> list[MarketSample]:
    samples = []
    with localcontext(RISK_CONTEXT):
        for identifier, market in inputs.items():
            quote = market.quote
            pair = pairs.get(identifier)
            quote_expiry = (
                quote.expires_at
                if quote.ticker_at is not None
                and quote.book_at is not None
                and quote.expires_at is not None
                and max(quote.ticker_at, quote.book_at)
                <= captured_at
                < quote.expires_at
                else None
            )
            book_at = pair.book_at if pair is not None else None
            book_expiry = (
                book_at + PAIR_STALE_AFTER
                if book_at is not None
                and book_at <= captured_at < book_at + PAIR_STALE_AFTER
                and (pair.below_depth_floor is not None or quote.spread_bps is not None)
                else None
            )
            expiries = [
                expiry for expiry in (quote_expiry, book_expiry) if expiry is not None
            ]
            if not expiries:
                continue
            windows = market.windows if quote_expiry is not None else {}
            hour = windows.get("1h")
            four_hour = windows.get("4h")
            entry = windows.get("15m")
            candle = hour.points[-1].candle if hour else None
            sell_share = None
            if (
                candle
                and candle.quote_volume > 0
                and candle.taker_buy_quote is not None
            ):
                sell_share = 1 - candle.taker_buy_quote / candle.quote_volume
            low_depth = (
                pair.below_depth_floor
                if pair is not None and book_expiry is not None
                else None
            )
            wide_spread = None
            if quote.spread_bps is not None and book_expiry is not None:
                wide_spread = quote.spread_bps > settings.max_spread_bps
            samples.append(
                MarketSample(
                    symbol=market.symbol,
                    expiry=min(expiries),
                    btc_return=window_return(four_hour) if four_hour else None,
                    hourly_return=window_return(hour) if hour else None,
                    hourly_closes=hour.recent_closes if hour else (),
                    atr_share=entry.points[-1].atr / entry.points[-1].candle.close
                    if entry
                    else None,
                    sell_share=sell_share,
                    low_depth=low_depth,
                    wide_spread=wide_spread,
                )
            )
    return samples


async def audit_transition(
    db: AsyncConnection,
    mode: TradingModeState,
    signal_id: int,
    previous: str | None,
    state: State,
    reason: str,
) -> None:
    await append_audit(
        db,
        "scanner_signal_transition",
        state.value,
        uuid4(),
        category="decision",
        target=f"signal:{signal_id}",
        actor_id=None,
        environment=mode.environment,
        details={"from": previous or "none", "reason": reason},
    )


async def retire_signal(
    db: AsyncConnection, mode: TradingModeState, row: Row, now: datetime, reason: str
) -> None:
    evidence = Evidence.model_validate(row.details)
    evidence.decision.state = State.INVALIDATED
    evidence.decision.reason = reason
    evidence.decision.score = None
    evidence.valid_until = min(now, evidence.valid_until)
    await db.execute(
        signals.update()
        .where(signals.c.environment == mode.environment, signals.c.id == row.id)
        .values(state=State.INVALIDATED, details=evidence.model_dump(mode="json"))
    )
    await audit_transition(db, mode, row.id, State.READY, State.INVALIDATED, reason)


class OpportunityPublisher:
    def __init__(self, settings: MarketSettings, clock: Callable[[], datetime]) -> None:
        self.settings = settings
        self.clock = clock
        self.windows = ClosedWindows()

    async def publish(
        self,
        db: AsyncConnection,
        lineup_day: date | None,
        captured_at: datetime,
        quotes: dict[int, Quote],
        risk_pairs: dict[int, PairEvidence] | None = None,
    ) -> None:
        publication = await latest_publication(db)
        if publication is None or publication.day != lineup_day:
            return
        mode = await read_mode_state(db, lock=False)
        cutoff = close_boundary(epoch_ms(captured_at), "15m")
        identity = publication.identity(cutoff, mode)
        ids = await lineup_instruments(db, [pair.symbol for pair in publication.pairs])
        windows = await self.windows.read(db, list(ids.values()), cutoff)
        inputs = {
            ids[pair.symbol]: MarketInput(
                pair.symbol,
                Decimal(pair.average_quote_volume),
                quotes.get(ids[pair.symbol]) or no_quote(),
                windows.get(ids[pair.symbol], {}),
            )
            for pair in publication.pairs
            if pair.symbol in ids
        }
        regime = market_regime(
            list(inputs.values()), captured_at, lineup_size=len(publication.pairs)
        )
        await set_trading_environment(db, mode.environment)
        existing = []
        if inputs:
            existing = (
                await db.execute(latest_decisions(mode.environment, list(inputs)))
            ).all()
            if {row.name for row in existing} != set(Strategy):
                raise ValueError("Phase 5 strategy versions are unavailable")
        former = await latest_publication(db, before=publication.day)
        retired = []
        if former is not None:
            removed = [pair.symbol for pair in former.pairs if pair.symbol not in ids]
            if removed:
                removed_ids = await lineup_instruments(db, removed)
                retired = (
                    await db.execute(
                        latest_decisions(mode.environment, list(removed_ids.values()))
                    )
                ).all()

        proposals = []
        for row in existing:
            if (
                row.evaluation_identity is not None
                and row.evaluation_identity > identity
            ):
                return
            market = inputs[row.instrument_id]
            decision = evaluate(
                Strategy(row.name), market, regime, captured_at, self.settings
            )
            expiry = utc_from_ms(cutoff + ENTRY_STEP)
            bound = min(
                date
                for date in (
                    expiry,
                    captured_at + WORKER_STALE_AFTER,
                    market.quote.expires_at,
                    regime.expires_at,
                )
                if date is not None
            )
            prior = (
                Evidence.model_validate(row.details)
                if row.evaluation_identity == identity
                else None
            )
            if prior is not None and prior.evaluated_at > captured_at:
                return
            evidence = Evidence(
                evaluated_at=captured_at,
                cutoff=utc_from_ms(cutoff),
                valid_until=bound,
                timeframes={
                    interval: utc_from_ms(window.close_ms)
                    for interval, window in market.windows.items()
                },
                quote=market.quote,
                regime=regime,
                decision=decision,
                plan_evaluated_at=captured_at if decision.plan is not None else None,
            )
            if (
                decision.plan is None
                and prior is not None
                and prior.decision.plan is not None
            ):
                evidence.decision.plan = prior.decision.plan
                evidence.plan_evaluated_at = prior.plan_evaluated_at
            proposals.append((row, evidence))

        # The lease and the MarketWriter transaction lock serialize publication
        # with Phase 4. The settings row lock checks for a concurrent revision
        # and keeps its mode stable through the commit.
        if (
            await read_mode_state(db) != mode
            or await latest_publication(db) != publication
        ):
            return
        deadline = min(
            utc_from_ms(cutoff + ENTRY_STEP), captured_at + WORKER_STALE_AFTER
        )
        now = self.clock()
        if not captured_at <= now < deadline:
            return
        await self.save(db, mode, identity, proposals, now)
        if risk_pairs is not None:
            assessment = market_assessment(
                tuple(pair.symbol for pair in publication.pairs),
                risk_samples(inputs, risk_pairs, captured_at, self.settings),
                captured_at,
                deadline,
                MAX_ATR_SHARE,
            )
            publication_id = await record_public_risk(
                db, publication.published_at, assessment
            )
            status = await risk_status(db, mode, now, assessment, for_write=True)
            current_rows = (
                {
                    (row.instrument_id, row.version_id): row.id
                    for row in await db.execute(
                        latest_decisions(mode.environment, list(ids.values()))
                    )
                    if row.evaluation_identity == identity and row.id is not None
                }
                if proposals
                else {}
            )

            def assess_current_proposals(
                current: RiskStatus,
            ) -> dict[str, RiskDecision]:
                return {
                    f"{inputs[row.instrument_id].symbol}:{row.name}": assess_proposal(
                        current,
                        str(current_rows[row.instrument_id, row.version_id]),
                        inputs[row.instrument_id].symbol,
                        identity,
                        publication_id,
                        evidence.decision.state,
                        evidence,
                        risk_pairs.get(row.instrument_id),
                        now,
                    )
                    for row, evidence in proposals
                    if evidence.decision.state == State.READY
                    and (row.instrument_id, row.version_id) in current_rows
                }

            decisions = assess_current_proposals(status)
            recovered = status.protection
            if mode.environment == Environment.PAPER:
                recovered = assess_protection(
                    now,
                    status.policy,
                    status.account,
                    status.protection,
                    mode.environment,
                    clear_elapsed=True,
                )
            if (recovered.day, recovered.week) != (
                status.protection.day,
                status.protection.week,
            ):
                checked = assess_current_proposals(
                    status.model_copy(update={"protection": recovered})
                )
                if any(decision.approved for decision in checked.values()):
                    status = status.model_copy(
                        update={
                            "protection": recovered,
                            "reasons": entry_reasons(
                                now,
                                mode.environment,
                                status.policy,
                                status.account,
                                status.market,
                                recovered,
                            ),
                        }
                    )
                    decisions = checked
            await publish_risk_transitions(db, mode, status, decisions)
        for row in retired:
            if row.state == State.READY and row.evaluation_identity < identity:
                await retire_signal(db, mode, row, now, "lineup_removed")
        evaluation_deadline = min(
            (
                evidence.valid_until
                for _, evidence in proposals
                if evidence.decision.state != State.INVALIDATED
            ),
            default=deadline,
        )
        if not captured_at <= self.clock() < min(deadline, evaluation_deadline):
            raise ScannerPublicationExpired

    async def save(
        self,
        db: AsyncConnection,
        mode: TradingModeState,
        identity: str,
        proposals: list[tuple[Row, Evidence]],
        now: datetime,
    ) -> None:
        rows = []
        for previous, evidence in proposals:
            if (
                evidence.decision.state != State.INVALIDATED
                and now >= evidence.valid_until
            ):
                evidence.decision.state = State.INVALIDATED
                evidence.decision.reason = "snapshot_stale"
                evidence.decision.score = None
                evidence.decision.factors = {}
                if previous.evaluation_identity == identity:
                    prior = Evidence.model_validate(previous.details)
                    evidence.decision.plan = prior.decision.plan
                    evidence.plan_evaluated_at = prior.plan_evaluated_at
                else:
                    evidence.decision.plan = None
                    evidence.plan_evaluated_at = None
            payload = evidence.model_dump(mode="json")
            if previous.evaluation_identity == identity and previous.details == payload:
                continue
            rows.append(
                {
                    "environment": mode.environment,
                    "instrument_id": previous.instrument_id,
                    "strategy_version_id": previous.version_id,
                    "operation_mode": mode.operation_mode,
                    "evaluation_identity": identity,
                    "state": evidence.decision.state,
                    "details": payload,
                }
            )
        if not rows:
            return
        query = insert(signals).values(rows)
        changed = {
            (row.instrument_id, row.strategy_version_id): row.id
            for row in await db.execute(
                query.on_conflict_do_update(
                    constraint="uq_signals_evaluation_identity",
                    set_={
                        "state": query.excluded.state,
                        "details": query.excluded.details,
                    },
                ).returning(
                    signals.c.instrument_id, signals.c.strategy_version_id, signals.c.id
                )
            )
        }
        ready = []
        for previous, evidence in proposals:
            decision = evidence.decision
            signal_id = changed.get((previous.instrument_id, previous.version_id))
            if signal_id is None:
                continue
            before = previous.state
            if before == State.READY:
                if previous.evaluation_identity != identity:
                    await retire_signal(db, mode, previous, now, "superseded")
                    before = State.INVALIDATED
                elif (
                    decision.state == State.READY
                    and evidence.evaluated_at
                    >= Evidence.model_validate(previous.details).valid_until
                ):
                    await audit_transition(
                        db,
                        mode,
                        previous.id,
                        before,
                        State.INVALIDATED,
                        "snapshot_stale",
                    )
                    before = State.INVALIDATED
            if before != decision.state and State.READY in (before, decision.state):
                await audit_transition(
                    db, mode, signal_id, before, decision.state, decision.reason
                )
            if decision.state == State.READY:
                assert decision.plan is not None
                ready.append((signal_id, decision.plan))
        if ready:
            await self.save_plans(db, mode, ready)

    async def save_plans(
        self,
        db: AsyncConnection,
        mode: TradingModeState,
        ready: list[tuple[int, TradePlan]],
    ) -> None:
        plan_ids = dict(
            (
                await db.execute(
                    select(trade_plans.c.signal_id, trade_plans.c.id).where(
                        trade_plans.c.environment == mode.environment,
                        trade_plans.c.signal_id.in_(
                            [signal_id for signal_id, _ in ready]
                        ),
                    )
                )
            )
            .tuples()
            .all()
        )
        new = []
        for signal_id, plan in ready:
            values = plan_values(plan)
            if signal_id in plan_ids:
                await db.execute(
                    trade_plans.update()
                    .where(
                        trade_plans.c.environment == mode.environment,
                        trade_plans.c.id == plan_ids[signal_id],
                    )
                    .values(**values)
                )
            else:
                new.append(
                    dict(
                        environment=mode.environment,
                        signal_id=signal_id,
                        operation_mode=mode.operation_mode,
                        **values,
                    )
                )
        if new:
            await db.execute(trade_plans.insert(), new)


async def read_opportunities(
    engine: AsyncEngine,
    clock: Callable[[], datetime],
    opportunity_id: int | None = None,
) -> OpportunitySnapshot | OpportunityDetail | None:
    async with engine.connect() as connection:
        db = await connection.execution_options(isolation_level="REPEATABLE READ")
        async with db.begin():
            mode = await read_mode_state(db)
            await set_trading_environment(db, mode.environment)
            publication = await latest_publication(db)
            now = clock()
            worker = (await db.execute(select(market_worker_status))).first()
            market_snapshot_at = worker.updated_at if worker is not None else None
            if publication is None or not publication.pairs:
                return (
                    None
                    if opportunity_id is not None
                    else OpportunitySnapshot(
                        environment=mode.environment,
                        mode_revision=mode.revision,
                        server_time=now,
                        market_snapshot_at=market_snapshot_at,
                        published_at=publication.published_at if publication else None,
                        regime=None,
                        risk_publication_id=worker.snapshot_id
                        if worker is not None
                        else None,
                        opportunities=[],
                    )
                )
            cutoff = close_boundary(epoch_ms(now), "15m")
            current = publication.identity(cutoff, mode)
            previous = publication.identity(cutoff - ENTRY_STEP, mode)
            catalog = version_catalog().subquery()
            records = (
                await db.execute(
                    select(
                        signals.c.id,
                        signals.c.details,
                        signals.c.evaluation_identity,
                        market_instruments.c.symbol,
                        market_pair_status.c.reason.label("market_reason"),
                        market_pair_status.c.observed_at,
                        market_pair_status.c.risk_evidence,
                    )
                    .join(
                        market_instruments,
                        market_instruments.c.id == signals.c.instrument_id,
                    )
                    .join(catalog, catalog.c.id == signals.c.strategy_version_id)
                    .outerjoin(
                        market_pair_status,
                        and_(
                            market_pair_status.c.instrument_id
                            == signals.c.instrument_id,
                            market_pair_status.c.utc_date == publication.day,
                        ),
                    )
                    .where(
                        signals.c.environment == mode.environment,
                        market_instruments.c.symbol.in_(
                            [pair.symbol for pair in publication.pairs]
                        ),
                        signals.c.evaluation_identity.in_((current, previous)),
                    )
                    .limit(2 * MAX_OPPORTUNITIES)
                )
            ).all()
            status = await risk_status(db, mode, clock())
            published_decisions = await published_proposal_decisions(db, mode)
            now = clock()

    opportunities: dict[tuple[str, Strategy], tuple[OpportunitySummary, Evidence]] = {}
    regime = None
    regime_at = None
    selected: tuple[OpportunitySummary, Evidence, RiskDecision | None] | None = None
    for row in sorted(records, key=lambda row: row.evaluation_identity):
        evidence = Evidence.model_validate(row.details)
        decision = evidence.decision
        state, reason = decision.state, decision.reason
        if row.evaluation_identity == current:
            regime = evidence.regime
            regime_at = evidence.evaluated_at
        if (
            row.evaluation_identity != current
            or epoch_ms(now) >= epoch_ms(evidence.cutoff) + ENTRY_STEP
        ):
            state, reason = State.INVALIDATED, "window_expired"
        elif state != State.INVALIDATED and (
            not evidence.evaluated_at <= now < evidence.valid_until
            or worker is None
            or worker.connection != "connected"
            or worker.updated_at != evidence.evaluated_at
            or not worker.updated_at <= now < worker.updated_at + WORKER_STALE_AFTER
            or row.market_reason is not None
            or row.observed_at is None
            or not row.observed_at <= now < row.observed_at + PAIR_STALE_AFTER
        ):
            state, reason = State.INVALIDATED, "snapshot_stale"
        record = OpportunitySummary(
            id=str(row.id),
            symbol=row.symbol,
            strategy=decision.strategy,
            state=state,
            reason=reason,
            evaluated_at=evidence.evaluated_at,
            cutoff=evidence.cutoff,
            valid_until=evidence.valid_until,
            has_plan=decision.plan is not None,
            score=decision.score if state == State.READY else None,
        )
        risk = None
        if record.has_plan:
            pair = (
                PairEvidence.model_validate(row.risk_evidence)
                if row.risk_evidence
                else None
            )
            risk = assess_proposal(
                status,
                str(row.id),
                row.symbol,
                row.evaluation_identity,
                worker.snapshot_id if worker is not None else None,
                state,
                evidence,
                pair,
                now,
            )
            if risk.approved:
                published = published_decisions.get(
                    f"{row.symbol}:{decision.strategy}", {}
                )
                if (
                    published.get("proposal_revision") != risk.proposal_revision
                    or published.get("policy_revision") != risk.policy_revision
                ):
                    risk = risk.model_copy(
                        update={
                            "approved": False,
                            "expires_at": now,
                            "reasons": (RiskReason(code="risk_publication_pending"),),
                            "sizing": None,
                        }
                    )
            record.risk_approved = risk.approved
            record.risk_reasons = tuple(reason.code for reason in risk.reasons)
            record.risk_expires_at = risk.expires_at
            record.risk_evaluated_at = risk.evaluated_at
            record.risk_policy_revision = risk.policy_revision
            record.risk_proposal_revision = risk.proposal_revision
            record.risk_publication_id = (
                worker.snapshot_id if worker is not None else None
            )
        opportunities[row.symbol, decision.strategy] = (record, evidence)
        if row.id == opportunity_id:
            selected = record, evidence, risk

    ranked = sorted(
        (row for row, _ in opportunities.values() if row.score is not None),
        key=lambda row: rank_key(row.score, row.symbol, row.strategy),
    )
    for i, row in enumerate(ranked, start=1):
        row.rank = i
    if regime is not None and (
        regime.expires_at is None
        or now >= regime.expires_at
        or worker is None
        or worker.connection != "connected"
        or worker.updated_at != regime_at
        or not worker.updated_at <= now < worker.updated_at + WORKER_STALE_AFTER
    ):
        regime = regime.model_copy(update={"state": Regime.UNAVAILABLE})
    if opportunity_id is not None:
        if selected is None:
            return None
        summary, evidence, risk = selected
        return OpportunityDetail(
            environment=mode.environment,
            mode_revision=mode.revision,
            server_time=now,
            market_snapshot_at=market_snapshot_at,
            published_at=publication.published_at,
            regime=regime,
            opportunity=summary,
            evidence=evidence,
            risk_policy_revision=status.policy_revision,
            risk_publication_id=worker.snapshot_id if worker is not None else None,
            risk=risk,
        )
    unranked = sorted(
        (row for row, _ in opportunities.values() if row.rank is None),
        key=lambda row: (row.symbol, row.strategy),
    )
    return OpportunitySnapshot(
        environment=mode.environment,
        mode_revision=mode.revision,
        server_time=now,
        market_snapshot_at=market_snapshot_at,
        published_at=publication.published_at,
        regime=regime,
        risk_policy_revision=status.policy_revision,
        risk_publication_id=worker.snapshot_id if worker is not None else None,
        opportunities=ranked + unranked,
    )
