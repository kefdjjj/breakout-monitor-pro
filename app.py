import os
import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st
from streamlit_autorefresh import st_autorefresh
from dotenv import load_dotenv

from dhan_client import DhanGateway
from engine import normalize_chain, BreakoutEngine, choose_option, build_gex_table, make_signal
from market_stream import IndexFeed
from delta_flip import DeltaFlipMonitor
from candle_store import CandleStore
from v4_confirmation import option_volume_increments, build_v4_setup
from v5_analytics import (
    timeframe_status, supertrend, session_vwap, detect_false_breakout,
    premium_momentum, rank_option_strength, price_only_backtest
)
from tsq_option import (
    OptionPremiumBars, select_atm_contract, calculate_tsq, load_or_fetch_option_history
)
from nr7_option import calculate_nr7

load_dotenv()
IST = ZoneInfo("Asia/Kolkata")

def get_secret(name, default=""):
    """Read local .env first, then Streamlit Community Cloud secrets."""
    value = os.getenv(name, default)
    if value:
        return value
    try:
        return str(st.secrets.get(name, default))
    except Exception:
        return default
st.set_page_config(page_title="Breakout Monitor Pro | Dhan", layout="wide")
st.title("BREAKOUT MONITOR PRO")
st.caption("NIFTY + SENSEX • GEX / OI / Volume • Manual trade approval • DhanHQ")

CFG = json.loads(open("config.json", encoding="utf-8").read())

with st.sidebar:
    st.header("Dhan connection")
    cid = st.text_input("Client ID", value=get_secret("DHAN_CLIENT_ID", ""))
    token = st.text_input("Access token", value=get_secret("DHAN_ACCESS_TOKEN", ""), type="password")
    st.caption("Credentials are used locally and are not written into the project.")
    st.divider()
    st.header("Scanner controls")
    refresh = st.select_slider("Dashboard refresh", options=[5, 8, 10, 15, 20], value=8)
    threshold = st.slider("Minimum setup score", 55, 95, 75, 5)
    strike_band = st.slider("Strike distance from ATM", 1, 10, 4)
    spread_limit = st.slider("Maximum spread (%)", 0.5, 8.0, 2.5, 0.5)
    st.divider()
    use_ws = st.toggle("Use live index WebSocket", value=True)
    st.caption("WebSocket is used for index ticks. Option-chain analytics remain REST snapshots.")
    st.divider()
    st.header("DELTA FLIP PRO settings")
    delta_length = st.number_input("Delta smoothing", 1, 100, 14)
    delta_threshold = st.number_input("Delta flip threshold (%)", 1.0, 100.0, 10.0, 1.0)
    use_cumulative = st.checkbox("Cumulative delta filter", value=True)
    ema_length = st.number_input("Trend EMA", 1, 500, 200)
    use_ema = st.checkbox("Enable EMA filter", value=True)
    volume_length = st.number_input("Volume average", 1, 200, 20)
    volume_multiplier = st.number_input("Volume multiplier", 0.1, 5.0, 1.0, 0.1)
    use_volume = st.checkbox("Enable volume filter", value=True)
    atr_length = st.number_input("ATR length", 1, 100, 14)
    sl_multiplier = st.number_input("Stop loss ATR", 0.1, 10.0, 1.5, 0.1)
    rr1 = st.number_input("Target 1 RR", 0.1, 10.0, 1.0, 0.1)
    rr2 = st.number_input("Target 2 RR", 0.1, 10.0, 2.0, 0.1)
    rr3 = st.number_input("Target 3 RR", 0.1, 10.0, 3.0, 0.1)
    st.divider()
    st.header("V4 breakout + Delta confirmation")
    v4_min_score = st.slider("V4 minimum confirmation score", 50, 100, 80, 5)
    v4_min_volume_increment = st.number_input("Minimum option volume increase", min_value=1, max_value=100000, value=1, step=1)
    st.caption("Option volume increase is measured from successive Dhan option-chain snapshots.")
    st.divider()
    st.header("V5 filters")
    v5_use_mtf = st.checkbox("Require 1m/3m/5m trend alignment", value=False)
    v5_use_supertrend = st.checkbox("Require Supertrend alignment", value=False)
    v5_use_vwap = st.checkbox("Require price-only VWAP proxy alignment", value=False)
    v5_use_premium = st.checkbox("Require option premium momentum", value=False)
    v5_min_premium_change = st.number_input("Minimum option premium change (%)", 0.0, 20.0, 0.2, 0.1)
    st.divider()
    st.header("TSQ option indicator")
    tsq_trend_len = st.number_input("TSQ trend length", 10, 200, 50)
    tsq_stats_len = st.number_input("Stress lookback", 5, 100, 20)
    tsq_stress_sigma = st.number_input("Stress threshold (sigma)", 0.5, 5.0, 2.0, 0.1)
    tsq_channel_len = st.number_input("Regression channel length", 10, 300, 50)
    tsq_ema_len = st.number_input("HA EMA filter length", 1, 500, 50)
    tsq_atr_len = st.number_input("TSQ ATR length", 1, 100, 14)
    tsq_sl_atr = st.number_input("TSQ stop loss ATR", 0.1, 10.0, 1.5, 0.1)
    st.divider()
    st.header("NR7 options breakout")
    nr7_buffer = st.number_input("NR7 breakout buffer (%)", 0.0, 2.0, 0.05, 0.05)
    nr7_atr_period = st.number_input("NR7 ATR period", 2, 50, 14)
    st.caption("NR7 uses the narrowest range among seven completed option candles. Breakouts require a completed candle close.")
    st.warning("MANUAL MODE: no order-placement code or order API calls.")


def resample_completed_option_bars(frame, minutes):
    """Aggregate completed one-minute option-premium candles into completed N-minute bars."""
    if frame is None or frame.empty:
        return pd.DataFrame(columns=["time", "open", "high", "low", "close", "volume"])
    d = frame.copy()
    d["time"] = pd.to_datetime(d["time"], errors="coerce")
    for col in ("open", "high", "low", "close"):
        d[col] = pd.to_numeric(d[col], errors="coerce")
    d["volume"] = pd.to_numeric(d.get("volume", 0), errors="coerce").fillna(0)
    d = d.dropna(subset=["time", "open", "high", "low", "close"]).sort_values("time")
    d = d.drop_duplicates("time", keep="last")
    if int(minutes) > 1:
        d = d.set_index("time").resample(
            f"{int(minutes)}min", origin="start_day", label="left", closed="left"
        ).agg({"open":"first","high":"max","low":"min","close":"last","volume":"sum"}).dropna().reset_index()
    now = pd.Timestamp.now(tz="Asia/Kolkata")
    times = pd.to_datetime(d["time"], errors="coerce")
    if times.dt.tz is None:
        times = times.dt.tz_localize("Asia/Kolkata")
    else:
        times = times.dt.tz_convert("Asia/Kolkata")
    return d.loc[times + pd.Timedelta(minutes=int(minutes)) <= now].reset_index(drop=True)


st_autorefresh(interval=refresh * 1000, key="refresh_loop")

