# Breakout Monitor Pro v2 — NIFTY & SENSEX / DhanHQ

## Mode selected
Semi-automatic research workflow with manual trade approval. The UI's Approve button only records an idea for manual review. **This project contains no Dhan order-placement call.**

## What is new in v2
- Shared DhanHQ v2 MarketFeed WebSocket worker for index ticker updates.
- REST option-chain snapshots for strike-wise Greeks, IV, OI, volume, LTP and top bid/ask.
- 1-minute bars aggregated from index ticks.
- 09:15–09:30 opening-range breakout and rolling 15-bar breakout checks.
- Multi-factor setup score with reasons.
- Automatic CE/PE contract candidate selection by delta proximity, OI, volume and spread.
- Risk plan with entry reference, 1R stop and 1R/2R/3R targets.
- Strike-wise gamma-weighted OI proxy / GEX table.
- Manual approve/reject buttons and downloadable approval log.
- No order placement, no order modification and no auto-trading.

## Setup (Windows)
1. Extract the ZIP.
2. Rename `.env.example` to `.env`.
3. Enter your Dhan Client ID and access token in `.env`.
4. Open `config.json`. Verify NIFTY and especially SENSEX security IDs and index segment against the latest Dhan scrip master.
5. Double-click `start.bat`.
6. Open `http://localhost:8501` if it does not open automatically.

## Notes about Dhan data
- The official DhanHQ Python SDK exposes `DhanContext`, `MarketFeed` and option-chain methods. The live index feed uses `MarketFeed` v2 ticker subscription. Option chain uses REST snapshots.
- Option-chain data is not a tick-by-tick options stream. Snapshot-to-snapshot volume/OI changes are approximate changes between polls.
- If the installed SDK returns a different ticker packet structure, the feed adapter may need a small mapping adjustment. The app displays REST spot as fallback.
- Verify security IDs/segments using the current Dhan instrument master. Do not assume the sample SENSEX ID is correct for your account's current instrument master.

## GEX interpretation warning
The dashboard calculates a **gamma × OI scaled proxy** by strike. The signed net proxy uses calls positive and puts negative only as a user-selected convention. OI does not identify whether the open contracts are dealer-long or dealer-short. Therefore this is not true dealer GEX, cannot reliably identify a dealer gamma flip, and is not a forecast by itself. The proxy omits lot-size scaling.

## Score interpretation
The 0–100 score is a heuristic setup-quality score based on breakout, index momentum, option-chain volume change, OI change, near-ATM top-book quantity imbalance and option premium momentum. It is not a probability of profit and is not statistically calibrated. Backtest and paper trade before using it.

## Risk-plan interpretation
Entry uses the selected contract's ask snapshot. Stop is 15% below entry; targets are 1R, 2R and 3R above entry. These are illustrative fixed-premium risk levels, not optimized levels. Actual fills, slippage, gap risk, IV changes and spreads can differ.

## Troubleshooting
- `Invalid security id`: update `config.json` from Dhan's latest instrument master.
- `Expiry list failed`: verify index security ID, segment, token scope and API permissions.
- `WebSocket no ticks`: disable WebSocket in sidebar to use REST spot fallback, and check the SDK version and market session.
- `No liquid contract selected`: relax spread filter cautiously or inspect the chain manually.
- Do not share `.env` or access token. Rotate the token if exposed.


## DELTA FLIP PRO V3 — historical + live

- Uses Dhan `intraday_minute_data(..., interval=1)` to seed recent one-minute OHLC history for the configured index security IDs (`IDX_I`, instrument `INDEX`).
- Dhan's SDK documentation describes intraday minute candles as recent five-trading-day data. The app requests a five-calendar-day window and filters out the still-forming current minute.
- Historical candles initialize the price-based EMA and ATR. The index feed does not provide actual traded index volume, so the delta/cumulative-delta and volume filters are deliberately calculated from live WebSocket tick-count per minute as an activity proxy. This is not true traded volume, not aggressor delta, and will not exactly match TradingView.
- Signals are evaluated only after a completed live one-minute candle. No order-placement API is called; manual execution only.
- SQLite persists candles across Streamlit reruns and while the same deployment filesystem remains available. Streamlit Community Cloud may replace its local filesystem during rebuilds/redeployments; use a persistent external database or mounted volume if cross-deployment durability is required.
- The app stores OHLC candles and live tick-count proxy values locally in `data/delta_flip_candles.sqlite3`; this database is excluded from Git and restored on app restart when the filesystem remains available.

### Historical data API prerequisites
The Dhan token must have Data API access. Confirm the `security_id`, `segment` and `instrument_type` in `config.json` against the current Dhan scrip master. Historical API errors are displayed per index in the DELTA FLIP PRO tab and Setup & diagnostics. Do not treat a failed historical load as a warmed-up indicator.


