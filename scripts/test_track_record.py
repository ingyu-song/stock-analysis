"""python -m unittest scripts/test_track_record.py  (no network, no password)"""
import datetime as dt
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import track_record as tr  # noqa: E402

D = [dt.date(2026, 9, 2) + dt.timedelta(days=i) for i in range(4)]


class Fake(tr.Prices):
    def __init__(self, **pts):
        flat = {t: [(d, 100.0) for d in D] for t in tr.INDEX.values()}
        fx = {t: [(d, 1000.0) for d in D] for t in tr.FX.values()}
        self.pts = {**flat, **fx, **{k: list(zip(D, v)) for k, v in pts.items()}}


def held(cash=0, **shares):
    return {"cash": {"KRW": cash}, "holdings": [{"ticker": t, "currency": "KRW", "shares": n, "price": 0} for t, n in shares.items()]}


def run(px, books):
    s = [{"d": D[0].isoformat(), "nav": 100.0, "eq": 0, **tr.levels(px, D[0])}]
    for b, day in zip(books, D[1:]):
        tr.step(s, b, px, day)
    return [round(r["nav"], 2) for r in s]


class TrackRecord(unittest.TestCase):
    def test_a_loss_stays_after_the_stock_is_sold(self):
        px = Fake(A=[100, 50, 50, 50])
        self.assertEqual(run(px, [held(A=10), held(cash=500), held(cash=500)]), [100, 50, 50, 50])

    def test_a_deposit_does_not_move_it(self):
        px = Fake(A=[100, 110, 110, 121])
        self.assertEqual(run(px, [held(A=10), held(A=10, cash=0), held(A=10)]), [100, 110, 110, 121])
        self.assertEqual(run(px, [held(A=10), held(A=10, cash=9e6), held(A=1000)]), [100, 110, 110, 121])

    def test_cash_in_dollars_moves_with_the_won(self):
        px = Fake()
        px.pts["USDKRW=X"] = list(zip(D, [1000, 900, 900, 900]))
        self.assertEqual(run(px, [{"cash": {"USD": 5}, "holdings": []}] * 3), [100, 90, 90, 90])

    def test_a_missing_or_old_price_stops_the_run(self):
        px = Fake(A=[100, 100, 100, 100])
        px.pts["B"] = []
        for t, day in (("B", D[1]), ("A", D[3] + dt.timedelta(days=30))):
            with self.assertRaises(RuntimeError):
                px.at(t, day)

    def test_only_finished_days_and_weekdays(self):
        at = lambda *a: tr.last_finished_day(dt.datetime(*a, tzinfo=tr.KST))  # noqa: E731
        self.assertEqual(at(2026, 12, 30, 11), dt.date(2026, 12, 29))
        self.assertEqual(at(2026, 12, 30, 3), dt.date(2026, 12, 28))
        self.assertEqual([d.day for d in tr.weekdays(dt.date(2026, 12, 24), dt.date(2026, 12, 29))], [25, 28, 29])

    def test_numbers(self):
        self.assertEqual(tr.drawdown([100, 120, 90, 130]), -25.0)
        x = [.01, -.02, .015, .003, -.007, .02]
        lag = [.004, .01, -.02, .015, .003, -.007]
        b1, b2 = tr.two_betas([.3 * a + .2 * b for a, b in zip(x, lag)], x, lag)
        self.assertAlmostEqual(b1, .3), self.assertAlmostEqual(b2, .2)


if __name__ == "__main__":
    unittest.main()
