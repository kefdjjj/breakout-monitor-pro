from datetime import datetime
import pandas as pd

from tsq_option import OptionPremiumBars, calculate_tsq, parse_historical_candles, select_atm_contract


def test_select_atm_contract_chooses_nearest_side():
    df = pd.DataFrame([
        {"strike": 25000, "side": "CE", "ltp": 100, "security_id": "1", "volume": 10},
        {"strike": 25100, "side": "CE", "ltp": 90, "security_id": "2", "volume": 20},
        {"strike": 25000, "side": "PE", "ltp": 100, "security_id": "3", "volume": 10},
    ])
    assert select_atm_contract(df, 25040, "CE")["security_id"] == "1"
    assert select_atm_contract(df, 25040, "PE")["security_id"] == "3"


def test_option_snapshot_bar_closes_on_minute_change():
    b = OptionPremiumBars()
    b.update_snapshot(100, "2026-12-04T10:00:05+05:30")
    b.update_snapshot(102, "2026-12-04T10:00:40+05:30")
    closed = b.update_snapshot(101, "2026-12-04T10:01:02+05:30")
    assert closed["open"] == 100
    assert closed["high"] == 102
    assert closed["low"] == 100
    assert closed["close"] == 102
    assert closed["volume"] == 2


def test_calculate_tsq_returns_metrics_for_sufficient_bars():
    rows = []
    for i in range(260):
        c = 100 + i * 0.1 + (0.8 if i % 2 else -0.8)
        rows.append({"time": pd.Timestamp("2026-12-01", tz="Asia/Kolkata") + pd.Timedelta(minutes=i),
                     "open": c - 0.2, "high": c + 0.6, "low": c - 0.6, "close": c, "volume": 100})
    out = calculate_tsq(pd.DataFrame(rows))
    assert out["ready"] is True
    assert out["bars"] == 260
    assert "pearson_r" in out
    assert out["signal"] in ("WAIT", "BUY OPTION", "EXIT / BEARISH WARNING")


def test_parse_historical_candles_excludes_current_minute():
    now = datetime.fromisoformat("2026-12-04T10:02:30+05:30")
    raw = {
        "timestamp": ["2026-12-04T10:00:00+05:30", "2026-12-04T10:01:00+05:30", "2026-12-04T10:02:00+05:30"],
        "open": [10, 11, 12], "high": [11, 12, 13], "low": [9, 10, 11], "close": [10.5, 11.5, 12.5],
        "volume": [100, 120, 90]
    }
    df = parse_historical_candles(raw, now=now)
    assert len(df) == 2
    assert list(df.close) == [10.5, 11.5]
