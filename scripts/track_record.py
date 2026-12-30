"""
The public track record of the real book: a unit price (NAV), 100 at the start date.

Each day's return is what the shares and cash held at the previous close did until this close, so sold names count for as
long as they were held, and deposits or withdrawals do not move it. P&L over cost (public-summary.json) does neither.

  data/track-record.json     public: index levels, percentages and ratios only. Never an amount, a ticker or a share count.
  data/track-state.enc.json  encrypted: the shares and cash held at the last recorded close, for the next run.

Not in the number: fees, taxes, dividends paid into cash, and the gap between a trade's price and that day's close.

Usage:
    python scripts/track_record.py              append every finished day (daily job, after update_prices.py)
    python scripts/track_record.py --dry-run
    python scripts/track_record.py --backfill   rebuild everything from this repo's history (needs a full clone)
"""
import argparse
import base64
import datetime as dt
import json
import re
import statistics as st
import subprocess
import sys
import zoneinfo

import yfinance as yf
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

import book_crypto as bc

DATA = bc.REPO_ROOT / "data"
RECORD, STATE = DATA / "track-record.json", DATA / "track-state.enc.json"
START = dt.date(2026, 9, 2)  # the first evening the book held every account
KST = zoneinfo.ZoneInfo("Asia/Seoul")
INDEX = {"sp500": "^GSPC", "ndx": "^NDX", "kospi": "^KS11"}
FX = {"USD": "USDKRW=X", "EUR": "EURKRW=X", "SGD": "SGDKRW=X"}
UNQUOTED = re.compile(r"^T\d")  # Treasury notes: Yahoo has no price, so the book's own price is used
STALE_DAYS = 12


def slim(book):
    """Only what the next return needs."""
    cash = {}
    for acc in book.get("accounts") or []:
        raw = acc.get("cash")
        for cur, amt in (raw if isinstance(raw, dict) else {"KRW": raw or 0}).items():
            cash[cur] = cash.get(cur, 0.0) + float(amt or 0)
    if not cash and book.get("cashAmount"):
        cash["KRW"] = float(book["cashAmount"])
    return {"cash": cash, "holdings": [{"ticker": h["ticker"], "currency": h.get("currency") or "KRW", "shares": float(h["shares"]),
                                        "price": float(h.get("price") or 0)} for h in book.get("holdings") or [] if h.get("shares")]}


class Prices:
    def __init__(self, tickers, since):
        self.pts, begin = {}, (since - dt.timedelta(days=STALE_DAYS + 3)).isoformat()
        for t in sorted({*tickers, *INDEX.values(), *FX.values()}):
            for _ in range(3):
                s = yf.Ticker(t).history(start=begin, auto_adjust=False)
                if not s.empty:
                    break
            self.pts[t] = [(i.date(), float(c)) for i, c in s["Close"].dropna().items()] if not s.empty else []

    def at(self, ticker, day):
        """The last close on or before `day`. A missing or old one stops the run: a guess here would stay in the record."""
        last = next((p for p in reversed(self.pts[ticker]) if p[0] <= day), None)
        if last is None or (day - last[0]).days > STALE_DAYS:
            raise RuntimeError(f"no usable close for a needed price on {day}")
        return last[1]

    def fx(self, cur, day):
        return 1.0 if cur == "KRW" else self.at(FX[cur], day)


def value(held, px, day):
    eq = sum(h["shares"] * (h["price"] if UNQUOTED.match(h["ticker"]) else px.at(h["ticker"], day)) * px.fx(h["currency"], day)
             for h in held["holdings"])
    return eq, eq + sum(a * px.fx(c, day) for c, a in held["cash"].items())


def step(series, held, px, day):
    """Append `day`, given what was held at the last recorded close."""
    prev = series[-1]
    before = dt.date.fromisoformat(prev["d"])
    eq0, v0 = value(held, px, before)
    _, v1 = value(held, px, day)
    row = {"d": day.isoformat(), "nav": round(prev["nav"] * v1 / v0, 4), "eq": round(eq0 / v0 * 100, 1)}
    series.append({**row, **levels(px, day)})


def levels(px, day):
    out = {}
    for k, t in INDEX.items():
        now, base = (px.at(t, d) * (1 if k == "kospi" else px.fx("USD", d)) for d in (day, START))
        out[k] = round(now / base * 100, 4)
    return {**out, "usdkrw": round(px.fx("USD", day), 2)}


def rets(xs):
    return [b / a - 1 for a, b in zip(xs, xs[1:])]


def drawdown(xs):
    peak = low = 0.0
    for x in xs:
        peak = max(peak, x)
        low = min(low, x / peak - 1)
    return round(low * 100, 2)


