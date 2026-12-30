"""Read-only comparison of Paper exits and entries over a recorded market window."""

import argparse
import asyncio
import json
from datetime import UTC, datetime
from decimal import Decimal, localcontext
from pathlib import Path

from app.core.market_constants import MARKET_SETTINGS
from app.services.market_rules import sufficient_liquidity
from app.services.paper_account import equity_mark
from app.services.paper_execution import (
    BookSnapshot,
    Execution,
    ExitContext,
    PaperPosition,
    Wallet,
    allocate_execution,
    combined_residual,
    evaluate_exit,
    match_buy,
    match_sell,
    sell_size,
)
from app.services.risk_engine import (
    RISK_CONTEXT,
    ZERO,
    Account,
    MarketRisk,
    Policy,
    PositiveAmount,
    Proposal,
    Protection,
    Regime,
    RiskModel,
    assess_protection,
    evaluate_entry,
    loss_windows,
    next_loss_boundary,
)
from app.services.risk_filters import SpotRules
from app.services.trading import Environment
from pydantic import AwareDatetime, Field, model_validator

MISSING_EXECUTION_EVIDENCE = frozenset(
    {
        "paper_exit_quote_unavailable",
        "exchange_rules_unavailable",
        "paper_emergency_exit_unavailable",
        "exchange_reference_unavailable",
        "exchange_market_lot_unavailable",
        "market_evidence_unavailable",
    }
)


class EntryRecording(RiskModel):
    signal_key: str
    strategy: str
    setup: PositiveAmount
    proposal: Proposal


class Event(RiskModel):
    at: AwareDatetime
    symbol: str
    book: BookSnapshot | None = None
    rules: SpotRules | None = None
    market: MarketRisk | None = None
    context: ExitContext = Field(default_factory=ExitContext)
    observed_price: PositiveAmount | None = None
    entry: EntryRecording | None = None


class Recording(RiskModel):
    source: str
    opening_usdt: PositiveAmount
    policy: Policy
    initial_position: PaperPosition | None = None
    initial_residuals: tuple[PaperPosition, ...] = ()
    events: tuple[Event, ...] = Field(max_length=100_000)

    @model_validator(mode="after")
    def validate_timeline(self) -> "Recording":
        previous = None
        for event in self.events:
            if previous is not None and event.at < previous:
                raise ValueError("Replay events must be chronological")
            if event.rules and event.rules.symbol != event.symbol:
                raise ValueError("Replay filters belong to another symbol")
            if event.entry and event.entry.proposal.symbol != event.symbol:
                raise ValueError("Replay proposal belongs to another symbol")
            previous = event.at
        holdings = [*self.initial_residuals]
        if self.initial_position:
            holdings.append(self.initial_position)
        if sum((item.basis for item in holdings), ZERO) > self.opening_usdt:
            raise ValueError("Replay holdings exceed starting capital")
        if self.events and any(item.opened_at > self.events[0].at for item in holdings):
            raise ValueError("Replay holdings open after the recording begins")
        if any(not item.dust or item.quantity <= 0 for item in self.initial_residuals):
            raise ValueError("Replay residuals require a positive quantity and reason")
        return self


