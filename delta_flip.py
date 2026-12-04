from collections import deque
from datetime import datetime
import math
import pandas as pd


class DeltaFlipMonitor:
    """
    Pine DELTA FLIP PRO port for one-minute bars built from incoming index WebSocket ticks.

    Important data limitation:
    Dhan index ticker packets do not provide traded index volume. `volume` here is
    tick-count activity per minute, not exchange traded volume. Consequently the
    delta and volume filter are proxies and will not exactly match TradingView.
    """
    def __init__(
        self,
        delta_length=14,
        delta_threshold=10.0,
        use_cumulative=True,
        ema_length=200,
        use_ema=True,
        volume_length=20,
        volume_multiplier=1.0,
        use_volume=True,
        atr_length=14,
        sl_multiplier=1.5,
        rr1=1.0,
        rr2=2.0,
        rr3=3.0,
        max_bars=1500,
    ):
        self.delta_length = max(1, int(delta_length))
        self.delta_threshold = float(delta_threshold)
        self.use_cumulative = bool(use_cumulative)
        self.ema_length = max(1, int(ema_length))
        self.use_ema = bool(use_ema)
        self.volume_length = max(1, int(volume_length))
        self.volume_multiplier = float(volume_multiplier)
        self.use_volume = bool(use_volume)
        self.atr_length = max(1, int(atr_length))
        self.sl_multiplier = float(sl_multiplier)
        self.rr1, self.rr2, self.rr3 = float(rr1), float(rr2), float(rr3)
        self.bars = deque(maxlen=max_bars)
        self.current = None
        self.last_signal = None
        self.last_processed_signal_time = None

    def update_tick(self, price, timestamp):
        price = float(price)
        bucket = timestamp.replace(second=0, microsecond=0)
        closed = None

        if self.current is None:
            self.current = {
                "time": bucket, "open": price, "high": price, "low": price,
                "close": price, "volume": 1.0
            }
            return None

        if bucket < self.current["time"]:
            # Ignore out-of-order packets rather than corrupting candle history.
            return None

        if bucket > self.current["time"]:
            closed = self.current.copy()
            self.bars.append(closed)
            self.current = {
                "time": bucket, "open": price, "high": price, "low": price,
                "close": price, "volume": 1.0
            }
            self._calculate_closed_bars()
            return closed

        self.current["high"] = max(self.current["high"], price)
        self.current["low"] = min(self.current["low"], price)
        self.current["close"] = price
        self.current["volume"] += 1.0
        return None

    def _calculate_closed_bars(self):
        required_bars = max(
            self.ema_length if self.use_ema else 1,
            self.volume_length if self.use_volume else 1,
            self.atr_length,
            self.delta_length + 1,
        )
        if len(self.bars) < required_bars:
            return

        df = pd.DataFrame(list(self.bars))
        close, high, low, volume = df["close"], df["high"], df["low"], df["volume"]

        bar_range = (high - low).clip(lower=1e-12)
        buy_volume = volume * ((close - low).clip(lower=0) / bar_range)
        sell_volume = volume * ((high - close).clip(lower=0) / bar_range)
        delta = buy_volume - sell_volume
        delta_pct = delta / volume.clip(lower=1) * 100.0
        smoothed_delta = delta_pct.ewm(span=self.delta_length, adjust=False).mean()

        cumulative_delta = delta.cumsum()
        cumulative_ema = cumulative_delta.ewm(span=self.delta_length, adjust=False).mean()
        cum_bull = cumulative_delta > cumulative_ema
        cum_bear = cumulative_delta < cumulative_ema

        ema_trend = close.ewm(span=self.ema_length, adjust=False).mean()
        bull_trend = (close > ema_trend) if self.use_ema else pd.Series(True, index=df.index)
        bear_trend = (close < ema_trend) if self.use_ema else pd.Series(True, index=df.index)

        avg_volume = volume.rolling(self.volume_length, min_periods=1).mean()
        volume_ok = (volume > avg_volume * self.volume_multiplier) if self.use_volume else pd.Series(True, index=df.index)

        prev_delta = smoothed_delta.shift(1)
        bull_flip = (prev_delta <= self.delta_threshold) & (smoothed_delta > self.delta_threshold)
        bear_flip = (prev_delta >= -self.delta_threshold) & (smoothed_delta < -self.delta_threshold)

        buy = bull_flip & bull_trend & volume_ok
        sell = bear_flip & bear_trend & volume_ok
        if self.use_cumulative:
            buy &= cum_bull
            sell &= cum_bear

        # Pine ta.atr() uses Wilder/RMA smoothing of true range.
        prev_close = close.shift(1)
        tr = pd.concat([
            high - low,
            (high - prev_close).abs(),
            (low - prev_close).abs()
        ], axis=1).max(axis=1)
        atr = tr.ewm(alpha=1.0 / self.atr_length, adjust=False).mean()

        i = len(df) - 1
        signal_time = df.iloc[i]["time"]
        if self.last_processed_signal_time == signal_time:
            return
        self.last_processed_signal_time = signal_time

        direction = "BUY" if bool(buy.iloc[i]) else ("SELL" if bool(sell.iloc[i]) else "WAIT")
        close_price = float(close.iloc[i])
        atr_value = float(atr.iloc[i]) if pd.notna(atr.iloc[i]) else 0.0
        result = {
            "time": signal_time,
            "direction": direction,
            "close": close_price,
            "delta_percent": float(smoothed_delta.iloc[i]),
            "cumulative_delta": float(cumulative_delta.iloc[i]),
            "ema": float(ema_trend.iloc[i]),
            "volume_proxy": float(volume.iloc[i]),
            "average_volume_proxy": float(avg_volume.iloc[i]),
            "atr": atr_value,
            "entry": None, "sl": None, "t1": None, "t2": None, "t3": None,
        }

        if direction in ("BUY", "SELL") and atr_value > 0:
            entry = close_price
            risk = atr_value * self.sl_multiplier
            if direction == "BUY":
                sl = entry - risk
                targets = [entry + risk * self.rr1, entry + risk * self.rr2, entry + risk * self.rr3]
            else:
                sl = entry + risk
                targets = [entry - risk * self.rr1, entry - risk * self.rr2, entry - risk * self.rr3]
            result.update({
                "entry": entry, "sl": sl,
                "t1": targets[0], "t2": targets[1], "t3": targets[2]
            })
            self.last_signal = result

        self.latest = result

    def snapshot(self):
        latest = getattr(self, "latest", None)
        current = self.current.copy() if self.current else None
        required_bars = max(
            self.ema_length if self.use_ema else 1,
            self.volume_length if self.use_volume else 1,
            self.atr_length,
            self.delta_length + 1,
        )
        return {
            "latest": latest,
            "last_trade_signal": self.last_signal,
            "current_bar": current,
            "bars_count": len(self.bars),
            "required_bars": required_bars,
            "warmup_remaining": max(0, required_bars - len(self.bars)),
            "ready": len(self.bars) >= required_bars,
            "bars": list(self.bars)[-300:],
        }
