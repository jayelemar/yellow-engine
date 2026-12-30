import os
from datetime import timedelta
from decimal import Decimal as D

import pytest
from app.api import opportunities as api_opportunities
from app.api import risk as api_risk
from app.services import risk_store
from app.services.auth import AuthService
from app.services.market_rules import Book
from app.services.market_store import market_writer
from app.services.risk_engine import loss_windows
from app.services.trading import Environment, set_trading_environment
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from scanner_fixtures import fixture_worker, refresh_quotes
from test_entry_risk import account_at
from test_opportunities import NOW, RESET_MODE, scanner_db, switch_live
from test_phase_two import HEADERS, client, databases, login, seeded

# Imported fixtures are resolved by pytest in this module.
__all__ = ["client", "databases", "scanner_db", "seeded"]

pytestmark = pytest.mark.skipif(
    not os.getenv("PHASE_TWO_TEST_DATABASE"),
    reason="Requires disposable PostgreSQL",
)
PATH = "/api/risk"
SCANNER = "/api/market-data/opportunities"
RESET_RISK = """
UPDATE risk_settings SET revision=0, policy='{}', funding_fx=NULL;
UPDATE risk_control SET protection='{}', last_reasons='[]', last_decisions='{}';
TRUNCATE market_risk_status
"""


@pytest.fixture
async def risk_db(scanner_db, monkeypatch):
    runtime, migration = scanner_db
    monkeypatch.setattr(api_risk, "engine", runtime)
    monkeypatch.setattr(api_risk, "auth", AuthService(runtime))
    monkeypatch.setattr(api_risk, "utc_now", lambda: NOW)
    monkeypatch.setattr(api_opportunities, "utc_now", lambda: NOW)
    async with migration.begin() as db:
        for statement in RESET_RISK.split(";"):
            await db.execute(text(statement))
    yield runtime, migration
    async with migration.begin() as db:
        for statement in RESET_RISK.split(";"):
            await db.execute(text(statement))
        await db.execute(RESET_MODE)


def revision(status):
    return {
        "expected_mode_revision": status["mode_revision"],
        "expected_policy_revision": status["policy_revision"],
    }


async def set_policy(client, status, **values):
    return await client.put(
        f"{PATH}/settings",
        headers=HEADERS,
        json={**revision(status), "policy": values},
    )


async def test_owner_policies_fx_conversion_live_isolation_and_boundaries(
    risk_db, client
):
    runtime, migration = risk_db
    assert (await client.get(PATH)).status_code == 401
    assert (await login(client)).status_code == 204
    assert (await client.get(f"{PATH}?environment=live")).status_code == 400
    async with migration.connect() as db:
        activity_before = await db.scalar(text("SELECT last_activity_at FROM sessions"))
    current = (await client.get(PATH)).json()
    async with migration.connect() as db:
        assert (
            await db.scalar(text("SELECT last_activity_at FROM sessions"))
            == activity_before
        )
    assert current["reasons"][0]["fields"] == [
        "daily_cap",
        "weekly_cap",
        "max_drawdown",
    ]
    assert (
        await client.put(
            f"{PATH}/settings",
            headers={"Origin": "https://example.test"},
            json={
                **revision(current),
                "policy": {},
            },
        )
    ).status_code == 403
    assert (
        await client.put(
            f"{PATH}/settings",
            headers=HEADERS,
            json={
                **revision(current),
                "environment": "live",
                "policy": {},
            },
        )
    ).status_code == 400
    future_fx = {
        "php_per_usdt": "50",
        "source": "Synthetic quote",
        "observed_at": (NOW + timedelta(seconds=1)).isoformat(),
    }
    assert (await set_policy(client, current, fx=future_fx)).status_code == 400
    fx = {**future_fx, "observed_at": NOW.isoformat()}
    configured = await set_policy(
        client, current, daily_cap="10", weekly_cap="40", max_drawdown=".1", fx=fx
    )
    assert configured.status_code == 200
    configured = configured.json()
    assert configured["fx_current"] and D(configured["conversion_preview"]) == D(20)
    assert configured["policy_revision"] == current["policy_revision"] + 1
    assert (await set_policy(client, current, daily_cap="1")).status_code == 409
    confirmed = await client.post(
        f"{PATH}/confirm-budget",
        headers=HEADERS,
        json={
            **revision(configured),
            "confirmed_usdt": configured["conversion_preview"],
        },
    )
    assert confirmed.status_code == 200
    status = confirmed.json()
    assert D(status["capital"]["spendable"]) == D(16)
    assert status["funding_fx"]["source"] == "Synthetic quote"
    assert (await switch_live(client)).status_code == 200
    live = (await client.get(PATH)).json()
    assert live["environment"] == "live" and live["policy"]["fx"] is None
    assert live["account"] is None and "risk_settings_incomplete" in {
        r["code"] for r in live["reasons"]
    }
    assert (await set_policy(client, status, opening_usdt="100")).status_code == 409
    async with runtime.connect() as db:
        assert await db.scalar(text("SELECT COUNT(*) FROM risk_settings")) == 0
        assert await db.scalar(text("SELECT COUNT(*) FROM risk_control")) == 0
        await set_trading_environment(db, Environment.PAPER)
        assert (
            await db.execute(text("SELECT environment FROM risk_settings"))
        ).scalars().all() == ["paper"]
        assert (
            await db.execute(
                text("UPDATE risk_settings SET revision=10 WHERE environment='live'")
            )
        ).rowcount == 0
        with pytest.raises(DBAPIError):
            async with db.begin_nested():
                await db.execute(text("DELETE FROM risk_control"))
    async with migration.connect() as db:
        risk_audits = await db.scalar(
            text("SELECT COUNT(*) FROM audit_events WHERE category='risk'")
        )
        assert risk_audits == await db.scalar(text("SELECT COUNT(*) FROM risk_events"))


