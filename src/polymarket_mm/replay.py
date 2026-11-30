"""Event-time replay of an explicit, normalized, single-token research session."""

from __future__ import annotations

import json
from bisect import bisect_left
from datetime import datetime, timedelta
from decimal import ROUND_DOWN, Decimal, DecimalException
from pathlib import Path
from typing import Any, cast

from polymarket_mm.book.order_book import OrderBook
from polymarket_mm.evaluation import side_adjusted_markout
from polymarket_mm.features import FeatureEngine
from polymarket_mm.models import Level, Side
from polymarket_mm.persistence import write_run_artifacts
from polymarket_mm.portfolio import Portfolio
from polymarket_mm.simulation import PaperExchange
from polymarket_mm.strategy import make_quote


def _tick_size(value: object) -> Decimal:
    tick = Decimal(str(value))
    if not tick.is_finite() or not 0 < tick < Decimal("0.5"):
        raise ValueError("invalid tick size")
    return tick


def _book_levels(value: Any) -> list[Level]:
    if not isinstance(value, list):
        raise ValueError("book levels must be an array of [price, size] pairs")
    levels = []
    for pair in value:
        if not isinstance(pair, list) or len(pair) != 2:
            raise ValueError("book levels must be an array of [price, size] pairs")
        levels.append(Level(Decimal(str(pair[0])), Decimal(str(pair[1]))))
    return levels


