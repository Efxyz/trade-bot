"""
Hyperliquid fonlama getirisi (delta-nötr carry) — PAPER motoru.

Strateji: BTC ve ETH için spot LONG + perp SHORT (eşit miktar). Fiyat yönünden bağımsızdır; kazanç perp SHORT'un
aldığı saatlik fonlamadan gelir. Araştırma (Eyl 2024 – Ara 2026, 4 saatlik mumlar, maliyetler dahil, sermayenin %80'i
pozisyonda): yıllık ~%7,9, 14 günlük pencerelerin %98'i pozitif. Aynı strateji Binance'te ~%4,0 (Hyperliquid'de
BTC/ETH fonlaması yaklaşık 2 kat). Ayrıntı: proje dosyalarında research/hyperliquid/RESULTS.md.

Bu modül GERÇEK EMİR GÖNDERMEZ. Yalnızca Hyperliquid'in herkese açık /info uç noktasından fiyat ve fonlama okur ve
sonucu bot veritabanında (carry_state key='hl_carry', hl_carry_equity tablosu) tutar.

Muhasebe (tek USDC havuzu = perp teminatı; spot ve perp hesabı arasında transfer serbest varsayılır):
  equity = margin + Σ spot_qty·fiyat
  Her adımda:  margin += Σ perp_qty·(fiyat − önceki_fiyat)      (perp_qty = −spot_qty)
  Fonlama:     margin −= perp_qty·fiyat·oran                  (pozitif oranda SHORT alır)
  Dengeleme:   hedef notional = equity·NOTIONAL_FRAC / coin sayısı; spot ve perp aynı miktarda ayarlanır,
               komisyon = |Δqty|·fiyat·(spot_ücret + perp_ücret + 2·kayma)
Dengeleme ne zaman yapılır: ilk kurulumda, notional hedeften DRIFT oranından fazla saptığında ya da perp teminat
oranı MIN_MARGIN_RATIO'nun altına düştüğünde (fiyat yükselince SHORT zarar eder, spot kâr eder; gerçek hayatta spot
satılıp teminata aktarılır, likidasyon riski böyle önlenir).

Bilinen basitleştirme: spot ve perp aynı fiyattan (perp orta fiyatı) değerlenir; baz farkı (spot UBTC/UETH ile perp
arasındaki küçük fark) yok sayılır.
"""
from __future__ import annotations

import contextlib
import json
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, List, Optional, Protocol

import config

HOUR_MS = 3_600_000
STATE_KEY = "hl_carry"
FUNDING_PAGE = 500          # Hyperliquid fundingHistory yanıt başına en fazla 500 kayıt döndürür


class HLDataError(RuntimeError):
    """Hyperliquid verisi alınamadı: o adım atlanır, durum değişmez."""


# --------------------------------------------------------------------------------------
# Veri
# --------------------------------------------------------------------------------------
class HLData(Protocol):
    def now_ms(self) -> int: ...
    def prices(self, coins: List[str]) -> Dict[str, float]: ...
    def funding_history(self, coin: str, start_ms: int, end_ms: int) -> List[Dict]: ...   # [{'time','rate'}]