async def test_worker_publishes_approved_and_blocked_proposals_then_expires(
    risk_db, client, monkeypatch
):
    runtime, migration = risk_db
    now = NOW
    monkeypatch.setattr(api_opportunities, "utc_now", lambda: now)
    assert (await login(client)).status_code == 204
    status = (await client.get(PATH)).json()
    assert (
        await set_policy(
            client,
            status,
            opening_usdt="1000",
            daily_cap="20",
            weekly_cap="50",
            max_drawdown=".1",
        )
    ).status_code == 200
    async with market_writer(runtime) as writer:
        worker = await fixture_worker(writer, lambda: now)
        await worker.persist_snapshot(writer)
        initial = (await client.get(SCANNER)).json()
        approved = next(
            row
            for row in initial["opportunities"]
            if row["risk_approved"] and row["symbol"] == "BTCUSDT"
        )
        detail_path = f"{SCANNER}/{approved['id']}"
        result = (await client.get(detail_path)).json()
        assert (
            result["risk"]["approved"] and D(result["risk"]["sizing"]["buy_cost"]) > 0
        )

        async def decision_count():
            async with migration.connect() as db:
                return await db.scalar(
                    text(
                        "SELECT COUNT(*) FROM risk_events "
                        "WHERE kind='proposal_risk_decision'"
                    )
                )

        count = await decision_count()
        assert count > 0
        await worker.persist_snapshot(writer)
        assert await decision_count() == count
        assert worker.feed is not None
        worker.feed.pairs["ZECUSDT"].book = Book.from_buffered_snapshot(
            {"lastUpdateId": 1, "bids": [["101.13", "1"]], "asks": [["101.15", "1"]]},
            [{"U": 1, "u": 2, "b": [], "a": []}],
            depth_limit=1000,
        )
        await worker.persist_snapshot(writer)
        assert await decision_count() > count
        paused = (await client.get(detail_path)).json()
        assert not paused["risk"]["approved"]
        assert "market_caution" in [
            reason["code"] for reason in paused["risk"]["reasons"]
        ]
        assert (
            paused["risk"]["proposal_revision"] != result["risk"]["proposal_revision"]
        )
        assert (
            paused["opportunity"]["risk_publication_id"]
            > approved["risk_publication_id"]
        )
        now += timedelta(seconds=2)
        refresh_quotes(worker, now)
        # Supersede the proposal's filter evidence without changing its strategy state.
        assert worker.feed is not None
        worker.feed.pairs[approved["symbol"]].risk_rules = None
        await worker.persist_snapshot(writer)
        rejected = (await client.get(detail_path)).json()
        assert rejected["opportunity"]["state"] == "ready"
        assert rejected["risk"]["reasons"][0]["code"] == "exchange_rules_unavailable"
        assert await decision_count() > count
        now += timedelta(seconds=16)
        stale = (await client.get(detail_path)).json()
        assert not stale["risk"]["approved"]
        assert "proposal_not_current" in [
            item["code"] for item in stale["risk"]["reasons"]
        ]
        assert (await switch_live(client)).status_code == 200
        assert (await client.get(detail_path)).status_code == 404
        now += timedelta(seconds=2)
        refresh_quotes(worker, now)
        await worker.persist_snapshot(writer)
        live = (await client.get(SCANNER)).json()
        assert live["environment"] == "live"
        live_ready = next(
            row for row in live["opportunities"] if row["state"] == "ready"
        )
        assert live_ready["risk_approved"] is False
        assert "account_evidence_unavailable" in live_ready["risk_reasons"]