if not cid or not token:
    st.info("Enter your Dhan credentials in the sidebar or create a local .env file from .env.example.")
    st.markdown("""
    **Start-up**
    1. Extract the ZIP.
    2. Rename `.env.example` to `.env` and add your Dhan credentials.
    3. Verify the SENSEX index security ID in `config.json` using the latest Dhan scrip master.
    4. Run `start.bat`.
    """)
    st.stop()

@st.cache_resource
def get_gateway(client_id, access_token):
    return DhanGateway(client_id, access_token)

gw = get_gateway(cid, token)

if "engines_v2" not in st.session_state:
    st.session_state.engines_v2 = {k: BreakoutEngine() for k in CFG["underlyings"]}
if "feed_v2" not in st.session_state:
    st.session_state.feed_v2 = None
if "approvals" not in st.session_state:
    st.session_state.approvals = {}
if "rejections" not in st.session_state:
    st.session_state.rejections = set()
if "signals" not in st.session_state:
    st.session_state.signals = {}
if "v4_previous_chain" not in st.session_state:
    st.session_state.v4_previous_chain = {}
if "v4_volume_increments" not in st.session_state:
    st.session_state.v4_volume_increments = {}
if "v4_market_state" not in st.session_state:
    st.session_state.v4_market_state = {}
if "last_chain_time" not in st.session_state:
    st.session_state.last_chain_time = {}
if "delta_flip_monitors" not in st.session_state:
    st.session_state.delta_flip_monitors = {}

delta_settings = {
    "delta_length": int(delta_length), "delta_threshold": float(delta_threshold),
    "use_cumulative": bool(use_cumulative), "ema_length": int(ema_length),
    "use_ema": bool(use_ema), "volume_length": int(volume_length),
    "volume_multiplier": float(volume_multiplier), "use_volume": bool(use_volume),
    "atr_length": int(atr_length), "sl_multiplier": float(sl_multiplier),
    "rr1": float(rr1), "rr2": float(rr2), "rr3": float(rr3),
}
for monitor_key in CFG["underlyings"]:
    existing = st.session_state.delta_flip_monitors.get(monitor_key)
    if existing is None or getattr(existing, "_settings", None) != delta_settings:
        monitor = DeltaFlipMonitor(**delta_settings)
        monitor._settings = delta_settings.copy()
        st.session_state.delta_flip_monitors[monitor_key] = monitor

# SQLite persistence: survives Streamlit reruns and ordinary app process restarts
# when the deployment filesystem is retained. Streamlit Community Cloud storage
# can be ephemeral across rebuilds/redeployments; see README.
if "candle_store_v3" not in st.session_state:
    st.session_state.candle_store_v3 = CandleStore(
        os.getenv("DELTA_CANDLE_DB", "data/delta_flip_candles.sqlite3")
    )
if "delta_history_loaded_v3" not in st.session_state:
    st.session_state.delta_history_loaded_v3 = {}

for history_key, history_spec in CFG["underlyings"].items():
    if st.session_state.delta_history_loaded_v3.get(history_key):
        continue
    monitor = st.session_state.delta_flip_monitors[history_key]
    store = st.session_state.candle_store_v3
    cached = store.load(history_key, limit=3000)
    if not cached.empty:
        monitor.load_history(cached.rename(columns={"historical_volume": "volume"}))
    history_error = None
    try:
        from datetime import timedelta
        history_to = datetime.now(IST).date()
        history_from = history_to - timedelta(days=5)
        raw_history = gw.historical_intraday(
            security_id=history_spec["security_id"],
            segment=history_spec.get("segment", "IDX_I"),
            instrument_type=history_spec.get("instrument_type", "INDEX"),
            from_date=history_from.strftime("%Y-%m-%d"),
            to_date=history_to.strftime("%Y-%m-%d"),
            interval=1,
        )
        timestamps = raw_history.get("timestamp") or raw_history.get("start_Time") or raw_history.get("start_time") or []
        fields = {name: raw_history.get(name, []) for name in ("open", "high", "low", "close")}
        volume_values = raw_history.get("volume") or []
        n = min([len(timestamps)] + [len(v) for v in fields.values() if isinstance(v, (list, tuple))])
        if not isinstance(volume_values, (list, tuple)):
            volume_values = []
        rows = []
        now_minute = datetime.now(IST).replace(second=0, microsecond=0)
        for i in range(n):
            stamp = timestamps[i]
            if isinstance(stamp, (int, float)):
                ts = datetime.fromtimestamp(float(stamp), IST)
            else:
                ts = pd.Timestamp(stamp)
                ts = ts.tz_localize(IST) if ts.tzinfo is None else ts.tz_convert(IST)
            ts = pd.Timestamp(ts).replace(second=0, microsecond=0)
            # Historical API can include the still-forming current minute; never seed it.
            if ts >= pd.Timestamp(now_minute):
                continue
            o, h, l, c = (float(fields[k][i]) for k in ("open", "high", "low", "close"))
            vol = float(volume_values[i] or 0) if i < len(volume_values) else 0.0
            if min(o, h, l, c) <= 0 or h < max(o, c) or l > min(o, c):
                continue
            rows.append({
                "time": ts, "open": o, "high": h, "low": l, "close": c,
                "historical_volume": vol, "source": "historical"
            })
        if rows:
            store.upsert(history_key, rows)
            hist_df = pd.DataFrame(rows).rename(columns={"historical_volume": "volume"})
            monitor.load_history(hist_df)
        elif cached.empty:
            history_error = "Dhan returned no completed one-minute historical candles."
    except Exception as exc:
        history_error = str(exc)
    st.session_state.delta_history_loaded_v3[history_key] = {
        "error": history_error,
        "loaded": monitor.snapshot()["historical_count"],
    }

# Start one shared feed for both index instruments. Index security IDs are configurable.
if use_ws and st.session_state.feed_v2 is None:
    try:
        instruments = [
            (0, str(v["security_id"]), 15)
            for v in CFG["underlyings"].values()
            if v.get("security_id")
        ]
        st.session_state.feed_v2 = IndexFeed(cid, token, instruments)
        st.session_state.feed_v2.start()
    except Exception as exc:
        st.warning(f"Index WebSocket could not start: {exc}")
elif not use_ws and st.session_state.feed_v2 is not None:
    try:
        st.session_state.feed_v2.stop()
    finally:
        st.session_state.feed_v2 = None

now = datetime.now(IST)
st.caption(f"Local market clock: {now:%d %b %Y %H:%M:%S} IST | refresh {refresh}s | execution: manual only")

if now.weekday() >= 5 or now.hour < 9 or (now.hour == 9 and now.minute < 15) or now.hour > 15 or (now.hour == 15 and now.minute > 30):
    st.warning("Outside regular market hours. Do not interpret old snapshots as live signals.")

tabs = st.tabs(["Live scanner", "GEX & option chain", "DELTA FLIP PRO", "V4 CE / PE confirmation", "V5 MTF & backtest", "TSQ Option Monitor", "NR7 Options Breakout", "Manual approval log", "Setup & diagnostics"])
signal_rows = []

