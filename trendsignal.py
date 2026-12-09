"""
TrendSignal (bulud versiyasi)
Her saat GitHub Actions ile isleyir, bazari analiz edir, siqnal olarsa
telefona ntfy push bildirisi gonderir. Ozu emeliyyat ACMIR.

Strategiya: EMA20/EMA50 kesisme + EMA200 trend filtri + RSI + ATR/swing esasli SL.
Xeber: ForexFactory heftelik teqvimi (yuksek tesirli xeberlerde siqnal verilmir,
xeberden evvel xeberdarliq gonderilir).
"""
import math
import os
from datetime import datetime, timedelta, timezone

import pandas as pd
import requests

# ---------------- Ayarlar (workflow-dan gelir) ----------------
TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
BALANCE = float(os.environ.get("BALANCE", "1000") or 1000)
RISK_PCT = float(os.environ.get("RISK_PCT", "1") or 1)
PAIRS = [p.strip().upper() for p in os.environ.get("PAIRS", "EURUSD,GBPUSD,USDJPY,XAUUSD").split(",") if p.strip()]

# ---------------- Strategiya parametrleri ----------------
FAST, SLOW, TREND = 20, 50, 200
RSI_PERIOD, ATR_PERIOD = 14, 14
SWING_BARS = 10
SWING_BUFFER_ATR = 0.2
MIN_SL_ATR, MAX_SL_ATR = 1.0, 3.0
TP1_RR, TP2_RR = 1.0, 2.5
NEWS_BEFORE_MIN, NEWS_AFTER_MIN = 30, 30
HEADSUP_MIN = 60
MAX_AGE_MIN = 55          # son sham bundan evvel baglanibsa, siqnal kohne sayilir
BAKU = timezone(timedelta(hours=4))


# ---------------- Bildiris ----------------
def push(title, body, priority="high"):
    print(f"[PUSH] {title}\n{body}\n")
    if not TOPIC:
        print("NTFY_TOPIC teyin olunmayib, bildiris gonderilmedi.")
        return False
    r = requests.post(
        f"https://ntfy.sh/{TOPIC}",
        data=body.encode("utf-8"),
        headers={"Title": title, "Priority": priority, "Tags": "chart_with_upwards_trend"},
        timeout=20,
    )
    r.raise_for_status()
    return True


# ---------------- Indikatorlar ----------------
def ema(s, n):
    return s.ewm(span=n, adjust=False).mean()


def rsi(close, n=14):
    d = close.diff()
    up = d.clip(lower=0)
    dn = -d.clip(upper=0)
    ru = up.ewm(alpha=1 / n, adjust=False).mean()
    rd = dn.ewm(alpha=1 / n, adjust=False).mean()
    rs = ru / rd.replace(0, float("nan"))
    return 100 - 100 / (1 + rs)


def atr(df, n=14):
    pc = df["Close"].shift(1)
    tr = pd.concat(
        [df["High"] - df["Low"], (df["High"] - pc).abs(), (df["Low"] - pc).abs()], axis=1
    ).max(axis=1)
    return tr.ewm(alpha=1 / n, adjust=False).mean()


# ---------------- Alet melumati ----------------
def instrument(pair):
    """unit: 1 lot-un vahidi; per_entry: deyer 1/qiymet-e bolunur (USD ile baslayan cutler)."""
    if pair == "XAUUSD":
        return dict(tickers=["XAUUSD=X", "GC=F"], unit=100, per_entry=False, digits=2, pip=None)
    if pair == "USDJPY":
        return dict(tickers=["USDJPY=X"], unit=100000, per_entry=True, digits=3, pip=0.01)
    if pair.startswith("USD") and len(pair) == 6:
        return dict(tickers=[pair + "=X"], unit=100000, per_entry=True, digits=5, pip=0.0001)
    if pair.endswith("USD") and len(pair) == 6:
        return dict(tickers=[pair + "=X"], unit=100000, per_entry=False, digits=5, pip=0.0001)
    return None


def load_data(tickers, now):
    import yfinance as yf

    for t in tickers:
        try:
            df = yf.download(t, period="60d", interval="1h", progress=False, auto_adjust=False, threads=False)
        except Exception as ex:
            print(f"{t}: yukleme xetasi {ex}")
            continue
        if df is None or df.empty:
            continue
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = df.columns.get_level_values(0)
        df = df[["Open", "High", "Low", "Close"]].dropna()
        if df.index.tz is None:
            df.index = df.index.tz_localize("UTC")
        else:
            df.index = df.index.tz_convert("UTC")
        # yalniz baglanmis sham-lar
        df = df[df.index + pd.Timedelta(hours=1) <= now]
        if len(df) > TREND + 5:
            return df
    return None


# ---------------- Xeber ----------------
def fetch_events():
    try:
        r = requests.get(
            "https://nfs.faireconomy.media/ff_calendar_thisweek.json",
            timeout=20,
            headers={"User-Agent": "Mozilla/5.0"},
        )
        r.raise_for_status()
        out = []
        for e in r.json():
            if str(e.get("impact", "")).lower() != "high":
                continue
            dt = datetime.fromisoformat(e["date"]).astimezone(timezone.utc)
            out.append((dt, str(e.get("country", "")).upper(), str(e.get("title", ""))))
        return out
    except Exception as ex:
        print(f"Xeber teqvimi alinmadi: {ex}")
        return []


