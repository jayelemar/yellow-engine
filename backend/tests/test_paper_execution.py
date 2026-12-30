from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest
from app.paper_replay import EntryRecording, Event, Recording, compare
from app.services.paper_execution import (
    BidObservation,
    BookSnapshot,
    ExitContext,
    PaperPosition,
    Wallet,
    evaluate_exit,
    match_buy,
    match_sell,
)
from app.services.risk_engine import MarketRisk, Policy, Proposal, Regime, Sizing
from app.services.risk_filters import Lot, Notional, Reference, SpotRules

NOW = datetime(2026, 12, 30, 1, tzinfo=UTC)
BASE = D("0.01")


def rules(at=NOW):
    return SpotRules(
        symbol="BTCUSDT",
        observed_at=at,
        trading=True,
        order_types=("LIMIT", "MARKET"),
        base_precision=2,
        quote_precision=2,
        price=Lot(minimum=BASE, maximum=D(100000), step=BASE),
        quantity=Lot(minimum=BASE, maximum=D(100), step=BASE),
        market_quantity=Lot(minimum=BASE, maximum=D(100), step=BASE),
        notionals=(Notional(minimum=D(5), market_minimum=True, minutes=0),),
        reference=Reference(checked_at=at, last_price=D(100), last_at=at),
    )


def book(bid, *, at=NOW, quantity=D(100), sequence=1, depth=D(9000)):
    return BookSnapshot(
        sequence=sequence,
        observed_at=at,
        bids=((D(bid), quantity),),
        asks=((D(bid) + BASE, quantity),),
        bid_depth=depth,
        ask_depth=depth,
        spread_bps=D(2),
    )


def sizing():
    return Sizing(
        quantity=D(10),
        entry_limit=D("100.06"),
        stop=D(95),
        target=D(110),
        buy_fill=D("100.06"),
        target_fill=D("109.94"),
        stop_fill=D("94.94"),
        buy_cost=D("1001.6006"),
        entry_fee=D("1.0006"),
        target_fee=D("1.0994"),
        stop_fee=D(".9494"),
        spread_bps=D(2),
        slippage_bps=D(5),
        gross_target=D(100),
        net_target=D(97),
        stop_loss=D(53),
        reward_risk=D("1.83"),
    )


def opening_position():
    buy = match_buy(sizing(), book("99.99"), rules(), D(10), D(5), NOW)
    return PaperPosition.opened(NOW, "BTCUSDT", "breakout", D(97), sizing(), buy)


def exit_at(position, quote, context=None, *, extensions=True):
    return evaluate_exit(
        position,
        quote,
        rules(quote.observed_at),
        context or ExitContext(),
        quote.observed_at,
        fee_bps=D(10),
        slippage_bps=D(5),
        min_depth=D(5000),
        max_spread=D(10),
        extensions=extensions,
    )


def test_partial_buy_cancels_remainder_and_accounts_for_fee_once():
    buy = match_buy(sizing(), book("99.99", quantity=D(6)), rules(), D(10), D(5), NOW)
    assert buy.quantity == 6
    assert buy.requested == 10
    assert buy.state == "canceled"
    assert buy.gross == D("600.30")
    assert buy.fees == D(".6003")
    wallet = Wallet.open(D(1200)).buy(buy)
    assert wallet.free == D("599.0997") and wallet.reserved == 0
    assert wallet.fund(D(1300)).free == wallet.free + 100


def test_gap_partial_exit_uses_fresh_bid_preserves_exposure_and_deduplicates_book():
    position = opening_position()
    quote = book(90, at=NOW + timedelta(seconds=1), quantity=D(4))
    action = exit_at(position, quote)
    assert action.reason == "paper_stop_loss"
    execution = action.execution
    assert execution is not None
    assert execution.state == "canceled" and execution.quantity == 4
    assert execution.fills[0].price == D("89.95")
    position, gross, net = action.position.sell(execution)
    assert position.quantity == 6
    assert gross < 0 and net < gross
    assert exit_at(position, quote).reason == "paper_waiting_for_book"
    recovered = book(93, at=NOW + timedelta(seconds=2), sequence=2)
    assert exit_at(position, recovered).execution.quantity == 6