with tabs[0]:
    cols = st.columns(2)
    for ix, (key, spec) in enumerate(CFG["underlyings"].items()):
        with cols[ix]:
            st.subheader(spec["label"])
            try:
                expiry_list = gw.expiry_list(int(spec["security_id"]), spec["segment"])
                if not expiry_list:
                    raise RuntimeError("Dhan returned no expiry dates.")
                expiry_key = f"expiry_{key}"
                if expiry_key not in st.session_state or st.session_state[expiry_key] not in expiry_list:
                    st.session_state[expiry_key] = expiry_list[0]
                expiry = st.selectbox("Expiry", expiry_list, index=expiry_list.index(st.session_state[expiry_key]), key=f"expiry_select_{key}")
                st.session_state[expiry_key] = expiry

                # Keep option-chain REST snapshots at a conservative cadence.
                # Dhan enforces one unique option-chain request every 3 seconds;
                # DhanGateway also spaces NIFTY/SENSEX requests globally.
                last_t = st.session_state.last_chain_time.get(key)
                should_fetch = last_t is None or (now - last_t).total_seconds() >= max(8, refresh)
                if should_fetch:
                    response = gw.option_chain(int(spec["security_id"]), spec["segment"], expiry)
                    # DhanGateway now returns the normalized payload containing last_price + oc.
                    payload = response
                    if not payload or "oc" not in payload:
                        raise RuntimeError(f"Empty/invalid option-chain payload: {payload}")
                    fresh_chain = normalize_chain(payload)
                    previous_chain = st.session_state.candle_store_v3.load_option_volume_snapshot(key)
                    st.session_state.v4_volume_increments[key] = option_volume_increments(
                        fresh_chain, previous_chain
                    )
                    previous_quotes = st.session_state.candle_store_v3.load_option_quote_snapshot(key)
                    st.session_state[f"v5_premium_changes_{key}"] = premium_momentum(
                        fresh_chain, previous_quotes
                    )
                    st.session_state.candle_store_v3.save_option_volume_snapshot(
                        key, fresh_chain, now
                    )
                    st.session_state.candle_store_v3.save_option_quote_snapshot(
                        key, fresh_chain, now
                    )
                    st.session_state.v4_previous_chain[key] = fresh_chain.copy()
                    st.session_state[f"chain_{key}"] = payload
                    st.session_state.last_chain_time[key] = now
                payload = st.session_state.get(f"chain_{key}", {})
                chain = normalize_chain(payload)
                rest_spot = float(payload.get("last_price") or 0)
                ws_tick = st.session_state.feed_v2.latest(str(spec["security_id"])) if (use_ws and st.session_state.feed_v2) else None
                tick_age = (
                    (datetime.now(IST) - ws_tick["time"]).total_seconds()
                    if ws_tick and ws_tick.get("time") else None
                )
                # Only trust a recent WebSocket tick. Outside market hours, use
                # the REST underlying last_price as a snapshot, not as a live tick.
                ws_is_fresh = (
                    ws_tick is not None
                    and ws_tick.get("ltp") is not None
                    and tick_age is not None
                    and tick_age <= 10
                )
                spot = float(ws_tick["ltp"]) if ws_is_fresh else rest_spot
                active_feed = "WebSocket" if ws_is_fresh else "Option-chain REST snapshot"
                if spot <= 0 or chain.empty:
                    st.error("No valid spot / option-chain data. Check API access and security ID.")
                    continue

                engine = st.session_state.engines_v2[key]
                # Replay buffered WebSocket ticks into the 1-minute bar builder so
                # a Streamlit rerun does not discard the ticks received between refreshes.
                buffered_ticks = st.session_state.feed_v2.drain(str(spec["security_id"])) if (use_ws and st.session_state.feed_v2) else []
                if buffered_ticks:
                    market = None
                    for tick_index, tick in enumerate(buffered_ticks):
                        tick_chain = chain if tick_index == len(buffered_ticks) - 1 else pd.DataFrame()
                        market = engine.update(float(tick["ltp"]), tick_chain, tick["time"])
                        closed_delta_bar = st.session_state.delta_flip_monitors[key].update_tick(
                            float(tick["ltp"]), tick["time"]
                        )
                        if closed_delta_bar:
                            st.session_state.candle_store_v3.upsert(key, [{
                                "time": closed_delta_bar["time"],
                                "open": closed_delta_bar["open"],
                                "high": closed_delta_bar["high"],
                                "low": closed_delta_bar["low"],
                                "close": closed_delta_bar["close"],
                                "historical_volume": 0,
                                "tick_volume": closed_delta_bar.get("tick_volume", 0),
                                "source": "live"
                            }])
                    spot = float(buffered_ticks[-1]["ltp"])
                else:
                    market = engine.update(spot, chain)
                option = choose_option(chain, spot, market["direction"], strike_band, spread_limit)
                signal = make_signal(spec["label"], spot, market, option)
                st.session_state.v4_market_state[key] = {
                    "spot": float(spot),
                    "market": market,
                    "chain": chain.copy(),
                    "expiry": expiry,
                    "feed": active_feed,
                    "tick_age": tick_age,
                }
                signal["expiry"] = expiry
                signal["underlying_security_id"] = str(spec["security_id"])
                signal["option_security_id"] = str(option["security_id"]) if option else ""
                signal["timestamp"] = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
                signal["feed"] = active_feed
                signal["tick_age"] = round(tick_age, 1) if tick_age is not None else None
                st.session_state.signals[key] = signal
                signal_rows.append(signal)

                a, b, c = st.columns(3)
                a.metric("Spot", f"{spot:,.2f}")
                b.metric("Bias", market["direction"])
                c.metric("Setup score", f"{signal['score']}/100")
                if use_ws and ws_tick and tick_age is not None and tick_age > 10:
                    st.warning(
                        f"Index WebSocket tick is stale ({tick_age:.1f}s). "
                        "Using the option-chain REST spot snapshot instead; "
                        "do not treat it as a live breakout tick."
                    )
                elif signal["direction"] != "WAIT" and signal["score"] >= threshold and option:
                    st.success(f"TRADE IDEA: {signal['direction']} • {signal['score']}/100")
                else:
                    st.info("WAIT / SETUP NOT CONFIRMED")

                st.write(f"**Suggested contract:** {signal['contract']}")
                st.write(f"**Expiry:** {expiry} | **Option LTP:** ₹{signal['option_ltp']:.2f} | **Spread:** {signal['spread_pct']:.2f}%")
                st.write(f"**Suggested entry:** ₹{signal['entry']:.2f} | **SL:** ₹{signal['sl']:.2f}")
                st.write(f"**T1:** ₹{signal['t1']:.2f} | **T2:** ₹{signal['t2']:.2f} | **T3:** ₹{signal['t3']:.2f}")
                with st.expander("Signal explanation and filters"):
                    for reason in signal["reasons"]:
                        st.write("• " + reason)
                    st.caption("This is a rule-based setup score, not a calibrated win probability.")
                eligible = signal["direction"] != "WAIT" and signal["score"] >= threshold and option is not None
                approval_key = f"{key}:{expiry}:{signal['option_security_id']}:{signal['timestamp'][:15]}"
                if eligible and approval_key not in st.session_state.approvals and approval_key not in st.session_state.rejections:
                    st.warning("Review the contract, spread, entry and risk before approving this idea.")
                    left, right = st.columns(2)
                    with left:
                        if st.button(f"Approve for manual trade review — {key}", key=f"approve_{key}"):
                            st.session_state.approvals[approval_key] = {
                                **signal, "approval_status": "APPROVED FOR MANUAL REVIEW",
                                "approved_at": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
                            }
                            st.rerun()
                    with right:
                        if st.button(f"Reject idea — {key}", key=f"reject_{key}"):
                            st.session_state.rejections.add(approval_key)
                            st.rerun()
                elif approval_key in st.session_state.approvals:
                    st.success("Approved for manual review. No order was placed.")
            except Exception as exc:
                st.error(f"{spec['label']} error: {exc}")
                st.caption("No new option-chain snapshot was accepted. Previous cached data, if any, must not be treated as a fresh live option quote.")

    st.divider()
    st.subheader("Ranked watchlist")
    if signal_rows:
        df = pd.DataFrame(signal_rows)
        st.dataframe(df[["index", "direction", "score", "contract", "option_ltp", "entry", "sl", "t1", "t2", "t3", "feed"]].sort_values("score", ascending=False), use_container_width=True, hide_index=True)
    else:
        st.info("Waiting for Dhan data.")

