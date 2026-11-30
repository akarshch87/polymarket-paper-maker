import json
import sys
from decimal import Decimal
from pathlib import Path

import pytest

from polymarket_mm.cli.main import main
from polymarket_mm.replay import replay_session


def event(kind, second, **fields):
    return {
        "type": kind,
        "token_id": "yes",
        "timestamp": f"2026-01-01T00:00:{second:02}Z",
        **fields,
    }


def snapshot(second):
    return event("book", second, bids=[["0.48", "1"]], asks=[["0.52", "1"]])


def trade(second):
    return event("trade", second, side="SELL", price="0.48", size="5")


def test_replay_cancels_quotes_during_incomplete_book_and_resumes(tmp_path: Path):
    session = tmp_path / "session.jsonl"
    rows = [
        snapshot(0),
        event("change", 1, side="SELL", price="0.52", size="0"),
        trade(2),
        event("change", 3, side="SELL", price="0.52", size="1"),
        trade(4),
        event("change", 5, side="SELL", price="0.52", size="0"),
    ]
    session.write_text("\n".join(json.dumps(row) for row in rows), encoding="utf-8")
    metrics = replay_session(session, "baseline", Decimal("100"), tmp_path / "run")
    assert metrics["replayed_events"] == 6
    assert metrics["order_book_updates"] == 4
    assert metrics["incomplete_book_updates"] == 2
    assert metrics["trades_skipped_incomplete_book"] == 1
    assert metrics["ending_mark_timestamp"] == "2026-01-01T00:00:04+00:00"
    assert metrics["simulated_orders"] == 2
    assert metrics["simulated_fills"] == 1
    assert Decimal(str(metrics["ending_inventory"])) == Decimal("4")


@pytest.mark.parametrize(
    ("invalid_line", "message"),
    [
        ("{broken", "Expecting property name"),
        ("[]", "JSON object"),
        (json.dumps({"type": "book"}), "token_id"),
        (json.dumps(event("change", 1, side="SELL", price="0.52", size="Infinity")), "finite"),
        (json.dumps(event("trade", 1, side="SELL", price="0.48", size="NaN")), "nonnegative size"),
        (json.dumps(event("book", 1, bids=["48"], asks=[])), "array of"),
    ],
)
def test_replay_reports_physical_line_and_creates_no_artifacts(
    tmp_path: Path, invalid_line, message
):
    session = tmp_path / "events.jsonl"
    session.write_text(json.dumps(snapshot(0)) + "\n\n" + invalid_line, encoding="utf-8-sig")
    output = tmp_path / "run"
    with pytest.raises(ValueError, match=f"events.jsonl:3: .*{message}"):
        replay_session(session, "baseline", Decimal("100"), output)
    assert not output.exists()


def test_cli_reports_invalid_decimal_as_argument_error(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["polymm", "paper", "--starting-capital", "typo"])
    with pytest.raises(SystemExit) as failure:
        main()
    assert failure.value.code == 2
    assert "expected a decimal number" in capsys.readouterr().err


def test_cli_prints_replay_location_without_traceback(tmp_path: Path, monkeypatch, capsys):
    session = tmp_path / "bad.jsonl"
    session.write_text("null\n", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["polymm", "replay", "--session", str(session)])
    with pytest.raises(SystemExit) as failure:
        main()
    assert failure.value.code == 1
    assert capsys.readouterr().err.strip() == "polymm: bad.jsonl:1: event must be a JSON object"
