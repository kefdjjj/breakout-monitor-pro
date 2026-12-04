"""NR7 breakout analysis for option premium candles (completed bars only)."""
import pandas as pd


def _clean(frame):
    if frame is None or frame.empty:
        return pd.DataFrame(columns=["time", "open", "high", "low", "close"])
    d=frame.copy()
    for c in ("open", "high", "low", "close"):
        d[c]=pd.to_numeric(d[c], errors="coerce")
    if "time" in d:
        d["time"]=pd.to_datetime(d["time"], errors="coerce")
        d=d.dropna(subset=["time"])
    d=d.dropna(subset=["open", "high", "low", "close"])
    d=d[(d.high >= d[["open", "close"]].max(axis=1)) &
        (d.low <= d[["open", "close"]].min(axis=1)) & (d.high >= d.low)]
    if "time" in d:
        d=d.sort_values("time").drop_duplicates("time", keep="last")
    return d.reset_index(drop=True)


def calculate_nr7(frame, *, lookback=7, atr_period=14, breakout_buffer_pct=0.0, rr=(1.0,2.0,3.0)):
    """Previous candle must be narrowest of last seven; latest close confirms break.

    BUY OPTION = option premium close above NR7 high. PREMIUM BREAKDOWN is
    an exit/avoid warning only; this function never recommends short options.
    """
    d=_clean(frame)
    required=max(int(lookback)+1, int(atr_period)+2)
    if len(d)<required:
        return {"ready":False,"status":"WARMING UP","signal":"WAIT","bars":len(d),
                "required":required,"reason":f"Need at least {required} completed option candles."}
    ranges=d.high-d.low
    setup_idx=len(d)-2
    window=ranges.iloc[setup_idx-int(lookback)+1:setup_idx+1]
    setup=d.iloc[setup_idx]
    setup_range=float(ranges.iloc[setup_idx])
    is_nr7=setup_range <= float(window.min())+1e-12
    trigger=d.iloc[-1]
    hi,lo=float(setup.high),float(setup.low)
    close=float(trigger.close)
    buf=max(0.0,float(breakout_buffer_pct))/100.0
    upper,lower=hi*(1+buf),lo*(1-buf)
    prev=d.close.shift(1)
    tr=pd.concat([d.high-d.low,(d.high-prev).abs(),(d.low-prev).abs()],axis=1).max(axis=1)
    atr=float(tr.ewm(alpha=1.0/max(1,int(atr_period)),adjust=False).mean().iloc[-1])
    signal="WAIT"; direction="NO SETUP"; reason="Previous candle was not the narrowest range in its seven-bar window."
    entry=sl=t1=t2=t3=None
    if is_nr7:
        direction="NR7 RANGE ACTIVE"
        reason="NR7 compression detected; waiting for a completed close outside the setup range."
        if close>upper:
            risk=close-lo
            if risk>0:
                signal="BUY OPTION"; direction="BULLISH PREMIUM BREAKOUT"; entry=close; sl=lo
                t1,t2,t3=[entry+risk*float(r) for r in rr]
                reason="Previous candle was NR7; latest completed candle closed above its high."
        elif close<lower:
            signal="PREMIUM BREAKDOWN"; direction="BEARISH PREMIUM BREAKDOWN"
            reason="Latest completed candle closed below the NR7 low; exit/avoid warning only."
    return {"ready":True,"status":"READY","signal":signal,"direction":direction,"bars":len(d),
            "required":required,"is_nr7":bool(is_nr7),"setup_time":str(setup.get("time","")),
            "signal_time":str(trigger.get("time","")),"setup_high":hi,"setup_low":lo,
            "setup_range":setup_range,"upper_trigger":upper,"lower_trigger":lower,"close":close,
            "atr":atr,"entry":entry,"sl":sl,"t1":t1,"t2":t2,"t3":t3,"reason":reason}
