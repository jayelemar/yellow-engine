from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from decimal import localcontext

import pytest
from app.services.risk_engine import (
    Account,
    FxQuote,
    MarketRisk,
    Policy,
    Proposal,
    Protection,
    Regime,
    assess_protection,
    entry_reasons,
    evaluate_entry,
    loss_windows,
    risk_capital,
)
from app.services.risk_filters import EntryIntent, parse_spot_rules
from app.services.risk_market import MarketSample, market_assessment
from app.services.trading import Environment

NOW = datetime(2026, 12, 27, 15, 59, 50, tzinfo=UTC)
FRESH = timedelta(seconds=15)
PAPER = Environment.PAPER
POLICY = Policy(
    opening_usdt=D(1000),
    daily_cap=D(20),
    weekly_cap=D(50),
    max_drawdown=D(".1"),
)
MARKET = MarketRisk(
    state=Regime.NORMAL, complete=True, observed_at=NOW, expires_at=NOW + FRESH
)
PROPOSAL = Proposal(
    identifier="1",
    symbol="BTCUSDT",
    revision="fixture",
    expires_at=NOW + FRESH,
    ready=True,
    quote_at=NOW,
    bid=D("99.99"),
    ask=D("100.01"),
    stop=D("98.991"),
    target=D("105.009"),
    min_reward_risk=D("1.5"),
)
SYMBOL = {
    "symbol": "BTCUSDT",
    "status": "TRADING",
    "quoteAsset": "USDT",
    "isSpotTradingAllowed": True,
    "orderTypes": ["LIMIT", "MARKET"],
    "baseAssetPrecision": 3,
    "quoteAssetPrecision": 2,
    "filters": [
        {
            "filterType": "PRICE_FILTER",
            "minPrice": "0.01",
            "maxPrice": "1000",
            "tickSize": "0.01",
        },
        {
            "filterType": "LOT_SIZE",
            "minQty": "0.01",
            "maxQty": "100",
            "stepSize": "0.002",
        },
        {
            "filterType": "MARKET_LOT_SIZE",
            "minQty": "0",
            "maxQty": "10",
            "stepSize": "0.003",
        },
        {
            "filterType": "NOTIONAL",
            "minNotional": "5",
            "maxNotional": "2000",
            "applyMinToMarket": True,
            "applyMaxToMarket": True,
            "avgPriceMins": 5,
        },
        {"filterType": "MAX_NUM_ORDERS", "maxNumOrders": 5},
    ],
}
RULES = parse_spot_rules(SYMBOL, [], NOW)


def account_at(now=NOW, **changes):
    day, week = loss_windows(now)
    return Account.model_validate(
        {
            "environment": PAPER,
            "source": "fixture",
            "revision": "one",
            "reconciled": True,
            "observed_at": now,
            "expires_at": now + FRESH,
            "free_usdt": "1000",
            "net_deposits": "1000",
            "realized_gains": "0",
            "realized_losses": "0",
            "reinvested_profit": "0",
            "withdrawable_profit": "0",
            "equity": "1000",
            "adjusted_equity": "1000",
            "high_water_equity": "1000",
            "day": day,
            "week": week,
            "daily_net": "0",
            "weekly_net": "0",
            "open_positions": 0,
            "unresolved_entries": 0,
            "entry_fee_bps": "10",
            "exit_fee_bps": "10",
            "open_symbol_orders": 0,
            "open_exchange_orders": 0,
            "symbol_exposure": "0",
            **changes,
        }
    )


def assess(**changes):
    return evaluate_entry(
        **{
            "now": NOW,
            "environment": PAPER,
            "policy": POLICY,
            "policy_revision": 1,
            "account": account_at(),
            "market": MARKET,
            "protection": Protection(),
            "proposal": PROPOSAL,
            "rules": RULES,
            **changes,
        }
    )


def codes(decision):
    return {reason.code for reason in decision.reasons}


def test_priced_candidate_replay_rounds_adversely_and_never_exceeds_budgets():
    first = assess()
    assert first.approved and first.sizing and first.capital
    assert first.model_dump_json() == assess().model_dump_json()
    size = first.sizing
    assert size.quantity == D("7.526")
    assert size.entry_limit == D("100.07")
    assert size.stop == D("99.00") and size.target == D("105.00")
    assert size.buy_cost <= first.capital.spendable
    assert size.stop_loss <= first.capital.risk_budget
    assert (
        size.stop_loss / size.quantity * (size.quantity + D(".002"))
        > first.capital.risk_budget
    )
    assert size.net_target > 0 and size.gross_target > size.net_target
    assert first.expires_at == NOW + timedelta(seconds=10)
    increased_fee = assess(policy=POLICY.model_copy(update={"fee_bps": D(20)}))
    assert increased_fee.sizing and increased_fee.sizing.quantity < size.quantity
    account_fees = account_at(
        environment=Environment.LIVE, entry_fee_bps="20", exit_fee_bps="20"
    )
    assert (
        assess(environment=Environment.LIVE, account=account_fees).sizing
        == increased_fee.sizing
    )


