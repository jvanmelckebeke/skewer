"""Fetch a chain, decide what to keep, solve IV, persist.

The one place the capture policy is enforced. Reading top to bottom gives the
whole collection story:

    fetch full chain (one request)
      -> register any newly listed contracts
      -> select which contracts this tick persists (cadence)
      -> solve IV on the survivors
      -> upsert quotes + the underlying's spot

The end-of-day path is the same function with ``full=True``, which bypasses
cadence selection so every contract — LEAPS included — gets exactly one settled
row per session, and additionally writes open interest to the daily table.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, timezone

import numpy as np
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.domain.cadence import floor_to_slot, should_persist
from app.domain.venue import ExerciseStyle, Venue, spec_for
from app.repositories.contract_repo import ContractRepository
from app.repositories.quote_repo import QuoteRepository
from app.repositories.underlying_repo import UnderlyingRepository
from app.services.compute.bs import CALL, PUT
from app.services.compute.dividends import (
    implied_yield_by_expiry,
    representative_yield,
    yield_per_contract,
)
from app.services.compute.iv import IVStatus, implied_vol, mid_price
from app.services.ibkr.venues import IBKR_VENUES
from app.services.market_calendar import is_market_open, local_now, previous_session
from app.services.option_providers import ChainUnavailable, RawChain, for_venue, intraday_for
from app.services.option_providers.ibkr import IbkrOptionProvider

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class SyncResult:
    """What one underlying's poll actually did — the unit the jobs log."""

    symbol: str
    fetched: int
    persisted: int
    new_contracts: int
    iv_solved: int
    daily_rows: int
    slot: datetime | None
    skipped_reason: str | None = None


async def sync_underlying(
    db: AsyncSession,
    underlying_id: int,
    symbol: str,
    dividend_yield: float = 0.0,
    full: bool = False,
    now: datetime | None = None,
    venue: Venue = Venue.OCC,
    venue_product: str | None = None,
    imply_dividends: bool = True,
    catalog_only: bool = False,
    ibkr_con_id: int | None = None,
    poll_started: datetime | None = None,
) -> SyncResult:
    """Poll one underlying and persist the selected slice of its chain.

    ``venue`` picks the provider. It is a per-underlying property rather than
    a global setting because NVDA and BMW.DE are polled in the same cycle from
    different feeds.

    An intraday poll of a venue with a separate intraday feed (Eurex, with
    IBKR configured) goes there when the underlying has an IBKR conId;
    ``poll_started`` is when the whole poll began, which is what its rows are
    stamped from. Everything else, and the EOD snapshot, uses the venue's
    chain provider as before.
    """
    now = now or datetime.now(tz=timezone.utc)
    intraday = None if (full or catalog_only) else intraday_for(venue)
    if intraday is not None and ibkr_con_id is not None:
        return await _sync_subset(
            db,
            underlying_id,
            symbol,
            dividend_yield,
            venue,
            venue_product,
            ibkr_con_id,
            intraday,
            poll_started or now,
            imply_dividends,
        )
    provider = for_venue(venue)

    try:
        # Only the venues whose product code differs from the ticker need the
        # hint, and only their providers accept it.
        if venue_product and venue is not Venue.OCC:
            chain = await provider.fetch_chain(symbol, product=venue_product)
        else:
            chain = await provider.fetch_chain(symbol)
    except ChainUnavailable:
        return SyncResult(symbol, 0, 0, 0, 0, 0, None, skipped_reason="no_chain")
    except Exception:
        logger.warning("Chain fetch failed for %s", symbol, exc_info=True)
        return SyncResult(symbol, 0, 0, 0, 0, 0, None, skipped_reason="fetch_failed")

    if not chain.quotes:
        return SyncResult(symbol, 0, 0, 0, 0, 0, None, skipped_reason="empty_chain")

    # A settlement-only feed has no intraday shape to sample: there is exactly
    # one observation per contract per session, so cadence selection has
    # nothing to choose between and would drop most of the chain for no
    # reason. Every poll of such a venue is therefore a full one — and lands
    # in the session's own slot, so polling it repeatedly rewrites one
    # cross-section rather than accumulating copies. See ``_slot_for``.
    if not provider.intraday:
        full = True

    return await persist_chain(
        db,
        underlying_id,
        chain,
        dividend_yield,
        full=full,
        now=now,
        settled=not provider.intraday,
        imply_dividends=imply_dividends,
        catalog_only=catalog_only,
    )


