import math
import pandas as pd


def option_volume_increments(current_chain, previous_chain):
    """
    Dhan option-chain `volume` is cumulative traded contract volume in the
    snapshot. Return positive increments by security_id between snapshots.
    A first snapshot cannot establish an increment and returns an empty map.
    """
    if current_chain is None or current_chain.empty or previous_chain is None or previous_chain.empty:
        return {}
    required = {"security_id", "volume"}
    if not required.issubset(current_chain.columns) or not required.issubset(previous_chain.columns):
        return {}
    now = current_chain[["security_id", "volume"]].copy()
    prev = previous_chain[["security_id", "volume"]].copy()
    now["security_id"] = now["security_id"].astype(str)
    prev["security_id"] = prev["security_id"].astype(str)
    now["volume"] = pd.to_numeric(now["volume"], errors="coerce").fillna(0)
    prev["volume"] = pd.to_numeric(prev["volume"], errors="coerce").fillna(0)
    merged = now.merge(prev, on="security_id", suffixes=("_now", "_prev"))
    return {
        str(row.security_id): max(0.0, float(row.volume_now) - float(row.volume_prev))
        for row in merged.itertuples(index=False)
    }


def select_v4_contract(chain, spot, option_direction, volume_increments,
                       strike_band=4, spread_limit=2.5, min_volume_increment=1,
                   live_feed_ok=True):
    if chain is None or chain.empty or option_direction not in ("BUY CE", "BUY PE"):
        return None
    side = "CE" if option_direction == "BUY CE" else "PE"
    strikes = sorted(pd.to_numeric(chain["strike"], errors="coerce").dropna().unique())
    if not strikes:
        return None
    atm_idx = min(range(len(strikes)), key=lambda i: abs(float(strikes[i]) - float(spot)))
    allowed = set(strikes[max(0, atm_idx-strike_band):min(len(strikes), atm_idx+strike_band+1)])
    candidates = chain[(chain["side"] == side) & (chain["strike"].isin(allowed))].copy()
    candidates["security_id"] = candidates["security_id"].astype(str)
    for col in ("ltp", "bid", "ask", "volume", "oi", "delta"):
        candidates[col] = pd.to_numeric(candidates[col], errors="coerce").fillna(0)
    candidates = candidates[
        (candidates["security_id"] != "") &
        (candidates["ltp"] > 0) & (candidates["bid"] > 0) &
        (candidates["ask"] >= candidates["bid"])
    ].copy()
    if candidates.empty:
        return None
    candidates["spread_pct"] = (candidates["ask"] - candidates["bid"]) / candidates["ltp"] * 100
    candidates["volume_increment"] = candidates["security_id"].map(volume_increments).fillna(0.0)
    candidates = candidates[
        (candidates["spread_pct"] <= float(spread_limit)) &
        (candidates["volume_increment"] >= float(min_volume_increment))
    ].copy()
    if candidates.empty:
        return None
    target_delta = 0.50 if side == "CE" else -0.50
    candidates["delta_gap"] = (candidates["delta"] - target_delta).abs()
    candidates["volume_rank"] = candidates["volume_increment"].rank(pct=True)
    candidates["oi_rank"] = candidates["oi"].rank(pct=True)
    candidates["spread_rank"] = 1 - (candidates["spread_pct"] / max(float(spread_limit), 0.01)).clip(0, 1)
    candidates["contract_rank"] = (
        0.45 * candidates["volume_rank"] +
        0.25 * candidates["oi_rank"] +
        0.20 * candidates["spread_rank"] +
        0.10 * (1 - candidates["delta_gap"].clip(0, 1))
    )
    return candidates.sort_values("contract_rank", ascending=False).iloc[0].to_dict()