class LiveHLData:
    """Hyperliquid herkese açık /info uç noktası (anahtar gerekmez)."""

    def __init__(self, base_url: Optional[str] = None, session=None):
        import requests
        self.url = (base_url or config.HL_API_URL).rstrip("/") + "/info"
        self.sess = session or requests.Session()

    def _post(self, body: Dict):
        last = None
        for attempt in range(3):
            try:
                r = self.sess.post(self.url, json=body, timeout=15)
            except Exception as e:
                last = f"bağlantı hatası: {e}"
                time.sleep(1.5 * (attempt + 1))
                continue
            if r.status_code == 429 or r.status_code >= 500:
                last = f"Hyperliquid {r.status_code}"
                time.sleep(2.0 * (attempt + 1))
                continue
            if r.status_code != 200:
                raise HLDataError(f"Hyperliquid {r.status_code}: {str(r.text)[:120]}")
            return r.json()
        raise HLDataError(last or "Hyperliquid yanıt vermedi")

    def now_ms(self) -> int:
        return int(time.time() * 1000)

    def prices(self, coins: List[str]) -> Dict[str, float]:
        mids = self._post({"type": "allMids"}) or {}
        out = {}
        for c in coins:
            try:
                v = float(mids.get(c))
            except (TypeError, ValueError):
                continue
            if v > 0:
                out[c] = v
        return out

    def funding_history(self, coin: str, start_ms: int, end_ms: int) -> List[Dict]:
        rows: List[Dict] = []
        t = int(start_ms)
        while t <= end_ms:
            page = self._post({"type": "fundingHistory", "coin": coin, "startTime": t, "endTime": int(end_ms)}) or []
            for x in page:
                ts = int(x["time"])
                if start_ms <= ts <= end_ms:
                    rows.append({"time": ts, "rate": float(x["fundingRate"])})
            if len(page) < FUNDING_PAGE:
                break
            t = int(page[-1]["time"]) + 1
        return rows


# --------------------------------------------------------------------------------------
# Depolama
# --------------------------------------------------------------------------------------
class MemoryHLStore:
    def __init__(self):
        self.state: Optional[Dict] = None
        self.equity: List[Dict] = []

    def load(self) -> Optional[Dict]:
        return json.loads(json.dumps(self.state)) if self.state else None

    def save(self, state: Dict) -> None:
        self.state = json.loads(json.dumps(state))

    def record_equity(self, row: Dict) -> None:
        self.equity = [r for r in self.equity if r["ts_ms"] != row["ts_ms"]] + [dict(row)]

    def recent_equity(self, limit: int = 500) -> List[Dict]:
        return sorted(self.equity, key=lambda r: r["ts_ms"])[-limit:]


