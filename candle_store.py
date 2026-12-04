import sqlite3
from pathlib import Path
import pandas as pd


class CandleStore:
    """SQLite candle cache, keyed by underlying and candle timestamp."""
    def __init__(self, path="data/delta_flip_candles.sqlite3"):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self):
        return sqlite3.connect(self.path, timeout=20)

    def _init_db(self):
        with self._connect() as con:
            con.execute("""
                CREATE TABLE IF NOT EXISTS candles (
                    symbol TEXT NOT NULL,
                    candle_time TEXT NOT NULL,
                    open REAL NOT NULL,
                    high REAL NOT NULL,
                    low REAL NOT NULL,
                    close REAL NOT NULL,
                    historical_volume REAL DEFAULT 0,
                    tick_volume REAL DEFAULT 0,
                    source TEXT NOT NULL,
                    PRIMARY KEY(symbol, candle_time)
                )
            """)
            columns = {row[1] for row in con.execute("PRAGMA table_info(candles)").fetchall()}
            if "tick_volume" not in columns:
                con.execute("ALTER TABLE candles ADD COLUMN tick_volume REAL DEFAULT 0")
            con.execute("CREATE INDEX IF NOT EXISTS idx_candles_symbol_time ON candles(symbol, candle_time)")
            con.execute("""
                CREATE TABLE IF NOT EXISTS option_quote_snapshots (
                    underlying TEXT NOT NULL,
                    security_id TEXT NOT NULL,
                    snapshot_time TEXT NOT NULL,
                    ltp REAL NOT NULL,
                    side TEXT,
                    strike REAL,
                    PRIMARY KEY(underlying, security_id)
                )
            """)
            con.execute("""
                CREATE TABLE IF NOT EXISTS option_volume_snapshots (
                    underlying TEXT NOT NULL,
                    security_id TEXT NOT NULL,
                    snapshot_time TEXT NOT NULL,
                    cumulative_volume REAL NOT NULL,
                    PRIMARY KEY(underlying, security_id)
                )
            """)

    def upsert(self, symbol, rows):
        if rows is None or len(rows) == 0:
            return
        records = []
        for row in rows:
            records.append((
                str(symbol), pd.Timestamp(row["time"]).isoformat(),
                float(row["open"]), float(row["high"]), float(row["low"]),
                float(row["close"]), float(row.get("historical_volume", 0) or 0),
                float(row.get("tick_volume", 0) or 0),
                str(row.get("source", "unknown"))
            ))
        with self._connect() as con:
            con.executemany("""
                INSERT INTO candles(symbol,candle_time,open,high,low,close,historical_volume,tick_volume,source)
                VALUES(?,?,?,?,?,?,?,?,?)
                ON CONFLICT(symbol,candle_time) DO UPDATE SET
                    open=excluded.open, high=excluded.high, low=excluded.low,
                    close=excluded.close,
                    historical_volume=excluded.historical_volume,
                    tick_volume=excluded.tick_volume,
                    source=excluded.source
            """, records)

    def load(self, symbol, limit=3000):
        with self._connect() as con:
            df = pd.read_sql_query(
                "SELECT candle_time AS time, open, high, low, close, historical_volume, tick_volume, source "
                "FROM candles WHERE symbol=? ORDER BY candle_time DESC LIMIT ?",
                con, params=(str(symbol), int(limit))
            )
        if df.empty:
            return df
        df["time"] = pd.to_datetime(df["time"], errors="coerce")
        return df.dropna(subset=["time"]).sort_values("time").reset_index(drop=True)


    def load_option_volume_snapshot(self, underlying):
        with self._connect() as con:
            df = pd.read_sql_query(
                "SELECT security_id, cumulative_volume AS volume FROM option_volume_snapshots WHERE underlying=?",
                con, params=(str(underlying),)
            )
        return df

    def save_option_volume_snapshot(self, underlying, chain, snapshot_time):
        if chain is None or chain.empty:
            return
        records = []
        for row in chain[["security_id", "volume"]].itertuples(index=False):
            sid = str(row.security_id)
            if not sid:
                continue
            try:
                volume = max(0.0, float(row.volume or 0))
            except (TypeError, ValueError):
                volume = 0.0
            records.append((str(underlying), sid, pd.Timestamp(snapshot_time).isoformat(), volume))
        if not records:
            return
        with self._connect() as con:
            con.executemany("""
                INSERT INTO option_volume_snapshots(underlying,security_id,snapshot_time,cumulative_volume)
                VALUES(?,?,?,?)
                ON CONFLICT(underlying,security_id) DO UPDATE SET
                    snapshot_time=excluded.snapshot_time,
                    cumulative_volume=excluded.cumulative_volume
            """, records)


    def load_option_quote_snapshot(self, underlying):
        with self._connect() as con:
            return pd.read_sql_query(
                "SELECT security_id, ltp, side, strike FROM option_quote_snapshots WHERE underlying=?",
                con, params=(str(underlying),)
            )

    def save_option_quote_snapshot(self, underlying, chain, snapshot_time):
        if chain is None or chain.empty:
            return
        records = []
        for row in chain[["security_id", "ltp", "side", "strike"]].itertuples(index=False):
            sid = str(row.security_id)
            if not sid:
                continue
            try:
                ltp, strike = float(row.ltp or 0), float(row.strike or 0)
            except (TypeError, ValueError):
                continue
            records.append((str(underlying), sid, pd.Timestamp(snapshot_time).isoformat(), ltp, str(row.side), strike))
        if not records:
            return
        with self._connect() as con:
            con.executemany("""
                INSERT INTO option_quote_snapshots(underlying,security_id,snapshot_time,ltp,side,strike)
                VALUES(?,?,?,?,?,?)
                ON CONFLICT(underlying,security_id) DO UPDATE SET
                    snapshot_time=excluded.snapshot_time, ltp=excluded.ltp,
                    side=excluded.side, strike=excluded.strike
            """, records)