async def _sync_subset(
    db: AsyncSession,
    underlying_id: int,
    symbol: str,
    dividend_yield: float,
    venue: Venue,
    venue_product: str | None,
    under_con_id: int,
    provider: IbkrOptionProvider,
    started: datetime,
    imply_dividends: bool,
) -> SyncResult:
    """An intraday poll through a per-contract feed (IBKR).

    The cadence selection happens *before* the fetch here, because every
    contract is a separate request against a shared line budget. The whole
    poll is stamped ``floor(started - feed_delay)``: a delayed feed shows the
    book as it was, and the slot is when that was. Coarse buckets are
    staggered by expiry so each slot carries a similar number of requests.
    """
    base = settings.base_poll_minutes
    slot = floor_to_slot(started - spec_for(venue).feed_delay, base)
    today = slot.date()
    mapped = IBKR_VENUES[venue].product_for(symbol, venue_product)
    if mapped is None:
        return SyncResult(symbol, 0, 0, 0, 0, 0, None, skipped_reason="no_ibkr_exchange")
    _exchange, root = mapped
    candidates = await ContractRepository(db).quotable(underlying_id, root, today)
    due = [c for c in candidates if should_persist(c.ref.dte(today), slot, base, stagger=c.ref.expiration)]
    if not due:
        return SyncResult(symbol, 0, 0, 0, 0, 0, slot)

    try:
        chain = await provider.fetch_subset(symbol, under_con_id, due, slot, base)
    except Exception:
        logger.warning("IBKR fetch failed for %s", symbol, exc_info=True)
        return SyncResult(symbol, 0, 0, 0, 0, 0, None, skipped_reason="fetch_failed")
    if not chain.quotes:
        return SyncResult(symbol, len(due), 0, 0, 0, 0, None, skipped_reason="empty_chain")

    return await persist_chain(
        db,
        underlying_id,
        chain,
        dividend_yield,
        full=False,
        now=slot,
        imply_dividends=imply_dividends,
        register=False,
        staggered=True,
    )