class SQLiteHLStore:
    """Bot veritabanı: durum carry_state tablosunda key='hl_carry', saatlik özsermaye hl_carry_equity tablosunda."""

    def __init__(self, db_path=None):
        self.db_path = str(db_path or config.DB_PATH)
        self._lock = threading.Lock()
        with self._lock, contextlib.closing(sqlite3.connect(self.db_path, timeout=60.0)) as c, c:
            c.execute("CREATE TABLE IF NOT EXISTS carry_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            c.execute("""CREATE TABLE IF NOT EXISTS hl_carry_equity (
                ts_ms INTEGER PRIMARY KEY, ts TEXT, equity REAL, funding_total REAL, fees_total REAL,
                notional REAL, margin_ratio REAL)""")

    def _conn(self):
        c = sqlite3.connect(self.db_path, timeout=60.0)
        c.row_factory = sqlite3.Row
        return contextlib.closing(c)

    def load(self) -> Optional[Dict]:
        with self._lock, self._conn() as c:
            r = c.execute("SELECT value FROM carry_state WHERE key=?", (STATE_KEY,)).fetchone()
        return json.loads(r["value"]) if r else None

    def save(self, state: Dict) -> None:
        with self._lock, self._conn() as c, c:
            c.execute("INSERT OR REPLACE INTO carry_state(key, value) VALUES(?, ?)", (STATE_KEY, json.dumps(state)))

    def record_equity(self, r: Dict) -> None:
        with self._lock, self._conn() as c, c:
            c.execute("INSERT OR REPLACE INTO hl_carry_equity(ts_ms, ts, equity, funding_total, fees_total, notional, "
                      "margin_ratio) VALUES(?,?,?,?,?,?,?)",
                      (r["ts_ms"], r["ts"], r["equity"], r["funding_total"], r["fees_total"], r["notional"],
                       r["margin_ratio"]))

    def recent_equity(self, limit: int = 500) -> List[Dict]:
        with self._lock, self._conn() as c:
            rows = c.execute("SELECT * FROM hl_carry_equity ORDER BY ts_ms DESC LIMIT ?", (int(limit),)).fetchall()
        return [dict(r) for r in reversed(rows)]


# --------------------------------------------------------------------------------------
# Motor
# --------------------------------------------------------------------------------------
@dataclass
class HLCarryParams:
    coins: List[str] = field(default_factory=lambda: list(config.HL_CARRY_COINS))
    capital: float = config.HL_CARRY_CAPITAL_USDT
    notional_frac: float = config.HL_CARRY_NOTIONAL_FRAC
    spot_fee: float = config.HL_CARRY_SPOT_FEE
    perp_fee: float = config.HL_CARRY_PERP_FEE
    slippage: float = config.HL_CARRY_SLIPPAGE
    drift: float = config.HL_CARRY_REBALANCE_DRIFT
    min_margin_ratio: float = config.HL_CARRY_MIN_MARGIN_RATIO

    @property
    def cost_rate(self) -> float:
        return self.spot_fee + self.perp_fee + 2 * self.slippage


def _fmt(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def default_state(capital: float) -> Dict:
    return {"capital": float(capital), "margin": float(capital), "spot_qty": {}, "last_px": {},
            "funding_total": 0.0, "fees_total": 0.0, "funding_by_coin": {}, "n_rebalances": 0,
            "started_ms": None, "last_funding_ms": None, "last_step_ms": None, "last_rebalance_ms": None,
            "last_rebalance_reason": None, "last_equity_hour": None, "peak_equity": float(capital),
            "version": "hl-carry-paper-1"}


class HLCarryEngine:
    def __init__(self, data: HLData, store, params: Optional[HLCarryParams] = None):
        self.data = data
        self.store = store
        self.p = params or HLCarryParams()
        self.state = store.load() or default_state(self.p.capital)
        self._lock = threading.Lock()

    # ---- hesaplar -------------------------------------------------------------------
    def notional(self, prices: Dict[str, float]) -> float:
        return sum(abs(q) * prices.get(c, self.state["last_px"].get(c, 0.0)) for c, q in self.state["spot_qty"].items())

    def equity(self, prices: Dict[str, float]) -> float:
        return self.state["margin"] + sum(q * prices.get(c, self.state["last_px"].get(c, 0.0))
                                          for c, q in self.state["spot_qty"].items())

    def margin_ratio(self, prices: Dict[str, float]) -> Optional[float]:
        n = self.notional(prices)
        return self.state["margin"] / n if n > 0 else None

    def _mark(self, prices: Dict[str, float]) -> None:
        """Perp SHORT'un fiyat değişiminden doğan K/Z'yi teminata yansıtır (spot tarafı equity'de qty·fiyat olarak durur)."""
        st = self.state
        for c, q in st["spot_qty"].items():
            p, lp = prices.get(c), st["last_px"].get(c)
            if p and lp:
                st["margin"] += -q * (p - lp)
        for c, p in prices.items():
            st["last_px"][c] = p

    def accrue_funding(self, now_ms: int, prices: Dict[str, float]) -> float:
        st = self.state
        since = st.get("last_funding_ms")
        if since is None or not st["spot_qty"]:
            st["last_funding_ms"] = now_ms
            return 0.0
        got = 0.0
        for c, q in st["spot_qty"].items():
            if not q:
                continue
            px = prices.get(c) or st["last_px"].get(c)
            if not px:
                continue
            for ev in self.data.funding_history(c, since + 1, now_ms):
                amt = q * px * float(ev["rate"])     # perp SHORT (−q) öder: −(−q)·px·oran = +q·px·oran
                got += amt
                st["funding_by_coin"][c] = st["funding_by_coin"].get(c, 0.0) + amt
        st["margin"] += got
        st["funding_total"] += got
        st["last_funding_ms"] = now_ms
        return got

    def _needs_rebalance(self, prices: Dict[str, float]) -> Optional[str]:
        st = self.state
        if not st["spot_qty"]:
            return "ilk_kurulum"
        eq = self.equity(prices)
        tgt = eq * self.p.notional_frac / len(self.p.coins)
        for c in self.p.coins:
            cur = abs(st["spot_qty"].get(c, 0.0)) * prices[c]
            if tgt > 0 and abs(cur - tgt) / tgt > self.p.drift:
                return "sapma"
        mr = self.margin_ratio(prices)
        if mr is not None and mr < self.p.min_margin_ratio:
            return "teminat"
        return None

    def rebalance(self, now_ms: int, prices: Dict[str, float], reason: str) -> Dict:
        st = self.state
        eq = self.equity(prices)
        tgt = eq * self.p.notional_frac / len(self.p.coins)
        turnover = 0.0
        for c in self.p.coins:
            new_q = tgt / prices[c]
            dq = new_q - st["spot_qty"].get(c, 0.0)
            # spot alımı/satımı teminat havuzundan ödenir; perp tarafı aynı miktarda SHORT (nakit hareketi yok)
            st["margin"] -= dq * prices[c]
            st["spot_qty"][c] = new_q
            turnover += abs(dq) * prices[c]
        fee = turnover * self.p.cost_rate
        st["margin"] -= fee
        st["fees_total"] += fee
        st["n_rebalances"] += 1
        st["last_rebalance_ms"] = now_ms
        st["last_rebalance_reason"] = reason
        return {"reason": reason, "turnover": turnover, "fee": fee}

    def step(self) -> Dict:
        with self._lock:
            now = self.data.now_ms()
            prices = self.data.prices(self.p.coins)
            missing = [c for c in self.p.coins if c not in prices]
            if missing:
                raise HLDataError(f"fiyat yok: {', '.join(missing)}")
            st = self.state
            if st["started_ms"] is None:
                st["started_ms"] = now
            self._mark(prices)
            got = self.accrue_funding(now, prices)
            reb = None
            why = self._needs_rebalance(prices)
            if why:
                reb = self.rebalance(now, prices, why)
                if why == "ilk_kurulum":
                    st["last_funding_ms"] = now
            eq = self.equity(prices)
            st["peak_equity"] = max(st.get("peak_equity") or eq, eq)
            st["last_step_ms"] = now
            hour = now // HOUR_MS * HOUR_MS
            if st.get("last_equity_hour") != hour:
                st["last_equity_hour"] = hour
                self.store.record_equity({"ts_ms": hour, "ts": _fmt(hour), "equity": round(eq, 6),
                                          "funding_total": round(st["funding_total"], 6),
                                          "fees_total": round(st["fees_total"], 6),
                                          "notional": round(self.notional(prices), 4),
                                          "margin_ratio": self.margin_ratio(prices)})
            self.store.save(st)
            return {"equity": eq, "funding": got, "rebalance": reb}

    def snapshot(self) -> Dict:
        st = self.state
        px = dict(st["last_px"])
        eq = self.equity(px)
        cap = st["capital"]
        start, last = st.get("started_ms"), st.get("last_step_ms")
        days = (last - start) / (24 * HOUR_MS) if start and last and last > start else 0.0
        pnl = eq - cap
        ann = (pnl / cap) / days * 365 * 100 if days >= 1 and cap else None
        legs = [{"coin": c, "qty": q, "price": px.get(c), "notional": q * px.get(c, 0.0),
                 "funding": st["funding_by_coin"].get(c, 0.0)} for c, q in st["spot_qty"].items()]
        return {"mode": "paper", "venue": "Hyperliquid", "coins": list(self.p.coins), "capital": cap,
                "equity": eq, "pnl": pnl, "pnl_pct": pnl / cap * 100 if cap else 0.0, "annualized_pct": ann,
                "days": days, "funding_total": st["funding_total"], "fees_total": st["fees_total"],
                "notional": self.notional(px), "margin_ratio": self.margin_ratio(px), "legs": legs,
                "n_rebalances": st["n_rebalances"], "last_rebalance_reason": st.get("last_rebalance_reason"),
                "started": _fmt(start) if start else None, "last_step": _fmt(last) if last else None}


# --------------------------------------------------------------------------------------
# Canlı paper motoru ve döngü
# --------------------------------------------------------------------------------------
_ENGINE: Optional[HLCarryEngine] = None
_ENGINE_LOCK = threading.Lock()
_LOOP_STARTED = False


def get_engine() -> HLCarryEngine:
    global _ENGINE
    with _ENGINE_LOCK:
        if _ENGINE is None:
            _ENGINE = HLCarryEngine(LiveHLData(), SQLiteHLStore())
        return _ENGINE


def start_loop(interval_sec: Optional[float] = None):
    """Arka planda paper motoru (tek kez başlar). ENABLE_HL_CARRY=false ise başlamaz."""
    global _LOOP_STARTED
    if _LOOP_STARTED or not config.ENABLE_HL_CARRY:
        return None
    _LOOP_STARTED = True
    every = float(interval_sec or config.HL_CARRY_LOOP_SECONDS)

    def _loop():
        eng = get_engine()
        while True:
            try:
                r = eng.step()
                if r.get("rebalance"):
                    rb = r["rebalance"]
                    print(f"🟣 [HL Carry] Dengeleme ({rb['reason']}): hacim ${rb['turnover']:.2f}, komisyon ${rb['fee']:.4f}")
            except HLDataError as e:
                print(f"⚠️ [HL Carry] Veri alınamadı, adım atlandı: {e}")
            except Exception as e:
                print(f"⚠️ [HL Carry] Hata: {e}")
            time.sleep(every)

    th = threading.Thread(target=_loop, daemon=True, name="HLCarryPaper")
    th.start()
    print(f"🟣 [HL Carry] Hyperliquid fonlama motoru (PAPER) başladı: {', '.join(config.HL_CARRY_COINS)}, "
          f"sermayenin %{config.HL_CARRY_NOTIONAL_FRAC * 100:.0f}'i delta-nötr.")
    return th


def status_text(engine: Optional[HLCarryEngine] = None) -> str:
    """Telegram /hl mesajı."""
    if not config.ENABLE_HL_CARRY and engine is None:
        return "ℹ️ Hyperliquid fonlama motoru kapalı (ENABLE_HL_CARRY=false)."
    s = (engine or get_engine()).snapshot()
    if not s["legs"]:
        return "🟣 *Hyperliquid Fonlama (paper)*\nHenüz kurulum yapılmadı; ilk veri gelince pozisyon açılacak."
    lines = ["🟣 *Hyperliquid Fonlama (paper)*", "━━━━━━━━━━━━━━━━━━━",
             f"💼 Kasa: `${s['equity']:,.2f}` · K/Z *{s['pnl']:+,.2f}$* ({s['pnl_pct']:+.2f}%)",
             f"💰 Toplam fonlama geliri: `{s['funding_total']:+,.2f}$` · komisyon `{s['fees_total']:,.2f}$`"]
    if s["annualized_pct"] is not None:
        lines.append(f"📈 Yıllık hıza çevrilmiş: %{s['annualized_pct']:.1f} ({s['days']:.1f} gün)")
    else:
        lines.append(f"⏳ {s['days'] * 24:.0f} saattir çalışıyor; yıllık hız 1 gün sonra gösterilir.")
    for lg in s["legs"]:
        lines.append(f"• {lg['coin']}: spot LONG / perp SHORT `${lg['notional']:,.0f}` · fonlama {lg['funding']:+.2f}$")
    if s["margin_ratio"] is not None:
        lines.append(f"🛡️ Perp teminat oranı: %{s['margin_ratio'] * 100:.0f}")
    lines.append("ℹ️ Gerçek emir yok; fiyat ve fonlama Hyperliquid'den okunuyor.")
    return "\n".join(lines)