with tabs[1]:
    st.subheader("Strike-wise GEX / OI monitor")
    st.caption(
        "GEX is an estimated gamma-weighted OI proxy. Open interest does not reveal "
        "whether customers or dealers are net long/short options; this is NOT true dealer positioning."
    )

    for key, spec in CFG["underlyings"].items():
        payload = st.session_state.get(f"chain_{key}", {})
        if not payload:
            st.info(f"{spec['label']}: no option-chain snapshot is available yet.")
            continue

        chain = normalize_chain(payload)
        spot = float(payload.get("last_price") or 0)
        st.markdown(f"**{spec['label']}** — REST underlying LTP: {spot:,.2f}")

        if chain.empty:
            st.warning("No option contracts could be parsed from this option-chain response.")
            continue

        gex = build_gex_table(chain, spot)
        if gex.empty:
            st.warning("No gamma/OI fields are available for this chain snapshot.")
            continue

        # Select strikes nearest to spot, rather than taking the highest strikes.
        gex = gex.copy()
        gex["distance_from_spot"] = (gex["strike"] - spot).abs()
        near_gex = (
            gex.nsmallest(25, "distance_from_spot")
               .sort_values("strike")
               .drop(columns=["distance_from_spot"])
        )

        st.dataframe(
            near_gex,
            use_container_width=True,
            hide_index=True
        )

        # OI walls are calculated from the complete chain, not just the visible 25 strikes.
        call_candidates = gex[gex["call_oi"] > 0]
        put_candidates = gex[gex["put_oi"] > 0]

        left, right = st.columns(2)
        if not call_candidates.empty:
            call_wall = call_candidates.loc[call_candidates["call_oi"].idxmax()]
            left.metric(
                "Largest call OI strike",
                f"{call_wall['strike']:,.0f}",
                f"OI {call_wall['call_oi']:,.0f}"
            )
        else:
            left.metric("Largest call OI strike", "Unavailable")

        if not put_candidates.empty:
            put_wall = put_candidates.loc[put_candidates["put_oi"].idxmax()]
            right.metric(
                "Largest put OI strike",
                f"{put_wall['strike']:,.0f}",
                f"OI {put_wall['put_oi']:,.0f}"
            )
        else:
            right.metric("Largest put OI strike", "Unavailable")

        if not (gex["call_oi"].gt(0).any() or gex["put_oi"].gt(0).any()):
            st.error(
                "The parsed option chain contains zero call and put OI across all strikes. "
                "Check the raw Dhan response and security ID before relying on this display."
            )

        st.bar_chart(
            near_gex.set_index("strike")[["net_gex_proxy"]],
            use_container_width=True
        )

        with st.expander(f"{spec['label']} parsed option-chain diagnostics"):
            nonzero_counts = {
                field: int((chain[field] > 0).sum())
                for field in ("ltp", "oi", "volume", "gamma", "bid", "ask")
                if field in chain.columns
            }
            st.json({
                "selected_expiry": st.session_state.get(f"expiry_{key}"),
                "REST_spot": spot,
                "parsed_contract_rows": int(len(chain)),
                "strike_count": int(chain["strike"].nunique()),
                "strike_min": float(chain["strike"].min()),
                "strike_max": float(chain["strike"].max()),
                "contracts_with_nonzero_values": nonzero_counts,
            })

with tabs[2]:
    st.subheader("DELTA FLIP PRO — Multi-Timeframe BUY / SELL monitor")
    st.caption("Signals are evaluated on completed 1m, 3m, 5m and 15m candles aggregated from the live index tick-built 1m stream.")
    st.warning(
        "Index volume is unavailable as exchange-traded volume. Delta, cumulative delta and volume filters use "
        "live WebSocket tick-count activity as a proxy. Higher-timeframe activity sums the constituent 1m tick counts."
    )
    for key, spec in CFG["underlyings"].items():
        monitor = st.session_state.delta_flip_monitors[key]
        st.markdown(f"### {spec['label']}")
        mtf_results = [monitor.calculate_timeframe(tf) for tf in (1, 3, 5, 15)]
        rows = []
        for item in mtf_results:
            rows.append({
                "Timeframe": item["timeframe"], "Status": "READY" if item.get("ready") else "WARMING UP",
                "Signal": item.get("direction", "WAIT"),
                "Close": round(item["close"], 2) if item.get("ready") else "—",
                "Delta %": round(item["delta_percent"], 2) if item.get("ready") else "—",
                "Trend EMA": round(item["ema"], 2) if item.get("ready") else "—",
                "Tick proxy": round(item["volume_proxy"], 0) if item.get("ready") else "—",
                "Completed bars": item.get("bars", 0),
            })
        st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)
        for item in mtf_results:
            with st.expander(f"{item['timeframe']} DELTA FLIP — {item.get('direction','WAIT')}"):
                if not item.get("ready"):
                    st.info(item.get("reason", "Waiting for completed candles."))
                    continue
                a,b,c,d = st.columns(4)
                a.metric("Signal", item["direction"])
                b.metric("Smoothed delta", f"{item['delta_percent']:.2f}%")
                c.metric("Trend EMA", f"{item['ema']:,.2f}")
                d.metric("ATR", f"{item['atr']:.2f}")
                st.write(
                    f"**Close:** {item['close']:,.2f} | **Tick activity proxy:** {item['volume_proxy']:.0f} | "
                    f"**Average activity:** {item['average_volume_proxy']:.1f} | "
                    f"**Cumulative delta proxy:** {item['cumulative_delta']:.1f}"
                )
                if item["entry"] is not None:
                    st.write(
                        f"**Entry:** {item['entry']:,.2f} | **SL:** {item['sl']:,.2f} | "
                        f"**T1:** {item['t1']:,.2f} | **T2:** {item['t2']:,.2f} | **T3:** {item['t3']:,.2f}"
                    )
                st.caption(f"Latest completed {item['timeframe']} candle: {item['time']} | Completed bars: {item['bars']} | Live HTF bars: {item.get('live_bars',0)}")
        snap = monitor.snapshot()
        if snap["bars"]:
            chart = pd.DataFrame(snap["bars"]).set_index("time")
            st.line_chart(chart[["close"]].tail(250), height=180)