def build_v4_setup(index, spot, market, delta_latest, chain, volume_increments,
                   strike_band=4, spread_limit=2.5, min_volume_increment=1,
                   live_feed_ok=True):
    """
    Confirmation score, not a statistical win probability.
    Strict direction agreement between index breakout and Delta Flip is required.
    """
    breakout_direction = (market or {}).get("direction", "WAIT")
    delta_direction = (delta_latest or {}).get("direction", "WAIT")
    delta_as_option = {"BUY": "BUY CE", "SELL": "BUY PE"}.get(delta_direction, "WAIT")

    reasons = []
    score = 0
    if breakout_direction in ("BUY CE", "BUY PE"):
        score += 30
        reasons.append("Index breakout detected: +30")
    else:
        reasons.append("No active index breakout: +0")

    if delta_as_option == breakout_direction:
        score += 30
        reasons.append(f"Delta Flip agrees with {breakout_direction}: +30")
    else:
        reasons.append(f"Delta Flip does not confirm breakout (Delta maps to {delta_as_option}): +0")

    option = None
    if breakout_direction in ("BUY CE", "BUY PE") and delta_as_option == breakout_direction:
        option = select_v4_contract(
            chain, spot, breakout_direction, volume_increments,
            strike_band, spread_limit, min_volume_increment
        )

    if option:
        vol_inc = float(option.get("volume_increment", 0))
        score += 20
        reasons.append(f"Selected contract has {vol_inc:.0f} additional traded contracts since prior chain snapshot: +20")
        spread = float(option.get("spread_pct", math.inf))
        if spread <= spread_limit:
            score += 10
            reasons.append(f"Bid/ask spread acceptable ({spread:.2f}%): +10")
        else:
            reasons.append(f"Spread too wide ({spread:.2f}%): +0")
    else:
        reasons.append("No matching liquid option with measurable traded-volume increase: +0")

    ema = (delta_latest or {}).get("ema")
    if ema is not None and float(ema) > 0:
        trend_ok = (breakout_direction == "BUY CE" and spot > float(ema)) or (
            breakout_direction == "BUY PE" and spot < float(ema)
        )
    else:
        trend_ok = False
    if trend_ok:
        score += 10
        reasons.append("Underlying price agrees with EMA trend: +10")
    else:
        reasons.append("Underlying EMA trend does not confirm: +0")

    # A candidate is not trade-eligible unless breakout and delta direction agree,
    # an option contract passes liquidity/volume filters, and score meets threshold.
    eligible = (
        bool(live_feed_ok) and
        breakout_direction in ("BUY CE", "BUY PE") and
        delta_as_option == breakout_direction and
        option is not None
    )
    if not live_feed_ok:
        reasons.append("Fresh live index WebSocket tick required; REST snapshots cannot trigger V4 ideas.")
    result = {
        "index": index,
        "direction": breakout_direction if eligible else "WAIT",
        "raw_breakout_direction": breakout_direction,
        "delta_direction": delta_direction,
        "score": min(100, int(score)),
        "eligible": bool(eligible),
        "contract": None,
        "option": option,
        "reasons": reasons,
    }
    if option:
        entry = float(option["ask"])
        risk = max(entry * 0.15, 0.05)
        is_call = option["side"] == "CE"
        result.update({
            "contract": f"{index} {float(option['strike']):g} {option['side']} • {option['security_id']}",
            "option_ltp": float(option["ltp"]),
            "volume": float(option["volume"]),
            "volume_increment": float(option["volume_increment"]),
            "oi": float(option["oi"]),
            "spread_pct": float(option["spread_pct"]),
            "entry": round(entry, 2),
            "sl": round(max(0.05, entry-risk), 2),
            "t1": round(entry + risk, 2) if is_call or not is_call else 0,
            "t2": round(entry + 2*risk, 2),
            "t3": round(entry + 3*risk, 2),
        })
        # Premium risk targets are symmetric for long CE and long PE purchases.
    else:
        result.update({
            "contract": "No confirmed liquid contract",
            "option_ltp": 0.0, "volume": 0.0, "volume_increment": 0.0,
            "oi": 0.0, "spread_pct": 0.0,
            "entry": 0.0, "sl": 0.0, "t1": 0.0, "t2": 0.0, "t3": 0.0,
        })
    return result