def test_final_tick_price_must_stay_inside_proposal_entry_range():
    result = assess(
        proposal=PROPOSAL.model_copy(
            update={"trigger_price": D(100), "max_drift": D(".01")}
        )
    )
    assert not result.approved
    reason = result.reasons[0]
    assert (reason.code, reason.value, reason.limit) == (
        "entry_price_drift",
        D(".07"),
        D(".01"),
    )


def test_eligibility_rejects_locked_funds_bad_geometry_and_stale_proposals():
    assert codes(assess(account=account_at(free_usdt="199"))) == {
        "insufficient_capital"
    }
    assert codes(assess(account=account_at(open_positions=1))) == {
        "entry_slot_unavailable"
    }
    assert codes(assess(proposal=PROPOSAL.model_copy(update={"target": D(90)}))) == {
        "invalid_trade_geometry",
    }
    assert codes(assess(proposal=PROPOSAL.model_copy(update={"ready": False}))) == {
        "proposal_not_current"
    }
    assert "proposal_not_current" in codes(assess(now=NOW + FRESH))
    assert "account_evidence_unavailable" in codes(assess(environment=Environment.LIVE))
    assert "exchange_rules_unavailable" in codes(assess(rules=None))
    assert "exchange_order_limit" in codes(
        assess(account=account_at(open_symbol_orders=5))
    )
    low_allocation = POLICY.model_copy(update={"allocation_usdt": D(3)})
    assert "exchange_min_notional" in codes(assess(policy=low_allocation))


def test_exact_exchange_grid_and_reference_dependent_market_filters():
    reference = {
        "checked_at": NOW,
        "average_price": "101",
        "average_at": NOW,
        "average_minutes": 5,
    }
    inputs = RULES.model_dump()
    rules = RULES.model_validate({**inputs, "reference": reference})
    market_order = PROPOSAL.model_copy(update={"intent": EntryIntent.MARKET_BUY})
    result = assess(rules=rules, proposal=market_order)
    assert result.sizing and result.sizing.quantity % D(".006") == 0
    assert result.sizing.entry_limit is None
    expired = RULES.model_validate(
        {
            **inputs,
            "reference": {
                **reference,
                "average_at": NOW - timedelta(seconds=30),
            },
        }
    )
    assert codes(assess(rules=expired, proposal=market_order)) == {
        "exchange_reference_unavailable"
    }
    band = {
        "filterType": "PERCENT_PRICE_BY_SIDE",
        "bidMultiplierDown": "0.9",
        "bidMultiplierUp": "1",
        "avgPriceMins": 5,
    }
    narrow = parse_spot_rules(
        {**SYMBOL, "filters": [*SYMBOL["filters"], band]}, [], NOW
    )
    narrow = RULES.model_validate(
        {
            **narrow.model_dump(),
            "reference": {
                **reference,
                "exchange_price": "100",
                "exchange_at": NOW,
            },
        }
    )
    assert codes(assess(rules=narrow)) == {"exchange_percent_price"}
    with pytest.raises(ValueError, match="Unsupported"):
        parse_spot_rules(SYMBOL, [{"filterType": "UNKNOWN"}], NOW)
    with pytest.raises(ValueError, match="Duplicate"):
        parse_spot_rules(SYMBOL, [SYMBOL["filters"][0]], NOW)
    assert assess(rules=narrow).reasons[0].value == D("100.07")
    assert assess(rules=narrow).reasons[0].limit == D(100)


@pytest.mark.parametrize(
    ("kind", "field"),
    (
        ("LOT_SIZE", "stepSize"),
        ("LOT_SIZE", "maxQty"),
        ("MARKET_LOT_SIZE", "maxQty"),
        ("MIN_NOTIONAL", "minNotional"),
        ("NOTIONAL", "minNotional"),
        ("NOTIONAL", "maxNotional"),
    ),
)
def test_malformed_exchange_zero_cannot_disable_required_filter(kind, field):
    filters = [
        {**row, field: "0"} if row["filterType"] == kind else row
        for row in SYMBOL["filters"]
    ]
    if kind == "MIN_NOTIONAL":
        filters.append(
            {
                "filterType": kind,
                "minNotional": "0",
                "applyToMarket": True,
                "avgPriceMins": 5,
            }
        )
    with pytest.raises(ValueError):
        parse_spot_rules({**SYMBOL, "filters": filters}, [], NOW)


def test_exact_loss_threshold_is_independent_of_decimal_context():
    almost = account_at(daily_net="-19.999", weekly_net="-49.999")
    with localcontext() as context:
        context.prec = 3
        assert assess(account=almost).approved
        assert "daily_loss_limit" in codes(assess(account=account_at(daily_net="-20")))