with tabs[3]:
    st.subheader("V4 — Breakout + DELTA FLIP + Option Volume")
    st.caption(
        "A confirmation monitor for long CE / long PE ideas. It requires the index breakout and "
        "Delta Flip direction to agree, plus a liquid option contract with a measurable increase "
        "in traded volume between option-chain snapshots."
    )
    st.warning(
        "The option-chain `volume` field is cumulative traded contract volume; this monitor estimates "
        "newly traded volume by subtracting successive REST snapshots. It is not tick-by-tick option "
        "order-flow delta. Scores are rule-based confirmations, not calibrated win probabilities."
    )

    for key, spec in CFG["underlyings"].items():
        state = st.session_state.v4_market_state.get(key)
        monitor = st.session_state.delta_flip_monitors[key]
        delta_latest = monitor.snapshot()["latest"]
        st.markdown(f"### {spec['label']}")
        if not state:
            st.info("Waiting for the live scanner to obtain an option-chain snapshot and index data.")
            continue

        v4 = build_v4_setup(
            index=spec["label"],
            spot=state["spot"],
            market=state["market"],
            delta_latest=delta_latest,
            chain=state["chain"],
            volume_increments=st.session_state.v4_volume_increments.get(key, {}),
            strike_band=int(strike_band),
            spread_limit=float(spread_limit),
            min_volume_increment=int(v4_min_volume_increment),
            live_feed_ok=(
                state.get("feed") == "WebSocket"
                and state.get("tick_age") is not None
                and state.get("tick_age") <= 10
            ),
        )
        st.session_state[f"v4_candidate_{key}"] = v4
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Confirmation", v4["direction"])
        c2.metric("Setup score", f"{v4['score']}/100")
        c3.metric("Underlying", f"{state['spot']:,.2f}")
        c4.metric("Delta Flip", v4["delta_direction"])

        if v4["eligible"] and v4["score"] >= v4_min_score:
            st.success(f"CONFIRMED MANUAL IDEA: {v4['direction']} · {v4['score']}/100")
        elif v4["eligible"]:
            st.info(f"Candidate detected, but score is below your {v4_min_score}/100 threshold.")
        else:
            st.info("WAIT — breakout, Delta Flip and option-contract filters are not all aligned.")

        st.write(f"**Contract:** {v4['contract']}")
        st.write(
            f"**Expiry:** {state['expiry']} | **Option LTP:** ₹{v4['option_ltp']:.2f} | "
            f"**Bid/ask spread:** {v4['spread_pct']:.2f}%"
        )
        st.write(
            f"**Traded volume:** {v4['volume']:.0f} | "
            f"**Increase since previous snapshot:** {v4['volume_increment']:.0f} | "
            f"**OI:** {v4['oi']:.0f}"
        )
        st.write(
            f"**Suggested option entry:** ₹{v4['entry']:.2f} | **SL:** ₹{v4['sl']:.2f} | "
            f"**T1:** ₹{v4['t1']:.2f} | **T2:** ₹{v4['t2']:.2f} | **T3:** ₹{v4['t3']:.2f}"
        )
        with st.expander("V4 score explanation"):
            for reason in v4["reasons"]:
                st.write("• " + reason)

        if v4["eligible"] and v4["score"] >= v4_min_score:
            option_id = str((v4.get("option") or {}).get("security_id", ""))
            approval_key = f"V4:{key}:{state['expiry']}:{option_id}:{datetime.now(IST).strftime('%Y%m%d%H%M')}"
            if approval_key not in st.session_state.approvals and approval_key not in st.session_state.rejections:
                st.warning("Manual review only. Confirm live quote, expiry, spread and risk before acting.")
                left, right = st.columns(2)
                with left:
                    if st.button(f"Approve V4 idea — {key}", key=f"v4_approve_{key}"):
                        st.session_state.approvals[approval_key] = {
                            **v4,
                            "expiry": state["expiry"],
                            "approval_status": "APPROVED FOR MANUAL REVIEW — NO ORDER PLACED",
                            "approved_at": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S"),
                        }
                        st.rerun()
                with right:
                    if st.button(f"Reject V4 idea — {key}", key=f"v4_reject_{key}"):
                        st.session_state.rejections.add(approval_key)
                        st.rerun()
        st.divider()

