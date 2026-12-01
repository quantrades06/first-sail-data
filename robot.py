"""
First Sail Capital - data robot (runs free on GitHub Actions).

What it does, every market day:
  * ~3:43 pm ET  "preclose" snapshot: live SPY/UPRO/TMF/DBMF prices (Alpaca: SIP if paid plan, else IEX),
                 SPY consolidated volume so far (SIP minute bars; ~15 min delayed on the free plan),
                 previous closes, VIX.  -> data/latest_preclose.json
  * ~4:20 pm ET  "close" snapshot: today's final daily bars for all Fund A / lab symbols
                 (Alpaca SIP + Yahoo cross-check), VIX / VIX3M.  -> data/latest_close.json
Each file is also archived in data/archive/. Claude's scheduled checks read these files.

Data only: this script never places orders. It uses Alpaca's market-data API with
read-only keys stored as GitHub secrets (ALPACA_KEY_ID, ALPACA_SECRET).

Modes:  python robot.py auto   (normal scheduled run: waits for the right times)
        python robot.py test   (one immediate test of both snapshots -> data/test_*.json)
"""
import datetime as dt
import json
import os
import subprocess
import sys
import time
from zoneinfo import ZoneInfo

import requests

ET = ZoneInfo("America/New_York")
KEY = os.environ.get("ALPACA_KEY_ID", "").strip()
SEC = os.environ.get("ALPACA_SECRET", "").strip()
AH = {"APCA-API-KEY-ID": KEY, "APCA-API-SECRET-KEY": SEC}
DATA = "https://data.alpaca.markets/v2"
TRADE = "https://paper-api.alpaca.markets/v2"  # used only for the market calendar
UA = {"User-Agent": "Mozilla/5.0 (First Sail data robot)"}

LIVE = ["SPY", "UPRO", "SPXU", "TMF", "TLT", "DBMF"]
CLOSE_SYMS = ["SPY", "QQQ", "IWM", "TLT", "IEF", "HYG", "GLD", "UUP", "UPRO", "SPXU", "TMF", "DBMF"]


# ---------------------------------------------------------------- helpers
def now():
    return dt.datetime.now(ET)


def iso(t):
    return t.isoformat(timespec="seconds")


def to_et(stamp):
    return dt.datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone(ET)


def get(url, params=None, headers=None, tries=3):
    last = None
    for i in range(tries):
        try:
            r = requests.get(url, params=params, headers=headers, timeout=25)
            if r.status_code == 200:
                return r
            last = f"HTTP {r.status_code}: {r.text[:200]}"
        except Exception as e:  # network hiccup
            last = str(e)
        time.sleep(3 * (i + 1))
    raise RuntimeError(f"{url.split('?')[0]} failed: {last}")


def calendar(day):
    """(open, close) datetimes in ET for a trading day, or None if the market is closed."""
    j = get(f"{TRADE}/calendar", {"start": day.isoformat(), "end": day.isoformat()}, AH).json()
    if not j or j[0]["date"] != day.isoformat():
        return None
    o = dt.datetime.combine(day, dt.time.fromisoformat(j[0]["open"]), ET)
    c = dt.datetime.combine(day, dt.time.fromisoformat(j[0]["close"]), ET)
    return o, c


def last_session(before):
    """Most recent trading day strictly before the given date."""
    d = before - dt.timedelta(days=1)
    for _ in range(10):
        cal = calendar(d)
        if cal:
            return d, cal
        d -= dt.timedelta(days=1)
    raise RuntimeError("no trading day found in the last 10 days")


def paged(url, params):
    out, tok = [], None
    while True:
        p = dict(params)
        if tok:
            p["page_token"] = tok
        j = get(url, p, AH).json()
        out.append(j)
        tok = j.get("next_page_token")
        if not tok:
            return out


def daily_bars(symbols, start, end):
    res = {}
    for j in paged(f"{DATA}/stocks/bars", {"symbols": ",".join(symbols), "timeframe": "1Day", "start": start,
                                           "end": end, "feed": "sip", "adjustment": "raw", "limit": 10000}):
        for s, bars in (j.get("bars") or {}).items():
            res.setdefault(s, []).extend(bars)
    return res


def minute_bars(symbol, start, end):
    bars = []
    for j in paged(f"{DATA}/stocks/{symbol}/bars", {"timeframe": "1Min", "start": iso(start), "end": iso(end),
                                                    "feed": "sip", "adjustment": "raw", "limit": 10000}):
        bars += j.get("bars") or []
    return bars