@pytest.mark.parametrize("empty_side", [False, True], ids=["shallow", "known-empty"])
async def test_worker_counts_fresh_adverse_book_with_stale_ticker(
    risk_db,
    client,
    monkeypatch,
    empty_side,
):
    runtime, _ = risk_db
    assert (await login(client)).status_code == 204
    async with market_writer(runtime) as writer:
        worker = await fixture_worker(writer, lambda: NOW)
        assert worker.feed is not None
        pair = worker.feed.pairs["ZECUSDT"]
        pair.ticker_at = NOW - timedelta(seconds=30)
        pair.book = Book.from_buffered_snapshot(
            {
                "lastUpdateId": 1,
                "bids": [] if empty_side else [["101.13", "1"]],
                "asks": [["101.15", "1"]],
            },
            [{"U": 1, "u": 2, "b": [], "a": []}],
            depth_limit=1000,
        )
        await worker.persist_snapshot(writer)
        market = (await client.get(PATH)).json()["market"]
        assert market["state"] == "caution"
        assert market["metrics"]["liquidity"]["measured"] == 4
        assert D(market["metrics"]["liquidity"]["value"]) == D(".25")
        assert market["metrics"]["spreads"]["measured"] == (3 if empty_side else 4)


async def test_proposal_pass_is_withheld_until_new_policy_is_audited(
    risk_db,
    client,
    monkeypatch,
):
    runtime, migration = risk_db
    now = NOW
    monkeypatch.setattr(api_opportunities, "utc_now", lambda: now)
    assert (await login(client)).status_code == 204
    policy = dict(
        opening_usdt="1000", daily_cap="20", weekly_cap="50", max_drawdown=".1"
    )
    status = (await client.get(PATH)).json()
    assert (await set_policy(client, status, **policy)).status_code == 200
    async with market_writer(runtime) as writer:
        worker = await fixture_worker(writer, lambda: now)
        await worker.persist_snapshot(writer)
        scanner = (await client.get(SCANNER)).json()
        opportunity = next(
            row for row in scanner["opportunities"] if row["risk_approved"]
        )
        detail = f"{SCANNER}/{opportunity['id']}"
        status = (await client.get(PATH)).json()
        changed = await set_policy(client, status, **{**policy, "daily_cap": "21"})
        assert changed.status_code == 200
        revision = changed.json()["policy_revision"]
        pending = (await client.get(detail)).json()["risk"]
        assert pending["policy_revision"] == revision
        assert pending["approved"] is False and pending["sizing"] is None
        assert pending["reasons"][0]["code"] == "risk_publication_pending"
        now += timedelta(seconds=2)
        refresh_quotes(worker, now)
        await worker.persist_snapshot(writer)
        approved = (await client.get(detail)).json()["risk"]
        assert approved["policy_revision"] == revision and approved["approved"]
        async with migration.connect() as db:
            assert await db.scalar(
                text("""
                SELECT EXISTS(
                    SELECT 1 FROM audit_events WHERE category='risk'
                    AND action='proposal_risk_decision' AND outcome='approved'
                    AND details->>'proposal_id'=:proposal
                    AND details->>'policy_revision'=:revision
                )
            """),
                {"proposal": opportunity["id"], "revision": str(revision)},
            )