@pytest.mark.parametrize("field", ("daily_cap", "weekly_cap", "max_drawdown"))
def test_each_loss_setting_is_required(field):
    result = assess(policy=POLICY.model_copy(update={field: None}))
    assert result.reasons[0].code == "risk_settings_incomplete"
    assert result.reasons[0].fields == (field,)


def test_fx_expiry_is_specific_to_php_conversion():
    quote = FxQuote(php_per_usdt=D("58.10"), source="Fixture", observed_at=NOW)
    assert quote.convert(D(1000), NOW) == D("17.211703958691910499")
    assert quote.convert(D(1000), NOW - FRESH) is None
    assert quote.convert(D(1000), NOW + timedelta(hours=24)) is None
    stale = quote.model_copy(update={"observed_at": NOW - timedelta(hours=24)})
    assert assess(policy=POLICY.model_copy(update={"fx": stale})).approved


def test_manila_week_and_day_rollover_keep_drawdown_latched():
    breached = account_at(daily_net="-20", weekly_net="-50", adjusted_equity="900")
    saved = assess_protection(NOW, POLICY, breached, Protection(), PAPER)
    assert saved.drawdown and saved.drawdown_limit == D(".1")
    assert codes(assess(account=breached)) == {
        "daily_loss_limit",
        "weekly_loss_limit",
        "capital_protection",
    }
    assert assess_protection(NOW, POLICY, account_at(), saved, PAPER) == saved
    after = NOW + timedelta(seconds=10)
    assert loss_windows(after) == loss_windows(NOW + timedelta(days=1))
    assert assess_protection(after, POLICY, None, saved, PAPER) == saved
    retained = assess_protection(after, POLICY, account_at(after), saved, PAPER)
    assert retained == saved
    assert {
        reason.code
        for reason in entry_reasons(
            after,
            PAPER,
            POLICY,
            account_at(after),
            MARKET,
            retained,
        )
    } == {"capital_protection", "daily_loss_limit", "weekly_loss_limit"}


def test_approval_expires_at_manila_midnight_even_with_fresh_account_timestamp():
    result = assess()
    boundary = NOW + timedelta(seconds=10)
    assert result.approved and result.expires_at == boundary
    assert "account_evidence_unavailable" in codes(assess(now=boundary))


def test_capital_accounts_for_reinvestment_reserve_and_available_balance():
    policy = POLICY.model_copy(
        update={"reinvestment": D(".5"), "allocation_usdt": D(1500)}
    )
    account = account_at(
        free_usdt="900",
        realized_gains="100",
        realized_losses="15",
        reinvested_profit="80",
        withdrawable_profit="20",
    )
    capital = risk_capital(policy, account)
    assert capital.eligible == D(1035)
    assert capital.reserve == D(207)
    assert capital.spendable == D(693)
    assert capital.risk_budget == D("10.35")


SYMBOLS = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "ZECUSDT")


def samples():
    closes = tuple(D(100 + index**2) for index in range(25))
    return [
        MarketSample(
            symbol=symbol,
            expiry=NOW + FRESH,
            btc_return=D(0),
            hourly_return=D(".001"),
            hourly_closes=closes,
            atr_share=D(".01"),
            sell_share=D(".5"),
            low_depth=False,
            wide_spread=False,
        )
        for symbol in SYMBOLS
    ]


@pytest.mark.parametrize(
    ("factor", "changes"),
    (
        ("btc_decline", {"btc_return": D("-.02")}),
        ("market_decline", {"hourly_return": D("-.001")}),
        ("volatility", {"atr_share": D(".021")}),
        ("selling_pressure", {"sell_share": D(".7")}),
        ("liquidity", {"low_depth": True}),
        ("spreads", {"wide_spread": True}),
    ),
)
def test_each_market_factor_blocks_and_normal_evidence_recovers(factor, changes):
    changed = market_assessment(
        SYMBOLS,
        [replace(row, **changes) for row in samples()],
        NOW,
        NOW + FRESH,
        D(".02"),
    )
    assert changed.state == Regime.HIGH_RISK and factor in changed.triggered
    if factor == "market_decline":
        assert "correlation" in changed.triggered
    assert not assess(market=changed).approved
    recovered = market_assessment(SYMBOLS, samples(), NOW, NOW + FRESH, D(".02"))
    assert recovered.complete and recovered.state == Regime.NORMAL
    assert assess(market=recovered).approved


def test_caution_and_missing_evidence_both_block():
    rows = samples()
    rows[0] = replace(rows[0], low_depth=True)
    caution = market_assessment(SYMBOLS, rows, NOW, NOW + FRESH, D(".02"))
    assert caution.state == Regime.CAUTION and codes(assess(market=caution)) == {
        "market_caution"
    }
    flat = [
        replace(row, hourly_return=D(-1), hourly_closes=(D(100),) * 25)
        for row in samples()
    ]
    incomplete = market_assessment(SYMBOLS, flat, NOW, NOW + FRESH, D(".02"))
    assert not incomplete.complete and "correlation" in incomplete.missing
    assert "market_evidence_unavailable" in codes(assess(market=incomplete))
