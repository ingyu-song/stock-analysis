"""
Daily price refresh.

Touches prices only. Share counts, cost basis, cash and the monthly rebalance
decisions belong to the user and to claude_invest.py — this script must never
rewrite them.

  data/my-portfolio.enc.json 실제 보유 포지션 (암호화, scripts/book_crypto.py)
  data/claude-portfolio.json 클로드 모의투자 (평가금액만; 매매는 월 1회 리밸런싱)
  data/coverage.json         커버리지 종목 시세

Usage:
    python scripts/update_prices.py
    python scripts/update_prices.py --dry-run
"""
import argparse
import datetime
import json
import sys
import zoneinfo
from pathlib import Path

import yfinance as yf

import book_crypto

REPO_ROOT = Path(__file__).resolve().parent.parent
DATA = REPO_ROOT / "data"
POSITION_PATH = book_crypto.BOOK_PATH
CLAUDE_PATH = DATA / "claude-portfolio.json"
COVERAGE_PATH = DATA / "coverage.json"
BENCHMARK_PATH = DATA / "benchmarks.json"
PUBLIC_SUMMARY_PATH = DATA / "public-summary.json"

FX_TICKERS = {"USD": "USDKRW=X", "EUR": "EURKRW=X", "SGD": "SGDKRW=X"}
KST = zoneinfo.ZoneInfo("Asia/Seoul")

_quote_cache = {}
_hist_cache = {}


def get_history_closes(ticker, days=220):
    """Cached daily Close series (date -> float) over the last `days` calendar days."""
    if ticker in _hist_cache:
        return _hist_cache[ticker]
    start = (now_kst().date() - datetime.timedelta(days=days)).isoformat()
    try:
        hist = yf.Ticker(ticker).history(start=start, auto_adjust=False)
        closes = hist["Close"].dropna() if not hist.empty else None
        if closes is not None and len(closes):
            pts = [(d.date(), float(v)) for d, v in closes.items()]
            _hist_cache[ticker] = pts
            return pts
    except Exception:
        pass
    _hist_cache[ticker] = []
    return []


def close_for_window(pts, window_key, inception_date):
    """Return (base_price, last_price, base_date_str, capped) for 1D, 1W, 1M, 6M."""
    if not pts:
        return None, None, None, False
    last_date, last_px = pts[-1]
    if window_key == "1D":
        if len(pts) >= 2:
            return pts[-2][1], last_px, pts[-2][0].isoformat(), False
        return last_px, last_px, last_date.isoformat(), False

    delta_days = {"1W": 7, "1M": 30, "6M": 183}[window_key]
    raw_target = last_date - datetime.timedelta(days=delta_days)
    capped = window_key == "6M" and raw_target < inception_date
    target = inception_date if capped else raw_target

    if capped:
        # First trading close on or after inception (matches existing benchmarks baseline)
        for d, v in pts:
            if d >= target:
                return v, last_px, d.isoformat(), True
        return pts[0][1], last_px, pts[0][0].isoformat(), True

    # Most recent trading close on or before target
    cand = None
    for d, v in pts:
        if d <= target:
            cand = (d, v)
        else:
            break
    if cand is None:
        cand = pts[0]
    return cand[1], last_px, cand[0].isoformat(), False


def quote(ticker):
    """(last, previous close) for `ticker`; (None, None) if Yahoo has nothing."""
    if ticker in _quote_cache:
        return _quote_cache[ticker]

    last = prev = None
    tk = yf.Ticker(ticker)
    try:
        fi = tk.fast_info
        last = fi.get("lastPrice")
        prev = fi.get("previousClose")
    except Exception:
        pass

    if not last or not prev:
        # fast_info comes back empty for some thin listings
        try:
            closes = tk.history(period="5d")["Close"].dropna()
            if len(closes):
                last = last or float(closes.iloc[-1])
            if len(closes) > 1:
                prev = prev or float(closes.iloc[-2])
        except Exception:
            pass

    result = (float(last) if last else None, float(prev) if prev else None)
    _quote_cache[ticker] = result
    return result


def next_earnings(ticker):
    """Next scheduled earnings date, or None. Yahoo returns a list; past dates
    still show up for names that have already reported, so filter them out."""
    try:
        cal = yf.Ticker(ticker).calendar
        dates = (cal or {}).get("Earnings Date") or []
        if not isinstance(dates, (list, tuple)):
            dates = [dates]
        today = datetime.date.today()
        upcoming = sorted(d for d in dates if isinstance(d, datetime.date) and d >= today)
        return upcoming[0].isoformat() if upcoming else None
    except Exception:
        return None


