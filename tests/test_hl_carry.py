"""Hyperliquid fonlama motoru (paper) testleri."""
import pytest

from agents import hl_carry as hl
from agents.hl_carry import HLCarryEngine, HLCarryParams, MemoryHLStore, SQLiteHLStore, HOUR_MS

T0 = 1_780_000_000_000 // HOUR_MS * HOUR_MS


class FakeData:
    def __init__(self, prices, funding=None):
        self.t = T0
        self.px = dict(prices)
        self.funding = funding or {}      # coin -> [(t_ms, rate)]

    def now_ms(self):
        return self.t

    def prices(self, coins):
        return {c: self.px[c] for c in coins if c in self.px}

    def funding_history(self, coin, start_ms, end_ms):
        return [{"time": t, "rate": r} for t, r in self.funding.get(coin, []) if start_ms <= t <= end_ms]


def params(**kw):
    base = dict(coins=["BTC", "ETH"], capital=1000.0, notional_frac=0.8, spot_fee=0.0007, perp_fee=0.00045,
                slippage=0.0002, drift=0.10, min_margin_ratio=0.12)
    base.update(kw)
    return HLCarryParams(**base)


def test_initial_setup_is_delta_neutral_and_charges_fees():
    d = FakeData({"BTC": 100_000.0, "ETH": 4_000.0})
    eng = HLCarryEngine(d, MemoryHLStore(), params())
    r = eng.step()
    assert r["rebalance"]["reason"] == "ilk_kurulum"
    snap = eng.snapshot()
    assert snap["notional"] == pytest.approx(800.0)
    fee = 800.0 * params().cost_rate
    assert snap["equity"] == pytest.approx(1000.0 - fee)
    assert snap["margin_ratio"] == pytest.approx((200.0 - fee) / 800.0)
    assert {lg["coin"] for lg in snap["legs"]} == {"BTC", "ETH"}


def test_funding_accrues_to_short_and_ignores_events_before_setup():
    d = FakeData({"BTC": 100_000.0, "ETH": 4_000.0},
                 funding={"BTC": [(T0 - HOUR_MS, 0.01)], "ETH": []})
    eng = HLCarryEngine(d, MemoryHLStore(), params())
    eng.step()
    eq0 = eng.snapshot()["equity"]
    d.funding["BTC"] += [(T0 + HOUR_MS, 0.0001), (T0 + 2 * HOUR_MS, 0.0001)]
    d.funding["ETH"] += [(T0 + HOUR_MS, -0.0001)]
    d.t = T0 + 2 * HOUR_MS + 5_000
    r = eng.step()
    expected = 400.0 * 0.0001 * 2 - 400.0 * 0.0001
    assert r["funding"] == pytest.approx(expected)
    assert eng.snapshot()["equity"] == pytest.approx(eq0 + expected)
    # aynı olaylar ikinci kez sayılmaz
    d.t += HOUR_MS
    assert eng.step()["funding"] == 0.0


def test_price_moves_do_not_change_equity_and_margin_is_restored():
    d = FakeData({"BTC": 100_000.0, "ETH": 4_000.0})
    eng = HLCarryEngine(d, MemoryHLStore(), params(drift=10.0))   # yalnızca teminat kuralı tetiklesin
    eng.step()
    eq0 = eng.snapshot()["equity"]
    reasons = []
    for k in range(1, 40):                       # fiyatlar %2'lik adımlarla ~%120 yükselir
        d.t = T0 + k * HOUR_MS
        d.px = {"BTC": d.px["BTC"] * 1.02, "ETH": d.px["ETH"] * 1.02}
        r = eng.step()
        if r["rebalance"]:
            reasons.append(r["rebalance"]["reason"])
        mr = eng.margin_ratio(d.px)
        assert mr is not None and mr > 0.10      # teminat hiçbir zaman likidasyon bölgesine inmez
    assert "teminat" in reasons
    snap = eng.snapshot()
    # delta-nötr: fiyat K/Z yok, yalnızca dengeleme komisyonları
    assert snap["equity"] == pytest.approx(eq0 - (snap["fees_total"] - (1000.0 - eq0)))
    assert snap["equity"] < eq0 and snap["equity"] > eq0 - 5


