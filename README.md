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


## Deploy to Streamlit Community Cloud

The app must first exist in a GitHub repository. Streamlit Community Cloud does not deploy a ZIP file directly.

1. Create a **private** GitHub repository (recommended because the project is for your trading account).
2. Extract this ZIP and upload the project files/folders to the repository root:
   - `app.py`
   - `engine.py`
   - `dhan_client.py`
   - `market_stream.py`
   - `config.json`
   - `requirements.txt`
3. Do **not** upload `.env`, access tokens, `.venv`, or `__pycache__`.
4. In Streamlit Community Cloud, choose **New app**, select the GitHub repository, branch (usually `main`), and `app.py`.
5. In the deployed app's **Settings → Secrets**, add:
   ```toml
   DHAN_CLIENT_ID = "your_client_id"
   DHAN_ACCESS_TOKEN = "your_access_token"
   ```
6. Save secrets and reboot the app.

This version reads credentials from local `.env` for desktop use and from `st.secrets` for Streamlit Cloud.

### Cloud deployment caveats
- The dashboard's background WebSocket worker is best validated on your deployment plan. If the index feed fails, turn off **Use live index WebSocket** in the sidebar; the app will fall back to option-chain REST spot snapshots.
- Community Cloud may sleep/restart apps and is not an execution-grade always-on trading host. Use the dashboard for monitoring and manual review only.
- Verify security IDs, segments, API permissions, feed freshness, and actual option-chain values after deployment.
- Never commit `.env` or put Dhan credentials in source code. If a token was committed or shared, revoke/rotate it.