def replay_session(
    session: Path,
    strategy: str,
    starting_capital: Decimal,
    output: Path,
    fee_bps: Decimal = Decimal("0"),
) -> dict[str, object]:
    if not starting_capital.is_finite() or starting_capital <= 0:
        raise ValueError("starting_capital must be finite and positive")
    if not fee_bps.is_finite() or not 0 <= fee_bps <= 10000:
        raise ValueError("fee_bps must be finite and between zero and 10000")
    if strategy not in {"baseline", "inventory-aware"}:
        raise ValueError("unknown strategy")
    book: OrderBook | None = None
    exchange, portfolio, features = PaperExchange(), Portfolio(starting_capital), FeatureEngine()
    midpoints: list[tuple[datetime, Decimal]] = []
    last_time: datetime | None = None
    peak, drawdown, fees = starting_capital, Decimal("0"), Decimal("0")
    fee_rate = fee_bps / Decimal("10000")
    event_count = updates = incomplete_updates = skipped_trades = 0
    has_snapshot = False
    with session.open("rb") as handle:
        for line_number, raw_line in enumerate(handle, start=1):
            try:
                line = raw_line.decode("utf-8-sig" if line_number == 1 else "utf-8")
                if not line.strip():
                    continue
                event = json.loads(line)
                if not isinstance(event, dict):
                    raise ValueError("event must be a JSON object")
                event_count += 1
                token_id = event["token_id"]
                if type(token_id) not in (str, int) or not str(token_id).strip():
                    raise ValueError("token_id must be a nonempty token identifier")
                token = str(token_id)
                if book is None:
                    book = OrderBook(token)
                elif token != book.state.token_id:
                    raise ValueError(
                        "replay supports one token per session; split multi-token recordings"
                    )
                timestamp = datetime.fromisoformat(str(event["timestamp"]).replace("Z", "+00:00"))
                if timestamp.tzinfo is None or (last_time is not None and timestamp < last_time):
                    raise ValueError("events require timezone-aware, nondecreasing timestamps")
                last_time = timestamp
                kind = event.get("type")
                if kind == "book":
                    book.apply_snapshot(
                        _book_levels(event["bids"]),
                        _book_levels(event["asks"]),
                        timestamp,
                        tick_size=_tick_size(event.get("tick_size", book.state.tick_size)),
                    )
                    has_snapshot = True
                elif kind == "change":
                    if not has_snapshot:
                        raise ValueError("a book snapshot must precede price changes")
                    if not isinstance(event["side"], str):
                        raise ValueError("order-book side must be a string")
                    book.apply_change(
                        event["side"],
                        Decimal(str(event["price"])),
                        Decimal(str(event["size"])),
                        timestamp,
                    )
                elif kind == "trade":
                    if not has_snapshot:
                        raise ValueError("a book snapshot must precede trades")
                    if event.get("side_semantics", "aggressor") != "aggressor":
                        raise ValueError(
                            "trade side must be confirmed as aggressor direction before replay"
                        )
                    fills = exchange.consume_trade(
                        token,
                        cast(Side, event["side"]),
                        Decimal(str(event["price"])),
                        Decimal(str(event["size"])),
                        timestamp,
                    )
                    if book.state.midpoint is None:
                        skipped_trades += 1
                    for fill in fills:
                        portfolio.apply_fill(fill)
                        fee = fill.price * fill.size * fee_bps / Decimal("10000")
                        portfolio.cash -= fee
                        fees += fee
                elif kind == "tick_size_change":
                    book.state.tick_size = _tick_size(event["tick_size"])
                else:
                    raise ValueError("unsupported event type; normalize SDK events before replay")

                best_bid, best_ask = book.state.best_bid, book.state.best_ask
                if kind != "trade":
                    updates += 1
                if best_bid is None or best_ask is None:
                    if has_snapshot and kind != "trade":
                        incomplete_updates += 1
                        exchange.cancel_open_orders(token)
                    continue

                midpoint = (best_bid + best_ask) / 2
                midpoints.append((timestamp, midpoint))
                if kind != "trade":
                    current = features.calculate(book)
                    assert current is not None
                    quote = make_quote(
                        token,
                        current,
                        portfolio.inventory,
                        book.state.tick_size,
                        # Five cents of skew at the 100 share inventory limit.
                        inventory_coefficient=Decimal("0.0005")
                        if strategy == "inventory-aware"
                        else Decimal("0"),
                        fair_value_mode="microprice"
                        if strategy == "inventory-aware"
                        else "midpoint",
                    )
                    # A passive-only simulator must not pretend a marketable quote rests.
                    buy_size = min(
                        quote.size,
                        max(Decimal("0"), Decimal("100") - portfolio.inventory),
                        portfolio.cash / (quote.bid * (1 + fee_rate)),
                    ).quantize(Decimal("0.0001"), rounding=ROUND_DOWN)
                    sell_size = min(quote.size, portfolio.inventory)
                    if quote.bid >= best_ask:
                        buy_size = Decimal("0")
                    if quote.ask <= best_bid:
                        sell_size = Decimal("0")
                    exchange.reconcile(
                        quote,
                        book.state.bids.get(quote.bid, Decimal("0")),
                        book.state.asks.get(quote.ask, Decimal("0")),
                        buy_size,
                        sell_size,
                        timestamp,
                    )
                value = portfolio.marked_value(midpoint)
                peak = max(peak, value)
                drawdown = max(drawdown, (peak - value) / peak)
            except KeyError as exc:
                raise ValueError(
                    f"{session.name}:{line_number}: missing event field {exc}"
                ) from exc
            except DecimalException as exc:
                raise ValueError(f"{session.name}:{line_number}: invalid numeric value") from exc
            except UnicodeDecodeError as exc:
                raise ValueError(f"{session.name}:{line_number}: event must be UTF-8 JSON") from exc
            except ValueError as exc:
                raise ValueError(f"{session.name}:{line_number}: {exc}") from exc

    if not event_count:
        raise ValueError(f"{session.name}: session is empty")
    if not midpoints:
        raise ValueError(f"{session.name}: session contains no two-sided order book")
    ending_mark_time, ending_midpoint = midpoints[-1]
    markouts: dict[str, str | None] = {}
    midpoint_times = [time for time, _ in midpoints]
    for horizon in (5, 30, 60, 300):
        values = []
        for fill in exchange.fills:
            index = bisect_left(midpoint_times, fill.timestamp + timedelta(seconds=horizon))
            future = midpoints[index][1] if index < len(midpoints) else None
            if future is not None:
                values.append(side_adjusted_markout(fill, future))
        markouts[f"mean_{horizon}s_markout"] = (
            str(sum(values, Decimal("0")) / len(values)) if values else None
        )
    filled_orders = len({fill.order_id for fill in exchange.fills})
    metrics: dict[str, object] = {
        "markets_monitored": 1,
        "replayed_events": event_count,
        "order_book_updates": updates,
        "incomplete_book_updates": incomplete_updates,
        "trades_skipped_incomplete_book": skipped_trades,
        "ending_mark_timestamp": ending_mark_time.isoformat(),
        "simulated_orders": len(exchange.orders),
        "simulated_fills": len(exchange.fills),
        "filled_orders": filled_orders,
        "fill_rate": filled_orders / len(exchange.orders) if exchange.orders else 0.0,
        "realized_pnl_before_fees": str(portfolio.realized_pnl),
        "unrealized_pnl": str(portfolio.unrealized_pnl(ending_midpoint)),
        "paper_return": str(portfolio.return_on_starting_capital(ending_midpoint)),
        "max_drawdown_fraction": str(drawdown),
        "max_inventory": str(portfolio.max_inventory),
        "ending_inventory": str(portfolio.inventory),
        "ending_cash": str(portfolio.cash),
        "inventory_limit": "100",
        "fees": str(fees),
        "fee_bps_assumption": str(fee_bps),
        "strategy": strategy,
        "data_source": "normalized session replay; synthetic unless provenance independently verified",
        "session_file": session.name,
        **markouts,
    }
    write_run_artifacts(
        output,
        metrics,
        "# Paper session replay\n\n```json\n" + json.dumps(metrics, indent=2) + "\n```\n",
    )
    return metrics