async def persist_chain(
    db: AsyncSession,
    underlying_id: int,
    chain: RawChain,
    dividend_yield: float = 0.0,
    full: bool = False,
    now: datetime | None = None,
    settled: bool = False,
    imply_dividends: bool = True,
    catalog_only: bool = False,
    register: bool = True,
    staggered: bool = False,
) -> SyncResult:
    """Persist an already-fetched chain. Split out so it is testable without
    touching the network — the fetch is the only impure part above.

    ``settled`` says the chain is a settlement cross-section rather than a
    live one, which decides the slot it lands in. It is passed in rather than
    read off the provider registry so this stays a pure function of its
    arguments.

    ``imply_dividends`` is off when a human has set the yield by hand. That is
    the same provenance rule fibenchi applies to asset type and currency: a
    measurement never overwrites a stated value.

    ``catalog_only`` registers what exists and stores no prices. It is the
    mode the weekend catalogue refresh needs: a closed market still lists new
    expirations, but its book is yesterday's, frozen, and mostly zero-bid.

    ``register=False`` is for quotes of contracts that are already stored
    (their refs carry ids): nothing is upserted and ``last_seen_at`` is left
    alone, because a quote feed is not the venue's catalog. ``staggered``
    must match how the contracts were chosen; see ``should_persist``."""
    now = now or datetime.now(tz=timezone.utc)
    slot = _slot_for(chain, now, settled)
    today = slot.date()

    contract_repo = ContractRepository(db)
    quote_repo = QuoteRepository(db)

    # 1. Register contracts. Every contract in the response is registered, even
    #    ones this tick will not quote — the dimension table is the catalogue
    #    of what exists, independent of sampling.
    if register:
        before = await contract_repo.count_for(underlying_id)
        ids = await contract_repo.upsert_many(underlying_id, chain.quotes, seen_at=now)
        after = await contract_repo.count_for(underlying_id)
    else:
        ids = {q.ref.symbol: q.ref.id for q in chain.quotes if q.ref.id is not None}
        before = after = 0

    # 1a. The catalogue path stops here. Everything below stores prices, and
    #     off-session there are no prices to store — only a stale book that
    #     would land as a one-slot phantom session every read then has to
    #     reason around. ``slot`` is None because nothing was observed, which
    #     also keeps the run from touching ``last_polled_at``.
    if catalog_only:
        return SyncResult(chain.symbol, len(chain.quotes), 0, after - before, 0, 0, None)

    # 2. Cadence selection. The EOD snapshot takes everything; an intraday tick
    #    takes only the buckets whose slot this is.
    if full:
        selected = [q for q in chain.quotes if q.ref.expiration >= today]
    else:
        selected = [
            q
            for q in chain.quotes
            if should_persist(
                q.ref.dte(today),
                slot,
                settings.base_poll_minutes,
                stagger=q.ref.expiration if staggered else None,
            )
        ]

    if not selected:
        return SyncResult(chain.symbol, len(chain.quotes), 0, after - before, 0, 0, slot)

    # 3. Solve IV on the survivors, in one vectorised pass.
    spot = chain.spot
    mark = _marks(selected)

    if _currency_mismatch(chain):
        # Refuse rather than convert. The strikes are in the option's
        # currency and the spot is in another, so every moneyness is wrong by
        # the exchange rate and the solver answers anyway: COPA.MI implied an
        # ATM vol of 300% against a spot 8 points low, which is the failure
        # mode this codebase cares most about, a plausible number rather than
        # a missing one. Converting would need an FX rate skewer does not
        # collect, at the settlement instant, and would have to be recorded
        # alongside the quote to be auditable later.
        iv = np.full(len(selected), np.nan)
        iv_status = np.full(len(selected), IVStatus.FX_MISMATCH, dtype=object)
        logger.warning(
            "%s: options settle in %s but the spot is quoted in %s; storing quotes unpriced",
            chain.symbol,
            chain.currency,
            chain.spot_currency,
        )
    elif spot is None or spot <= 0:
        # No spot means no pricing basis at all. The quotes are still worth
        # storing — they are the market's prices and are not retroactively
        # recoverable — but nothing derived from them can be computed, and
        # marking that explicitly beats writing a NULL that looks like any
        # other NULL.
        iv = np.full(len(selected), np.nan)
        iv_status = np.full(len(selected), IVStatus.NO_QUOTE, dtype=object)
        logger.warning("%s: no spot in chain response; storing quotes without IV", chain.symbol)
    else:
        strike = np.array([q.ref.strike for q in selected])
        # Tenor is measured from the slot, not from the wall clock. For an
        # intraday poll they are the same instant to within one cadence step.
        # For a settlement chain they differ by a day, and measuring from now
        # would shorten every contract's life by that day while the row it
        # produces claims to have been observed at yesterday's close.
        tenor = np.array([q.ref.year_fraction(slot) for q in selected])
        phi = np.array([CALL if q.ref.right.value == "call" else PUT for q in selected])
        # Both venues list American-style equity options, and the European
        # price is a strict lower bound on an American one, so solving with
        # the wrong model biases every volatility it produces. Eurex publishes
        # the style per contract and lists both on the same underlying.
        american = np.array([q.ref.exercise_style is ExerciseStyle.AMERICAN for q in selected], dtype=bool)

        # The yield is measured off the *whole* fetched chain, not off
        # `selected`. Cadence selection is by tenor bucket, so an intraday
        # tick often contains nothing but contracts inside a week — exactly
        # the ones parity refuses to answer for. Measuring on the subset would
        # mean the yield were only ever available on the slots that need it
        # least.
        by_expiry = {}
        if imply_dividends:
            by_expiry = implied_yield_by_expiry(
                spot,
                np.array([q.ref.strike for q in chain.quotes]),
                np.array([q.ref.year_fraction(slot) for q in chain.quotes]),
                np.array([q.ref.right.value == "call" for q in chain.quotes]),
                _marks(chain.quotes),
                settings.risk_free_rate,
            )
        q_used = yield_per_contract(by_expiry, tenor, dividend_yield)

        res = implied_vol(
            mark,
            spot,
            strike,
            tenor,
            settings.risk_free_rate,
            q_used,
            phi,
            american=american,
        )
        iv, iv_status = res.iv, res.status

        # Write the measurement back so the read path prices against it too:
        # `chain_service` builds its greeks from `underlyings.dividend_yield`,
        # so leaving it at zero here would fix the stored IV and leave every
        # delta on the chain page disagreeing with it.
        measured = representative_yield(by_expiry)
        if measured is not None:
            await UnderlyingRepository(db).set_implied_yield(underlying_id, measured)

    def _f(value):
        """NaN -> None at the DB boundary. NaN is a float and would happily
        insert as one, producing a column where 'unknown' and 'not a number'
        are indistinguishable to every future query."""
        return None if value is None or not np.isfinite(value) else float(value)

    rows = []
    for i, q in enumerate(selected):
        cid = ids.get(q.ref.symbol)
        if cid is None:
            continue
        rows.append(
            {
                "contract_id": cid,
                "ts": slot,
                "bid": q.bid,
                "ask": q.ask,
                "mark": _f(mark[i]),
                "last": q.last,
                "last_trade_at": q.last_trade_at,
                "volume": q.volume,
                "spot": spot,
                "iv": _f(iv[i]),
                "iv_provider": q.iv_provider,
                "iv_status": str(iv_status[i]),
            }
        )

    persisted = await quote_repo.upsert_quotes(rows)

    # 4. The underlying's own spot tick, on the same grid.
    if spot is not None and spot > 0:
        await quote_repo.upsert_underlying_quote(
            {
                "underlying_id": underlying_id,
                "ts": slot,
                "price": spot,
                "bid": chain.bid,
                "ask": chain.ask,
                "previous_close": chain.previous_close,
                "market_state": chain.market_state,
            }
        )

    # 5. Open interest, only on the EOD pass — it changes once a day, so
    #    writing it per tick would store the same integer ~78 times a session.
    daily_rows = 0
    if full:
        session_date = chain.session_date or today
        daily_rows = await _write_daily(quote_repo, selected, ids, mark, iv, spot, session_date, now)

    solved = int(np.isfinite(iv).sum())
    return SyncResult(
        symbol=chain.symbol,
        fetched=len(chain.quotes),
        persisted=persisted,
        new_contracts=after - before,
        iv_solved=solved,
        daily_rows=daily_rows,
        slot=slot,
    )


