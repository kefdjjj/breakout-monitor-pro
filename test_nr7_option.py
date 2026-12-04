import pandas as pd
from nr7_option import calculate_nr7


def bars(ranges, closes):
    times=pd.date_range("2026-12-04 09:15",periods=len(ranges),freq="min",tz="Asia/Kolkata")
    return pd.DataFrame([{"time":times[i],"open":closes[i],"high":closes[i]+ranges[i]/2,
                          "low":closes[i]-ranges[i]/2,"close":closes[i]} for i in range(len(ranges))])


def test_warmup():
    assert not calculate_nr7(bars([1]*7,[100]*7))["ready"]


def test_nr7_compression_waits_for_break():
    d=bars([2,2,2,2,2,2,0.5,0.4],[100]*8)
    r=calculate_nr7(d,atr_period=3)
    assert r["is_nr7"] and r["signal"]=="WAIT"


def test_bullish_breakout_has_risk_levels():
    d=bars([2,2,2,2,2,2,0.5,0.4,0.3],[100,100,100,100,100,100,100,100,102])
    r=calculate_nr7(d,atr_period=3)
    assert r["is_nr7"] and r["signal"]=="BUY OPTION"
    assert r["entry"]>r["sl"] and r["t1"]<r["t2"]<r["t3"]


def test_breakdown_is_warning_not_short_signal():
    d=bars([2,2,2,2,2,2,0.5,0.4,0.3],[100,100,100,100,100,100,100,100,98])
    r=calculate_nr7(d,atr_period=3)
    assert r["signal"]=="PREMIUM BREAKDOWN" and r["entry"] is None


def test_non_nr7_setup_rejected():
    d=bars([0.2,0.3,0.4,0.5,0.6,0.7,2.0,0.3],[100]*8)
    r=calculate_nr7(d,atr_period=3)
    assert not r["is_nr7"] and r["signal"]=="WAIT"