def test_defensive_close_persists_during_gap_and_executes_above_original_stop():
    position = opening_position()
    later = NOW + timedelta(minutes=15)
    context = ExitContext(candle_closed_at=later, candle_close=D("96.99"))
    result = evaluate_exit(
        position,
        None,
        None,
        context,
        later,
        fee_bps=D(10),
        slippage_bps=D(5),
        min_depth=D(5000),
        max_spread=D(10),
        extensions=True,
    )
    assert result.execution is None
    assert result.position.exit_pending == "paper_defensive_exit"
    next_book = book(103, at=later + timedelta(minutes=15))
    result = exit_at(result.position, next_book)
    assert result.reason == "paper_defensive_exit"
    assert result.execution.quantity == position.quantity


def test_fresh_deterioration_respects_notional_and_labels_residual():
    position = opening_position().model_copy(update={"quantity": D(".03")})
    action = exit_at(position, book(100, depth=D(1)))
    assert action.reason == "paper_emergency_exit_unavailable"
    assert action.failure == "exchange_min_notional"
    assert action.position.dust == "exchange_min_notional"
    assert action.execution is None


def test_only_fresh_qualified_extension_tightens_the_stop():
    position = opening_position()
    at = NOW + timedelta(seconds=5)
    quote = book(110, at=at)
    qualified = ExitContext(
        candle_closed_at=NOW,
        candle_close=D(109),
        bullish_trend=True,
        buying_pressure=True,
        market_normal=True,
    )
    action = exit_at(position, quote, qualified)
    assert action.reason == "paper_target_extended"
    assert position.stop < action.position.stop < D(110) < action.position.target
    assert action.position.extended
    later = book(116, at=at + timedelta(seconds=1), sequence=2)
    assert exit_at(action.position, later, qualified).reason == "paper_take_profit"
    ordinary = exit_at(position, quote, qualified, extensions=False)
    assert ordinary.execution.quantity == position.quantity
    uncertain = exit_at(
        position, quote, qualified.model_copy(update={"buying_pressure": None})
    )
    assert uncertain.reason == "paper_take_profit"
    assert uncertain.missing == ("buying_pressure",)


def test_buffered_stop_crossing_cannot_be_lost_when_bid_recovers():
    position = opening_position()
    at = NOW + timedelta(seconds=4)
    first = book(94, at=at - timedelta(seconds=1), sequence=2, quantity=D(2))
    result = exit_at(
        position,
        book(99, at=at, sequence=3),
        ExitContext(
            bids=(
                BidObservation(sequence=2, at=first.observed_at, bid=D(94), book=first),
            )
        ),
    )
    assert result.reason == "paper_stop_loss"
    assert result.position.trigger_bid.bid == D(94)
    assert result.book == first
    assert result.execution.quantity == D(2)
    assert result.execution.fills[0].price == D("93.95")


def test_market_order_step_does_not_round_each_fill_to_a_whole_unit():
    spot = rules().model_copy(
        update={"market_quantity": Lot(minimum=D(1), maximum=D(100), step=D(1))}
    )
    quote = book(100).model_copy(update={"bids": ((D(100), D(".6")), (D(99), D(".6")))})
    sale = match_sell(D(1), quote, spot, D(10), D(5))
    assert [fill.quantity for fill in sale.fills] == [D(".6"), D(".4")]


def test_slipped_sell_checks_minimum_price_before_recording_a_fill():
    spot = rules().model_copy(
        update={"price": Lot(minimum=D(1), maximum=D(100000), step=BASE)}
    )
    sale = match_sell(D(10), book(1), spot, D(10), D(5))
    assert sale.fills == ()
    assert sale.reason == "exchange_price_filter"


def test_protective_sell_can_use_a_confirmed_bid_with_no_asks():
    quote = book(94).model_copy(
        update={"asks": (), "ask_depth": D(0), "spread_bps": None}
    )
    action = exit_at(opening_position(), quote)
    assert action.reason == "paper_stop_loss"
    assert action.execution.quantity == D(10)


def test_buffered_extension_leaves_later_frames_for_replacement_stop():
    context = ExitContext(
        candle_closed_at=NOW,
        bullish_trend=True,
        buying_pressure=True,
        market_normal=True,
        bids=tuple(
            BidObservation(
                sequence=number, at=frame.observed_at, bid=frame.bid, book=frame
            )
            for number, value in enumerate((110, 94, 111), start=1)
            for frame in (
                book(value, at=NOW + timedelta(seconds=number), sequence=number),
            )
        ),
    )
    latest = context.bids[-1].book
    extended = exit_at(opening_position(), latest, context)
    assert extended.reason == "paper_target_extended"
    assert extended.position.checked_bid_sequence == 1
    stopped = exit_at(extended.position, latest, context)
    assert stopped.reason == "paper_stop_loss" and stopped.book.sequence == 2
    assert stopped.execution.fills[0].price == D("93.95")