async def test_loss_window_recovery_waits_for_other_proposal_gates(
    risk_db, client, monkeypatch
):
    runtime, migration = risk_db
    now = NOW
    monkeypatch.setattr(api_risk, "utc_now", lambda: now)
    assert (await login(client)).status_code == 204
    status = (await client.get(PATH)).json()
    assert (
        await set_policy(
            client,
            status,
            opening_usdt="1000",
            daily_cap="20",
            weekly_cap="50",
            max_drawdown=".1",
        )
    ).status_code == 200
    previous_day, previous_week = loss_windows(NOW - timedelta(days=7))
    async with migration.begin() as db:
        await db.execute(
            text("""
            UPDATE risk_control SET protection=jsonb_build_object(
              'day', CAST(:day AS text), 'week', CAST(:week AS text))
            WHERE environment='paper'
        """),
            {"day": previous_day.isoformat(), "week": previous_week.isoformat()},
        )
    async with market_writer(runtime) as writer:
        worker = await fixture_worker(writer, lambda: now)
        assert worker.feed is not None
        for pair in worker.feed.pairs.values():
            pair.risk_rules = None
        await worker.persist_snapshot(writer)
        blocked = (await client.get(PATH)).json()
        assert blocked["protection"]["day"] == previous_day.isoformat()
        assert blocked["protection"]["week"] == previous_week.isoformat()
        assert {reason["code"] for reason in blocked["reasons"]} == {
            "daily_loss_limit",
            "weekly_loss_limit",
        }
        now += timedelta(seconds=2)
        refresh_quotes(worker, now)
        await worker.persist_snapshot(writer)
        recovered = (await client.get(PATH)).json()
        assert (
            recovered["protection"]["day"] is None
            and recovered["protection"]["week"] is None
        )
        assert not recovered["reasons"]


async def test_audit_failure_rolls_back_risk_publication(risk_db, client, monkeypatch):
    runtime, migration = risk_db
    now = NOW
    assert (await login(client)).status_code == 204
    status = (await client.get(PATH)).json()
    assert (
        await set_policy(
            client,
            status,
            opening_usdt="1000",
            daily_cap="20",
            weekly_cap="50",
            max_drawdown=".1",
        )
    ).status_code == 200
    original = risk_store.append_audit

    async def fail_proposal(db, action, *args, **kwargs):
        if action == "proposal_risk_decision":
            raise ValueError("Injected audit rejection")
        return await original(db, action, *args, **kwargs)

    async def snapshot_count():
        async with migration.connect() as db:
            result = await db.execute(
                text("""
                SELECT (SELECT count(*) FROM risk_events),
                       (SELECT count(*) FROM audit_events),
                       (SELECT count(*) FROM market_risk_status),
                       (SELECT count(*) FROM signals)
            """)
            )
            return result.one()

    async with market_writer(runtime) as writer:
        worker = await fixture_worker(writer, lambda: now)
        before = await snapshot_count()
        monkeypatch.setattr(risk_store, "append_audit", fail_proposal)
        await worker.persist_snapshot(writer)
        assert await snapshot_count() == before
        monkeypatch.setattr(risk_store, "append_audit", original)
        now += timedelta(seconds=2)
        refresh_quotes(worker, now)
        await worker.persist_snapshot(writer)
        after = await snapshot_count()
        assert all(
            observed > previous
            for observed, previous in zip(after, before, strict=True)
        )
        monkeypatch.setattr(api_opportunities, "utc_now", lambda: now)
        approved = next(
            row
            for row in (await client.get(SCANNER)).json()["opportunities"]
            if row["risk_approved"]
        )
        assert worker.feed is not None
        worker.feed.pairs[approved["symbol"]].risk_rules = None
        monkeypatch.setattr(risk_store, "append_audit", fail_proposal)
        await worker.persist_snapshot(writer)
        assert await snapshot_count() == after
        decision = (await client.get(f"{SCANNER}/{approved['id']}")).json()["risk"]
        assert not decision["approved"]
        assert "market_evidence_unavailable" in [
            reason["code"] for reason in decision["reasons"]
        ]


