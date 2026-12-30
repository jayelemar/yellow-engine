"""Paper balance and journal persistence shared by funding and execution."""

from datetime import datetime, time
from decimal import ROUND_FLOOR, Decimal, localcontext
from uuid import UUID, uuid4

from app.models.schema import (
    fills,
    market_instruments,
    orders,
    paper_fill_allocations,
    paper_journal,
    paper_positions,
    paper_wallet,
    positions,
)
from app.services.audit import append_audit
from app.services.market_store import WORKER_STALE_AFTER
from app.services.paper_execution import BOOK_AGE, MONEY_STEP, PaperPosition, Wallet
from app.services.risk_engine import (
    BPS,
    MANILA,
    RISK_CONTEXT,
    ZERO,
    Account,
    FxQuote,
    Policy,
    loss_windows,
    next_loss_boundary,
)
from app.services.trading import Environment
from app.services.trading_modes import TradingModeState
from sqlalchemy import BigInteger, Numeric, case, cast, exists, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

CURRENT_EXPOSURE = text("(positions.quantity > 0 OR positions.closed_at IS NULL)")
OPEN_ORDERS = text(
    "orders.state NOT IN ('filled','canceled','cancelled','rejected','expired')"
)


async def load_wallet(db: AsyncConnection) -> tuple[int, Wallet] | None:
    row = (
        await db.execute(
            select(paper_wallet.c.revision, paper_wallet.c.details).where(
                paper_wallet.c.environment == Environment.PAPER
            )
        )
    ).one_or_none()
    return (row.revision, Wallet.model_validate(row.details)) if row else None


async def save_wallet(db: AsyncConnection, wallet: Wallet) -> None:
    change = insert(paper_wallet).values(
        environment=Environment.PAPER,
        revision=1,
        details=wallet.model_dump(mode="json"),
    )
    await db.execute(
        change.on_conflict_do_update(
            index_elements=[paper_wallet.c.environment],
            set_={
                "revision": paper_wallet.c.revision + 1,
                "details": change.excluded.details,
            },
        )
    )


async def append_event(
    db: AsyncConnection,
    mode: TradingModeState,
    now: datetime,
    identity: str,
    kind: str,
    details: dict,
    *,
    net: Decimal | None = None,
    actor: int | None = None,
    correlation: UUID | None = None,
    outcome: str = "success",
) -> bool:
    if mode.environment != Environment.PAPER:
        raise ValueError("Paper journal requires the Paper environment")
    event_id = await db.scalar(
        insert(paper_journal)
        .values(
            environment=Environment.PAPER,
            operation_mode=mode.operation_mode,
            identity=identity,
            kind=kind,
            net_pnl=net,
            details=details,
            created_at=now,
        )
        .on_conflict_do_nothing(
            index_elements=[paper_journal.c.environment, paper_journal.c.identity]
        )
        .returning(paper_journal.c.id)
    )
    if event_id is None:
        return False
    await append_audit(
        db,
        kind,
        outcome,
        correlation or uuid4(),
        category="order",
        target=f"paper_journal:{event_id}",
        actor_id=actor,
        environment=Environment.PAPER,
        details={"event_id": str(event_id)},
    )
    return True


async def fund_wallet(
    db: AsyncConnection,
    mode: TradingModeState,
    now: datetime,
    target: Decimal,
    fx: FxQuote | None,
    identity: str,
    actor: int | None = None,
    correlation: UUID | None = None,
) -> Wallet:
    current = await load_wallet(db)
    if current is None and await trading_activity(db):
        raise ValueError("paper_account_unreconciled")
    if current is not None and not await check_ledger(db, current[1]):
        raise ValueError("paper_account_unreconciled")
    prior = current[1].funded if current else ZERO
    with localcontext(RISK_CONTEXT):
        wallet = current[1].fund(target) if current else Wallet.open(target)
        if prior != target:
            inserted = await append_event(
                db,
                mode,
                now,
                identity,
                "paper_funding_adjusted" if current else "paper_funding_opened",
                {
                    "amount": str(target - prior),
                    "funded_usdt": str(target),
                    "free_usdt": str(wallet.free),
                    "fx": fx.model_dump(mode="json") if fx else None,
                },
                actor=actor,
                correlation=correlation,
            )
            if inserted:
                await save_wallet(db, wallet)
            elif current:
                return current[1]
            else:
                raise ValueError("paper_account_unreconciled")
    return wallet


