from collections import deque
from datetime import datetime, time
from zoneinfo import ZoneInfo
import math
import pandas as pd

IST = ZoneInfo("Asia/Kolkata")

def num(value, default=0.0):
    try:
        x = float(value)
        return x if math.isfinite(x) else default
    except (TypeError, ValueError):
        return default

def normalize_chain(payload):
    rows = []
    for strike_text, sides in (payload.get("oc") or {}).items():
        strike = num(strike_text)
        for side in ("ce", "pe"):
            leg = (sides or {}).get(side)
            if not isinstance(leg, dict):
                continue
            greeks = leg.get("greeks") or {}
            rows.append({
                "strike": strike, "side": side.upper(),
                "security_id": str(leg.get("security_id") or ""),
                "ltp": num(leg.get("last_price")),
                "oi": num(leg.get("oi")),
                "volume": num(leg.get("volume")),
                "bid": num(leg.get("top_bid_price")),
                "ask": num(leg.get("top_ask_price")),
                "bid_qty": num(leg.get("top_bid_quantity")),
                "ask_qty": num(leg.get("top_ask_quantity")),
                "iv": num(leg.get("implied_volatility")),
                "delta": num(greeks.get("delta")),
                "gamma": num(greeks.get("gamma")),
                "theta": num(greeks.get("theta")),
                "vega": num(greeks.get("vega")),
            })
    return pd.DataFrame(rows)

def build_gex_table(chain, spot):
    if chain.empty or "gamma" not in chain:
        return pd.DataFrame()
    df = chain.copy()
    # A transparent OI-weighted gamma proxy; no lot-size multiplier is applied.
    df["gex_proxy"] = df["gamma"].clip(lower=0) * df["oi"].clip(lower=0) * (spot ** 2) * 0.01
    pivot = df.pivot_table(index="strike", columns="side", values=["oi", "gex_proxy"], aggfunc="sum", fill_value=0)
    pivot.columns = [f"{a}_{b.lower()}" for a, b in pivot.columns]
    pivot = pivot.reset_index()
    for col in ["oi_ce", "oi_pe", "gex_proxy_ce", "gex_proxy_pe"]:
        if col not in pivot:
            pivot[col] = 0.0
    # This sign is an illustrative positioning convention, not a fact inferred from OI.
    pivot["net_gex_proxy"] = pivot["gex_proxy_ce"] - pivot["gex_proxy_pe"]
    pivot["total_gex_proxy"] = pivot["gex_proxy_ce"] + pivot["gex_proxy_pe"]
    pivot["call_oi"] = pivot["oi_ce"]
    pivot["put_oi"] = pivot["oi_pe"]
    return pivot[["strike", "call_oi", "put_oi", "gex_proxy_ce", "gex_proxy_pe", "net_gex_proxy", "total_gex_proxy"]].sort_values("strike", ascending=False)