def run_replay(recording: Recording, extensions: bool) -> dict:
    policy = recording.policy.model_copy(
        update={"opening_usdt": recording.opening_usdt}
    )
    wallet = Wallet.open(recording.opening_usdt)
    position = recording.initial_position
    dust = list(recording.initial_residuals)
    initial = [*dust, position] if position else dust
    if initial:
        wallet = wallet.model_copy(
            update={
                "free": wallet.free - sum(item.basis for item in initial),
                "fees": sum(item.basis - item.gross_basis for item in initial),
            }
        )
    protection = Protection()
    used: set[str] = set()
    executed_books: set[tuple[str, int]] = set()
    realized: list[tuple[datetime, Decimal]] = []
    events: list[dict] = []
    evaluated = extended = unevaluable = 0
    target_books: dict[int, tuple[BookSnapshot, SpotRules, Decimal, Decimal]] = {}
    sold_since_entry = ZERO
    giveback = ZERO
    with localcontext(RISK_CONTEXT):
        for event in recording.events:
            at = event.at
            market = event.market or MarketRisk(observed_at=at, expires_at=at)
            matching: list[tuple[tuple[int, ...], PaperPosition]] = []
            if position is not None and event.symbol == position.symbol:
                matching.append(((), position))
            matching_dust = [
                (index, item)
                for index, item in enumerate(dust)
                if item.symbol == event.symbol
            ]
            if matching_dust:
                matching.append(
                    (
                        tuple(index for index, _ in matching_dust),
                        combined_residual([item for _, item in matching_dust]),
                    )
                )
            updated_dust: dict[int, PaperPosition | None] = {}
            for residuals, held in matching:
                active = not residuals
                first_target = (
                    active and not held.extended and held.exit_pending is None
                )
                mark = event.book.bid if event.book and event.book.fresh(at) else None
                action = evaluate_exit(
                    held,
                    event.book,
                    event.rules,
                    event.context.model_copy(
                        update={
                            "market_normal": market.complete
                            and market.current(at)
                            and market.state == Regime.NORMAL
                        }
                    ),
                    at,
                    fee_bps=policy.fee_bps,
                    slippage_bps=policy.slippage_bps,
                    min_depth=MARKET_SETTINGS.min_depth,
                    max_spread=MARKET_SETTINGS.max_spread_bps,
                    extensions=extensions,
                )
                selected_book = action.book or event.book
                book_key = (
                    (event.symbol, selected_book.sequence) if selected_book else None
                )
                if action.execution and book_key and book_key in executed_books:
                    action = action.model_copy(
                        update={
                            "reason": "paper_waiting_for_book",
                            "execution": None,
                            "position": action.position.model_copy(
                                update={"exit_book_sequence": held.exit_book_sequence}
                            ),
                        }
                    )
                if action.execution is not None and book_key:
                    executed_books.add(book_key)
                updated = action.position
                if first_target and action.reason in (
                    "paper_target_extended",
                    "paper_take_profit",
                ):
                    evaluated += 1
                if action.reason == "paper_target_extended":
                    extended += 1
                if (
                    action.reason in MISSING_EXECUTION_EVIDENCE
                    or action.failure in MISSING_EXECUTION_EVIDENCE
                ):
                    unevaluable += 1
                if action.reason not in ("paper_hold", "paper_waiting_for_book"):
                    events.append(
                        {"at": at, "action": action.reason, "checks": action.missing}
                    )
                if (
                    active
                    and selected_book is not None
                    and selected_book.fresh(at)
                    and selected_book.bid is not None
                    and event.rules is not None
                    and (selected_book.bid >= held.original_target or target_books)
                ):
                    available, _ = sell_size(held, selected_book.bid, event.rules, at)
                    if available is not None:
                        target_books.setdefault(
                            selected_book.sequence,
                            (selected_book, event.rules, sold_since_entry, available),
                        )
                if residuals:
                    states = [dust[index] for index in residuals]
                    execution = action.execution
                    parts = (
                        allocate_execution(
                            execution, [state.quantity for state in states]
                        )
                        if execution
                        else [[] for _ in states]
                    )
                    for index, state, fills in zip(
                        residuals, states, parts, strict=True
                    ):
                        if fills:
                            part = Execution(
                                requested=state.quantity,
                                fills=tuple(fill for _, fill in fills),
                            )
                            state, gross, net = state.sell(part)
                            wallet = wallet.sell(part, gross, net)
                            realized.append((at, net))
                        if updated.mark_at is not None and (
                            state.mark_at is None or updated.mark_at >= state.mark_at
                        ):
                            state = state.model_copy(
                                update={
                                    "mark": updated.mark,
                                    "mark_at": updated.mark_at,
                                }
                            )
                        updated_dust[index] = state if state.quantity else None
                    continue
                if action.execution and action.execution.fills:
                    updated, gross, net = updated.sell(action.execution)
                    wallet = wallet.sell(action.execution, gross, net)
                    realized.append((at, net))
                    if target_books and selected_book is not None:
                        cash = action.execution.gross - action.execution.fees
                        peak = cash
                        for (
                            observed,
                            rules,
                            already_sold,
                            available,
                        ) in target_books.values():
                            offset = sold_since_entry - already_sold
                            quantity = offset + action.execution.quantity
                            if (
                                observed.observed_at > selected_book.observed_at
                                or quantity > available
                            ):
                                continue
                            sweep = match_sell(
                                quantity,
                                observed,
                                rules,
                                policy.fee_bps,
                                policy.slippage_bps,
                            )
                            if sweep.quantity == quantity:
                                earlier = match_sell(
                                    offset,
                                    observed,
                                    rules,
                                    policy.fee_bps,
                                    policy.slippage_bps,
                                )
                                peak = max(
                                    peak,
                                    (sweep.gross - sweep.fees)
                                    - (earlier.gross - earlier.fees),
                                )
                        giveback += peak - cash
                    sold_since_entry += action.execution.quantity
                    if updated.quantity and event.rules and mark is not None:
                        _, failure = sell_size(updated, mark, event.rules, at)
                        if failure in ("exchange_lot_size", "exchange_min_notional"):
                            updated = updated.model_copy(update={"dust": failure})
                if active:
                    position = (
                        updated if updated.quantity and updated.dust is None else None
                    )
                    if updated.quantity and updated.dust:
                        dust.append(updated)
                    if position is None:
                        target_books.clear()
                        sold_since_entry = ZERO
            if updated_dust:
                dust = [
                    updated
                    for index, item in enumerate(dust)
                    if (updated := updated_dust.get(index, item)) is not None
                ]
            if matching:
                inventory = [*dust, position] if position else dust
                equity, verified = equity_mark(wallet, inventory, at, policy)
                if verified:
                    wallet = wallet.model_copy(
                        update={"high_water": max(equity, wallet.high_water)}
                    )
            if (
                position is not None
                or event.entry is None
                or event.entry.signal_key in used
            ):
                continue
            day, week = loss_windows(at)
            equity, reconciled = equity_mark(wallet, dust, at, policy)
            wallet = wallet.model_copy(
                update={"high_water": max(equity, wallet.high_water)}
            )
            account = Account(
                environment=Environment.PAPER,
                source="paper_replay",
                revision="replay",
                observed_at=at,
                expires_at=next_loss_boundary(at),
                reconciled=reconciled,
                free_usdt=wallet.free,
                net_deposits=wallet.funded,
                realized_gains=wallet.gains,
                realized_losses=wallet.losses,
                reinvested_profit=wallet.gains * policy.reinvestment,
                withdrawable_profit=wallet.gains * (1 - policy.reinvestment),
                equity=equity,
                adjusted_equity=equity,
                high_water_equity=wallet.high_water,
                day=day,
                week=week,
                daily_net=sum(
                    (net for moment, net in realized if loss_windows(moment)[0] == day),
                    ZERO,
                ),
                weekly_net=sum(
                    (
                        net
                        for moment, net in realized
                        if loss_windows(moment)[1] == week
                    ),
                    ZERO,
                ),
                open_positions=0,
                unresolved_entries=0,
                entry_fee_bps=policy.fee_bps,
                exit_fee_bps=policy.fee_bps,
                open_symbol_orders=0,
                open_exchange_orders=0,
                symbol_exposure=sum(
                    (row.quantity for row in dust if row.symbol == event.symbol), ZERO
                ),
            )
            protection = assess_protection(
                at, policy, account, protection, Environment.PAPER, clear_elapsed=True
            )
            proposal = event.entry.proposal
            if (
                event.book is None
                or not event.book.fresh(at)
                or not event.book.asks
                or event.book.bid is None
            ):
                unevaluable += 1
                events.append({"at": at, "action": "paper_entry_quote_unavailable"})
                continue
            spread, bid_depth, ask_depth = (
                event.book.spread_bps,
                event.book.bid_depth,
                event.book.ask_depth,
            )
            if None in (spread, bid_depth, ask_depth):
                unevaluable += 1
                events.append(
                    {"at": at, "action": "paper_entry_liquidity_evidence_unavailable"}
                )
                continue
            if not sufficient_liquidity(spread, bid_depth, ask_depth, MARKET_SETTINGS):
                events.append({"at": at, "action": "paper_entry_liquidity_blocked"})
                continue
            proposal = proposal.model_copy(
                update={
                    "quote_at": event.book.observed_at,
                    "bid": event.book.bid,
                    "ask": event.book.asks[0][0],
                }
            )
            decision = evaluate_entry(
                at,
                Environment.PAPER,
                policy,
                1,
                account,
                market,
                protection,
                proposal,
                event.rules,
            )
            if not decision.approved or decision.sizing is None:
                checks = tuple(reason.code for reason in decision.reasons)
                if MISSING_EXECUTION_EVIDENCE.intersection(checks):
                    unevaluable += 1
                events.append(
                    {
                        "at": at,
                        "action": "paper_risk_denied",
                        "checks": checks,
                    }
                )
                continue
            used.add(event.entry.signal_key)
            execution = match_buy(
                decision.sizing,
                event.book,
                event.rules,
                policy.fee_bps,
                policy.slippage_bps,
                at,
            )
            if execution.gross + execution.fees > min(
                wallet.free, decision.sizing.buy_cost
            ):
                events.append({"at": at, "action": "paper_cost_exceeds_risk_limit"})
                continue
            if execution.fills:
                wallet = wallet.buy(execution)
                position = PaperPosition.opened(
                    at,
                    event.symbol,
                    event.entry.strategy,
                    event.entry.setup,
                    decision.sizing,
                    execution,
                )
            events.append(
                {
                    "at": at,
                    "action": "paper_buy",
                    "state": execution.state,
                    "quantity": execution.quantity,
                }
            )
        return {
            "extensions": extensions,
            "targets_evaluated": evaluated,
            "extensions_taken": extended,
            "net_realized_usdt": wallet.gains - wallet.losses,
            "fees_usdt": wallet.fees,
            "post_target_giveback_usdt": giveback,
            "free_usdt": wallet.free,
            "unevaluable_events": unevaluable,
            "open_exposure": position.model_dump(mode="json") if position else None,
            "residuals": [item.model_dump(mode="json") for item in dust],
            "events": events,
        }