with tabs[4]:
    st.subheader("V5 — Multi-timeframe, premium strength & backtest")
    st.caption(
        "Completed-bar trend context, Supertrend, session VWAP proxy, false-breakout detection, "
        "option premium momentum and historical price-only strategy statistics."
    )
    st.warning(
        "Index feeds do not provide traded index volume. The session VWAP is therefore an equal-weighted "
        "typical-price proxy, not exchange VWAP. Backtest statistics use price-only EMA + 15-bar breakout "
        "rules and do not reproduce the live Delta Flip tick-activity filter or option-premium execution."
    )

    for key, spec in CFG["underlyings"].items():
        st.markdown(f"### {spec['label']}")
        state = st.session_state.v4_market_state.get(key)
        cached_bars = st.session_state.candle_store_v3.load(key, limit=3000)
        if cached_bars.empty:
            st.info("Waiting for stored completed one-minute candles.")
            continue

        tfs = [timeframe_status(cached_bars, m) for m in (1, 3, 5, 15)]
        st.dataframe(pd.DataFrame(tfs), use_container_width=True, hide_index=True)

        st_line = supertrend(cached_bars, period=10, multiplier=3.0)
        vwap_proxy = session_vwap(cached_bars)
        false_break = detect_false_breakout(cached_bars, lookback=15)
        latest_close = float(cached_bars.close.iloc[-1])
        c1, c2, c3 = st.columns(3)
        c1.metric("Supertrend", st_line["direction"])
        c2.metric("VWAP price proxy", f"{vwap_proxy:,.2f}" if vwap_proxy else "N/A")
        c3.metric("Latest closed close", f"{latest_close:,.2f}")
        st.write(f"**False-breakout check:** {false_break['status']}")
        if false_break.get("level") is not None:
            st.write(f"**Rejected breakout level:** {false_break['level']:,.2f}")

        # Option premium momentum and CE/PE strength rankings from persisted successive snapshots.
        if state:
            current_chain = state["chain"]
            changes = st.session_state.get(f"v5_premium_changes_{key}", {})
            increments = st.session_state.v4_volume_increments.get(key, {})
            ranked = rank_option_strength(current_chain, changes, increments, state["spot"])
            if not ranked.empty:
                st.markdown("**CE / PE strength ranking**")
                display_cols = [
                    c for c in [
                        "strike", "side", "ltp", "premium_change_pct",
                        "volume_increment", "oi", "delta", "spread_pct", "strength_score"
                    ] if c in ranked.columns
                ]
                st.dataframe(ranked[display_cols].head(20), use_container_width=True, hide_index=True)
            else:
                st.info("Option strength ranking is waiting for comparable option-chain snapshots.")
        else:
            st.info("Option premium ranking will appear after the live scanner has fetched an option chain.")

        bt = price_only_backtest(cached_bars)
        st.markdown("**Historical price-only backtest**")
        b1, b2, b3, b4 = st.columns(4)
        b1.metric("Trades", str(bt.get("trades", 0)))
        b2.metric("Win rate", f"{bt['win_rate']:.1f}%" if bt.get("win_rate") is not None else "N/A")
        b3.metric("Net result", f"{bt.get('net_r', 0):.2f}R")
        pf = bt.get("profit_factor")
        b4.metric("Profit factor", "∞" if pf == float("inf") else f"{pf:.2f}" if pf is not None else "N/A")
        st.caption(bt.get("note", ""))

        # Apply optional filters as a separate confirmation summary; do not alter the raw V4 signal.
        if state:
            delta_latest = st.session_state.delta_flip_monitors[key].snapshot()["latest"]
            direction = (state.get("market") or {}).get("direction", "WAIT")
            side = "CE" if direction == "BUY CE" else "PE" if direction == "BUY PE" else ""
            checks = []
            if v5_use_mtf:
                align = direction in ("BUY CE", "BUY PE") and all(
                    x["direction"] == ("BULLISH" if direction == "BUY CE" else "BEARISH")
                    for x in tfs if x["timeframe"] in ("1m", "3m", "5m") and x["status"] == "READY"
                )
                enough = all(x["status"] == "READY" for x in tfs if x["timeframe"] in ("1m", "3m", "5m"))
                checks.append(("MTF 1m/3m/5m", bool(enough and align)))
            if v5_use_supertrend:
                checks.append(("Supertrend", direction in ("BUY CE", "BUY PE") and
                               st_line["direction"] == ("BULLISH" if direction == "BUY CE" else "BEARISH")))
            if v5_use_vwap:
                checks.append(("VWAP proxy", direction in ("BUY CE", "BUY PE") and vwap_proxy is not None and (
                    latest_close > vwap_proxy if direction == "BUY CE" else latest_close < vwap_proxy
                )))
            if v5_use_premium:
                opt = (st.session_state.get(f"chain_{key}") or {})
                v4_option = None
                # Resolve current V4 candidate from its own strict gate.
                v4_option = st.session_state.get(f"v4_candidate_{key}")
                premium_ok = bool(v4_option and v4_option.get("option") and
                                  v4_option.get("option", {}).get("security_id") in changes and
                                  changes[str(v4_option["option"]["security_id"])]["change_pct"] >= v5_min_premium_change)
                checks.append(("Option premium momentum", premium_ok))
            if checks:
                st.markdown("**Additional V5 filters**")
                for label, passed in checks:
                    st.write(f"{'✅' if passed else '❌'} {label}")
                if all(passed for _, passed in checks):
                    st.success("V5 FILTERS: PASS — all enabled filters agree.")
                else:
                    st.warning("V5 FILTERS: BLOCK — one or more enabled filters do not confirm.")
                st.caption("V5 filter status is a separate confirmation layer; the underlying V4 signal remains visible unchanged.")
        st.divider()