@pytest.mark.parametrize("missing_book", [False, True])
def test_buffered_target_stays_pending_until_execution_evidence_recovers(missing_book):
    crossing = book(110, at=NOW + timedelta(seconds=1), sequence=2)
    context = ExitContext(
        bids=(
            BidObservation(
                sequence=2, at=crossing.observed_at, bid=D(110), book=crossing
            ),
        )
    )
    pending = evaluate_exit(
        opening_position(),
        None if missing_book else crossing,
        rules() if missing_book else None,
        context,
        crossing.observed_at,
        fee_bps=D(10),
        slippage_bps=D(5),
        min_depth=D(5000),
        max_spread=D(10),
        extensions=True,
    )
    assert pending.execution is None
    assert pending.position.exit_pending == "paper_take_profit"
    recovery = book(108, at=NOW + timedelta(seconds=2), sequence=3)
    result = exit_at(pending.position, recovery, context)
    assert result.reason == "paper_take_profit"
    assert result.book == recovery
    assert result.execution.quantity == D(10)


@pytest.mark.parametrize(
    ("first_bid", "reason"), [(98, "paper_defensive_exit"), (94, "paper_stop_loss")]
)
def test_setup_failure_precedes_later_buffered_target(first_bid, reason):
    close = NOW + timedelta(minutes=15)
    first = book(first_bid, at=close, sequence=2)
    later = book(110, at=close + timedelta(seconds=1), sequence=3)
    context = ExitContext(
        candle_closed_at=close,
        setup_failure_at=close,
        checked_candle_at=close,
        candle_history_checked=True,
        bullish_trend=True,
        buying_pressure=True,
        market_normal=True,
        bids=tuple(
            BidObservation(sequence=f.sequence, at=f.observed_at, bid=f.bid, book=f)
            for f in (first, later)
        ),
    )
    action = exit_at(opening_position(), later, context)
    assert action.reason == reason
    assert action.book == first
    assert action.execution.quantity == D(10)


def test_earlier_target_extension_keeps_later_setup_failure_unchecked():
    close = NOW + timedelta(minutes=15)
    first = book(110, at=close - timedelta(seconds=1), sequence=2)
    later = book(109, at=close + timedelta(seconds=1), sequence=3)
    context = ExitContext(
        candle_closed_at=close,
        setup_failure_at=close,
        checked_candle_at=close,
        candle_history_checked=True,
        bullish_trend=True,
        buying_pressure=True,
        market_normal=True,
        bids=tuple(
            BidObservation(sequence=f.sequence, at=f.observed_at, bid=f.bid, book=f)
            for f in (first, later)
        ),
    )
    action = exit_at(opening_position(), later, context)
    assert action.reason == "paper_target_extended"
    assert action.position.checked_candle_at is None
    exited = exit_at(action.position, later, context)
    assert exited.reason == "paper_defensive_exit"
    assert exited.book == later


def test_replacement_stop_models_the_current_price_floor_after_slippage():
    position = opening_position().model_copy(
        update={
            "average_entry": D(".98"),
            "gross_basis": D("9.8"),
            "basis": D("9.8098"),
            "original_stop": D(".90"),
            "stop": D(".90"),
            "original_target": D("1.20"),
            "target": D("1.20"),
        }
    )
    spot = rules().model_copy(
        update={"price": Lot(minimum=D("1.00"), maximum=D(100000), step=BASE)}
    )
    options = dict(
        fee_bps=D(10),
        slippage_bps=D(5),
        min_depth=D(5000),
        max_spread=D(10),
        extensions=True,
    )
    raised = evaluate_exit(position, book("1.10"), spot, ExitContext(), NOW, **options)
    assert raised.reason == "paper_stop_tightened"
    assert raised.position.stop == D("1.01")
    hit = evaluate_exit(
        raised.position, book(raised.position.stop), spot, ExitContext(), NOW, **options
    )
    assert hit.execution.fills[0].price == D("1.00")