def compare(recording: Recording) -> dict:
    return {
        "source": recording.source,
        "events": len(recording.events),
        "book_observations": sum(event.book is not None for event in recording.events),
        "sampled_prices_without_book": sum(
            event.observed_price is not None and event.book is None
            for event in recording.events
        ),
        "scenario_comparison": [
            run_replay(recording, enabled) for enabled in (False, True)
        ],
    }


async def public_observations(
    symbol: str, start: datetime, end: datetime
) -> list[Event]:
    from app.db.database import engine
    from app.models.schema import market_instruments, market_observations
    from sqlalchemy import select, text

    async with engine.connect() as db, db.begin():
        await db.execute(text("SET TRANSACTION READ ONLY"))
        observations = await db.execute(
            select(
                market_observations.c.observed_minute,
                market_observations.c.ticker_price,
            )
            .join(
                market_instruments,
                market_instruments.c.id == market_observations.c.instrument_id,
            )
            .where(
                market_instruments.c.symbol == symbol,
                market_observations.c.observed_minute >= start,
                market_observations.c.observed_minute < end,
            )
            .order_by(market_observations.c.observed_minute)
            .limit(100_000)
        )
        return [
            Event(
                at=row.observed_minute, symbol=symbol, observed_price=row.ticker_price
            )
            for row in observations
        ]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("recording", type=Path)
    parser.add_argument(
        "--stored-observations", nargs=3, metavar=("SYMBOL", "START", "END")
    )
    args = parser.parse_args()
    if args.recording.stat().st_size > 64 * 1024 * 1024:
        parser.error("Recording exceeds the 64 MiB input limit.")
    recording = Recording.model_validate_json(args.recording.read_bytes())
    if args.stored_observations:
        symbol, start_text, end_text = args.stored_observations
        start, end = (
            datetime.fromisoformat(start_text),
            datetime.fromisoformat(end_text),
        )
        if (
            not start.tzinfo
            or not end.tzinfo
            or start >= end
            or end > datetime.now(UTC)
        ):
            parser.error("Use an ordered historical range with explicit time zones.")
        history = asyncio.run(public_observations(symbol, start, end))
        recording = Recording.model_validate(
            recording.model_dump()
            | {
                "events": sorted(
                    (*recording.events, *history), key=lambda event: event.at
                )
            }
        )
    print(json.dumps(compare(recording), indent=2, default=str))


if __name__ == "__main__":
    main()