def pair_currencies(pair):
    return {c for c in (pair[:3], pair[3:6]) if c != "XAU"}


def news_near(pair, now, events):
    cur = pair_currencies(pair)
    for dt, c, title in events:
        if c in cur and now - timedelta(minutes=NEWS_AFTER_MIN) <= dt <= now + timedelta(minutes=NEWS_BEFORE_MIN):
            return title
    return None


# ---------------- Hesablama ----------------
def floor_lot(x):
    return math.floor(x * 100 + 1e-9) / 100


def analyze(pair, now, events):
    info = instrument(pair)
    if info is None:
        print(f"{pair}: desteklenmir (EURUSD, GBPUSD, USDJPY, USDCHF, USDCAD, AUDUSD, NZDUSD, XAUUSD)")
        return
    df = load_data(info["tickers"], now)
    if df is None:
        print(f"{pair}: melumat yoxdur")
        return

    closed_at = df.index[-1] + pd.Timedelta(hours=1)
    age = (now - closed_at).total_seconds() / 60
    if age > MAX_AGE_MIN:
        print(f"{pair}: son sham kohnedir ({age:.0f} deq), bazar baglidir")
        return

    c = df["Close"]
    f, s, t = ema(c, FAST), ema(c, SLOW), ema(c, TREND)
    r, a = rsi(c, RSI_PERIOD), atr(df, ATR_PERIOD)

    f1, f2 = f.iloc[-1], f.iloc[-2]
    s1, s2 = s.iloc[-1], s.iloc[-2]
    t1, r1, a1, close1 = t.iloc[-1], r.iloc[-1], a.iloc[-1], c.iloc[-1]

    buy = f2 <= s2 and f1 > s1 and close1 > t1 and 50 < r1 < 70
    sell = f2 >= s2 and f1 < s1 and close1 < t1 and 30 < r1 < 50
    if not buy and not sell:
        print(f"{pair}: siqnal yoxdur")
        return

    blocked = news_near(pair, now, events)
    if blocked:
        print(f"{pair}: xeber yaxindir ({blocked}), siqnal bloklandi")
        return

    entry = float(close1)
    recent = df.iloc[-SWING_BARS:]
    if buy:
        dist = entry - (float(recent["Low"].min()) - a1 * SWING_BUFFER_ATR)
    else:
        dist = (float(recent["High"].max()) + a1 * SWING_BUFFER_ATR) - entry
    dist = max(dist, a1 * MIN_SL_ATR)
    dist = min(dist, a1 * MAX_SL_ATR)

    sign = 1 if buy else -1
    sl = entry - sign * dist
    tp1 = entry + sign * dist * TP1_RR
    tp2 = entry + sign * dist * TP2_RR

    vpm = info["unit"] / entry if info["per_entry"] else info["unit"]
    risk_money = BALANCE * RISK_PCT / 100
    single = max(0.01, floor_lot(risk_money / (dist * vpm)))
    per = max(0.02, floor_lot(single / 2))
    real_risk = per * 2 * dist * vpm
    real_pct = real_risk / BALANCE * 100

    d = info["digits"]

    def span(mult):
        v = dist * mult
        return f"{v / info['pip']:.1f} pip" if info["pip"] else f"${v:.2f}"

    when = closed_at.astimezone(BAKU).strftime("%H:%M")
    body = (
        f"{pair} {'ALIS (BUY)' if buy else 'SATIS (SELL)'}  [{when} sham]\n"
        f"Giris ~{entry:.{d}f}\n"
        f"SL {sl:.{d}f}  ({span(1)})\n"
        f"TP1 {tp1:.{d}f}  ({span(TP1_RR)})\n"
        f"TP2 {tp2:.{d}f}  ({span(TP2_RR)})\n"
        f"Lot: {per:.2f} x 2 (cemi {per * 2:.2f})\n"
        f"Risk: ${real_risk:.2f} ({real_pct:.2f}%)\n"
        f"Qiymetler Yahoo-dandir, Exness-den az ferqlenir. "
        f"Emeliyyati Exness qiymetinde acib SL/TP-ni yuxaridaki mesafelerle qoyun."
    )
    push(f"TrendSignal {pair} {'BUY' if buy else 'SELL'}", body)


def headsup(now, events):
    cur = set()
    for p in PAIRS:
        cur |= pair_currencies(p)
    upcoming = [
        (dt, c, title)
        for dt, c, title in events
        if c in cur and now <= dt < now + timedelta(minutes=HEADSUP_MIN)
    ]
    if not upcoming:
        return
    lines = [f"{dt.astimezone(BAKU).strftime('%H:%M')} (Baki) {c} {title}" for dt, c, title in sorted(upcoming)]
    push("TrendSignal XEBER", "Boyuk xeber yaxinlasir, girmek riskli ola biler:\n" + "\n".join(lines), priority="default")


def main():
    now = datetime.now(timezone.utc)
    if os.environ.get("TEST", "").lower() == "true":
        push("TrendSignal test", "Test bildirisi: sistem isleyir. Siqnallar bu sekilde gelecek.")
        return

    events = fetch_events()
    headsup(now, events)
    for pair in PAIRS:
        try:
            analyze(pair, now, events)
        except Exception as ex:
            print(f"{pair}: xeta {ex}")


if __name__ == "__main__":
    main()
