import numpy as np
import pandas as pd


def _clean_bars(frame):
    if frame is None or frame.empty:
        return pd.DataFrame(columns=["time", "open", "high", "low", "close"])
    df = frame.copy()
    df["time"] = pd.to_datetime(df["time"], errors="coerce")
    for col in ("open", "high", "low", "close"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=["time", "open", "high", "low", "close"])
    df = df.sort_values("time").drop_duplicates("time", keep="last")
    return df.reset_index(drop=True)


def resample_ohlc(frame, minutes):
    """Aggregate one-minute OHLC into completed N-minute bars only."""
    df = _clean_bars(frame)
    if df.empty:
        return df
    df = df.set_index("time")
    rule = f"{int(minutes)}min"
    agg = df.resample(rule, origin="start_day", label="left", closed="left").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last"}
    ).dropna()
    if agg.empty:
        return agg.reset_index()
    # A bar is complete only after its interval has ended.
    now = pd.Timestamp.now(tz="Asia/Kolkata")
    idx = agg.index
    if idx.tz is None:
        idx = idx.tz_localize("Asia/Kolkata")
    agg.index = idx
    agg = agg[agg.index + pd.Timedelta(minutes=int(minutes)) <= now]
    return agg.reset_index()


def timeframe_status(frame, minutes, ema_fast=9, ema_slow=21):
    bars = resample_ohlc(frame, minutes)
    if len(bars) < ema_slow + 2:
        return {
            "timeframe": f"{minutes}m", "status": "WARMING UP",
            "direction": "WAIT", "bars": len(bars), "ema_fast": None,
            "ema_slow": None, "last_close": float(bars.close.iloc[-1]) if len(bars) else None
        }
    close = bars["close"]
    fast = close.ewm(span=ema_fast, adjust=False).mean().iloc[-1]
    slow = close.ewm(span=ema_slow, adjust=False).mean().iloc[-1]
    direction = "BULLISH" if fast > slow and close.iloc[-1] > slow else (
        "BEARISH" if fast < slow and close.iloc[-1] < slow else "NEUTRAL"
    )
    return {
        "timeframe": f"{minutes}m", "status": "READY",
        "direction": direction, "bars": len(bars),
        "ema_fast": float(fast), "ema_slow": float(slow),
        "last_close": float(close.iloc[-1])
    }


def supertrend(frame, period=10, multiplier=3.0):
    df = _clean_bars(frame)
    if len(df) < period + 2:
        return {"direction": "WARMING UP", "value": None}
    high, low, close = df.high, df.low, df.close
    prev_close = close.shift(1)
    tr = pd.concat([
        high-low, (high-prev_close).abs(), (low-prev_close).abs()
    ], axis=1).max(axis=1)
    atr = tr.ewm(alpha=1/period, adjust=False, min_periods=period).mean()
    mid = (high + low) / 2
    upper = mid + multiplier * atr
    lower = mid - multiplier * atr
    final_upper = upper.copy()
    final_lower = lower.copy()
    direction = pd.Series(index=df.index, dtype="int64")
    st_line = pd.Series(index=df.index, dtype="float64")
    for i in range(len(df)):
        if i == 0 or pd.isna(atr.iloc[i]):
            direction.iloc[i] = 1
            st_line.iloc[i] = np.nan
            continue
        final_upper.iloc[i] = (
            upper.iloc[i] if upper.iloc[i] < final_upper.iloc[i-1] or close.iloc[i-1] > final_upper.iloc[i-1]
            else final_upper.iloc[i-1]
        )
        final_lower.iloc[i] = (
            lower.iloc[i] if lower.iloc[i] > final_lower.iloc[i-1] or close.iloc[i-1] < final_lower.iloc[i-1]
            else final_lower.iloc[i-1]
        )
        if direction.iloc[i-1] == -1:
            direction.iloc[i] = 1 if close.iloc[i] > final_upper.iloc[i] else -1
        else:
            direction.iloc[i] = -1 if close.iloc[i] < final_lower.iloc[i] else 1
        st_line.iloc[i] = final_lower.iloc[i] if direction.iloc[i] == 1 else final_upper.iloc[i]
    d = int(direction.iloc[-1])
    return {
        "direction": "BULLISH" if d == 1 else "BEARISH",
        "value": float(st_line.iloc[-1]) if pd.notna(st_line.iloc[-1]) else None,
        "atr": float(atr.iloc[-1]) if pd.notna(atr.iloc[-1]) else None
    }


def session_vwap(frame):
    df = _clean_bars(frame)
    if df.empty:
        return None
    df["session"] = df["time"].dt.date
    today = df["session"].iloc[-1]
    df = df[df["session"] == today]
    typical = (df.high + df.low + df.close) / 3
    # Index feed has no exchange traded index volume; equal-weighted typical
    # price is explicitly labelled a price-only VWAP proxy.
    return float(typical.mean())


def detect_false_breakout(frame, lookback=15):
    df = _clean_bars(frame)
    if len(df) < lookback + 2:
        return {"status": "INSUFFICIENT DATA", "direction": "WAIT"}
    prior = df.iloc[-lookback-1:-1]
    last = df.iloc[-1]
    ceiling, floor = float(prior.high.max()), float(prior.low.min())
    if float(last.high) > ceiling and float(last.close) <= ceiling:
        return {"status": "BEARISH FALSE BREAKOUT", "direction": "SELL", "level": ceiling}
    if float(last.low) < floor and float(last.close) >= floor:
        return {"status": "BULLISH FALSE BREAKDOWN", "direction": "BUY", "level": floor}
    return {"status": "NO FALSE BREAKOUT", "direction": "WAIT", "resistance": ceiling, "support": floor}