with tabs[5]:
    st.subheader("Trend Stress Quant + Heikin Ashi Engulfing — Option Premium Monitor")
    st.caption(
        "Runs independently on the nearest-ATM NIFTY CE/PE and SENSEX CE/PE option premiums. "
        "Historical one-minute option candles initialize the calculations; live one-minute bars are "
        "sampled from Dhan option-chain REST LTP snapshots, not option WebSocket ticks. Signals use completed bars only."
    )
    st.warning(
        "REST snapshot caveat: live option candles are sampled at the dashboard refresh interval. "
        "Their volume field is snapshot-count activity, not exchange-traded option volume or bid/ask delta. "
        "A BUY signal is a manual-review idea, not an order."
    )
    for key, spec in CFG["underlyings"].items():
        payload = st.session_state.get(f"chain_{key}", {})
        if not payload or not payload.get("oc"):
            st.markdown(f"### {spec['label']}")
            st.info("Waiting for a valid option-chain snapshot before selecting CE and PE contracts.")
            continue
        chain_df = normalize_chain(payload)
        spot = float(payload.get("last_price") or 0)
        expiry = st.session_state.get(f"expiry_{key}", "")
        st.markdown(f"### {spec['label']} — spot {spot:,.2f} | expiry {expiry}")
        ce = select_atm_contract(chain_df, spot, "CE")
        pe = select_atm_contract(chain_df, spot, "PE")
        side_cols = st.columns(2)
        for side, contract, col in (("CE", ce, side_cols[0]), ("PE", pe, side_cols[1])):
            with col:
                st.markdown(f"**{key} {side}**")
                if not contract:
                    st.warning(f"No valid near-ATM {side} contract in the current chain.")
                    continue
                sid = str(contract["security_id"])
                store_key = f"TSQOPT:{key}:{expiry}:{sid}"
                st.caption(
                    f"Strike {contract['strike']:g} | Security ID {sid} | "
                    f"Option LTP ₹{float(contract['ltp']):.2f}"
                )
                if "tsq_option_monitors" not in st.session_state:
                    st.session_state.tsq_option_monitors = {}
                if "tsq_option_errors" not in st.session_state:
                    st.session_state.tsq_option_errors = {}
                if "tsq_option_sources" not in st.session_state:
                    st.session_state.tsq_option_sources = {}
                monitor = st.session_state.tsq_option_monitors.get(store_key)
                if monitor is None:
                    try:
                        opt_segment = spec.get("option_segment", "NSE_FNO" if key == "NIFTY" else "BSE_FNO")
                        hist, hist_source = load_or_fetch_option_history(
                            gw, st.session_state.candle_store_v3, store_key, sid,
                            opt_segment, spec.get("option_instrument_type", "OPTIDX")
                        )
                        monitor = OptionPremiumBars(hist)
                        st.session_state.tsq_option_monitors[store_key] = monitor
                        st.session_state.tsq_option_sources[store_key] = hist_source
                        st.session_state.tsq_option_errors.pop(store_key, None)
                    except Exception as exc:
                        st.session_state.tsq_option_errors[store_key] = str(exc)
                        monitor = OptionPremiumBars()
                        st.session_state.tsq_option_monitors[store_key] = monitor
                snapshot_time = st.session_state.last_chain_time.get(key)
                marker_key = f"tsq_snapshot_seen:{store_key}"
                if snapshot_time is not None and st.session_state.get(marker_key) != snapshot_time:
                    closed = monitor.update_snapshot(float(contract["ltp"]), snapshot_time)
                    st.session_state[marker_key] = snapshot_time
                    if closed:
                        st.session_state.candle_store_v3.upsert(store_key, [{
                            "time": closed["time"], "open": closed["open"], "high": closed["high"],
                            "low": closed["low"], "close": closed["close"],
                            "historical_volume": 0, "tick_volume": closed.get("volume", 0),
                            "source": "live"
                        }])
                frame = monitor.frame(include_current=False)
                snapshot_age = ((datetime.now(IST) - snapshot_time).total_seconds()
                                if snapshot_time is not None else None)
                if snapshot_age is None or snapshot_age > max(25, int(refresh) * 3):
                    st.warning(
                        f"Option-chain LTP snapshot is stale ({snapshot_age:.0f}s old). "
                        "Do not treat the displayed last-candle analysis as a live signal."
                        if snapshot_age is not None else "No accepted option-chain timestamp is available yet."
                    )
                err = st.session_state.tsq_option_errors.get(store_key)
                if err:
                    st.warning(f"Historical option candle initialization: {err}")
                st.caption("TSQ is calculated independently on completed 1m, 3m, 5m and 15m option-premium candles.")
                tsq_results = []
                for tf in (1, 3, 5, 15):
                    tf_frame = resample_completed_option_bars(frame, tf)
                    tsq_required = max(int(tsq_trend_len), int(tsq_stats_len), int(tsq_channel_len), int(tsq_ema_len), int(tsq_atr_len)) + 2
                    if len(tf_frame) < tsq_required:
                        result = {
                            "ready": False,
                            "reason": f"Need {tsq_required} completed {tf}m candles for configured TSQ lookbacks; available: {len(tf_frame)}."
                        }
                    else:
                        result = calculate_tsq(
                            tf_frame, trend_len=int(tsq_trend_len), stats_len=int(tsq_stats_len),
                            stress_sigma=float(tsq_stress_sigma), channel_len=int(tsq_channel_len),
                            use_ema_filter=True, ema_len=int(tsq_ema_len), atr_len=int(tsq_atr_len),
                            sl_atr=float(tsq_sl_atr), rr=(1.0, 2.0, 3.0)
                        )
                    result["timeframe"] = f"{tf}m"
                    result["source_bars"] = len(tf_frame)
                    tsq_results.append(result)
                tsq_table = []
                for result in tsq_results:
                    ready = result.get("ready", False)
                    tsq_table.append({
                        "Timeframe": result["timeframe"],
                        "Status": "READY" if ready else "WARMING UP",
                        "Signal": result.get("signal", "WAIT"),
                        "Trend": result.get("trend", "WAIT"),
                        "Buyer exhaustion": "YES" if result.get("buyer_exhaustion") else "NO",
                        "Seller exhaustion": "YES" if result.get("seller_exhaustion") else "NO",
                        "Stress Z": round(result["stress_z"], 2) if ready else "—",
                        "Pearson R": round(result["pearson_r"], 3) if ready else "—",
                        "Bars": result["source_bars"],
                    })
                st.dataframe(pd.DataFrame(tsq_table), use_container_width=True, hide_index=True)
                for result in tsq_results:
                    with st.expander(f"TSQ {result['timeframe']} — {result.get('signal','WAIT')}"):
                        if not result.get("ready"):
                            st.info(f"Need sufficient completed {result['timeframe']} premium candles. Available: {result['source_bars']}.")
                            continue
                        m1,m2,m3 = st.columns(3)
                        m1.metric("TSQ signal", result["signal"])
                        m2.metric("Premium trend", result["trend"])
                        m3.metric("Stress Z-score", f"{result['stress_z']:.2f}")
                        m4,m5,m6 = st.columns(3)
                        m4.metric("HA EMA", f"₹{result['ema200']:.2f}")
                        m5.metric("Pearson R", f"{result['pearson_r']:.3f}")
                        m6.metric("Channel quality", result["channel_quality"])
                        flags=[]
                        if result["buyer_exhaustion"]: flags.append("Buyer exhaustion")
                        if result["seller_exhaustion"]: flags.append("Seller exhaustion")
                        if result["high_stress"]: flags.append("High stress")
                        st.write("**Stress / exhaustion:** " + (", ".join(flags) if flags else "Normal / no exhaustion condition"))
                        st.write(
                            f"**Regression channel:** lower {result['outer_lower']:.2f} | "
                            f"mid {result['channel_mid']:.2f} | upper {result['outer_upper']:.2f} | "
                            f"width {result['channel_width_pct']:.2f}%"
                        )
                        if result["signal"] == "BUY OPTION":
                            st.success("BULLISH HA ENGULFING — potential option-premium BUY; review manually.")
                            st.write(
                                f"**Entry:** ₹{result['entry']:.2f} | **SL:** ₹{result['sl']:.2f} | "
                                f"**T1:** ₹{result['t1']:.2f} | **T2:** ₹{result['t2']:.2f} | **T3:** ₹{result['t3']:.2f}"
                            )
                        elif result["signal"] == "EXIT / BEARISH WARNING":
                            st.warning("BEARISH HA ENGULFING — potential weakening/exit warning for this long option.")
                        else:
                            st.info("WAIT — no confirmed Heikin Ashi engulfing signal on this completed candle.")
                        st.caption(f"Completed {result['timeframe']} candles: {result['bars']} | Signal candle: {result['signal_time']}")
                        tf_frame = resample_completed_option_bars(frame, int(result["timeframe"][:-1]))
                        if not tf_frame.empty:
                            st.line_chart(tf_frame.tail(150).set_index("time")[["close"]], height=150)

    st.caption(
        "Indicator source attribution: Trend Stress Quant + HA Engulfing by MarkitTick, supplied by the user. "
        "The uploaded source declares CC BY-NC-SA 4.0; commercial use requires separate permission from the rights holder."
    )

