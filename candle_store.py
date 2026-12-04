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