def premium_momentum(current_chain, previous_chain):
    """Return premium % change by option security ID across REST snapshots."""
    if current_chain is None or current_chain.empty or previous_chain is None or previous_chain.empty:
        return {}
    now = current_chain[["security_id", "ltp", "side", "strike"]].copy()
    prev = previous_chain[["security_id", "ltp"]].copy()
    now["security_id"] = now.security_id.astype(str)
    prev["security_id"] = prev.security_id.astype(str)
    now["ltp"] = pd.to_numeric(now.ltp, errors="coerce")
    prev["ltp"] = pd.to_numeric(prev.ltp, errors="coerce")
    merged = now.merge(prev, on="security_id", suffixes=("_now", "_prev"))
    merged = merged[(merged.ltp_prev > 0) & merged.ltp_now.notna()]
    return {
        str(r.security_id): {
            "change_pct": (float(r.ltp_now) / float(r.ltp_prev) - 1) * 100,
            "side": str(r.side), "strike": float(r.strike), "ltp": float(r.ltp_now)
        }
        for r in merged.itertuples(index=False)
    }


def rank_option_strength(chain, premium_changes, volume_increments, spot):
    if chain is None or chain.empty:
        return pd.DataFrame()
    df = chain.copy()
    df["security_id"] = df.security_id.astype(str)
    for c in ("ltp", "oi", "volume", "delta", "bid", "ask", "strike"):
        df[c] = pd.to_numeric(df[c], errors="coerce").fillna(0)
    df["premium_change_pct"] = df.security_id.map(
        {k: v["change_pct"] for k, v in premium_changes.items()}
    ).fillna(0)
    df["volume_increment"] = df.security_id.map(volume_increments or {}).fillna(0)
    df["distance_from_atm"] = (df.strike - float(spot)).abs()
    # Percentile ranks are within this snapshot and are for sorting, not probability.
    df["premium_rank"] = df.groupby("side")["premium_change_pct"].rank(pct=True)
    df["volume_rank"] = df.groupby("side")["volume_increment"].rank(pct=True)
    df["oi_rank"] = df.groupby("side")["oi"].rank(pct=True)
    df["strength_score"] = (
        45 * df.premium_rank + 35 * df.volume_rank + 20 * df.oi_rank
    ).round(1)
    return df.sort_values(["strength_score", "distance_from_atm"], ascending=[False, True])


def price_only_backtest(frame, ema_fast=9, ema_slow=21, atr_period=14, rr=2.0):
    """
    Historical price-only EMA trend + prior-bar breakout test.
    It deliberately does NOT claim to backtest Delta Flip because historical
    index candles do not include historical tick-count/delta proxy data.
    Entry is next bar open; exit is stop or fixed R target; last close liquidates.
    """
    df = _clean_bars(frame)
    if len(df) < max(ema_slow, atr_period) + 5:
        return {"trades": 0, "win_rate": None, "net_r": 0.0, "profit_factor": None, "note": "Insufficient candles"}
    close = df.close
    df["ema_fast"] = close.ewm(span=ema_fast, adjust=False).mean()
    df["ema_slow"] = close.ewm(span=ema_slow, adjust=False).mean()
    prev_close = close.shift(1)
    tr = pd.concat([
        df.high-df.low, (df.high-prev_close).abs(), (df.low-prev_close).abs()
    ], axis=1).max(axis=1)
    df["atr"] = tr.ewm(alpha=1/atr_period, adjust=False, min_periods=atr_period).mean()
    df["prior_high"] = df.high.shift(1).rolling(15).max()
    df["prior_low"] = df.low.shift(1).rolling(15).min()
    trades = []
    i = max(ema_slow, atr_period, 16)
    while i < len(df)-1:
        row = df.iloc[i]
        direction = 1 if row.close > row.ema_slow and row.ema_fast > row.ema_slow and row.close > row.prior_high else (
            -1 if row.close < row.ema_slow and row.ema_fast < row.ema_slow and row.close < row.prior_low else 0
        )
        if not direction or pd.isna(row.atr) or row.atr <= 0:
            i += 1
            continue
        entry_i = i + 1
        entry = float(df.iloc[entry_i].open)
        risk = float(row.atr)
        stop = entry - direction * risk
        target = entry + direction * risk * rr
        outcome = None
        exit_i = entry_i
        for j in range(entry_i, len(df)):
            bar = df.iloc[j]
            stop_hit = bar.low <= stop if direction == 1 else bar.high >= stop
            target_hit = bar.high >= target if direction == 1 else bar.low <= target
            if stop_hit:  # Conservative when stop and target occur in same candle.
                outcome = -1.0
                exit_i = j
                break
            if target_hit:
                outcome = float(rr)
                exit_i = j
                break
        if outcome is None:
            final_close = float(df.iloc[-1].close)
            outcome = direction * (final_close - entry) / risk
            exit_i = len(df)-1
        trades.append({"entry_time": df.iloc[entry_i].time, "exit_time": df.iloc[exit_i].time, "R": outcome})
        i = max(i+1, exit_i+1)
    if not trades:
        return {
            "trades": 0, "win_rate": 0.0, "net_r": 0.0, "profit_factor": 0.0,
            "note": "No qualifying trades. Price-only EMA + 15-bar breakout test; excludes live Delta Flip and option premiums."
        }
    rs = [x["R"] for x in trades]
    wins = sum(x for x in rs if x > 0)
    losses = abs(sum(x for x in rs if x < 0))
    return {
        "trades": len(rs),
        "win_rate": 100 * sum(x > 0 for x in rs) / len(rs),
        "net_r": sum(rs),
        "profit_factor": wins / losses if losses else float("inf") if wins else 0.0,
        "average_r": sum(rs) / len(rs),
        "note": "Price-only EMA + 15-bar breakout backtest; excludes live Delta Flip and option premiums."
    }
