from collections import deque
import pandas as pd


class DeltaFlipMonitor:
    """
    DELTA FLIP PRO V3.

    Historical index OHLC candles seed price-based EMA/ATR. Index historical
    volume is not assumed to be traded volume. Delta/cumulative-delta and
    volume filters use live WebSocket tick-count activity per minute as an
    explicitly-labelled proxy. This is not equivalent to exchange volume or
    TradingView's volume-based delta.
    """
    def __init__(
        self, delta_length=14, delta_threshold=10.0, use_cumulative=True,
        ema_length=200, use_ema=True, volume_length=20, volume_multiplier=1.0,
        use_volume=True, atr_length=14, sl_multiplier=1.5,
        rr1=1.0, rr2=2.0, rr3=3.0, max_bars=3000
    ):
        self.delta_length = int(delta_length)
        self.delta_threshold = float(delta_threshold)
        self.use_cumulative = bool(use_cumulative)
        self.ema_length = int(ema_length)
        self.use_ema = bool(use_ema)
        self.volume_length = int(volume_length)
        self.volume_multiplier = float(volume_multiplier)
        self.use_volume = bool(use_volume)
        self.atr_length = int(atr_length)
        self.sl_multiplier = float(sl_multiplier)
        self.rr1, self.rr2, self.rr3 = float(rr1), float(rr2), float(rr3)
        self.bars = deque(maxlen=max_bars)
        self.current = None
        self.latest = None
        self.last_signal = None
        self.last_processed_signal_time = None
        self.historical_count = 0
        self.live_count = 0
        self.last_live_bar_time = None

    def load_history(self, frame):
        if frame is None or frame.empty:
            return 0
        existing = {pd.Timestamp(x["time"]): x for x in self.bars}
        for _, row in frame.iterrows():
            ts = pd.Timestamp(row["time"])
            if ts.tzinfo is None:
                ts = ts.tz_localize("Asia/Kolkata")
            else:
                ts = ts.tz_convert("Asia/Kolkata")
            source = str(row.get("source", "historical"))
            tick_volume = float(row.get("tick_volume", 0) or 0)
            existing[ts] = {
                "time": ts, "open": float(row["open"]), "high": float(row["high"]),
                "low": float(row["low"]), "close": float(row["close"]),
                "tick_volume": tick_volume if source == "live" else 0.0,
                "source": source if source in ("historical", "live") else "historical"
            }
        ordered = sorted(existing.values(), key=lambda x: x["time"])
        self.bars.clear()
        for bar in ordered[-self.bars.maxlen:]:
            self.bars.append(bar)
        self.historical_count = sum(1 for x in self.bars if x.get("source") == "historical")
        return len(self.bars)

    def update_tick(self, price, timestamp):
        price = float(price)
        ts = pd.Timestamp(timestamp)
        if ts.tzinfo is None:
            ts = ts.tz_localize("Asia/Kolkata")
        else:
            ts = ts.tz_convert("Asia/Kolkata")
        bucket = ts.replace(second=0, microsecond=0)

        if self.current is None:
            self.current = {
                "time": bucket, "open": price, "high": price, "low": price,
                "close": price, "tick_volume": 1.0, "source": "live"
            }
            return None
        if bucket < self.current["time"]:
            return None
        if bucket > self.current["time"]:
            closed = self.current.copy()
            # Do not persist a minute with only a single tick if it is a reconnect artefact.
            self.bars.append(closed)
            self.live_count += 1
            self.last_live_bar_time = closed["time"]
            self.current = {
                "time": bucket, "open": price, "high": price, "low": price,
                "close": price, "tick_volume": 1.0, "source": "live"
            }
            self._evaluate_latest_live_bar()
            return closed

        self.current["high"] = max(self.current["high"], price)
        self.current["low"] = min(self.current["low"], price)
        self.current["close"] = price
        self.current["tick_volume"] += 1.0
        return None

    def _frame(self):
        if not self.bars:
            return pd.DataFrame()
        return pd.DataFrame(list(self.bars)).sort_values("time").reset_index(drop=True)

    def _evaluate_latest_live_bar(self):
        df = self._frame()
        if df.empty or df.iloc[-1].get("source") != "live":
            return
        live = df[df["source"] == "live"].copy()
        min_live = max(
            self.volume_length if self.use_volume else 1,
            self.delta_length + 1,
        )
        if len(df) < max(self.ema_length if self.use_ema else 1, self.atr_length, 2):
            self.latest = None
            return
        if len(live) < min_live:
            self.latest = None
            return

        close, high, low = df["close"], df["high"], df["low"]
        ema = close.ewm(span=self.ema_length, adjust=False).mean()
        prev_close = close.shift(1)
        tr = pd.concat([
            high - low, (high - prev_close).abs(), (low - prev_close).abs()
        ], axis=1).max(axis=1)
        atr = tr.ewm(alpha=1.0 / self.atr_length, adjust=False).mean()

        live_close, live_high, live_low = live["close"], live["high"], live["low"]
        live_volume = live["tick_volume"].clip(lower=1)
        bar_range = (live_high - live_low).clip(lower=1e-12)
        buy_volume = live_volume * ((live_close - live_low).clip(lower=0) / bar_range)
        sell_volume = live_volume * ((live_high - live_close).clip(lower=0) / bar_range)
        delta = buy_volume - sell_volume
        delta_pct = delta / live_volume * 100.0
        smooth = delta_pct.ewm(span=self.delta_length, adjust=False).mean()
        cumulative = delta.cumsum()
        cumulative_ema = cumulative.ewm(span=self.delta_length, adjust=False).mean()
        avg_volume = live_volume.rolling(self.volume_length, min_periods=self.volume_length).mean()

        i = len(live) - 1
        prev_delta = float(smooth.iloc[i - 1])
        now_delta = float(smooth.iloc[i])
        bull_flip = prev_delta <= self.delta_threshold and now_delta > self.delta_threshold
        bear_flip = prev_delta >= -self.delta_threshold and now_delta < -self.delta_threshold

        bar_index = df.index[-1]
        close_price = float(close.iloc[bar_index])
        ema_value = float(ema.iloc[bar_index])
        atr_value = float(atr.iloc[bar_index])
        vol_value = float(live_volume.iloc[i])
        avg_vol = float(avg_volume.iloc[i]) if pd.notna(avg_volume.iloc[i]) else 0.0

        bull_trend = (not self.use_ema) or close_price > ema_value
        bear_trend = (not self.use_ema) or close_price < ema_value
        volume_ok = (not self.use_volume) or (avg_vol > 0 and vol_value > avg_vol * self.volume_multiplier)
        cum_bull = float(cumulative.iloc[i]) > float(cumulative_ema.iloc[i])
        cum_bear = float(cumulative.iloc[i]) < float(cumulative_ema.iloc[i])

        buy = bull_flip and bull_trend and volume_ok and (not self.use_cumulative or cum_bull)
        sell = bear_flip and bear_trend and volume_ok and (not self.use_cumulative or cum_bear)
        direction = "BUY" if buy else ("SELL" if sell else "WAIT")

        result = {
            "time": live.iloc[i]["time"], "direction": direction,
            "close": close_price, "delta_percent": now_delta,
            "cumulative_delta": float(cumulative.iloc[i]), "ema": ema_value,
            "volume_proxy": vol_value, "average_volume_proxy": avg_vol,
            "atr": atr_value, "entry": None, "sl": None, "t1": None, "t2": None, "t3": None,
            "is_live_signal": False,
        }
        if direction in ("BUY", "SELL") and atr_value > 0:
            entry = close_price
            risk = atr_value * self.sl_multiplier
            if direction == "BUY":
                sl = entry - risk
                targets = [entry + risk*self.rr1, entry + risk*self.rr2, entry + risk*self.rr3]
            else:
                sl = entry + risk
                targets = [entry - risk*self.rr1, entry - risk*self.rr2, entry - risk*self.rr3]
            result.update({
                "entry": entry, "sl": sl, "t1": targets[0], "t2": targets[1], "t3": targets[2],
                "is_live_signal": True
            })
            self.last_signal = result
        self.latest = result
        self.last_processed_signal_time = result["time"]

    def snapshot(self):
        bars = list(self.bars)
        historical_count = sum(1 for x in bars if x.get("source") == "historical")
        live_count = sum(1 for x in bars if x.get("source") == "live")
        required_price = max(self.ema_length if self.use_ema else 1, self.atr_length, 2)
        required_live = max(self.volume_length if self.use_volume else 1, self.delta_length + 1)
        return {
            "latest": self.latest, "last_trade_signal": self.last_signal,
            "current_bar": self.current, "bars_count": len(bars),
            "historical_count": historical_count, "live_count": live_count,
            "required_price_bars": required_price, "required_live_bars": required_live,
            "price_ready": len(bars) >= required_price,
            "live_ready": live_count >= required_live,
            "ready": len(bars) >= required_price and live_count >= required_live,
            "bars": bars[-300:],
        }

    def calculate_timeframe(self, minutes=1):
        """Evaluate DELTA FLIP on completed N-minute bars aggregated from 1m index ticks.

        Historical OHLC seeds EMA/ATR. Delta and volume remain tick-count proxies;
        higher-timeframe tick counts are summed from the constituent live 1m bars.
        """
        minutes = int(minutes)
        if minutes not in (1, 3, 5, 15):
            raise ValueError("Supported DELTA FLIP timeframes are 1, 3, 5 and 15 minutes.")
        source = self._frame()
        if source.empty:
            return {"ready": False, "direction": "WAIT", "timeframe": f"{minutes}m",
                    "reason": "Waiting for completed one-minute source candles.", "bars": 0}
        source = source.copy()
        source["tick_volume"] = pd.to_numeric(source.get("tick_volume", 0), errors="coerce").fillna(0)
        if minutes > 1:
            source = source.set_index("time").resample(
                f"{minutes}min", origin="start_day", label="left", closed="left"
            ).agg({
                "open": "first", "high": "max", "low": "min", "close": "last",
                "tick_volume": "sum"
            }).dropna(subset=["open", "high", "low", "close"]).reset_index()
        now = pd.Timestamp.now(tz="Asia/Kolkata")
        times = pd.to_datetime(source["time"], errors="coerce")
        if times.dt.tz is None:
            times = times.dt.tz_localize("Asia/Kolkata")
        else:
            times = times.dt.tz_convert("Asia/Kolkata")
        source = source.loc[times + pd.Timedelta(minutes=minutes) <= now].reset_index(drop=True)
        if source.empty:
            return {"ready": False, "direction": "WAIT", "timeframe": f"{minutes}m",
                    "reason": "Waiting for a completed candle.", "bars": 0}

        required_price = max(self.ema_length if self.use_ema else 1, self.atr_length, 2)
        if len(source) < required_price:
            return {"ready": False, "direction": "WAIT", "timeframe": f"{minutes}m",
                    "bars": len(source), "required_price_bars": required_price,
                    "reason": f"Price history warming up: {len(source)}/{required_price} completed {minutes}m bars."}

        live = source[source["tick_volume"] > 0].copy().reset_index(drop=True)
        required_live = max(self.volume_length if self.use_volume else 1, self.delta_length + 1)
        if len(live) < required_live:
            return {"ready": False, "direction": "WAIT", "timeframe": f"{minutes}m",
                    "bars": len(source), "live_bars": len(live), "required_live_bars": required_live,
                    "reason": f"Live tick-activity proxy warming up: {len(live)}/{required_live} completed {minutes}m bars."}

        close, high, low = source["close"], source["high"], source["low"]
        ema = close.ewm(span=self.ema_length, adjust=False).mean()
        prev_close = close.shift(1)
        tr = pd.concat([high-low, (high-prev_close).abs(), (low-prev_close).abs()], axis=1).max(axis=1)
        atr = tr.ewm(alpha=1.0/self.atr_length, adjust=False).mean()

        live_close, live_high, live_low = live["close"], live["high"], live["low"]
        live_volume = live["tick_volume"].clip(lower=1)
        candle_range = (live_high-live_low).clip(lower=1e-12)
        buy_volume = live_volume * ((live_close-live_low).clip(lower=0)/candle_range)
        sell_volume = live_volume * ((live_high-live_close).clip(lower=0)/candle_range)
        delta = buy_volume-sell_volume
        delta_pct = delta/live_volume*100.0
        smooth = delta_pct.ewm(span=self.delta_length, adjust=False).mean()
        cumulative = delta.cumsum()
        cumulative_ema = cumulative.ewm(span=self.delta_length, adjust=False).mean()
        avg_volume = live_volume.rolling(self.volume_length, min_periods=self.volume_length).mean()

        prev_delta, now_delta = float(smooth.iloc[-2]), float(smooth.iloc[-1])
        bull_flip = prev_delta <= self.delta_threshold and now_delta > self.delta_threshold
        bear_flip = prev_delta >= -self.delta_threshold and now_delta < -self.delta_threshold
        close_price = float(close.iloc[-1])
        ema_value = float(ema.iloc[-1])
        atr_value = float(atr.iloc[-1])
        volume_value = float(live_volume.iloc[-1])
        average_volume = float(avg_volume.iloc[-1]) if pd.notna(avg_volume.iloc[-1]) else 0.0
        volume_ok = (not self.use_volume) or (average_volume > 0 and volume_value > average_volume*self.volume_multiplier)
        cum_bull = float(cumulative.iloc[-1]) > float(cumulative_ema.iloc[-1])
        cum_bear = float(cumulative.iloc[-1]) < float(cumulative_ema.iloc[-1])
        buy = bull_flip and ((not self.use_ema) or close_price > ema_value) and volume_ok and ((not self.use_cumulative) or cum_bull)
        sell = bear_flip and ((not self.use_ema) or close_price < ema_value) and volume_ok and ((not self.use_cumulative) or cum_bear)
        direction = "BUY" if buy else ("SELL" if sell else "WAIT")
        result = {
            "ready": True, "timeframe": f"{minutes}m", "direction": direction,
            "time": str(source["time"].iloc[-1]), "close": close_price,
            "delta_percent": now_delta, "cumulative_delta": float(cumulative.iloc[-1]),
            "ema": ema_value, "volume_proxy": volume_value,
            "average_volume_proxy": average_volume, "atr": atr_value,
            "bars": len(source), "live_bars": len(live),
            "entry": None, "sl": None, "t1": None, "t2": None, "t3": None,
        }
        if direction in ("BUY", "SELL") and atr_value > 0:
            entry = close_price
            risk = atr_value*self.sl_multiplier
            if direction == "BUY":
                sl = entry-risk
                targets = [entry+risk*self.rr1, entry+risk*self.rr2, entry+risk*self.rr3]
            else:
                sl = entry+risk
                targets = [entry-risk*self.rr1, entry-risk*self.rr2, entry-risk*self.rr3]
            result.update({"entry":entry,"sl":sl,"t1":targets[0],"t2":targets[1],"t3":targets[2]})
        return result