def sip_realtime():
    """True if the Alpaca plan allows real-time SIP (paid plan). Checked once per run."""
    global _SIP
    if _SIP is None:
        try:
            r = requests.get(f"{DATA}/stocks/trades/latest", params={"symbols": "SPY", "feed": "sip"}, headers=AH, timeout=25)
            _SIP = r.status_code == 200
        except Exception:
            _SIP = False
    return _SIP


_SIP = None


def data_end(t):
    """Latest time we may ask SIP data for: now on the paid plan, 16 min ago on the free plan."""
    return t - dt.timedelta(minutes=1 if sip_realtime() else 16)


def vix_now(errors):
    """Current VIX: Cboe delayed quote first, Yahoo as backup."""
    try:
        j = get("https://cdn.cboe.com/api/global/delayed_quotes/quotes/_VIX.json", headers=UA).json()["data"]
        return {"value": j.get("current_price"), "time": j.get("last_trade_time"), "source": "Cboe delayed quote (~15 min)"}
    except Exception as e:
        errors.append(f"Cboe VIX quote: {e}")
    try:
        m = get("https://query1.finance.yahoo.com/v8/finance/chart/%5EVIX", {"range": "1d", "interval": "1m"},
                UA).json()["chart"]["result"][0]["meta"]
        return {"value": m.get("regularMarketPrice"), "time": iso(dt.datetime.fromtimestamp(m["regularMarketTime"], ET)),
                "source": "Yahoo"}
    except Exception as e:
        errors.append(f"Yahoo VIX: {e}")
    return None


def yahoo_daily(symbols, day, errors):
    out = {}
    for s in symbols:
        try:
            r = get(f"https://query1.finance.yahoo.com/v8/finance/chart/{s.replace('^', '%5E')}",
                    {"range": "5d", "interval": "1d"}, UA).json()["chart"]["result"][0]
            q = r["indicators"]["quote"][0]
            for k, ts in enumerate(r.get("timestamp") or []):
                if dt.datetime.fromtimestamp(ts, ET).date() == day and q["close"][k] is not None:
                    out[s] = {"o": q["open"][k], "h": q["high"][k], "l": q["low"][k], "c": q["close"][k], "v": q["volume"][k]}
            m = r.get("meta", {})
            if s not in out and m.get("regularMarketTime") and \
                    dt.datetime.fromtimestamp(m["regularMarketTime"], ET).date() == day:
                out[s] = {"o": None, "h": m.get("regularMarketDayHigh"), "l": m.get("regularMarketDayLow"),
                          "c": m.get("regularMarketPrice"), "v": m.get("regularMarketVolume"), "from": "meta"}
            if s not in out:
                errors.append(f"Yahoo {s}: no bar for {day}")
        except Exception as e:
            errors.append(f"Yahoo {s}: {e}")
    return out


def cboe_csv(name, day, errors):
    try:
        lines = get(f"https://cdn.cboe.com/api/global/us_indices/daily_prices/{name}_History.csv", headers=UA).text.strip().splitlines()
        for line in reversed(lines[-10:]):
            f = line.split(",")
            if dt.datetime.strptime(f[0], "%m/%d/%Y").date() == day:
                return {"open": float(f[1]), "high": float(f[2]), "low": float(f[3]), "close": float(f[4])}
        return None  # Cboe often posts the day's row late in the evening
    except Exception as e:
        errors.append(f"Cboe {name} csv: {e}")
        return None


# ---------------------------------------------------------------- snapshots
def preclose(day, o, c):
    t = now()
    out = {"kind": "preclose", "date": day.isoformat(), "made_at_et": iso(t), "errors": []}
    try:
        feed = "sip" if sip_realtime() else "iex"
        out["plan"] = "paid (real-time SIP)" if feed == "sip" else "free (IEX price, SIP volume ~15 min delayed)"
        lt = get(f"{DATA}/stocks/trades/latest", {"symbols": ",".join(LIVE), "feed": feed}, AH).json()["trades"]
        out["last_trade"] = {s: {"price": v["p"], "time_et": iso(to_et(v["t"])), "feed": feed} for s, v in lt.items()}
    except Exception as e:
        out["errors"].append(f"latest trades: {e}")
    try:
        bars = minute_bars("SPY", o, min(data_end(t), c - dt.timedelta(minutes=1)))
        if bars:
            through = to_et(bars[-1]["t"]) + dt.timedelta(minutes=1)
            out["spy_so_far_sip"] = {"volume": int(sum(b["v"] for b in bars)), "through_et": through.strftime("%H:%M"),
                                     "open": bars[0]["o"], "high": max(b["h"] for b in bars),
                                     "low": min(b["l"] for b in bars), "last": bars[-1]["c"], "minute_bars": len(bars)}
    except Exception as e:
        out["errors"].append(f"SPY minute bars: {e}")
    try:
        d = daily_bars(LIVE, (day - dt.timedelta(days=10)).isoformat(), (day - dt.timedelta(days=1)).isoformat())
        out["prev_close_sip"] = {s: {"date": b[-1]["t"][:10], "close": b[-1]["c"], "volume": b[-1]["v"]} for s, b in d.items() if b}
    except Exception as e:
        out["errors"].append(f"previous closes: {e}")
    out["vix"] = vix_now(out["errors"])
    try:
        out["spy_change_pct_live"] = round(100 * (out["last_trade"]["SPY"]["price"] / out["prev_close_sip"]["SPY"]["close"] - 1), 3)
    except Exception:
        pass
    return out