def round_for(currency, px):
    return round(px, 0 if currency == "KRW" else 4)


def now_kst():
    return datetime.datetime.now(KST)


def fetch_fx(failures):
    """Latest rates, plus the prior close of each — the daily P&L needs both,
    because a USD holding's move in won is its own move plus the currency's."""
    rates = {"KRW": 1.0}
    prev_rates = {"KRW": 1.0}
    for code, ticker in FX_TICKERS.items():
        px, prev = quote(ticker)
        if px is None:
            failures.append(ticker)
            print(f"  {ticker}: FAILED")
            continue
        rates[code] = round(px, 2)
        if prev:
            prev_rates[code] = round(prev, 2)
        print(f"  {ticker}: {rates[code]:,.2f}" + (f"  (전일 {prev_rates[code]:,.2f})" if prev else ""))
    return rates, prev_rates


def refresh_positions(rates, prev_rates, failures, dry_run):
    # The book is committed encrypted. Without the password (secret not set)
    # it is skipped — never written back in plaintext.
    try:
        book = book_crypto.load(POSITION_PATH)
    except book_crypto.NoPassword as e:
        print(f"  {e} — 보유 포지션은 건너뜁니다", file=sys.stderr)
        return False
    if book is None:
        print(f"  {POSITION_PATH.name} 이 없습니다", file=sys.stderr)
        return False
    if "USD" in rates:
        book["fxRate"] = rates["USD"]
    if "EUR" in rates:
        book["fxRateEUR"] = rates["EUR"]
    if "USD" in prev_rates:
        book["fxRatePrev"] = prev_rates["USD"]
    if "EUR" in prev_rates:
        book["fxRateEURPrev"] = prev_rates["EUR"]

    local_fail = 0
    priced = [h for h in book["holdings"] if not h.get("manualPrice")]
    for h in priced:
        px, prev = quote(h["ticker"])
        if px is None:
            local_fail += 1
            failures.append(h["ticker"])
            print(f"  {h['ticker']:<12} FAILED, keeping {h.get('price')}")
            continue
        h["price"] = round_for(h["currency"], px)
        # Stored per holding so the page can show a day's move without a market
        # data call of its own (a static site cannot make one). It is the close
        # before the latest session, so it moves forward one session per run.
        if prev:
            h["prevClose"] = round_for(h["currency"], prev)
        else:
            h.pop("prevClose", None)
        chg = f"{(px / prev - 1) * 100:+.2f}%" if prev else "n/a"
        print(f"  {h['ticker']:<12} {h['price']}  (전일 {h.get('prevClose', '-')}, {chg})")

    # Every lookup failing means Yahoo is down. Stamping a fresh updatedAt then
    # would push every browser to re-seed identical numbers for nothing.
    if local_fail >= len(priced):
        print(f"  all lookups failed — leaving {POSITION_PATH.name} alone", file=sys.stderr)
        return False

    book["updatedAt"] = now_kst().strftime("%Y-%m-%d %H:%M")
    book["source"] = "Yahoo Finance 종가 (scripts/update_prices.py)"
    if not dry_run:
        book_crypto.save(POSITION_PATH, book)
        write_public_summary(book, rates, prev_rates)
    return True


def _norm_cash(cash):
    if isinstance(cash, (int, float)):
        return {"KRW": float(cash)}
    if isinstance(cash, dict):
        return {k: float(v) for k, v in cash.items() if v}
    return {}