async def trading_activity(db: AsyncConnection) -> bool:
    return bool(
        await db.scalar(
            select(
                exists().where(orders.c.environment == Environment.PAPER)
                | exists().where(positions.c.environment == Environment.PAPER)
                | exists().where(fills.c.environment == Environment.PAPER)
            )
        )
    )


async def holdings(db: AsyncConnection) -> list[tuple[int, int, PaperPosition]]:
    rows = await db.execute(
        select(
            paper_positions.c.position_id,
            positions.c.instrument_id,
            paper_positions.c.details,
        )
        .join(
            positions,
            (positions.c.environment == paper_positions.c.environment)
            & (positions.c.id == paper_positions.c.position_id),
        )
        .where(
            paper_positions.c.environment == Environment.PAPER,
            CURRENT_EXPOSURE,
        )
        .order_by(paper_positions.c.position_id)
    )
    return [
        (row.position_id, row.instrument_id, PaperPosition.model_validate(row.details))
        for row in rows
    ]


async def exposed_instruments(db: AsyncConnection) -> list[tuple[str, str]]:
    rows = await db.execute(
        select(market_instruments.c.symbol, market_instruments.c.base_asset)
        .select_from(positions)
        .join(market_instruments, market_instruments.c.id == positions.c.instrument_id)
        .join(
            paper_positions,
            (paper_positions.c.environment == positions.c.environment)
            & (paper_positions.c.position_id == positions.c.id),
        )
        .where(positions.c.environment == Environment.PAPER, positions.c.quantity > 0)
        .distinct()
    )
    return [(row.symbol, row.base_asset) for row in rows]


def equity_mark(
    wallet: Wallet, inventory: list[PaperPosition], now: datetime, policy: Policy
) -> tuple[Decimal, bool]:
    with localcontext(RISK_CONTEXT):
        multiplier = (1 - policy.fee_bps / BPS) * (1 - policy.slippage_bps / BPS)
        marked = sum(
            (
                row.quantity * row.mark * multiplier
                for row in inventory
                if row.mark is not None
            ),
            ZERO,
        ).quantize(MONEY_STEP, rounding=ROUND_FLOOR)
        current = all(
            row.mark_at is not None and row.mark_at <= now < row.mark_at + BOOK_AGE
            for row in inventory
        )
        return wallet.free + wallet.reserved + marked, current


