"""Option-premium adaptation of the user-supplied Trend Stress Quant + HA Engulfing.

Signals are evaluated only on completed one-minute option-premium candles.
Live bars are built from Dhan option-chain REST LTP snapshots (not WebSocket ticks).
"""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import math
import pandas as pd

IST = ZoneInfo("Asia/Kolkata")


def _num(v, default=0.0):
    try:
        x = float(v)
        return x if math.isfinite(x) else default
    except (TypeError, ValueError):
        return default


def select_atm_contract(chain: pd.DataFrame, spot: float, side: str):
    """Choose the closest-to-ATM liquid CE or PE row with a valid Dhan security ID."""
    if chain is None or chain.empty or side not in ("CE", "PE") or spot <= 0:
        return None
    c = chain[(chain["side"] == side) & (chain["ltp"] > 0)].copy()
    c = c[c["security_id"].astype(str).str.len() > 0]
    if c.empty:
        return None
    c["distance"] = (c["strike"] - spot).abs()
    c = c.sort_values(["distance", "volume"], ascending=[True, False])
    return c.iloc[0].to_dict()


def parse_historical_candles(raw: dict, now=None) -> pd.DataFrame:
    """Normalize Dhan intraday response arrays to completed one-minute OHLC candles."""
    now = now or datetime.now(IST)
    timestamps = raw.get("timestamp") or raw.get("start_Time") or raw.get("start_time") or []
    cols = {k: raw.get(k, []) for k in ("open", "high", "low", "close")}
    vols = raw.get("volume") or []
    if not isinstance(timestamps, (list, tuple)):
        return pd.DataFrame(columns=["time", "open", "high", "low", "close", "volume"])
    n = min([len(timestamps)] + [len(cols[k]) for k in cols if isinstance(cols[k], (list, tuple))])
    rows = []
    current_minute = pd.Timestamp(now).replace(second=0, microsecond=0)
    for i in range(n):
        try:
            stamp = timestamps[i]
            ts = datetime.fromtimestamp(float(stamp), IST) if isinstance(stamp, (int, float)) else pd.Timestamp(stamp)
            ts = pd.Timestamp(ts)
            ts = ts.tz_localize(IST) if ts.tzinfo is None else ts.tz_convert(IST)
            ts = ts.replace(second=0, microsecond=0)
            if ts >= current_minute:
                continue
            o, h, l, c = (_num(cols[k][i]) for k in ("open", "high", "low", "close"))
            vol = _num(vols[i]) if isinstance(vols, (list, tuple)) and i < len(vols) else 0.0
            if min(o, h, l, c) <= 0 or h < max(o, c) or l > min(o, c):
                continue
            rows.append({"time": ts, "open": o, "high": h, "low": l, "close": c, "volume": vol, "source": "historical"})
        except (TypeError, ValueError, OverflowError):
            continue
    if not rows:
        return pd.DataFrame(columns=["time", "open", "high", "low", "close", "volume", "source"])
    return pd.DataFrame(rows).drop_duplicates("time").sort_values("time").reset_index(drop=True)


class OptionPremiumBars:
    """Build one-minute OHLC from successive REST option-chain LTP snapshots."""
    def __init__(self, history=None):
        self.bars = [] if history is None or history.empty else history.to_dict("records")
        self.current = None
        self.last_snapshot_minute = None
        self.last_snapshot_price = None

    def update_snapshot(self, price, timestamp):
        price = _num(price)
        if price <= 0:
            return None
        ts = pd.Timestamp(timestamp)
        ts = ts.tz_localize(IST) if ts.tzinfo is None else ts.tz_convert(IST)
        bucket = ts.replace(second=0, microsecond=0)
        closed = None
        if self.current is None:
            self.current = {"time": bucket, "open": price, "high": price, "low": price, "close": price,
                            "volume": 1.0, "source": "live_snapshot"}
        elif bucket > self.current["time"]:
            closed = self.current.copy()
            self.bars.append(closed)
            self.current = {"time": bucket, "open": price, "high": price, "low": price, "close": price,
                            "volume": 1.0, "source": "live_snapshot"}
        elif bucket == self.current["time"]:
            self.current["high"] = max(self.current["high"], price)
            self.current["low"] = min(self.current["low"], price)
            self.current["close"] = price
            self.current["volume"] += 1.0
        self.last_snapshot_minute = bucket
        self.last_snapshot_price = price
        return closed

    def frame(self, include_current=False):
        rows = list(self.bars)
        if include_current and self.current:
            rows.append(self.current.copy())
        if not rows:
            return pd.DataFrame(columns=["time", "open", "high", "low", "close", "volume", "source"])
        return pd.DataFrame(rows).drop_duplicates("time", keep="last").sort_values("time").reset_index(drop=True)