## V4 — breakout + Delta Flip + option-contract volume confirmation
- New `V4 CE / PE confirmation` tab combines the existing index breakout engine with the latest closed-candle Delta Flip signal.
- A long CE candidate requires `BUY CE` index breakout and Delta Flip `BUY`; a long PE candidate requires `BUY PE` breakout and Delta Flip `SELL`.
- It selects a near-ATM contract using actual option-chain cumulative traded volume, OI, Greeks and bid/ask spread.
- Option volume increment is calculated from the difference between successive Dhan option-chain REST snapshots for the same contract security ID. The first snapshot is only a baseline; no increment is inferred until a second snapshot arrives.
- Rule score: breakout 30, Delta Flip agreement 30, measurable contract-volume increase 20, acceptable spread 10, EMA trend agreement 10. This is a heuristic score, not a probability or a backtested expectancy.
- Manual approve/reject controls are included. No order placement API is called.
- Option-chain refresh interval is controlled by the dashboard refresh setting (minimum 8 seconds). Dhan API rate limits and snapshot cadence can affect volume-increment precision.


- V4 option-volume baselines are persisted in SQLite (`option_volume_snapshots`) so a normal app restart can continue comparing cumulative volume. Local filesystem durability on Streamlit Community Cloud is still not guaranteed across redeployments.
- V4 ideas are blocked unless the underlying WebSocket tick is fresh (10 seconds or less); a REST snapshot alone cannot trigger a manual idea.


## V5 — Multi-timeframe and strategy diagnostics
- Added completed-bar EMA trend states for 1m, 3m, 5m and 15m.
- Added Supertrend (10, 3), a price-only session typical-price average labelled VWAP proxy, and a 15-bar false-breakout / false-breakdown check.
- Added option CE/PE strength ranking using successive REST-snapshot premium change, traded-volume increment and OI ranks.
- Added optional 1m/3m/5m alignment, Supertrend, VWAP-proxy and premium-momentum filters in the sidebar. V5 reports PASS/BLOCK separately; the V4 signal remains visible and is not silently rewritten.
- Added a historical price-only EMA(9/21) + 15-bar breakout backtest with next-bar-open entries, ATR stop, 2R target, conservative stop-first handling if stop and target are touched in one candle, win rate, net R and profit factor.
- Important: historical index candles do not contain the live tick-activity delta proxy or historical option-chain snapshots. Therefore V5 does not claim to backtest the full live Delta Flip + option strategy. Backtest statistics are diagnostics only and exclude costs, slippage and option premium execution.


## V5.1 — Dhan option-chain diagnostics patch
- Replaced the opaque SDK option-chain call with the documented Dhan v2 REST POST `/optionchain` request, using `access-token` and `client-id` headers and the documented `UnderlyingScrip`, `UnderlyingSeg`, and `Expiry` body.
- Adds a shared 3.2-second request spacing across NIFTY and SENSEX option-chain calls, matching Dhan's documented one unique option-chain request every 3 seconds.
- Caches expiry lists in the gateway for 15 minutes to avoid repeated expiry-list calls on every Streamlit rerun.
- Errors now show HTTP status and Dhan response body/code where available; credentials are not included in error text.
- No trading/order-placement behavior has been added.


## V5.2 expiry parser hotfix
- Fixed Dhan expiry-list parsing for nested successful responses such as `data.data` where the inner object also carries `status: success`.
- The parser follows only known wrapper keys (`data`, `expiries`, `expiry_dates`, `expiryDates`, `expiry_list`) and never sorts/uses dictionary keys as expiry values.
- Added nested option-chain response unwrapping and regression tests.


## V5.3 — TSQ + Heikin Ashi option-premium monitor
- Added a TSQ Option Monitor for the nearest-ATM NIFTY CE, NIFTY PE, SENSEX CE and SENSEX PE contracts, independently.
- Initializes option-premium OHLC from Dhan historical one-minute OPTIDX candles and stores candles in the existing SQLite CandleStore.
- Builds live one-minute option premium bars from successive Dhan option-chain REST LTP snapshots. These are sampled snapshots, not option WebSocket ticks; snapshot-count activity is not exchange traded volume.
- Ports the supplied stress z-score, 50-period trend EMA, buyer/seller exhaustion conditions, regression channel (HLC3, Pearson R, inner/outer deviations), manual Heikin Ashi engulfing and EMA filter. Signals use completed bars only.
- A bullish HA engulfing is shown as a potential long-option BUY review signal; bearish HA engulfing is an exit/weakness warning. ATR-based entry/SL/T1/T2/T3 are an added risk overlay, not part of the supplied Pine indicator.
- Signals are disabled until the configured longest lookback is populated. No order placement is implemented.

### Attribution and source licence
The TSQ + HA Engulfing source was supplied by the user and attributes copyright to MarkitTick under Creative Commons Attribution-NonCommercial-ShareAlike 4.0 International (CC BY-NC-SA 4.0): https://creativecommons.org/licenses/by-nc-sa/4.0/. This adaptation retains attribution and is shared under the same licence terms. The licence is non-commercial; obtain separate permission from the rights holder before commercial use.


## NR7 Options Breakout
- Added an NR7 Options Breakout tab for NIFTY CE/PE and SENSEX CE/PE premiums.
- NR7 setup: previous completed candle has the narrowest high-low range among seven completed candles; the next completed candle must close beyond the setup high/low.
- Bullish premium breakout creates a manual BUY OPTION idea with the NR7 low as stop and 1R/2R/3R targets. Premium breakdown is exit/avoid warning only, never a short-option instruction.
- Reuses the TSQ option candle monitor; no extra Dhan option-chain API requests are added.
- Live option bars are sampled from REST option-chain LTP snapshots and are not exchange tick-by-tick option candles.