async def check_ledger(db: AsyncConnection, wallet: Wallet) -> bool:
    buying = orders.c.side == "buy"
    product = fills.c.price * fills.c.quantity
    gross = case(
        (buying, func.ceil(product * Decimal("1e18")) * MONEY_STEP),
        else_=func.trunc(product, 18),
    )
    raw_fills = (
        select(
            orders.c.position_id,
            orders.c.side,
            fills.c.id,
            fills.c.quantity,
            gross.label("gross"),
            fills.c.fee_amount.label("fee"),
        )
        .select_from(orders)
        .join(
            fills,
            (fills.c.environment == orders.c.environment)
            & (fills.c.order_id == orders.c.id),
        )
        .where(orders.c.environment == Environment.PAPER)
    ).subquery()
    alloc = paper_fill_allocations
    by_fill = (
        select(
            alloc.c.fill_id,
            func.sum(alloc.c.quantity).label("quantity"),
            func.sum(alloc.c.gross).label("gross"),
            func.sum(alloc.c.fee).label("fee"),
        )
        .where(alloc.c.environment == Environment.PAPER)
        .group_by(alloc.c.fill_id)
    ).subquery()
    if await db.scalar(
        select(
            exists(
                select(raw_fills.c.id)
                .outerjoin(by_fill, by_fill.c.fill_id == raw_fills.c.id)
                .where(
                    or_(
                        raw_fills.c.position_id.is_(None)
                        & or_(
                            raw_fills.c.side != "sell",
                            raw_fills.c.quantity.is_distinct_from(by_fill.c.quantity),
                            raw_fills.c.gross.is_distinct_from(by_fill.c.gross),
                            raw_fills.c.fee.is_distinct_from(by_fill.c.fee),
                        ),
                        raw_fills.c.position_id.is_not(None)
                        & by_fill.c.fill_id.is_not(None),
                    )
                )
            )
        )
    ):
        return False
    directed = case((raw_fills.c.side == "buy", 1), else_=-1)
    movements = (
        select(
            raw_fills.c.position_id,
            (directed * raw_fills.c.quantity).label("quantity"),
            (directed * raw_fills.c.gross).label("gross"),
            raw_fills.c.fee,
        )
        .where(raw_fills.c.position_id.is_not(None))
        .union_all(
            select(
                alloc.c.position_id, -alloc.c.quantity, -alloc.c.gross, alloc.c.fee
            ).where(alloc.c.environment == Environment.PAPER)
        )
    ).subquery()
    executions = (
        select(
            movements.c.position_id,
            func.sum(movements.c.quantity).label("quantity"),
            func.sum(movements.c.gross).label("gross"),
            func.sum(movements.c.gross + movements.c.fee).label("cost"),
            func.sum(movements.c.fee).label("fees"),
        ).group_by(movements.c.position_id)
    ).subquery()
    position_key = cast(paper_journal.c.details["position_id"].astext, BigInteger)
    realized_gross = cast(paper_journal.c.details["gross_realized"].astext, Numeric)
    results = (
        select(
            position_key.label("position_id"),
            func.sum(paper_journal.c.net_pnl).label("net"),
            func.sum(realized_gross).label("gross"),
        )
        .where(
            paper_journal.c.environment == Environment.PAPER,
            paper_journal.c.net_pnl.is_not(None),
        )
        .group_by(position_key)
    ).subquery()
    details = paper_positions.c.details
    discrepancies = or_(
        executions.c.quantity.is_distinct_from(positions.c.quantity),
        executions.c.quantity.is_distinct_from(
            cast(details["quantity"].astext, Numeric)
        ),
        (executions.c.cost + func.coalesce(results.c.net, 0)).is_distinct_from(
            cast(details["basis"].astext, Numeric)
        ),
        (executions.c.gross + func.coalesce(results.c.gross, 0)).is_distinct_from(
            cast(details["gross_basis"].astext, Numeric)
        ),
    )
    matched, fees, costs, mismatches = (
        await db.execute(
            select(
                func.count(),
                func.sum(executions.c.fees),
                func.sum(executions.c.cost),
                func.count().filter(discrepancies),
            )
            .select_from(executions)
            .outerjoin(
                paper_positions,
                (paper_positions.c.environment == Environment.PAPER)
                & (paper_positions.c.position_id == executions.c.position_id),
            )
            .outerjoin(
                positions,
                (positions.c.environment == paper_positions.c.environment)
                & (positions.c.id == paper_positions.c.position_id),
            )
            .outerjoin(results, results.c.position_id == executions.c.position_id)
        )
    ).one()
    count = await db.scalar(
        select(func.count())
        .select_from(paper_positions)
        .where(
            paper_positions.c.environment == Environment.PAPER,
        )
    )
    cash, gains, losses, trading_gross = (
        await db.execute(
            select(
                func.sum(
                    cast(paper_journal.c.details["amount"].astext, Numeric)
                ).filter(
                    paper_journal.c.kind.in_(
                        ("paper_funding_opened", "paper_funding_adjusted")
                    )
                ),
                func.sum(paper_journal.c.net_pnl).filter(paper_journal.c.net_pnl > 0),
                func.sum(paper_journal.c.net_pnl).filter(paper_journal.c.net_pnl < 0),
                func.sum(realized_gross).filter(paper_journal.c.net_pnl.is_not(None)),
            ).where(paper_journal.c.environment == Environment.PAPER)
        )
    ).one()
    with localcontext(RISK_CONTEXT):
        return (
            matched == count
            and mismatches == 0
            and wallet.funded == cash
            and wallet.free + wallet.reserved == wallet.funded - (costs or ZERO)
            and wallet.fees == (fees or ZERO)
            and wallet.gains == (gains or ZERO)
            and wallet.losses == -(losses or ZERO)
            and wallet.gross_realized == (trading_gross or ZERO)
        )