def _currency_mismatch(chain: RawChain) -> bool:
    """Whether the chain's strikes and its spot are on the same scale.

    Eurex composes two feeds: Deutsche Boerse publishes the option product
    and its currency, Yahoo supplies the spot the surface is measured
    against. Nothing makes them agree. The Eurex product COPA is an option on
    WisdomTree Copper settling in USD, while Yahoo's COPA.MI is the Milan
    listing in EUR.

    A provider that cannot name its spot's currency reports None, and that is
    read as agreement. Refusing on "unknown" would silently unprice every
    venue that does not answer the question, which is a worse failure than
    the one being guarded against.
    """
    if not chain.currency or not chain.spot_currency:
        return False
    return chain.currency.strip().upper() != chain.spot_currency.strip().upper()


def _marks(quotes: list) -> np.ndarray:
    """The price each contract is valued at, or NaN where there is none.

    Falls back to the exchange's official settlement where there is no
    two-sided quote to take a mid from. This is *not* a relaxation of the
    zero-bid rule — that rule exists because Yahoo's 0.0 means "nobody is
    quoting", and a settlement price means the opposite: it is the venue's
    considered valuation, struck against the closing auction. Eurex's free
    feed publishes nothing but settlements, so without this a European chain
    would store no marks and solve no IV at all.
    """
    bid = np.array([q.bid if q.bid is not None else np.nan for q in quotes])
    ask = np.array([q.ask if q.ask is not None else np.nan for q in quotes])
    settlement = np.array([q.settlement if q.settlement is not None else np.nan for q in quotes])
    mark = mid_price(bid, ask)
    return np.where(np.isfinite(mark), mark, settlement)


def _slot_for(chain: RawChain, now: datetime, settled: bool) -> datetime:
    """The instant a chain's rows are stamped with.

    For an intraday feed that is the current cadence slot: the poll is the
    observation. For a settlement-only feed it is the close of the session the
    settlements were struck at, which is what makes re-polling idempotent —
    ``(contract_id, ts)`` is the natural key, so the second poll of the day
    updates the same cross-section instead of appending a copy of it. Before
    this, one EURO STOXX 50 chain wrote 7,364 identical rows into each of ~78
    slots a day.

    It is also the honest timestamp. A settlement is a real simultaneous
    cross-section, but the moment it was taken is yesterday's close, not now,
    and every read in the app treats ``ts`` as when the prices were observed.
    """
    if not settled:
        return floor_to_slot(now, settings.base_poll_minutes)

    if chain.session_date is None:
        # Nothing to anchor to. The quotes are still worth keeping, so fall
        # back rather than dropping the poll — but say so, because this slot
        # is the one case where ts does not mean what it claims.
        logger.warning(
            "%s: settlement chain carries no session date; stamping it with the current slot",
            chain.symbol,
        )
        return floor_to_slot(now, settings.base_poll_minutes)

    spec = spec_for(chain.venue)
    close = datetime.combine(chain.session_date, spec.session_close, tzinfo=spec.expiry_tz)
    return floor_to_slot(close.astimezone(timezone.utc), settings.base_poll_minutes)


