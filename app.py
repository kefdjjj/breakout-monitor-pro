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

tabs = st.tabs(["Live scanner", "GEX & option chain", "Manual approval log", "Setup & diagnostics"])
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
                spot = float(ws_tick["ltp"]) if ws_tick and ws_tick.get("ltp") else rest_spot
                tick_age = (datetime.now(IST) - ws_tick["time"]).total_seconds() if ws_tick else None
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
                    spot = float(buffered_ticks[-1]["ltp"])
                else:
                    market = engine.update(spot, chain)
                option = choose_option(chain, spot, market["direction"], strike_band, spread_limit)
                signal = make_signal(spec["label"], spot, market, option)
                signal["expiry"] = expiry
                signal["underlying_security_id"] = str(spec["security_id"])
                signal["option_security_id"] = str(option["security_id"]) if option else ""
                signal["timestamp"] = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
                signal["feed"] = "WebSocket" if ws_tick else "Option-chain REST"
                signal["tick_age"] = round(tick_age, 1) if tick_age is not None else None
                st.session_state.signals[key] = signal
                signal_rows.append(signal)

                a, b, c = st.columns(3)
                a.metric("Spot", f"{spot:,.2f}")
                b.metric("Bias", market["direction"])
                c.metric("Setup score", f"{signal['score']}/100")
                if ws_tick and tick_age is not None and tick_age > 10:
                    st.warning(f"Index tick is stale ({tick_age:.1f}s).")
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
    st.caption("GEX is an estimated gamma-weighted OI proxy. Open interest does not reveal whether customers or dealers are net long/short options; this is NOT true dealer positioning.")
    for key, spec in CFG["underlyings"].items():
        payload = st.session_state.get(f"chain_{key}", {})
        if not payload:
            continue
        chain = normalize_chain(payload)
        spot = float(payload.get("last_price") or 0)
        gex = build_gex_table(chain, spot)
        st.markdown(f"**{spec['label']}** — spot {spot:,.2f}")
        if gex.empty:
            st.info("No gamma/OI fields available in this chain snapshot.")
            continue
        # Display 25 strikes nearest to the current spot
gex["distance_from_spot"] = (
    gex["strike"] - spot
).abs()

near_gex = (
    gex.nsmallest(25, "distance_from_spot")
       .sort_values("strike")
)

st.dataframe(
    near_gex.drop(columns=["distance_from_spot"]),
    use_container_width=True,
    hide_index=True
)
        call_wall = gex.sort_values("call_oi", ascending=False).iloc[0]
        put_wall = gex.sort_values("put_oi", ascending=False).iloc[0]
        x, y = st.columns(2)
        x.metric("Largest call OI strike", f"{call_wall['strike']:g}")
        y.metric("Largest put OI strike", f"{put_wall['strike']:g}")
        st.bar_chart(gex.set_index("strike")[["net_gex_proxy"]])

with tabs[2]:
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

with tabs[3]:
    st.subheader("Connection and configuration")
    st.json({
        "Dhan SDK": "dhanhq",
        "index_feed": "WebSocket" if use_ws else "Disabled",
        "option_chain": "REST snapshots",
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