def stats(series, journal):
    nav, sp = [r["nav"] for r in series], [r["sp500"] for r in series]
    out = {"returnPct": round(nav[-1] - 100, 2), "days": len(series) - 1,
           "maxDrawdownPct": drawdown(nav), "sp500MaxDrawdownPct": drawdown(sp),
           "avgCashPct": round(100 - st.mean(r["eq"] for r in series[1:]), 1) if len(series) > 1 else None}
    if len(series) > 40:
        a, b = rets(nav), rets(sp)
        out["volPct"], out["sp500VolPct"] = (round(st.stdev(x) * 252 ** 0.5 * 100, 1) for x in (a, b))
        # Seoul closes before New York opens, so part of the reaction lands a day later: same-day beta plus next-day beta.
        out["betaSp500"] = round(sum(two_betas(a[1:], b[1:], b[:-1])), 2)
    done = [j["returnPct"] for j in journal or [] if j.get("side") == "sell" and isinstance(j.get("returnPct"), (int, float))]
    out["closedTrades"], out["closedWins"] = len(done), sum(x > 0 for x in done)
    return out


def two_betas(y, x1, x2):
    c, v = st.covariance, st.variance
    det = v(x1) * v(x2) - c(x1, x2) ** 2
    return ((c(y, x1) * v(x2) - c(y, x2) * c(x1, x2)) / det, (c(y, x2) * v(x1) - c(y, x1) * c(x1, x2)) / det)


def weekdays(after, until):
    d = after + dt.timedelta(days=1)
    while d <= until:
        if d.weekday() < 5:
            yield d
        d += dt.timedelta(days=1)


def last_finished_day(now=None):
    """Yesterday in Seoul: New York has closed by 06:00 KST. Before 07:00, the day before that."""
    now = now or dt.datetime.now(KST)
    return now.date() - dt.timedelta(days=1 if now.hour >= 7 else 2)


def write(series, held, journal, dry):
    rec = {"startDate": START.isoformat(), "asOf": series[-1]["d"], "base": 100, "currency": "KRW",
           "note": "Daily return of the shares and cash actually held; not externally verified. Excludes fees, taxes and dividends.",
           "stats": stats(series, journal), "series": series}
    print(f"track record: {rec['asOf']} NAV {series[-1]['nav']:.2f}, {json.dumps(rec['stats'])}")
    if dry:
        return
    RECORD.write_text(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    bc.save(STATE, {"asOf": rec["asOf"], **held})


def append(dry=False, now=None):
    book, rec, state = bc.load(bc.BOOK_PATH), json.loads(RECORD.read_text(encoding="utf-8")), bc.load(STATE)
    if not state or state["asOf"] != rec["asOf"]:
        raise RuntimeError("track-state and track-record disagree: run --backfill")
    series, days = rec["series"], list(weekdays(dt.date.fromisoformat(rec["asOf"]), last_finished_day(now)))
    if not days:
        print("track record: nothing new")
        return
    px = Prices([h["ticker"] for h in state["holdings"] if not UNQUOTED.match(h["ticker"])], START)
    for day in days:
        step(series, state, px, day)
    write(series, slim(book), book.get("journal"), dry)


def books_from_git():
    """{Seoul date: the last book committed that day}, decrypted in memory only."""
    def git(*a):
        return subprocess.run(["git", "-C", str(bc.REPO_ROOT), *a], capture_output=True, text=True, check=True).stdout
    last = {}
    for name in ("my-portfolio.json", "my-portfolio.enc.json"):
        for line in git("log", "--reverse", "--diff-filter=AM", "--format=%h %cI", "--", f"data/{name}").splitlines():
            h, t = line.split()
            t = dt.datetime.fromisoformat(t).astimezone(KST)
            if t.date() not in last or t >= last[t.date()][0]:
                last[t.date()] = (t, h, name)
    out = {}
    for day, (_, h, name) in last.items():
        raw = json.loads(git("show", f"{h}:data/{name}"))
        if "ct" in raw:
            key = bc._key(bc.password(), base64.b64decode(raw["salt"]), raw["iter"])
            raw = json.loads(AESGCM(key).decrypt(base64.b64decode(raw["iv"]), base64.b64decode(raw["ct"]), None))
        out[day] = raw
    return out


def backfill(dry=False, until=None):
    books = books_from_git()
    held_on = lambda day: slim(books[max(d for d in books if d <= day)])  # noqa: E731
    px = Prices({h["ticker"] for b in books.values() for h in slim(b)["holdings"] if not UNQUOTED.match(h["ticker"])}, START)
    series = [{"d": START.isoformat(), "nav": 100.0, "eq": round(100 * (lambda e, v: e / v)(*value(held_on(START), px, START)), 1),
               **levels(px, START)}]
    for day in weekdays(START, until or last_finished_day()):
        step(series, held_on(dt.date.fromisoformat(series[-1]["d"])), px, day)
    now = bc.load(bc.BOOK_PATH)
    write(series, held_on(dt.date.fromisoformat(series[-1]["d"])) if until else slim(now), now.get("journal"), dry)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--backfill", action="store_true")
    a = p.parse_args()
    if not bc.password():
        sys.exit("track record skipped: no PORTFOLIO_PASSWORD")
    (backfill if a.backfill else append)(a.dry_run)