class BreakoutEngine:
    """Aggregates index ticks into one-minute bars and tracks the opening range."""
    def __init__(self):
        self.bars = deque(maxlen=500)
        self.current_bucket = None
        self.current_bar = None
        self.session_date = None
        self.opening_high = None
        self.opening_low = None
        self.spots = deque(maxlen=120)
        self.previous_chain = None
        self.previous_option_ltp = {}

    def _finalize(self):
        if self.current_bar:
            self.bars.append(self.current_bar.copy())

    def update(self, spot, chain, timestamp=None):
        now = timestamp or datetime.now(IST)
        if self.session_date != now.date():
            self.__init__()
            self.session_date = now.date()

        self.spots.append((now, float(spot)))
        bucket = now.replace(second=0, microsecond=0)
        if self.current_bucket != bucket:
            self._finalize()
            self.current_bucket = bucket
            self.current_bar = {"time": bucket, "open": spot, "high": spot, "low": spot, "close": spot}
        else:
            self.current_bar["high"] = max(self.current_bar["high"], spot)
            self.current_bar["low"] = min(self.current_bar["low"], spot)
            self.current_bar["close"] = spot

        if time(9, 15) <= now.time() < time(9, 30):
            self.opening_high = spot if self.opening_high is None else max(self.opening_high, spot)
            self.opening_low = spot if self.opening_low is None else min(self.opening_low, spot)

        completed = list(self.bars)
        direction = "WAIT"
        breakout = 0.0
        breakout_reason = "No confirmed range break"
        if self.opening_high is not None and now.time() >= time(9, 30):
            if spot > self.opening_high:
                direction, breakout, breakout_reason = "BUY CE", 1.0, "Above 09:15–09:30 opening range high"
            elif spot < self.opening_low:
                direction, breakout, breakout_reason = "BUY PE", 1.0, "Below 09:15–09:30 opening range low"
        if direction == "WAIT" and len(completed) >= 5:
            lookback = completed[-15:]
            prior_hi = max(x["high"] for x in lookback)
            prior_lo = min(x["low"] for x in lookback)
            if spot > prior_hi:
                direction, breakout, breakout_reason = "BUY CE", 0.75, "Above prior 15 completed one-minute bars"
            elif spot < prior_lo:
                direction, breakout, breakout_reason = "BUY PE", 0.75, "Below prior 15 completed one-minute bars"

        # Momentum uses the last ~60 seconds of received ticks.
        recent = [x[1] for x in list(self.spots)[-12:]]
        momentum = 0.0
        if len(recent) >= 4 and recent[0] > 0:
            momentum = max(-1.0, min(1.0, ((recent[-1] / recent[0]) - 1) * 100 / 0.10))

        volume_score = 0.0
        oi_score = 0.0
        book_imbalance = 0.0
        premium_momentum = 0.0
        if not chain.empty:
            if self.previous_chain is not None:
                merged = chain.merge(self.previous_chain, on=["strike", "side"], suffixes=("", "_prev"))
                if not merged.empty:
                    # Snapshot delta in cumulative traded volume and OI.
                    v_now, v_prev = merged["volume"].sum(), merged["volume_prev"].sum()
                    volume_score = max(0.0, min(1.0, (v_now - v_prev) / max(100.0, v_prev * 0.002 + 100)))
                    ce_doi = (merged.loc[merged.side == "CE", "oi"] - merged.loc[merged.side == "CE", "oi_prev"]).sum()
                    pe_doi = (merged.loc[merged.side == "PE", "oi"] - merged.loc[merged.side == "PE", "oi_prev"]).sum()
                    oi_score = max(-1.0, min(1.0, (ce_doi - pe_doi) / max(1.0, abs(ce_doi) + abs(pe_doi))))
                    # Compare near-ATM option premiums on the same contract between snapshots.
                    near = merged.iloc[(merged["strike"] - spot).abs().argsort()[:8]]
                    if not near.empty:
                        ltp_delta = (near["ltp"] - near["ltp_prev"]) / near["ltp_prev"].replace(0, float("nan"))
                        mean_delta = ltp_delta.mean(skipna=True)
                        if pd.notna(mean_delta):
                            premium_momentum = max(-1.0, min(1.0, float(mean_delta) * 20))
            self.previous_chain = chain.copy()
            near_atm = chain.iloc[(chain["strike"] - spot).abs().argsort()[:4]]
            bidq, askq = near_atm["bid_qty"].sum(), near_atm["ask_qty"].sum()
            book_imbalance = (bidq - askq) / max(1.0, bidq + askq)

        if direction == "BUY CE":
            trend = max(0, momentum)
            flow = max(0, book_imbalance)
            oi_confirm = max(0, oi_score)
            prem_confirm = max(0, premium_momentum)
        elif direction == "BUY PE":
            trend = max(0, -momentum)
            flow = max(0, -book_imbalance)
            oi_confirm = max(0, -oi_score)
            prem_confirm = max(0, -premium_momentum)
        else:
            trend = flow = oi_confirm = prem_confirm = 0

        score = round(30*breakout + 20*trend + 20*volume_score + 15*oi_confirm + 5*flow + 10*prem_confirm)
        reasons = [
            breakout_reason,
            f"Short-term index momentum: {momentum:+.2f} normalized",
            f"Option-chain volume expansion: {volume_score:.2f} (snapshot delta)",
            f"Directional OI change proxy: {oi_score:+.2f}",
            f"Near-ATM top-book quantity imbalance: {book_imbalance:+.2f}",
            f"Near-ATM option premium momentum proxy: {premium_momentum:+.2f}",
        ]
        return {"direction": direction, "score": min(100, score), "reasons": reasons}

def choose_option(chain, spot, direction, strike_band=4, spread_limit=2.5):
    if chain.empty or direction not in ("BUY CE", "BUY PE"):
        return None
    side = "CE" if direction == "BUY CE" else "PE"
    strikes = sorted(chain["strike"].dropna().unique())
    atm_index = min(range(len(strikes)), key=lambda i: abs(strikes[i] - spot))
    allowed = set(strikes[max(0, atm_index-strike_band):min(len(strikes), atm_index+strike_band+1)])
    c = chain[(chain.side == side) & (chain.strike.isin(allowed))].copy()
    c = c[(c.ltp > 0) & (c.bid > 0) & (c.ask >= c.bid) & (c.security_id != "")]
    if c.empty:
        return None
    c["spread_pct"] = (c.ask - c.bid) / c.ltp * 100
    c = c[c.spread_pct <= spread_limit]
    if c.empty:
        return None
    target_delta = 0.50 if side == "CE" else -0.50
    c["delta_gap"] = (c.delta - target_delta).abs()
    c["liquidity_rank"] = c.volume.rank(pct=True) * 0.5 + c.oi.rank(pct=True) * 0.5
    c["rank"] = c.delta_gap * 0.65 - c.liquidity_rank * 0.35 + c.spread_pct * 0.03
    return c.sort_values("rank").iloc[0].to_dict()

def make_signal(index, spot, market, option):
    result = {
        "index": index, "direction": market["direction"], "score": market["score"],
        "contract": "No liquid contract selected", "option_ltp": 0.0, "spread_pct": 0.0,
        "entry": 0.0, "sl": 0.0, "t1": 0.0, "t2": 0.0, "t3": 0.0,
        "reasons": market["reasons"]
    }
    if option:
        premium = float(option["ltp"])
        entry = float(option["ask"])
        risk = max(premium * 0.15, 0.05)
        result.update({
            "contract": f"{index} {option['strike']:g} {option['side']} • {option['security_id']}",
            "option_ltp": premium, "spread_pct": float(option["spread_pct"]),
            "entry": round(entry, 2), "sl": round(max(0.05, entry-risk), 2),
            "t1": round(entry + risk, 2), "t2": round(entry + 2*risk, 2), "t3": round(entry + 3*risk, 2),
        })
        result["reasons"].append(f"Contract filter: delta {option['delta']:.2f}; IV {option['iv']:.2f}; spread {option['spread_pct']:.2f}%")
    else:
        result["reasons"].append("No option selected: breakout, contract data or liquidity filter is not satisfied.")
    return result