def test_emergency_filter_failure_retains_its_alert_kind():
    quote = book(100, depth=D(1))
    action = evaluate_exit(
        opening_position(),
        quote,
        rules().model_copy(update={"reference": None}),
        ExitContext(),
        NOW,
        fee_bps=D(10),
        slippage_bps=D(5),
        min_depth=D(5000),
        max_spread=D(10),
        extensions=True,
    )
    assert action.reason == "paper_emergency_exit_unavailable"
    assert action.failure == "exchange_reference_unavailable"
    assert action.execution is None


def test_tightened_stop_verifies_rounded_proceeds_and_unsellable_target_falls_back():
    position = opening_position()
    raised = exit_at(position, book(106, at=NOW + timedelta(seconds=1)))
    assert raised.reason == "paper_stop_tightened"
    hit = exit_at(
        raised.position,
        book(raised.position.stop, at=NOW + timedelta(seconds=2), sequence=2),
    )
    assert hit.execution.gross - hit.execution.fees >= position.basis
    unsellable = position.model_copy(update={"quantity": D(".03"), "basis": D("3.01")})
    qualified = ExitContext(
        candle_closed_at=NOW,
        bullish_trend=True,
        buying_pressure=True,
        market_normal=True,
    )
    fallback = exit_at(unsellable, book(110, at=NOW + timedelta(seconds=3)), qualified)
    assert fallback.reason == "paper_residual"
    assert not fallback.position.extended


def replay_fixture():
    at = NOW + timedelta(seconds=5)
    return Recording(
        source="synthetic extension fixture",
        opening_usdt=D(1200),
        policy=Policy(),
        initial_position=opening_position(),
        events=(
            Event(
                at=NOW + timedelta(seconds=1), symbol="BTCUSDT", observed_price=D(108)
            ),
            Event(
                at=at,
                symbol="BTCUSDT",
                book=book(110, at=at),
                rules=rules(at),
                market=MarketRisk(
                    state=Regime.NORMAL,
                    complete=True,
                    observed_at=at,
                    expires_at=at + timedelta(seconds=10),
                ),
                context=ExitContext(
                    candle_closed_at=NOW,
                    bullish_trend=True,
                    buying_pressure=True,
                    market_normal=True,
                ),
            ),
            Event(
                at=at + timedelta(seconds=2),
                symbol="BTCUSDT",
                book=book(113, at=at + timedelta(seconds=2), sequence=2),
                rules=rules(at),
            ),
            Event(
                at=at + timedelta(seconds=3),
                symbol="BTCUSDT",
                book=book(104, at=at + timedelta(seconds=3), sequence=3),
                rules=rules(at),
            ),
        ),
    )


def test_replay_comparison_is_deterministic_and_records_post_target_giveback():
    recording = replay_fixture()
    result = compare(recording)
    assert result == compare(Recording.model_validate_json(recording.model_dump_json()))
    original, extended = result["scenario_comparison"]
    assert original["targets_evaluated"] == extended["targets_evaluated"] == 1
    assert original["extensions_taken"] == 0 and extended["extensions_taken"] == 1
    assert original["net_realized_usdt"] > extended["net_realized_usdt"]
    assert extended["post_target_giveback_usdt"] > 0
    assert original["unevaluable_events"] == extended["unevaluable_events"] == 1


def test_immediate_depth_sweep_is_not_post_target_giveback():
    fixture = replay_fixture()
    target = fixture.events[1]
    quote = target.book.model_copy(update={"bids": ((D(110), D(1)), (D(109), D(100)))})
    row = compare(
        fixture.model_copy(
            update={
                "events": (target.model_copy(update={"book": quote}),),
            }
        )
    )["scenario_comparison"][0]
    assert row["net_realized_usdt"] > D(0)
    assert row["post_target_giveback_usdt"] == D(0)


def test_duplicate_replay_frame_cannot_reuse_depth_after_a_partial_exit():
    fixture = replay_fixture()
    first = fixture.events[1]
    partial = first.model_copy(update={"book": book(110, at=first.at, quantity=D(6))})
    repeated = partial.model_copy(update={"at": first.at + timedelta(seconds=1)})
    later = first.at + timedelta(seconds=2)
    last = Event(
        at=later,
        symbol="BTCUSDT",
        book=book(104, at=later, sequence=2),
        rules=rules(later),
    )
    expected = compare(fixture.model_copy(update={"events": (partial, last)}))[
        "scenario_comparison"
    ][0]
    repeated_case = compare(
        fixture.model_copy(update={"events": (partial, repeated, last)})
    )["scenario_comparison"][0]
    assert repeated_case["net_realized_usdt"] == expected["net_realized_usdt"]
    assert (
        repeated_case["post_target_giveback_usdt"]
        == expected["post_target_giveback_usdt"]
        == D(0)
    )