async def _write_daily(
    quote_repo: QuoteRepository,
    selected: list,
    ids: dict[str, int],
    mark: np.ndarray,
    iv: np.ndarray,
    spot: float | None,
    session_date: date,
    now: datetime,
) -> int:
    """Write the settled per-session row for each contract."""

    def _f(value):
        return None if value is None or not np.isfinite(value) else float(value)

    rows = []
    for i, q in enumerate(selected):
        cid = ids.get(q.ref.symbol)
        if cid is None:
            continue
        rows.append(
            {
                "contract_id": cid,
                "session_date": session_date,
                "open_interest": q.open_interest,
                "volume": q.volume,
                "close_bid": q.bid,
                "close_ask": q.ask,
                "close_mark": _f(mark[i]),
                "close_last": q.last,
                "close_spot": spot,
                "close_iv": _f(iv[i]),
                "close_iv_provider": q.iv_provider,
                "captured_at": now,
            }
        )
    return await quote_repo.upsert_daily(rows)


def _venue_due(venue: Venue | str, full: bool, now: datetime) -> bool:
    """Whether ``venue`` is due for this run.

    Intraday, its feed must be showing an open session. For the EOD snapshot
    it must have had a session on its own local date: a US holiday is not a
    German one, and the reverse.
    """
    venue = Venue(venue)
    if full:
        today = local_now(now, venue).date()
        return previous_session(today, venue) == today
    return is_market_open(now, venue)


async def sync_all(
    db: AsyncSession,
    full: bool = False,
    now: datetime | None = None,
    catalog_only: bool = False,
    only_due: bool = False,
) -> list[SyncResult]:
    """Poll every active underlying.

    Each underlying is isolated: a failure logs, rolls back its own partial
    work, and the loop continues. One bad ticker must never cost the portfolio
    a collection cycle — the same guarantee fibenchi's ``_persist_symbol``
    provides for its nightly refresh.

    ``only_due`` skips underlyings whose venue is not trading, judged per
    venue (see :func:`_venue_due`). The scheduled jobs pass it; NVDA and
    BMW.DE share a cycle but not a session.
    """
    # When the collector last spoke to the feed, which is not the slot the
    # rows landed in: a settlement chain is stamped with the session it was
    # struck at, so reading freshness off the slot would report every European
    # name as a day stale the moment it was polled.
    polled_at = now or datetime.now(tz=timezone.utc)

    underlyings = await UnderlyingRepository(db).list_active()
    if not underlyings:
        return []

    # Snapshot the scalars while the rows are live: the loop below commits and
    # may roll back, and either expires every ORM instance in the session.
    targets = [
        (
            u.id,
            u.symbol,
            float(u.dividend_yield or 0.0),
            u.venue,
            u.venue_product,
            bool(u.dividend_yield_is_manual),
            u.ibkr_con_id,
        )
        for u in underlyings
    ]
    if only_due and not catalog_only:
        due = {v: _venue_due(v, full, polled_at) for v in {t[3] for t in targets}}
        targets = [t for t in targets if due[t[3]]]

    results = []
    for uid, symbol, div, venue, venue_product, manual_div, ibkr_con_id in targets:
        try:
            result = await sync_underlying(
                db,
                uid,
                symbol,
                div,
                full=full,
                now=now,
                venue=venue,
                venue_product=venue_product,
                imply_dividends=not manual_div,
                catalog_only=catalog_only,
                ibkr_con_id=ibkr_con_id,
                poll_started=polled_at,
            )
        except Exception:
            logger.warning("Chain sync failed for %s; skipping", symbol, exc_info=True)
            await db.rollback()
            continue
        results.append(result)
        try:
            repo = UnderlyingRepository(db)
            if result.slot is not None:
                await repo.mark_polled(uid, polled_at)
            if full and result.daily_rows:
                await repo.mark_eod(uid, (result.slot or datetime.now(tz=timezone.utc)).date())
        except Exception:
            logger.warning("Failed to update freshness markers for %s", symbol, exc_info=True)
            await db.rollback()
    return results
