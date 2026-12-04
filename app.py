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
    st.warning("MANUAL MODE: no order-placement code or order API calls.")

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

tabs = st.tabs(["Live scanner", "GEX & option chain", "DELTA FLIP PRO", "Manual approval log", "Setup & diagnostics"])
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
                last_t = st.session_state.last_chain_time.get(key)
                should_fetch = last_t is None or (now - last_t).total_seconds() >= max(8, refresh)
                if should_fetch:
                    response = gw.option_chain(int(spec["security_id"]), spec["segment"], expiry)
                    # DhanGateway now returns the normalized payload containing last_price + oc.
                    payload = response
                    if not payload or "oc" not in payload:
                        raise RuntimeError(f"Empty/invalid option-chain payload: {payload}")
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
                        st.session_state.delta_flip_monitors[key].update_tick(
                            float(tick["ltp"]), tick["time"]
                        )
                    spot = float(buffered_ticks[-1]["ltp"])
                else:
                    market = engine.update(spot, chain)
                option = choose_option(chain, spot, market["direction"], strike_band, spread_limit)
                signal = make_signal(spec["label"], spot, market, option)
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
    st.subheader("DELTA FLIP PRO — BUY / SELL monitor")
    st.caption("Python port of your Pine Script. Signals are evaluated only on completed one-minute bars.")
    st.warning(
        "Index feeds do not provide traded index volume. This version uses received WebSocket tick-count "
        "per minute as a volume-activity proxy. Delta and volume conditions are estimates and will not "
        "exactly match TradingView or true exchange traded volume."
    )

    for key, spec in CFG["underlyings"].items():
        monitor = st.session_state.delta_flip_monitors[key]
        snap = monitor.snapshot()
        latest = snap["latest"]
        st.markdown(f"### {spec['label']}")
        if latest is None:
            st.info(
                "Warming up DELTA FLIP PRO. Signals are disabled until the configured "
                "indicator history has been collected from live WebSocket candles."
            )
            progress = min(1.0, snap["bars_count"] / max(1, snap["required_bars"]))
            st.progress(progress)
            st.caption(
                f"Closed one-minute bars: {snap['bars_count']} / {snap['required_bars']} "
                f"· Remaining: {snap['warmup_remaining']}. "
                "With EMA 200 enabled, at least 200 completed candles are required."
            )
            continue

        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Signal", latest["direction"])
        c2.metric("Smoothed delta", f"{latest['delta_percent']:.2f}%")
        c3.metric("Trend EMA", f"{latest['ema']:,.2f}")
        c4.metric("ATR", f"{latest['atr']:.2f}")

        if latest["direction"] == "BUY":
            st.success(f"DELTA FLIP BUY — candle close {latest['close']:,.2f}")
        elif latest["direction"] == "SELL":
            st.warning(f"DELTA FLIP SELL — candle close {latest['close']:,.2f}")
        else:
            st.info(f"WAIT — latest closed candle {latest['close']:,.2f}")

        if latest["entry"] is not None:
            st.write(
                f"**Entry:** {latest['entry']:,.2f} | **SL:** {latest['sl']:,.2f} | "
                f"**T1:** {latest['t1']:,.2f} | **T2:** {latest['t2']:,.2f} | **T3:** {latest['t3']:,.2f}"
            )
        st.write(
            f"**Tick activity proxy:** {latest['volume_proxy']:.0f} | "
            f"**Average activity:** {latest['average_volume_proxy']:.1f} | "
            f"**Cumulative delta proxy:** {latest['cumulative_delta']:.1f}"
        )
        if snap["bars"]:
            chart = pd.DataFrame(snap["bars"]).set_index("time")
            st.line_chart(chart[["close"]], height=180)
        st.caption(
            f"Bars: {snap['bars_count']} | Delta EMA {delta_length}, threshold ±{delta_threshold:g}%, "
            f"trend EMA {ema_length}, ATR {atr_length}, SL {sl_multiplier:g}×ATR, "
            f"targets {rr1:g}R/{rr2:g}R/{rr3:g}R."
        )

with tabs[3]:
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

with tabs[4]:
    st.subheader("Connection and configuration")
    st.json({
        "Dhan SDK": "dhanhq",
        "index_feed": "WebSocket enabled; stale ticks fall back to REST snapshot" if use_ws else "Disabled; REST snapshot only",
        "option_chain": "REST snapshots",
        "delta_flip_monitor": "1-minute index tick bars; tick-count volume proxy, not traded volume",
        "execution": "Manual only",
        "order_api_enabled": False,
        "underlyings": CFG["underlyings"]
    })
    st.warning("Verify SENSEX security ID and both exchange segments against the latest Dhan scrip master before live use.")
    st.markdown("""
    **Feed design**
    - WebSocket: index LTP ticks for faster spot breakout tracking.
    - REST option chain: strike-wise LTP, OI, volume, IV, Greeks and top bid/ask.
    - GEX: gamma × OI scaled proxy by strike, with call/put sign convention clearly labelled as an assumption.
    - Manual approval: local UI state only; no broker order call exists in this build.
    """)