def write_public_summary(book, rates, prev_rates):
    """Export aggregate fund-level metrics only (no holdings or account names) for IGS Equities."""
    fx_now = {"KRW": 1.0, "USD": float(book.get("fxRate") or rates.get("USD") or 0), "EUR": float(book.get("fxRateEUR") or rates.get("EUR") or 0), "SGD": float(rates.get("SGD") or 0)}
    fx_prev = {"KRW": 1.0, "USD": float(book.get("fxRatePrev") or prev_rates.get("USD") or fx_now["USD"]), "EUR": float(book.get("fxRateEURPrev") or prev_rates.get("EUR") or fx_now["EUR"]), "SGD": float(prev_rates.get("SGD") or fx_now["SGD"])}

    cash_by_cur = {}
    for acc in book.get("accounts") or []:
        for cur, amt in _norm_cash(acc.get("cash")).items():
            cash_by_cur[cur] = cash_by_cur.get(cur, 0.0) + amt
    if not cash_by_cur and book.get("cashAmount"):
        cash_by_cur["KRW"] = float(book["cashAmount"])

    cash_val = sum(amt * fx_now.get(cur, 1.0) for cur, amt in cash_by_cur.items())
    cash_prev = sum(amt * fx_prev.get(cur, 1.0) for cur, amt in cash_by_cur.items())
    fx_on_cash = cash_val - cash_prev

    equity_val = 0.0
    cost_val = 0.0
    day_now = 0.0
    day_prev = 0.0
    holdings = book.get("holdings") or []
    for h in holdings:
        sh = float(h.get("shares") or 0)
        px = float(h.get("price") or 0)
        cur = h.get("currency") or "KRW"
        equity_val += sh * px * fx_now.get(cur, 1.0)
        cost_val += float(h.get("costKRW") or 0)
        pc = float(h.get("prevClose") or 0)
        if pc > 0:
            day_now += sh * px * fx_now.get(cur, 1.0)
            day_prev += sh * pc * fx_prev.get(cur, 1.0)

    total_aum = cash_val + equity_val
    pnl_base = equity_val - cost_val
    pnl_pct = (pnl_base / cost_val * 100.0) if cost_val > 0 else 0.0
    cash_pct = (cash_val / total_aum * 100.0) if total_aum > 0 else 0.0
    daily_pnl = (day_now - day_prev) + fx_on_cash
    daily_base = day_prev + cash_prev
    daily_pct = (daily_pnl / daily_base * 100.0) if daily_base > 0 else 0.0

    # Multi-timeframe aggregate returns: 1D, 1W, 1M, 6M (capped at inception date)
    inception_str = "2026-08-12"
    try:
        bm_meta = json.loads(BENCHMARK_PATH.read_text(encoding="utf-8"))
        inception_str = bm_meta.get("startDate") or inception_str
    except Exception:
        pass
    inception_date = datetime.date.fromisoformat(inception_str)

    fx_hist = {
        "USD": get_history_closes(FX_TICKERS["USD"]),
        "EUR": get_history_closes(FX_TICKERS["EUR"]),
        "SGD": get_history_closes(FX_TICKERS["SGD"]),
    }

    def portfolio_window_return(win_key):
        if win_key == "1D":
            _, _, bd, _ = close_for_window(fx_hist["USD"], "1D", inception_date)
            return {"returnPct": round(daily_pct, 2), "baseDate": bd or now_kst().date().isoformat(), "cappedToInception": False}
        if win_key == "6M":
            raw_6m = now_kst().date() - datetime.timedelta(days=183)
            if raw_6m < inception_date:
                return {"returnPct": round(pnl_pct, 2), "baseDate": inception_str, "cappedToInception": True}

        fx_base = {"KRW": 1.0}
        base_dates = []
        capped_flag = False
        for cur in ("USD", "EUR", "SGD"):
            bpx, _, bd, cap = close_for_window(fx_hist[cur], win_key, inception_date)
            fx_base[cur] = bpx if bpx else fx_now.get(cur, 1.0)
            if bd:
                base_dates.append(bd)
            if cap:
                capped_flag = True

        cash_b = sum(amt * fx_base.get(cur, 1.0) for cur, amt in cash_by_cur.items())
        eq_b = 0.0
        for h in holdings:
            sh = float(h.get("shares") or 0)
            cur = h.get("currency") or "KRW"
            pts = get_history_closes(h["ticker"])
            bpx, _, _, _ = close_for_window(pts, win_key, inception_date)
            ref_px = bpx if bpx else float(h.get("price") or 0)
            eq_b += sh * ref_px * fx_base.get(cur, 1.0)

        base_total = cash_b + eq_b
        ret_w = ((total_aum / base_total) - 1.0) * 100.0 if base_total > 0 else 0.0
        return {
            "returnPct": round(ret_w, 2),
            "baseDate": min(base_dates) if base_dates else inception_str,
            "cappedToInception": capped_flag,
        }

    periods = {k: portfolio_window_return(k) for k in ("1D", "1W", "1M", "6M")}

    summary = {
        "updatedAt": book.get("updatedAt"),
        "inceptionDate": inception_str,
        "currency": "KRW",
        "totalAUM": round(total_aum),
        "equityValue": round(equity_val),
        "cashValue": round(cash_val),
        "cashPct": round(cash_pct, 2),
        "totalCost": round(cost_val),
        "pnlBase": round(pnl_base),
        "pnlPct": round(pnl_pct, 2),
        "dailyPnl": round(daily_pnl),
        "dailyPct": round(daily_pct, 2),
        "positionsCount": len(holdings),
        "fxUSD": round(fx_now["USD"], 2),
        "fxEUR": round(fx_now["EUR"], 2),
        "periods": periods,
    }
    PUBLIC_SUMMARY_PATH.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"  public-summary.json updated: AUM ₩{summary['totalAUM']:,} (1D {periods['1D']['returnPct']:+.2f}%, 1W {periods['1W']['returnPct']:+.2f}%, 1M {periods['1M']['returnPct']:+.2f}%, 6M {periods['6M']['returnPct']:+.2f}%)")