def calculate_tsq(frame: pd.DataFrame, *, trend_len=50, stats_len=20, stress_sigma=2.0,
                  channel_len=50, inner_dev=1.0, outer_dev=2.0, pearson_min=0.5,
                  use_ema_filter=True, ema_len=200, atr_len=14, sl_atr=1.5,
                  rr=(1.0, 2.0, 3.0)):
    """Calculate uploaded TSQ + HA rules on option premium OHLC data."""
    if frame is None or len(frame) < 3:
        return {"ready": False, "reason": "Waiting for option candles."}
    d = frame.copy().sort_values("time").reset_index(drop=True)
    for c in ("open", "high", "low", "close"):
        d[c] = pd.to_numeric(d[c], errors="coerce")
    d = d.dropna(subset=["open", "high", "low", "close"])
    if len(d) < 3:
        return {"ready": False, "reason": "Not enough valid option candles."}

    prev_close = d["close"].shift(1)
    tr = pd.concat([d.high - d.low, (d.high - prev_close).abs(), (d.low - prev_close).abs()], axis=1).max(axis=1)
    vol = pd.to_numeric(d.get("volume", pd.Series(0.0, index=d.index)), errors="coerce").fillna(0)
    vol_safe = vol.where(vol > 0, 1.0)
    raw_illiquidity = (tr / vol_safe + 1.0).map(math.log)
    mean = raw_illiquidity.rolling(stats_len, min_periods=stats_len).mean()
    std = raw_illiquidity.rolling(stats_len, min_periods=stats_len).std(ddof=0)
    z = ((raw_illiquidity - mean) / std.replace(0, float("nan"))).fillna(0.0)
    trend_ema = d.close.ewm(span=trend_len, adjust=False).mean()
    down = d.close < trend_ema
    up = d.close > trend_ema
    stress = z > stress_sigma
    seller_exhaustion = stress & down & (d.close < d.open)
    buyer_exhaustion = stress & up & (d.close > d.open)

    ha_c = (d.open + d.high + d.low + d.close) / 4.0
    ha_o = pd.Series(index=d.index, dtype=float)
    for i in range(len(d)):
        ha_o.iloc[i] = ((d.open.iloc[i] + d.close.iloc[i]) / 2.0 if i == 0
                        else (ha_o.iloc[i-1] + ha_c.iloc[i-1]) / 2.0)
    prev_bear = ha_c.shift(1) < ha_o.shift(1)
    prev_bull = ha_c.shift(1) > ha_o.shift(1)
    curr_bull = ha_c > ha_o
    curr_bear = ha_c < ha_o
    bull_cond = prev_bear & curr_bull & (ha_c > ha_o.shift(1))
    bear_cond = prev_bull & curr_bear & (ha_c < ha_o.shift(1))
    ema200 = d.close.ewm(span=ema_len, adjust=False).mean()
    bull = bull_cond & ((d.close > ema200) if use_ema_filter else True)
    bear = bear_cond & ((d.close < ema200) if use_ema_filter else True)

    # Regression channel on the latest fixed lookback, matching uploaded regression concept.
    n = min(int(channel_len), len(d))
    hlc3 = (d.high + d.low + d.close) / 3.0
    y = hlc3.iloc[-n:].to_numpy(dtype=float)
    x = list(range(n))
    x_mean = sum(x) / n
    y_mean = float(y.mean())
    denom = sum((xx - x_mean) ** 2 for xx in x)
    slope = sum((xx - x_mean) * (float(yy) - y_mean) for xx, yy in zip(x, y)) / denom if denom else 0.0
    intercept = y_mean - slope * x_mean
    fitted = [intercept + slope * xx for xx in x]
    # Match the supplied Pine implementation: population standard deviation of HLC3,
    # not residual standard deviation around the regression line.
    channel_std = float(pd.Series(y).std(ddof=0))
    corr = float(pd.Series(x).corr(pd.Series(y))) if n > 1 and float(pd.Series(y).std(ddof=0)) > 0 else 0.0
    mid = fitted[-1]
    close = float(d.close.iloc[-1])
    atr = float(tr.ewm(alpha=1.0 / max(1, atr_len), adjust=False).mean().iloc[-1])
    direction = "WAIT"
    if bool(bull.iloc[-1]):
        direction = "BUY OPTION"
    elif bool(bear.iloc[-1]):
        direction = "EXIT / BEARISH WARNING"

    entry = sl = t1 = t2 = t3 = None
    if direction == "BUY OPTION" and atr > 0:
        entry = close
        risk = atr * sl_atr
        sl = max(0.01, entry - risk)
        t1, t2, t3 = [entry + risk * float(r) for r in rr]

    return {
        "ready": True, "bars": len(d), "close": close,
        "trend": "BULLISH" if bool(up.iloc[-1]) else ("BEARISH" if bool(down.iloc[-1]) else "NEUTRAL"),
        "trend_ema": float(trend_ema.iloc[-1]), "ema200": float(ema200.iloc[-1]),
        "stress_z": float(z.iloc[-1]), "high_stress": bool(stress.iloc[-1]),
        "seller_exhaustion": bool(seller_exhaustion.iloc[-1]),
        "buyer_exhaustion": bool(buyer_exhaustion.iloc[-1]),
        "ha_bullish": bool(bull.iloc[-1]), "ha_bearish": bool(bear.iloc[-1]),
        "channel_mid": float(mid), "channel_std": channel_std, "pearson_r": corr,
        "inner_upper": mid + channel_std * inner_dev, "inner_lower": mid - channel_std * inner_dev,
        "outer_upper": mid + channel_std * outer_dev, "outer_lower": mid - channel_std * outer_dev,
        "channel_width_pct": ((2 * channel_std * outer_dev) / abs(mid) * 100) if mid else 0.0,
        "channel_quality": "STRONG" if abs(corr) >= pearson_min else "WEAK",
        "atr": atr, "signal": direction, "entry": entry, "sl": sl, "t1": t1, "t2": t2, "t3": t3,
        "signal_time": str(d.time.iloc[-1]),
    }


def load_or_fetch_option_history(gateway, store, store_key, security_id, segment, instrument_type="OPTIDX"):
    cached = store.load(store_key, limit=3000)
    if len(cached) >= 200:
        cached = cached.copy()
        cached["volume"] = cached["historical_volume"].fillna(0) + cached["tick_volume"].fillna(0)
        return cached, "SQLite cache"
    today = datetime.now(IST).date()
    raw = gateway.historical_intraday(
        security_id=str(security_id), segment=segment, instrument_type=instrument_type,
        from_date=(today - timedelta(days=10)).strftime("%Y-%m-%d"),
        to_date=today.strftime("%Y-%m-%d"), interval=1,
    )
    history = parse_historical_candles(raw)
    if not history.empty:
        store_rows = [{
            "time": r.time, "open": r.open, "high": r.high, "low": r.low, "close": r.close,
            "historical_volume": r.volume, "tick_volume": 0, "source": "historical"
        } for r in history.itertuples()]
        store.upsert(store_key, store_rows)
        cached = store.load(store_key, limit=3000)
    if not cached.empty:
        cached = cached.copy()
        cached["volume"] = cached["historical_volume"].fillna(0) + cached["tick_volume"].fillna(0)
    return cached, "Dhan historical API"