async def reconciled_account(
    db: AsyncConnection, policy: Policy, now: datetime
) -> tuple[Account | None, dict[str, Decimal], bool]:
    saved = await load_wallet(db)
    if saved is None:
        return None, {}, True
    revision, wallet = saved
    # Historical conservation is checked before financial writes and on recovery.
    # Snapshot reads validate the live exposure against its canonical positions.
    integrity = not await db.scalar(
        select(
            exists(
                select(positions.c.id)
                .outerjoin(
                    paper_positions,
                    (paper_positions.c.environment == positions.c.environment)
                    & (paper_positions.c.position_id == positions.c.id),
                )
                .where(
                    positions.c.environment == Environment.PAPER,
                    CURRENT_EXPOSURE,
                    or_(
                        paper_positions.c.position_id.is_(None),
                        positions.c.quantity.is_distinct_from(
                            cast(paper_positions.c.details["quantity"].astext, Numeric)
                        ),
                        positions.c.closed_at.is_(None).is_distinct_from(
                            paper_positions.c.active
                        ),
                    ),
                )
            )
        )
    )
    inventory = [state for _, _, state in await holdings(db)]
    open_count, unresolved = (
        await db.execute(
            select(
                select(func.count())
                .select_from(positions)
                .where(
                    positions.c.environment == Environment.PAPER,
                    CURRENT_EXPOSURE,
                    positions.c.closed_at.is_(None),
                )
                .scalar_subquery(),
                select(func.count())
                .select_from(orders)
                .where(
                    orders.c.environment == Environment.PAPER,
                    OPEN_ORDERS,
                )
                .scalar_subquery(),
            )
        )
    ).one()
    active = sum(state.dust is None for state in inventory)
    day, week = loss_windows(now)
    day_start = datetime.combine(day, time.min, MANILA)
    week_start = datetime.combine(week, time.min, MANILA)
    daily, weekly = (
        await db.execute(
            select(
                func.sum(paper_journal.c.net_pnl).filter(
                    paper_journal.c.created_at >= day_start
                ),
                func.sum(paper_journal.c.net_pnl),
            ).where(
                paper_journal.c.environment == Environment.PAPER,
                paper_journal.c.created_at >= week_start,
                paper_journal.c.created_at <= now,
                paper_journal.c.net_pnl.is_not(None),
            )
        )
    ).one()
    with localcontext(RISK_CONTEXT):
        equity, current = equity_mark(wallet, inventory, now, policy)
        adjusted = equity - (wallet.funded - wallet.opening)
        reinvested = (wallet.gains * policy.reinvestment).quantize(
            MONEY_STEP, rounding=ROUND_FLOOR
        )
        exposure: dict[str, Decimal] = {}
        for state in inventory:
            exposure[state.symbol] = exposure.get(state.symbol, ZERO) + state.quantity
        result = Account(
            environment=Environment.PAPER,
            source="paper_ledger",
            revision=f"paper-ledger:{revision}:{day}",
            observed_at=now,
            expires_at=min(
                next_loss_boundary(now),
                now + WORKER_STALE_AFTER,
                *(
                    row.mark_at + BOOK_AGE
                    for row in inventory
                    if row.mark_at is not None
                ),
            ),
            reconciled=integrity
            and current
            and active == open_count
            and unresolved == 0
            and wallet.reserved == 0,
            free_usdt=wallet.free,
            net_deposits=wallet.funded,
            realized_gains=wallet.gains,
            realized_losses=wallet.losses,
            reinvested_profit=reinvested,
            withdrawable_profit=wallet.gains - reinvested,
            equity=equity,
            adjusted_equity=adjusted,
            high_water_equity=max(wallet.high_water, adjusted)
            if current
            else wallet.high_water,
            day=day,
            week=week,
            daily_net=daily or ZERO,
            weekly_net=weekly or ZERO,
            open_positions=open_count,
            unresolved_entries=unresolved,
            entry_fee_bps=policy.fee_bps,
            exit_fee_bps=policy.fee_bps,
            open_symbol_orders=0,
            open_exchange_orders=0,
            symbol_exposure=ZERO,
        )
    return result, exposure if integrity else {}, integrity