def refresh_claude(rates, failures, dry_run):
    """Marks the paper portfolio to market. Trades stay monthly (claude_invest.py)."""
    book = json.loads(CLAUDE_PATH.read_text(encoding="utf-8"))
    today = now_kst().strftime("%Y-%m-%d")

    local_fail = 0
    for h in book["holdings"]:
        px, _ = quote(h["ticker"])
        if px is None:
            local_fail += 1
            failures.append(h["ticker"])
            print(f"  {h['ticker']:<12} FAILED, keeping {h.get('lastPrice')}")
            continue
        rate = rates.get(h["currency"])
        if rate is None:
            print(f"  {h['ticker']:<12} no {h['currency']} rate, skipping")
            continue
        print(f"  {h['ticker']:<12} {h.get('lastPrice')} -> {px}")
        h["lastPrice"] = px
        h["lastPriceDate"] = today
        h["marketValueKRW"] = h["shares"] * px * rate

    if local_fail >= len(book["holdings"]):
        print("  all lookups failed — leaving claude-portfolio.json alone", file=sys.stderr)
        return False

    equity = sum(h.get("marketValueKRW", 0) for h in book["holdings"])
    total = book["cash"] + equity
    entry = {"date": today, "totalValue": total, "cash": book["cash"], "equityValue": equity}

    # One point per day: re-running replaces today's rather than stacking.
    history = [v for v in book.get("valueHistory", []) if v.get("date") != today]
    history.append(entry)
    book["valueHistory"] = history
    book["lastUpdated"] = now_kst().isoformat()

    invested = book.get("startingAUM", 0) + sum(f.get("amountKRW", 0) for f in book.get("cashFlows", []))
    ret = (total / invested - 1) * 100 if invested else 0
    print(f"  AUM {total:,.0f} KRW ({ret:+.2f}% vs 시작)")

    if not dry_run:
        CLAUDE_PATH.write_text(json.dumps(book, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return True


def refresh_coverage(failures, dry_run):
    book = json.loads(COVERAGE_PATH.read_text(encoding="utf-8"))

    local_fail = 0
    for c in book["names"]:
        px, prev = quote(c["ticker"])
        if px is None:
            local_fail += 1
            failures.append(c["ticker"])
            print(f"  {c['ticker']:<12} FAILED, keeping {c.get('price')}")
            continue
        c["price"] = round_for(c["currency"], px)
        if prev:
            c["prevClose"] = round_for(c["currency"], prev)
        earnings = next_earnings(c["ticker"])
        if earnings:
            c["nextEarnings"] = earnings
        else:
            c.pop("nextEarnings", None)
        chg = (px / prev - 1) * 100 if prev else float("nan")
        print(f"  {c['ticker']:<12} {c['price']:>12,.2f} {c['currency']}  {chg:+7.2f}%  실적 {earnings or '-'}")

    if local_fail >= len(book["names"]):
        print("  all lookups failed — leaving coverage.json alone", file=sys.stderr)
        return False

    book["updatedAt"] = now_kst().strftime("%Y-%m-%d %H:%M")
    if not dry_run:
        COVERAGE_PATH.write_text(json.dumps(book, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return True


def close_on_or_after(ticker, start):
    """First close at or after `start`, plus the latest close. Indices skip
    holidays, so the baseline is the first session on or after the start date."""
    hist = yf.Ticker(ticker).history(start=start, auto_adjust=False)
    closes = hist["Close"].dropna() if not hist.empty else None
    if closes is None or not len(closes):
        return None, None, None
    return float(closes.iloc[0]), float(closes.iloc[-1]), str(closes.index[0].date())


def refresh_benchmarks(failures, dry_run):
    book = json.loads(BENCHMARK_PATH.read_text(encoding="utf-8"))
    start = book["startDate"]
    inception_date = datetime.date.fromisoformat(start)

    fx_pts = get_history_closes(FX_TICKERS["USD"])
    fx_start, fx_now, _, _ = close_for_window(fx_pts, "6M", inception_date)
    if fx_start:
        book["fxStart"] = round(fx_start, 2)
        book["fxNow"] = round(fx_now, 2)
        book["fxReturnPct"] = round((fx_now / fx_start - 1) * 100, 2)

    fx_periods = {}
    for wk in ("1D", "1W", "1M", "6M"):
        fb, fn, fbd, fcap = close_for_window(fx_pts, wk, inception_date)
        fx_periods[wk] = {
            "fxBase": round(fb, 2) if fb else None,
            "fxNow": round(fn, 2) if fn else None,
            "fxReturnPct": round((fn / fb - 1) * 100, 2) if (fb and fn) else 0.0,
            "baseDate": fbd,
            "cappedToInception": fcap,
        }
    book["periodsMeta"] = fx_periods

    local_fail = 0
    for b in book["items"]:
        pts = get_history_closes(b["ticker"])
        if not pts:
            local_fail += 1
            failures.append(b["ticker"])
            print(f"  {b['ticker']:<10} FAILED, keeping {b.get('returnPct')}")
            continue

        b_periods = {}
        for wk in ("1D", "1W", "1M", "6M"):
            first, last, first_date, cap = close_for_window(pts, wk, inception_date)
            if first is None:
                continue
            ret_loc = round((last / first - 1) * 100, 2)
            fb = fx_periods[wk]["fxBase"]
            fn = fx_periods[wk]["fxNow"]
            if b["currency"] == "KRW" or not fb or not fn:
                ret_krw = ret_loc
            else:
                ret_krw = round((last * fn) / (first * fb) * 100 - 100, 2)
            b_periods[wk] = {
                "basePrice": round(first, 2),
                "baseDate": first_date,
                "returnPct": ret_loc,
                "returnPctKRW": ret_krw,
                "cappedToInception": cap,
            }

        b["periods"] = b_periods
        # Preserve top-level inception / 6M fields for backward compatibility
        inc = b_periods.get("6M") or {}
        if inc:
            b["startPrice"] = inc["basePrice"]
            b["startDateActual"] = inc["baseDate"]
            b["price"] = round(pts[-1][1], 2)
            b["returnPct"] = inc["returnPct"]
            b["returnPctKRW"] = inc["returnPctKRW"]
        print(f"  {b['ticker']:<10} {b['name']:<12} 1D {b_periods.get('1D',{}).get('returnPctKRW',0):+6.2f}% | 1W {b_periods.get('1W',{}).get('returnPctKRW',0):+6.2f}% | 1M {b_periods.get('1M',{}).get('returnPctKRW',0):+6.2f}% | 6M {b_periods.get('6M',{}).get('returnPctKRW',0):+6.2f}%")

    if local_fail >= len(book["items"]):
        print("  all lookups failed — leaving benchmarks.json alone", file=sys.stderr)
        return False

    book["updatedAt"] = now_kst().strftime("%Y-%m-%d %H:%M")
    if not dry_run:
        BENCHMARK_PATH.write_text(json.dumps(book, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="Print the new prices without writing")
    args = parser.parse_args()

    failures = []
    print("FX...")
    rates, prev_rates = fetch_fx(failures)

    print("\n보유 포지션...")
    ok_pos = refresh_positions(rates, prev_rates, failures, args.dry_run)
    print("\n클로드 모의투자...")
    ok_claude = refresh_claude(rates, failures, args.dry_run)
    print("\n커버리지...")
    ok_cov = refresh_coverage(failures, args.dry_run)
    print("\n벤치마크...")
    ok_bm = refresh_benchmarks(failures, args.dry_run)

    if args.dry_run:
        print("\n--dry-run: nothing written")
        return 0
    if not (ok_pos or ok_claude or ok_cov or ok_bm):
        print("\nEverything failed — nothing written.", file=sys.stderr)
        return 1

    stale = f" ({len(failures)} stale: {', '.join(sorted(set(failures)))})" if failures else ""
    print(f"\nDone @ {now_kst():%Y-%m-%d %H:%M}{stale}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