def test_replay_missing_market_falls_back_and_later_book_exits_residual():
    fixture = replay_fixture()
    initial = fixture.initial_position
    assert initial is not None
    quote = fixture.events[1].model_copy(update={"market": None})
    absent = compare(fixture.model_copy(update={"events": (quote,)}))
    assert absent["scenario_comparison"][1]["extensions_taken"] == 0
    assert "market" in absent["scenario_comparison"][1]["events"][0]["checks"]

    later = quote.at + timedelta(seconds=4)
    inventory = initial.model_copy(
        update={
            "quantity": D(".03"),
            "basis": D("3.01"),
            "gross_basis": D(3),
            "stop": D(105),
        }
    )
    residual = compare(
        fixture.model_copy(
            update={
                "initial_position": inventory,
                "events": (
                    Event(
                        at=quote.at,
                        symbol="BTCUSDT",
                        book=book(100, at=quote.at),
                        rules=rules(quote.at),
                    ),
                    Event(
                        at=later,
                        symbol="BTCUSDT",
                        book=book(200, at=later, sequence=2),
                        rules=rules(later).model_copy(
                            update={
                                "reference": Reference(
                                    checked_at=later, last_price=D(200), last_at=later
                                )
                            }
                        ),
                    ),
                ),
            }
        )
    )
    assert residual["scenario_comparison"][1]["residuals"] == []
    assert [
        event["action"] for event in residual["scenario_comparison"][1]["events"]
    ] == ["paper_residual", "paper_residual_exit"]


def test_replay_reassesses_same_symbol_dust_behind_an_active_hold():
    fixture = replay_fixture()
    holding = opening_position()
    at = NOW + timedelta(seconds=1)
    dust = tuple(
        holding.model_copy(
            update={
                "quantity": D(quantity),
                "basis": D(basis),
                "gross_basis": D(basis),
                "dust": "exchange_min_notional",
            }
        )
        for quantity, basis in ((".03", "3"), (".03", "3"))
    )
    quote = Event(at=at, symbol=holding.symbol, book=book(102, at=at), rules=rules(at))
    result = compare(
        fixture.model_copy(
            update={
                "initial_position": holding,
                "initial_residuals": dust,
                "events": (quote,),
            }
        )
    )["scenario_comparison"][1]
    assert D(result["open_exposure"]["quantity"]) == holding.quantity
    assert result["residuals"] == []
    assert result["events"][-1]["action"] == "paper_residual_exit"


def test_replay_matches_symbol_liquidity_and_counts_missing_exit_reference():
    at = NOW + timedelta(seconds=1)
    healthy = Event(
        at=at,
        symbol="BTCUSDT",
        book=book("99.99", at=at),
        rules=rules(at),
        market=MarketRisk(
            state=Regime.NORMAL,
            complete=True,
            observed_at=at,
            expires_at=at + timedelta(seconds=10),
        ),
        entry=EntryRecording(
            signal_key="paper-entry",
            strategy="breakout",
            setup=D(97),
            proposal=Proposal(
                identifier="1",
                symbol="BTCUSDT",
                revision="1",
                ready=True,
                expires_at=at + timedelta(seconds=10),
                stop=D(95),
                target=D(110),
            ),
        ),
    )
    data = Recording(
        source="synthetic liquidity fixture",
        opening_usdt=D(1200),
        policy=Policy(daily_cap=D(20), weekly_cap=D(40), max_drawdown=D(".25")),
        events=(healthy,),
    )
    assert compare(data)["scenario_comparison"][0]["events"][0]["action"] == "paper_buy"
    thin = healthy.model_copy(update={"book": book("99.99", at=at, depth=D(100))})
    gated = compare(data.model_copy(update={"events": (thin,)}))["scenario_comparison"][
        0
    ]
    assert gated["open_exposure"] is None
    assert gated["events"][0]["action"] == "paper_entry_liquidity_blocked"

    original = replay_fixture()
    target = original.events[1].model_copy(
        update={"rules": rules(at).model_copy(update={"reference": None})}
    )
    result = compare(original.model_copy(update={"events": (target,)}))[
        "scenario_comparison"
    ][0]
    assert result["unevaluable_events"] == 1
    assert result["events"][0]["action"] == "exchange_reference_unavailable"