with tabs[6]:
    st.subheader("NR7 — Narrowest Range of Seven Bars | Options Breakout")
    st.caption("Runs independently on NIFTY CE/PE and SENSEX CE/PE option-premium candles. Reuses TSQ option candle history and live snapshot-built bars; makes no extra Dhan API calls.")
    st.warning("NR7 uses completed 1m, 3m, 5m and 15m option-premium candles. A premium breakdown is an exit/avoid warning only, not a short-option recommendation. Live option bars are sampled from REST option-chain LTP snapshots and can miss intraminute moves.")
    monitors=st.session_state.get("tsq_option_monitors", {})
    sources=st.session_state.get("tsq_option_sources", {})
    any_contract=False
    for key,spec in CFG["underlyings"].items():
        payload=st.session_state.get(f"chain_{key}", {})
        if not payload or not payload.get("oc"):
            st.markdown(f"### {spec['label']}")
            st.info("Waiting for a valid option-chain snapshot and selected contracts.")
            continue
        chain_df=normalize_chain(payload); spot=float(payload.get("last_price") or 0)
        expiry=st.session_state.get(f"expiry_{key}", "")
        st.markdown(f"### {spec['label']} — spot {spot:,.2f} | expiry {expiry}")
        ce=select_atm_contract(chain_df,spot,"CE"); pe=select_atm_contract(chain_df,spot,"PE")
        side_cols=st.columns(2)
        for side,contract,col in (("CE",ce,side_cols[0]),("PE",pe,side_cols[1])):
            with col:
                st.markdown(f"**{key} {side}**")
                if not contract:
                    st.warning(f"No valid near-ATM {side} contract is available."); continue
                sid=str(contract["security_id"]); store_key=f"TSQOPT:{key}:{expiry}:{sid}"
                monitor=monitors.get(store_key)
                if monitor is None:
                    st.info("Option candle history is not initialized yet. The TSQ tab must first initialize this contract."); continue
                any_contract=True
                frame=monitor.frame(include_current=False)
                snap_time=st.session_state.last_chain_time.get(key)
                snap_age=(datetime.now(IST)-snap_time).total_seconds() if snap_time is not None else None
                if snap_age is None or snap_age>max(25,int(refresh)*3):
                    st.warning("Option-chain snapshot is stale. Do not treat the analysis as a live signal.")
                st.caption(f"Strike {float(contract['strike']):g} | Security ID {sid} | Premium ₹{float(contract['ltp']):.2f} | History: {sources.get(store_key,'not available')}")
                st.caption("NR7 is calculated independently on completed 1m, 3m, 5m and 15m option-premium candles.")
                nr7_results=[]
                for tf in (1,3,5,15):
                    tf_frame=resample_completed_option_bars(frame,tf)
                    result=calculate_nr7(tf_frame,lookback=7,atr_period=int(nr7_atr_period),breakout_buffer_pct=float(nr7_buffer))
                    result["timeframe"]=f"{tf}m"
                    nr7_results.append((result,tf_frame))
                nr7_table=[]
                for result,tf_frame in nr7_results:
                    ready=result.get("ready",False)
                    nr7_table.append({
                        "Timeframe":result["timeframe"],
                        "Status":"READY" if ready else "WARMING UP",
                        "NR7":"ACTIVE" if ready and result.get("is_nr7") else "NO SETUP" if ready else "—",
                        "Signal":result.get("signal","WAIT"),
                        "Premium close":round(result["close"],2) if ready else "—",
                        "Bars":len(tf_frame)
                    })
                st.dataframe(pd.DataFrame(nr7_table),use_container_width=True,hide_index=True)
                for result,tf_frame in nr7_results:
                    with st.expander(f"NR7 {result['timeframe']} — {result.get('signal','WAIT')}"):
                        if not result.get("ready"):
                            st.info(f"Need {result['required']} completed {result['timeframe']} premium candles; received {result['bars']}.")
                            continue
                        c1,c2,c3=st.columns(3)
                        c1.metric("NR7 status","SETUP" if result["is_nr7"] else "NO SETUP")
                        c2.metric("Premium close",f"₹{result['close']:.2f}")
                        c3.metric("NR7 range",f"₹{result['setup_range']:.2f}")
                        st.write(f"**NR7 high:** ₹{result['setup_high']:.2f} | **NR7 low:** ₹{result['setup_low']:.2f} | **Breakout trigger:** ₹{result['upper_trigger']:.2f}")
                        if result["signal"]=="BUY OPTION":
                            st.success(f"BUY {key} {side} — {result['timeframe']} NR7 premium breakout confirmed")
                            st.write(f"**Entry:** ₹{result['entry']:.2f} | **SL:** ₹{result['sl']:.2f}")
                            st.write(f"**T1:** ₹{result['t1']:.2f} | **T2:** ₹{result['t2']:.2f} | **T3:** ₹{result['t3']:.2f}")
                        elif result["signal"]=="PREMIUM BREAKDOWN":
                            st.warning("PREMIUM BREAKDOWN — avoid fresh long entry / review existing long option.")
                        else:
                            st.info(result["reason"])
                        st.caption(f"Completed {result['timeframe']} bars: {result['bars']} | Setup candle: {result['setup_time']} | Signal candle: {result['signal_time']} | ATR({int(nr7_atr_period)}): ₹{result['atr']:.2f}")
                        if not tf_frame.empty:
                            st.line_chart(tf_frame.tail(100).set_index("time")[["close"]],height=140)
    if not any_contract:
        st.info("NR7 becomes available after TSQ initializes the current ATM CE and PE candle streams.")

with tabs[7]:
    st.subheader("Manual approval history")
    st.info("Approval means you reviewed the setup for a possible manual trade. It does not transmit an order or guarantee execution.")
    if st.session_state.approvals:
        log = pd.DataFrame(list(st.session_state.approvals.values()))
        cols = [c for c in ["approved_at", "index", "direction", "score", "contract", "entry", "sl", "t1", "t2", "t3", "approval_status"] if c in log.columns]
        st.dataframe(log[cols], use_container_width=True, hide_index=True)
        csv = log.to_csv(index=False).encode("utf-8")
        st.download_button("Download approval log CSV", csv, "manual_approval_log.csv", "text/csv")
    else:
        st.write("No ideas approved yet.")

with tabs[8]:
    st.subheader("Connection and configuration")
    st.json({
        "Dhan SDK": "dhanhq",
        "index_feed": "WebSocket enabled; stale ticks fall back to REST snapshot" if use_ws else "Disabled; REST snapshot only",
        "option_chain": "Direct Dhan v2 REST POST /optionchain; raw HTTP/API errors exposed; shared 3.2s request spacing; 15-minute expiry cache; option-chain snapshots cached per underlying",
        "delta_flip_monitor": "Completed 1m/3m/5m/15m index bars; higher timeframes aggregate 1m OHLC and live tick-count proxy",
        "candle_storage": "SQLite data/delta_flip_candles.sqlite3 (deployment filesystem persistence is not guaranteed across rebuilds)",
        "v4_confirmation": "Index breakout + Delta Flip direction agreement + option-chain volume increment + liquidity filters",
        "v5_analytics": "1m/3m/5m/15m completed-bar EMA trend, Supertrend, price-only VWAP proxy, false-breakout scan, option premium strength ranking, price-only backtest",
        "tsq_option_monitor": "TSQ + HA Engulfing on completed 1m/3m/5m/15m ATM option-premium candles; higher timeframes resampled from 1m source; no order execution",
        "nr7_options": "NR7 narrowest range of 7 completed 1m/3m/5m/15m option candles; CE/PE premium-specific; close-confirmed; entry/SL/T1/T2/T3; reuses TSQ candle streams",
        "execution": "Manual only",
        "order_api_enabled": False,
        "underlyings": CFG["underlyings"],
        "delta_history_initialization": st.session_state.get("delta_history_loaded_v3", {})
    })
    st.warning("Verify SENSEX security ID and both exchange segments against the latest Dhan scrip master before live use.")
    st.markdown("""
    **Feed design**
    - WebSocket: index LTP ticks for faster spot breakout tracking.
    - REST option chain: strike-wise LTP, OI, volume, IV, Greeks and top bid/ask.
    - GEX: gamma × OI scaled proxy by strike, with call/put sign convention clearly labelled as an assumption.
    - Manual approval: local UI state only; no broker order call exists in this build.
    """)