def test_drift_rebalance_resizes_to_target():
    d = FakeData({"BTC": 100_000.0, "ETH": 4_000.0})
    eng = HLCarryEngine(d, MemoryHLStore(), params(min_margin_ratio=0.0))
    eng.step()
    d.t += HOUR_MS
    d.px["ETH"] = 4_000.0 * 0.85
    r = eng.step()
    assert r["rebalance"]["reason"] == "sapma"
    eq = eng.equity(d.px)
    for c in ("BTC", "ETH"):
        assert eng.state["spot_qty"][c] * d.px[c] == pytest.approx(eq * 0.4, rel=1e-3)   # hedef komisyon öncesi kasayla


def test_sqlite_store_roundtrip_and_resume(tmp_path):
    db = tmp_path / "hl.db"
    d = FakeData({"BTC": 100_000.0, "ETH": 4_000.0}, funding={"BTC": [], "ETH": []})
    eng = HLCarryEngine(d, SQLiteHLStore(db), params())
    eng.step()
    d.funding["BTC"].append((T0 + HOUR_MS, 0.0002))
    d.t = T0 + HOUR_MS + 1000
    eng.step()
    eng2 = HLCarryEngine(d, SQLiteHLStore(db), params())
    assert eng2.state["spot_qty"] == pytest.approx(eng.state["spot_qty"])
    d.t += HOUR_MS
    r = eng2.step()
    assert r["rebalance"] is None                 # yeniden başlatmada ikinci kurulum yapılmaz
    rows = eng2.store.recent_equity()
    assert [r["ts_ms"] for r in rows] == [T0, T0 + HOUR_MS, T0 + 2 * HOUR_MS]
    assert rows[-1]["funding_total"] == pytest.approx(400.0 * 0.0002)


def test_missing_price_skips_step_without_changing_state():
    d = FakeData({"BTC": 100_000.0})
    eng = HLCarryEngine(d, MemoryHLStore(), params())
    with pytest.raises(hl.HLDataError):
        eng.step()
    assert eng.state["spot_qty"] == {}


class FakeResp:
    def __init__(self, data, code=200):
        self._d, self.status_code, self.text = data, code, str(data)

    def json(self):
        return self._d


class FakeSession:
    def __init__(self):
        self.bodies = []

    def post(self, url, json=None, timeout=None):
        self.bodies.append(json)
        if json["type"] == "allMids":
            return FakeResp({"BTC": "100000.5", "ETH": "4000", "XYZ": "bad"})
        start = json["startTime"]
        n = 500 if start == T0 else 3
        return FakeResp([{"coin": json["coin"], "fundingRate": "0.0000125", "premium": "0",
                          "time": start + i * HOUR_MS} for i in range(n)])


def test_live_data_parses_prices_and_paginates_funding():
    s = FakeSession()
    d = hl.LiveHLData(base_url="https://example.invalid", session=s)
    assert d.prices(["BTC", "ETH", "XYZ", "SOL"]) == {"BTC": 100000.5, "ETH": 4000.0}
    rows = d.funding_history("BTC", T0, T0 + 10_000 * HOUR_MS)
    assert len(rows) == 503
    assert sum(1 for b in s.bodies if b["type"] == "fundingHistory") == 2
    assert rows[0] == {"time": T0, "rate": 0.0000125}


def test_status_text_mentions_paper_and_legs():
    d = FakeData({"BTC": 100_000.0, "ETH": 4_000.0})
    eng = HLCarryEngine(d, MemoryHLStore(), params())
    assert "Henüz kurulum" in hl.status_text(eng)
    eng.step()
    txt = hl.status_text(eng)
    assert "paper" in txt and "BTC" in txt and "ETH" in txt and "Gerçek emir yok" in txt