def close_snapshot(day):
    t = now()
    out = {"kind": "close", "date": day.isoformat(), "made_at_et": iso(t), "errors": []}
    try:
        end = min(data_end(now()), dt.datetime.combine(day, dt.time(23, 59), ET))  # free plan: no SIP from the last 15 min
        d = daily_bars(CLOSE_SYMS, day.isoformat(), iso(end))
        out["alpaca_sip_daily"] = {s: {k: b[-1][k] for k in ("o", "h", "l", "c", "v")}
                                   for s, b in d.items() if b and b[-1]["t"][:10] == day.isoformat()}
    except Exception as e:
        out["errors"].append(f"Alpaca daily bars: {e}")
    out["yahoo_daily"] = yahoo_daily(CLOSE_SYMS + ["^VIX", "^VIX3M"], day, out["errors"])
    out["cboe_vix"] = cboe_csv("VIX", day, out["errors"])
    out["cboe_vix3m"] = cboe_csv("VIX3M", day, out["errors"])
    return out


# ---------------------------------------------------------------- saving
def git(*args):
    return subprocess.run(["git", *args], capture_output=True, text=True)


def publish(snap, prefix="latest"):
    os.makedirs("data/archive", exist_ok=True)
    name = f"data/{prefix}_{snap['kind']}.json"
    with open(name, "w") as f:
        json.dump(snap, f, indent=1)
    if prefix == "latest":
        with open(f"data/archive/{snap['date']}_{snap['kind']}.json", "w") as f:
            json.dump(snap, f, indent=1)
    print(json.dumps(snap, indent=1))
    git("config", "user.name", "first-sail-robot")
    git("config", "user.email", "first-sail-robot@users.noreply.github.com")
    git("add", "data")
    git("commit", "-m", f"{prefix} {snap['kind']} {snap['made_at_et']}")
    for _ in range(3):
        git("pull", "--rebase", "-q")
        if git("push", "-q").returncode == 0:
            return
        time.sleep(5)
    print("WARNING: push failed")


def already_done(kind, day):
    try:
        with open(f"data/latest_{kind}.json") as f:
            return json.load(f).get("date") == day.isoformat()
    except Exception:
        return False


def wait_until(t):
    while now() < t:
        time.sleep(min(30, max(1, (t - now()).total_seconds())))


# ---------------------------------------------------------------- main
def main():
    mode = (sys.argv[1] if len(sys.argv) > 1 else "auto").strip() or "auto"
    if not KEY or not SEC:
        sys.exit("Missing GitHub secrets ALPACA_KEY_ID / ALPACA_SECRET")
    git("pull", "--rebase", "-q")
    today = now().date()
    cal = calendar(today)

    if mode == "test":
        if cal and cal[0] <= now():
            publish(preclose(today, cal[0], cal[1]), prefix="test")
        else:
            d, (o, c) = last_session(today)
            publish(preclose(d, o, c), prefix="test")
        if cal and now() >= cal[1] + dt.timedelta(minutes=20):
            publish(close_snapshot(today), prefix="test")
        else:
            publish(close_snapshot(last_session(today)[0]), prefix="test")
        return

    if cal is None:
        print("Market closed today - nothing to do.")
        return
    o, c = cal
    full_day = c.hour == 16
    if full_day and not already_done("preclose", today) and now() < c - dt.timedelta(minutes=9):
        wait_until(c - dt.timedelta(minutes=17))  # 3:43 pm on a normal day
        publish(preclose(today, o, c))
    if not already_done("close", today):
        if now() > c + dt.timedelta(hours=3):
            print("Too late for today's close snapshot.")
            return
        wait_until(c + dt.timedelta(minutes=20))  # 4:20 pm (1:20 pm on half days)
        publish(close_snapshot(today))


if __name__ == "__main__":
    main()