async def test_protection_recovery_is_durable_and_acknowledgment_checks_original_limit(
    risk_db,
    client,
    monkeypatch,
):
    runtime, _ = risk_db
    adjusted_equity = D(900)

    async def reconciled(_db, _mode, _policy, _revision, now):
        return account_at(now, adjusted_equity=adjusted_equity), {}, True

    monkeypatch.setattr(risk_store, "configured_account", reconciled)
    assert (await login(client)).status_code == 204
    status = (await client.get(PATH)).json()
    breached = await set_policy(
        client,
        status,
        opening_usdt="1000",
        daily_cap="20",
        weekly_cap="50",
        max_drawdown=".1",
    )
    assert breached.status_code == 200
    current = (await client.get(PATH)).json()
    assert current["protection"]["drawdown"] and not current["can_acknowledge"]
    changed = await set_policy(
        client,
        current,
        opening_usdt="1000",
        daily_cap="20",
        weekly_cap="50",
        max_drawdown=".2",
    )
    assert changed.status_code == 200
    assert not changed.json()["can_acknowledge"]
    assert (
        await client.post(
            f"{PATH}/acknowledge-protection",
            headers=HEADERS,
            json=revision(changed.json()),
        )
    ).status_code == 409
    adjusted_equity = D(910)
    await runtime.dispose()
    recovered = (await client.get(PATH)).json()
    assert recovered["protection"]["drawdown"] and recovered["can_acknowledge"]
    acknowledged = await client.post(
        f"{PATH}/acknowledge-protection", headers=HEADERS, json=revision(recovered)
    )
    assert acknowledged.status_code == 200
    assert not (await client.get(PATH)).json()["protection"]["drawdown"]


async def test_policy_edit_keeps_breach_first_seen_under_prior_policy(
    risk_db, client, monkeypatch
):
    breached = False

    async def reconciled(_db, _mode, _policy, _revision, now):
        account = (
            account_at(now, daily_net="-20", weekly_net="-50", adjusted_equity="900")
            if breached
            else account_at(now)
        )
        return account, {}, True

    monkeypatch.setattr(risk_store, "configured_account", reconciled)
    assert (await login(client)).status_code == 204
    initial = (await client.get(PATH)).json()
    status = await set_policy(
        client,
        initial,
        opening_usdt="1000",
        daily_cap="20",
        weekly_cap="50",
        max_drawdown=".1",
    )
    assert status.status_code == 200
    assert status.json()["protection"] == {
        "day": None,
        "week": None,
        "daily_limit": None,
        "daily_loss": None,
        "weekly_limit": None,
        "weekly_loss": None,
        "drawdown": False,
        "drawdown_limit": None,
        "drawdown_value": None,
    }
    breached = True
    changed = await set_policy(
        client,
        status.json(),
        opening_usdt="1000",
        daily_cap="21",
        weekly_cap="51",
        max_drawdown=".15",
    )
    assert changed.status_code == 200
    after = (await client.get(PATH)).json()
    day, week = loss_windows(NOW)
    assert after["protection"] == {
        "day": day.isoformat(),
        "week": week.isoformat(),
        "daily_limit": "20",
        "daily_loss": "20",
        "weekly_limit": "50",
        "weekly_loss": "50",
        "drawdown": True,
        "drawdown_limit": "0.1",
        "drawdown_value": "0.1",
    }
    reasons = {reason["code"]: reason for reason in after["reasons"]}
    assert (
        reasons["daily_loss_limit"]["value"],
        reasons["daily_loss_limit"]["limit"],
    ) == ("20", "20")
    assert (
        reasons["weekly_loss_limit"]["value"],
        reasons["weekly_loss_limit"]["limit"],
    ) == ("50", "50")
    assert reasons["capital_protection"]["limit"] == "0.1"
