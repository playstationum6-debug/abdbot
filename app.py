"""
ABD Trade Botu — Adım 1: Canlı veri + grafik
---------------------------------------------
- Yahoo (yfinance, prepost=True): 50 sembolün 1 dakikalık mumları (öncesi / normal / sonrası),
  konsolide hacimle. Seans içinde 60 sn'de bir çekilir.
- Alpaca IEX WebSocket (ücretsiz): ilk 30 sembol için anlık işlem fiyatı. Sadece fiyatı
  (tepe/dip/kapanış) canlı günceller; hacim Yahoo'dan gelir çünkü IEX piyasanın küçük bir kısmı.
- Alpaca takvimi: tatiller ve erken kapanışlar.
- SQLite: çalışma verisi. Yeniden başlarsa Yahoo son 5 günü tekrar doldurur.
- GitHub yedeği (isteğe bağlı): küçük durum dosyası (ileride işlemler/sinyaller) özel bir repoya yazılır,
  açılışta geri okunur. Hugging Face gibi diski kalıcı olmayan yerler için.
- Tarayıcıya WebSocket ile saniyede bir güncelleme.
"""
import asyncio
import base64
import ctypes
import gc
import sys
import hashlib
import hmac
import json
import math
import random
from concurrent.futures import ThreadPoolExecutor
import logging
import os
import secrets
import sqlite3
import time
import re
from collections import deque
from contextlib import asynccontextmanager
from datetime import date, datetime, time as dtime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import websockets

import analiz
import denetci
import dinleyici
import dissinyal
import bot as botmod
import geriye
import formasyon
import haberci
try:
    import grafik                  # Telegram mesajlarına grafik resmi (Pillow)
except Exception:
    grafik = None
try:
    import kart                    # yeni tema resim kartları (Süper Fırsat, hedef, gün sonu, /hisse)
    import gorsel                  # v4 görsel sistemi: seviye merdivenli grafik + sonuç kartı
except Exception:
    kart = None
    gorsel = None
import sektor
import ikon
import ogrenme
import sinyal
import yz as yzmod
import plan as planmod
import tanitim
import otoayar
import tarayici
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, Response

BASE = Path(__file__).resolve().parent


# ----------------------------------------------------------------- ayarlar
def load_env():
    p = BASE / ".env"
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env()

ALPACA_KEY = os.getenv("ALPACA_KEY", "")
ALPACA_SECRET = os.getenv("ALPACA_SECRET", "")
SITE_USER = os.getenv("SITE_USER", "admin")
SITE_PASSWORD = os.getenv("SITE_PASSWORD", "")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")   # yönetici: ayarlar, testler, yapay zekâ sorguları (ziyaretçi salt okur)
TG_LINK = os.getenv("TG_LINK", "")                 # sitedeki "Telegram'a katıl" bağlantısı (ör. https://t.me/kanaladi)
TG_GRUP_LINK = os.getenv("TG_GRUP_LINK", "")       # kanala bağlı sohbet grubu (isteğe bağlı)
MAX_ZIYARETCI = int(os.getenv("MAX_ZIYARETCI", "80"))   # aynı anda en fazla ziyaretçi bağlantısı (bot yavaşlamasın)
GH_TOKEN = os.getenv("GH_TOKEN", "")
GH_REPO = os.getenv("GH_REPO", "")            # ör. kullaniciadi/abdbot-veri
GH_PATH = os.getenv("GH_PATH", "durum/state.json")
SIG_DIR = "sinyaller"
SADECE_PLAN = os.getenv("SADECE_PLAN", "0" if os.getenv("BOT_ENABLED", "0") == "1" else "1") == "1"   # sadece kırılım planı motoru
SIG_GUN = int(os.getenv("SIG_GUN", "2" if SADECE_PLAN else "7"))      # açılışta yüklenen sinyal geçmişi (gün): fazlası 512 MB'ı taşırıyordu
BT_YUKLE = os.getenv("BT_YUKLE", "0") == "1"  # geçmiş test sinyalleri (7,7 MB) belleğe alınsın mı (işlem botu kapalıyken gerek yok)
BOT_DIR = "bot"

# Bot ayarları (Render → Environment'tan değiştirilebilir)
BOT_CFG = {
    "enabled": os.getenv("BOT_ENABLED", "0") == "1",       # 0: işlem yapan bot kapalı (kod duruyor), sinyal/plan devam
    "capital": float(os.getenv("BOT_CAPITAL", "250")),       # botun toplam parası ($); bağlıysa yeni işlem yok
    "notional": float(os.getenv("BOT_NOTIONAL", "250")),     # işlem başı pozisyon büyüklüğü ($)
    "max_open": int(os.getenv("BOT_MAX_OPEN", "15")),        # aynı anda en fazla açık pozisyon
    "risk_usd": float(os.getenv("BOT_RISK", "5")),           # işlem başı en fazla risk ($), stop mesafesine göre adet
    "daily_loss": float(os.getenv("BOT_DAILY_LOSS", "50")),  # günlük zarar limiti ($)
    "min_conf": int(os.getenv("BOT_MIN_CONF", "55")),        # botun alacağı en düşük güven puanı (normal seans)
    "min_conf_ext": int(os.getenv("BOT_MIN_CONF_EXT", "50")),# piyasa öncesi/sonrası için eşik (yarım lot + limit emir)
    "yeni_islem": 1,                                          # 0: yeni işlem açma (açık pozisyonlar yönetilmeye devam eder)
    "sektor_max": 2,                                          # aynı sektörde en fazla açık pozisyon (0 = sınırsız)
    "yarim_kapat": 1,                                         # +yarim_r R'de pozisyonun yarısını sat, stop girişe
    "yarim_r": 1.0,
    "kalan_r": 3.0,                                           # yarım kapattıktan sonra kalan kısmın hedefi (R)
    "tg_min_guven": 70,                                       # Telegram'a gidecek sinyallerde en düşük güven
    "yer_ac": 1,                                              # para doluyken çok güçlü sinyale yer aç
    "yer_min_guven": 85,
    "uzatilmis_islem": int(os.getenv("BOT_UZATILMIS", "1")),  # 1: öncesi/sonrası seansta da işlem (yarım lot, limit emir); 0: sadece gölgede ölçülür
    "kurgu_lot": 1,                                           # öğrenme notuna göre lot: iyi ×1, seçici ×0,5, zayıf girmez
    "atr_iz": 1,                                              # +1R ya da K1 sonrası ATR tabanlı izleyen stop
    "atr_k": 3.0,                                             # izleyen stop mesafesi: 1 dk ATR × bu katsayı
    "rejim": 1,                                               # SPY VWAP altı + VIX yükseliyorsa sadece A+ (85+) sinyal
    "limit_giris": 1,                                         # normal seansta piyasa emri yerine limit emirle giriş
    "limit_tampon": 0.1,                                      # limit fiyatı: planın en fazla %0,1 ötesi (büyük hisse)
    "limit_tampon_kosan": 0.3,                                # koşan küçük hissede en fazla %0,3 ötesi
    "zaman_stop": 1,                                          # zaman stopu açık
    "zaman_dk": 20,                                           # bu sürede +0,5R gelmezse çık
    "kosan_rvol5": 0,                                         # koşan hissede sadece 5 kat üstü hacim (veride desteklenmedi: kapalı)
    "oto_sinama": 1,                                          # oto ayar değişikliği görülmeyen günlerde doğrulansın
    "gecis_n": 100,                                           # gerçek paraya geçiş: en az işlem
    "gecis_dd": 10,                                           # gerçek paraya geçiş: en büyük düşüş % sınırı
    "eko_dur": 1,                                             # yüksek etkili ekonomik veri saatinde yeni işlem yok
    "kapali": [],                                             # kapatılan kurgular: sinyal üretilir (öğrenme sürer), bot girmez
    "zorla": [],                                              # elle açık tutulan kurgular: kurgu kesici bunlara dokunmaz
    "yz_yetki": 1,                                            # yapay zekâ: 0 kapalı · 1 karnesi kanıtlanınca karar verir · 2 hep karar verir
    "kirilim_yetki": 1,                                       # kırılım planı: 0 kapalı · 1 işlem açar, canlıda kötüyse durur · 2 hep
    "kesici": 1,                                              # kurgu kesici: 1 zayıf kurguları kendiliğinden gölgeye alır
    "cikis_kural": 0,                                         # çıkış: 0 otomatik (laboratuvarın en iyisi) · 1 A · 2 B · 3 C · 4 D
    "liste_oncelik": 1,                                       # sabah listesi: 1 plan motoru önce listedeki hisselere bakar
    "min_stop_pct": 0.6,                                      # bot: stop girişe bundan yakınsa girmez (masraf + kayma stopu yer)
    "eksi_atla": 1,                                           # bot: öğrenme modeli işlemi eksi görüyorsa girmez
    "tg_kalite": 1,                                           # Telegram'a sadece iş gören sinyaller (küçük hedef / büyük hisse scalp / eksi kurgu gitmez)
    "tg_min_hedef": 2.0,                                      # Telegram'a gidecek sinyalde hedef en az % kaç uzakta olmalı
    "secici": 1,                                              # Telegram'a ve bota sadece verinin kazandırdığı dilim gider (saat penceresi + koşan hisse)
    "ana_liste": 0,                                           # seçici açıkken büyük hisseler de gitsin mi (0: sitede izleme olarak kalır)
    "pencere_bas": 30,                                        # seçici pencere: açılıştan kaç dk sonra başlar (30 → 10:00 ET · 17:00 TR)
    "pencere_son": 240,                                       # seçici pencere: açılıştan kaç dk sonra biter (240 → 13:30 ET · 20:30 TR)
    "oto_ayar": 1,                                            # 1: bot her seans sonunda pencereyi / kurguları / dilimleri verilere göre kendisi ayarlar
}
RUN_MIN_PRICE = float(os.getenv("RUN_MIN_PRICE", "0"))       # koşan hisselerde en düşük fiyat (0 = sınır yok)
RUN_MIN_PCT = float(os.getenv("RUN_MIN_PCT", "10"))          # en az yükseliş yüzdesi
RUN_MAX = int(os.getenv("RUN_MAX", "25"))                    # aynı anda izlenecek en fazla koşan hisse
BACKUP_SEC = int(os.getenv("BACKUP_SEC", "3600"))

# İlk 30'u IEX ile anlık izlenir (ücretsiz planın sembol sınırı 30).
DEFAULT_SYMBOLS = (
    "SPY,QQQ,IWM,DIA,TQQQ,SQQQ,SOXL,NVDA,TSLA,AAPL,"
    "MSFT,AMZN,META,GOOGL,AMD,AVGO,PLTR,NFLX,INTC,MU,"
    "COIN,MSTR,HOOD,SOFI,BAC,JPM,F,UBER,ORCL,SMCI,"
    "XLF,XLE,TLT,GLD,SLV,ARM,MARA,RIVN,BABA,PYPL,"
    "DIS,WMT,COST,XOM,CVX,PFE,T,KO,BA,CRM"
)
SYMBOLS = [s.strip().upper() for s in os.getenv("SYMBOLS", DEFAULT_SYMBOLS).split(",") if s.strip()]
IEX_MAX = int(os.getenv("IEX_MAX", "30"))
IEX_SYMBOLS = SYMBOLS[:IEX_MAX]

DB_PATH = BASE / os.getenv("DB_PATH", "data/piyasa.db")
POLL_ACTIVE = int(os.getenv("YAHOO_POLL_SEC", "60"))  # seans içindeyken
POLL_IDLE = 900                                       # piyasa kapalıyken
KEEP_DAYS = int(os.getenv("KEEP_DAYS", "20"))         # veritabanında tutulan gün
MEM_SEC = int(os.getenv("MEM_DAYS", "4")) * 86400     # ana liste: bellekte tutulan süre (sinyaller ~4 gün yeter)


def bellek_kesim(sn):
    """Bellekte tutulacak en eski mum zamanı. Takvim günü değil İŞLEM günü sayılır: MEM_DAYS=2 pazartesi sabahı
    cumayı da tutar (yoksa önceki kapanış/dünkü tepe bilinmez ve hiç plan kurulmaz)."""
    cut = time.time() - sn
    try:
        n = max(1, round(sn / 86400) - 1)
        gd = getattr(globals().get("cal"), "days", None) or {}
        bugun = datetime.now(ET).date()
        gunler = sorted(d for d in gd if d < bugun)[-n:]
        if gunler:
            cut = min(cut, datetime.combine(gunler[0], gd[gunler[0]]["sopen"], ET).timestamp())
    except Exception:
        pass
    return int(cut)
YAN_SEC = 86400                                       # koşusu biten / bakılıp geçilen hisseler: 1 gün
BELLEK_SINIR = int(os.getenv("BELLEK_SINIR_MB", "390"))  # Render ücretsiz: 512 MB; bunu geçince önbellek boşaltılır
try:   # Python'un boşalan belleği işletim sistemine geri vermesi + iş parçacığı başına ayrı bellek havuzunu sınırla
    _LIBC = ctypes.CDLL("libc.so.6")
    _LIBC.mallopt(-8, 2)                              # M_ARENA_MAX = 2
except Exception:
    _LIBC = None


def bellek_mb():
    try:
        with open("/proc/self/status") as f:
            for ln in f:
                if ln.startswith("VmRSS:"):
                    return int(ln.split()[1]) // 1024
    except Exception:
        pass
    return 0


def bellek_bosalt():
    gc.collect()
    if _LIBC:
        try:
            _LIBC.malloc_trim(0)
        except Exception:
            pass
STALE_SEC = 180                                       # seans açıkken bu kadar veri yoksa "eski"
BAD_TICK = 0.10                                       # son canlı fiyattan %10+ sapan tek işlem = hatalı tick

ET = ZoneInfo("America/New_York")
TR = ZoneInfo("Europe/Istanbul")
UTC = timezone.utc
SES_CODE = {"pre": 0, "regular": 1, "post": 2, "closed": 3}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("abdbot")
logging.getLogger("yfinance").setLevel(logging.CRITICAL)   # Yahoo'nun "Invalid Crumb" gürültüsü hata kaydını doldurmasın


class _HataKaydi(logging.Handler):
    """Uyarı ve hataları uygulamadaki 'Hata kaydı' kartı için bellekte tutar (son 60)."""

    def __init__(self):
        super().__init__(level=logging.WARNING)
        self.items = []
        self.ver = 0

    def emit(self, record):
        try:
            msg = record.getMessage()
        except Exception:
            msg = str(record.msg)
        self.items.append({"t": int(record.created), "lv": record.levelname, "m": msg[:220]})
        del self.items[:-60]
        self.ver += 1


HATALAR = _HataKaydi()
logging.getLogger().addHandler(HATALAR)


def alpaca_headers():
    return {"APCA-API-KEY-ID": ALPACA_KEY, "APCA-API-SECRET-KEY": ALPACA_SECRET}


class State:
    iex = "başlıyor"
    yahoo_ok = 0.0
    yahoo_err = ""
    yahoo_secs = 0.0
    yahoo_t0 = 0.0          # son başarılı Yahoo çekiminin BAŞLADIĞI an (bu andan önce biten mumlar kapanmıştır)
    xvol_last = 0.0         # öncesi/sonrası hacmi için son başarılı Alpaca IEX mum çekimi
    xvol_err = ""
    sip_last = 0.0          # tüm borsaların hacmi (Alpaca SIP, 15 dk gecikmeli, ücretsiz plan)
    sip_err = ""
    sip_n = 0
    sip_son = 0.0           # SIP'te en son çekilen an (sonrakiler sadece son ~20 dk: bellek sıçramasın)
    started = time.time()


state = State()


# ----------------------------------------------------------------- GitHub yedeği
class Backup:
    """GitHub'a kalıcı kayıt: durum dosyası + günlük sinyal dosyaları (sinyaller/YYYY-MM-DD.json).
    Kod reposundan AYRI bir repo kullanın; yoksa her yedek Render'da yeniden kurulum tetikler."""

    def __init__(self):
        self.data = {"starts": []}
        self.shas = {}
        self.status = "kapalı (GH_TOKEN/GH_REPO yok)" if not (GH_TOKEN and GH_REPO) else "başlıyor"
        self.last_ok = 0.0
        self.dirty = False
        self._hash = {}

    @property
    def enabled(self):
        return bool(GH_TOKEN and GH_REPO)

    def _url(self, path):
        return f"https://api.github.com/repos/{GH_REPO}/contents/{path}"

    def _headers(self, raw=False):
        return {"Authorization": f"Bearer {GH_TOKEN}",
                "Accept": "application/vnd.github.raw+json" if raw else "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28"}

    async def _get(self, c, path):
        r = await c.get(self._url(path), headers=self._headers())
        if r.status_code == 404:
            return None
        r.raise_for_status()
        j = r.json()
        self.shas[path] = j.get("sha")
        content = j.get("content") or ""
        if content.strip():
            raw = base64.b64decode(content)
        else:   # 1 MB üstü dosyalarda içerik ayrı istenir
            rr = await c.get(self._url(path), headers=self._headers(raw=True))
            rr.raise_for_status()
            raw = rr.content
        return json.loads(raw.decode("utf-8") or "null")

    async def _put(self, c, path, obj):
        body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        _h = hashlib.md5(body).hexdigest()
        if self._hash.get(path) == _h:      # içerik aynıysa bant genişliği harcama
            return
        payload = {"message": f"{path} {datetime.now(TR):%Y-%m-%d %H:%M}", "content": base64.b64encode(body).decode()}
        if self.shas.get(path):
            payload["sha"] = self.shas[path]
        r = await c.put(self._url(path), headers=self._headers(), json=payload)
        if r.status_code in (409, 422):   # sha eskimiş ya da eksik: güncelini al, tekrar dene
            g = await c.get(self._url(path), headers=self._headers())
            if g.status_code == 200:
                payload["sha"] = g.json().get("sha")
                r = await c.put(self._url(path), headers=self._headers(), json=payload)
        r.raise_for_status()
        self.shas[path] = r.json()["content"]["sha"]
        self._hash[path] = _h

    async def restore(self):
        if not self.enabled:
            return [], []
        sigs, botdays = [], []
        try:
            async with httpx.AsyncClient(timeout=30) as c:
                d = await self._get(c, GH_PATH)
                if isinstance(d, dict):
                    self.data = d
                self.data.setdefault("starts", [])
                r = await c.get(self._url(SIG_DIR), headers=self._headers())
                if r.status_code == 200:
                    files = sorted(x["path"] for x in r.json() if x.get("type") == "file" and x["path"].endswith(".json"))
                    for p in files[-SIG_GUN:]:
                        part = await self._get(c, p)
                        if isinstance(part, list):
                            sigs.extend(part)
                        del part
                r = await c.get(self._url(BOT_DIR), headers=self._headers())
                if r.status_code == 200:
                    files = sorted(x["path"] for x in r.json() if x.get("type") == "file" and x["path"].endswith(".json"))
                    for p in files[-(120 if os.getenv("BOT_ENABLED", "0") == "1" else 7):]:
                        part = await self._get(c, p)
                        if isinstance(part, dict):
                            botdays.append(part)
            self.status = f"geri yüklendi ({len(sigs)} sinyal, {sum(len(b.get('pos', [])) for b in botdays)} bot işlemi)"
            self.last_ok = time.time()
        except Exception as e:
            self.status = f"okuma hatası: {str(e)[:80]}"
            log.warning("GitHub yedeği okunamadı: %s", e)
        return sigs, botdays

    async def save(self, engine=None, bot=None):
        if not self.enabled:
            return
        days = set(engine.dirty_days) if engine else set()
        bdays = set(bot.dirty_days) if bot else set()
        if not self.dirty and not days and not bdays:
            return
        try:
            async with httpx.AsyncClient(timeout=30) as c:
                if self.dirty:
                    await self._put(c, GH_PATH, self.data)
                    self.dirty = False
                for day in sorted(days):
                    await self._put(c, f"{SIG_DIR}/{day}.json", engine.day_list(day))
                    engine.dirty_days.discard(day)
                for day in sorted(bdays):
                    await self._put(c, f"{BOT_DIR}/{day}.json", bot.day_data(day))
                    bot.dirty_days.discard(day)
            self.last_ok = time.time()
            self.status = "tamam"
        except Exception as e:
            self.status = f"yazma hatası: {str(e)[:80]}"
            log.warning("GitHub yedeği yazılamadı: %s", e)

    def record_start(self):
        s = self.data.setdefault("starts", [])
        s.append(int(state.started))
        del s[:-200]
        self.dirty = True

    def starts_last_7d(self):
        cut = time.time() - 7 * 86400
        return sum(1 for t in self.data.get("starts", []) if t >= cut)


backup = Backup()


# ----------------------------------------------------------------- takvim
class Calendar:
    def __init__(self):
        self.days = {}
        self.source = "kural"
        self.loaded_on = None
        self.last_try = 0.0

    @staticmethod
    def _t(s, default):
        try:
            s = str(s).replace(":", "")
            return dtime(int(s[:2]), int(s[2:4]))
        except Exception:
            return default

    async def refresh(self, force=False):
        today = datetime.now(ET).date()
        if not force and self.loaded_on == today and self.source == "alpaca":
            return
        if not force and self.source != "alpaca" and time.time() - self.last_try < 3600 and self.days:
            return
        self.last_try = time.time()
        days = {}
        if ALPACA_KEY:
            try:
                async with httpx.AsyncClient(timeout=15) as c:
                    r = await c.get(
                        "https://paper-api.alpaca.markets/v2/calendar",
                        params={"start": (today - timedelta(days=14)).isoformat(),
                                "end": (today + timedelta(days=10)).isoformat()},
                        headers=alpaca_headers(),
                    )
                    r.raise_for_status()
                    for d in r.json():
                        days[date.fromisoformat(d["date"])] = {
                            "open": self._t(d.get("open", "09:30"), dtime(9, 30)),
                            "close": self._t(d.get("close", "16:00"), dtime(16, 0)),
                            "sopen": self._t(d.get("session_open", "0400"), dtime(4, 0)),
                            "sclose": self._t(d.get("session_close", "2000"), dtime(20, 0)),
                        }
                if days:
                    self.source = "alpaca"
            except Exception as e:
                log.warning("Alpaca takvimi alınamadı, hafta içi kuralı kullanılacak: %s", e)
        if not days:
            for i in range(-14, 11):
                d = today + timedelta(days=i)
                if d.weekday() < 5:
                    days[d] = {"open": dtime(9, 30), "close": dtime(16, 0),
                               "sopen": dtime(4, 0), "sclose": dtime(20, 0)}
            self.source = "kural"
        self.days = days
        self.loaded_on = today
        bar_info.cache_clear()

    def session(self, ts):
        et = datetime.fromtimestamp(ts, ET)
        d = self.days.get(et.date())
        if not d:
            return "closed"
        t = et.time()
        if d["sopen"] <= t < d["open"]:
            return "pre"
        if d["open"] <= t < d["close"]:
            return "regular"
        if d["close"] <= t < d["sclose"]:
            return "post"
        return "closed"

    def plan(self):
        """Bugünün (bittiyse bir sonraki işlem gününün) seans saatleri, Türkiye saatiyle."""
        now_et = datetime.now(ET)
        for i in range(0, 10):
            d = now_et.date() + timedelta(days=i)
            x = self.days.get(d)
            if not x:
                continue
            if i == 0 and now_et.time() >= x["sclose"]:
                continue

            def tr(t):
                return datetime.combine(d, t, tzinfo=ET).astimezone(TR).strftime("%H:%M")

            return {"d": d.isoformat(), "pre": tr(x["sopen"]), "open": tr(x["open"]),
                    "close": tr(x["close"]), "post": tr(x["sclose"]),
                    "early": x["close"] != dtime(16, 0), "today": i == 0}
        return None


    def next_event(self):
        """Sıradaki seans olayı: (ad, epoch)."""
        now = time.time()
        today = datetime.now(ET).date()
        for i in range(0, 10):
            d = today + timedelta(days=i)
            x = self.days.get(d)
            if not x:
                continue
            for key, ad in (("sopen", "Piyasa öncesi başlıyor"), ("open", "Açılış"), ("close", "Kapanış"),
                            ("sclose", "Piyasa sonrası bitiyor")):
                t = datetime.combine(d, x[key], tzinfo=ET).timestamp()
                if t > now:
                    return {"ad": ad, "t": int(t)}
        return None


cal = Calendar()


@lru_cache(maxsize=60000)
def bar_info(ts: int):
    """(New York tarihi, seans kodu) — her dakika için önbellekli."""
    return datetime.fromtimestamp(ts, ET).date(), SES_CODE[cal.session(ts)]


# ----------------------------------------------------------------- veri deposu
class Store:
    def __init__(self):
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(DB_PATH, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS bars(symbol TEXT NOT NULL, ts INTEGER NOT NULL,"
            " o REAL, h REAL, l REAL, c REAL, v REAL, src TEXT, PRIMARY KEY(symbol, ts))"
        )
        self.db.commit()
        self.bars = {s: {} for s in SYMBOLS}        # sembol -> {ts: [o,h,l,c,v,src]}
        self.live = {}                              # sembol -> {"p": fiyat, "t": zaman}
        self.ver = {s: 0 for s in SYMBOLS}          # küçük değişiklik sayacı
        self.snap_ver = {s: 0 for s in SYMBOLS}     # tam yeniden çizim gerektiren değişiklik
        self.dirty = set()
        self.bad_ticks = 0
        # Öncesi/sonrası seans hacmi: Yahoo bu saatlerde hacmi 0 verir, Alpaca IEX'ten doldurulur.
        self.xvol = {}                              # sembol -> {ts: hacim}

    def load(self):
        since = bellek_kesim(MEM_SEC)
        rows = self.db.execute(
            "SELECT symbol, ts, o, h, l, c, v, src FROM bars WHERE ts >= ?", (since,)
        ).fetchall()
        for sym, ts, o, h, l, c, v, src in rows:
            if sym in self.bars:
                self.bars[sym][ts] = [o, h, l, c, v, src]
        log.info("Veritabanından %d mum yüklendi", len(rows))

    def merge_yahoo(self, sym, new):
        cur = self.bars.setdefault(sym, {})
        self.ver.setdefault(sym, 0)
        self.snap_ver.setdefault(sym, 0)
        now_min = int(time.time() // 60 * 60)
        live = self.live.get(sym)
        changed_min = None
        for ts, (o, h, l, c, v) in new.items():
            old = cur.get(ts)
            if old is not None and ts >= now_min - 60:
                # Oluşmakta olan mum: canlı tick'lerle birleştir
                h = max(h, old[1])
                l = min(l, old[2])
                if live and ts <= live["t"] < ts + 60:
                    c = live["p"]
            xv = self.xvol.get(sym, {}).get(ts)
            if xv is not None:
                v = xv
            row = [o, h, l, c, v, "yahoo"]
            if old is None or old[:5] != row[:5] or old[5] != "yahoo":   # canlı tick mumu Yahoo'yla aynı olsa da "yahoo" olmalı (sinyal motoru sadece onları değerlendirir)
                cur[ts] = row
                self.dirty.add((sym, ts))
                changed_min = ts if changed_min is None else min(changed_min, ts)
        if changed_min is not None:
            if changed_min < now_min - 180:
                self.snap_ver[sym] += 1   # geçmiş mumlar değişti -> tam yeniden çizim
            else:
                self.ver[sym] += 1
            return 1
        return 0

    def set_xvol(self, sym, vols):
        """Öncesi/sonrası seans mumlarına hacim yaz (Alpaca IEX ve Finnhub; aynı dakikada büyük olan kalır)."""
        cur = self.xvol.setdefault(sym, {})
        bars = self.bars.get(sym)
        changed = False
        for ts, v in vols.items():
            v = max(v, cur.get(ts) or 0)                    # IEX ve Finnhub aynı dakikayı sayar: büyüğü
            if cur.get(ts) == v:
                continue
            cur[ts] = v
            b = bars.get(ts) if bars else None
            if b is not None and b[4] != v:
                b[4] = v
                self.dirty.add((sym, ts))
                changed = True
        if changed:
            self.ver[sym] = self.ver.get(sym, 0) + 1
            if min(vols) < time.time() - 180:
                self.snap_ver[sym] = self.snap_ver.get(sym, 0) + 1   # geçmiş mumların hacmi değişti → grafiği yeniden çiz

    def prune_xvol(self):
        cut = int(time.time() - 2 * 86400)
        for d in self.xvol.values():
            for ts in [t for t in d if t < cut]:
                del d[ts]

    def on_trade(self, sym, p, t):
        if sym not in self.bars or p <= 0:
            return
        last = self.live.get(sym)
        if last and t - last["t"] < 300 and abs(p / last["p"] - 1) > BAD_TICK:
            self.bad_ticks += 1
            return
        ts = int(t // 60 * 60)
        b = self.bars[sym].get(ts)
        newer = (not last) or t >= last["t"]
        if b is None:
            self.bars[sym][ts] = [p, p, p, p, 0.0, "iex"]
        else:
            b[1] = max(b[1], p)
            b[2] = min(b[2], p)
            if newer:
                b[3] = p
        if newer:
            self.live[sym] = {"p": p, "t": t}
        self.ver[sym] += 1
        self.dirty.add((sym, ts))

    def flush(self):
        if not self.dirty:
            return
        items = list(self.dirty)
        self.dirty.clear()
        rows = []
        for sym, ts in items:
            b = self.bars.get(sym, {}).get(ts)
            if b:
                rows.append((sym, ts, *b))
        self.db.executemany("INSERT OR REPLACE INTO bars VALUES (?,?,?,?,?,?,?,?)", rows)
        self.db.commit()

    def prune(self, aktif=None, ana_sec=None):
        """Eski mumları bellekten at. aktif dışındaki hisselerde (koşusu bitmiş, bakılıp geçilmiş) 1 gün tutulur."""
        now = time.time()
        cut = bellek_kesim(ana_sec or MEM_SEC)
        cut_yan = int(now - YAN_SEC)
        for sym, bars in self.bars.items():
            c = cut if (aktif is None or sym in aktif) else max(cut, cut_yan)
            for ts in [t for t in bars if t < c]:
                del bars[ts]
        self.db.execute("DELETE FROM bars WHERE ts < ?", (int(time.time() - KEEP_DAYS * 86400),))
        self.db.commit()


store = Store()
engine = sinyal.Engine(store, bar_info, cal, ET)
learner = ogrenme.Learner()
dis = dissinyal.DisSinyal()          # Telegram'dan iletilen kanal sinyalleri (sadece ölçülür)
# Kanal dinleyici: bir Telegram hesabıyla herkese açık kanalları otomatik okur (oturum sadece Render Environment'ta)
dinle = dinleyici.Dinleyici(os.getenv("TG_API_ID", ""), os.getenv("TG_API_HASH", ""), os.getenv("TG_SESSION", ""))
engine.learner = learner


SPREAD_LIKIT_DV = 3_000_000      # bugün bu kadar $ işlem gören hisse likittir: IEX'in geniş kotası gerçek farkı göstermez


def gun_dv(sym):
    """Bugün (ABD günü) işlem gören toplam dolar hacmi — 1 dk mumlardan."""
    bars = store.bars.get(sym) or {}
    if not bars:
        return 0.0
    gun = datetime.now(ET).date()
    tot = 0.0
    for t in sorted(bars)[-1000:]:
        if bar_info(t)[0] == gun:
            b = bars[t]
            tot += (b[3] or 0) * (b[4] or 0)
    return tot


def spread_guvenilir(sym, ses):
    """Karar Denetçisi'ne verilecek spread. Ücretsiz IEX kotası ulusal en iyi fiyat (NBBO) değil: küçük hisselerde IEX'in
    defteri ince olduğu için fark %10–15 görünür, gerçekte birkaç sent olabilir (WFF 9 Eki: 95 mn adet işlem varken %13
    göründü, +%42'lik işlem bu yüzden kaçtı). Ana listedeki hisselerde ve bugün 3 mn $'dan fazla işlem görenlerde
    spread kullanılmaz; diğerlerinde IEX kotası yine temkinli bir uyarı olarak kalır."""
    if sym in SYMBOLS:
        return None
    sp = scanner.spread_of(sym, ses=ses)
    if sp is None:
        return None
    try:
        if gun_dv(sym) >= SPREAD_LIKIT_DV:
            return None
    except Exception:
        pass
    return sp


def den_ctx(sig):
    """Karar Denetçisi için bağlam: model tahmini, spread, günlük zarar hakkı, piyasa havası."""
    try:
        model = learner.predict(sig["setup"], sig.get("ses"), sig.get("f")) if learner.ready() else (None, None)
    except Exception:
        model = (None, None)
    try:
        kalan = max(0.0, BOT_CFG["daily_loss"] + min(0.0, bot.today_pnl()))
    except Exception:
        kalan = None
    return {"model": model, "secici": ogrenme.SECICI, "spread": spread_guvenilir(sig["sym"], sig.get("ses")),
            # ana listedeki büyük hisselerde IEX kotası ulusal en iyi fiyat değil (JPM %5, ARM %15 görünüyordu): kullanma
            "yz_ara": YZM.arastirma(sig["sym"]),
            "kalan": kalan, "risk_usd": BOT_CFG.get("risk_usd"), "hava": HAVA.get("etiket")}


def den_hesapla(sig):
    try:
        sig.setdefault("f", {})["yz_ara"] = YZM.ara_kova(YZM.arastirma(sig["sym"]))
    except Exception:
        pass
    den = denetci.degerlendir(sig, den_ctx(sig))
    try:
        if den.get("sinif") and not sig.get("dis") and PUSH_PREF.get("tg_super", 1) >= 0:
            gun = datetime.fromtimestamp(sig["t"], ET).date()
            bugun = [x for x in list(engine.signals)[-600:] if x.get("super")
                     and datetime.fromtimestamp(x["t"], ET).date() == gun]
            if len(bugun) < denetci.SUPER_GUN and not any(x["sym"] == sig["sym"] for x in bugun):
                den["super"] = 1
                sig["super"] = 1
    except Exception as e:
        log.debug("Süper fırsat kontrolü: %s", e)
    return den


def super_ozet():
    """Canlıda gönderilen süper fırsatların karnesi + sınıfın geçmiş sonucu + eşik."""
    canli = [x for x in engine.signals if x.get("super")]
    done = [x for x in canli if x.get("r") is not None and x.get("st") in ("hedef", "stop", "süre")]
    n = len(done)
    k = ((DEN.get("karne") or {}).get("kararlar") or {}).get("SUPER") or {}
    bugun = datetime.now(ET).date()
    son = sorted(canli, key=lambda x: -x["t"])[:12]
    return {"n": n, "w": sum(1 for x in done if x["r"] > 0), "avg": round(sum(x["r"] for x in done) / n, 3) if n else None,
            "avg_p": _ort([sig_yuzde(x) for x in done]),
            "wr": round(100 * sum(1 for x in done if x["r"] > 0) / n) if n else None,
            "sinif": k, "esik": denetci.SUPER["pct"], "gunluk": denetci.SUPER_GUN,
            "bugun": sum(1 for x in canli if datetime.fromtimestamp(x["t"], ET).date() == bugun),
            "son": [{"id": x["id"], "sym": x["sym"], "t": x["t"], "st": x["st"], "r": x.get("r"), "pct": x.get("pct"), "e": x["e"],
                     "s": x["s"], "h": x["h"], "setup": x["setup"]} for x in son]}


def super_esik_ayarla():
    """Canlı süper karnesi kötüyse eşiği sıkılaştır (en iyi %1), düzelirse %3'e dön."""
    o = super_ozet()
    if o["n"] >= 15 and o["avg"] is not None:
        denetci.SUPER["pct"] = 0.99 if o["avg"] < 0 else 0.97


engine.denetle = den_hesapla
DEN = {"karne": None, "t": 0, "durum": "hesaplanmadı"}


def _den_ctx_gecmis(s):
    """Geçmiş sinyaller için (kaydedilmiş karar yoksa): model var; o anki spread / günlük hak bilgisi yok."""
    try:
        return {"model": learner.predict(s["setup"], s.get("ses"), s.get("f")) if learner.ready() else (None, None),
                "secici": ogrenme.SECICI}
    except Exception:
        return {}


async def denetci_loop():
    """Modül karnesi: 15 dakikada bir (canlı + geçmiş test sinyalleri), ana döngüyü kilitlemeden."""
    await asyncio.sleep(90)
    while True:
        try:
            sigs = list(engine.signals) + BT["sigs"]
            DEN["karne"] = await asyncio.to_thread(denetci.karne, sigs, _den_ctx_gecmis)
            DEN["t"] = int(time.time())
            DEN["durum"] = f"{DEN['karne']['n']} sonuç"
            super_esik_ayarla()
        except Exception as e:
            DEN["durum"] = f"hata: {str(e)[:60]}"
            log.warning("Denetçi karnesi hatası: %s", e)
        await asyncio.sleep(900)


async def spread_loop():
    """Spread (alış-satış farkı): seans açıkken dakikada bir ana liste + koşan hisseler (Alpaca IEX anlık özet)."""
    await asyncio.sleep(30)
    while True:
        try:
            if ALPACA_KEY and ALPACA_SECRET and cal.session(time.time()) != "closed":
                async with httpx.AsyncClient(timeout=15) as c:
                    await scanner.snapshots(c, list(SYMBOLS) + list(scanner.runners))
        except Exception as e:
            log.debug("Spread okunamadı: %s", e)
        await asyncio.sleep(60)
scanner = tarayici.Scanner(ALPACA_KEY, ALPACA_SECRET, SYMBOLS, min_price=RUN_MIN_PRICE, min_pct=RUN_MIN_PCT,
                           max_runners=RUN_MAX, log=log,
                           ai_key=os.getenv("GEMINI_API_KEY", "") if os.getenv("GEMINI_AKTIF", "0") == "1" else "", ai_model=os.getenv("GEMINI_MODEL", "gemini-2.5-flash"))
scanner.sec_ua = os.getenv("SEC_UA", "abdbot paper-trading bot")
HB = haberci.Haberci(os.getenv("SEC_UA", ""))
scanner.keep = lambda sym: any(p["sym"] == sym for p in bot.open_positions())
bot = botmod.Bot(engine, learner, store, cal, ET, ALPACA_KEY, ALPACA_SECRET, log, BOT_CFG)
YZM = yzmod.YZ(scanner, log)          # Gemini + Google arama (anahtar: Render Environment → GEMINI_API_KEY)
PLAN = planmod.Planci(ayar={"tf": os.getenv("PLAN_TF", "uyarlanir")})               # kanallar gibi: seviyeyi önceden çizer, "X kırılırsa giriş"
PLAN.kote_fn = lambda s: KOTE.get(s)
engine.plan = PLAN
class _Hepsi:
    """Her hisse 'sadece plan' modunda: diğer kurgular (koşu, VWAP …) çalışmaz — işlem botu kapalıyken bellek/CPU tasarrufu."""
    def __contains__(self, x):
        return True

    def __iter__(self):
        return iter(())

    def discard(self, x):
        pass


engine.sadece_plan = _Hepsi() if SADECE_PLAN else set()
PLAN.uygun = lambda s_: s_ not in SYMBOLS        # büyük hisselerde sadece kanalın verdiği seviye
PLAN.esnek = lambda s_: bool(_haber(s_)) or katalizor(s_)["puan"] >= 8
PLAN.hedef_fn = lambda s_, g_, t_: akilli_hedef(s_, g_, t_)
IZLE = {}                             # kırılım planı için izlenen (henüz koşan listesinde olmayan) hisseler


def runner_pct(sym):
    """Koşan hissenin BUGÜNKÜ önceki kapanışa göre değişimi (bugünün verisi yoksa None)."""
    sm = summary(sym)
    if not sm or sm.get("ch") is None:
        return None
    if sm["day"] != datetime.now(ET).date().isoformat():
        return None
    return sm["ch"]


def all_syms():
    return SYMBOLS + [s for s in scanner.runners if s not in SYMBOLS] + \
        [s for s in IZLE if s not in SYMBOLS and s not in scanner.runners]


def aktif_semboller():
    """Bellekte uzun tutulacak hisseler: ana liste, koşanlar, açık pozisyonlar, yeni bakılanlar, açık kanal sinyalleri."""
    a = set(SYMBOLS) | set(scanner.runners) | set(IZLE)
    now = time.time()
    a |= {s_ for s_, t_ in VIEWED.items() if now - t_ < 3600}
    try:
        a |= {p["sym"] for p in bot.open_positions()}
    except Exception:
        pass
    a |= {x["sym"] for x in dis.acik()}
    return a


def bellek_acil():
    """Bellek sınırı aşılıyor: önbellekleri boşalt, mumları kısalt (çökmektense biraz yavaşlamak iyidir)."""
    once = bellek_mb()
    for c_ in (_static_cache, _lv_cache, _daily_cache, _kar_cache, _m15_cache):
        c_.clear()
    try:
        tg.tr_cache.clear()
    except Exception:
        pass
    store.prune(aktif_semboller(), ana_sec=min(MEM_SEC, 3 * 86400))
    store.prune_xvol()
    bellek_bosalt()
    BELLEK["acil"] += 1
    log.warning("Bellek %d MB → %d MB (önbellek boşaltıldı)", once, bellek_mb())


BELLEK = {"mb": 0, "max": 0, "acil": 0}


def ensure_sym(sym):
    store.bars.setdefault(sym, {})
    store.ver.setdefault(sym, 0)
    store.snap_ver.setdefault(sym, 0)


# ----------------------------------------------------------------- özetler
_static_cache = {}


def _mx(a, b):
    return b if a is None else max(a, b)


def _mn(a, b):
    return b if a is None else min(a, b)


def compute_static(sym):
    bars = store.bars.get(sym) or {}
    if not bars:
        return None
    tss = sorted(bars)
    last_ts = tss[-1]
    ref_day = bar_info(last_ts)[0]
    pc = dh = dl = ph = pl = None
    for ts in reversed(tss):
        d, sc = bar_info(ts)
        b = bars[ts]
        if d == ref_day:
            if sc == 1:
                dh, dl = _mx(dh, b[1]), _mn(dl, b[2])
            elif sc == 0:
                ph, pl = _mx(ph, b[1]), _mn(pl, b[2])
        elif d < ref_day and sc == 1:
            pc = b[3]   # önceki işlem gününün son normal seans mumu
            break
    # küçük grafik (sparkline): o günün kapanışlarından en fazla 32 nokta
    gun = [bars[t][3] for t in tss[-1200:] if bar_info(t)[0] == ref_day]
    adim = max(1, len(gun) // 32)
    sp = [round(x, 4) for x in gun[::adim][-32:]]
    if gun and (not sp or sp[-1] != round(gun[-1], 4)):
        sp.append(round(gun[-1], 4))
    return {"last_ts": last_ts, "ref_day": ref_day, "pc": pc, "dh": dh, "dl": dl,
            "ph": ph, "pl": pl, "last_close": bars[last_ts][3], "sp": sp}


def summary(sym):
    key = (store.ver.get(sym, 0), store.snap_ver.get(sym, 0))
    c = _static_cache.get(sym)
    if not c or c[0] != key:
        c = (key, compute_static(sym))
        _static_cache[sym] = c
    st = c[1]
    if not st:
        return None
    now = time.time()
    price = st["last_close"]
    last_t = min(st["last_ts"] + 60, now)
    live = store.live.get(sym)
    if live and live["t"] >= st["last_ts"]:
        price = live["p"]
        last_t = max(last_t, live["t"])
    src = "iex" if live and now - live["t"] < 120 else "yahoo"
    ses_now = cal.session(now)
    pc = st["pc"]
    r4 = lambda x: None if x is None else round(x, 4)
    return {
        "p": r4(price),
        "ch": round((price / pc - 1) * 100, 2) if pc else None,
        "pc": r4(pc), "dh": r4(st["dh"]), "dl": r4(st["dl"]),
        "ph": r4(st["ph"]), "pl": r4(st["pl"]),
        "day": st["ref_day"].isoformat(),
        "t": int(last_t),
        "src": src,
        "sp": st.get("sp") or [],
        # Seans açıkken uzun süredir veri yoksa
        "st": ses_now != "closed" and now - last_t > STALE_SEC,
        # Seans açık ama elimizdeki en son veri bugüne ait değil (eski günü bugün sanma hatası)
        "wd": ses_now != "closed" and st["ref_day"] != datetime.now(ET).date(),
    }


def list_row(sym):
    s = summary(sym)
    if not s:
        return None
    out = {k: s[k] for k in ("p", "ch", "t", "src", "st", "wd", "sp")}
    o = akis_ozet(sym)
    if o:
        out["ab"] = o["pct"]
    sp_ = spread_yuzde(sym)
    if sp_ is not None:
        out["spr"] = sp_
    return out



def bar_out(ts, b):
    return [ts, round(b[0], 4), round(b[1], 4), round(b[2], 4), round(b[3], 4),
            int(b[4] or 0), bar_info(ts)[1]]


def snapshot_bars(sym):
    bars = store.bars.get(sym) or {}
    tss = sorted(bars)
    keep = set(sorted({bar_info(ts)[0] for ts in tss})[-2:])   # son 2 işlem günü
    return [bar_out(ts, bars[ts]) for ts in tss if bar_info(ts)[0] in keep]


_lv_cache = {}


def _fractals(seq, n=2):
    """5 dk mumlarda yerel tepe/dip (her iki yanda n mum)."""
    hi, lo = [], []
    for i in range(n, len(seq) - n):
        h, l = seq[i][1], seq[i][2]
        if all(h >= seq[j][1] for j in range(i - n, i + n + 1)):
            hi.append(h)
        if all(l <= seq[j][2] for j in range(i - n, i + n + 1)):
            lo.append(l)
    return hi, lo


def _clusters(prices, tol):
    out = []
    for p in sorted(prices):
        if out and p - out[-1]["hi"] <= tol:
            g = out[-1]
            g["ps"].append(p)
            g["hi"] = p
        else:
            out.append({"ps": [p], "hi": p})
    return [(sum(g["ps"]) / len(g["ps"]), len(g["ps"])) for g in out]


def levels(sym):
    """Grafik için destek/direnç: kilit seviyeler + son 2 günün tepe/diplerinden bölgeler."""
    key = (store.ver.get(sym, 0) // 5, store.snap_ver.get(sym, 0))
    c_ = _lv_cache.get(sym)
    if c_ and c_[0] == key:
        return c_[1]
    bars = store.bars.get(sym) or {}
    out = {"lv": [], "sup": None, "res": None}
    if len(bars) < 30:
        return out
    tss = sorted(bars)
    days = sorted({bar_info(t)[0] for t in tss})
    ref = days[-1]
    prevd = days[-2] if len(days) > 1 else None
    today = [t for t in tss if bar_info(t)[0] == ref]
    reg = [t for t in today if bar_info(t)[1] == 1]
    pre = [t for t in today if bar_info(t)[1] == 0]
    prev_reg = [t for t in tss if bar_info(t)[0] == prevd and bar_info(t)[1] == 1] if prevd else []
    last = bars[tss[-1]][3]
    lv = []

    def add(p, k, t):
        if p:
            lv.append({"p": round(p, 4), "k": k, "t": t})
    if prev_reg:
        add(max(bars[t][1] for t in prev_reg), "pd", "Önc. gün tepe")
        add(min(bars[t][2] for t in prev_reg), "pd", "Önc. gün dip")
    if pre:
        add(max(bars[t][1] for t in pre), "pm", "Öncesi tepe")
        add(min(bars[t][2] for t in pre), "pm", "Öncesi dip")
    if reg:
        b = engine.bounds(ref)
        orb = [t for t in reg if b and t < b["open"] + 15 * 60]
        if len(orb) >= 10 and len(reg) > len(orb):
            add(max(bars[t][1] for t in orb), "or", "Açılış aralığı tepe")
            add(min(bars[t][2] for t in orb), "or", "Açılış aralığı dip")
        if len(reg) > 30:
            add(max(bars[t][1] for t in reg), "hod", "Gün tepe")
            add(min(bars[t][2] for t in reg), "hod", "Gün dip")
    # 5 dk mumlar (son 2 gün, öncesi + normal seans)
    keep = set(days[-2:])
    agg, cur_b = [], None
    for t in tss:
        d_, sc = bar_info(t)
        if d_ not in keep or sc == 3:
            continue
        o, h, l, c, v = bars[t][:5]
        bt = t // 300 * 300
        if cur_b and cur_b[0] == bt:
            cur_b[1] = max(cur_b[1], h)
            cur_b[2] = min(cur_b[2], l)
            cur_b[3] = c
        else:
            if cur_b:
                agg.append(cur_b)
            cur_b = [bt, h, l, c]
    if cur_b:
        agg.append(cur_b)
    if len(agg) > 10:
        rng = sorted(a[1] - a[2] for a in agg[-60:])
        atr5 = rng[len(rng) // 2] or last * 0.002
        tol = max(last * 0.0015, atr5 * 0.5)
        hi, lo = _fractals(agg)
        zones = _clusters(hi + lo, tol)
        # Kilit seviyeyle çakışan bölge: ayrı çizgi yerine o seviyeyi "güçlü" işaretle
        free = []
        for p, n in zones:
            if n < 2:
                continue
            near = [x for x in lv if abs(p - x["p"]) <= tol * 0.6]
            if near:
                for x in near:
                    x["n"] = max(x.get("n", 1), n)
            else:
                free.append((p, n))
        for x in lv:
            if x.get("n", 1) >= 2:
                x["t"] += f" · güçlü ×{x['n']}"
        zones = free
        above = sorted([z for z in zones if z[0] > last], key=lambda z: z[0])[:3]
        below = sorted([z for z in zones if z[0] < last], key=lambda z: -z[0])[:3]
        for p, n in above:
            lv.append({"p": round(p, 4), "k": "res", "t": f"Direnç ×{n}"})
        for p, n in below:
            lv.append({"p": round(p, 4), "k": "sup", "t": f"Destek ×{n}"})
    ab = [x for x in lv if x["p"] > last * 1.0005]
    be = [x for x in lv if x["p"] < last * 0.9995]
    # Grafik okuma (5 dk mumlar, son ~3 gün): ana destek/direnç, formasyonlar, alıcı bölgeleri
    try:
        rows = [(t, *bars[t][:5]) for t in tss[-1100:] if bar_info(t)[1] != 3]
        fx = formasyon.analyze(formasyon.to5m(rows)[-260:])
    except Exception as e:
        log.debug("Grafik analizi hatası %s: %s", sym, e)
        fx = {"lv": [], "pat": [], "zones": [], "atr": 0}
    out = {"lv": lv,
           "res": min(ab, key=lambda x: x["p"]) if ab else None,
           "sup": max(be, key=lambda x: x["p"]) if be else None,
           "fx": fx}
    _lv_cache[sym] = (key, out)
    return out


def status_payload():
    now = time.time()
    return {
        "now": now,
        "ses": cal.session(now),
        "iex": state.iex,
        "iexN": len(IEX_SYMBOLS),
        "yAge": int(now - state.yahoo_ok) if state.yahoo_ok else None,
        "ySec": round(state.yahoo_secs, 1),
        "yErr": state.yahoo_err,
        "cal": cal.source,
        "plan": cal.plan(),
        "nx": cal.next_event(),
        "bad": store.bad_ticks,
        "up": int(now - state.started),
        "bk": backup.status,
        "bil": EARN_ST[0],
        "eko": EKO["st"],
        "bkAge": int(now - backup.last_ok) if backup.last_ok else None,
        "rs7": backup.starts_last_7d() if backup.enabled else None,
        "bot": bot.status,
        "scan": scanner.status,
        "ai": scanner.ai_status,
        "tg": {"ok": tg.ok, "st": tg.status, "grafik": GRAFIK_ST[0], "komut": tg.cmd_st, "alarm": len(tg.alarms)},
        "hava": {k: HAVA.get(k) for k in ("etiket", "puan", "neden", "vix", "genislik")},
        "push": {"ok": push.ok, "n": len(push.subs), "st": push.status, "pref": PUSH_PREF},
        "sec": scanner.sec_status,
        "tv": scanner.tv_status,
        "dis": dis.status,
        "dinle": dinle.status,
        "gecikme": f"şu an {LAG['son']:.1f} sn · son 1 saatte en çok {LAG['max']:.1f} sn",
        "bellek": f"{BELLEK['mb']} MB (en çok {BELLEK['max']}, sınır 512)"
                  + (f" · {BELLEK['acil']} kez boşaltıldı" if BELLEK["acil"] else ""),
        "nRun": len(scanner.runners),
        "sigN": len(engine.signals),
        "sigOpen": engine.open_count(),
        "mkt": engine.mkt.get("dir"),
    }


# ----------------------------------------------------------------- Yahoo
_YH = {"c": None, "hata": 0, "yedek": 0, "son": "", "tur": ""}
_YH_TL = __import__("threading").local()
_YH_UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15",
          "Accept": "application/json"}


def _yh_client():
    """Chrome gibi görünen bağlantı (curl_cffi, yfinance ile zaten kurulu): Yahoo düz istemciyi sık reddediyor.
    Oturum iş parçacığı başına ayrı; curl_cffi yoksa eski httpx istemcisi."""
    c = getattr(_YH_TL, "c", None)
    if c is None:
        try:
            from curl_cffi import requests as _cr
            c = _cr.Session(impersonate="chrome", timeout=20)
            _YH["tur"] = "chrome"
        except Exception:
            if _YH["c"] is None:
                _YH["c"] = httpx.Client(timeout=20, headers=_YH_UA, http2=False)
            c = _YH["c"]
            _YH["tur"] = "httpx"
        _YH_TL.c = c
    return c


def yahoo_mum(sym, rng, interval, prepost=True):
    """Yahoo grafik verisi doğrudan JSON olarak: [(ts, o, h, l, c, v)]. pandas/yfinance yüklemez (bellek ~60 MB az)."""
    son = None
    for host in ("query1", "query2"):
        try:
            r = _yh_client().get(f"https://{host}.finance.yahoo.com/v8/finance/chart/{sym}",
                                 params={"range": rng, "interval": interval, "includePrePost": "true" if prepost else "false"})
            if r.status_code != 200:
                son = RuntimeError(f"Yahoo {r.status_code}")
                _YH["son"] = f"{r.status_code}"
                continue
            res = ((r.json().get("chart") or {}).get("result") or [None])[0]
            if not res:
                return []
            ts = res.get("timestamp") or []
            q = ((res.get("indicators") or {}).get("quote") or [{}])[0]
            O, H, L, C, V = (q.get(k) or [] for k in ("open", "high", "low", "close", "volume"))
            out = []
            for i, t in enumerate(ts):
                c = C[i] if i < len(C) else None
                if c is None:
                    continue
                o = O[i] if i < len(O) and O[i] is not None else c
                h = H[i] if i < len(H) and H[i] is not None else max(o, c)
                l = L[i] if i < len(L) and L[i] is not None else min(o, c)
                v = V[i] if i < len(V) and V[i] is not None else 0
                out.append((int(t), float(o), float(h), float(l), float(c), float(v)))
            return out
        except Exception as e:
            son = e
            _YH["son"] = type(e).__name__ + " " + str(e)[:40]
    _YH["hata"] += 1
    raise son or RuntimeError("Yahoo yanıt vermedi")


def yahoo_son(sym):
    """Yahoo'dan (gerçek zamanlı) son fiyat ve önceki kapanış: (fiyat, önceki kapanış, zaman). Hafif tek istek."""
    r = _yh_client().get(f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}",
                         params={"range": "1d", "interval": "1m", "includePrePost": "true"})
    if r.status_code != 200:
        return None
    res = ((r.json().get("chart") or {}).get("result") or [None])[0] or {}
    m = res.get("meta") or {}
    ts = res.get("timestamp") or []
    C = ((res.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
    for i in range(len(ts) - 1, -1, -1):
        if i < len(C) and C[i]:
            pc = m.get("chartPreviousClose") or m.get("previousClose")
            return (float(C[i]), float(pc) if pc else None, int(ts[i]))
    return None


HIZLI = {"t": 0, "n": 0, "eklenen": []}


async def hizli_kesif_loop():
    """TradingView'in ücretsiz verisi NYSE/AMEX hisselerinde 15 dk gecikmeli: SRTM gibi ani sıçramalar geç görülüyordu.
    Öncesi/sonrası seansta her dakika TradingView adaylarının (yükselenler + %3+ adaylar) gerçek fiyatına Yahoo'dan bakılır;
    %10'u geçen hemen koşan listesine eklenir."""
    await asyncio.sleep(90)
    while True:
        await asyncio.sleep(60)
        try:
            if cal.session(time.time()) not in ("pre", "post"):
                continue
            aday = [g.get("symbol") for g in (scanner.gainers or [])] + list(scanner.aday)
            aday = [x for x in dict.fromkeys(aday) if x and x not in scanner.runners and x not in SYMBOLS][:40]
            if not aday:
                continue

            def _bak(s_):
                try:
                    return s_, yahoo_son(s_)
                except Exception:
                    return s_, None
            with ThreadPoolExecutor(max_workers=4) as ex:
                son = list(ex.map(_bak, aday))
            HIZLI.update(t=time.time(), n=len(aday))
            async with httpx.AsyncClient(timeout=20) as c:
                for s_, v in son:
                    if not v or not v[1] or time.time() - v[2] > 600:
                        continue
                    pct = (v[0] / v[1] - 1) * 100
                    if pct >= scanner.min_pct and v[0] >= planmod.MIN_FIYAT:
                        if await scanner._add(c, s_, round(pct, 2), v[0], "hızlı keşif"):
                            HIZLI["eklenen"] = (HIZLI["eklenen"] + [s_])[-10:]
                            log.info("Hızlı keşif: %s %+.1f%% eklendi", s_, pct)
        except Exception as e:
            log.debug("Hızlı keşif hatası: %s", e)


_daily_cache = {}   # sembol -> (zaman, mumlar)


def daily_fetch(sym):
    """Günlük grafik için 1 yıllık günlük mumlar (Yahoo)."""
    try:
        return [[datetime.fromtimestamp(t, ET).strftime("%Y-%m-%d"), round(o, 4), round(h, 4), round(l, 4), round(c, 4), int(v)]
                for t, o, h, l, c, v in yahoo_mum(sym, "1y", "1d", False)]
    except Exception:
        _YH["yedek"] += 1
    import pandas as pd, yfinance as yf
    df = yf.download(sym, period="1y", interval="1d", auto_adjust=False, progress=False, threads=False)
    if df is None or df.empty:
        return []
    if isinstance(df.columns, pd.MultiIndex):
        lv0 = df.columns.get_level_values(0)
        if sym in lv0:
            df = df[sym]
        else:
            df = df.xs(sym, axis=1, level=1) if sym in df.columns.get_level_values(1) else df.droplevel(1, axis=1)
    out = []
    for idx, r in df.iterrows():
        try:
            o, h, l, c = float(r["Open"]), float(r["High"]), float(r["Low"]), float(r["Close"])
            v = float(r["Volume"]) if r["Volume"] == r["Volume"] else 0.0
        except Exception:
            continue
        if c != c or o != o:
            continue
        out.append([idx.strftime("%Y-%m-%d"), round(o, 4), round(h, 4), round(l, 4), round(c, 4), int(v)])
    return out


async def get_daily(sym):
    hit = _daily_cache.get(sym)
    if hit and time.time() - hit[0] < 1800:
        return hit[1]
    try:
        bars = await asyncio.to_thread(daily_fetch, sym)
    except Exception as e:
        log.warning("Günlük veri hatası %s: %s", sym, e)
        bars = hit[1] if hit else []
    if bars:
        _daily_cache[sym] = (time.time(), bars)
        if len(_daily_cache) > 160:
            _daily_cache.pop(min(_daily_cache, key=lambda k: _daily_cache[k][0]), None)
    return bars


YAHOO_PARCA = int(os.getenv("YAHOO_PARCA", "10"))   # tek seferde indirilen hisse (bellek tepesini düşürür)


def yahoo_fetch(symbols, period):
    """Yahoo 1 dk mumları. Çok hisse tek DataFrame'e inince bellek fırlıyordu: 10'arlı parçalarla indirilir."""
    symbols = list(symbols)
    if len(symbols) <= YAHOO_PARCA:
        return _yahoo_fetch1(symbols, period)
    out, hata = {}, None
    for i in range(0, len(symbols), YAHOO_PARCA):
        try:
            out.update(_yahoo_fetch1(symbols[i:i + YAHOO_PARCA], period))
        except Exception as e:
            hata = e
        bellek_bosalt()
    if not out and hata:
        raise hata
    return out


def _yahoo_fetch1(symbols, period):
    """Önce hafif JSON istemcisi (hisse başına bir istek); hepsi başarısızsa yfinance yedeği."""
    out, hata = {}, 0

    def _bir(s_):
        try:
            return s_, yahoo_mum(s_, period, "1m", True)
        except Exception:
            return s_, None
    with ThreadPoolExecutor(max_workers=min(4, len(symbols))) as ex:      # eskisi gibi 4 paralel istek
        for s_, B in ex.map(_bir, symbols):
            if B is None:
                hata += 1
            elif B:
                out[s_] = {t: (o, h, l, c, v) for t, o, h, l, c, v in B}
    if out or hata < len(symbols):
        return out
    _YH["yedek"] += 1
    import pandas as pd, yfinance as yf
    df = yf.download(
        tickers=" ".join(symbols), period=period, interval="1m", prepost=True,
        group_by="ticker", auto_adjust=False, threads=min(4, len(symbols)), progress=False,
    )
    if df is None or df.empty:
        raise RuntimeError("Yahoo boş veri döndürdü")
    idx = df.index
    if idx.tz is None:
        idx = idx.tz_localize("UTC")
    epoch = pd.Timestamp("1970-01-01", tz="UTC")
    tsarr = [int(x) for x in ((idx.tz_convert("UTC") - epoch) // pd.Timedelta("1s"))]
    multi = isinstance(df.columns, pd.MultiIndex)
    out = {}
    for s in symbols:
        try:
            if not multi:
                sub = df
            elif s in df.columns.get_level_values(0):
                sub = df[s]
            elif s in df.columns.get_level_values(1):
                sub = df.xs(s, axis=1, level=1)
            else:
                continue
            o, h, l, c, v = (sub[k].to_numpy() for k in ("Open", "High", "Low", "Close", "Volume"))
        except Exception:
            continue
        d = {}
        for i, ts in enumerate(tsarr):
            ci = c[i]
            if ci != ci:   # NaN
                continue
            oi, hi, li = o[i], h[i], l[i]
            oi = ci if oi != oi else oi
            hi = max(oi, ci) if hi != hi else hi
            li = min(oi, ci) if li != li else li
            vi = v[i]
            d[ts] = (float(oi), float(hi), float(li), float(ci), 0.0 if vi != vi else float(vi))
        if d:
            out[s] = d
    del df
    return out


def ses_start(now):
    """Şu anki seansın başladığı dakika (en fazla 8 saat geriye bakar)."""
    ses = cal.session(now)
    t = int(now // 60 * 60)
    while cal.session(t - 60) == ses and now - t < 8 * 3600:
        t -= 60
    return t


async def iex_ext_volume(symbols):
    """Öncesi/sonrası seansta 1 dk hacimleri Alpaca IEX'ten çek ve mumlara yaz.
    Not: IEX tüm piyasa hacminin küçük bir kısmıdır; sinyal eşikleri buna göre ölçeklenir (sinyal.py)."""
    if not (ALPACA_KEY and ALPACA_SECRET) or not symbols:
        return
    now = time.time()
    if cal.session(now) not in ("pre", "post"):
        return
    start = ses_start(now)
    if state.xvol_last:
        start = max(start, int(state.xvol_last) - 600)
    params = {"symbols": ",".join(symbols), "timeframe": "1Min", "feed": "iex", "limit": 10000,
              "start": datetime.fromtimestamp(start, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")}
    got = {}
    async with httpx.AsyncClient(timeout=20) as c:
        for _ in range(10):
            r = await c.get("https://data.alpaca.markets/v2/stocks/bars", params=params, headers=alpaca_headers())
            r.raise_for_status()
            js = r.json()
            for sym, rows in (js.get("bars") or {}).items():
                d = got.setdefault(sym, {})
                for b in rows or []:
                    ts = int(parse_ts(b.get("t", "")) // 60 * 60)
                    if cal.session(ts) in ("pre", "post"):
                        d[ts] = float(b.get("v") or 0)
            tok = js.get("next_page_token")
            if not tok:
                break
            params["page_token"] = tok
    for sym, vols in got.items():
        if vols:
            store.set_xvol(sym, vols)
    store.flush()
    state.xvol_last = now
    state.xvol_err = ""
    if now - state.sip_last >= 300:
        state.sip_last = now
        try:
            bas_ = ses_start(now)
            if state.sip_son and state.sip_son > bas_:
                bas_ = max(bas_, state.sip_son - 20 * 60)
            kucuk_ = [s_ for s_ in symbols if s_ not in SYMBOLS]          # plan sadece küçük hisselerde: ana liste gereksiz
            await sip_ext_volume(kucuk_, bas_, now - 16 * 60)
            state.sip_son = now - 16 * 60
            state.sip_err = ""
        except Exception as e:
            state.sip_err = str(e)[:80]
            log.info("SIP hacim alınamadı: %s", e)


async def sip_ext_volume(symbols, start, end):
    """Tüm borsaların 1 dk hacmi (SIP; ücretsiz planda son 15 dk hariç). Yeniden başlasa da sabahtan beri hacim bilinir,
    Finnhub'ın dinlemediği hisselerde de. Aynı dakikada IEX/Finnhub ile büyük olan kalır."""
    if end <= start:
        return
    params = {"symbols": ",".join(symbols), "timeframe": "1Min", "feed": "sip", "limit": 10000,
              "start": datetime.fromtimestamp(start, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
              "end": datetime.fromtimestamp(end, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")}
    n = 0
    if not symbols:
        return
    params["limit"] = 3000                                  # küçük sayfalar: her sayfa işlenip atılır (bellek)
    async with httpx.AsyncClient(timeout=25) as c:
        for _ in range(30):
            r = await c.get("https://data.alpaca.markets/v2/stocks/bars", params=params, headers=alpaca_headers())
            if r.status_code != 200:
                raise RuntimeError(f"SIP {r.status_code}: {r.text[:60]}")
            js = r.json()
            del r
            for sym, rows in (js.get("bars") or {}).items():
                d = {}
                for b in rows or []:
                    ts = int(parse_ts(b.get("t", "")) // 60 * 60)
                    if cal.session(ts) in ("pre", "post"):
                        d[ts] = float(b.get("v") or 0)
                if d:
                    store.set_xvol(sym, d)
                    n += len(d)
            tok = js.get("next_page_token")
            del js
            if not tok:
                break
            params["page_token"] = tok
    store.flush()
    state.sip_n = n


async def yahoo_loop():
    first = True
    while True:
        t0 = time.time()
        try:
            data = await asyncio.to_thread(yahoo_fetch, SYMBOLS, "5d" if first else "1d")
            n = sum(store.merge_yahoo(sym, bars) for sym, bars in data.items())
            store.flush()
            # Öncesi/sonrası seans: Yahoo hacmi 0 → Alpaca IEX hacmi (sinyaller bu mumlar kapanınca değerlendirilir)
            try:
                await iex_ext_volume(all_syms())
            except Exception as e:
                state.xvol_err = str(e)[:120]
                log.warning("IEX hacim hatası: %s", e)
            state.yahoo_ok = time.time()
            state.yahoo_t0 = t0
            state.yahoo_secs = state.yahoo_ok - t0
            state.yahoo_err = ""
            if first:
                for s in SYMBOLS:
                    store.snap_ver[s] = store.snap_ver.get(s, 0) + 1
                log.info("Yahoo ilk yükleme: %d sembol, %.1f sn", len(data), state.yahoo_secs)
            first = False
            if len(data) < len(SYMBOLS) * 0.8:
                state.yahoo_err = f"{len(SYMBOLS) - len(data)} sembol boş geldi"
            # koşan küçük hisseler (tarayıcıdan)
            runs = [r for r in scanner.runners if r not in SYMBOLS] + viewed_syms()
            if runs:
                for r in runs:
                    ensure_sym(r)
                new = [r for r in runs if not store.bars.get(r)]
                old = [r for r in runs if store.bars.get(r)]
                for group, per in ((new, "5d"), (old, "1d")):
                    if not group:
                        continue
                    try:
                        rd = await asyncio.to_thread(yahoo_fetch, group, per)
                        for sym, bars in rd.items():
                            if store.merge_yahoo(sym, bars) and per == "5d":
                                store.snap_ver[sym] += 1
                    except Exception as e:
                        log.warning("Yahoo (koşan hisseler) hatası: %s", e)
                store.flush()
                scanner.prune(runner_pct, lambda sym: any(p["sym"] == sym for p in bot.open_positions()))
                engine.runners = scanner.runners
            log.debug("Yahoo: %d sembol değişti", n)
        except Exception as e:
            state.yahoo_err = str(e)[:200]
            log.warning("Yahoo hatası: %s", e)
        # Kısa adımlarla bekle; seans değişince hemen çek
        ses0 = cal.session(time.time())
        wait = POLL_ACTIVE if ses0 != "closed" else POLL_IDLE
        if state.yahoo_err and first:
            wait = 30
        while time.time() - t0 < wait:
            await asyncio.sleep(5)
            if cal.session(time.time()) != ses0:
                break


# ----------------------------------------------------------------- Alpaca IEX
def parse_ts(s):
    try:
        s = s.rstrip("Z")
        main, _, frac = s.partition(".")
        dt = datetime.fromisoformat(main)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.timestamp() + (float("0." + frac[:6]) if frac[:6].isdigit() else 0.0)
    except Exception:
        return time.time()


# ----------------------------------------------------------------- alım/satım akışı (tick kuralı, IEX işlemleri)
AKIS = {}            # sembol -> {"p": son fiyat, "y": son yön, "dk": {dakika: [alım, satım, adet]}}
AKIS_DK = 30         # tutulan dakika
BLOK_USD = float(os.getenv("BLOK_USD", "25000"))      # tek işlemde bu kadar $ ve üstü: büyük blok
AKIS_MIN = int(os.getenv("AKIS_MIN", "45"))           # kırılım anında son 2 dk alım payı bunun altındaysa KIRDI kanala gitmez (0 = kapalı)
KOTE = {}            # sembol -> (alış, satış, ts)  IEX en iyi alış/satış
KK = {"kayit": [], "alarm": [], "float": {}, "gon": {}, "sahip": "", "tgplan": {}, "cizgi": [], "tahmin": [], "gece": [], "short": {}}
SURUM = "17 Kasım · Kırılım Radarı"   # /saglik'te görünür: doğru dosya yüklendi mi
KOMISYON = float(os.getenv("KOMISYON", "1.5"))     # satış başına broker komisyonu ($)
YEDEK_ACIL = [0]     # plan mesajı gitti: 2 dk içinde yedekle (yeniden başlamada aynı plan tekrar gitmesin)   # kanal ekleri: kırılım karnesi, fiyat alarmı, float, gönderim izleri
SPREAD_MAX = float(os.getenv("SPREAD_MAX", "2.0"))   # % üstü: plan mesajı gönderilmez (kayma riski)


def _spr_max(p):
    return min(SPREAD_MAX, 1.0) if (p.get("giris") or 1) < 0.5 else SPREAD_MAX


def spread_yuzde(sym):
    """Alış-satış farkı, orta fiyatın yüzdesi. Kote yoksa/eskiyse None."""
    k = KOTE.get(sym)
    if not k or time.time() - k[2] > 180 or k[0] <= 0 or k[1] <= k[0]:
        return None
    return round((k[1] - k[0]) / ((k[0] + k[1]) / 2) * 100, 2)


def spread_satir(sym):
    s = spread_yuzde(sym)
    if s is None:
        return ""
    return f"↔️ Spread %{str(s).replace('.', ',')} " + ("✅" if s <= 1 else "⚠️ kayma riski" if s > SPREAD_MAX else "· dikkat")


def akis_islem(sym, p, size, ts):
    """Her işlem: fiyat bir öncekinden yüksekse alıcı, düşükse satıcı agresif; eşitse önceki yön (tick kuralı)."""
    if not sym or p <= 0 or size <= 0:
        return
    a = AKIS.get(sym)
    if a is None:
        a = AKIS[sym] = {"p": p, "y": 0, "dk": {}, "son": []}
    y = 1 if p > a["p"] else -1 if p < a["p"] else a["y"]
    a["p"], a["y"] = p, y
    son = a.setdefault("son", [])
    son.append((round(ts, 1), p, int(size), y))
    if len(son) > 40:
        del son[:-30]
    dk = int(ts // 60)
    b = a["dk"].get(dk)
    if b is None:
        b = a["dk"][dk] = [0.0, 0.0, 0]
        for k in [k for k in a["dk"] if k < dk - AKIS_DK]:
            del a["dk"][k]
    if y > 0:
        b[0] += size
    elif y < 0:
        b[1] += size
    b[2] += 1
    if p * size >= BLOK_USD:                       # büyük blok işlem (tek seferde ≥ 25 bin $)
        bl = a.setdefault("blok", [])
        bl.append((ts, y, round(p * size)))
        if len(bl) > 30:
            del bl[:-20]


def akis_blok(sym, sn=120):
    """Son sn saniyede büyük blok işlemler: (alım bloğu, satım bloğu)."""
    bl = (AKIS.get(sym) or {}).get("blok") or []
    t0 = time.time() - sn
    return sum(1 for t, y, _ in bl if t >= t0 and y > 0), sum(1 for t, y, _ in bl if t >= t0 and y < 0)


def akis_satir(sym):
    """KIRDI mesajı için tek satır: son 2 dk alım baskısı ve bloklar."""
    o = akis_ozet(sym, 2)
    if not o:
        return None
    ba, bs = akis_blok(sym)
    return (f"📼 Son 2 dk alım <b>%{o['pct']}</b> · {o['et']}"
            + (f" · {ba} büyük blok alım" if ba else "") + (f" · {bs} büyük blok satış" if bs else ""))


def akis_ozet(sym, dk=5):
    """Son dk dakika: alım hacmi, satım hacmi, alım yüzdesi, etiket. Veri azsa None."""
    a = AKIS.get(sym)
    if not a:
        return None
    son = int(time.time() // 60)
    al = sat = n = 0
    for k, b in a["dk"].items():
        if k > son - dk:
            al += b[0]
            sat += b[1]
            n += b[2]
    if n < 5 or al + sat <= 0:
        return None
    pct = round(100 * al / (al + sat))
    et = "alıcılar baskın" if pct >= 60 else "satıcılar baskın" if pct <= 40 else "dengeli"
    return {"al": int(al), "sat": int(sat), "pct": pct, "n": n, "et": et, "dk": dk}


def akis_kova(o):
    if not o:
        return "veri yok"
    return "alıcı baskın" if o["pct"] >= 60 else "satıcı baskın" if o["pct"] <= 40 else "dengeli"


def akis_semboller(tum=False):
    """Canlı akışa abone olunacaklar: ana liste + açık pozisyonlar + aktif kırılım planları + alarmlar + koşanlar
    (en çok yükselen önce) + izleme listesi. İlk IEX_MAX'i Alpaca IEX, devamı (varsa) Finnhub."""
    s = list(SYMBOLS)
    try:
        s += [p["sym"] for p in bot.open_positions()]
    except Exception:
        pass
    s += list(PLAN.planlar) + [x["sym"] for x in KK["alarm"]]
    s += [k for k, v in sorted(VIEWED.items(), key=lambda kv: -kv[1]) if time.time() - v < 600][:3]   # sitede açık hisse: canlı işlem akışı
    s += [c["sym"] for c in KK["cizgi"] if c["st"] in ("bekliyor", "kırıldı")]
    run = sorted(scanner.runners.items(), key=lambda kv: -((kv[1] or {}).get("pct") or 0))
    s += [k for k, _ in run] + list(IZLE)
    out = []
    for x in s:
        if x and x not in out:
            out.append(x)
    return out if tum else out[:IEX_MAX]


async def alpaca_loop():
    if not (ALPACA_KEY and ALPACA_SECRET):
        state.iex = "anahtar yok (.env)"
        log.warning("Alpaca anahtarı yok; sadece Yahoo verisi kullanılacak")
        return
    url = "wss://stream.data.alpaca.markets/v2/iex"
    backoff = 2
    while True:
        try:
            async with websockets.connect(url, ping_interval=20, max_size=2 ** 22) as ws:
                await ws.recv()
                await ws.send(json.dumps({"action": "auth", "key": ALPACA_KEY, "secret": ALPACA_SECRET}))
                resp = json.loads(await ws.recv())
                err = next((m for m in resp if m.get("T") == "error"), None)
                if err:
                    code = err.get("code")
                    if code == 406:
                        raise RuntimeError("bağlantı sınırı: başka bir yerde de çalışıyor olabilir (406)")
                    if code in (401, 402):
                        raise RuntimeError(f"anahtar reddedildi ({code})")
                    raise RuntimeError(f"Alpaca hata {code}: {err.get('msg')}")
                abone = set(akis_semboller())
                await ws.send(json.dumps({"action": "subscribe", "trades": sorted(abone), "quotes": sorted(abone)}))
                state.iex = "bağlı"
                backoff = 2
                log.info("Alpaca IEX bağlandı, %d sembol", len(abone))

                async def abone_guncelle():
                    while True:
                        await asyncio.sleep(60)
                        yeni = set(akis_semboller())
                        cik, gir = abone - yeni, yeni - abone
                        if cik:
                            await ws.send(json.dumps({"action": "unsubscribe", "trades": sorted(cik), "quotes": sorted(cik)}))
                            for x in cik:
                                AKIS.pop(x, None)
                                KOTE.pop(x, None)
                        if gir:
                            await ws.send(json.dumps({"action": "subscribe", "trades": sorted(gir), "quotes": sorted(gir)}))
                        abone.clear()
                        abone.update(yeni)
                gorev_ = asyncio.create_task(abone_guncelle())
                try:
                  async for raw in ws:
                    for m in json.loads(raw):
                        typ = m.get("T")
                        if typ == "t":
                            ts_ = parse_ts(m.get("t", ""))
                            p_ = float(m.get("p", 0))
                            if m.get("S") in IEX_SYMBOLS:
                                store.on_trade(m.get("S"), p_, ts_)
                            akis_islem(m.get("S"), p_, float(m.get("s", 0) or 0), ts_)
                        elif typ == "q":
                            KOTE[m.get("S")] = (float(m.get("bp", 0) or 0), float(m.get("ap", 0) or 0), time.time(),
                                                float(m.get("bs", 0) or 0), float(m.get("as", 0) or 0))
                        elif typ == "error":
                            log.warning("Alpaca akış hatası: %s", m)
                finally:
                    gorev_.cancel()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            state.iex = f"koptu: {str(e)[:80]}"
            # Yeni sürüm yüklenirken eski sunucu birkaç dakika daha bağlı kalır (406 bağlantı sınırı): normal, hata sayma
            (log.info if "406" in str(e) and time.time() - state.started < 600 else log.warning)(
                "Alpaca bağlantısı koptu: %s (%ss sonra tekrar)", e, backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 120)


# ----------------------------------------------------------------- ayarlar (uygulamadan değiştirilebilir)
AYAR_DEF = {"capital": (float, 10, 1e6), "notional": (float, 5, 1e6), "risk_usd": (float, 0.1, 1e5),
            "max_open": (int, 1, 50), "daily_loss": (float, 1, 1e6), "min_conf": (int, 0, 100),
            "min_conf_ext": (int, 0, 100), "yeni_islem": (int, 0, 1), "sektor_max": (int, 0, 20),
            "yarim_kapat": (int, 0, 1), "yarim_r": (float, 0.5, 3), "kalan_r": (float, 1, 8),
            "tg_min_guven": (int, 0, 100), "yer_ac": (int, 0, 1), "yer_min_guven": (int, 50, 100),
            "eko_dur": (int, 0, 1), "yz_yetki": (int, 0, 2), "kirilim_yetki": (int, 0, 2),
            "kesici": (int, 0, 1), "cikis_kural": (int, 0, 4), "liste_oncelik": (int, 0, 1),
            "min_stop_pct": (float, 0, 5), "eksi_atla": (int, 0, 1), "tg_kalite": (int, 0, 1), "tg_min_hedef": (float, 0, 20),
            "secici": (int, 0, 1), "ana_liste": (int, 0, 1), "pencere_bas": (int, 0, 390), "pencere_son": (int, 0, 390),
            "oto_ayar": (int, 0, 1), "uzatilmis_islem": (int, 0, 1), "kurgu_lot": (int, 0, 1), "atr_iz": (int, 0, 1),
            "atr_k": (float, 1, 8), "rejim": (int, 0, 1), "limit_giris": (int, 0, 1), "limit_tampon": (float, 0, 2),
            "limit_tampon_kosan": (float, 0, 3), "zaman_stop": (int, 0, 1), "zaman_dk": (int, 3, 240),
            "kosan_rvol5": (int, 0, 1), "oto_sinama": (int, 0, 1), "gecis_n": (int, 20, 2000), "gecis_dd": (float, 1, 50)}
PUSH_PREF = {"push_islem": 1, "push_plan": 1, "push_haber": 0, "push_rapor": 1,
             "tg_islem": 1, "tg_plan": 1, "tg_haber": 0, "tg_rapor": 1, "tg_grafik": 1,
             "tg_kosan": 1, "tg_tablo": 1, "tg_uyari": 1,
             "push_super": 1, "tg_super": 1, "tg_sessiz": 1, "tg_kart": 1}

TG_TOKEN = os.getenv("TG_TOKEN", "")
TG_SADECE_PLAN = os.getenv("TG_SADECE_PLAN", "1") == "1"   # 1: kanala sadece kırılım planları + K1/K2/ilerleme/bozuldu
TG_CHAT = os.getenv("TG_CHAT", "")
BILDIRIM = []        # kanala giden mesajların kısa hali (uygulama Bildirimler sekmesi)


TG_ADMIN = os.getenv("TG_ADMIN", "")
MINI_APP = os.getenv("TG_MINI_APP", "1") == "1"   # BotFather'da Mini App ayarlandıysa düğmeler Telegram içinde açılır
TG_KONULAR = {"sinyal": ("🎯 Sinyaller", 0x6FB9F0), "bot": ("🤖 Bot işlemleri", 0x8EEE98), "plan": ("👀 Planlar", 0xFFD67E),
              "kosan": ("🚀 Koşan hisseler", 0xFF93B2), "haber": ("📰 Haberler", 0xCB86DB),
              "uyari": ("⚠️ Piyasa uyarıları", 0xFB6F5F), "rapor": ("📋 Raporlar ve yorum", 0x6FB9F0)}          # isteğe bağlı: komutları özelden yazabilecek Telegram kullanıcı numaran
SITE_URL = (os.getenv("SITE_URL") or os.getenv("RENDER_EXTERNAL_URL") or "https://abdbot.onrender.com").rstrip("/")


class Telegram:
    """Telegram kanalı:
    - Plan, sinyal ve işlem mesajları (grafik resmiyle, 'Grafiği aç' düğmesiyle)
    - Sonuç takibi: hedef/stop gelince ilgili eski mesaja YANIT olarak yazar
    - Komutlar: /durum /pozisyon /karne /analiz /alarm /dur /basla /rapor
    - Kanalın başına sabitlenen, dakikada bir güncellenen canlı pozisyon tablosu"""

    def __init__(self):
        self.queue = []
        self.status = "kapalı (TG_TOKEN / TG_CHAT yok)" if not (TG_TOKEN and TG_CHAT) else "hazır"
        self.msg = {}          # anahtar ("s:<sinyal>", "p:<pozisyon>") -> mesaj numarası
        self.done = set()      # sonucu yazılmış sinyaller
        self.alarms = []       # [{"sym","p","yon","t"}]
        self.table = {}        # {"id", "day", "txt"}
        self.offset = 0
        self.cmd_st = "—"
        self.meta = {}         # anahtar -> {"base", "photo", "durum"}: mesajı sonradan güncellemek için
        self.username = ""     # botun kullanıcı adı (Mini App bağlantısı için)
        self.forum = False     # TG_CHAT konulu (forum) bir grup mu
        self.chat_type = ""
        self.topics = {}       # konu -> message_thread_id
        self.msg_topic = {}    # mesaj anahtarı -> konu
        self.tr_cache = {}     # haber başlığı -> Türkçe çeviri + özet
        self.tr_t = 0.0        # son toplu çeviri zamanı (dakikada en fazla 1)

    @property
    def ok(self):
        return bool(TG_TOKEN and TG_CHAT)

    # ---- kalıcı kayıt (GitHub yedeği)
    def load(self, data):
        d = (data or {}).get("tg") or {}
        self.msg = {k: v for k, v in (d.get("msg") or {}).items()}
        self.meta = d.get("meta") or {}
        self.topics = d.get("topics") or {}
        self.msg_topic = d.get("mt") or {}
        self.done = set(d.get("done") or [])
        self.alarms = d.get("alarm") or []
        self.table = d.get("table") or {}

    def persist(self):
        if len(self.msg) > 500:
            self.msg = dict(list(self.msg.items())[-400:])
        if len(self.done) > 600:
            self.done = set(list(self.done)[-400:])
        if len(self.meta) > 120:
            self.meta = dict(list(self.meta.items())[-80:])
        if len(self.msg_topic) > 500:
            self.msg_topic = dict(list(self.msg_topic.items())[-400:])
        backup.data["tg"] = {"msg": self.msg, "done": list(self.done), "alarm": self.alarms, "table": self.table,
                             "meta": self.meta, "topics": self.topics, "mt": self.msg_topic}
        backup.dirty = True

    def send(self, html, chart=None, key=None, reply=None, sym=None, chat=None, quiet=False, haber=None,
             durum=None, konu=None, thread=None, mk=None):
        if konu == "bot" and not chat and TG_SADECE_PLAN and TG_ADMIN:
            chat, key, reply = TG_ADMIN, None, None      # işlem mesajları kanala değil sadece sana özel sohbete gider
        if TG_SADECE_PLAN and not chat and konu != "plan":
            return                       # kanal sadece kırılım planlarını (ve takiplerini) alır; komut cevapları (chat) gider
        if not chat and konu == "plan":   # uygulamanın Bildirimler sekmesi: kanala giden her mesajın kısa hali
            try:
                düz = re.sub(r"<[^>]+>", "", html).replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
                sat_ = [x.strip() for x in düz.split("\n") if x.strip()]
                BILDIRIM.append({"t": int(time.time()), "sym": sym or "", "b": (sat_[0] if sat_ else "")[:90],
                                 "a": " · ".join(sat_[1:3])[:160]})
                del BILDIRIM[:-80]
            except Exception:
                pass
        if self.ok:
            self.queue.append({"html": html[:3600], "chart": chart, "key": key, "reply": reply, "sym": sym,
                               "chat": chat, "quiet": quiet, "haber": haber, "durum": durum, "konu": konu,
                               "thread": thread, "mk": mk})
            del self.queue[:-40]

    async def ceviri(self, c, headline):
        """Haber başlığını yapay zekayla Türkçeye çevir + 1 cümle özet (önbellekte yoksa, hafif modelle)."""
        if not headline or not YZM.hazir:
            return None
        if headline in self.tr_cache:
            return self.tr_cache[headline]
        if YZM.kalan() < 120:
            return None
        prompt = ("Translate this US stock market news headline into natural, short Turkish. Then add ONE short "
                  "Turkish sentence (max 18 words) explaining in plain words what it means for the stock. "
                  'Answer ONLY JSON: {"tr": "...", "ozet": "..."}\nHeadline: ' + headline[:300])
        txt, _ = await YZM.cagir(prompt, sicaklik=0.2, en_fazla_bekle=3, uzun=1024, hafif=True, json_=True)
        if not txt:
            return None
        try:
            js = json.loads(txt[txt.find("{"):txt.rfind("}") + 1])
        except Exception:
            return None
        res = {"tr": str(js.get("tr", ""))[:220], "ozet": str(js.get("ozet", ""))[:200]}
        if res["tr"]:
            self.tr_cache[headline] = res
        return res

    async def ceviri_toplu(self, basliklar):
        """Yeni haber başlıklarını tek yapay zekâ çağrısında Türkçeye çevirir (önbelleğe yazar). Döner: çevrilen sayısı.
        Hafif (lite) modelle ve dakikada en fazla 1 kez: sinyal kararlarının kotasını yemesin."""
        bs = [b for b in dict.fromkeys(basliklar) if b and b not in self.tr_cache][:12]
        if not bs or not YZM.hazir or YZM.kalan() < 120 or time.time() - self.tr_t < 60:
            return 0
        self.tr_t = time.time()
        prompt = ("Translate each US stock market news headline below into natural, short Turkish (keep tickers, "
                  "company and product names as they are). For each, also write ONE short Turkish sentence (max 18 words) "
                  "explaining in plain words what it means for the stock. Answer ONLY a JSON array like "
                  '[{"i": 0, "tr": "...", "ozet": "..."}]\n' + "\n".join(f"{i}. {b[:300]}" for i, b in enumerate(bs)))
        txt, _ = await YZM.cagir(prompt, sicaklik=0.2, en_fazla_bekle=3, uzun=2048, hafif=True, json_=True)
        if not txt:
            return 0
        try:
            js = json.loads(txt[txt.find("["):txt.rfind("]") + 1])
        except Exception:
            return 0
        n = 0
        for x in js if isinstance(js, list) else []:
            try:
                i = int(x.get("i"))
            except Exception:
                continue
            if 0 <= i < len(bs) and x.get("tr"):
                self.tr_cache[bs[i]] = {"tr": str(x["tr"])[:220], "ozet": str(x.get("ozet") or "")[:200]}
                n += 1
        if len(self.tr_cache) > 500:
            self.tr_cache = dict(list(self.tr_cache.items())[-300:])
        return n

    def _markup(self, sym):
        if not sym or not os.getenv("KANAL_UYGULAMA_DUGMESI"):   # kanalda uygulama düğmesi yok (uygulama sadece yöneticiye)
            return None
        url = f"https://t.me/{self.username}?startapp=s_{sym}" if self.username and MINI_APP else f"{SITE_URL}/?s={sym}"
        return {"inline_keyboard": [[{"text": f"📈 #{sym} grafiği aç", "url": url}]]}

    def _chart_data(self, ch):
        """Ana döngüde (veri değişmeden) grafik için 5 dk mumları ve çizimleri topla."""
        if ch.get("bars"):
            return ch["bars"], ch.get("fx") or {}
        sym = ch["sym"]
        bars = store.bars.get(sym) or {}
        if len(bars) < 60:
            return None
        tss = sorted(bars)[-1100:]
        rows = [(t, *bars[t][:5]) for t in tss if bar_info(t)[1] != 3]
        b5 = [(*x, bar_info(x[0])[1]) for x in formasyon.to5m(rows)[-260:]]     # 7. alan: seans (gölgelendirme)
        fx = (levels(sym) or {}).get("fx") or {}
        return b5, fx

    async def _png(self, ch):
        if ch.get("png"):
            return ch["png"]
        if ch.get("fn"):                       # yeni tema kartı: iş parçacığında çiz
            return await asyncio.to_thread(ch["fn"])
        data = self._chart_data(ch)
        if not data:
            return None
        v = v4_veri(ch)
        if v:
            return await asyncio.to_thread(gorsel.plan_grafik, data[0], v)
        return await asyncio.to_thread(lambda: grafik.ciz(
            data[0], data[1], ch.get("title", ""), ch.get("sub", ""), ch.get("lines"), ch.get("pat"), ch.get("zone"),
            tf=ch.get("tf", "5 dk"), kart=ch.get("kart"), odak=ch.get("odak"), sig_t=ch.get("sig_t")))

    async def _post(self, c, item):
        chat = item.get("chat") or TG_CHAT
        base = {"chat_id": chat, "parse_mode": "HTML"}
        if item.get("quiet"):
            base["disable_notification"] = True
        konu = item.get("konu")
        if self.forum and not item.get("chat") and konu and self.topics.get(konu):
            base["message_thread_id"] = self.topics[konu]
        if item.get("thread"):
            base["message_thread_id"] = item["thread"]
        if item.get("key"):
            self.msg_topic[item["key"]] = konu
        html = item["html"]
        if item.get("haber"):
            tr = await self.ceviri(c, item["haber"])
            if tr and tr.get("tr"):
                en_ = _h(item["haber"])
                if en_ in html:                      # haberi Türkçe yayınla: İngilizce başlığın yerine çevirisi
                    html = html.replace(en_, _h(tr["tr"]))
                elif _h(tr["tr"])[:60] not in html:
                    html += f"\n📰 <i>{_h(tr['tr'])}</i>"
                if tr.get("ozet") and _h(tr["ozet"]) not in html:
                    html += f"\n💡 {_h(tr['ozet'])}"
        meta_base = html
        if item.get("durum"):
            html += f"\n\n{item['durum']}"
        item = dict(item, html=html)
        if item.get("key"):
            self.meta[item["key"]] = {"base": meta_base, "durum": item.get("durum"), "photo": False, "sym": item.get("sym")}
            if item.get("mk"):
                self.meta[item["key"]]["mk"] = item["mk"]
        rid = self.msg.get(item["reply"]) if item.get("reply") else None
        if rid and self.forum and self.msg_topic.get(item["reply"]) != konu:
            rid = None                                   # başka konudaki mesaja yanıt verilemez
        if rid:
            base.update(reply_to_message_id=rid, allow_sending_without_reply=True)
        mk = item.get("mk") or self._markup(item.get("sym"))
        png = None
        if item.get("chart") and grafik and (PUSH_PREF.get("tg_grafik", 1) or (item["chart"] or {}).get("fn")):
            try:
                png = await self._png(item["chart"])
            except Exception as e:
                log.warning("Telegram grafiği çizilemedi: %s", e)
        if png:
            cap = tg_kisalt(item["html"], 1024)
            data = {k: ("true" if v is True else "false" if v is False else str(v)) for k, v in base.items()}
            data["caption"] = cap
            if mk:
                data["reply_markup"] = json.dumps(mk)
            r = await c.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendPhoto", data=data,
                             files={"photo": ("grafik.png", png, "image/png")})
            if r.status_code == 200:
                if item.get("key") and item["key"] in self.meta:
                    self.meta[item["key"]]["photo"] = True
                return r
            log.warning("Telegram resmi gönderilemedi: %s", r.text[:160])
        body = dict(base, text=item["html"], disable_web_page_preview=True)
        if mk:
            body["reply_markup"] = mk
        return await c.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage", json=body)

    async def loop(self):
        async with httpx.AsyncClient(timeout=30) as c:
            while True:
                await asyncio.sleep(2)
                if not self.queue:
                    continue
                batch, self.queue = self.queue[:], []
                if len(batch) > 10:   # sel: anahtarlı/resimli olanları tek tek, kalanları birleştirerek gönder
                    keep = [x for x in batch if x.get("key") or x.get("reply") or x.get("chart")][:8]
                    rest = [x["html"] for x in batch if x not in keep]
                    batch = keep + [{"html": "\n\n".join(rest[i:i + 6])} for i in range(0, len(rest), 6)]
                for item in batch:
                    try:
                        r = await self._post(c, item)
                        if r.status_code == 200:
                            self.status = "çalışıyor"
                            if item.get("key"):
                                self.msg[item["key"]] = (r.json().get("result") or {}).get("message_id")
                                self.persist()
                                if str(item["key"]).startswith("s:") and not item.get("chat"):
                                    sicil_ekle(item["key"][2:])
                        else:
                            self.status = f"hata {r.status_code}: {r.text[:100]}"
                            log.warning("Telegram gönderilemedi: %s", r.text[:160])
                        if r.status_code == 429:
                            await asyncio.sleep(20)
                    except Exception as e:
                        self.status = f"hata: {str(e)[:80]}"
                    await asyncio.sleep(1.3)

    async def api(self, method, **kw):
        async with httpx.AsyncClient(timeout=20) as c:
            r = await c.post(f"https://api.telegram.org/bot{TG_TOKEN}/{method}", json=kw)
            return r.json() if r.headers.get("content-type", "").startswith("application/json") else {}

    async def find_chats(self):
        """Bota yazılmış son mesajlardan sohbet kimliklerini bul (kurulum yardımı)."""
        if not TG_TOKEN:
            return []
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.get(f"https://api.telegram.org/bot{TG_TOKEN}/getUpdates")
            out = {}
            for u in (r.json() or {}).get("result", []):
                ch = (u.get("message") or u.get("channel_post") or u.get("my_chat_member") or {}).get("chat") or {}
                if ch.get("id"):
                    out[ch["id"]] = ch.get("title") or ch.get("username") or ch.get("first_name") or ""
            return [{"id": k, "ad": v} for k, v in out.items()]


tg = Telegram()
GRAFIK_ST = ["Pillow kurulu değil" if grafik is None else "hazırlanıyor"]


async def font_task():
    if grafik is None:
        return
    try:
        GRAFIK_ST[0] = await asyncio.to_thread(grafik.indir)
    except Exception as e:
        GRAFIK_ST[0] = f"hata: {str(e)[:60]}"


def _h(x):
    return str(x).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def apply_ayar(d):
    for k, v in (d or {}).items():
        try:
            if k in AYAR_DEF:
                typ, lo, hi = AYAR_DEF[k]
                BOT_CFG[k] = typ(min(hi, max(lo, float(v))))
            elif k in PUSH_PREF:
                PUSH_PREF[k] = 1 if v else 0
            elif k in ("kapali", "zorla") and isinstance(v, list):
                BOT_CFG[k] = [str(x) for x in v if str(x) in sinyal.SETUP_AD][:30]
        except (TypeError, ValueError):
            continue


# ----------------------------------------------------------------- telefon bildirimleri (Web Push)
try:
    from cryptography.fernet import Fernet
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from py_vapid import Vapid02
    from pywebpush import WebPushException, webpush
    PUSH_LIB = True
except Exception:
    PUSH_LIB = False

_P256_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551


def _seed(tag):
    return hashlib.sha256(f"{tag}:{ALPACA_SECRET or SITE_PASSWORD or 'abdbot'}".encode()).digest()


class Push:
    """Anahtarlar gizli bilgiden türetilir (her açılışta aynı, hiçbir yere yazılmaz).
    Abonelikler yedeğe ŞİFRELİ yazılır (yedek deposu herkese açık olsa bile okunamaz)."""

    def __init__(self):
        self.subs = []
        self.queue = []
        self.zsubs = []          # ziyaretçiler: sadece seçili sinyal ve "seçili saat başladı"
        self.zqueue = []
        self.ok = False
        self.status = "kütüphane yok (requirements.txt: pywebpush)" if not PUSH_LIB else "hazır"
        if not PUSH_LIB:
            return
        try:
            n = int.from_bytes(_seed("vapid"), "big") % (_P256_N - 1) + 1
            priv = ec.derive_private_key(n, ec.SECP256R1())
            pem = priv.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                     serialization.NoEncryption())
            self.vapid = Vapid02.from_pem(pem)
            raw = priv.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
            self.pub = base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
            self.fernet = Fernet(base64.urlsafe_b64encode(_seed("push-enc")))
            mail = re.search(r"[\w.+-]+@[\w-]+\.[\w.]+", os.getenv("SEC_UA", ""))
            self.claims = {"sub": "mailto:" + (mail.group(0) if mail else "bildirim@abdbot.app")}
            self.ok = True
        except Exception as e:
            self.status = f"hata: {str(e)[:80]}"

    def load(self, data):
        if not self.ok:
            return
        try:
            if data.get("push_z_enc"):
                self.zsubs = json.loads(self.fernet.decrypt(data["push_z_enc"].encode()))
        except Exception:
            self.zsubs = []
        if not data.get("push_enc"):
            return
        try:
            self.subs = json.loads(self.fernet.decrypt(data["push_enc"].encode()))
        except Exception:
            self.subs = []

    def save(self):
        if self.ok:
            backup.data["push_enc"] = self.fernet.encrypt(json.dumps(self.subs).encode()).decode()
            backup.data["push_z_enc"] = self.fernet.encrypt(json.dumps(self.zsubs).encode()).decode()
            backup.dirty = True

    def add_z(self, sub):
        if not (isinstance(sub, dict) and str(sub.get("endpoint", "")).startswith("https://") and sub.get("keys")):
            return False
        self.zsubs = [x for x in self.zsubs if x.get("endpoint") != sub["endpoint"]][-499:] + [
            {"endpoint": sub["endpoint"], "keys": sub["keys"]}]
        self.save()
        return True

    def del_z(self, endpoint):
        n = len(self.zsubs)
        self.zsubs = [x for x in self.zsubs if x.get("endpoint") != endpoint]
        if len(self.zsubs) != n:
            self.save()

    def tek(self, sub, msg):
        try:
            webpush(sub, json.dumps(msg), vapid_private_key=self.vapid, vapid_claims=dict(self.claims), ttl=600, timeout=10)
            return True
        except Exception:
            return False

    def notify_z(self, title, body, tag="", url="/"):
        if self.ok and self.zsubs:
            self.zqueue.append({"title": title[:80], "body": body[:180], "tag": tag, "url": url, "vib": 1})
            del self.zqueue[:-6]

    def add(self, sub):
        if not (isinstance(sub, dict) and str(sub.get("endpoint", "")).startswith("https://") and sub.get("keys")):
            return False
        self.subs = [x for x in self.subs if x.get("endpoint") != sub["endpoint"]][-9:] + [
            {"endpoint": sub["endpoint"], "keys": sub["keys"]}]
        self.save()
        return True

    def notify(self, title, body, tag="", url="/", vib=0):
        if self.ok and self.subs:
            self.queue.append({"title": title[:80], "body": body[:180], "tag": tag, "url": url, "vib": vib})
            del self.queue[:-20]

    def _send_all(self, msg, ziyaretci=False):
        dead = []
        for sub in list(self.zsubs if ziyaretci else self.subs):
            try:
                webpush(sub, json.dumps(msg), vapid_private_key=self.vapid, vapid_claims=dict(self.claims), ttl=600,
                        timeout=10)
            except WebPushException as e:
                code = getattr(getattr(e, "response", None), "status_code", None)
                if code in (404, 410):
                    dead.append(sub["endpoint"])
                self.status = f"gönderim hatası {code}"
            except Exception as e:
                self.status = f"gönderim hatası: {str(e)[:60]}"
        if dead:
            if ziyaretci:
                self.zsubs = [x for x in self.zsubs if x["endpoint"] not in dead]
            else:
                self.subs = [x for x in self.subs if x["endpoint"] not in dead]
            self.save()

    async def loop(self):
        while True:
            await asyncio.sleep(3)
            if self.zqueue:
                zb, self.zqueue = self.zqueue[-3:], []
                for m in zb:
                    await asyncio.to_thread(self._send_all, m, True)
            if not self.queue:
                continue
            batch, self.queue = self.queue[:], []
            if len(batch) > 4:   # çok mesaj birikmişse tek bildirimde özetle
                batch = batch[-3:] + [{"title": f"{len(batch) - 3} yeni mesaj daha", "body": "Akış'ta görmek için dokun",
                                       "tag": "ozet", "url": "/"}]
            for m in batch:
                await asyncio.to_thread(self._send_all, m)


push = Push()


# ----------------------------------------------------------------- canlı akış
# Haberler, izleme planları, sinyaller ve bot olayları tek bir zaman akışında (Telegram kanalı gibi).
FEED = deque(maxlen=400)
FEED_KEYS = set()
feed_pending = []
_feed_seq = [0]


def fp_(x):
    if x is None:
        return "—"
    return f"{x:.4f}" if x < 1 else f"{x:.2f}"


_SEEDING = [False]


def feed_add(k, sym, txt, sub="", tone="", t=None, url="", key=None, extra=None):
    """k: haber | plan | sinyal | bot | tara. tone: iyi | kötü | nötr | al | sat | kar | zarar | bilgi."""
    if key:
        if key in FEED_KEYS:
            return
        FEED_KEYS.add(key)
        if len(FEED_KEYS) > 5000:
            FEED_KEYS.clear()
    _feed_seq[0] += 1
    it = {"id": _feed_seq[0], "t": int(t or time.time()), "k": k,
          "sym": sym if isinstance(sym, list) else ([sym] if sym else []),
          "txt": txt, "sub": sub, "tone": tone, "url": url}
    tg_chart = None
    if extra:
        extra = dict(extra)
        tg_chart = extra.pop("chart", None)        # resim çizici (fonksiyon) akışa/yedeğe yazılmaz
        it.update(extra)
    FEED.append(it)
    feed_pending.append(it)
    # Yeniden başlamada akış eski kayıtlardan yeniden kurulur: onlar telefona / Telegram'a TEKRAR gitmesin.
    if _SEEDING[0] or time.time() - it["t"] > 300:
        return
    # telefon bildirimi (Ayarlar'daki tercihlere göre)
    s0 = it["sym"][0] if it["sym"] else ""
    if k == "sinyal" and (extra or {}).get("super") and PUSH_PREF.get("push_super", 1):
        ex0 = extra or {}
        push.notify(f"💎 Süper Fırsat · #{s0}", f"Giriş {fp_(ex0.get('e'))} · Hedef {fp_(ex0.get('h'))} · 5 modülden "
                    f"{super_olumlu(ex0.get('sid'))} olumlu", tag=f"super-{s0}", url=f"/?s={s0}", vib=1)
    if k == "bot" and PUSH_PREF["push_islem"] and tone in ("al", "sat", "kar", "zarar"):
        push.notify(f"#{s0} {txt}", sub or "Bot sekmesinde ayrıntılar", tag=f"bot-{s0}")
    elif k == "plan" and PUSH_PREF["push_plan"]:
        push.notify(f"#{s0} {txt}", sub, tag=f"plan-{s0}")
    elif k == "haber" and PUSH_PREF["push_haber"] and tone in ("iyi", "kötü") and (extra or {}).get("watched"):
        push.notify(f"#{s0} {'olumlu' if tone == 'iyi' else 'olumsuz'} haber", txt, tag=f"haber-{s0}", url=url or "/")
    # Telegram kanalı (şablonlu mesajlar; önemsizler sessiz gelir)
    tags = " ".join("#" + _h(x) for x in it["sym"])
    ex = extra or {}
    chart = None
    lines = {"giris": ex.get("e") or ex.get("lvl"), "stop": ex.get("s") or ex.get("stop"),
             "hedef": ex.get("h") or ex.get("tgt")}
    if tg_chart and k == "bot":
        chart = tg_chart
    elif s0 and k in ("bot", "sinyal", "plan") and (k != "bot" or ex.get("e")):
        chart = {"sym": s0, "title": f"#{s0}  {txt}", "sub": sub, "lines": lines,
                 "pat": ex.get("pat"), "zone": bool(ex.get("zone")), "kart": ex.get("kart"),
                 "odak": ODAK.get(ex.get("setup")), "sig_t": ex.get("sig_t")}
    tk, tr = ex.get("tgk"), ex.get("tgr")
    sym1 = s0 or None
    # kalabalık önleme: aynı hisseye 10 dk içinde ikinci sinyal / 15 dk içinde ikinci plan Telegram'a gitmez
    tekrar = False
    if s0 and k in ("sinyal", "plan"):
        kk = (k, s0)
        tekrar = time.time() - _TG_SON.get(kk, 0) < (600 if k == "sinyal" else 900)
    if k == "sinyal" and (ex.get("golge") or sustur_mu(s0) or ex.get("tg_kalite") or KANAL_MOD == "onay"):
        pass                                     # kurgu gölgede / kapalı / kalite süzgeci: sinyal sadece sitede, Telegram'a gitmez
    elif k == "sinyal" and ex.get("super") and PUSH_PREF.get("tg_super", 1) and tg.ok:
        _TG_SON[("sinyal", s0)] = time.time()
        sig_ = engine.by_id.get(ex.get("sid")) or {}
        if sig_:
            ch_ = None
            if kart and PUSH_PREF.get("tg_kart", 1):
                veri = super_kart_veri(sig_)
                ch_ = {"fn": lambda v=veri: kart.super_kart(v)}
            tg.send(super_tg(sig_), ch_, key=tk, sym=sym1, quiet=False, haber=ex.get("tg_haber"),
                    durum=ex.get("tg_durum"), konu="sinyal", mk=super_dugmeler(sig_))
    elif k in ("bot", "sinyal") and PUSH_PREF["tg_islem"] and not ex.get("tg_skip") and \
            (not (k == "sinyal" and tekrar) or ex.get("setup") == "kirilim") and \
            (k == "bot" or ex.get("sec") or ex.get("conf", 0) >= BOT_CFG.get("tg_min_guven", TG_MIN_CONF)
             or ex.get("setup") == "kirilim"):            # seçili sinyal güven eşiğini (bot ile aynı) süzgeçte geçti
        if k == "sinyal":
            _TG_SON[("sinyal", s0)] = time.time()
        if ex.get("tg_html"):
            html = ex["tg_html"]
        else:
            icon = {"al": "🟢", "sat": "🔴", "kar": "✅", "zarar": "❌", "bilgi": "ℹ️"}.get(tone, "🤖")
            html = f"{icon} <b>{tags}</b> · {_h(txt)}" + (f"\n<i>{_h(sub)}</i>" if sub else "")
        loud = k == "bot" and tone in ("al", "sat", "kar", "zarar") or (k == "sinyal" and ex.get("setup") == "kirilim") or \
            (k == "sinyal" and not PUSH_PREF.get("tg_sessiz", 1) and ex.get("conf", 0) >= 80)
        tg.send(html, chart, key=tk, reply=tr, sym=sym1, quiet=not loud, haber=ex.get("tg_haber"),
                durum=ex.get("tg_durum"), konu="sinyal" if k == "sinyal" else "bot")
    elif k == "plan" and PUSH_PREF["tg_plan"] and not tekrar and not ex.get("tg_skip_plan"):
        _TG_SON[("plan", s0)] = time.time()
        html = (f"👀 <b>PLAN · {tags}</b>\n🎯 {_h(txt)}" + seviye_satiri(lines) + rr_satiri(lines, 1 if tone != "sat" else -1)
                + (f"\n<i>{_h(sub)}</i>" if sub and not lines.get("stop") else ""))
        tg.send(html, chart, sym=sym1, quiet=True, konu="plan")
    elif k == "haber" and tone in ("iyi", "kötü") and ex.get("watched") and not toplu_haber(ex.get("en") or txt) \
            and (cal.session(time.time()) != "closed" or onemli_haber(ex.get("en") or txt)):
        acik = next((p for p in bot.open_positions() if p["sym"] in it["sym"]), None)
        html = (f"📰 <b>{tags} · {'OLUMLU' if tone == 'iyi' else 'OLUMSUZ'} HABER</b>"
                + (" · 💼 açık pozisyon var" if acik else "") + f"\n{_h(txt)}"
                + (f'\n<a href="{_h(url)}">Habere git →</a>' if url else ""))
        if PUSH_PREF["tg_haber"]:
            tg.send(html, sym=sym1, quiet=not acik, haber=ex.get("en") or txt, konu="haber")
        if acik and tone == "kötü" and PUSH_PREF.get("tg_uyari", 1):
            # açık pozisyonda olumsuz haber: işlem mesajına yanıt olarak sesli uyarı
            tg.send(f"🚨 <b>DİKKAT · #{_h(acik['sym'])} açık pozisyonda OLUMSUZ haber</b>\n{_h(txt)}\n"
                    f"🛑 Stop {fp_(acik['stop'])} · bot stopu takip ediyor", sym=acik["sym"], reply=f"p:{acik['id']}",
                    haber=ex.get("en") or txt, konu="bot")
    elif k == "tara" and PUSH_PREF.get("tg_kosan", 1) and (ex.get("news") or (ex.get("pct") or 0) >= 30) \
            and kosan_tg_izin(s0, ex):
        html = (f"🚀 <b>KOŞAN · {tags} {ex.get('pct') or 0:+.0f}%</b>\n{_h(txt.split(': ', 1)[-1] if '(' in txt else '')}"
                + (f"\n📰 {_h(sub)}" if sub and sub != "Haber bulunamadı" else "")
                + (f'\n<a href="{_h(ex["url"])}">Habere git →</a>' if ex.get("url") else ""))
        tg.send(html, sym=sym1, quiet=not ex.get("news"), haber=sub if sub and sub != "Haber bulunamadı" else None,
                konu="kosan")
    elif k == "rapor" and PUSH_PREF["tg_rapor"] and not ex.get("tg_skip"):
        tg.send(ex.get("tg_html") or f"📋 <b>{_h(txt)}</b>\n{_h(sub)}", tg_chart, quiet=True, konu="rapor")


ODAK = {"formasyon": "formasyon", "talep": "talep", "fvg": "fvg", "kanal": "kanal", "fib": "fib", "yapi": "yapi"}


def seviye_satiri(lines):
    e, s_, h = lines.get("giris"), lines.get("stop"), lines.get("hedef")
    if not (e and s_ and h):
        return ""
    return f"\n💵 Giriş <b>{fp_(e)}</b>   🛑 Stop {fp_(s_)}   🎯 Hedef {fp_(h)}"


def guven_bar(c):
    n = max(0, min(10, round((c or 0) / 10)))
    return "▰" * n + "▱" * (10 - n)


TG_MIN_CONF = 70
_TG_SON = {}


def derece(c):
    """Sinyal derecesi: A+ (85+), A (75+), B (65+), C."""
    c = c or 0
    return "A+" if c >= 85 else "A" if c >= 75 else "B" if c >= 65 else "C"


def rr_satiri(lines, d=1):
    """'Risk/ödül 1:2.8 · potansiyel +27.9% · risk -9.3%' satırı."""
    e, s_, h = lines.get("giris"), lines.get("stop"), lines.get("hedef")
    if not (e and s_ and h) or e == s_:
        return ""
    rr = abs(h - e) / abs(e - s_)
    return (f"\n⚖️ R/Ö <b>1:{rr:.1f}</b> · 📈 {d * (h / e - 1) * 100:+.1f}% · 📉 {-abs(e / s_ - 1) * 100:.1f}%")


# ---- Telegram kalite süzgeci: kanala sadece iş gören sinyaller (kalanlar sitede ve gölgede ölçülür)
TG_SCALP = {"itki", "vwap_sek", "fib", "fvg", "poc", "uz_seviye", "uz_kirilim", "uz_vwap"}
TG_SICIL_N = 20
_KSP = {"t": 0.0, "d": {}}


def kurgu_sicil_pct(gun=30):
    """Kurgu → (sonuç sayısı, işlem başı ortalama %) son 30 gün, canlı sinyaller (5 dk önbellek)."""
    if time.time() - _KSP["t"] < 300 and _KSP["d"]:
        return _KSP["d"]
    cut = (datetime.now(ET).date() - timedelta(days=gun)).isoformat()
    by = {}
    sec = BOT_CFG.get("secici", 1)
    for x in engine.signals:
        if sec and not secili_mi(x):
            continue                              # seçici açıkken kurgunun karnesi sadece seçili dilimden çıkar
        if (x.get("day") or "") >= cut and x.get("st") in ("hedef", "stop", "süre") and x.get("r") is not None:
            v = sig_yuzde(x)
            if v is not None:
                by.setdefault(x["setup"], []).append(v)
    _KSP.update(t=time.time(), d={k: (len(v), sum(v) / len(v)) for k, v in by.items()})
    return _KSP["d"]


# ---- Seçici süzgeç: Telegram'a ve bota sadece verinin kazandırdığı dilim gider (kalanlar sitede "izleme")
# Geçmiş test · koşan küçük hisseler (1.156 sinyal): 10:00–13:30 ET arası +0,22R / %45 kazanma, dışı −0,32R.
# Canlı (8–9 Eki): pencere içi +0,03R, dışı −0,72R. Ana liste (büyük hisseler, 14.189 sinyal): hiçbir saat /
# kurgu diliminde artı yok (en iyisi −0,06R); denetçinin AL dedikleri bile −0,43R.
SECICI_KOTU = {"kanal", "fade", "yapi", "gapgo", "sicrama"}


def acilis_dk(t):
    """Sinyal zamanı normal seans açılışından (09:30 ET) kaç dakika sonra."""
    d = datetime.fromtimestamp(t, ET)
    return d.hour * 60 + d.minute - 570


def pencere_tr():
    """Seçici pencerenin TR saatiyle gösterimi: ('17:00', '20:30')."""
    b, s = int(BOT_CFG.get("pencere_bas", 30)), int(BOT_CFG.get("pencere_son", 240))
    a = datetime.now(ET).replace(hour=9, minute=30, second=0, microsecond=0)
    return ((a + timedelta(minutes=b)).astimezone(TR).strftime("%H:%M"),
            (a + timedelta(minutes=s)).astimezone(TR).strftime("%H:%M"))


def secici_neden(sig):
    """None: sinyal seçici süzgeçten geçer (Telegram + bot). Değilse nedeni; sinyal sitede izleme olarak ölçülür."""
    if not BOT_CFG.get("secici", 1):
        return None
    c0 = sig.get("conf0") if sig.get("conf0") is not None else sig.get("conf")
    c0, esik = c0 or 0, int(BOT_CFG.get("min_conf", 55) or 0)
    if not sig.get("runner") and not BOT_CFG.get("ana_liste", 0):
        if OTO.get("ana") and BOT_CFG.get("oto_ayar", 1) and sig.get("ses") == "regular" and ana_dilim(sig) in OTO["ana"]:
            return None if c0 >= esik else f"güven {c0} < eşik {esik}"      # bot verilerle bu dilimi açtı
        return "büyük hisse: bu listede kârlı dilim yok (sitede izleme)"
    b, s = int(BOT_CFG.get("pencere_bas", 30)), int(BOT_CFG.get("pencere_son", 240))
    dk = acilis_dk(sig.get("t") or time.time())
    # pencere sadece normal seansın ortasına uygulanır: öncesi seans ve açılış (ilk dakikalar) her zaman açık
    if sig.get("ses") == "post" or (sig.get("ses") == "regular" and dk >= s):
        t1, t2 = pencere_tr()
        return f"saat penceresi dışında: en iyi dilim {t1}–{t2} TR (normal seans)"
    if sig.get("setup") in secici_kotu() and sig.get("setup") not in (BOT_CFG.get("zorla") or []):
        return f"{sinyal.SETUP_AD.get(sig['setup'], sig['setup'])}: koşan hisselerde zarar ettiren kurgu"
    if c0 < esik:
        return f"güven {c0} < eşik {esik}"
    return None


def secili_mi(sig):
    try:
        return secici_neden(sig) is None
    except Exception:
        return True


# ---- Kendini ayarlayan seçici (otoayar.py): her seans sonunda son 20 günün sonuçlarıyla saat penceresi,
#      zararlı kurgular ve (varsa) büyük hisselerin kârlı dilimleri yeniden belirlenir. Öğrendikleri günlüğe yazılır.
OTO = {"pencere": None, "kotu": sorted(SECICI_KOTU), "ana": [], "t": 0, "gun": None, "rapor": None}
OGREN_GUNLUK = []                                  # [{"t", "tur", "b": başlık, "a": açıklama}] son 40


def secici_kotu():
    k = set(OTO.get("kotu") or SECICI_KOTU) if BOT_CFG.get("oto_ayar", 1) else set(SECICI_KOTU)
    return k - otoayar.KORUNAN                      # kırılım ve onay hiçbir zaman kapanmaz


def ana_dilim(sig):
    return f"{sig.get('setup')}@{otoayar.kova(acilis_dk(sig.get('t') or time.time()))}"


def dk_tr(dk):
    """Açılıştan dakika → TR saati 'HH:MM' (yaz/kış saati farkı otomatik)."""
    a = datetime.now(ET).replace(hour=9, minute=30, second=0, microsecond=0)
    return (a + timedelta(minutes=int(dk))).astimezone(TR).strftime("%H:%M")


def _oto_kayit(s_):
    c_ = s_.get("conf0") if s_.get("conf0") is not None else s_.get("conf")
    return {"dk": acilis_dk(s_["t"]), "setup": s_["setup"], "conf": c_ or 0,
            "r": s_["r"], "day": s_.get("day") or datetime.fromtimestamp(s_["t"], ET).date().isoformat()}


def oto_veri(gun=30):
    """Son ~20 iş günü: koşan hisse (canlı + koşan testi) ve büyük hisse (canlı + geçmiş test) sonuçları, normal seans."""
    cut = time.time() - gun * 86400
    kosan, ana = [], []

    def ok(s_):
        return s_.get("r") is not None and s_.get("st") in ("hedef", "stop", "süre") and s_.get("ses") == "regular" \
            and (s_.get("t") or 0) >= cut and s_.get("setup")
    for s_ in engine.signals:
        if ok(s_) and (s_.get("t") or 0) >= ogrenme.LEARN_SINCE:
            (kosan if s_.get("runner") else ana).append(_oto_kayit(s_))
    for s_ in KT.get("sigs") or []:
        if ok(s_):
            kosan.append(_oto_kayit(s_))
    for s_ in BT.get("sigs") or []:
        if ok(s_) and not s_.get("runner"):
            ana.append(_oto_kayit(s_))
    return kosan, ana


def _dilim_ad(a):
    k_, kv = a.split("@")
    kv = int(kv)
    return f"{sinyal.SETUP_AD.get(k_, k_)} {dk_tr(kv * otoayar.KOVA)}–{dk_tr(kv * otoayar.KOVA + otoayar.KOVA)}"


def oto_calistir(duyur=True):
    """Bir öğrenme turu: hesapla → uygula → günlüğe yaz → değiştiyse Telegram'a duyur."""
    if not BOT_CFG.get("oto_ayar", 1) or not BOT_CFG.get("secici", 1):
        return []
    kosan, ana = oto_veri()
    durum = {"pencere": [int(BOT_CFG.get("pencere_bas", 30)), int(BOT_CFG.get("pencere_son", 240))],
             "kotu": sorted(secici_kotu()), "ana": list(OTO.get("ana") or [])}
    yeni, olaylar, rapor = otoayar.ogren(kosan, ana, durum, int(BOT_CFG.get("min_conf", 55) or 0),
                                         sinama=bool(BOT_CFG.get("oto_sinama", 1)))
    satir = []
    for tur, d in olaylar:
        if tur == "pencere":
            h_ = d.get("hedef") or d["yeni"]
            satir.append((tur, f"Sinyal saatini {dk_tr(d['eski'][0])}–{dk_tr(d['eski'][1])} yerine "
                               f"{dk_tr(d['yeni'][0])}–{dk_tr(d['yeni'][1])} yaptı",
                          f"Son 20 günün en iyi dilimi {dk_tr(h_[0])}–{dk_tr(h_[1])}"
                          + ("; kenarlar günde en fazla 30 dk kayar" if tuple(h_) != tuple(d["yeni"]) else "")))
        elif tur == "sinama":
            satir.append((tur, "Saat değişikliğini sınamada reddetti", d["neden"]))
        elif tur == "kurgu":
            ad = sinyal.SETUP_AD.get(d["k"], d["k"])
            satir.append((tur, f"{ad} kurgusunu {'kapattı' if d['tur'] == 'kapat' else 'yeniden açtı'}",
                          f"Seçili saatte {d['n']} sonuç, işlem başı {_r_(d['avg'])}"))
        else:
            satir.append((tur, f"Büyük hisselerde {_dilim_ad(d['a'])} dilimini {'açtı' if d['tur'] == 'ac' else 'kapattı'}",
                          f"{d['n']} sonuç, işlem başı {_r_(d['avg'])}, günlerin %{round(d['arti_gun'] * 100)}'inde artı"))
    if not satir:
        t1, t2 = pencere_tr()
        satir.append(("kontrol", "Ayarları gözden geçirdi, değişiklik gerekmedi",
                      f"Sinyal saati {t1}–{t2} hâlâ en iyisi; {len(kosan)} koşan, {len(ana)} büyük hisse sonucu tarandı"))
    now = int(time.time())
    BOT_CFG["pencere_bas"], BOT_CFG["pencere_son"] = int(yeni["pencere"][0]), int(yeni["pencere"][1])
    OTO.update(pencere=yeni["pencere"], kotu=yeni["kotu"], ana=yeni["ana"], t=now,
               gun=datetime.now(ET).date().isoformat(), rapor=rapor)
    for tur, b_, a_ in satir:
        OGREN_GUNLUK.append({"t": now, "tur": tur, "b": b_, "a": a_})
    del OGREN_GUNLUK[:-40]
    backup.data["oto"] = {k: OTO[k] for k in ("pencere", "kotu", "ana", "t", "gun")}
    backup.data["ogren_gunluk"] = OGREN_GUNLUK[-40:]
    _ayar_kaydet()
    _SST["t"] = 0
    _SEK["v"] = None
    _KSP["t"] = 0
    KESICI["t"] = 0
    try:
        engine.ver += 1
    except Exception:
        pass
    degisti = [x for x in satir if x[0] != "kontrol"]
    if degisti:
        feed_add("bot", "", "🧠 Bot kendini ayarladı", sub=" · ".join(b_ for _, b_, _ in degisti)[:300], tone="bilgi",
                 extra={"tg_skip": 1})
        if duyur and tg.ok and PUSH_PREF.get("tg_rapor", 1):
            t1, t2 = pencere_tr()
            tg.send("🧠 <b>Bot kendini ayarladı</b>\n" + "\n".join(f"• <b>{_h(b_)}</b>\n   <i>{_h(a_)}</i>" for _, b_, a_ in degisti)
                    + f"\n\n🎯 Sinyal saatleri: <b>{t1}–{t2}</b>\n<i>Son 20 günün sonuçlarına bakar; az örnekle karar vermez.</i>",
                    quiet=True, konu="rapor")
    log.info("Öğrenme turu: %s", "; ".join(b_ for _, b_, _ in satir))
    return satir


def ogren_tg():
    t1, t2 = pencere_tr()
    out = [f"🧠 <b>Bot ne öğrendi</b>", f"🎯 Sinyal saatleri: <b>{t1}–{t2}</b>"
           + ("" if BOT_CFG.get("oto_ayar", 1) else " <i>(kendini ayarlama kapalı)</i>")]
    kt_ = sorted(secici_kotu())
    if kt_:
        out.append("⛔ Kapalı kurgular: " + _h(", ".join(sinyal.SETUP_AD.get(k, k) for k in kt_)))
    out.append("🏦 Büyük hisseler: " + (_h(", ".join(_dilim_ad(a) for a in OTO.get("ana") or [])) if OTO.get("ana")
                                        else "kârlı dilim yok, sadece izleniyor"))
    if OGREN_GUNLUK:
        out.append("")
        for x in OGREN_GUNLUK[-6:][::-1]:
            out.append(f"• <b>{_h(x['b'])}</b> <i>({datetime.fromtimestamp(x['t'], TR).strftime('%d.%m')})</i>\n   {_h(x['a'])}")
    else:
        out.append("\n<i>İlk öğrenme turu bugün seans kapanınca (23:15 civarı) yapılacak.</i>")
    return "\n".join(out)


async def oto_loop():
    """Hafta içi, normal seans kapandıktan sonra (16:15 ET) günde bir öğrenme turu."""
    await asyncio.sleep(300)
    while True:
        try:
            n_ = datetime.now(ET)
            if BOT_CFG.get("oto_ayar", 1) and n_.weekday() < 5 and n_.hour * 60 + n_.minute >= 16 * 60 + 15 \
                    and OTO.get("gun") != n_.date().isoformat() and not BT.get("running") and not KT.get("running"):
                oto_calistir()
        except Exception as e:
            log.warning("Öğrenme turu hatası: %s", e)
        await asyncio.sleep(300)


def tg_kalite(sig):
    """None: Telegram'a gidebilir. Değilse nedeni (sinyal sitede kalır, sicile girmez)."""
    if sig.get("sym") in planmod.HARIC:
        return "kaldıraçlı fon / ETF"
    sn_ = secici_neden(sig)
    if sn_:
        return sn_
    vet_ = [v.get("n") for v in ((sig.get("den") or {}).get("mod") or {}).values() if v.get("k") == "veto"]
    if vet_ and BOT_CFG.get("secici", 1):
        return "denetçi VETO: " + str(vet_[0] or "")[:90]
    if not BOT_CFG.get("tg_kalite", 1) or sig.get("super"):
        return None
    e, h = sig.get("e"), sig.get("h")
    mh = float(BOT_CFG.get("tg_min_hedef", 2.0) or 0)
    if e and h and mh and abs(h / e - 1) * 100 < mh:
        return f"hedef çok yakın (%{abs(h / e - 1) * 100:.1f} < %{mh:g})"
    buyuk = sig["sym"] not in scanner.runners and not sig.get("runner")
    if buyuk and sig["setup"] in TG_SCALP:
        return "büyük hissede scalp sinyali"
    if sig["setup"] in (BOT_CFG.get("zorla") or []):
        return None
    n, avg = kurgu_sicil_pct().get(sig["setup"], (0, None))
    if n >= TG_SICIL_N and avg is not None and avg < 0:
        return f"kurgunun son 30 gün sonucu eksi ({avg:+.2f}%, {n} sinyal)"
    return None


def tg_kalite_kaydet(sig):
    try:
        n_ = tg_kalite(sig)
    except Exception:
        n_ = None
    if n_:
        sig["tg_yok"] = n_
    return n_


def feed_signal(sig):
    try:
        o_ = akis_ozet(sig["sym"])
        if o_:
            sig["akis"] = o_
        if isinstance(sig.get("f"), dict):
            sig["f"]["akis"] = akis_kova(o_)
    except Exception:
        pass
    d = "AL" if sig["dir"] > 0 else "SAT"
    ad = sinyal.SETUP_AD.get(sig["setup"], sig["setup"])
    try:
        if BOT_CFG.get("secici", 1) and not _SEEDING[0] and time.time() - (sig.get("created") or sig["t"]) < 300 \
                and not tg_kalite(sig) and not kesici_golge(sig["setup"]):
            push.notify_z(f"🎯 Seçili sinyal · #{sig['sym']}", f"{ad} · giriş {fp_(sig['e'])} · hedef {fp_(sig['h'])} · stop {fp_(sig['s'])}",
                          tag=f"sec-{sig['sym']}", url=f"/?s={sig['sym']}")
    except Exception:
        pass
    feed_add("sinyal", sig["sym"], f"{d} sinyali: {ad}",
             sub=f"giriş {fp_(sig['e'])}   stop {fp_(sig['s'])}   hedef {fp_(sig['h'])}   güven {sig['conf']}",
             tone="al" if sig["dir"] > 0 else "sat", t=sig.get("created") or sig["t"], key=f"s:{sig['id']}",
             extra={"conf": sig["conf"], "e": sig["e"], "s": sig["s"], "h": sig["h"], "tgk": f"s:{sig['id']}",
                    "tg_html": sinyal_tg(sig, d, ad), "tg_durum": "⏳ Takipte", "kart": kart_bilgi(sig, ad),
                    "setup": sig["setup"], "sig_t": sig["t"], "super": 1 if sig.get("super") else 0, "sid": sig["id"],
                    "golge": 1 if (kesici_golge(sig["setup"]) or sig["setup"] in (BOT_CFG.get("kapali") or [])) else 0,
                    "tg_kalite": tg_kalite_kaydet(sig), "sec": 1 if (BOT_CFG.get("secici", 1) and secili_mi(sig)) else 0,
                    **({"tgr": f"k:{sig['plan']}"} if sig.get("plan") else {}),
                    "tg_haber": ((scanner.runners.get(sig["sym"]) or {}).get("news") or {}).get("headline")})


_UYARI = ("risk", "SEC", "manipülasyon", "dikkat", "kayma", "zayıf", "ters", "geç")


def kart_bilgi(sig, ad, etiket=None, alt=None):
    """Telegram resminin üstündeki sinyal kartı."""
    e, s_, h, d = sig["e"], sig["s"], sig["h"], sig["dir"]
    n = (scanner.runners.get(sig["sym"]) or {}).get("news") or {}
    return {"yon": d, "sym": sig["sym"], "ad": ad, "conf": sig.get("conf"), "etiket": etiket,
            "alt": alt or (tr_or(n.get("headline")) or "")[:70] or ", ".join((sig.get("why") or [])[:1])[:70],
            "rr": f"1:{abs(h - e) / abs(e - s_):.1f}" if e and s_ and e != s_ else None,
            "pot": f"{d * (h / e - 1) * 100:+.1f}%" if e and h else None,
            "risk": f"{-abs(e / s_ - 1) * 100:.1f}%" if e and s_ else None}


def sinyal_tg(sig, d, ad):
    """Telegram v4 sinyal mesajı: başlık · seviye merdiveni · güven/denetçi · ayrıntılar katlanır alıntıda."""
    sym = sig["sym"]
    hed = sig.get("hedefler") or [sig["h"]]
    den = sig.get("den")
    rozet = None
    neden_ = ""
    if den:
        rozet = {"AL": "🟢 AL", "BEKLE": "🟡 BEKLE", "PAS": "🔴 PAS"}.get(den["karar"], den["karar"])
        neden_ = den["neden"]
        if sig.get("setup") == "kirilim" and den["karar"] != "AL" and \
                not any(v.get("k") == "veto" for v in (den.get("mod") or {}).values()):
            rozet, neden_ = "🟢 AL", "kırılım onayı (hacim + mum kapanışı) alındı, veto yok"
        elif den["karar"] == "PAS" and secili_mi(sig) and BOT_CFG.get("secici", 1) and \
                not any(v.get("k") == "veto" for v in (den.get("mod") or {}).values()):
            rozet, neden_ = "🟡 TEMKİNLİ", "seçili saat diliminde; denetçi temkinli, bot yarım lotla girer"
    if sig.get("setup") == "kirilim":
        p = next((q for q in list(PLAN.planlar.values()) + PLAN.gecmis[-80:] if q["id"] == sig.get("plan")), None) or {}
        out = [f"✅ <b>KIRILDI{' (RETEST)' if sig.get('plan_tip') == 'retest' else ''} · #{_h(sym)}</b>  <code>{fk(sig['e'])}</code>"]
        alt = []
        if p.get("vr"):
            alt.append(f"Hacim <b>{str(p['vr']).replace('.', ',')}×</b>")
        if p.get("ust") is not None:
            alt.append(f"mum tepesine %{p['ust']} yakın kapandı")
        if sig.get("plan_kanal"):
            alt.append("📣 kanal seviyesi")
        if p.get("liste"):
            alt.append("☀️ Günün Listesi")
        if alt:
            out.append(" · ".join(alt))
    else:
        out = [f"{'🟢' if d == 'AL' else '🔴'} <b>{d} · #{_h(sym)}</b> · {_h(ad)}  <code>{fk(sig['e'])}</code>"]
    out.append("")
    out.append(tg_seviyeler(sig["e"], sig["s"], hed))
    out.append(f"🔥 Güven <b>{sig['conf']}</b> · {derece(sig['conf'])}" + (f" · 🧭 Denetçi <b>{rozet}</b>" if rozet else ""))
    ak_ = sig.get("akis")
    if ak_:
        out.append(f"📊 Alım baskısı <b>%{ak_['pct']}</b> · son {ak_['dk']} dk · {ak_['et']}")
    det = []
    if neden_:
        det.append("🧭 " + _h(neden_[:160]))
    if den:
        det += denetci.tg_satirlari(den)[:6]
    else:
        why = [w for w in (sig.get("why") or []) if not w.startswith("Öğren")]
        det += ["✅ " + _h(w[:140]) for w in why if not any(u in w for u in _UYARI)][:3]
        det += ["⚠️ " + _h(w[:140]) for w in why if any(u in w for u in _UYARI)][:2]
    if det:
        sec, uz = [], 0
        for x in det:
            if uz + len(x) > 560:
                break
            sec.append(x)
            uz += len(x) + 1
        blok = "\n".join(sec)
        out.append("<blockquote expandable>" + blok + "</blockquote>")
    n = (scanner.runners.get(sym) or {}).get("news") or {}
    if n.get("url"):
        out.append(f'📰 <a href="{_h(n["url"])}">{_h((tr_or(n.get("headline")) or "Habere git")[:100])}</a>')
    return "\n".join(x for x in out if x is not None)


def _pos_of(sym, open_=None, sig=None):
    ps = [p for p in bot.positions if p["sym"] == sym and (sig is None or p.get("sig") == sig)]
    if open_ is True:
        ps = [p for p in ps if p["st"] in botmod.OPEN_ST]
    elif open_ is False:
        ps = [p for p in ps if p["st"] == "kapandı"]
    return max(ps, key=lambda p: p.get("xt") or p.get("opened") or 0) if ps else None


_RX_FILL = re.compile(r"Giriş doldu: ([\d.]+) adet @ ([\d.]+)")
_RX_CLOSE = re.compile(r"Kapandı \(([^)]+)\): ([+-][\d.]+) \$ · ([+-][\d.]+)R")


def feed_bot_note(typ, msg, sym, t):
    if typ == "dolum":
        m = _RX_FILL.search(msg)
        pos = next((p for p in bot.positions if p["sym"] == sym and p["st"] in botmod.OPEN_ST), None)
        side = "Açığa sattım" if pos and pos["dir"] < 0 else "İçerdeyim"
        txt = f"{side}: {fp_(float(m.group(2)))} $'dan {float(m.group(1)):g} adet" if m else f"{side}"
        sub = f"stop {fp_(pos['stop'])}   hedef {fp_(pos['target'])}" if pos else ""
        ex = None
        if pos:
            e_ = pos.get("entry") or pos.get("plan")
            cap = bot.capital()
            ex = {"e": e_, "s": pos["stop"], "h": pos["target"], "tgk": f"p:{pos['id']}", "tgr": f"s:{pos.get('sig')}",
                  "setup": pos["setup"], "sig_t": pos.get("et") or pos.get("opened"),
                  "kart": kart_bilgi({"sym": sym, "e": e_, "s": pos["stop"], "h": pos["target"], "dir": pos["dir"],
                                      "conf": pos.get("conf")}, sinyal.SETUP_AD.get(pos["setup"], pos["setup"]),
                                     etiket="BOT", alt=f"Bot içerde: {pos['qty']:g} adet × {fp_(e_)}"),
                  "tg_html": (f"🤖 <b>BOT {'GİRDİ' if pos['dir'] > 0 else 'AÇIĞA SATTI'} · #{_h(sym)}</b>  "
                              f"<code>{fk(e_)}</code> × {pos['qty']:g} adet\n"
                              f"<i>{_h(sinyal.SETUP_AD.get(pos['setup'], pos['setup']))} · ≈ {abs(pos['qty']) * (e_ or 0):.0f} $ · "
                              f"risk {abs((e_ or 0) - pos['stop']) * abs(pos['qty']):.2f} $</i>\n\n".replace(".", ",")
                              + tg_seviyeler(e_, pos["stop"], [pos["target"]])
                              + f"\n🧪 Çıkış: <b>{_h(pos.get('cikis') or 'B')} · {_h(LAB_AD.get(pos.get('cikis') or 'B', ''))}</b>"
                              + f"\n💼 Para {cap[0]:.0f} $ · boşta {cap[2]:.0f} $")}
        feed_add("bot", sym, txt, sub=sub, tone="al" if not pos or pos["dir"] > 0 else "sat", t=t, extra=ex)
    elif typ == "kapandı":
        m = _RX_CLOSE.search(msg)
        if m:
            why, usd, r = m.group(1), float(m.group(2)), float(m.group(3))
            head = {"hedef": "Hedef geldi", "stop": "Stop oldu", "kâr koruma": "Başa başta çıktım",
                    "iz süren stop": "Kârı aldım (iz süren stop)", "seans sonu": "Seans bitti, kapattım",
                    "yer açma": "Güçlü sinyale yer açtım"}.get(why, "Kapattım")
            pos = _pos_of(sym, open_=False)
            sub = ""
            if pos and pos.get("entry") and pos.get("exit"):
                dk = int(((pos.get("xt") or t) - (pos.get("et") or pos["opened"])) // 60)
                sub = (f"giriş {fp_(pos['entry'])} → çıkış {fp_(pos['exit'])}   "
                       f"{(pos['exit'] / pos['entry'] - 1) * 100 * pos['dir']:+.1f}%   {dk} dk sürdü")
                sub_tg = (f"giriş {fk(pos['entry'])} → çıkış {fk(pos['exit'])} · "
                          f"{fy((pos['exit'] / pos['entry'] - 1) * 100 * pos['dir'])} · {dk} dk")
            else:
                sub_tg = ""
            pc_ = (pos or {}).get("pct")
            if pc_ is None and pos and pos.get("entry") and pos.get("exit"):
                pc_ = pos["dir"] * (pos["exit"] / pos["entry"] - 1) * 100
            rt = _p_(pc_) if pc_ is not None else f"{r:+.2f}R".replace(".", ",").replace("-", "−")
            ut = f"{usd:+.2f} $".replace(".", ",").replace("-", "−")
            html = (f"🏁 <b>#{_h(sym)} kapandı · {rt}</b>  {'🟢' if usd > 0 else '🔴'} <b>{ut}</b>\n"
                    f"<i>{_h(head)}" + (f" · {_h(sub_tg)}" if sub_tg else "") + "</i>"
                    + (f"\n🧪 Çıkış kuralı: {_h(pos.get('cikis') or 'B')} · {_h(LAB_AD.get(pos.get('cikis') or 'B', ''))}" if pos else ""))
            td = bot.today_closed()
            seri = kazanc_serisi()
            if usd > 0 and seri >= 2:
                html += f"\n🔥 Seri: <b>{seri} kazanç</b> üst üste"
            if usd <= 0 and pos and pos.get("lesson"):
                html += f"\n<blockquote>📚 {_h(pos['lesson'][:300])}</blockquote>"
            html += f"\n📅 Bugün: {len(td)} işlem · " + f"{sum(p['pnl'] for p in td):+.2f} $".replace(".", ",").replace("-", "−")
            ex = {"tg_html": html}
            if pos:
                ex["tgr"] = f"p:{pos['id']}"
            if kart and usd > 0 and PUSH_PREF.get("tg_kart", 1):
                dk_ = int(((pos.get("xt") or t) - (pos.get("et") or pos["opened"])) // 60) if pos else None
                ps_ = pos or {}
                rk_ = abs((ps_.get("entry") or 0) - (ps_.get("init_stop") or 0))
                veri = {"sym": sym, "ad": sinyal.SETUP_AD.get(ps_.get("setup"), "")[:28], "r": r, "usd": usd, "pct": pc_,
                        "giris": ps_.get("entry"), "cikis": ps_.get("exit"), "dk": dk_,
                        "seri": seri if seri >= 2 else 0, "stop": ps_.get("init_stop"),
                        "hedefler": [ps_["entry"] + ps_["dir"] * i * rk_ for i in (1, 2, 3)] if rk_ and ps_.get("dir", 1) > 0 else None,
                        "kural": LAB_AD.get(ps_.get("cikis") or "B", ""),
                        "etiket": "HEDEF" if why == "hedef" else "KÂR ALINDI"}
                ex["chart"] = {"fn": lambda v=veri: kart.sonuc_kart(v)}
            feed_add("bot", sym, f"{head}: {rt} ({usd:+.2f} $)".replace(".", ","), sub=sub, tone="kar" if usd > 0 else "zarar", t=t,
                     extra=ex)
        else:
            feed_add("bot", sym, msg, tone="bilgi", t=t)
    elif typ == "yer":
        pos = _pos_of(sym, open_=True)
        ex = {"tg_html": f"🔄 <b>YER AÇMA · #{_h(sym)}</b>\n{_h(msg)}"}
        if pos:
            ex["tgr"] = f"p:{pos['id']}"
        feed_add("bot", sym, "Güçlü sinyale yer açmak için kapatılıyor", sub=msg, tone="bilgi", t=t, extra=ex)
    elif typ == "yarım":
        pos = _pos_of(sym, open_=True)
        m = re.search(r"([+-][\d.]+) \$ cebe", msg)
        ex = {"tg_html": (f"🎯 <b>K1 · YARISI SATILDI · #{_h(sym)}</b>\n"
                          + (f"<b>{_h(m.group(1).replace('.', ','))} $</b> cebe · " if m else "")
                          + "stop maliyete çekildi, bu işlem artık zarar yazmaz")}
        if pos:
            ex["tgr"] = f"p:{pos['id']}"
        feed_add("bot", sym, f"Yarısını sattım: {m.group(1) if m else ''} $ cebe" if m else "Yarısını sattım",
                 sub="Kalan kısım için stop girişte; bu işlem artık zarar yazmaz", tone="bilgi", t=t, extra=ex)
    elif typ in ("koruma", "iz"):
        pos = _pos_of(sym, open_=True)
        t1 = "Stop girişe çekildi, bu işlem artık zarar yazmaz" if typ == "koruma" else "Kâr büyüyor, stop arkadan takip ediyor"
        ex = {"tg_html": f"🛡 <b>#{_h(sym)}</b> · {_h(t1)}" + (f"\n🔴 Yeni stop <code>{fk(pos['stop'])}</code>" if pos else "")}
        if pos:
            ex["tgr"] = f"p:{pos['id']}"
        feed_add("bot", sym, t1, tone="bilgi", t=t, extra=ex)
    elif typ in ("hata", "uyarı"):
        feed_add("bot", sym, msg, tone="zarar", t=t)
    elif typ in ("bekle", "onay"):
        bas = "🟡 <b>BEKLE" if typ == "bekle" else "🟢 <b>ONAY GELDİ"
        govde = msg.split(" — ", 1)[-1]
        feed_add("bot", sym, govde, tone="bilgi", t=t,
                 extra={"tg_html": f"{bas} · #{_h(sym or '')}</b>\n{_h(govde)}"})


async def news_loop():
    """Tüm piyasanın Benzinga haber akışı (Alpaca, ücretsiz): her yeni başlık akışa düşer."""
    first = True
    async with httpx.AsyncClient(timeout=15, headers=alpaca_headers()) as c:
        while True:
            try:
                if ALPACA_KEY and ALPACA_SECRET:
                    r = await c.get("https://data.alpaca.markets/v1beta1/news",
                                    params={"limit": 50, "sort": "desc"})
                    if r.status_code == 200:
                        items = r.json().get("news") or []
                        try:
                            HB.benzinga(items, _iso_epoch)
                        except Exception as e:
                            log.debug("Haberci (Benzinga) hatası: %s", e)
                        yeni_ = [n.get("headline") for n in items if n.get("headline") and f"n:{n.get('id')}" not in FEED_KEYS
                                 and time.time() - _iso_epoch(n.get("created_at", "")) < 6 * 3600
                                 and any(x in scanner.runners or x in SYMBOLS for x in (n.get("symbols") or []))]
                        if yeni_:
                            try:
                                await tg.ceviri_toplu(yeni_)
                            except Exception as e:
                                log.debug("Haber çevirisi hatası: %s", e)
                        for n in reversed(items):
                            syms = [x for x in (n.get("symbols") or []) if tarayici.SYM_RE.match(x)][:4]
                            if not syms:
                                continue
                            kind, word = tarayici.haber_turu(n.get("headline", ""))
                            watched = [x for x in syms if x in scanner.runners or x in SYMBOLS]
                            ai = next(((scanner.runners[x].get("ai") or {}) for x in syms if x in scanner.runners
                                       and scanner.runners[x].get("ai_h") == n.get("headline")), {})
                            tr_ = tg.tr_cache.get(n.get("headline", "")) or {}
                            feed_add("haber", syms, tr_.get("tr") or n.get("headline", ""), sub=n.get("source", ""),
                                     tone=kind, t=_iso_epoch(n.get("created_at", "")), url=n.get("url", ""),
                                     key=f"n:{n.get('id')}",
                                     extra={"word": word, "watched": bool(watched), "ai": ai or None,
                                            "oz": (tr_.get("ozet") or n.get("summary") or "")[:170],
                                            **({"en": n.get("headline", "")} if tr_.get("tr") else {})})
                        # haber düşen izlenmeyen hisse: fiyat tepki verdiyse hemen koşanlara al
                        try:
                            yeni = await scanner.haber_tara(items, cal.session(time.time()))
                            if yeni:
                                kosan_eklendi(set(yeni))
                        except Exception as e:
                            log.debug("Haber taraması hatası: %s", e)
            except Exception as e:
                log.debug("Haber akışı hatası: %s", e)
            first = False
            await asyncio.sleep(20 if cal.session(time.time()) != "closed" else 180)


HB_SON = {}                  # sym -> son haber bildirimi (aynı hisseye 30 dk'da bir)
HB_ARA = int(os.getenv("HABER_ARA_DK", "30")) * 60
HB_ACIK = os.getenv("HABER_BILDIRIM", "1") == "1"


async def _hb_fiyat(c, syms):
    """Alpaca anlık görüntü: sym -> (fiyat, günlük % değişim). Piyasa öncesinde dünkü kapanışa göre."""
    out = {}
    if not syms or not ALPACA_KEY:
        return out
    try:
        r = await c.get("https://data.alpaca.markets/v2/stocks/snapshots",
                        params={"symbols": ",".join(sorted(syms)), "feed": "iex"}, headers=alpaca_headers())
        if r.status_code != 200:
            return out
        bugun = datetime.now(ET).date().isoformat()
        for sym, sn in (r.json() or {}).items():
            sn = sn or {}
            px = ((sn.get("latestTrade") or {}).get("p")) or ((sn.get("minuteBar") or {}).get("c"))
            db, pb = sn.get("dailyBar") or {}, sn.get("prevDailyBar") or {}
            ref = pb.get("c") if str(db.get("t", ""))[:10] == bugun else db.get("c")
            if px and ref:
                out[sym] = (float(px), (float(px) / float(ref) - 1) * 100)
    except Exception as e:
        log.debug("Haberci fiyat hatası: %s", e)
    return out


async def haberci_loop():
    """Basın bültenleri + SEC 8-K + Benzinga: hisseyi yükseltebilecek haber gelir gelmez Telegram bildirimi."""
    tur = 0
    async with httpx.AsyncClient(timeout=15, follow_redirects=True) as c:   # Alpaca anahtarı sadece Alpaca isteğine gider
        while True:
            ses = cal.session(time.time())
            try:
                await HB.tara(c, sec_de=(tur % 2 == 0))
                tur += 1
                aday = HB.al()
                if aday and HB_ACIK:
                    now = time.time()
                    aday = [a for a in aday if now - HB_SON.get(a["sym"], 0) >= HB_ARA and not toplu_haber(a["baslik"])]
                    fiyat = await _hb_fiyat(c, {a["sym"] for a in aday})
                    for a in aday:
                        sym = a["sym"]
                        if now - HB_SON.get(sym, 0) < HB_ARA:
                            continue                       # aynı haber başka kaynaktan da geldi
                        px, pct = fiyat.get(sym, (None, None))
                        if a["seviye"] < 2 and (pct is None or pct < haberci.ORTA_MIN_PCT):
                            continue                       # orta haber: fiyat tepki vermiyorsa sessiz
                        if ses == "closed" and not onemli_haber(a["baslik"]):
                            continue                       # gece / hafta sonu: sadece çok önemli haber
                        HB_SON[sym] = now
                        try:
                            await asyncio.wait_for(tg.ceviri_toplu([a["baslik"]]), 8)
                        except Exception:
                            pass
                        tr_ = tg.tr_cache.get(a["baslik"]) or {}
                        fs = f"${px:.2f} ({pct:+.1f}%)" if px else "—"
                        ikon_ = "🚀" if a["seviye"] == 2 else "📈"
                        html = (f"{ikon_} <b>HABER · #{_h(sym)}</b>\n"
                                f"<b>{_h(a['tur'])}</b> · Fiyat: {_h(fs)}\n\n"
                                f"{_h(tr_.get('tr') or a['baslik'])}"
                                + (f"\n<i>{_h(tr_['ozet'])}</i>" if tr_.get("ozet") else "")
                                + (f'\n\n<a href="{_h(a["url"])}">Habere git</a>' if a.get("url") else ""))
                        tg.send(html, sym=sym)
                        feed_add("haber", [sym], tr_.get("tr") or a["baslik"], tone="iyi", t=a["t"],
                                 url=a.get("url", ""), key=f"hb:{a['k']}",
                                 extra={"word": a["tur"], "watched": True})
                        try:
                            scanner.recent_news_syms[sym] = now
                        except Exception:
                            pass
                    for k_ in [k_ for k_, v_ in HB_SON.items() if now - v_ > 86400]:
                        HB_SON.pop(k_, None)
            except Exception as e:
                log.debug("Haberci hatası: %s", e)
            await asyncio.sleep(30 if ses != "closed" else 120)


def _iso_epoch(s):
    try:
        return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())
    except Exception:
        return int(time.time())


def feed_seed():
    """Yeniden başlamada akışı bugünkü sinyal ve bot kayıtlarından doldur."""
    today = datetime.now(ET).date().isoformat()
    evs = []
    for sig in engine.signals[-300:]:
        if sig.get("day") == today:
            evs.append((sig.get("created") or sig["t"], "s", sig))
    for j in bot.journal[-600:]:
        if j.get("day") == today and j.get("typ") in ("dolum", "kapandı", "koruma", "iz", "yarım"):
            evs.append((j["t"], "b", j))
    _SEEDING[0] = True
    try:
        for t, kind, o in sorted(evs, key=lambda e: e[0])[-150:]:
            if kind == "s":
                feed_signal(o)
            else:
                feed_bot_note(o["typ"], o["msg"], o["sym"], o["t"])
    finally:
        _SEEDING[0] = False
    feed_pending.clear()


# ----------------------------------------------------------------- tarayıcı
class Client:
    def __init__(self, ws):
        self.ws = ws
        self.sym = None
        self.ver = -1
        self.snap = -1
        self.wl = {}
        self.sigv = -1
        self.botv = -1
        self.scanv = -1
        self.admin = True           # ws_endpoint gerçek rolü yazar
        self.son_istek = {}         # ziyaretçi istek sınırları (analiz / yeni hisse)
        self.lock = asyncio.Lock()

    async def send(self, obj):
        async with self.lock:
            await self.ws.send_text(json.dumps(obj, separators=(",", ":")))


clients = set()


async def send_snap(cl):
    sym = cl.sym
    cl.ver = store.ver.get(sym, 0)
    cl.snap = store.snap_ver.get(sym, 0)
    bars = snapshot_bars(sym)
    since = bars[0][0] if bars else 0
    await cl.send({"type": "snap", "sym": sym, "bars": bars, "i": summary(sym),
                   "sigs": engine.for_symbol(sym, since), "lv": levels(sym)})


_LEARN = {"t": 0, "d": None}


def learn_yuku():
    """Sitenin öğrenme / karne verisi: ağır hesaplar (strateji, plan karnesi, kesici, laboratuvar…) 20 sn önbellekte.
    Render'ın küçük makinesinde her sinyal değişiminde yeniden hesaplamak olay döngüsünü kilitliyordu
    (Telegram düğmeleri ve site geç açılıyordu)."""
    if _LEARN["d"] is not None and time.time() - _LEARN["t"] < 20:
        return _LEARN["d"]
    _LEARN["d"] = {"ins": learner.insights(), "groups": learner.group_rows(), "cmp": compare_rows(),
                             "saat": saat_tablosu(), "dis": dis.karne(),
                             "den": DEN["karne"], "perf": denetci.performans(bot.positions), "strat": strateji_ozet(), "super": super_ozet(),
                             "kosan": {k: KT[k] for k in ("sum", "t", "running", "prog", "hata", "istek")},
                             "sicrama": golge_kurgu("sicrama"), "plan": plan_ozet(), "kesici": kesici_ozet(), "rp": rp_ozet(),
                             "liste": liste_ozet(), "lab": lab_ozet(),
                             "yz": {"durum": YZM.durum, "kalan": YZM.kalan(), "gunluk": yzmod.GUNLUK, "karne": yz_karne(),
                                    "yetki": BOT_CFG.get("yz_yetki", 1), "aktif": yz_yetki(), "hazir": YZM.hazir,
                                    "ders": YZM.ders, "hata": YZM.son_hata, "arama": YZM.arama,
                                    "cevapsiz": dict(sorted(YZM.hata_say.items(), key=lambda kv: -kv[1])[:4]),
                                    "model": next((m for m, _ in sorted(YZM.basari.items(), key=lambda kv: -kv[1])), None)},
                             "bt": {k: BT[k] for k in ("sum", "t", "running", "bekliyor", "prog", "hata")}}
    _LEARN["t"] = time.time()
    return _LEARN["d"]


_ZL = {"kaynak": None, "d": None}


def ziyaretci_learn(L):
    """Ziyaretçiye giden öğrenme verisi: kanal adları gizli (önbellekli)."""
    if _ZL["kaynak"] is L and _ZL["d"] is not None:
        return _ZL["d"]
    d = dict(L)
    try:
        ds = json.loads(json.dumps(d.get("dis") or {}, default=str))
        adlar = {}
        for grup in ("kanallar", "son"):
            for x in ds.get(grup) or []:
                if isinstance(x, dict) and isinstance(x.get("kanal"), str):
                    x["kanal"] = adlar.setdefault(x["kanal"].lstrip("@").lower(), f"Kanal {len(adlar) + 1}")
        d["dis"] = ds
        pl = dict(d.get("plan") or {})
        pl["aktif"] = [dict(a, kanal=("kanal" if a.get("kanal") else None)) for a in pl.get("aktif") or []]
        pl["son"] = [dict(a, kanal=("kanal" if a.get("kanal") else None)) for a in pl.get("son") or []]
        d["plan"] = pl
        y = dict(d.get("yz") or {})
        y.pop("hata", None)
        d["yz"] = y
    except Exception as e:
        log.debug("Ziyaretçi verisi hazırlanamadı: %s", e)
    _ZL.update(kaynak=L, d=d)
    return d


_RX_KANAL = re.compile(r"@[\w.]+ kanalından")


def ziyaretci_sig(x):
    """Ziyaretçiye giden sinyal: kanal adı yok."""
    if not x.get("plan_kanal") and not any("kanalından" in str(w) for w in (x.get("why") or [])):
        return x
    y = dict(x)
    if y.get("plan_kanal"):
        y["plan_kanal"] = "kanal"
    y["why"] = [_RX_KANAL.sub("takip edilen bir kanaldan", str(w)) for w in (x.get("why") or [])]
    return y


_SEK = {"v": None, "d": []}


def secili_isaretle(lst):
    """Listeye son seçili sinyalleri de ekle (seyrek oldukları için kaybolmasınlar) ve her birine sec=1/0 yaz."""
    ids = {x["id"] for x in lst}
    if _SEK.get("v") != (engine.ver, len(engine.signals)):
        _SEK.update(v=(engine.ver, len(engine.signals)),
                    d=[engine.slim(s) for s in engine.signals[-3000:] if secili_mi(s)][-15:])
    ek = [x for x in _SEK["d"] if x["id"] not in ids]
    out = []
    for x in sorted(lst + ek, key=lambda y: -(y.get("t") or 0)):
        y = dict(x)
        n_ = None
        try:
            n_ = secici_neden(x)
        except Exception:
            pass
        y["sec"] = 0 if n_ else 1
        if n_:
            y["sec_n"] = n_
        elif y.get("st") in ("bekliyor", "açık"):
            y["px"] = canli_fiyat(y["sym"])
        out.append(y)
    return out


_SST = {"t": 0.0, "d": []}


def secili_stat():
    """Sinyal istatistik tablosunun başına: seçili dilimin canlı sonucu (30 sn önbellek)."""
    if time.time() - _SST["t"] < 30:
        return _SST["d"]
    if not BOT_CFG.get("secici", 1):
        _SST.update(t=time.time(), d=[])
        return []
    g = {"k": "✅ Seçili (Telegram + bot)", "n": 0, "w": 0, "tot": 0.0, "nf": 0, "open": 0, "sec": 1}
    for s in engine.signals:
        if not secili_mi(s):
            continue
        if s["st"] in ("hedef", "stop", "süre"):
            g["n"] += 1
            g["w"] += 1 if (s.get("r") or 0) > 0 else 0
            g["tot"] += s.get("r") or 0.0
        elif s["st"] == "dolmadı":
            g["nf"] += 1
        else:
            g["open"] += 1
    g["avg"] = round(g["tot"] / g["n"], 3) if g["n"] else None
    g["wr"] = round(100 * g["w"] / g["n"], 1) if g["n"] else None
    g["tot"] = round(g["tot"], 2)
    _SST.update(t=time.time(), d=[g])
    return [g]


def secici_bilgi():
    t1, t2 = pencere_tr()
    rp_ = OTO.get("rapor") or {}
    return {"acik": BOT_CFG.get("secici", 1), "t1": t1, "t2": t2, "ana": BOT_CFG.get("ana_liste", 0),
            "b": int(BOT_CFG.get("pencere_bas", 30)), "s": int(BOT_CFG.get("pencere_son", 240)), "acilis": dk_tr(0),
            "oto": BOT_CFG.get("oto_ayar", 1), "ot": OTO.get("t") or 0,
            "kotu": [sinyal.SETUP_AD.get(k, k) for k in sorted(secici_kotu())],
            "dilim": [_dilim_ad(a) for a in OTO.get("ana") or []],
            "kova": [{"t": dk_tr(x["bas"]), "n": x["n"], "avg": x["avg"]} for x in (rp_.get("kova") or [])],
            "gunluk": OGREN_GUNLUK[-8:][::-1]}


# ======================================================================================== v18: site özellikleri
# canlı karne · benzer geçmiş · ısı haritası · quiz · bota sor · tahmin oyunu · davet · ziyaretçi bildirimi · sesli özet
SECICI_BAS = "2026-10-12"          # seçici süzgecin canlıya girdiği gün (canlı karne buradan başlar)


def canli_fiyat(sym):
    try:
        lv = store.live.get(sym)
        if lv and time.time() - (lv.get("t") or 0) < 900:
            return lv["p"]
        sm = summary(sym) or {}
        return sm.get("p")
    except Exception:
        return None


_K2 = {"t": 0.0, "d": None}


def karne2():
    """Seçici süzgeçten geçip Telegram'a giden sinyallerin canlı karnesi (kaybedenler dahil, silinmez)."""
    if _K2["d"] is not None and time.time() - _K2["t"] < 60:
        return _K2["d"]
    L = []
    bugun = datetime.now(ET).date().isoformat()
    for sid, ts in SICIL.items():
        x = engine.by_id.get(sid)
        if not x or (x.get("day") or "") < SECICI_BAS:
            continue
        bitti = x.get("st") in ("hedef", "stop", "süre") and x.get("r") is not None
        eski = not bitti and (x.get("day") or "") < bugun          # önceki günden kalmış, sonucu kayıtlı değil
        L.append({"id": sid, "sym": x["sym"], "setup": x.get("setup"), "t": int(ts), "ts": x.get("t"), "day": x.get("day"),
                  "e": x.get("e"), "s": x.get("s"), "h": x.get("h"), "st": x.get("st"),
                  "r": round(x["r"], 2) if bitti else None, "pct": round(sig_yuzde(x), 2) if bitti else None,
                  "xt": x.get("xt") if bitti else None, "px": None if (bitti or eski) else canli_fiyat(x["sym"]),
                  **({"eski": 1} if eski else {})})
    L.sort(key=lambda y: -y["t"])
    biten = [y for y in L if y["pct"] is not None]
    gun = {}
    for y in biten:
        g = gun.setdefault(y["day"], {"gun": y["day"], "n": 0, "w": 0, "p": 0.0, "r": 0.0})
        g["n"] += 1
        g["w"] += 1 if y["r"] > 0 else 0
        g["p"] += y["pct"]
        g["r"] += y["r"]
    for g in gun.values():
        g["p"], g["r"] = round(g["p"], 2), round(g["r"], 2)
    egri, top = [], 0.0
    for y in sorted(biten, key=lambda z: z["xt"] or z["t"]):
        top += y["pct"]
        egri.append([y["xt"] or y["t"], round(top, 2)])
    n = len(biten)
    d = {"bas": SECICI_BAS, "hedef_n": 100, "n": n, "acik": sum(1 for y in L if y["pct"] is None and not y.get("eski")),
         "w": sum(1 for y in biten if y["r"] > 0),
         "wr": round(100 * sum(1 for y in biten if y["r"] > 0) / n) if n else None,
         "avg_r": round(sum(y["r"] for y in biten) / n, 3) if n else None,
         "avg_p": round(sum(y["pct"] for y in biten) / n, 2) if n else None,
         "top_p": round(sum(y["pct"] for y in biten), 2),
         "gun": sorted(gun.values(), key=lambda g: g["gun"], reverse=True), "egri": egri[-400:], "liste": L[:300]}
    _K2.update(t=time.time(), d=d)
    return d


def _havuz(runner):
    """Geçmiş sonuçlar havuzu: canlı + koşan testi (koşan) ya da geçmiş test (büyük hisse); normal seans."""
    out = []
    for s_ in engine.signals:
        if bool(s_.get("runner")) == runner and s_.get("r") is not None and s_.get("st") in ("hedef", "stop", "süre") \
                and s_.get("ses") == "regular":
            out.append(("canlı", s_))
    for s_ in (KT.get("sigs") or []) if runner else (BT.get("sigs") or []):
        if s_.get("r") is not None and s_.get("st") in ("hedef", "stop", "süre") and s_.get("ses") == "regular":
            out.append(("test", s_))
    return out


_BNZ = {}


def benzer(sid):
    """Bu sinyale benzeyen geçmiş sinyaller: aynı kurgu, aynı yarım saat (±30 dk), aynı liste."""
    x = engine.by_id.get(sid)
    if not x:
        return None
    c = _BNZ.get(sid)
    if c and time.time() - c[0] < 600:
        return c[1]
    kv = otoayar.kova(acilis_dk(x["t"]))
    rows = []
    for kay, s_ in _havuz(bool(x.get("runner"))):
        if s_.get("setup") != x.get("setup") or s_.get("id") == sid or (s_.get("t") or 0) >= x["t"]:
            continue
        if abs(otoayar.kova(acilis_dk(s_["t"])) - kv) > 1:
            continue
        rows.append((kay, s_))
    rs = [s_["r"] for _, s_ in rows]
    ps = [p for p in (sig_yuzde(s_) for _, s_ in rows) if p is not None]
    ornek = [{"sym": s_["sym"], "day": s_.get("day"), "r": round(s_["r"], 2), "pct": round(sig_yuzde(s_) or 0, 1), "kay": kay}
             for kay, s_ in sorted(rows, key=lambda z: -(z[1].get("t") or 0))[:4]]
    d = {"n": len(rs), "wr": round(100 * sum(1 for r in rs if r > 0) / len(rs)) if rs else None,
         "avg_r": round(sum(rs) / len(rs), 2) if rs else None, "avg_p": round(sum(ps) / len(ps), 2) if ps else None,
         "kurgu": sinyal.SETUP_AD.get(x.get("setup"), x.get("setup")),
         "saat": f"{dk_tr(kv * otoayar.KOVA)}–{dk_tr(kv * otoayar.KOVA + otoayar.KOVA)}", "ornek": ornek}
    if len(_BNZ) > 300:
        _BNZ.clear()
    _BNZ[sid] = (time.time(), d)
    return d


_ISI = {"t": 0.0, "d": None}


def isi_haritasi():
    """Koşan hisseler: kurgu × yarım saat, son 20 günün işlem başı sonucu (canlı + test)."""
    if _ISI["d"] is not None and time.time() - _ISI["t"] < 600:
        return _ISI["d"]
    kosan, _ = oto_veri()
    by = {}
    for r_ in kosan:
        if 0 <= r_["dk"] < otoayar.SEANS:
            by.setdefault(r_["setup"], {}).setdefault(otoayar.kova(r_["dk"]), []).append(r_["r"])
    nk = otoayar.SEANS // otoayar.KOVA
    satir = []
    for k, d_ in by.items():
        tum = [r for v in d_.values() for r in v]
        satir.append({"k": k, "ad": sinyal.SETUP_AD.get(k, k), "n": len(tum), "avg": round(sum(tum) / len(tum), 2),
                      "kapali": k in secici_kotu(),
                      "h": [{"n": len(d_.get(i, [])), "avg": round(sum(d_[i]) / len(d_[i]), 2) if d_.get(i) else None} for i in range(nk)]})
    satir.sort(key=lambda z: -z["n"])
    kol = []
    for i in range(nk):
        v = [r for k, d_ in by.items() for r in d_.get(i, [])]
        kol.append({"t": dk_tr(i * otoayar.KOVA), "n": len(v), "avg": round(sum(v) / len(v), 2) if v else None})
    d = {"satir": satir[:16], "kol": kol, "b": int(BOT_CFG.get("pencere_bas", 30)), "s": int(BOT_CFG.get("pencere_son", 240)),
         "kova": otoayar.KOVA, "n": len(kosan)}
    _ISI.update(t=time.time(), d=d)
    return d


# ---- Kırılım quiz: botun geçmiş sinyallerinden gerçek grafik, "tuttu mu?"
QUIZ = {"liste": [], "t": 0.0}


async def _quiz_mum(sym, t0, t1):
    if not (ALPACA_KEY and ALPACA_SECRET):
        return []
    out = []
    for feed in ("sip", "iex"):
        params = {"symbols": sym, "timeframe": "1Min", "feed": feed, "limit": 1000,
                  "start": datetime.fromtimestamp(t0, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                  "end": datetime.fromtimestamp(t1, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")}
        try:
            async with httpx.AsyncClient(timeout=15) as c:
                r = await c.get("https://data.alpaca.markets/v2/stocks/bars", params=params, headers=alpaca_headers())
            if r.status_code != 200:
                continue
            rows = ((r.json() or {}).get("bars") or {}).get(sym) or []
            out = [[int(parse_ts(b["t"])), b["o"], b["h"], b["l"], b["c"]] for b in rows]
            if len(out) >= 20:
                return out
        except Exception:
            continue
    return out


async def quiz_soru():
    """Hazır sorulardan rastgele biri; havuz azsa son 20 günün sonuçlanmış seçili sinyallerinden yenisini hazırla."""
    import random
    now = time.time()
    if len(QUIZ["liste"]) < 12 and now - QUIZ["t"] > 60:
        QUIZ["t"] = now
        aday = [x for x in engine.signals if x.get("runner") and x.get("st") in ("hedef", "stop")
                and x.get("r") is not None and x.get("ses") == "regular" and now - (x.get("t") or 0) < 20 * 86400
                and now - (x.get("xt") or x["t"]) > 1800 and x["id"] not in {q["id"] for q in QUIZ["liste"]}]
        random.shuffle(aday)
        for x in aday[:4]:
            t0, t1 = x["t"] - 75 * 60, min((x.get("xt") or x["t"]) + 20 * 60, x["t"] + 180 * 60)
            mum = await _quiz_mum(x["sym"], t0, t1)
            once = [m for m in mum if m[0] <= x["t"]]
            sonra = [m for m in mum if m[0] > x["t"]]
            if len(once) < 15 or len(sonra) < 3:
                continue
            QUIZ["liste"].append({"id": x["id"], "sym": x["sym"], "setup": x.get("setup"), "kurgu": sinyal.SETUP_AD.get(x.get("setup"), x.get("setup")),
                                  "gun": x.get("day"), "saat": datetime.fromtimestamp(x["t"], TR).strftime("%H:%M"),
                                  "e": x["e"], "s": x["s"], "h": x["h"], "st": x["st"], "r": round(x["r"], 2),
                                  "pct": round(sig_yuzde(x) or 0, 1), "once": once[-75:], "sonra": sonra[:180]})
        QUIZ["liste"] = QUIZ["liste"][-40:]
    return random.choice(QUIZ["liste"]) if QUIZ["liste"] else None


# ---- Tahmin oyunu + davet ligi
TAHMIN = {"t": {}, "o": {}}       # t: sinyal id -> {uid: [h|s, zaman]} · o: uid -> {"ad", "t"}
DAVET = {}                        # kod -> {"uid", "ad", "t", "z": site ziyareti, "k": Telegram katılımı, "link"}
_RX_UID = re.compile(r"^[a-z0-9]{8,24}$")
_OYUN_LIM = {}


def oyun_ad(a):
    a = re.sub(r"[^\wçğıöşüÇĞİÖŞÜ .\-]", "", str(a or ""))[:18].strip()
    return a or "Misafir"


def oyun_sinir(anahtar, tur, lim):
    g = datetime.now(TR).date().isoformat()
    k = (anahtar, tur, g)
    _OYUN_LIM[k] = _OYUN_LIM.get(k, 0) + 1
    if len(_OYUN_LIM) > 5000:
        for x in [x for x in _OYUN_LIM if x[2] != g]:
            _OYUN_LIM.pop(x, None)
    return _OYUN_LIM[k] <= lim


def tahmin_acik():
    """Tahmin yapılabilecek seçili sinyaller: açık ya da emir bekleyen, son 3 saatte gelmiş."""
    now = time.time()
    return [x for x in engine.signals[-400:] if x.get("st") in ("bekliyor", "açık") and now - (x.get("t") or 0) < 3 * 3600
            and secili_mi(x)]


def tahmin_kaydet(uid, ad, sid, tah):
    x = engine.by_id.get(sid)
    if not x or x.get("st") not in ("bekliyor", "açık") or not secili_mi(x):
        return "bu sinyal artık tahmine açık değil"
    T = TAHMIN["t"].setdefault(sid, {})
    if uid in T:
        return "bu sinyale zaten tahmin yaptın"
    T[uid] = [tah, int(time.time())]
    TAHMIN["o"][uid] = {"ad": oyun_ad(ad), "t": int(time.time())}
    backup.data["tahmin"] = TAHMIN
    backup.dirty = True
    return None


def lig(uid=None):
    """Bu haftanın sıralaması: doğru tahmin 10 puan. Davet ligi: Telegram'a katılan kişi sayısı."""
    hafta = hafta_anahtar()
    puan = {}
    for sid, T in TAHMIN["t"].items():
        x = engine.by_id.get(sid)
        if not x or x.get("st") not in ("hedef", "stop", "süre") or x.get("r") is None:
            continue
        if hafta_anahtar(x.get("xt") or x["t"]) != hafta:
            continue
        sonuc = "h" if x["r"] > 0 else "s"
        for u, (tah, _t) in T.items():
            p = puan.setdefault(u, {"puan": 0, "dogru": 0, "n": 0})
            p["n"] += 1
            if tah == sonuc:
                p["puan"] += 10
                p["dogru"] += 1
    davetci = {v["uid"]: v for v in DAVET.values()}
    sira = sorted(puan.items(), key=lambda kv: (-kv[1]["puan"], -kv[1]["dogru"]))
    top = [{"ad": (TAHMIN["o"].get(u) or {}).get("ad", "Misafir"), **p, "ben": u == uid,
            "rozet": 1 if (davetci.get(u) or {}).get("k", 0) >= 3 else 0} for u, p in sira[:20]]
    ben = None
    if uid:
        for i, (u, p) in enumerate(sira, 1):
            if u == uid:
                ben = {"sira": i, **p}
    acik = []
    for x in tahmin_acik():
        T = TAHMIN["t"].get(x["id"]) or {}
        h_ = sum(1 for v in T.values() if v[0] == "h")
        acik.append({"id": x["id"], "sym": x["sym"], "setup": x.get("setup"), "kurgu": sinyal.SETUP_AD.get(x.get("setup"), x.get("setup")),
                     "e": x["e"], "s": x["s"], "h": x["h"], "t": x["t"], "px": canli_fiyat(x["sym"]),
                     "oy": len(T), "h_pct": round(100 * h_ / len(T)) if T else None,
                     "benim": (T.get(uid) or [None])[0] if uid else None})
    son = []
    if uid:
        for sid, T in TAHMIN["t"].items():
            if uid in T:
                x = engine.by_id.get(sid) or {}
                bitti = x.get("st") in ("hedef", "stop", "süre") and x.get("r") is not None
                son.append({"sym": x.get("sym"), "tah": T[uid][0], "t": T[uid][1],
                            "sonuc": ("h" if x["r"] > 0 else "s") if bitti else None})
        son = sorted(son, key=lambda z: -z["t"])[:10]
    dv = sorted(DAVET.values(), key=lambda v: (-v.get("k", 0), -v.get("z", 0)))[:10]
    return {"hafta": hafta, "top": top, "ben": ben, "acik": acik, "son": son,
            "davet": [{"ad": v.get("ad"), "k": v.get("k", 0), "z": v.get("z", 0)} for v in dv if v.get("k") or v.get("z")]}


def tahmin_temizle():
    cut = time.time() - 15 * 86400
    for sid in [k for k, T in TAHMIN["t"].items() if not T or max(v[1] for v in T.values()) < cut]:
        TAHMIN["t"].pop(sid, None)


def davet_kod(uid):
    return base64.b32encode(hashlib.sha1(f"davet|{uid}|{TOKEN}".encode()).digest()).decode()[:6].lower()


async def davet_al(uid, ad):
    kod = davet_kod(uid)
    d = DAVET.setdefault(kod, {"uid": uid, "ad": oyun_ad(ad), "t": int(time.time()), "z": 0, "k": 0, "link": None})
    d["ad"] = oyun_ad(ad) or d.get("ad")
    if not d.get("link") and tg.ok and TG_CHAT:
        try:
            js = await tg.api("createChatInviteLink", chat_id=TG_CHAT, name=f"davet-{kod}")
            if js.get("ok"):
                d["link"] = (js.get("result") or {}).get("invite_link")
        except Exception as e:
            log.info("Davet linki oluşturulamadı: %s", e)
    backup.data["davet"] = DAVET
    backup.dirty = True
    return {"kod": kod, "site": f"{SITE_URL}/?k=d-{kod}", "tg": d.get("link") or tg_link(), "z": d.get("z", 0),
            "k": d.get("k", 0), "tg_ozel": bool(d.get("link"))}


def davet_ziyaret(kaynak):
    m = re.match(r"^d-([a-z2-7]{6})$", str(kaynak or ""))
    if m and m.group(1) in DAVET:
        DAVET[m.group(1)]["z"] = DAVET[m.group(1)].get("z", 0) + 1
        backup.dirty = True


def davet_katilim(cm):
    """Telegram chat_member olayı: davet linkiyle kanala katılan kişiyi sayar."""
    try:
        il = (cm.get("invite_link") or {}).get("name") or ""
        yeni = (cm.get("new_chat_member") or {}).get("status")
        eski = (cm.get("old_chat_member") or {}).get("status")
        if il.startswith("davet-") and yeni == "member" and eski in ("left", "kicked", None):
            kod = il[6:]
            if kod in DAVET:
                DAVET[kod]["k"] = DAVET[kod].get("k", 0) + 1
                backup.data["davet"] = DAVET
                backup.dirty = True
    except Exception:
        pass


# ---- Sesli / yazılı günlük özet
def gunluk_ozet():
    K = karne2()
    gunler = K["gun"]
    t1, t2 = pencere_tr()
    if not gunler:
        return {"metin": f"Henüz sonuçlanan seçili sinyal yok. Seçili saat {t1} ile {t2} arası. Bot bu saatte koşan hisselere bakıyor.",
                "gun": None}
    g = gunler[0]
    gunun = [y for y in K["liste"] if y["day"] == g["gun"] and y["pct"] is not None]
    en = max(gunun, key=lambda y: y["pct"]) if gunun else None
    kotu = min(gunun, key=lambda y: y["pct"]) if gunun else None
    tarih = date.fromisoformat(g["gun"]).strftime("%d.%m")
    stop = g["n"] - g["w"]
    m = [f"{tarih} seansının özeti.", f"Seçili saatte {g['n']} sinyal sonuçlandı. {g['w']} tanesi hedefe ulaştı, {stop} tanesi stop oldu."]
    if en and en["pct"] > 0:
        m.append(f"Günün en iyisi {en['sym']}, yüzde {str(round(en['pct'], 1)).replace('.', ',')} kazandırdı.")
    if kotu and kotu["pct"] < 0:
        m.append(f"En kötüsü {kotu['sym']}, yüzde {str(round(abs(kotu['pct']), 1)).replace('.', ',')} kaybettirdi.")
    ort = g["p"] / g["n"] if g["n"] else 0
    m.append(f"Sinyal başına ortalama sonuç yüzde {str(round(abs(ort), 2)).replace('.', ',')} {'artı' if ort >= 0 else 'eksi'}.")
    if K["n"]:
        m.append(f"Seçici süzgeç başladığından beri {K['n']} sonuç var; hedef 100 sonuç. Kazanma oranı yüzde {K['wr']}.")
    if OGREN_GUNLUK:
        m.append("Bot bugün şunu öğrendi: " + OGREN_GUNLUK[-1]["b"] + ".")
    m.append(f"Yarın seçili saat {t1} ile {t2} arası. Bu bir yatırım tavsiyesi değildir.")
    return {"metin": " ".join(m), "gun": g["gun"]}


async def secili_saat_loop():
    """Seçili saat başlayınca ziyaretçilere bildirim + kanala kısa not (günde bir kez)."""
    await asyncio.sleep(120)
    son = backup.data.get("secili_bas_gun")
    while True:
        try:
            n_ = datetime.now(ET)
            dk = n_.hour * 60 + n_.minute - 570
            b, e = int(BOT_CFG.get("pencere_bas", 30)), int(BOT_CFG.get("pencere_son", 240))
            if BOT_CFG.get("secici", 1) and n_.weekday() < 5 and b <= dk < b + 5 and son != n_.date().isoformat() \
                    and cal.session(time.time()) == "regular":
                son = n_.date().isoformat()
                backup.data["secili_bas_gun"] = son
                t1, t2 = pencere_tr()
                push.notify_z("🎯 Seçili saat başladı", f"{t1}–{t2} arası seçili sinyaller sitede ve Telegram'da.", tag="secili-bas")
                if tg.ok and PUSH_PREF.get("tg_rapor", 1):
                    tg.send(f"🎯 <b>Seçili saat başladı</b> · {t1}–{t2}\\n<i>Bu saatte gelen koşan hisse sinyalleri kanala ve bota gider.</i>",
                            quiet=True, konu="rapor")
        except Exception as e:
            log.debug("Seçili saat bildirimi: %s", e)
        await asyncio.sleep(60)


async def send_sig(cl):
    now = time.time()
    ara = 4 if cl.admin else 15                  # ziyaretçiye 15 sn'de bir: sunucu ve bot yorulmasın
    if now - getattr(cl, "sig_t", 0) < ara and cl.sigv != -1:
        return                                   # çok sık değişiyor: 4 sn'de bir gönder (sürüm farkı kalır, sonra gider)
    cl.sig_t = now
    cl.sigv = engine.ver
    L = learn_yuku()
    lst = secili_isaretle(engine.recent(60 if cl.admin else 40))
    if not cl.admin:
        lst = [ziyaretci_sig(x) for x in lst]
    await cl.send({"type": "sig", "list": lst, "stats": secili_stat() + engine.stats(), "secici": secici_bilgi(),
                   "mine": engine.for_symbol(cl.sym, time.time() - 4 * 86400) if cl.sym else [],
                   "learn": L if cl.admin else ziyaretci_learn(L)})


async def send_bot(cl):
    cl.botv = bot.ver
    d = bot.summary()
    try:
        kap = [p for p in bot.positions if p["st"] == "kapandı" and p.get("pct") is not None]
        d["total"]["avg_p"] = _ort([p["pct"] for p in kap])
        byk = {}
        for p in kap:
            byk.setdefault(p["setup"], []).append(p["pct"])
        for x in (d.get("karne") or {}).get("setups") or []:
            x["avg_p"] = _ort(byk.get(x["k"]) or [])
        pid = {p["id"]: p.get("pct") for p in bot.positions}
        for key in ("best", "worst"):
            for x in (d.get("karne") or {}).get(key) or []:
                x["pct"] = pid.get(x.get("id"))
    except Exception:
        pass
    try:
        k = d.get("karne") or {}
        k["spy"] = spy_karsilastir(k.get("eq") or [], k.get("cap0") or 250)
    except Exception:
        pass
    if not cl.admin:
        d = dict(d)
        d.pop("account", None)                   # Alpaca hesap bilgisi sadece yöneticide
    await cl.send({"type": "bot", "d": d})


async def send_scan(cl):
    cl.scanv = scanner.ver
    cl.patv = _pat_ver[0]
    await cl.send({"type": "scan", "rows": scanner.rows(), "status": scanner.status, "dropped": scanner.dropped_rows(),
                   "pats": PATS})


async def send_wl(cl, full=False):
    rows = {}
    for s in all_syms():
        r = list_row(s)
        if r and s in scanner.runners:
            r["run"] = 1
        if r and (full or cl.wl.get(s) != r):
            rows[s] = r
            cl.wl[s] = r
    await cl.send({"type": "wl", "rows": rows, "status": status_payload()})


async def broadcaster():
    tick = 0
    while True:
        await asyncio.sleep(1)
        tick += 1
        fresh = feed_pending[:]
        feed_pending.clear()
        for cl in list(clients):
            if fresh:
                try:
                    await cl.send({"type": "feed", "items": fresh})
                except Exception:
                    clients.discard(cl)
                    continue
            try:
                sym = cl.sym
                if sym:
                    if cl.snap != store.snap_ver.get(sym, 0):
                        await send_snap(cl)
                    elif cl.ver != store.ver.get(sym, 0):
                        cl.ver = store.ver[sym]
                        bars = store.bars.get(sym) or {}
                        last = sorted(bars)[-5:]
                        await cl.send({"type": "bar", "sym": sym,
                                       "bars": [bar_out(ts, bars[ts]) for ts in last],
                                       "i": summary(sym), "lv": levels(sym)})
                if cl.sigv != engine.ver or getattr(cl, "btv", -1) != _bt_ver[0]:
                    cl.btv = _bt_ver[0]
                    await send_sig(cl)
                if cl.botv != bot.ver or (tick % 3 == 0 and bot.open_positions()):
                    await send_bot(cl)
                if cl.scanv != scanner.ver or getattr(cl, "patv", -1) != _pat_ver[0]:
                    await send_scan(cl)
                if cl.admin and getattr(cl, "logv", -1) != HATALAR.ver:
                    cl.logv = HATALAR.ver
                    await cl.send({"type": "log", "items": HATALAR.items[-50:][::-1]})
                if getattr(cl, "mktv", -1) != _mkt_ver[0]:
                    cl.mktv = _mkt_ver[0]
                    await cl.send({"type": "mkt", **MARKET})
                if tick % 3 == 0:
                    await send_wl(cl)
            except Exception:
                clients.discard(cl)


_OGR_T = [0.0]


async def signal_loop():
    """Her 5 sn: yeni kapanan mumlarda sinyal ara, açık sinyalleri gölgede takip et."""
    while True:
        await asyncio.sleep(5)
        now = time.time()
        cu = state.yahoo_t0
        engine.runners = scanner.runners
        try:
            if not SADECE_PLAN or now - _OGR_T[0] > 1800:
                _OGR_T[0] = now
                await asyncio.to_thread(learner.rebuild, list(engine.signals) + BT["sigs"] + dis.as_signals())
        except Exception as e:
            log.warning("Öğrenme hatası: %s", e)
        syms = all_syms()
        order = (["SPY"] if "SPY" in syms else []) + [s for s in syms if s != "SPY"]
        for sym in order:
            key = (store.ver.get(sym, 0), store.snap_ver.get(sym, 0), int(cu))
            if engine.seen.get(sym) == key:
                continue
            engine.seen[sym] = key
            try:
                before = len(engine.signals)
                engine.process(sym, cu, now)
                for sig in engine.signals[before:]:
                    log.info("SİNYAL %s %s %s güven=%s giriş=%s stop=%s hedef=%s", sig["sym"],
                             "AL" if sig["dir"] > 0 else "SAT", sig["setup"], sig["conf"], sig["e"], sig["s"], sig["h"])
                    feed_signal(sig)
                    if SANAL_BOT:
                        bot.consider(sig, now)
                    yz_planla(sig)
            except Exception as e:
                log.warning("Sinyal hatası %s: %s", sym, e)
        try:
            engine.tick(now)
        except Exception as e:
            log.warning("Sinyal süre kontrolü hatası: %s", e)
        try:
            plan_olaylari()
        except Exception as e:
            log.warning("Kırılım planı bildirimi hatası: %s", e)
        try:
            kademe_kontrol()
        except Exception as e:
            log.warning("Kademe kontrolü hatası: %s", e)
        try:
            kk_guncelle()
        except Exception as e:
            log.warning("Karne takip hatası: %s", e)
        try:
            yaklasma_kontrol()
        except Exception as e:
            log.warning("Yaklaşma kontrolü hatası: %s", e)
        try:
            plan_gecmis_yedekle()
        except Exception as e:
            log.debug("Plan geçmişi yedeklenemedi: %s", e)


def kosan_eklendi(new):
    """Tarayıcıya yeni giren hisseler: akışa / Telegram'a yaz, veri çekmeye başla."""
    for r in list(new)[:6]:
        if YZM.hazir and BOT_CFG.get("yz_yetki", 1) and YZM.kalan() > 80:
            info_ = scanner.runners.get(r) or {}
            _gorev(YZM.arastir(r, "", info_.get("price"), info_.get("pct")))
    for r in new:
        info = scanner.runners.get(r)
        if not info:
            continue
        n = info.get("news") or {}
        if toplu_haber(n.get("headline")):
            n = {}                               # "12 hisse hareket ediyor" listesi: hisseye özel haber değil
        src = {"haber": "Haber düştü, fiyat tepki verdi", "seans dışı": "Seans dışı hareket",
               "öncesi seans": "Açılış öncesi yükselen", "sonrası seans": "Kapanış sonrası yükselen"}.get(info.get("src"), "")
        feed_add("tara", r, f"Koşan hisseler listesine girdi: {info.get('pct') or 0:+.0f}%" + (f" ({src})" if src else ""),
                 sub=n.get("headline", "Haber bulunamadı")[:140], tone="iyi" if n else "nötr",
                 key=f"r:{r}:{datetime.now(ET).date()}",
                 extra={"news": bool(n) and info.get("news_kind") != "kötü", "pct": info.get("pct") or 0,
                        "url": n.get("url", ""), "onemli": 1 if onemli_haber(n.get("headline"), n.get("t")) else 0})
    engine.runners = scanner.runners
    for r in scanner.runners:
        ensure_sym(r)


async def scan_loop():
    while True:
        ses = cal.session(time.time())
        if ses != "closed" or not scanner.last_ok:
            before = set(scanner.runners)
            await scanner.scan(ET, ses)
            kosan_eklendi(set(scanner.runners) - before)
            try:
                izle_guncelle()
            except Exception as e:
                log.warning("İzleme listesi hatası: %s", e)
        await asyncio.sleep(30 if ses != "closed" else 600)


def _hizli_pencere():
    """Hızlı kırılım sıklığı: sinyal penceresinde (normal seans içinde) True, dışında False."""
    try:
        now = time.time()
        if cal.session(now) != "regular":
            return False
        b, s = int(BOT_CFG.get("pencere_bas", 30)), int(BOT_CFG.get("pencere_son", 240))
        return b <= acilis_dk(now) < s
    except Exception:
        return True


async def fast_loop():
    """Koşan hisseler: pencerede 5 sn, dışında 60 sn'de bir Alpaca anlık fiyatı → tepe kırılımı ŞİMDİ olduysa hemen sinyal + bot."""
    async with httpx.AsyncClient(timeout=10, headers=alpaca_headers()) as c:
        while True:
            await asyncio.sleep(5 if _hizli_pencere() else 60)
            now = time.time()
            runs = [r for r in scanner.runners if r not in IEX_SYMBOLS]
            if not runs or not (ALPACA_KEY and ALPACA_SECRET) or cal.session(now) == "closed":
                continue
            try:
                r = await c.get("https://data.alpaca.markets/v2/stocks/snapshots",
                                params={"symbols": ",".join(runs), "feed": "iex"})
                if r.status_code != 200:
                    continue
                snaps = r.json() or {}
                if "snapshots" in snaps and isinstance(snaps["snapshots"], dict):
                    snaps = snaps["snapshots"]
            except Exception as e:
                log.debug("Anlık fiyat hatası: %s", e)
                continue
            for sym, sn in snaps.items():
                tr = (sn or {}).get("latestTrade") or {}
                p = float(tr.get("p") or 0)
                t = parse_ts(tr.get("t", "")) if tr.get("t") else 0
                lv_ = store.live.get(sym)
                if (p <= 0 or now - t > 120) and lv_ and now - lv_["t"] <= 120:
                    p, t = lv_["p"], lv_["t"]                          # IEX kapalı: Finnhub canlı fiyatı
                if p <= 0 or now - t > 120:
                    FAST_RED[sym] = (now, f"IEX'te son işlem {int(now - t) if t else '?'} sn önce: fiyat bayat, hızlı kırılım bakılmadı"
                                     if p > 0 else "IEX'te fiyat yok: hızlı kırılım bakılamadı")
                    continue                      # fiyat yok ya da 2 dk'dan eski (işlem durmuş olabilir)
                prev = float(((sn or {}).get("prevDailyBar") or {}).get("c") or 0)
                info = scanner.runners.get(sym)
                if info is not None and prev > 0:
                    info["pct_live"] = round((p / prev - 1) * 100, 2)   # Yahoo gecikirse tarayıcı bunu kullanır
                    info["live_t"] = now
                last = store.live.get(sym)
                if not last or t >= last["t"]:
                    store.live[sym] = {"p": p, "t": t}
                try:
                    plan = engine.watch_plan(sym, p, now)
                    if plan:
                        feed_add("plan", sym, f"{fp_(plan['lvl'])} üstünü kırarsa giriş",
                                 sub=f"stop {fp_(plan['stop'])}   hedef {fp_(plan['tgt'])}   şu an {fp_(p)}   "
                                     f"bugün {plan['move']:+.0f}%", tone="bilgi",
                                 extra={"lvl": plan["lvl"], "stop": plan["stop"], "tgt": plan["tgt"], "tg_skip_plan": 1})
                    sig = engine.fast_check(sym, p, now)
                    if sig:
                        log.info("HIZLI SİNYAL %s AL güven=%s giriş=%s stop=%s hedef=%s",
                                 sym, sig["conf"], sig["e"], sig["s"], sig["h"])
                        feed_signal(sig)
                        if SANAL_BOT:
                            bot.consider(sig, now)
                        yz_planla(sig)
                except Exception as e:
                    log.warning("Hızlı kırılım hatası %s: %s", sym, e)


PATS = []          # bütün hisselerdeki güncel formasyonlar (Tarayıcı sekmesi)
_pat_ver = [0]


async def pattern_loop():
    """Her dakika bütün hisselerde formasyon tara; yeni oluşan formasyonu akışa yaz."""
    while True:
        await asyncio.sleep(60)
        if cal.session(time.time()) == "closed" and PATS:
            continue
        found = []
        for sym in all_syms():
            try:
                fx = (levels(sym) or {}).get("fx") or {}
            except Exception:
                continue
            last = (summary(sym) or {}).get("p")
            for p in fx.get("pat", []):
                row = dict(p, sym=sym, last=last, runner=sym in scanner.runners)
                row["uzak"] = round((p["neck_now"] / last - 1) * 100, 2) if last else None
                found.append(row)
                if p["durum"] == "oluşuyor" and last:
                    yon = "üstünü" if p["bull"] else "altını"
                    feed_add("plan", sym, f"{p['ad']} oluşuyor: {fp_(p['neck_now'])} {yon} kırarsa hedef {fp_(p['hedef'])}",
                             sub=f"şu an {fp_(last)}   boyun çizgisine {row['uzak']:+.2f}%   formasyon yüksekliği {fp_(p['boy'])}",
                             tone="bilgi" if p["bull"] else "sat",
                             key=f"p:{sym}:{p['ad']}:{p['t1']}", extra={"pat": p["ad"], "tg_skip_plan": 1})
            for z in fx.get("zones", [])[:1]:
                if last and z["hi"] < last <= z["hi"] * 1.01:
                    feed_add("plan", sym, f"Alıcı bölgesine yaklaştı: {fp_(z['lo'])}–{fp_(z['hi'])}",
                             sub=f"bu bantta hacmin %{z['alici']}'i alıcı mumlarında   şu an {fp_(last)}",
                             tone="bilgi", key=f"z:{sym}:{z['lo']}:{datetime.now(ET).date()}", extra={"zone": 1, "tg_skip_plan": 1})
        found.sort(key=lambda r: (r["durum"] != "oluşuyor", abs(r["uzak"] or 99)))
        PATS[:] = found[:80]
        _pat_ver[0] += 1


# ----------------------------------------------------------------- Keşfet: sektörler, en çok yükselen/düşen/hacim
UNIVERSE = sektor.tum_semboller()
MARKET = {"sek": [], "gain": [], "lose": [], "act": [], "t": 0}
_mkt_ver = [0]


async def market_loop():
    await asyncio.sleep(8)
    async with httpx.AsyncClient(timeout=20, headers=alpaca_headers()) as c:
        while True:
            try:
                if ALPACA_KEY and ALPACA_SECRET:
                    syms = list(dict.fromkeys(UNIVERSE + [g.get("symbol") for g in scanner.actives if g.get("symbol")]))
                    snaps = {}
                    for i in range(0, len(syms), 100):
                        r = await c.get("https://data.alpaca.markets/v2/stocks/snapshots",
                                        params={"symbols": ",".join(syms[i:i + 100]), "feed": "iex"})
                        if r.status_code == 200:
                            js = r.json() or {}
                            snaps.update(js.get("snapshots", js) if isinstance(js.get("snapshots"), dict) else js)
                    today = datetime.now(ET).date().isoformat()
                    q = {}
                    for sy, sn in snaps.items():
                        if not isinstance(sn, dict):
                            continue
                        db, pdb = sn.get("dailyBar") or {}, sn.get("prevDailyBar") or {}
                        is_today = (db.get("t") or "")[:10] == today
                        prev = pdb.get("c") if is_today else db.get("c")
                        px = (sn.get("latestTrade") or {}).get("p") or db.get("c")
                        if px and prev:
                            q[sy] = {"p": round(px, 4), "ch": round((px / prev - 1) * 100, 2)}
                    sek = []
                    for ad, lst in sektor.SEKTORLER.items():
                        items = [{"s": x, **q[x]} for x in lst if x in q]
                        if items:
                            items.sort(key=lambda x: -x["ch"])
                            sek.append({"ad": ad, "ort": round(sum(x["ch"] for x in items) / len(items), 2), "h": items})
                    sek.sort(key=lambda x: -x["ort"])
                    mv = lambda lst: [{"s": g["symbol"], "p": g.get("price"), "ch": round(float(g.get("percent_change") or 0), 2),
                                       "sek": sektor.sektor_of(g["symbol"])} for g in lst]
                    act = [{"s": x["symbol"], "v": x.get("volume"), "p": (q.get(x["symbol"]) or {}).get("p"),
                            "ch": (q.get(x["symbol"]) or {}).get("ch"), "sek": sektor.sektor_of(x["symbol"])}
                           for x in scanner.actives]
                    for extra in ("SPY", "^VIX"):
                        await get_daily(extra)
                    hava_hesapla(q)
                    MARKET.update(sek=sek, gain=mv(scanner.gainers), lose=mv(scanner.losers), act=act, gsrc=scanner.gain_src, t=int(time.time()),
                                  hava=dict(HAVA), bil={k: v for k, v in ((x, bilanco_durum(x)) for x in (set(EARN) & izlenen())) if v},
                                  bilhafta=bilanco_hafta())
                    _mkt_ver[0] += 1
            except Exception as e:
                log.warning("Piyasa özeti hatası: %s", e)
            await asyncio.sleep(60 if cal.session(time.time()) != "closed" else 900)


# ----------------------------------------------------------------- piyasa havası + bilanço takvimi
HAVA = {"etiket": "bilinmiyor", "puan": 0, "neden": [], "t": 0}
EARN = {}          # sembol -> {"YYYY-MM-DD": "önce" | "sonra" | ""}  (Nasdaq bilanço takvimi, bütün ABD)
EARN_ST = ["henüz çekilmedi"]


def hava_hesapla(q):
    """SPY trendi + VIX + piyasa genişliği → Güçlü / Normal / Riskli."""
    puan, neden = 0, []
    try:
        spy = _daily_cache.get("SPY", (0, []))[1]
        vix = _daily_cache.get("^VIX", (0, []))[1]
        if len(spy) >= 21:
            closes = [x[4] for x in spy]
            e20 = analiz.ema(closes, 20)[-1]
            last = (q.get("SPY") or {}).get("p") or closes[-1]
            if last > e20:
                puan += 1
                neden.append("SPY 20 günlük ortalamanın üstünde")
            else:
                puan -= 1
                neden.append("SPY 20 günlük ortalamanın altında")
        sch = (q.get("SPY") or {}).get("ch")
        if sch is not None:
            if sch >= 0.3:
                puan += 1
            elif sch <= -0.5:
                puan -= 1
            neden.append(f"SPY bugün {sch:+.2f}%")
        if vix:
            v = vix[-1][4]
            neden.append(f"VIX {v:.1f}")
            puan += 1 if v < 15 else (-2 if v > 25 else (-1 if v > 20 else 0))
            HAVA["vix"] = round(v, 1)
        ups = [x["ch"] for x in q.values() if x.get("ch") is not None]
        if len(ups) > 30:
            g = round(100 * sum(1 for x in ups if x > 0) / len(ups))
            HAVA["genislik"] = g
            neden.append(f"hisselerin %{g}'i yükselişte")
            puan += 1 if g >= 60 else (-1 if g <= 40 else 0)
    except Exception as e:
        log.debug("Hava hesabı hatası: %s", e)
    HAVA.update(puan=puan, etiket="Güçlü" if puan >= 2 else ("Riskli" if puan <= -2 else "Normal"), neden=neden,
                t=int(time.time()))


def bilanco_durum(sym):
    ds = EARN.get(sym)
    if not ds:
        return None
    today = datetime.now(ET).date()
    for k, off in (("bugün", 0), ("dün", -1), ("yarın", 1)):
        if (today + timedelta(days=off)).isoformat() in ds:
            return k
    return None


def spy_vwap_durum():
    """(SPY son fiyat, bugünkü seans VWAP'ı) — 1 dk mumlardan; veri yoksa (None, None)."""
    try:
        B = store.bars.get("SPY") or {}
        bas = datetime.now(ET).replace(hour=9, minute=30, second=0, microsecond=0).timestamp()
        pv = vv = 0.0
        son = None
        for ts in sorted(B):
            if ts < bas:
                continue
            o, h, l, c, v = B[ts][:5]
            pv += (h + l + c) / 3 * (v or 0)
            vv += v or 0
            son = c
        return (son, pv / vv) if vv > 0 and son else (None, None)
    except Exception:
        return None, None


def rejim_neden(sig):
    """Riskli rejimde (SPY seans VWAP'ının altında ve VIX yükseliyor) sadece A+ sinyal geçsin."""
    if sig.get("super") or (sig.get("conf0", sig.get("conf")) or 0) >= 85:
        return None
    son, vw = spy_vwap_durum()
    if not son or not vw or son >= vw:
        return None
    vix = _daily_cache.get("^VIX", (0, []))[1]
    if len(vix) < 2 or vix[-1][4] < vix[-2][4] * 1.03:
        return None
    return (f"riskli rejim: SPY seans VWAP'ının altında ({son:.2f} < {vw:.2f}) ve VIX yükseliyor "
            f"({vix[-2][4]:.1f} → {vix[-1][4]:.1f}); sadece A+ (85+) sinyal")


def gecis_kontrol():
    """Gerçek paraya geçiş şartları ilk kez sağlandığında Telegram'a bir kez haber ver (geri düşerse yeniden kurulur)."""
    G = bot.summary().get("gecis") or {}
    once = bool(backup.data.get("gecis_ok"))
    if G.get("ok") and not once and tg.ok:
        tg.send("🎓 <b>GERÇEK PARAYA GEÇİŞ ŞARTLARI SAĞLANDI</b>\n" + "\n".join(
            f"✅ {_h(x['ad'])}: {_h(x['v'])}" for x in G["sart"])
            + "\n<i>Bu bir tavsiye değil; geçmiş sonuç geleceği garanti etmez. Küçük tutarla başlamak gerekir.</i>", konu="rapor")
    if bool(G.get("ok")) != once:
        backup.data["gecis_ok"] = bool(G.get("ok"))
        backup.dirty = True


def kurgu_raporu(gun=7):
    """Son N gün: kurgu bazında botun gerçek işlemleri + 'ayar değişseydi' karşılaştırması."""
    cut = time.time() - gun * 86400
    L = [p for p in bot.positions if p["st"] == "kapandı" and p.get("pnl") is not None and (p.get("xt") or 0) >= cut]
    if not L:
        return None
    G = {}
    for p in L:
        g = G.setdefault(p.get("setup") or "?", [0, 0, 0.0, []])
        g[0] += 1
        g[1] += p["pnl"] > 0
        g[2] += p["pnl"]
        if p.get("r") is not None:
            g[3].append(p["r"])
    out = [f"🧪 <b>KURGU KARNESİ</b> · son {gun} gün · {len(L)} işlem · toplam {sum(p['pnl'] for p in L):+.2f} $"]
    for k, (n, w, pnl, rs) in sorted(G.items(), key=lambda kv: kv[1][2], reverse=True):
        ik = "🟢" if pnl > 0 else "🔴"
        out.append(f"{ik} {_h(sinyal.SETUP_AD.get(k, k))}: {n} işlem · kazanan %{round(100 * w / n)} · "
                   f"{pnl:+.2f} $" + (f" · ort. {sum(rs) / len(rs):+.2f}R" if rs else ""))
    ext = [p for p in L if p.get("ses") != "regular"]
    if ext:
        x = sum(p["pnl"] for p in ext)
        out.append(f"🌙 Uzatılmış seans: {len(ext)} işlem, {x:+.2f} $ → kapalı olsaydı toplam "
                   f"{sum(p['pnl'] for p in L) - x:+.2f} $ olurdu")
    rows = {r["k"]: r for r in learner.group_rows()}
    iyi = [p for p in L if str((rows.get(f"{ogrenme.SES_AD.get(p.get('ses'), p.get('ses'))} · "
                                        f"{ogrenme.setup_ad(p.get('setup'))}") or {}).get("durum", "")).startswith("iyi")]
    if iyi:
        out.append(f"⭐ Sadece 'iyi' notlu kurgular: {len(iyi)} işlem, {sum(p['pnl'] for p in iyi):+.2f} $")
    out.append("<i>Gerçek paper işlemler · masraf ve kayma dahil · yatırım tavsiyesi değildir</i>")
    return "\n".join(out)


def extra_mult(sig):
    m, notes = 1.0, []
    b = bilanco_durum(sig["sym"])
    if b in ("bugün", "dün"):
        m *= 0.5
        notes.append(f"bilanço {b}: oynaklık yüksek, lot yarıya")
    if HAVA["etiket"] == "Riskli":
        m *= 0.6
        notes.append("piyasa havası riskli, lot küçültüldü")
    return m, ", ".join(notes)


def izlenen():
    """Bilanço listesinde gösterilecek hisseler: izleme listesi, sektör listesi, koşanlar, açılanlar."""
    return set(SYMBOLS) | set(UNIVERSE) | set(scanner.runners) | set(VIEWED)


NASDAQ_HDR = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                            "Chrome/124.0 Safari/537.36",
              "Accept": "application/json, text/plain, */*", "Origin": "https://www.nasdaq.com",
              "Referer": "https://www.nasdaq.com/"}


async def earn_day(c, d):
    """Nasdaq bilanço takvimi: o gün açıklayan bütün ABD hisseleri."""
    r = await c.get("https://api.nasdaq.com/api/calendar/earnings", params={"date": d.isoformat()}, headers=NASDAQ_HDR)
    r.raise_for_status()
    rows = ((r.json() or {}).get("data") or {}).get("rows") or []
    out = {}
    for x in rows:
        sym = str(x.get("symbol") or "").strip().upper()
        if not sym:
            continue
        t = str(x.get("time") or "")
        out[sym] = "önce" if "pre" in t else ("sonra" if "after" in t else "")
    return out


async def earnings_loop():
    """6 saatte bir: dünden 7 gün sonrasına bilanço takvimi (Nasdaq, ücretsiz, anahtarsız)."""
    await asyncio.sleep(20)
    while True:
        today = datetime.now(ET).date()
        new, ok, err = {}, 0, ""
        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as c:
            for i in range(-1, 8):
                d = today + timedelta(days=i)
                if d.weekday() >= 5:
                    continue
                try:
                    for sym, z in (await earn_day(c, d)).items():
                        new.setdefault(sym, {})[d.isoformat()] = z
                    ok += 1
                except Exception as e:
                    err = str(e)[:120]
                await asyncio.sleep(1.5)
        if ok:
            EARN.clear()
            EARN.update(new)
            EARN_ST[0] = f"tamam ({len(new)} hisse, {datetime.now(TR).strftime('%H:%M')})"
            _mkt_ver[0] += 1
        else:
            EARN_ST[0] = "alınamadı: " + err
            log.warning("Bilanço takvimi alınamadı: %s", err)
        await asyncio.sleep(6 * 3600 if ok else 1800)


# ----------------------------------------------------------------- geçmiş test
BT = {"sigs": [], "sum": None, "t": 0, "running": False, "bekliyor": None, "prog": "", "hata": ""}
_bt_ver = [0]
BT_PATH = "gecmis/test.json"
BT_DEVAM = "gecmis/devam.json"


async def bt_load():
    if not backup.enabled or not BT_YUKLE:
        return
    try:
        async with httpx.AsyncClient(timeout=60) as c:
            d = await backup._get(c, BT_PATH)
        if isinstance(d, dict):
            sigs_ = d.get("sigs") or []
            for x_ in sigs_:      # aynı metinler (kurgu, koşul değerleri) bellekte tek kopya: ~10 MB tasarruf
                for k_ in ("sym", "setup", "ses", "st", "day"):
                    if isinstance(x_.get(k_), str):
                        x_[k_] = sys.intern(x_[k_])
                f_ = x_.get("f")
                if isinstance(f_, dict):
                    x_["f"] = {sys.intern(k): (sys.intern(v) if isinstance(v, str) else v) for k, v in f_.items()}
            BT.update(sigs=sigs_, sum=d.get("sum"), t=d.get("t") or 0)
            del d
            bellek_bosalt()
        async with httpx.AsyncClient(timeout=60) as c:
            dv = await backup._get(c, BT_DEVAM)
        # yarıda kalan test: sunucu yeniden başladıysa kaldığı yerden devam eder (24 saat içinde)
        if isinstance(dv, dict) and dv.get("aktif") and time.time() - (dv.get("t") or 0) < 86400:
            BT["devam"] = dv
            BT["bekliyor"] = dv.get("gun") or 15
            BT["prog"] = f"yarıda kalmıştı: {len(dv.get('done') or [])} hisse bitmiş, kaldığı yerden devam edecek"
            log.info("Geçmiş test kaldığı yerden devam edecek (%d hisse bitmiş)", len(dv.get("done") or []))
    except Exception as e:
        log.warning("Geçmiş test yüklenemedi: %s", e)


async def bt_run(n_days):
    dv = BT.get("devam") or {}
    if dv.get("gun") != n_days:
        dv = {}
    BT.update(running=True, bekliyor=None, prog="başlıyor…" if not dv else "kaldığı yerden devam ediyor…", hata="")
    _bt_ver[0] += 1
    syms = [x for x in SYMBOLS]
    ara = {"done": list(dv.get("done") or []), "sigs": list(dv.get("sigs") or []), "kirli": False}
    t_basla = dv.get("t0") or time.time()

    def prog(i, n, k, secs):
        BT["prog"] = f"{i}/{n} hisse · {k} sinyal · {int((time.time() - t_basla) // 60)} dk"
        _bt_ver[0] += 1

    def on_symbol(sym, yeni):            # iş parçacığından çağrılır: sadece bellekte biriktir
        ara["done"].append(sym)
        ara["sigs"].extend(yeni)
        ara["kirli"] = True

    async def ara_kayit():
        """Her 3 dakikada bir ilerlemeyi GitHub'a yaz: sunucu yeniden başlarsa kaldığı yerden devam edilir."""
        while True:
            await asyncio.sleep(900)
            if not ara["kirli"] or not backup.enabled:
                continue
            ara["kirli"] = False
            try:
                async with httpx.AsyncClient(timeout=120) as c:
                    await backup._put(c, BT_DEVAM, {"aktif": 1, "gun": n_days, "t": int(time.time()), "t0": t_basla,
                                                     "done": ara["done"], "sigs": ara["sigs"]})
            except Exception as e:
                log.info("Geçmiş test ara kaydı yazılamadı: %s", e)

    kayitci = asyncio.create_task(ara_kayit())
    try:
        sigs, summ = await asyncio.to_thread(geriye.run, ALPACA_KEY, ALPACA_SECRET, syms, n_days, ET, prog,
                                             lambda: cal.session(time.time()) == "regular",
                                             set(ara["done"]), list(ara["sigs"]), on_symbol)
        if sigs and len(set(ara["done"])) >= len(syms) * 0.9:
            for x_ in sigs:      # yükleme yolundaki gibi: aynı metinler bellekte tek kopya
                for k_ in ("sym", "setup", "ses", "st", "day"):
                    if isinstance(x_.get(k_), str):
                        x_[k_] = sys.intern(x_[k_])
                f_ = x_.get("f")
                if isinstance(f_, dict):
                    x_["f"] = {sys.intern(k): (sys.intern(v) if isinstance(v, str) else v) for k, v in f_.items()}
            BT.update(sigs=sigs, sum=summ, t=int(time.time()))
            learner._sig = None
            learner.rebuild(engine.signals + BT["sigs"] + dis.as_signals())
            feed_add("bot", "", f"Geçmiş test bitti: {summ['gun']} günde {summ['tum']['n']} sinyal, işlem başı ortalama "
                     f"{_p_((summ['tum'].get('avg') or 0) * rp_ozet()['test'])}", sub="Öğren sekmesinde sonuçlar. Bot artık bu verilerle de öğreniyor.",
                     tone="bilgi")
            if backup.enabled:
                async with httpx.AsyncClient(timeout=120) as c:
                    await backup._put(c, BT_PATH, {"sigs": sigs, "sum": summ, "t": BT["t"]})
                    await backup._put(c, BT_DEVAM, {"aktif": 0, "t": int(time.time())})
            BT["devam"] = None
        elif sigs:
            BT["hata"] = (f"normal seans açıldığı için durdu ({len(set(ara['done']))}/{len(syms)} hisse); "
                          "seans kapanınca kaldığı yerden devam edecek")
            BT["devam"] = {"aktif": 1, "gun": n_days, "t": int(time.time()), "t0": t_basla,
                           "done": ara["done"], "sigs": ara["sigs"]}
            BT["bekliyor"] = n_days
            ara["kirli"] = True
        else:
            BT["hata"] = (summ or {}).get("hata") or "sinyal çıkmadı"
    except Exception as e:
        BT["hata"] = str(e)[:160]
        log.warning("Geçmiş test hatası: %s", e)
    finally:
        kayitci.cancel()
        if ara["kirli"] and backup.enabled and BT.get("devam"):
            try:
                async with httpx.AsyncClient(timeout=120) as c:
                    await backup._put(c, BT_DEVAM, BT["devam"])
            except Exception:
                pass
    BT.update(running=False, prog="")
    _bt_ver[0] += 1


async def bt_loop():
    """İstenen test, piyasa normal seansı kapalıyken başlatılır."""
    while True:
        await asyncio.sleep(30)
        if BT["bekliyor"] and not BT["running"] and not KT["running"] and cal.session(time.time()) != "regular":
            await bt_run(BT["bekliyor"])


def saat_tablosu():
    """Saatlere göre (TR) sinyal sonuçları: canlı (yeni kurallar) + geçmiş test."""
    rows = {}
    for s_ in list(engine.signals) + BT["sigs"]:
        r = s_.get("r")
        if r is None or s_.get("st") not in ("hedef", "stop", "süre"):
            continue
        if not s_.get("bt") and (s_.get("t") or 0) < ogrenme.LEARN_SINCE:
            continue
        h = datetime.fromtimestamp(s_["t"], TR).hour
        x = rows.setdefault(h, [0, 0.0, 0])
        x[0] += 1
        x[1] += r
        x[2] += 1 if r > 0 else 0
    return [{"h": h, "n": v[0], "avg": round(v[1] / v[0], 3), "wr": round(100 * v[2] / v[0])} for h, v in sorted(rows.items())]


def bilanco_hafta():
    today = datetime.now(ET).date()
    out = []
    w = izlenen()
    for sym, ds in EARN.items():
        if sym not in w:
            continue
        for d, z in (ds or {}).items():
            try:
                dd = date.fromisoformat(d[:10])
            except Exception:
                continue
            if 0 <= (dd - today).days <= 6:
                out.append({"s": sym, "d": dd.isoformat(), "sek": sektor.sektor_of(sym), "bugun": dd == today, "z": z})
    out.sort(key=lambda x: (x["d"], x["s"]))
    return out


def gun_sonu_raporu():
    """Seans kapanınca: botun bugünkü işlemleri + gölge sinyallerin özeti."""
    tc = bot.today_closed()
    pnl = sum(p["pnl"] for p in tc)
    w = sum(1 for p in tc if p["pnl"] > 0)
    today = datetime.now(ET).date().isoformat()
    sg = [x for x in engine.signals if x.get("day") == today and x.get("r") is not None and x["st"] in ("hedef", "stop", "süre")]
    by = {}
    for x in sg:
        by.setdefault(x["setup"], []).append(sig_yuzde(x) or 0)
    rows = sorted(((k, sum(v) / len(v), len(v)) for k, v in by.items() if len(v) >= 3), key=lambda r: -r[1])
    best = f"en iyi kurgu {sinyal.SETUP_AD.get(rows[0][0], rows[0][0])} ({_p_(rows[0][1])})" if rows else ""
    worst = f"en zayıf {sinyal.SETUP_AD.get(rows[-1][0], rows[-1][0])} ({_p_(rows[-1][1])})" if len(rows) > 1 else ""
    avg = sum(x["r"] for x in sg) / len(sg) if sg else 0
    cap = bot.capital()[0]
    txt = f"Gün sonu: {len(tc)} işlem, {pnl:+.2f} $ ({w} kazanan)"
    sub = (f"Botun parası {cap:.2f} $. Gölge sinyaller: {len(sg)} sonuç, işlem başı ort. {_p_(_ort([sig_yuzde(x) for x in sg]))}"
           + (f"; {best}" if best else "") + (f"; {worst}" if worst else "") + ".")
    return txt, sub


def sabah_listesi():
    """Öncesi seans açılınca: boşlukla açılanlar, haberliler, bugünkü bilançolar, piyasa havası."""
    parts = []
    g = [f"{x['s']} {x['ch']:+.0f}%" for x in (MARKET.get("gain") or [])[:6]]
    l_ = [f"{x['s']} {x['ch']:+.0f}%" for x in (MARKET.get("lose") or [])[:4]]
    if g:
        parts.append("Yükselenler: " + ", ".join(g))
    if l_:
        parts.append("Düşenler: " + ", ".join(l_))
    news = [f"{r} ({(i.get('news_kind') or 'nötr')})" for r, i in scanner.runners.items() if i.get("news")][:6]
    if news:
        parts.append("Haberli koşanlar: " + ", ".join(news))
    bil = [x["s"] for x in bilanco_hafta() if x["bugun"]]
    if bil:
        parts.append("Bugün bilanço: " + ", ".join(bil[:12]))
    if HAVA.get("etiket") and HAVA["etiket"] != "bilinmiyor":
        parts.append(f"Piyasa havası: {HAVA['etiket']}")
    ev = eko_bugun()
    if ev:
        parts.append("Bugün önemli veri: " + ", ".join(f"{e['ad']} {datetime.fromtimestamp(e['t'], TR).strftime('%H:%M')}"
                                                         for e in ev[:5]) + " (bu saatlerde bot yeni işlem açmaz)")
    return "Günaydın: bugünün hazırlık listesi", ("\n".join(parts) or "Henüz veri yok; tarayıcı birkaç dakika içinde dolar.")


FIRSAT_GUN = [None]


async def uyanik_loop():
    """Ücretsiz Render 15 dk istek gelmezse uyur: 10 dk'da bir kendi /saglik adresini çağır (UYANIK=0 kapatır)."""
    if os.getenv("UYANIK", "1") == "0" or not SITE_URL:
        return
    async with httpx.AsyncClient(timeout=20) as c:
        while True:
            await asyncio.sleep(600)
            try:
                await c.get(SITE_URL + "/saglik")
            except Exception:
                pass


async def rapor_loop():
    """Seans geçişlerinde: öncesi seans açılışı → sabah listesi (15 dk sonra), normal seans kapanışı → gün sonu raporu."""
    last = cal.session(time.time())
    pre_at = None
    while True:
        await asyncio.sleep(30)
        now = time.time()
        ses = cal.session(now)
        try:
            tn = datetime.now(TR)
            if tg.ok and PUSH_PREF.get("tg_anket", 1) and tn.weekday() == 6 and tn.hour == 20 \
                    and backup.data.get("anket_hafta") != hafta_anahtar():
                backup.data["anket_hafta"] = hafta_anahtar()
                backup.dirty = True
                await anket_gonder()
        except Exception as e:
            log.warning("Anket gönderilemedi: %s", e)
        if last == "closed" and ses == "pre":
            pre_at = now + 15 * 60          # tarayıcı dolsun
        pl = cal.plan() or {}
        if ses == "pre" and pl.get("today"):
            try:
                acilis = datetime.strptime(f"{datetime.now(TR).date()} {pl['open']}", "%Y-%m-%d %H:%M").replace(tzinfo=TR).timestamp()
            except Exception:
                acilis = None
            gun_ = datetime.now(TR).date().isoformat()
            if acilis and 0 < acilis - now <= 25 * 60 and FIRSAT_GUN[0] != gun_:
                FIRSAT_GUN[0] = gun_
                try:
                    await liste_gonder()          # ☀️ Günün Listesi (eski "günün fırsatı"nın yerine)
                except Exception as e:
                    log.warning("Günün listesi hatası: %s", e)
        if pre_at and now >= pre_at:
            pre_at = None
            t_, s_ = sabah_listesi()
            try:
                sb = sabah_tg()
            except Exception as e:
                log.warning("Sabah brifingi hatası: %s", e)
                sb = None
            feed_add("rapor", "", t_, sub=s_, tone="bilgi", extra={"tg_html": sb} if sb else None)
            if PUSH_PREF["push_rapor"]:
                push.notify(t_, s_.replace("\n", " · "), tag="sabah")
            if tg.ok and PUSH_PREF["tg_rapor"]:
                try:
                    png = sabah_kolaj()
                    if png:
                        tg.send("🌅 <b>Sabah hazırlığı</b> · öncesi seansta en çok hareket edenler", {"png": png},
                                quiet=True, konu="rapor")
                    y = await ai_yorum(False)
                    if y:
                        tg.send(y, quiet=True, konu="rapor")
                except Exception as e:
                    log.warning("Sabah ekleri hatası: %s", e)
        if last == "regular" and ses == "post":
            await asyncio.sleep(120)        # son işlemler kapansın
            try:
                gecis_kontrol()
            except Exception as e:
                log.warning("Geçiş kontrolü hatası: %s", e)
            t_, s_ = gun_sonu_raporu()
            try:
                gh, gch = gunsonu_tg()
                gex = {"tg_html": gh + f"\n<i>{_h(s_)}</i>", "chart": gch, "tg_skip": 1 if KANAL_MOD == "onay" else 0}
            except Exception as e:
                log.warning("Gün sonu kartı hatası: %s", e)
                gex = None
            feed_add("rapor", "", t_, sub=s_, tone="bilgi", extra=gex)
            if PUSH_PREF["push_rapor"]:
                push.notify(t_, s_, tag="rapor")
            if tg.ok and PUSH_PREF["tg_rapor"] and PUSH_PREF.get("tg_girseydin", 1) and GIRSEYDIN.get("gun") != datetime.now(ET).date().isoformat():
                try:
                    girseydin_gonder()
                except Exception as e:
                    log.warning("Girseydin özeti hatası: %s", e)
            if tg.ok and PUSH_PREF["tg_rapor"]:
                try:
                    k_ = kacan_ozet()
                    if k_:
                        tg.send(k_, quiet=True, konu="rapor")
                    y = await ai_yorum(True)
                    if y:
                        tg.send(y, quiet=True, konu="rapor")
                except Exception as e:
                    log.warning("Akşam ekleri hatası: %s", e)
            try:
                ders = await yz_gun_sonu()
                if ders and tg.ok and PUSH_PREF["tg_rapor"]:
                    tg.send("🧠 <b>Yapay zekâ · gün sonu dersi</b>\n" + _h(ders[:2500]), quiet=True, konu="rapor")
            except Exception as e:
                log.warning("Yapay zekâ dersi hatası: %s", e)
            if datetime.now(ET).weekday() == 4 and tg.ok and PUSH_PREF["tg_rapor"] and KANAL_MOD != "onay":   # cuma: haftalık rapor (onay modunda hafta_ozet_gonder gider)
                try:
                    haftalik_gonder()
                except Exception as e:
                    log.warning("Haftalık kart hatası: %s", e)
                try:
                    w_txt, w_png = tg_karne(gun=7)
                    tg.send(w_txt, {"png": w_png} if w_png else None, konu="rapor")
                    tg.send(ogrenme_haftalik(), quiet=True, konu="rapor")
                    _kr = kurgu_raporu(7)
                    if _kr:
                        tg.send(_kr, quiet=True, konu="rapor")
                except Exception as e:
                    log.warning("Haftalık rapor hatası: %s", e)
        last = ses


# ----------------------------------------------------------------- Telegram ekleri: uyarılar, yapay zeka yorumu, kolaj
async def ai_metin(prompt, maxlen=900):
    """Gemini'den düz Türkçe metin (GEMINI_API_KEY yoksa None)."""
    if not scanner.ai_key:
        return None
    now = time.time()
    scanner.ai_calls = [t for t in scanner.ai_calls if now - t < 60]
    if len(scanner.ai_calls) >= 8:
        await asyncio.sleep(20)
    scanner.ai_calls.append(time.time())
    try:
        async with httpx.AsyncClient(timeout=40) as c:
            r = await c.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{scanner.ai_model}:generateContent",
                headers={"x-goog-api-key": scanner.ai_key, "Content-Type": "application/json"},
                json={"contents": [{"parts": [{"text": prompt}]}], "generationConfig": {"temperature": 0.4}})
            if r.status_code == 404:
                await scanner.model_bul(c)
            if r.status_code != 200:
                return None
            return r.json()["candidates"][0]["content"]["parts"][0]["text"].strip()[:maxlen]
    except Exception:
        return None


def piyasa_ozeti(aksam=False):
    """Yapay zekaya verilecek piyasa verisi (düz metin)."""
    sp = summary("SPY") or {}
    qq = summary("QQQ") or {}
    lines = [f"SPY {sp.get('ch', 0) or 0:+.2f}%, QQQ {qq.get('ch', 0) or 0:+.2f}%",
             f"Piyasa havası: {HAVA.get('etiket')} ({', '.join(HAVA.get('neden') or [])})"]
    g = [f"{x['s']} {x['ch']:+.0f}%" for x in (MARKET.get("gain") or [])[:6] if x.get("ch") is not None]
    if g:
        lines.append("En çok yükselenler: " + ", ".join(g))
    hs = [f"{r['sym']}: {(r.get('news') or {}).get('headline', '')[:100]}" for r in scanner.rows()[:6] if r.get("news")]
    if hs:
        lines.append("Haberli koşan hisseler: " + " | ".join(hs))
    bil = [x["s"] for x in bilanco_hafta() if x["bugun"]][:10]
    if bil:
        lines.append("Bugün bilanço: " + ", ".join(bil))
    if aksam:
        td = bot.today_closed()
        lines.append(f"Bot bugün: {len(td)} işlem, {sum(p['pnl'] for p in td):+.2f} $, "
                     f"{sum(1 for p in td if p['pnl'] > 0)} kazanan")
    return "\n".join(lines)


async def ai_yorum(aksam=False):
    veri = piyasa_ozeti(aksam)
    prompt = (("Bugün ABD borsası kapandı. " if aksam else "ABD borsası birazdan açılacak. ")
              + "Aşağıdaki verilere bakarak Türkçe, sade, 4 cümlelik bir piyasa yorumu yaz: "
              + ("bugün ne oldu, öne çıkan hisseler ve sebepleri, botun günü, yarın nelere dikkat edilmeli. "
                 if aksam else "genel hava, öne çıkan haberli hisseler, bugün nelere dikkat edilmeli. ")
              + "Abartma, tahmin verme, yatırım tavsiyesi verme. Madde işareti kullanma.\n\nVeri:\n" + veri)
    txt = await ai_metin(prompt)
    if not txt:
        return None
    return f"🧠 <b>{'Akşam' if aksam else 'Sabah'} yorumu (yapay zeka)</b>\n{_h(txt)}\n<i>Yatırım tavsiyesi değildir.</i>"


def sabah_kolaj():
    if not grafik:
        return None
    cand = sorted(scanner.rows(), key=lambda r: -abs(r.get("pct_now") if r.get("pct_now") is not None else (r.get("pct") or 0)))
    syms = [r["sym"] for r in cand] + [x["s"] for x in (MARKET.get("gain") or [])]
    items = []
    for sym in dict.fromkeys(syms):
        bars = store.bars.get(sym) or {}
        if len(bars) < 30:
            continue
        rows = [(t, *bars[t][:5]) for t in sorted(bars)[-600:] if bar_info(t)[1] != 3]
        b5 = formasyon.to5m(rows)
        s_ = summary(sym) or {}
        items.append((sym, s_.get("ch"), b5))
        if len(items) >= 6:
            break
    if len(items) < 2:
        return None
    return grafik.kolaj(items, "Sabah hazırlığı · öncesi seans", "En çok hareket eden hisseler · 5 dk mumlar · TR saati")


def kacan_ozet():
    """Bot girmedi ama hedefe giden sinyaller (bugün)."""
    today = datetime.now(ET).date().isoformat()
    taken = {p.get("sig") for p in bot.positions}
    kac = [x for x in engine.signals if x.get("day") == today and x["id"] not in taken and x.get("st") == "hedef"
           and (x.get("r") or 0) > 0 and x["conf"] >= BOT_CFG.get("min_conf", 55)]
    if not kac:
        return None
    neden = {}
    for x in kac:
        n = next((j["msg"].split("atlandı:", 1)[1].strip() for j in reversed(bot.journal[-2000:])
                  if j.get("sym") == x["sym"] and j["typ"] == "atla" and "atlandı:" in j["msg"]
                  and abs(j["t"] - (x.get("created") or x["t"])) < 600), "bilinmiyor")
        key = re.sub(r"[-+]?\d+([.,]\d+)?", "#", n).split(" (")[0].split(":")[0]
        neden.setdefault(key, []).append(x)
    tot = sum(sig_yuzde(x) or 0 for x in kac)
    out = [f"🙈 <b>Bot girmedi ama tuttu</b> · {len(kac)} sinyal, toplam {_p_(tot, 1)} kaçtı"]
    for k, xs in sorted(neden.items(), key=lambda kv: -len(kv[1]))[:4]:
        out.append(f"• {_h(k[:60])}: {len(xs)} sinyal ({', '.join('#' + x['sym'] for x in xs[:5])})")
    sermaye = sum(len(v) for k, v in neden.items() if "sermaye" in k)
    if sermaye >= 2:
        cap = bot.capital()[0]
        n_now = max(1, int(cap // max(1, BOT_CFG["notional"])))
        yeni = max(20, int(cap // (n_now + 2)))
        out.append(f"💡 Öneri: {sermaye} sinyal 'sermaye dolu' yüzünden kaçtı. Ayarlar'da 'İşlem başı en fazla'yı "
                   f"{BOT_CFG['notional']:.0f} $'dan {yeni} $'a indirirsen aynı anda {n_now} yerine {int(cap // yeni)} işlem sığar.")
    if any("güven" in k for k in neden):
        out.append("💡 Güven eşiği yüzünden kaçanlar var; eşiği düşürmeden önce Öğrenme sayfasında o kurgunun sonucuna bak.")
    return "\n".join(out)


# ----------------------------------------------------------------- 🏁 tüm kademeler tamam · 💡 "girseydin" özeti
KADEME = {"gun": None, "ok": {}, "say": 0, "sym": {}, "t": 0.0}
KADEME_GUNLUK = 12        # günde en fazla bu kadar "tüm kademeler tamam" kartı
KADEME_TAZE = 1800        # K3 en fazla 30 dk önce geldiyse bildirilir (yeniden başlamada eski olaylar yağmasın)
GIRSEYDIN_MIN = 5.0       # gün sonu özetine en az %5 yükselen kırılımlar girer
GIRSEYDIN = {"gun": None}


def _saat_tr(t):
    return datetime.fromtimestamp(t, TR).strftime("%H:%M") if t else "—"


def fyk(x):
    """+%409 · +%33,8 (büyük yüzdeler kısa)"""
    return fy(x, 0 if x is not None and abs(x) >= 100 else 1)


def _mumlar_sonra(sym, t0):
    """t0'dan sonraki 1 dk mumlar, artan sırada: [(ts,o,h,l,c,v)]"""
    b = store.bars.get(sym) or {}
    return [(t, *b[t][:5]) for t in sorted(b) if t >= t0]


def sig_kademeleri(sig):
    """Sinyalin kademeleri: plandan geldiyse planın K1-K3'ü, değilse giriş + 1R / 2R / 3R."""
    h = [x for x in (sig.get("hedefler") or []) if x]
    if len(h) >= 3:
        return h[:3]
    r = abs(sig["e"] - sig["s"])
    return [sig["e"] + r * i for i in (1, 2, 3)] if r else None


def kademe_izi(sig, M=None):
    """Sinyal mumundan sonraki mumlarda: her kademenin geldiği dakika, K3'ten önce stop geldi mi, zirve, son fiyat."""
    ks = sig_kademeleri(sig)
    if not ks or sig.get("dir", 1) < 0:
        return None
    M = _mumlar_sonra(sig["sym"], sig["t"] + 60) if M is None else M
    if not M:
        return None
    gel, stop_t, zirve, zt = [None] * len(ks), None, sig["e"], None
    for t, o, h, l, c, v in M:
        if stop_t is None and gel[-1] is None and l <= sig["s"]:
            stop_t = t                     # aynı mumda stop ve hedef varsa temkinli: stop önce sayılır
        for i, k in enumerate(ks):
            if gel[i] is None and h >= k:
                gel[i] = t
        if h > zirve:
            zirve, zt = h, t
    return {"ks": ks, "gel": gel, "stop_t": stop_t, "zirve": zirve, "zt": zt, "son": M[-1][4], "son_t": M[-1][0]}


_PG = {"son": None}
_PG_ALAN = ("id", "sym", "lvl", "giris", "stop", "hedefler", "tur", "puan", "st", "t", "gun", "sig", "k1", "k2", "neden",
            "bitis", "tip", "vr", "ust", "liste", "ot", "t_onay", "ses", "kaynak")


def _aktif_imza():
    return tuple(sorted((s, p.get("id"), p.get("st")) for s, p in PLAN.planlar.items())), tuple(sorted(PLAN.retest))


def plan_gecmis_yedekle():
    """Biten planlar (plan / onay / sahte sayıları) ve AKTİF planlar yedeğe: Render yeniden başlayınca kanala verilen
    seviyeler unutulmasın (yeniden başlamada plan kaybolup kırılım mesajı gelmiyordu)."""
    imza = _aktif_imza()
    if imza != _PG.get("aktif"):
        _PG["aktif"] = imza
        try:
            backup.data["plan_aktif"] = {"gun": _gun_et(),
                                         "planlar": json.loads(json.dumps(PLAN.planlar, default=list)),
                                         "retest": json.loads(json.dumps({s: {"p": r["p"], "t": r["t"]} for s, r in PLAN.retest.items()},
                                                                         default=list))}
            backup.dirty = True
            YEDEK_ACIL[0] = YEDEK_ACIL[0] or time.time()
        except Exception as e:
            log.debug("Aktif planlar yedeklenemedi: %s", e)
    son = PLAN.gecmis[-1]["id"] if PLAN.gecmis else None
    if son == _PG["son"]:
        return
    _PG["son"] = son
    backup.data["plan_gecmis"] = [dict({k: p.get(k) for k in _PG_ALAN if p.get(k) is not None},
                                       **({"kanal": 1} if p.get("kanal") else {})) for p in PLAN.gecmis[-300:]]
    backup.dirty = True


def _kademe_kaydet():
    backup.data["kademe"] = {k: KADEME[k] for k in ("gun", "ok", "say", "sym", "ilr") if k in KADEME}
    backup.data["girseydin"] = dict(GIRSEYDIN)
    backup.dirty = True


def kademe_kontrol():
    """Telegram'a giden AL sinyallerinde fiyat son kademeye (K3) ulaştıysa resimli 'tüm kademeler tamam' bildirimi."""
    if not tg.ok or not PUSH_PREF.get("tg_kademe", 1):
        return
    now = time.time()
    if now - KADEME["t"] < 30:
        return
    KADEME["t"] = now
    gun = datetime.now(ET).date().isoformat()
    if KADEME["gun"] != gun:
        KADEME.update(gun=gun, ok={}, say=0, sym={}, ilr={})
    degisti = False
    for sig in engine.signals[-500:]:
        if sig.get("day") != gun or sig.get("dir", 1) < 0 or sig["id"] in KADEME["ok"] or f"s:{sig['id']}" not in tg.msg:
            continue
        iz = kademe_izi(sig)
        if not iz or not iz["gel"][-1]:
            continue
        KADEME["ok"][sig["id"]] = int(now)
        degisti = True
        hs = KADEME["sym"].setdefault(sig["sym"], [0, 0])
        if now - iz["gel"][-1] > KADEME_TAZE or KADEME["say"] >= KADEME_GUNLUK or hs[0] >= 2 or now - hs[1] < 1200:
            continue                       # eski olay / günlük sınır / aynı hisseye 20 dk içinde ikinci kart yok
        hs[0] += 1
        hs[1] = now
        KADEME["say"] += 1
        try:
            kademe_gonder(sig, iz)
        except Exception as e:
            log.warning("Kademe bildirimi hatası %s: %s", sig["sym"], e)
    try:
        if sinyal_ilerleme(gun, now):
            degisti = True
    except Exception as e:
        log.warning("Sinyal ilerleme hatası: %s", e)
    if degisti:
        _kademe_kaydet()


ILR_ESIK = (8, 15, 25, 50, 100)      # Telegram'a giden AL sinyalinde girişten % yükseliş adımları


def sinyal_ilerleme(gun, now):
    """Telegram'a giden AL sinyalleri: girişten +%8/15/25/50/100 olunca resimli 'kırılımdan +%X' mesajı.
    K3 kartının kapsadığı yüzdeler tekrar gönderilmez; hisse başına günde en fazla TAKIP_HISSE_GUN mesaj."""
    ilr = KADEME.setdefault("ilr", {})
    say = _PLAN_TG.setdefault("takip", {})
    degisti = False
    for sig in engine.signals[-500:]:
        if sig.get("day") != gun or sig.get("dir", 1) < 0 or f"s:{sig['id']}" not in tg.msg:
            continue
        iz = kademe_izi(sig)
        if not iz:
            continue
        e = sig["e"]
        zp = _yuzde(iz["zirve"], e)
        alt = _yuzde(iz["ks"][-1], e) if iz["gel"][-1] else 0     # K3 kartı bu yüzdeye kadarını zaten anlatıyor
        es = [x for x in ILR_ESIK if zp >= x and x > max(ilr.get(sig["id"], 0), alt)]
        if not es:
            continue
        ilr[sig["id"]] = max(es)
        degisti = True
        sk = f"{gun}:{sig['sym']}"
        if say.get(sk, 0) >= TAKIP_HISSE_GUN or (iz["zt"] and now - iz["zt"] > KADEME_TAZE):
            continue                           # günlük sınır / eski zirve (yeniden başlamada eski olay yağmasın)
        say[sk] = say.get(sk, 0) + 1
        ch = None
        if gorsel:
            rows = [r for r in _mumlar_sonra(sig["sym"], sig["t"] - 60 * 60)]
            b5 = formasyon.to5m(rows)[-72:] if rows else []
            v = {"sym": sig["sym"], "giris": e, "stop": sig["s"], "ks": iz["ks"], "gel": iz["gel"], "t_sig": sig["t"],
                 "son": iz["son"], "zirve": iz["zirve"], "zt": iz["zt"], "stop_t": iz["stop_t"]}
            ch = {"fn": lambda b=b5, v=v: gorsel.kademe_kart(b, v)}
        pos = next((q for q in bot.positions if q.get("sig") == sig["id"]), None)
        html = (f"🚀 <b>#{_h(sig['sym'])} KIRILIMDAN {fyk(zp)}</b>\n"
                f"🔵 Giriş <code>{fk(e)}</code> · {_saat_tr(sig['t'])} · {_h(sinyal.SETUP_AD.get(sig['setup'], sig['setup']))}\n"
                f"📈 Zirve <code>{fk(iz['zirve'])}</code> · şimdi <code>{fk(iz['son'])}</code> ({fyk(_yuzde(iz['son'], e))})\n"
                + (f"⚠️ <i>Önce stop geldi ({_saat_tr(iz['stop_t'])}); yükseliş stoptan sonra.</i>\n" if iz["stop_t"] else "")
                + ("🤖 Bot içeride.\n" if pos and pos["st"] in botmod.OPEN_ST else
                   f"🤖 Bot bu işlemi {_p_(pos['pct'], 1)} ile kapattı.\n" if pos and pos.get("pct") is not None else "")
                + "<i>Paper trade · yatırım tavsiyesi değildir</i>")
        rk = f"k:{sig['plan']}" if sig.get("plan") and f"k:{sig['plan']}" in tg.msg else f"s:{sig['id']}"
        tg.send(html, ch, sym=sig["sym"], reply=rk, konu="sinyal", quiet=True)
    return degisti


def kademe_html(sig, iz):
    e, ks, gel = sig["e"], iz["ks"], iz["gel"]
    out = [f"🏁 <b>TÜM KADEMELER TAMAM · #{_h(sig['sym'])}</b>",
           f"🔵 Giriş <code>{fk(e)}</code> · {_saat_tr(sig['t'])} · {_h(sinyal.SETUP_AD.get(sig['setup'], sig['setup']))}"]
    for i, (k, g) in enumerate(zip(ks, gel)):
        out.append(f"✅ K{i + 1} <code>{fk(k)}</code> · {_saat_tr(g)} · <b>{fyk(_yuzde(k, e))}</b>")
    dk = int((gel[-1] - sig["t"]) // 60)
    out.append(f"⏱ Giriş → K3: {dk // 60} sa {dk % 60} dk" if dk >= 60 else f"⏱ Giriş → K3: {dk} dk")
    out.append(f"💲 Şimdi <code>{fk(iz['son'])}</code> · girişten <b>{fyk(_yuzde(iz['son'], e))}</b>"
               + (f" · zirve <code>{fk(iz['zirve'])}</code> ({fyk(_yuzde(iz['zirve'], e))})" if iz["zirve"] > ks[-1] * 1.01 else ""))
    if iz["stop_t"]:
        out.append(f"⚠️ <i>Önce stop geldi ({_saat_tr(iz['stop_t'])}, <code>{fk(sig['s'])}</code>); fiyat sonra döndü. "
                   f"Stopu çalışan bu yükselişin dışında kaldı.</i>")
    else:
        pos = next((p for p in bot.positions if p.get("sig") == sig["id"]), None)
        if pos and pos["st"] in botmod.OPEN_ST:
            out.append("🤖 Bot içeride: iz süren stop zirveyi arkadan takip ediyor.")
        elif pos and pos["st"] == "kapandı" and pos.get("pct") is not None:
            out.append(f"🤖 Bot bu işlemi {_p_(pos['pct'], 1)} ile kapattı.")
        else:
            out.append("💡 Kâr koruma: stopu K2'nin altına çekmek mantıklı.")
    out.append("<i>Paper trade · yatırım tavsiyesi değildir</i>")
    return "\n".join(out)


def kademe_gonder(sig, iz):
    sym = sig["sym"]
    ch = None
    if gorsel:
        bit = (iz["gel"][-1] or time.time()) + 20 * 60          # giriş öncesi 1 saat → K3'ten 20 dk sonrası
        rows = [r for r in _mumlar_sonra(sym, sig["t"] - 60 * 60) if r[0] <= bit]
        b5 = formasyon.to5m(rows)[-72:] if rows else []
        v = {"sym": sym, "giris": sig["e"], "stop": sig["s"], "ks": iz["ks"], "gel": iz["gel"], "t_sig": sig["t"],
             "son": iz["son"], "zirve": iz["zirve"], "zt": iz["zt"], "stop_t": iz["stop_t"]}
        ch = {"fn": lambda b=b5, v=v: gorsel.kademe_kart(b, v)}
    try:
        kademe_arsivle(sig, iz)
    except Exception as e:
        log.debug("Kademe arşivi yazılamadı: %s", e)
    rk = f"k:{sig['plan']}" if sig.get("plan") and f"k:{sig['plan']}" in tg.msg else f"s:{sig['id']}"
    tg.send(kademe_html(sig, iz), ch, sym=sym, reply=rk, konu="sinyal", quiet=False)
    feed_add("rapor", sym, f"🏁 Tüm kademeler tamam: {fk(sig['e'])} → K3 {fk(iz['ks'][-1])}",
             sub=f"girişten {fyk(_yuzde(iz['ks'][-1], sig['e']))}" + (" · önce stop geldi" if iz["stop_t"] else ""),
             tone="bilgi", extra={"tg_skip": 1})


def girseydin_hesap(gun=None):
    """Bugün Telegram'da paylaşılan AL kırılımları: her birinden girilseydi zirvede / şimdi kaç % olurdu."""
    gun = gun or datetime.now(ET).date().isoformat()
    sigs = sorted((x for x in engine.signals if x.get("day") == gun and x.get("dir", 1) > 0 and f"s:{x['id']}" in tg.msg),
                  key=lambda x: x["t"])
    by, toplam, stop_n = {}, 0, 0
    for x in sigs:
        L = by.setdefault(x["sym"], [])
        if L and x["t"] - L[-1]["t"] < 600 and abs(x["e"] / L[-1]["e"] - 1) < 0.06:
            continue                        # aynı dakikalarda aynı seviyeden ikinci sinyal: tek giriş say
        M = _mumlar_sonra(x["sym"], x["t"] + 60)
        if not M:
            continue
        iz = kademe_izi(x, M) or {}
        zr = max(m[2] for m in M)
        zt = next(m[0] for m in M if m[2] == zr)
        toplam += 1
        if x.get("st") == "stop":
            stop_n += 1
        stop_once = bool(iz.get("stop_t")) and (iz["stop_t"] < zt)
        L.append({"id": x["id"], "t": x["t"], "e": x["e"], "zirve": zr, "zt": zt, "pk": _yuzde(zr, x["e"]),
                  "son": M[-1][4], "sn": _yuzde(M[-1][4], x["e"]), "setup": x["setup"],
                  "not": "önce stop" if stop_once else ("hedef ✓" if x.get("st") == "hedef" else "")})
    hisseler = []
    for sym, L in by.items():
        iyi = [g for g in L if (g["pk"] or 0) >= GIRSEYDIN_MIN]
        if not iyi:
            continue
        rows = _mumlar_sonra(sym, iyi[0]["t"] - 30 * 60)
        seri = [(b[0], b[4]) for b in formasyon.to5m(rows)] if rows else []
        hisseler.append({"sym": sym, "en": max(g["pk"] for g in iyi), "girisler": iyi, "seri": seri})
    hisseler.sort(key=lambda h: -h["en"])
    return {"gun": gun, "toplam": toplam, "iyi_n": sum(len(h["girisler"]) for h in hisseler), "stop_n": stop_n,
            "hisseler": hisseler}


_RAKAM = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣"]
_AY = ["Ocak", "Şubat", "Mart", "Nisan", "Mayıs", "Haziran", "Temmuz", "Ağustos", "Eylül", "Ekim", "Kasım", "Aralık"]
_GUN = ["Pazartesi", "Salı", "Çarşamba", "Perşembe", "Cuma", "Cumartesi", "Pazar"]


def _gun_ad(gun):
    d_ = date.fromisoformat(gun)
    return f"{d_.day} {_AY[d_.month - 1]} {_GUN[d_.weekday()]}"


def girseydin_tg(G):
    """(kısa resim yazısı, uzun liste) — resim yazısı 1024 karakteri geçmez, tam liste ayrı mesaja gider."""
    H = G["hisseler"]
    bugun = G["gun"] == datetime.now(ET).date().isoformat()
    bas = (f"💡 <b>{'BUGÜN ' if bugun else ''}BU KIRILIMLARDAN GİRSEYDİN</b> · {_gun_ad(G['gun'])}\n"
           f"Telegram'da {G['toplam']} kırılım paylaşıldı · <b>{G['iyi_n']}</b> tanesi en az +%{GIRSEYDIN_MIN:g} yükseldi"
           f" · {G['stop_n']} tanesi stop oldu")
    satir = []
    for h in H:
        satir.append(f"\n<b>#{_h(h['sym'])}</b> · en iyi <b>{fyk(h['en'])}</b>")
        for j, g in enumerate(h["girisler"][:5]):
            satir.append(f"{_RAKAM[j]} {_saat_tr(g['t'])} <code>{fk(g['e'])}</code> → zirve <code>{fk(g['zirve'])}</code> "
                         f"<b>{fyk(g['pk'])}</b> · şimdi {fyk(g['sn'])}"
                         + (" ⚠️ önce stop" if g["not"] == "önce stop" else " ✅" if g["not"].startswith("hedef") else ""))
    dip = ("\n<i>Zirve: girişten sonra görülen en yüksek fiyat. Zirveden satmak her zaman mümkün değildir; "
           "geriye dönük hesap, gerçek işlem değil · yatırım tavsiyesi değildir.</i>")
    kisa = bas + "\n" + "\n".join(f"• <b>#{_h(h['sym'])}</b> {fyk(h['en'])} ({len(h['girisler'])} giriş)" for h in H[:6]) + dip
    uzun = "📋 <b>Girişler tek tek</b>\n<blockquote expandable>" + "\n".join(satir).strip() + "</blockquote>"
    return tg_kisalt(kisa, 1024), uzun


def girseydin_gonder(zorla=False, chat=None):
    G = girseydin_hesap()
    if zorla and not G["toplam"]:                  # hafta sonu / seans öncesi: son işlem gününü göster
        gunler = [x.get("day") for x in engine.signals if x.get("day") and f"s:{x['id']}" in tg.msg]
        if gunler:
            G = girseydin_hesap(max(gunler))
    if not G["hisseler"]:
        if zorla:
            tg.send(f"💡 Bugün Telegram'da paylaşılan kırılımlardan en az +%{GIRSEYDIN_MIN:g} yükselen olmadı "
                    f"({G['toplam']} kırılım).", chat=chat)
        return False
    kisa, uzun = girseydin_tg(G)
    ch = None
    if gorsel:
        v = dict(G, gun_ad=_gun_ad(G["gun"]),
                 baslik=("Bugün bu" if G["gun"] == datetime.now(ET).date().isoformat() else "Bu") + " kırılımlardan girseydin")
        ch = {"fn": lambda v=v: gorsel.girseydin_kart(v)}
    tg.send(kisa, ch, quiet=True, konu="rapor", chat=chat)
    tg.send(uzun, quiet=True, konu="rapor", chat=chat)
    try:
        girseydin_arsivle(G)
    except Exception as e:
        log.debug("Girseydin arşivi yazılamadı: %s", e)
    if not chat and not zorla:
        GIRSEYDIN["gun"] = G["gun"]
        _kademe_kaydet()
    return True


# ----------------------------------------------------------------- 📜 şeffaf sicil · 🗂 arşiv · 💬 geri bildirim
SICIL = {}                 # sinyal id -> Telegram'a gönderildiği an (kalıcı: yedekte)
_SICIL_C = {"t": 0.0, "gun": None, "d": None}


def sicil_ekle(sid, t=None):
    if sid in SICIL:
        return
    SICIL[sid] = int(t or time.time())
    if len(SICIL) > 4000:
        for k_ in sorted(SICIL, key=SICIL.get)[:1000]:
            SICIL.pop(k_, None)
    backup.data["sicil"] = SICIL
    backup.dirty = True
    _SICIL_C["d"] = None


def sicil_ozet(gun=30):
    """Telegram'a giden her sinyal (gönderim saatiyle) ve sonucu: kazanan da kaybeden de."""
    if _SICIL_C["d"] is not None and _SICIL_C["gun"] == gun and time.time() - _SICIL_C["t"] < 60:
        return _SICIL_C["d"]
    cut = time.time() - gun * 86400
    L = []
    for sid, t in SICIL.items():
        if t < cut:
            continue
        x = engine.by_id.get(sid)
        if not x:
            continue
        bitti = x.get("st") in ("hedef", "stop", "süre") and x.get("r") is not None
        L.append({"id": sid, "sym": x["sym"], "dir": x.get("dir", 1), "setup": x.get("setup"),
                  "ad": sinyal.SETUP_AD.get(x.get("setup"), x.get("setup")), "t": t, "ts": x.get("t"),
                  "e": x.get("e"), "s": x.get("s"), "h": x.get("h"), "hedefler": x.get("hedefler"), "conf": x.get("conf"),
                  "st": x.get("st"), "pct": sig_yuzde(x) if bitti else None, "xt": x.get("xt"), "ses": x.get("ses")})
    L.sort(key=lambda y: -y["t"])
    biten = [y for y in L if y["pct"] is not None]
    ps = [y["pct"] for y in biten]
    ay, gn = {}, {}
    for y in biten:
        d_ = datetime.fromtimestamp(y["t"], TR)
        ay.setdefault(d_.strftime("%Y-%m"), []).append(y["pct"])
        gn.setdefault(d_.strftime("%Y-%m-%d"), []).append(y["pct"])
    oz = lambda a: {"n": len(a), "wr": round(100 * sum(1 for v in a if v > 0) / len(a)) if a else None,
                    "avg": round(sum(a) / len(a), 2) if a else None, "tot": round(sum(a), 1) if a else None}
    d = {"gun": gun, "liste": L[:400], "ozet": dict(oz(ps), paylasilan=len(L), acik=len(L) - len(biten),
                                                     en_iyi=max(ps) if ps else None, en_kotu=min(ps) if ps else None),
         "aylar": [dict(oz(v), ay=k) for k, v in sorted(ay.items())],
         "gunler": [dict(oz(v), gun=k) for k, v in sorted(gn.items())][-30:],
         "ilk": min(SICIL.values()) if SICIL else None}
    _SICIL_C.update(t=time.time(), gun=gun, d=d)
    return d


def _seri_kucult(seri, n=90):
    if len(seri) <= n:
        return [(int(t), round(c, 4)) for t, c in seri]
    adim = len(seri) / n
    return [(int(seri[int(i * adim)][0]), round(seri[int(i * adim)][1], 4)) for i in range(n)] + \
        [(int(seri[-1][0]), round(seri[-1][1], 4))]


def girseydin_arsivle(G):
    A = backup.data.setdefault("girseydin_arsiv", {})
    A[G["gun"]] = {"gun": G["gun"], "toplam": G["toplam"], "iyi_n": G["iyi_n"], "stop_n": G["stop_n"],
                   "hisseler": [{"sym": h["sym"], "en": round(h["en"], 2), "seri": _seri_kucult(h.get("seri") or []),
                                 "girisler": [{k_: (round(v_, 4) if isinstance(v_, float) else v_) for k_, v_ in g.items()
                                               if k_ in ("t", "e", "zirve", "zt", "pk", "sn", "not")}
                                              for g in h["girisler"][:5]]} for h in G["hisseler"][:8]]}
    for k_ in sorted(A)[:-30]:
        A.pop(k_, None)
    backup.dirty = True
    _KART.clear()


def kademe_arsivle(sig, iz):
    A = backup.data.setdefault("kademe_arsiv", [])
    if any(a.get("sid") == sig["id"] for a in A[-50:]):
        return
    A.append({"sid": sig["id"], "gun": sig.get("day"), "sym": sig["sym"], "setup": sig.get("setup"), "t": sig["t"],
              "e": sig["e"], "s": sig["s"], "ks": [round(k, 4) for k in iz["ks"]], "gel": iz["gel"],
              "stop_t": iz["stop_t"], "zirve": round(iz["zirve"], 4), "zt": iz["zt"], "son": round(iz["son"], 4)})
    del A[:-300]
    backup.dirty = True


_KART = {}


def arsiv_kart(tur, anahtar):
    """Arşivdeki bir günün / kademenin paylaşılabilir resmi (önbellekli)."""
    k = (tur, anahtar)
    if k in _KART:
        return _KART[k]
    png = None
    if tur == "girseydin":
        G = (backup.data.get("girseydin_arsiv") or {}).get(anahtar)
        if G:
            bugun = anahtar == datetime.now(ET).date().isoformat()
            png = gorsel.girseydin_kart(dict(G, gun_ad=_gun_ad(anahtar),
                                             baslik=("Bugün bu" if bugun else "Bu") + " kırılımlardan girseydin"))
    elif tur == "hafta":
        H = (backup.data.get("hafta_arsiv") or {}).get(anahtar)
        if H:
            png = gorsel.haftalik_kart(H)
    elif tur == "kademe":
        a = next((x for x in reversed(backup.data.get("kademe_arsiv") or []) if x.get("sid") == anahtar), None)
        if a:
            bit = (a["gel"][-1] or a["t"]) + 20 * 60
            rows = [r for r in _mumlar_sonra(a["sym"], a["t"] - 3600) if r[0] <= bit]
            b5 = formasyon.to5m(rows)[-72:] if rows else []
            png = gorsel.kademe_kart(b5, {"sym": a["sym"], "giris": a["e"], "stop": a["s"], "ks": a["ks"], "gel": a["gel"],
                                          "t_sig": a["t"], "son": a.get("son"), "zirve": a.get("zirve"), "zt": a.get("zt"),
                                          "stop_t": a.get("stop_t")})
    if png:
        if len(_KART) > 40:
            _KART.clear()
        _KART[k] = png
    return png


GERI = {"ip": {}, "gun": None, "n": 0}


def geri_bildirim_ekle(metin, iletisim, ip):
    now = time.time()
    g = datetime.now(TR).date().isoformat()
    if GERI["gun"] != g:
        GERI.update(gun=g, n=0)
    L = [t for t in GERI["ip"].get(ip, []) if now - t < 3600]
    if len(L) >= 3 or GERI["n"] >= 60:
        return "Çok fazla mesaj gönderildi, biraz sonra tekrar dene."
    L.append(now)
    GERI["ip"][ip] = L
    GERI["n"] += 1
    kayit = {"t": int(now), "metin": metin[:1500], "iletisim": iletisim[:120]}
    A = backup.data.setdefault("geri", [])
    A.append(kayit)
    del A[:-200]
    backup.dirty = True
    if tg.ok and TG_ADMIN:
        tg.send(f"💬 <b>Siteden geri bildirim</b>\n{_h(kayit['metin'])}"
                + (f"\n<i>İletişim: {_h(kayit['iletisim'])}</i>" if kayit["iletisim"] else ""), chat=TG_ADMIN)
    return None


# ---- herkese açık Telegram komutları (bota özelden): fiyat alarmı
HALK_YARDIM = ("🤖 <b>$ABDBOT</b> · ABD borsası kırılım takibi (paper trade)\n\n"
               "⏰ <b>Fiyat alarmı</b>\n/alarm WFF 12,50 — fiyat 12,50'ye gelince sana özelden yazarım\n"
               "/alarmlar — kurduğun alarmlar\n/alarmsil WFF — o hissedeki alarmlarını sil\n\n"
               "🎓 <b>Mini kurs</b>\n/ders 1 — kırılım okumayı 5 kısa derste öğren\n\n"
               "🧠 <b>Bot ne öğrendi</b>\n/ogren — sinyal saatleri ve botun kendini nasıl ayarladığı\n\n"
               "En fazla 5 alarm kurabilirsin; sadece botun takip ettiği hisselerde çalışır. Yatırım tavsiyesi değildir.")
_HALK_SAY = {}


async def tg_halk_komut(text, chat):
    """Yönetici olmayan kullanıcılar (özel sohbet): /start, /alarm, /alarmlar, /alarmsil."""
    now = time.time()
    L = [t for t in _HALK_SAY.get(chat, []) if now - t < 3600]
    if len(L) >= 30:
        return
    L.append(now)
    _HALK_SAY[chat] = L
    parts = text.strip().split()
    cmd = parts[0].split("@")[0].lower().lstrip("/")
    arg = [x.upper() for x in parts[1:]]
    send = lambda html: tg.send(html, chat=chat)
    if cmd == "start" and arg and arg[0].startswith("ALARM_"):
        x = arg[0].split("_")
        if len(x) >= 3:
            arg = [x[1], x[2].replace("-", ".")]
            cmd = "alarm"
    if cmd in ("start", "yardim", "yardım", "help"):
        send(HALK_YARDIM)
    elif cmd in ("ders", "kurs"):
        try:
            send(ders_tg(int(arg[0]) - 1 if arg else 0))
        except ValueError:
            send(ders_tg(-1))
    elif cmd in ("ogren", "öğren"):
        send(ogren_tg())
    elif cmd == "alarm":
        if len(arg) < 2:
            send("Kullanım: /alarm WFF 12,50")
            return
        sym = re.sub(r"[^A-Z.\-]", "", arg[0])[:8]
        try:
            p_ = float(arg[1].replace(",", "."))
        except ValueError:
            send("Fiyatı sayı olarak yaz: /alarm WFF 12,50")
            return
        if sym not in store.bars:
            send(f"#{_h(sym)} şu an botun takip listesinde değil; alarm kurulamadı. Sitede o hisseyi açınca bir süre takip edilir.")
            return
        benim = [a for a in tg.alarms if str(a.get("chat")) == str(chat)]
        if len(benim) >= 5 or len(tg.alarms) >= 300:
            send("En fazla 5 alarm kurabilirsin. Silmek için: /alarmsil HİSSE")
            return
        now_p = _px(sym)
        yon = ("üst" if p_ >= now_p else "alt") if now_p else "üst"
        tg.alarms.append({"sym": sym, "p": p_, "yon": yon, "t": int(now), "chat": chat})
        tg.persist()
        send(f"⏰ Alarm kuruldu: #{_h(sym)} {fk(p_)} {'üstüne çıkınca' if yon == 'üst' else 'altına inince'}"
             + (f" (şu an {fk(now_p)})" if now_p else ""))
    elif cmd == "alarmlar":
        benim = [a for a in tg.alarms if str(a.get("chat")) == str(chat)]
        send("⏰ <b>Alarmların</b>\n" + ("\n".join(f"#{_h(a['sym'])} {fk(a['p'])} {a['yon']}" for a in benim) or "Kurulu alarm yok."))
    elif cmd in ("alarmsil", "sil"):
        sym = re.sub(r"[^A-Z.\-]", "", arg[0])[:8] if arg else ""
        once = len(tg.alarms)
        tg.alarms = [a for a in tg.alarms if not (str(a.get("chat")) == str(chat) and (not sym or a["sym"] == sym))]
        tg.persist()
        send(f"🗑 {once - len(tg.alarms)} alarm silindi.")


# ----------------------------------------------------------------- 📅 haftalık rapor kartı · 🗳 anket · 🎓 mini kurs
def hafta_anahtar(t=None):
    iso = datetime.fromtimestamp(t or time.time(), TR).isocalendar()
    return f"{iso[0]}-H{iso[1]:02d}"


def haftalik_hesap():
    """Son 7 gün: Telegram'a giden sinyallerin gerçek sonucu (kazanan da kaybeden de)."""
    now = time.time()
    cut = now - 7 * 86400
    pay, biten = 0, []
    for sid, t in SICIL.items():
        if t < cut:
            continue
        x = engine.by_id.get(sid)
        if not x:
            continue
        pay += 1
        if x.get("st") in ("hedef", "stop", "süre") and x.get("r") is not None:
            v = sig_yuzde(x)
            if v is not None:
                biten.append({"sym": x["sym"], "pct": round(v, 2), "ad": sinyal.SETUP_AD.get(x.get("setup"), x.get("setup")), "t": t})
    ps = [b["pct"] for b in biten]
    kad = [a for a in (backup.data.get("kademe_arsiv") or []) if (a.get("t") or 0) >= cut]
    gy = None
    for g, G in (backup.data.get("girseydin_arsiv") or {}).items():
        try:
            if datetime.fromisoformat(g).replace(tzinfo=TR).timestamp() < cut - 86400:
                continue
        except Exception:
            continue
        for h in G.get("hisseler") or []:
            if gy is None or h["en"] > gy["en"]:
                gy = {"sym": h["sym"], "en": h["en"], "gun": g}
    bas = datetime.fromtimestamp(cut + 3600, TR)
    bit = datetime.fromtimestamp(now, TR)
    return {"anahtar": hafta_anahtar(), "aralik": f"{bas.day} {_AY[bas.month - 1]} – {bit.day} {_AY[bit.month - 1]}",
            "paylasilan": pay, "n": len(ps), "wr": round(100 * sum(1 for v in ps if v > 0) / len(ps)) if ps else None,
            "avg": round(sum(ps) / len(ps), 2) if ps else None, "tot": round(sum(ps), 1) if ps else None,
            "en_iyi": _hisse_tekil(sorted(biten, key=lambda b: -b["pct"]))[:3], "kademe": len(kad), "girseydin": gy}


def _hisse_tekil(L):
    gor, out = set(), []
    for b in L:
        if b["sym"] not in gor:
            gor.add(b["sym"])
            out.append(b)
    return out


def haftalik_tg(H):
    out = [f"📅 <b>HAFTALIK RAPOR</b> · {H['aralik']}",
           f"Telegram'da <b>{H['paylasilan']}</b> sinyal paylaşıldı · {H['n']} tanesi sonuçlandı"]
    if H["n"]:
        out.append(f"✅ Kazanan <b>%{H['wr']}</b> · işlem başı ortalama <b>{_p_(H['avg'], 2)}</b>")
    if H["en_iyi"]:
        out.append("🏆 Haftanın en iyileri: " + " · ".join(f"#{_h(b['sym'])} {_p_(b['pct'], 1)}" for b in H["en_iyi"]))
    if H["kademe"]:
        out.append(f"🏁 {H['kademe']} kez tüm kademeler tamamlandı")
    if H["girseydin"]:
        out.append(f"💡 En iyi girseydin: #{_h(H['girseydin']['sym'])} {fyk(H['girseydin']['en'])} (zirveye göre)")
    out.append("<i>Kazanan da kaybeden de sayıldı · paper trade · yatırım tavsiyesi değildir</i>")
    return "\n".join(out)


def haftalik_gonder(chat=None):
    H = haftalik_hesap()
    if not H["paylasilan"] and not chat:
        return False
    A = backup.data.setdefault("hafta_arsiv", {})
    A[H["anahtar"]] = H
    for k_ in sorted(A)[:-26]:
        A.pop(k_, None)
    backup.dirty = True
    _KART.pop(("hafta", H["anahtar"]), None)
    ch = {"fn": lambda h=H: gorsel.haftalik_kart(h)} if gorsel else None
    tg.send(haftalik_tg(H), ch, konu="rapor", chat=chat, quiet=True)
    return True


def anket_secenek():
    """Geçen hafta Telegram'da en çok konuşulan hisseler (yoksa günün en çok yükselenleri)."""
    cut = time.time() - 7 * 86400
    say = {}
    for sid, t in SICIL.items():
        x = engine.by_id.get(sid)
        if x and t >= cut:
            say[x["sym"]] = say.get(x["sym"], 0) + 1
    syms = [s_ for s_, _ in sorted(say.items(), key=lambda kv: -kv[1])][:4]
    for g in (MARKET.get("gain") or []):
        if len(syms) >= 4:
            break
        s_ = g.get("s") if isinstance(g, dict) else None
        if s_ and s_ not in syms:
            syms.append(s_)
    for s_ in ("NVDA", "TSLA", "PLTR", "SOFI"):
        if len(syms) >= 4:
            break
        if s_ not in syms:
            syms.append(s_)
    return syms[:4]


async def anket_gonder(chat=None):
    q = "Bu hafta hangi hisseyi birlikte izleyelim? 👀"
    opts = [f"#{s_}" for s_ in anket_secenek()] + ["Başka (yorumlara yaz)"]
    hedef = chat or TG_CHAT
    js = await tg.api("sendPoll", chat_id=hedef, question=q, options=[{"text": o} for o in opts], is_anonymous=True)
    if not js.get("ok"):
        js = await tg.api("sendPoll", chat_id=hedef, question=q, options=opts, is_anonymous=True)
    return bool(js.get("ok"))


DERSLER = [
    {"b": "Destek, direnç ve kırılım", "m": [
        "Fiyat bir seviyeye birkaç kez gelip geri dönüyorsa orada satıcı bekliyor demektir: buna <b>direnç</b> denir. Alttan dönülen seviye ise <b>destek</b>.",
        "<b>Kırılım</b>, fiyatın direncin üstünde mum kapatmasıdır. Mumun içinde iğne atıp geri düşmesi kırılım sayılmaz; kapanış önemlidir.",
        "En güçlü seviyeler: günün tepesi, öncesi seansın tepesi, dünün tepesi ve 2,00 · 5,00 · 10,00 gibi tam sayılar. Bot planlarını bu seviyelere çizer.",
        "Kırılan direnç çoğu zaman yeni destek olur. Fiyat bu seviyeye geri gelip tutunursa buna <b>retest</b> denir; ikinci giriş fırsatıdır."],
     "s": "Fiyat 4,00'ü iğneyle geçip 3,95'te kapattı. Kırılım oldu mu?", "c": "Hayır. Kırılım için mumun seviyenin üstünde kapanması gerekir."},
    {"b": "Hacim onayı ve sahte kırılım", "m": [
        "Hacim, o dakikada el değiştiren hisse sayısıdır. Gerçek kırılımda alıcılar gelir: hacim son mumların ortalamasının en az 1,5 katı olur.",
        "Mumun kapanışı da önemli: kırılım mumu tepesine yakın kapanmalı (üst %40). Uzun üst iğne satıcıların hâlâ orada olduğunu gösterir.",
        "<b>Sahte kırılım</b>: fiyat seviyeyi geçer ama hemen sonraki mum tekrar altına kapanır. Bot bunu görünce planı kapatır ve Telegram'a '⚠️ sahte kırılım' yazar.",
        "Küçük hisselerde haber yoksa kırılımlar daha sık sahte çıkar. Bu yüzden bot haberi ve hacmi birlikte arar."],
     "s": "Seviye kırıldı ama hacim ortalamanın yarısı. Ne düşünmeli?", "c": "Onay zayıf; sahte kırılım riski yüksek. Bot bu durumda girmez."},
    {"b": "Stop, risk ve lot: 1R kuralı", "m": [
        "<b>Stop</b>, fikrinin yanlış çıktığı fiyattır. Girişten önce belli olmalı; sonradan aşağı çekilmez.",
        "Giriş ile stop arasındaki mesafeye <b>1R</b> (bir birim risk) denir. Hedefler de bu birimle ölçülür: 2R hedef, riskin iki katı kâr demek.",
        "Lot hesabı: Sermaye × risk yüzdesi ÷ stop mesafesi = adet. 1.000 $ sermaye, %1 risk, 1 $ stop mesafesi → 10 adet. Stop olursa kayıp 10 $ olur.",
        "Sitede Araçlar → Risk / lot hesaplayıcı bunu senin için yapar."],
     "s": "Giriş 5,00, stop 4,50, risk 20 $. Kaç adet?", "c": "Stop mesafesi 0,50 $ → 20 ÷ 0,50 = 40 adet."},
    {"b": "Kademeli kâr: K1, K2, K3", "m": [
        "Bot hedefi tek nokta yerine üç kademeye böler: <b>K1</b> = giriş + 1R, <b>K2</b> = + 2R, <b>K3</b> = + 3R.",
        "K1 gelince pozisyonun yarısı satılır ve stop girişe çekilir: artık işlem zarar yazmaz. Kalan kısım için <b>iz süren stop</b> fiyatı arkadan takip eder.",
        "Böylece küçük hareketlerde kâr cebe girer, büyük koşularda (WFF gibi) kalan kısım K3'e ve ötesine taşınır.",
        "Üç kademe de gelince Telegram'a 🏁 'tüm kademeler tamam' kartı düşer. Stop önce geldiyse bu da kartta açıkça yazar."],
     "s": "Giriş 10, stop 9. K2 kaç?", "c": "1R = 1 $ → K2 = 10 + 2 = 12."},
    {"b": "Formasyonlar: kama, flama, çift dip", "m": [
        "<b>Düşen kama</b>: fiyat düşüyor ama dipler gittikçe daha az düşüyor, çizgiler daralıyor. Üst çizgi hacimle kırılınca yükseliş beklenir; hedef kamanın başladığı tepe.",
        "<b>Boğa flaması</b>: sert yükselişten (direk) sonra dar, hafif aşağı eğimli bir mola. Kanal yukarı kırılınca direk boyu kadar yükseliş beklenir.",
        "<b>Çift dip</b>: fiyat aynı seviyeden iki kez döner; aradaki tepe (boyun) kırılınca yükseliş beklenir.",
        "Formasyonlar rastgele hareketlerde de oluşur. Bot hangisinin gerçekten işe yaradığını Karne'de ölçer; tutmayanı kendisi susturur."],
     "s": "Flamanın hedefi nasıl hesaplanır?", "c": "Kırılım noktasına direğin boyu eklenir."},
]


def ders_tg(i):
    if not (0 <= i < len(DERSLER)):
        return "Kullanım: /ders 1 … /ders " + str(len(DERSLER))
    d = DERSLER[i]
    return (f"🎓 <b>Ders {i + 1}/{len(DERSLER)} · {d['b']}</b>\n\n" + "\n\n".join("• " + m for m in d["m"])
            + f"\n\n❓ <b>Kendini dene:</b> {d['s']}\n<tg-spoiler>{d['c']}</tg-spoiler>"
            + (f"\n\nSonraki: /ders {i + 2}" if i + 1 < len(DERSLER) else "\n\nKurs bitti 🎉 · paper trade · yatırım tavsiyesi değildir"))


def ogrenme_haftalik():
    """Bu hafta bot ne öğrendi: işe yarayan / yaramayan koşullar ve lot değişen kurgular."""
    ins = learner.insights(top=3)
    rows = {r["k"]: r["durum"] for r in learner.group_rows()}
    eski = backup.data.get("ogren_hafta") or {}
    out = ["🎓 <b>Bu hafta bot ne öğrendi</b>"]
    if ins["good"]:
        out.append("✅ İşe yarayanlar: " + "; ".join(f"{_h(r['k'])} ({r['avg']:+.2f}R, {r['n']})" for r in ins["good"]))
    if ins["bad"]:
        out.append("❌ Kaçınılanlar: " + "; ".join(f"{_h(r['k'])} ({r['avg']:+.2f}R, {r['n']})" for r in ins["bad"]))
    deg = [f"{_h(k)}: {_h(eski[k].split(' · ')[0])} → {_h(v.split(' · ')[0])}" for k, v in rows.items()
           if k in eski and eski[k] != v][:6]
    if deg:
        out.append("🔁 Lotu değişen kurgular:\n" + "\n".join("• " + x for x in deg))
    elif eski:
        out.append("🔁 Bu hafta kurgu değerlendirmelerinde değişiklik olmadı.")
    out.append(f"📚 Toplam öğrenilen sonuç: {ins['n']} · ortalama {(ins['avg'] or 0):+.2f}R")
    backup.data["ogren_hafta"] = rows
    backup.dirty = True
    return "\n".join(out)


# ---- anlık piyasa uyarıları
_UY = {"spy": deque(maxlen=80), "son": {}, "hava": None, "vix": set(), "vix_gun": None, "halt": {}, "bil": set()}


def _uyari(key, html, cooldown=2700, loud=True, sym=None):
    now = time.time()
    if now - _UY["son"].get(key, 0) < cooldown:
        return
    _UY["son"][key] = now
    feed_add("rapor", sym or "", re.sub(r"<[^>]+>", "", html.split("\n")[0]), sub=re.sub(r"<[^>]+>", "", "\n".join(html.split("\n")[1:])),
             tone="bilgi", extra={"tg_skip": 1})
    if tg.ok and PUSH_PREF.get("tg_uyari", 1):
        tg.send(html, sym=sym, quiet=not loud, konu="uyari")
    if PUSH_PREF.get("push_islem"):
        push.notify(re.sub(r"<[^>]+>", "", html.split("\n")[0]), re.sub(r"<[^>]+>", "", " ".join(html.split("\n")[1:]))[:180],
                    tag=f"uyari-{key}")


async def piyasa_uyari_loop():
    await asyncio.sleep(60)
    while True:
        await asyncio.sleep(30)
        try:
            now = time.time()
            ses = cal.session(now)
            # 1) SPY 15 dakikada %1
            p = _px("SPY")
            if p and ses == "regular":
                _UY["spy"].append((now, p))
                old = [x for x in _UY["spy"] if 840 <= now - x[0] <= 960]
                if old:
                    ch = (p / old[0][1] - 1) * 100
                    if ch <= -1.0:
                        _uyari("spy-", f"📉 <b>PİYASA SERT DÜŞÜYOR</b>\nSPY son 15 dakikada {ch:+.2f}% ({fp_(p)}). "
                                       "Bot yeni alışlarda temkinli; açık pozisyonların stopları takipte.")
                    elif ch >= 1.0:
                        _uyari("spy+", f"📈 <b>PİYASA SERT YÜKSELİYOR</b>\nSPY son 15 dakikada {ch:+.2f}% ({fp_(p)}).", loud=False)
            elif ses != "regular":
                _UY["spy"].clear()
            # 2) piyasa havası değişti
            et = HAVA.get("etiket")
            if et and et != "bilinmiyor":
                if _UY["hava"] and et != _UY["hava"] and ses in ("pre", "regular"):
                    ikon = {"Riskli": "🌧", "Güçlü": "☀️", "Normal": "⛅"}.get(et, "")
                    _uyari("hava", f"{ikon} <b>Piyasa havası: {_h(_UY['hava'])} → {_h(et)}</b>\n{_h(', '.join(HAVA.get('neden') or []))}"
                                   + ("\nBot riskli havada lotu küçültür." if et == "Riskli" else ""),
                           cooldown=1800, loud=et == "Riskli")
                _UY["hava"] = et
            # 3) VIX eşikleri
            v = HAVA.get("vix")
            gun = datetime.now(ET).date()
            if _UY["vix_gun"] != gun:
                _UY["vix_gun"], _UY["vix"] = gun, set()
            if v:
                for esik in (20, 25, 30, 40):
                    if v >= esik and esik not in _UY["vix"]:
                        _UY["vix"].add(esik)
                        if ses != "closed":
                            _uyari(f"vix{esik}", f"😨 <b>Korku endeksi VIX {v:.1f}</b> ({esik} üstüne çıktı)\n"
                                                 "Oynaklık yüksek: stoplar daha kolay patlar, bot lotu küçültür.", cooldown=0)
            # 4) olası işlem durdurma (halt): koşan / açık pozisyonlu hissede fiyat aniden kesildi
            if ses == "regular":
                izle = set(scanner.runners) | {q["sym"] for q in bot.open_positions()}
                for sym in izle:
                    lv = store.live.get(sym)
                    if not lv:
                        continue
                    h = _UY["halt"].setdefault(sym, {"ts": deque(maxlen=40), "on": False, "px": None})
                    if not h["ts"] or lv["t"] != h["ts"][-1]:
                        if h["on"]:
                            ch = (lv["p"] / h["px"] - 1) * 100 if h["px"] else 0
                            h["on"] = False
                            _uyari(f"halt-{sym}", f"▶️ <b>#{_h(sym)} işleme yeniden açıldı</b>\nŞimdi {fp_(lv['p'])} "
                                                  f"(durmadan öncekine göre {ch:+.1f}%)", cooldown=60, sym=sym)
                        h["ts"].append(lv["t"])
                    aktif = len({int(t // 60) for t in h["ts"] if now - t < 900})
                    if not h["on"] and now - lv["t"] > 300 and aktif >= 7:
                        h["on"], h["px"] = True, lv["p"]
                        _uyari(f"halt-{sym}", f"⛔ <b>#{_h(sym)} işlemi durdurulmuş olabilir</b>\n5 dakikadır işlem gelmiyor "
                                              f"(son fiyat {fp_(lv['p'])}). Sert hareketlerden sonra borsa geçici durdurma yapar.",
                               cooldown=600, sym=sym)
            # 5) yüksek etkili ekonomik veri 15 dk sonra
            for e in EKO["list"]:
                if e["etki"] == "yüksek" and 0 < e["t"] - now <= 900:
                    _uyari(f"eko-{e['t']}-{e['en']}", f"📅 <b>15 dk sonra: {_h(e['ad'])}</b> ({datetime.fromtimestamp(e['t'], TR).strftime('%H:%M')} TR)\n"
                                                      f"Beklenti {_h(e['beklenti'] or '—')} · önceki {_h(e['onceki'] or '—')}\n"
                                                      "Veri saatinde fiyat sert oynar; bot −5/+15 dk arası yeni işlem açmaz.",
                           cooldown=86400, loud=True)
            # 6) günlük zarar limiti yaklaşıyor / doldu
            lim = float(BOT_CFG.get("daily_loss") or 0)
            tp = bot.today_pnl()
            if lim > 0 and tp <= -0.7 * lim:
                dolu = tp <= -lim
                _uyari(f"limit{'d' if dolu else 'y'}-{gun}",
                       (f"🛑 <b>Günlük zarar limiti doldu</b> ({tp:+.2f} $ / -{lim:.0f} $)\nBot bugün yeni işlem açmayacak."
                        if dolu else f"⚠️ <b>Günlük zarar limitine yaklaşıldı</b> ({tp:+.2f} $ / -{lim:.0f} $)\n"
                                     "Limit dolarsa bot bugün yeni işlem açmaz."), cooldown=86400)
            # 7) açık pozisyonda bilanço
            for q in bot.open_positions():
                b = bilanco_durum(q["sym"])
                k = (q["sym"], str(gun))
                if b in ("bugün", "yarın") and k not in _UY["bil"]:
                    _UY["bil"].add(k)
                    z = ((EARN.get(q["sym"]) or {}).get((gun if b == "bugün" else gun + timedelta(days=1)).isoformat()) or "")
                    tg.send(f"📅 <b>#{_h(q['sym'])} bilanço {b}</b>" + (f" ({'açılıştan önce' if z == 'önce' else 'kapanıştan sonra'})" if z else "")
                            + "\nAçık pozisyon var: bilanço saatinde fiyat sert oynar.", sym=q["sym"], reply=f"p:{q['id']}",
                            konu="bot")
        except Exception as e:
            log.warning("Piyasa uyarısı hatası: %s", e)


# ----------------------------------------------------------------- ekonomik takvim (Forex Factory haftalık, ücretsiz)
EKO = {"list": [], "st": "henüz çekilmedi", "t": 0}
EKO_TR = (("fomc statement", "Fed faiz kararı açıklaması"), ("federal funds rate", "Fed faiz kararı"),
          ("fomc press conference", "Fed başkanı basın toplantısı"), ("fomc meeting minutes", "Fed toplantı tutanakları"),
          ("fed chair", "Fed Başkanı konuşuyor"), ("core cpi", "Çekirdek enflasyon (TÜFE)"), ("cpi", "Enflasyon (TÜFE)"),
          ("core ppi", "Çekirdek üretici fiyatları (ÜFE)"), ("ppi", "Üretici fiyatları (ÜFE)"),
          ("core pce", "Çekirdek PCE enflasyonu"), ("pce", "PCE enflasyonu"),
          ("non-farm employment", "Tarım dışı istihdam"), ("unemployment rate", "İşsizlik oranı"),
          ("unemployment claims", "Haftalık işsizlik başvuruları"), ("adp", "ADP özel sektör istihdamı"),
          ("jolts", "JOLTS iş ilanları"), ("average hourly earnings", "Saatlik kazançlar"),
          ("advance gdp", "Büyüme (GSYH, öncü)"), ("gdp", "Büyüme (GSYH)"), ("core retail sales", "Çekirdek perakende satışlar"),
          ("retail sales", "Perakende satışlar"), ("ism manufacturing", "ISM imalat endeksi"),
          ("ism services", "ISM hizmet endeksi"), ("consumer sentiment", "Tüketici güveni (Michigan)"),
          ("cb consumer confidence", "Tüketici güveni (Conference Board)"), ("durable goods", "Dayanıklı mal siparişleri"),
          ("crude oil inventories", "Ham petrol stokları"), ("building permits", "İnşaat izinleri"),
          ("housing starts", "Konut başlangıçları"), ("existing home sales", "İkinci el konut satışları"),
          ("new home sales", "Yeni konut satışları"), ("empire state", "Empire State imalat endeksi"),
          ("philly fed", "Philadelphia Fed endeksi"), ("flash manufacturing pmi", "İmalat PMI (öncü)"),
          ("flash services pmi", "Hizmet PMI (öncü)"), ("trade balance", "Dış ticaret dengesi"))


def eko_tr(title):
    t = (title or "").lower()
    return next((tr for k, tr in EKO_TR if k in t), title)


async def eko_loop():
    """Haftalık takvim 6 saatte bir çekilir; GitHub yedeğinde saklanır (sık yeniden başlamada 429 almamak için)."""
    await asyncio.sleep(25)
    kayit = backup.data.get("eko") or {}
    if kayit.get("list"):
        EKO.update(list=kayit["list"], t=kayit.get("t", 0), st=f"yedekten ({len(kayit['list'])} veri)")
        MARKET["eko"] = EKO["list"]
        _mkt_ver[0] += 1
    bekle = 0
    while True:
        yas = time.time() - EKO["t"]
        hafta_eski = EKO["list"] and max(e["t"] for e in EKO["list"]) < time.time() - 86400
        if EKO["list"] and yas < 6 * 3600 and not hafta_eski:
            await asyncio.sleep(min(6 * 3600 - yas, 3600) + 5)
            continue
        if bekle:
            await asyncio.sleep(bekle)
        try:
            async with httpx.AsyncClient(timeout=20, follow_redirects=True) as c:
                r = await c.get("https://nfs.faireconomy.media/ff_calendar_thisweek.json",
                                headers={"User-Agent": "Mozilla/5.0 abdbot"})
            if r.status_code == 429:
                EKO["st"] = "kaynak çok sık istek dedi (429); 2 saat sonra tekrar denenecek" + (", eski liste kullanılıyor" if EKO["list"] else "")
                log.info("Ekonomik takvim 429, 2 saat bekleniyor")
                bekle = 2 * 3600
                continue
            r.raise_for_status()
            out = []
            for e in r.json() or []:
                if e.get("country") != "USD":
                    continue
                try:
                    ts = datetime.fromisoformat(str(e.get("date"))).timestamp()
                except Exception:
                    continue
                out.append({"t": int(ts), "ad": eko_tr(e.get("title")), "en": e.get("title"),
                            "etki": {"High": "yüksek", "Medium": "orta", "Low": "düşük"}.get(e.get("impact"), e.get("impact") or ""),
                            "beklenti": e.get("forecast") or "", "onceki": e.get("previous") or "",
                            "gercek": e.get("actual") or ""})
            out.sort(key=lambda x: x["t"])
            EKO.update(list=out, t=int(time.time()), st=f"tamam ({len(out)} veri, {datetime.now(TR).strftime('%H:%M')})")
            MARKET["eko"] = out
            _mkt_ver[0] += 1
            backup.data["eko"] = {"list": out, "t": EKO["t"]}
            backup.dirty = True
            bekle = 0
        except Exception as e:
            EKO["st"] = f"alınamadı: {str(e)[:60]}"
            log.info("Ekonomik takvim alınamadı: %s", e)
            bekle = 1800


def eko_engel(now):
    """Yüksek etkili veri saatinde (−5 dk … +15 dk) yeni işlem açılmaz."""
    if not BOT_CFG.get("eko_dur", 1):
        return None
    for e in EKO["list"]:
        if e["etki"] == "yüksek" and e["t"] - 300 <= now <= e["t"] + 900:
            return f"ekonomik veri saati: {e['ad']} ({datetime.fromtimestamp(e['t'], TR).strftime('%H:%M')} TR), −5/+15 dk işlem yok"
    return None


def eko_bugun():
    gun = datetime.now(TR).date()
    return [e for e in EKO["list"] if e["etki"] == "yüksek" and datetime.fromtimestamp(e["t"], TR).date() == gun]


# ----------------------------------------------------------------- günlük trend (çoklu zaman onayı için)
GUN_TREND = {}


CGD = {}   # sym -> (gün, [çok günlük direnç seviyeleri])


def cgd_hesapla(rows, gun):
    """Son ~66 günlük mumda (bugün hariç) tepe noktaları: iki yanındaki 2'şer günün tepesinden yüksek gün.
    Birbirine %3 yakın tepeler tek seviye; en az 2 kez dönülmüş olanlar direnç (seviye = kümenin en yükseği)."""
    R = [r for r in rows if r[0] < gun][-66:]
    H = [r[2] for r in R]
    tepe = sorted(H[i] for i in range(2, len(H) - 2) if H[i] >= max(H[i - 2:i] + H[i + 1:i + 3]))
    out, kume = [], []
    for h in tepe:
        if kume and h > kume[0] * 1.03:
            if len(kume) >= 2:
                out.append(round(max(kume), 4))
            kume = []
        kume.append(h)
    if len(kume) >= 2:
        out.append(round(max(kume), 4))
    return out[-8:]


def cgd_seviye(sym):
    v = CGD.get(sym)
    return v[1] if v and v[0] == _gun_et() else []


async def cgd_loop():
    """Koşan / izlenen / planlı hisselerin çok günlük dirençleri (günlük mumlar zaten önbellekte, ek yük küçük)."""
    await asyncio.sleep(60)
    while True:
        try:
            gun = _gun_et()
            for sym in list(dict.fromkeys(list(scanner.runners) + list(IZLE) + list(PLAN.planlar)))[:60]:
                if (CGD.get(sym) or ("",))[0] == gun:
                    continue
                rows = await get_daily(sym)
                CGD[sym] = (gun, cgd_hesapla(rows, gun) if rows else [])
                try:
                    KOS_GECMIS[sym] = (gun, kos_gecmis(rows, gun) if rows else {})
                except Exception:
                    pass
                await asyncio.sleep(0.5)
            for k in [k for k, v in CGD.items() if v[0] != gun]:
                del CGD[k]
            for k in [k for k, v in KOS_GECMIS.items() if v[0] != gun]:
                del KOS_GECMIS[k]
        except Exception as e:
            log.debug("Çok günlük direnç hatası: %s", e)
        await asyncio.sleep(120)


# ----------------------------------------------------------------- 🧬 katalizör: haber türü · sıcak tema · eski koşucu · 1./2. gün
KOS_GECMIS = {}   # sym -> (gün, {"eski": son 3 ayın en büyük günlük yükselişi %, "dun": dünkü %})

_HABER_GUCLU = [(r"\bfda\b.*(approv|clear|grant|accept)|breakthrough (therapy|device)|approval", "FDA / onay"),
                (r"acqui|merger|buyout|takeover|to be acquired|definitive agreement|tender offer", "satın alma / birleşme"),
                (r"(nvidia|amazon|microsoft|google|alphabet|apple|meta|openai|tesla|spacex|pentagon|department of (defense|war)|\bdod\b|u\.s\. army|navy|nasa)", "dev şirketle anlaşma (küçük hisse için güçlü)"),
                (r"contract award|awarded .*contract|purchase order|\$\d+(\.\d+)? ?(million|billion) (contract|order|deal)", "büyük sözleşme"),
                (r"record revenue|beats|raises (full.year )?guidance|positive topline|met primary endpoint|statistically significant", "güçlü sonuç / bilanço")]
_HABER_ORTA = [(r"partner|collaborat|agreement|launch|patent|order|expan|milestone|pilot|letter of intent|\bmou\b|strategic", "ortaklık / ürün")]
_HABER_TUZAK = [(r"to present|conference|webinar|participate|fireside|investor day", "konferans haberi (zayıf)"),
                (r"reverse (stock )?split|offering|priced|registered direct|warrant|at.the.market|private placement", "hisse satışı / bölünme"),
                (r"deficiency|delist|non.?compliance|going concern", "borsa uyarısı")]
_TEMA = {"yapay zeka": r"\bai\b|artificial intelligence|gpu|data cent|machine learning|llm|agentic",
         "kuantum": r"quantum", "kripto": r"bitcoin|crypto|blockchain|ethereum|\btoken|solana|digital asset|treasury strategy",
         "savunma / drone": r"defen[cs]e|drone|military|missile|army|counter.uas",
         "nükleer / enerji": r"nuclear|uranium|\bsmr\b|reactor|fusion", "uzay": r"space|satellite|rocket|lunar|orbit",
         "robot": r"robot|humanoid|autonomous", "biyotek": r"\bfda\b|phase [123]|clinical|trial|therap"}
_TEMA_C = {"t": 0, "d": {}}


def kos_gecmis(rows, gun):
    R = [r for r in rows if r[0] < gun][-66:]
    eski, dun = 0.0, None
    for i in range(1, len(R) - 1):                         # dün hariç (dün "2. gün" olarak ayrı sayılır)
        if R[i - 1][4]:
            ch = (R[i][2] / R[i - 1][4] - 1) * 100            # gün içi tepe / önceki kapanış
            eski = max(eski, ch)
    if len(R) >= 2 and R[-2][4]:
        dun = round((R[-1][4] / R[-2][4] - 1) * 100, 1)
    return {"eski": round(eski), "dun": dun}


def _haber(sym):
    return ((scanner.runners.get(sym) or {}).get("news") or {})


def haber_turu_tr(baslik):
    h = (baslik or "").lower()
    for L, p in ((_HABER_TUZAK, -10), (_HABER_GUCLU, 20), (_HABER_ORTA, 8)):
        for rx, ad in L:
            if re.search(rx, h):
                return ad, p
    return None, 0


def tema_bul(baslik):
    h = (baslik or "").lower()
    return [t for t, rx in _TEMA.items() if re.search(rx, h)]


def tema_sayac():
    """Bugün +%20 ve üstü koşan hisselerin haber temaları (60 sn önbellek)."""
    if time.time() - _TEMA_C["t"] < 60:
        return _TEMA_C["d"]
    d = {}
    for sym, r_ in list(scanner.runners.items()):
        if (r_.get("pct") or 0) >= 20:
            for t in tema_bul(((r_.get("news") or {}).get("headline")) or ""):
                d.setdefault(t, set()).add(sym)
    _TEMA_C.update(t=time.time(), d=d)
    return d


def katalizor(sym):
    """Hissenin hikâye puanı: haber türü, haber saati, sıcak tema, eski koşucu, 2. gün. {"puan", "et": [etiketler]}"""
    puan, et = 0, []
    n_ = _haber(sym)
    hb = n_.get("headline") or ""
    tur, p_ = haber_turu_tr(hb)
    if tur:
        puan += p_
        et.append(("🧬 " if p_ > 0 else "⚠️ ") + tur)
    ht = _haber_saat(n_) if n_ else None
    if ht:
        d = datetime.fromtimestamp(ht, ET)
        bugun = datetime.now(ET).date()
        if (d.date() == bugun and (d.hour < 9 or d.hour == 9 and d.minute < 30)) or (d.date() < bugun and d.hour >= 16 and (bugun - d.date()).days <= 3):
            puan += 5
            et.append("📰 taze haber (seans öncesi)")
    tc = tema_sayac()
    for t in tema_bul(hb):
        n = len(tc.get(t) or ())
        if n >= 3:
            puan += 10
            et.append(f"🔥 sıcak tema: {t} ({n} hisse koşuyor)")
            break
    g = (KOS_GECMIS.get(sym) or (None, {}))[1]
    if (g.get("eski") or 0) >= 100:
        puan += 8
        et.append(f"🏃 eski koşucu (3 ayda bir gün +%{g['eski']})")
    if (g.get("dun") or 0) >= 50:
        puan -= 10
        et.append(f"⚠️ 2. gün (dün {fy(g['dun'])}): ilk günden sonra düşüş riski")
    return {"puan": puan, "et": et}


def gunluk_trend(sym):
    return (GUN_TREND.get(sym) or (0, 0))[1]


async def gun_trend_loop():
    await asyncio.sleep(90)
    while True:
        for sym in list(dict.fromkeys(SYMBOLS + list(scanner.runners))):
            try:
                rows = await get_daily(sym)
                closes = [r[4] for r in rows][-120:]
                tr = 0
                if len(closes) >= 50:
                    e20 = analiz.ema(closes, 20)[-1]
                    e50 = analiz.ema(closes, 50)[-1]
                    c = closes[-1]
                    tr = 1 if c > e20 > e50 else (-1 if c < e20 < e50 else 0)
                elif len(closes) >= 10:
                    tr = 1 if closes[-1] > sum(closes[-10:]) / 10 else -1
                GUN_TREND[sym] = (time.time(), tr)
            except Exception:
                pass
            await asyncio.sleep(1.5)
        await asyncio.sleep(2 * 3600)


# ----------------------------------------------------------------- işlem günlüğü + hisse karşılaştırma
def gunluk_payload(gun=30):
    cut = time.time() - gun * 86400
    out = []
    for p in sorted(bot.positions, key=lambda p: p.get("xt") or p.get("opened") or 0, reverse=True):
        if p["st"] != "kapandı" or p.get("pnl") is None or (p.get("xt") or 0) < cut:
            continue
        sig = engine.by_id.get(p.get("sig")) or {}
        out.append({k: p.get(k) for k in ("id", "sym", "dir", "setup", "ses", "conf", "qty", "entry", "exit", "et", "xt",
                                          "pnl", "r", "pct", "xr", "lesson", "init_stop", "target", "why", "runner")}
                   | {"neden": (sig.get("why") or [])[:6], "yarim": (p.get("half") or {}).get("pnl")})
        if len(out) >= 400:
            break
    return out


_kar_cache = {}


def kar_fetch(sym, period, interval):
    try:
        return [(t, c) for t, o, h, l, c, v in yahoo_mum(sym, period, interval, False)]
    except Exception:
        _YH["yedek"] += 1
    import pandas as pd, yfinance as yf
    df = yf.download(sym, period=period, interval=interval, auto_adjust=False, progress=False, threads=False,
                     prepost=False)
    if df is None or df.empty:
        return []
    if isinstance(df.columns, pd.MultiIndex):
        lv0 = df.columns.get_level_values(0)
        df = df[sym] if sym in lv0 else df.droplevel(1, axis=1)
    out = []
    for idx, r in df.iterrows():
        try:
            c = float(r["Close"])
        except Exception:
            continue
        if c == c:
            ts = idx.tz_localize("UTC") if idx.tzinfo is None else idx
            out.append((int(ts.timestamp()), c))
    return out


async def karsilastir_payload(syms, donem):
    out = {}
    for sym in syms[:4]:
        rows = []
        if donem in ("gun", "hafta"):
            key = (sym, donem)
            hit = _kar_cache.get(key)
            if hit and time.time() - hit[0] < 300:
                rows = hit[1]
            else:
                try:
                    rows = await asyncio.to_thread(kar_fetch, sym, "1d" if donem == "gun" else "5d",
                                                   "5m" if donem == "gun" else "30m")
                except Exception:
                    rows = []
                _kar_cache[key] = (time.time(), rows)
        else:
            d_ = await get_daily(sym)
            n = {"ay": 22, "3ay": 66, "yil": 252}.get(donem, 22)
            for x in d_[-n:]:
                try:
                    rows.append((int(datetime.strptime(x[0], "%Y-%m-%d").replace(tzinfo=UTC).timestamp()), x[4]))
                except Exception:
                    continue
        if rows:
            b0 = rows[0][1]
            out[sym] = [[t, round((c / b0 - 1) * 100, 3)] for t, c in rows]
        else:
            out[sym] = []
    return out


# ----------------------------------------------------------------- kurgu istatistikleri + "ya öyle olsaydı" hesaplayıcı
def sig_yuzde(s_, rp=None):
    """Sinyalin yüzde sonucu: canlıda gerçek (masraf + kayma dahil), geçmiş testte R × stop mesafesi."""
    if s_.get("pct") is not None:
        return float(s_["pct"])
    if s_.get("r") is None:
        return None
    if rp is None:
        rp = s_.get("rp")
        if rp is None and s_.get("e") and s_.get("s"):
            rp = abs(s_["e"] - s_["s"]) / s_["e"]
    return round(s_["r"] * (rp or 0.01) * 100, 3)


def _ort(v):
    v = [x for x in v if x is not None]
    return round(sum(v) / len(v), 3) if v else None


_RP = {"t": 0, "d": None}


def rp_ozet():
    """Ortalama stop mesafesi (%): eski R sayılarını yüzdeye çevirmek için (canlı / geçmiş test). 10 dk önbellek."""
    if _RP["d"] and time.time() - _RP["t"] < 600:
        return _RP["d"]
    _RP["d"] = _rp_hesap()
    _RP["t"] = time.time()
    return _RP["d"]


def _rp_hesap():
    c = [s_["rp"] * 100 for s_ in _sim_sinyaller(30) if not s_["bt"]]
    t = [s_["rp"] * 100 for s_ in _sim_sinyaller(90) if s_["bt"]]
    return {"canli": _ort(c[-500:]) or 0.6, "test": _ort(t[-2000:]) or _ort(c) or 0.6}


def _sim_sinyaller(gun):
    """Son N günün sonuçlanmış sinyalleri: canlı (yeni kurallar) + geçmiş test."""
    cut = time.time() - gun * 86400
    out = []
    for s_ in list(engine.signals) + BT["sigs"]:
        if s_.get("r") is None or s_.get("st") not in ("hedef", "stop", "süre") or (s_.get("t") or 0) < cut:
            continue
        if not s_.get("bt") and (s_.get("t") or 0) < ogrenme.LEARN_SINCE:
            continue
        rp = s_.get("rp")
        if rp is None and s_.get("e") and s_.get("s"):
            rp = abs(s_["e"] - s_["s"]) / s_["e"]
        out.append({"t": s_["t"], "xt": s_.get("xt") or s_["t"] + 1800, "setup": s_["setup"], "ses": s_.get("ses"),
                    "conf": s_.get("conf0", s_.get("conf", 0)), "r": s_["r"], "rp": rp or 0.01, "sym": s_["sym"],
                    "bt": bool(s_.get("bt")), "p": sig_yuzde(s_, rp), "sec": secili_mi(s_),
                    "run": bool(s_.get("runner")), "volr": (s_.get("f") or {}).get("volr"),
                    "dk": acilis_dk(s_["t"]) if s_.get("ses") == "regular" else None})
    out.sort(key=lambda x: x["t"])
    return out


def kurgu_istat(gun=30):
    rows = {}
    for s_ in _sim_sinyaller(gun):
        x = rows.setdefault(s_["setup"], [0, 0, 0.0, 0.0])
        x[0] += 1
        x[1] += 1 if s_["r"] > 0 else 0
        x[2] += s_["r"]
        x[3] += s_["p"] or 0
    kap = set(BOT_CFG.get("kapali") or [])
    return [{"k": k, "ad": sinyal.SETUP_AD.get(k, k), "n": v[0], "wr": round(100 * v[1] / v[0]), "avg": round(v[2] / v[0], 3),
             "tot": round(v[2], 1), "avg_p": round(v[3] / v[0], 3), "tot_p": round(v[3], 1), "kapali": k in kap} for k, v in sorted(rows.items(), key=lambda kv: -kv[1][0])] + \
           [{"k": k, "ad": a, "n": 0, "wr": None, "avg": None, "tot": 0, "kapali": k in kap}
            for k, a in sinyal.SETUP_AD.items() if k not in rows]


_STRAT = {"t": 0, "d": None}


def strateji_ozet(gun=30):
    """Stratejiler sayfası: kurgu başına son N gün (canlı sinyaller + geçmiş test ayrı), eğri ve sık hisseler. 60 sn önbellek."""
    now = time.time()
    if _STRAT["d"] is not None and now - _STRAT["t"] < 60:
        return _STRAT["d"]
    kap = set(BOT_CFG.get("kapali") or [])
    canli, test = {}, {}
    for s_ in _sim_sinyaller(gun):
        g = (test if s_["bt"] else canli).setdefault(s_["setup"], {"n": 0, "w": 0, "tot": 0.0, "eq": [], "sym": {}, "son": 0,
                                                                   "totp": 0.0})
        g["n"] += 1
        g["w"] += 1 if s_["r"] > 0 else 0
        g["tot"] += s_["r"]
        g["totp"] += s_["p"] or 0
        g["eq"].append(round(g["tot"], 2))
        g["sym"][s_["sym"]] = g["sym"].get(s_["sym"], 0) + 1
        g["son"] = max(g["son"], s_["t"])

    def bic(d):
        out = []
        for k, g in d.items():
            eq = g["eq"]
            if len(eq) > 40:
                adim = len(eq) / 40.0
                eq = [eq[int(i * adim)] for i in range(40)] + [eq[-1]]
            out.append({"k": k, "ad": sinyal.SETUP_AD.get(k, k), "n": g["n"], "wr": round(100 * g["w"] / g["n"]),
                        "tot": round(g["tot"], 1), "avg": round(g["tot"] / g["n"], 3), "eq": eq,
                        "tot_p": round(g["totp"], 1), "avg_p": round(g["totp"] / g["n"], 3),
                        "sym": [x for x, _ in sorted(g["sym"].items(), key=lambda kv: -kv[1])[:3]],
                        "son": int(g["son"]), "kapali": k in kap})
        out.sort(key=lambda x: -x["tot"])
        return out

    d = {"gun": gun, "canli": bic(canli), "test": bic(test)}
    _STRAT.update(t=now, d=d)
    return d


# ----------------------------------------------------------------- koşan hisse testi (sıçrama kurgusu buradan onay alır)
KT = {"sum": None, "t": 0, "running": False, "prog": "", "hata": "", "istek": 0}
KT_PATH = "gecmis/kosan.json"
SICRAMA_ESIK = {"n": 30, "avg": 0.10}          # bot girmeden önce geçmiş testte en az 30 sinyal ve ort. +0,10R


async def kt_load():
    if not backup.enabled:
        return
    try:
        async with httpx.AsyncClient(timeout=60) as c:
            d = await backup._get(c, KT_PATH)
        if isinstance(d, dict):
            KT.update(sum=d.get("sum"), t=d.get("t") or 0, sigs=kt_ince(d.get("sigs")) if BT_YUKLE else [])
            del d
    except Exception as e:
        log.info("Koşan testi yüklenemedi: %s", e)


def kt_ince(sigs):
    """Koşan testi sinyallerinin öğrenme için gereken kısmı (bellek az yer kaplasın)."""
    return [{k: x[k] for k in ("t", "ses", "setup", "conf", "conf0", "r", "st", "day", "sym") if x.get(k) is not None}
            for x in (sigs or []) if isinstance(x, dict)][-4000:]


def kt_kurgu(k):
    return next((x for x in ((KT.get("sum") or {}).get("kurgu") or []) if x["k"] == k), None)


def plan_kanal(it):
    """Kanal 'X kırarsa giriş' dediyse: seviyeyi plana al, hisseyi izlemeye ekle (onayı bot kendi kuralıyla verir)."""
    try:
        if it and it.get("giris_k") and it.get("dir", 1) > 0 and time.time() - (it.get("t") or 0) < 6 * 3600:
            PLAN.kanal_ekle(it["sym"], it["giris_k"], it.get("stop_k"), it.get("hedefler"), it.get("kanal"), it.get("t"))
            izle_guncelle()
    except Exception as e:
        log.debug("Kanal seviyesi plana alınamadı: %s", e)


# ----------------------------------------------------------------- kurgu kesici: zayıf kurgular kendiliğinden gölgeye
KESICI = {"t": 0, "d": {}}
KESICI_ESIK = {"gun": 20, "n": 30, "kes": -0.15, "ac_n": 20, "ac": 0.0}


def _p_(v, d=2):
    """Yüzde: +0,42% · −1,10%"""
    if v is None:
        return "—"
    return ("+" if v > 0 else "−" if v < 0 else "") + f"{abs(v):.{d}f}".replace(".", ",") + "%"


def _r_(v):
    return "—" if v is None else f"{v:+.2f}R".replace(".", ",").replace("-", "−")


def kesici_guncelle(zorla=False):
    """Son 20 günün CANLI sonuçlarına bakar. 30+ sinyalde ort. −0,15R altı → gölge.
    Gölgedeki kurgu sinyal üretmeye devam eder; son 20 sonucun ortalaması 0'ın üstüne çıkınca geri açılır."""
    now = time.time()
    if not zorla and now - KESICI["t"] < 120:
        return KESICI["d"]
    KESICI["t"] = now
    if not KESICI["d"] and isinstance(backup.data.get("kesici"), dict):
        KESICI["d"] = backup.data["kesici"]
    rows, ps = {}, {}
    # Seçici açıkken kesici kurguları sadece seçili dilimde (Telegram + bot'a giden) ölçer; büyük hisselerin
    # zararı koşan hissedeki iyi kurguyu gölgeye atmasın. Mod değişince eski durumlar sıfırlanır.
    mod_ = "sec" if BOT_CFG.get("secici", 1) else "tum"
    for s_ in _sim_sinyaller(KESICI_ESIK["gun"]):
        if mod_ == "sec" and not s_.get("sec"):
            continue
        if not s_["bt"]:
            rows.setdefault(s_["setup"], []).append(s_["r"])
            ps.setdefault(s_["setup"], []).append(s_["p"])
    eski, yeni, olay = KESICI["d"], {}, []
    for k, rs in rows.items():
        n = len(rs)
        avg = sum(rs) / n
        son = rs[-KESICI_ESIK["ac_n"]:]
        savg = sum(son) / len(son)
        o = eski.get(k) or {}
        if o.get("mod", "tum") != mod_:
            o = {}
        dur = o.get("durum", "acik")
        t_ = o.get("t") or 0
        if dur == "acik" and n >= KESICI_ESIK["n"] and avg < KESICI_ESIK["kes"]:
            dur, t_ = "golge", now
            olay.append((k, "golge", n, avg))
        elif dur == "golge" and len(son) >= KESICI_ESIK["ac_n"] and savg > KESICI_ESIK["ac"]:
            dur, t_ = "acik", now
            olay.append((k, "acik", len(son), savg))
        pp = ps.get(k) or []
        yeni[k] = {"durum": dur, "n": n, "avg": round(avg, 3), "wr": round(100 * sum(1 for r in rs if r > 0) / n),
                   "son": round(savg, 3), "son_n": len(son), "t": t_, "mod": mod_,
                   "avg_p": _ort(pp), "son_p": _ort(pp[-KESICI_ESIK["ac_n"]:])}
    for k, v in eski.items():
        if k not in yeni:
            yeni[k] = dict(v, n=0) if v.get("mod", "tum") == mod_ else {"durum": "acik", "n": 0, "t": 0, "mod": mod_}
    KESICI["d"] = yeni
    backup.data["kesici"] = yeni
    if olay and not _SEEDING[0] and BOT_CFG.get("kesici", 1):
        for k, ne, n, avg in olay:
            ad = sinyal.SETUP_AD.get(k, k)
            if ne == "golge":
                txt = f"Kurgu kesici: {ad} gölgeye alındı"
                sub = (f"Son {KESICI_ESIK['gun']} günde {n} sinyal, işlem başı ortalama {_p_(yeni[k].get('avg_p'))}. Sinyal üretmeye devam eder, "
                       "bot girmez. Toparlanırsa kendiliğinden açılır.")
                html = (f"🧭 <b>Kurgu kesici</b>\n<b>{_h(ad)}</b> gölgeye alındı: {n} sinyal, işlem başı ort. <b>{_p_(yeni[k].get('avg_p'))}</b>.\n"
                        "<i>Sinyal üretmeye devam eder, bot girmez. Toparlanırsa kendiliğinden açılır.</i>")
            else:
                txt = f"Kurgu kesici: {ad} yeniden açıldı"
                sub = f"Gölgedeki son {n} sinyalin ortalaması {_p_(yeni[k].get('son_p'))}."
                html = f"🧭 <b>Kurgu kesici</b>\n<b>{_h(ad)}</b> yeniden açıldı: gölgedeki son {n} sinyal ort. <b>{_p_(yeni[k].get('son_p'))}</b>."
            feed_add("bot", "", txt, sub=sub, tone="bilgi", extra={"tg_skip": 1})
            if tg.ok and PUSH_PREF.get("tg_rapor", 1):
                tg.send(html, quiet=True, konu="rapor")
    return yeni


def kesici_golge(setup):
    """Kurgu kesici bu kurguyu gölgeye aldıysa neden metni, değilse None."""
    if not BOT_CFG.get("kesici", 1) or setup in (BOT_CFG.get("zorla") or []) or setup in (BOT_CFG.get("kapali") or []):
        return None
    k = kesici_guncelle().get(setup)
    if k and k.get("durum") == "golge":
        return (f"kurgu kesici: {sinyal.SETUP_AD.get(setup, setup)} son {KESICI_ESIK['gun']} günde {k['n']} sinyalde "
                f"işlem başı ort. {_p_(k.get('avg_p'))} → gölgede (toparlanınca kendiliğinden açılır)")
    return None


def kesici_ozet():
    d = kesici_guncelle()
    kap, zor = set(BOT_CFG.get("kapali") or []), set(BOT_CFG.get("zorla") or [])
    out = []
    for k, ad in sinyal.SETUP_AD.items():
        v = d.get(k) or {}
        mod = "kapali" if k in kap else "acik" if k in zor else "oto"
        dur = "kapali" if mod == "kapali" else "acik" if mod == "acik" else (v.get("durum") or "acik")
        if not BOT_CFG.get("kesici", 1) and mod == "oto":
            dur = "acik"
        out.append({"k": k, "ad": ad, "n": v.get("n", 0), "avg": v.get("avg"), "wr": v.get("wr"), "son": v.get("son"),
                    "avg_p": v.get("avg_p"), "son_p": v.get("son_p"),
                    "son_n": v.get("son_n", 0), "mod": mod, "durum": dur, "t": v.get("t", 0)})
    sira = {"acik": 0, "golge": 1, "kapali": 2}
    out.sort(key=lambda x: (sira.get(x["durum"], 3), -(x["avg"] if x["avg"] is not None and x["n"] else -9)))
    return {"aktif": BOT_CFG.get("kesici", 1), "esik": KESICI_ESIK, "liste": out,
            "acik": sum(1 for x in out if x["durum"] == "acik"), "toplam": len(out)}



# ----------------------------------------------------------------- 🧪 çıkış laboratuvarı: aynı girişler, 4 çıkış kuralı
LAB_AD = {"A": "Sabit hedef", "B": "K1 yarı + maliyet + iz", "C": "İz süren stop", "D": "Hızlı: K1'de tamamı"}
LAB_ACIK = {"A": "Stop ya da sinyalin hedefi (K2, koşanlarda K3)",
            "B": "K1'de yarısı satılır, stop maliyete; kâr büyüyünce stop arkadan takip eder; kalan K3'te",
            "C": "Yarı yok, hedef yok; kâr büyüyünce stop arkadan takip eder; seans sonunda kapanır",
            "D": "K1'de tamamı satılır"}
LAB_MIN = 50
_LAB = {"t": 0, "d": None}


def _lab_rows(kaynak, gun=20):
    cut = time.time() - gun * 86400
    out = []
    for s_ in kaynak:
        lr = s_.get("lab_r")
        if not lr or s_.get("r") is None or s_.get("st") not in ("hedef", "stop", "süre") or (s_.get("t") or 0) < cut:
            continue
        if any(lr.get(k) is None for k in ("B", "C", "D")):
            continue
        rp = s_.get("rp")
        if rp is None and s_.get("e") and s_.get("s"):
            rp = abs(s_["e"] - s_["s"]) / s_["e"]
        rp = (rp or 0.01) * 100
        out.append({"setup": s_["setup"], "A": s_["r"], **{k: lr[k] for k in ("B", "C", "D")},
                    "Ap": sig_yuzde(s_), **{k + "p": round(lr[k] * rp, 3) for k in ("B", "C", "D")}})
    return out


def _lab_tablo(rows):
    t = {}
    for k in "ABCD":
        v = [r[k] for r in rows]
        vp = [r[k + "p"] for r in rows if r.get(k + "p") is not None]
        t[k] = {"k": k, "ad": LAB_AD[k], "acik": LAB_ACIK[k], "n": len(v), "avg_p": _ort(vp),
                "avg": round(sum(v) / len(v), 3) if v else None,
                "wr": round(100 * sum(1 for x in v if x > 0) / len(v)) if v else None,
                "tot": round(sum(v), 1) if v else 0}
    return t


def lab_ozet():
    now = time.time()
    if _LAB["d"] is not None and now - _LAB["t"] < 60:
        return _LAB["d"]
    canli = _lab_rows([s_ for s_ in engine.signals if (s_.get("t") or 0) >= ogrenme.LEARN_SINCE])
    test = _lab_rows(BT["sigs"], 60)
    kur = {}
    for r in canli:
        kur.setdefault(r["setup"], []).append(r)
    kurgu = []
    for k, rs in kur.items():
        if len(rs) < 10:
            continue
        tb = _lab_tablo(rs)
        en = max("ABCD", key=lambda z: tb[z]["avg"] if tb[z]["avg"] is not None else -9)
        kurgu.append({"k": k, "ad": sinyal.SETUP_AD.get(k, k), "n": len(rs), "en": en,
                      "r": {z: tb[z]["avg"] for z in "ABCD"}, "p": {z: tb[z]["avg_p"] for z in "ABCD"}})
    kurgu.sort(key=lambda x: -x["n"])
    d = {"canli": _lab_tablo(canli), "test": _lab_tablo(test), "kurgu": kurgu[:8], "min": LAB_MIN,
         "secili": cikis_sec(), "mod": BOT_CFG.get("cikis_kural", 0)}
    d["neden"] = _CIKIS_NEDEN[0]
    _LAB.update(t=now, d=d)
    return d


_CIKIS_NEDEN = [""]


def cikis_sec():
    """Bot yeni pozisyonda hangi çıkış kuralını kullansın. Elle seçilmişse o; otomatikte laboratuvarın en iyisi
    (canlıda 50+ ya da geçmiş testte 100+ sonuç ve şimdiki kuraldan (B) en az +0,05R iyiyse), yoksa B."""
    m = int(BOT_CFG.get("cikis_kural", 0) or 0)
    if 1 <= m <= 4:
        _CIKIS_NEDEN[0] = "elle seçildi"
        return "ABCD"[m - 1]
    for rows, esik, ad in ((_lab_rows([s_ for s_ in engine.signals if (s_.get("t") or 0) >= ogrenme.LEARN_SINCE]), LAB_MIN, "canlı"),
                           (_lab_rows(BT["sigs"], 60), 2 * LAB_MIN, "geçmiş test")):
        if len(rows) >= esik:
            tb = _lab_tablo(rows)
            en = max("ABCD", key=lambda z: tb[z]["avg"])
            if en != "B" and tb[en]["avg"] - tb["B"]["avg"] >= 0.05:
                _CIKIS_NEDEN[0] = f"{ad}: {len(rows)} sonuçta en iyisi {en} ({_p_(tb[en]['avg_p'])}, B {_p_(tb['B']['avg_p'])})"
                return en
            _CIKIS_NEDEN[0] = f"{ad}: {len(rows)} sonuçta B yeterince iyi (fark küçük)"
            return "B"
    _CIKIS_NEDEN[0] = f"yeterli veri yok (canlıda {LAB_MIN}+ sonuç gerekli): şimdiki kural B"
    return "B"


bot.cikis = cikis_sec


def lab_tg():
    d = lab_ozet()
    out = ["🧪 <b>Çıkış laboratuvarı</b> · aynı girişler, 4 çıkış kuralı"]
    for ad, tb in (("Canlı (son 20 gün)", d["canli"]), ("Geçmiş test", d["test"])):
        if not tb["A"]["n"]:
            continue
        en = max("ABCD", key=lambda z: tb[z]["avg"])
        out.append(f"\n<b>{ad}</b> · {tb['A']['n']} sinyal")
        for z in "ABCD":
            x = tb[z]
            out.append(f"{'★' if z == en else '•'} {z} · {_h(x['ad'])}: işlem başı <b>{_p_(x['avg_p'])}</b> · kazanma %{x['wr']}")
    if len(out) == 1:
        out.append("Henüz sonuçlanan sinyal yok; her sinyal kapanınca 4 kural birlikte ölçülür.")
    out.append(f"\n🤖 Bot şu an <b>{d['secili']} · {_h(LAB_AD[d['secili']])}</b> ile çıkıyor <i>({_h(d['neden'])})</i>")
    return "\n".join(out)


def golge_kurgu(setup):
    """Bot bu kurguya girebilir mi? None: girebilir; metin: neden giremez (sinyal yine gölgede ölçülür)."""
    kz = kesici_golge(setup)
    if kz:
        return kz
    if setup in (BOT_CFG.get("zorla") or []) and setup != "sicrama":
        return None
    if setup == "kirilim":
        m = BOT_CFG.get("kirilim_yetki", 1)
        if m == 0:
            return "kırılım planı işlemleri Ayarlar'dan kapalı (sinyal gölgede ölçülüyor)"
        if m == 2:
            return None
        canli = [y for y in engine.signals if y.get("setup") == "kirilim" and y.get("r") is not None
                 and y.get("st") in ("hedef", "stop", "süre")]
        if len(canli) >= 20 and sum(y["r"] for y in canli) / len(canli) < -0.2:
            return f"kırılım planı canlıda zarar ediyor ({len(canli)} sonuç): gölgeye alındı"
        x_ = kt_kurgu("kirilim")
        if x_ and x_.get("n", 0) >= 30 and (x_.get("avg") or 0) < -0.15:
            return f"kırılım planı geçmiş testte zararlı ({x_['n']} sinyal, ort. {x_['avg']:+.2f}R): gölgede"
        return None
    if setup != "sicrama":
        return None
    x = kt_kurgu("sicrama")
    if not x or x.get("n", 0) < SICRAMA_ESIK["n"]:
        return (f"yeni kurgu: geçmiş testte {x.get('n', 0) if x else 0} örnek var, en az {SICRAMA_ESIK['n']} gerekli "
                "(sinyal gölgede ölçülüyor)")
    if (x.get("avg") or 0) < SICRAMA_ESIK["avg"]:
        return f"geçmiş testte kârsız çıktı ({x['n']} sinyal, ort. {x['avg']:+.2f}R): sadece gölgede ölçülüyor"
    canli = [y for y in engine.signals if y.get("setup") == "sicrama" and y.get("r") is not None
             and y.get("st") in ("hedef", "stop", "süre")]
    if len(canli) >= 15 and sum(y["r"] for y in canli) / len(canli) < 0:
        return f"canlıda zarar ediyor ({len(canli)} sonuç): tekrar gölgeye alındı"
    return None


bot.golge = golge_kurgu
bot.secici = secici_neden


async def kt_run(n_days=20):
    KT.update(running=True, prog="başlıyor…", hata="")
    gecmis = set()
    try:
        for y in engine.signals:
            if y.get("runner"):
                gecmis.add((y["sym"], date.fromisoformat(y["day"])))
        for it in (dis.items if hasattr(dis, "items") else [])[-300:]:
            if it.get("sym") and it.get("t"):
                gecmis.add((it["sym"], datetime.fromtimestamp(it["t"], ET).date()))
    except Exception:
        pass

    def prog(i, n, ns, sn, sym=""):
        KT["prog"] = sym if not n else f"{i}/{n} hisse-gün · {ns} sinyal · {int(sn // 60)} dk · {sym}"

    try:
        sigs, summ = await asyncio.to_thread(geriye.kosan_test, ALPACA_KEY, ALPACA_SECRET, n_days, ET, prog,
                                             lambda: cal.session(time.time()) == "regular", list(gecmis))
        if summ.get("hata"):
            KT["hata"] = summ["hata"]
        else:
            KT.update(sum=summ, t=int(time.time()), sigs=kt_ince(sigs))
            sic = kt_kurgu("sicrama") or {}
            feed_add("bot", "", f"Koşan hisse testi bitti: {summ.get('aday', 0)} hisse-gün, {summ['tum'].get('n', 0)} sinyal, "
                     f"işlem başı ort. {_p_((summ['tum'].get('avg') or 0) * rp_ozet()['test'])}",
                     sub=(f"Dikey sıçrama kurgusu: {sic.get('n', 0)} sinyal, işlem başı ort. {_p_((sic.get('avg') or 0) * rp_ozet()['test'])}. " if sic else
                          "Dikey sıçrama kurgusu bu dönemde sinyal vermedi. ") + "Ayrıntılar Öğren sekmesinde.", tone="bilgi")
            if backup.enabled:
                async with httpx.AsyncClient(timeout=120) as c:
                    await backup._put(c, KT_PATH, {"sum": summ, "t": KT["t"], "sigs": sigs[-4000:]})
        del sigs
        bellek_bosalt()
    except Exception as e:
        KT["hata"] = str(e)[:160]
        log.warning("Koşan testi hatası: %s", e)
    KT.update(running=False, prog="", istek=0)


async def kt_loop():
    """Normal seans dışında: istenince ya da 3 günde bir koşan hisse testi (ana test çalışmıyorken)."""
    await asyncio.sleep(240)
    while True:
        await asyncio.sleep(60)
        if KT["running"] or BT["running"] or not (ALPACA_KEY and ALPACA_SECRET):
            continue
        if cal.session(time.time()) == "regular":
            continue
        if KT["istek"] or (BT_YUKLE and time.time() - (KT["t"] or 0) > 3 * 86400):
            await kt_run(20)


# ----------------------------------------------------------------- "bot neden girmedi?" teşhisi
FAST_RED = {}


def _sa(t):
    return datetime.fromtimestamp(t, TR).strftime("%H:%M") if t else "—"


def neden_rapor(sym):
    """Bir hisse için: izleniyor mu, koşan listesinde mi, hangi kapıya takıldı, sinyal ve bot kararları."""
    now = time.time()
    out = []
    sm = summary(sym) or {}
    if sm.get("p"):
        out.append(f"💲 Şimdi {fp_(sm['p'])}" + (f" · önceki kapanışa göre {sm['ch']:+.1f}%" if sm.get("ch") is not None else ""))
    info = scanner.runners.get(sym)
    if sym in SYMBOLS:
        out.append("📋 Ana listede: bot bu hisseye her dakika bakıyor (koşan küçük hisse kuralları uygulanmaz)")
    elif info:
        out.append(f"📋 Koşan listesinde: ✅ {_sa(info.get('first'))}'de girdi ({info.get('src') or 'tarayıcı'}, "
                   f"{(info.get('pct') or 0):+.0f}%)" + (" · haberli" if info.get("news") else " · haber bulunamadı"))
    else:
        r = (getattr(scanner, "red", {}) or {}).get(sym)
        out.append("📋 Koşan listesinde: ❌ değil" + (f" — {_sa(r['t'])}: {r['n']}" if r else
                   f" — tarayıcının yükselenler listesinde hiç görünmedi (listeye girmek için gün içinde en az +%{scanner.min_pct:.0f})"))
    bars = store.bars.get(sym) or {}
    bugun = [t for t in bars if bar_info(t)[0] == datetime.now(ET).date()]
    if bars:
        out.append(f"📊 Veri: bugün {len(bugun)} dakikalık mum" + (f", son mum {int((now - max(bugun)) // 60)} dk önce" if bugun else ""))
    elif sym not in SYMBOLS and not info:
        out.append("📊 Veri: bot bu hissenin mumlarını çekmiyor (listede olmayan hisse)")
    lv = store.live.get(sym)
    fr = FAST_RED.get(sym)
    if fr and now - fr[0] < 3600:
        out.append(f"⚡ Canlı fiyat ({_sa(fr[0])}): {fr[1]}")
    elif lv:
        out.append(f"⚡ Canlı fiyat: son IEX işlemi {int(now - lv['t'])} sn önce")
    pl_ = PLAN.planlar.get(sym)
    if pl_:
        out.append(f"📐 Kırılım planı: {fp_(pl_['giris'])} üstü kırılırsa giriş · stop {fp_(pl_['stop'])} · "
                   f"{' + '.join(planmod.TUR_AD.get(t, t) for t in pl_['tur'])} · durum: {pl_['st']}")
    elif sym in IZLE:
        out.append(f"📐 Kırılım planı için izleniyor ({IZLE[sym].get('kaynak')}); henüz uygun seviye yok")
    else:
        son_ = next((q for q in reversed(PLAN.gecmis) if q["sym"] == sym), None)
        if son_:
            out.append(f"📐 Son plan ({son_.get('gun', '?')}) {fp_(son_['giris'])}: {son_['st']} — {son_.get('neden', '')}")
    nd = PLAN.neden.get(sym)
    if nd and now - nd[0] < 6 * 3600:
        out.append(f"🧩 Plan motoru ({_sa(nd[0])}): {nd[1]}")
    tr_ = PLAN_TG_RED.get(sym)
    if tr_ and now - tr_[0] < 6 * 3600:
        out.append(f"📵 Telegram'a gitmedi ({_sa(tr_[0])}): {tr_[1]}")
    if sym not in SYMBOLS and not info and sym not in IZLE:
        out.append("💡 Bu hisse izlenmiyor: koşan listesine (TradingView/Alpaca yükselenler) ya da kırılım izleme listesine girmesi gerekiyor")
    red = getattr(engine, "red", {}) or {}
    for k, ad in (((sym, "mum"), "🚦 Son kapı"), ((sym, "hizli"), "🏃 Hızlı kırılım")):
        r = red.get(k)
        if r and now - (r["t"] or 0) < 6 * 3600:
            out.append(f"{ad} ({_sa(r['t'])}): {'✅' if r['kapi'] == 'tamam' else '❌'} {r['n']}")
    gun = datetime.now(ET).date().isoformat()
    sg = [x for x in engine.signals if x["sym"] == sym and x.get("day") == gun]
    if sg:
        for x in sg[-4:]:
            den = (x.get("den") or {}).get("karar")
            out.append(f"🎯 Sinyal {_sa(x['t'])}: {sinyal.SETUP_AD.get(x['setup'], x['setup'])} · güven {x['conf']}"
                       + (f" · denetçi {denetci.KARAR_AD.get(den, den)}" if den else "") + f" · {x['st']}"
                       + (f" {_p_(sig_yuzde(x))}" if x.get("r") is not None else ""))
    else:
        out.append("🎯 Bugün bu hissede sinyal yok")
    js = [j for j in bot.journal[-600:] if j.get("sym") == sym and now - j["t"] < 86400]
    for j in js[-3:]:
        out.append(f"🤖 {_sa(j['t'])}: {j['msg'][:150]}")
    pos = next((p for p in bot.open_positions() if p["sym"] == sym), None)
    if pos:
        out.append(f"💼 Açık pozisyon: {pos['qty']:g} adet @ {fp_(pos.get('entry') or pos.get('plan'))}")
    return out


def simulasyon(p):
    """Ayarlarla geçmiş sinyalleri yeniden oynat: para sınırı, eşik, işlem başı tutar, risk, kapalı kurgular.
    Tahmindir: kayma/masraf sinyal sonucunda var; yarım kapat ve canlı dolum farkları hesaba katılmaz."""
    gun = int(min(90, max(1, p.get("gun") or 15)))
    cap0 = float(p.get("capital") or BOT_CFG["capital"])
    notional = float(p.get("notional") or BOT_CFG["notional"])
    risk_usd = float(p.get("risk_usd") or BOT_CFG["risk_usd"])
    thr = int(p.get("min_conf") if p.get("min_conf") is not None else BOT_CFG["min_conf"])
    max_open = int(p.get("max_open") or BOT_CFG["max_open"])
    kap = set(p.get("kapali") if isinstance(p.get("kapali"), list) else (BOT_CFG.get("kapali") or []))
    # Strateji laboratuvarı süzgeçleri
    f_ses = p.get("seans") or "hepsi"                  # hepsi | normal
    f_kos = int(p.get("kosan") or 0)                    # 1: sadece koşan küçük hisseler
    f_vol = p.get("volr") or ""                         # "" | "3+" | "5+"
    f_bas, f_son = p.get("dk_bas"), p.get("dk_son")     # açılıştan dakika (normal seans)
    sigs = []
    for s_ in _sim_sinyaller(gun):
        if f_ses == "normal" and s_["ses"] != "regular":
            continue
        if f_kos and not s_["run"]:
            continue
        if f_vol == "5+" and s_["volr"] != "5+":
            continue
        if f_vol == "3+" and s_["volr"] not in ("3-5", "5+"):
            continue
        if f_bas is not None and f_son is not None and (s_["dk"] is None or not (int(f_bas) <= s_["dk"] < int(f_son))):
            continue
        sigs.append(s_)
    cap = cap0
    acik = []          # (xt, tutar, pnl, sym)
    eq, alinan, atla = [], [], {"eşik": 0, "kapalı kurgu": 0, "para dolu": 0, "aynı hisse": 0, "en fazla açık": 0}
    peak, mdd = cap0, 0.0
    by = {}
    for s_ in sigs:
        # zamanı gelen pozisyonları kapat
        for a in [a for a in acik if a[0] <= s_["t"]]:
            acik.remove(a)
            cap += a[2]
            eq.append([a[0], round(cap, 2)])
            peak = max(peak, cap)
            mdd = max(mdd, peak - cap)
        if s_["conf"] < thr:
            atla["eşik"] += 1
            continue
        if s_["setup"] in kap:
            atla["kapalı kurgu"] += 1
            continue
        if any(a[3] == s_["sym"] for a in acik):
            atla["aynı hisse"] += 1
            continue
        if len(acik) >= max_open:
            atla["en fazla açık"] += 1
            continue
        bos = cap - sum(a[1] for a in acik)
        tutar = min(notional, risk_usd / max(s_["rp"], 0.001), bos)
        if tutar < 20:
            atla["para dolu"] += 1
            continue
        pnl = s_["r"] * tutar * s_["rp"]
        acik.append((s_["xt"], tutar, pnl, s_["sym"]))
        alinan.append(pnl)
        x = by.setdefault(s_["setup"], [0, 0.0, 0])
        x[0] += 1
        x[1] += pnl
        x[2] += 1 if pnl > 0 else 0
    for a in sorted(acik):
        cap += a[2]
        eq.append([a[0], round(cap, 2)])
        peak = max(peak, cap)
        mdd = max(mdd, peak - cap)
    n = len(alinan)
    return {"gun": gun, "n": n, "sinyal": len(sigs), "wr": round(100 * sum(1 for x in alinan if x > 0) / n) if n else None,
            "pnl": round(cap - cap0, 2), "pct": round((cap / cap0 - 1) * 100, 2), "mdd": round(mdd, 2), "atla": atla,
            "eq": eq[-300:], "cap0": cap0,
            "kurgu": sorted(({"k": k, "ad": sinyal.SETUP_AD.get(k, k), "n": v[0], "pnl": round(v[1], 2),
                              "wr": round(100 * v[2] / v[0])} for k, v in by.items()), key=lambda r: -r["pnl"])}


# ----------------------------------------------------------------- günün fırsatı (açılıştan 15 dk önce)

# ----------------------------------------------------------------- ☀️ Günün Listesi: hareketten ÖNCE doğru 5 hisse
LISTE = {"gun": None, "t": 0, "liste": [], "durum": "", "gecmis": []}
LISTE_MAX = 5


def fk(x):
    """Telegram için Türkçe fiyat: 2,21 · 0,4512"""
    if x is None:
        return "—"
    return (f"{x:.4f}" if x < 1 else f"{x:.2f}").replace(".", ",")


def fy(x, d=1):
    if x is None:
        return "—"
    return ("+" if x > 0 else "−" if x < 0 else "") + f"%{abs(x):.{d}f}".replace(".", ",")


KAT_AD = (("fda", "FDA"), ("onay", "ONAY"), ("ortak", "ORTAKLIK"), ("sözleşme", "SÖZLEŞME"), ("ihale", "İHALE"),
          ("bilan", "BİLANÇO"), ("gelir", "BİLANÇO"), ("satın", "SATIN ALMA"), ("birleş", "BİRLEŞME"),
          ("patent", "PATENT"), ("deney", "KLİNİK"), ("klinik", "KLİNİK"), ("yapay", "YAPAY ZEKÂ"), ("kripto", "KRİPTO"),
          ("bitcoin", "KRİPTO"), ("anlaşma", "ANLAŞMA"), ("sipariş", "SİPARİŞ"))


def trk(x):
    """Türkçe küçük harf (ORTAKLIK → ortaklık, İHALE → ihale)."""
    return str(x or "").replace("I", "ı").replace("İ", "i").lower()


def kat_etiket(metin):
    m = (metin or "").lower()
    for k, ad in KAT_AD:
        if k in m:
            return ad
    return "HABER" if m else ""


def _liste_seviye(sym, px):
    """Listeye girecek seviye: aktif plan varsa onun girişi, yoksa öncesi seans tepesi (güzel sayıya yuvarlanmış)."""
    p = PLAN.planlar.get(sym)
    if p and p.get("st") == "bekliyor":
        return p["giris"], p["stop"], p["hedefler"], "plan"
    lv = levels(sym) or {}
    pmh = next((x["p"] for x in lv.get("lv", []) if x.get("k") == "pm" and "tepe" in x.get("t", "")), None)
    pml = next((x["p"] for x in lv.get("lv", []) if x.get("k") == "pm" and "dip" in x.get("t", "")), None)
    if not pmh or px < pmh * 0.85:
        return None
    giris = planmod.guzel(max(pmh, px) * 1.002)
    a5 = ((lv.get("fx") or {}).get("atr")) or px * 0.01
    pay = min(max(2.5 * a5, giris * 0.03), giris * 0.08)
    stop = giris - pay
    if pml and 0.03 <= (giris - pml) / giris <= 0.08:
        stop = pml * 0.99
    r = giris - stop
    return round(giris, 4), round(stop, 4), [round(giris + i * r, 4) for i in (1, 2, 3)], "pmh"


async def gunun_listesi():
    """Açılıştan ~25 dk önce: haberli, hacimli, seyreltmesiz en iyi 5 hisse + her biri için 'X üstü kırılırsa' seviyesi.
    Seviyeler plan motoruna verilir (öncelikli izlenir); onayı bot kendi kuralıyla verir."""
    now = time.time()
    ad = []
    for r in scanner.rows():
        sym = r["sym"]
        px = _px(sym) or r.get("price")
        pct = r.get("pct_now") if r.get("pct_now") is not None else r.get("pct")
        n = r.get("news") or {}
        if not px or not (0.5 <= px <= 40) or (pct or 0) < 5 or r.get("news_kind") == "kötü":
            continue
        dv = (r.get("vol") or 0) * px
        puan = (min(pct, 80) / 8 + (3 if r.get("news_kind") == "iyi" else 1.5 if n else 0)
                + ((r.get("ai") or {}).get("skor") or 0) / 40 + (max(0.0, min(2.0, math.log10(dv) - 5)) if dv > 0 else 0))
        if not n and dv < 300_000:
            continue
        sv = _liste_seviye(sym, px)
        if not sv:
            continue
        giris, stop, hed, kay = sv
        uzak = (giris / px - 1) * 100
        if uzak > 12 or uzak < -1:
            continue
        if uzak > 8:
            puan -= 1
        ad.append({"sym": sym, "px": px, "pct": round(pct, 1), "dv": round(dv), "haber": n.get("headline", ""),
                   "kat": kat_etiket(n.get("headline", "")), "giris": giris, "stop": stop, "hedefler": hed, "kay": kay,
                   "puan": round(puan, 2), "uzak": round(uzak, 1)})
    ad.sort(key=lambda x: -x["puan"])
    ad = ad[:8]
    # yapay zekâ araştırması (kota varsa): seyreltme / float / katalizör
    if YZM.hazir and YZM.kalan() >= 20 and ad:
        async def ara(x):
            try:
                y = await asyncio.wait_for(YZM.arastir(x["sym"], "", x["px"], x["pct"]), timeout=90)
                return x, (y or {}).get("d")
            except Exception:
                return x, None
        for x, d in await asyncio.gather(*(ara(x) for x in ad)):
            if not d:
                continue
            x["yz"] = {"skor": d.get("skor"), "seyreltme": d.get("seyreltme"), "float": d.get("float"),
                       "katalizor": (d.get("katalizor") or "")[:80], "ozet": (d.get("ozet") or "")[:200]}
            x["puan"] += (d.get("skor") or 0) / 25 + (1 if d.get("float") == "küçük" else 0)
            if d.get("seyreltme") == "var":
                x["puan"] -= 6
                x["dus"] = "seyreltme riski"
            if d.get("katalizor") and not x["kat"]:
                x["kat"] = kat_etiket(d["katalizor"])
    ad = [x for x in ad if not x.get("dus")]
    ad.sort(key=lambda x: -x["puan"])
    secilen = ad[:LISTE_MAX]
    gun = datetime.now(ET).date().isoformat()
    for x in secilen:
        x["t"] = now
        PLAN.liste_ekle(x["sym"], x["giris"], None, x["hedefler"], x.get("kat") or "liste", now)   # stopu plan motoru tabana göre koyar
    if LISTE.get("gun") and LISTE["gun"] != gun and LISTE.get("liste"):
        LISTE["gecmis"] = (LISTE.get("gecmis") or [])[-30:] + [{"gun": LISTE["gun"], "liste": liste_sonuc()}]
    LISTE.update(gun=gun, t=now, liste=secilen, durum=f"{len(secilen)} hisse · {len(ad)} aday")
    backup.data["liste"] = {k: LISTE[k] for k in ("gun", "t", "liste", "gecmis")}
    backup.dirty = True
    izle_guncelle()
    return secilen


def liste_tg(L):
    """Kanal formatı: 👀 BUGÜNÜN HİSSE İZLEME LİSTESİ · LONG X üzeri / SHORT Y altı."""
    if not L:
        return ("👀 <b>BUGÜNÜN HİSSE İZLEME LİSTESİ</b>\n\n<i>Bugün ölçütleri geçen hisse yok (haber + hacim + seyreltmesiz). "
                "Kırılım gelirse ayrıca görselli mesaj atılacak.</i>")
    out = ["👀 <b>BUGÜNÜN HİSSE İZLEME LİSTESİ</b>", ""]
    for x in L:
        kat = trk(x.get("kat") or "")
        out.append(f"✅ <b>{_h(x['sym'])}</b>" + (f"  <i>{_h(kat)}</i>" if kat and kat != "liste" else ""))
        out.append(f"🟢 LONG: <code>{fk(x['giris'])}</code> üzeri")
        if x.get("stop"):
            out.append(f"🔴 SHORT: <code>{fk(x['stop'])}</code> altı")
        out.append("")
    out += ["🚀 <b>GÖZÜNÜZ BU SEVİYELERDE OLSUN!</b>",
            "📊 Fiyat ve hacmi takip edin. Kırılım gelmeden acele etmeyin; güçlü hareketi hacimle teyit edin.",
            "⏱ Giriş: direncin üstünde <b>1 dk mum kapanışı</b> + 2× hacim, <b>limit emirle</b>. Kırılınca grafikli mesaj gelecek.",
            "🔥 Disiplinli takip, doğru zamanlama!",
            "⚠️ <b>HACİMSİZ ALIŞ YAPMAYIN · STOPSUZ İŞLEME GİRMEYİN</b>",
            "<i>Yatırım tavsiyesi değildir.</i>"]
    return "\n".join(out)


def _liste_durum(x):
    """Listede bir hissenin canlı durumu: bekliyor / yaklaşıyor / kırıldı / sahte / kaçtı / iptal + sonuç R."""
    sym = x["sym"]
    px = _px(sym)
    p = PLAN.planlar.get(sym)
    son = next((q for q in reversed(PLAN.gecmis) if q["sym"] == sym and (q.get("t") or 0) >= (x.get("t") or 0) - 3600), None)
    sig = next((s_ for s_ in reversed(engine.signals) if s_["sym"] == sym and s_.get("setup") == "kirilim"
                and (s_.get("t") or 0) >= (x.get("t") or 0) - 3600), None)
    st = "bekliyor"
    if sig:
        st = "kırıldı"
    elif p:
        st = {"onaylı": "kırıldı", "kaçtı": "kaçtı"}.get(p["st"], "bekliyor")
    elif son:
        st = {"sahte": "sahte", "iptal": "iptal", "süre": "süre", "onaylı": "kırıldı"}.get(son["st"], "bekliyor")
    giris = (p or {}).get("giris") or x["giris"]
    uz = round((giris / px - 1) * 100, 1) if px else None
    if st == "bekliyor" and uz is not None and uz <= 1.5:
        st = "yaklasiyor"
    pos = next((q for q in bot.positions if q["sym"] == sym and sig and q.get("sig") == sig["id"]), None)
    return {"sym": sym, "px": px, "ch": (summary(sym) or {}).get("ch"), "st": st, "uzak": uz, "giris": giris,
            "stop": (p or {}).get("stop") or x["stop"], "hedefler": (p or {}).get("hedefler") or x["hedefler"],
            "kat": x.get("kat"), "haber": x.get("haber"), "yz": x.get("yz"), "pct0": x.get("pct"),
            "r": sig.get("r") if sig else None, "pct": sig_yuzde(sig) if sig else None, "sig": sig["id"] if sig else None,
            "bot": (pos or {}).get("st"), "plan": (p or son or {}).get("id")}


def liste_sonuc():
    return [{k: v for k, v in _liste_durum(x).items() if k in ("sym", "st", "r", "pct", "giris", "kat")} for x in LISTE.get("liste") or []]


def liste_ozet():
    L = [_liste_durum(x) for x in LISTE.get("liste") or []]
    # karne: geçmiş günlerde listedeki hisselerin kırılım sonuçları
    rs = [y["r"] for g in (LISTE.get("gecmis") or []) for y in g.get("liste") or [] if y.get("r") is not None]
    ps = [y.get("pct") for g in (LISTE.get("gecmis") or []) for y in g.get("liste") or [] if y.get("r") is not None]
    kirildi = sum(1 for g in (LISTE.get("gecmis") or []) for y in g.get("liste") or [] if y.get("st") == "kırıldı")
    toplam = sum(len(g.get("liste") or []) for g in (LISTE.get("gecmis") or []))
    return {"gun": LISTE.get("gun"), "t": LISTE.get("t"), "durum": LISTE.get("durum"), "liste": L,
            "karne": {"gun": len(LISTE.get("gecmis") or []), "hisse": toplam, "kirildi": kirildi, "n": len(rs),
                      "avg": round(sum(rs) / len(rs), 3) if rs else None, "avg_p": _ort(ps),
                      "wr": round(100 * sum(1 for r in rs if r > 0) / len(rs)) if rs else None}}


async def liste_gonder():
    try:
        L = await gunun_listesi()
    except Exception as e:
        log.warning("Günün listesi hatası: %s", e)
        return
    html = liste_tg(L)
    feed_add("rapor", "", f"Günün Listesi: {len(L)} hisse", sub=" · ".join(f"{x['sym']} {fp_(x['giris'])} üstü" for x in L)
             or "Bugün ölçütleri geçen hisse yok", tone="bilgi", extra={"tg_skip": 1})
    if tg.ok and PUSH_PREF.get("tg_plan", 1):
        tg.send(html, quiet=False, konu="plan")
    if PUSH_PREF.get("push_plan") and L:
        push.notify("☀️ Günün Listesi", " · ".join(f"{x['sym']} {fk(x['giris'])}↑" for x in L), tag="liste", url="/")


def gunun_firsati():
    """Haberli koşan hisselerden en güçlü 2'si: öncesi seans tepesinin kırılımı planı."""
    out = []
    for r in scanner.rows():
        sym = r["sym"]
        n = r.get("news") or {}
        if r.get("news_kind") == "kötü" or not n:
            continue
        lv = levels(sym) or {}
        pmh = next((x["p"] for x in lv.get("lv", []) if x.get("k") == "pm" and "tepe" in x.get("t", "")), None)
        pml = next((x["p"] for x in lv.get("lv", []) if x.get("k") == "pm" and "dip" in x.get("t", "")), None)
        px = _px(sym)
        a5 = ((lv.get("fx") or {}).get("atr")) or (px or 0) * 0.01
        if not (pmh and px and px >= 1) or px < pmh * 0.9:
            continue
        giris = round(pmh * 1.002, 4)
        stop = max(pml or 0, giris - 2.5 * a5)
        if giris - stop <= 0 or (giris - stop) / giris > 0.12:
            stop = giris * 0.95
        hedef = giris + 2 * (giris - stop)
        out.append({"sym": sym, "pct": r.get("pct_now") if r.get("pct_now") is not None else r.get("pct"), "giris": giris,
                    "stop": round(stop, 4), "hedef": round(hedef, 4), "px": px, "haber": n.get("headline", ""),
                    "iyi": r.get("news_kind") == "iyi", "ai": (r.get("ai") or {}).get("skor")})
    out.sort(key=lambda x: (x["iyi"], x["ai"] or 0, x["pct"] or 0), reverse=True)
    return out[:2]


async def firsat_gonder():
    fs = gunun_firsati()
    if not fs:
        return
    for i, f in enumerate(fs):
        html = (f"⭐ <b>GÜNÜN FIRSATI{' #' + str(i + 1) if len(fs) > 1 else ''} · #{_h(f['sym'])} {f['pct'] or 0:+.0f}%</b>\n"
                f"🎯 Öncesi seans tepesi {fp_(f['giris'])} üstünü kırarsa giriş\n"
                f"💵 Giriş <b>{fp_(f['giris'])}</b>   🛑 Stop {fp_(f['stop'])}   🎯 Hedef {fp_(f['hedef'])}"
                + rr_satiri({"giris": f["giris"], "stop": f["stop"], "hedef": f["hedef"]}) +
                f"\n📰 {_h(f['haber'][:140])}\n<i>Açılışın ilk dakikaları çok oynaktır; kırılım mum kapanışıyla teyit edilmeli.</i>")
        feed_add("plan", f["sym"], f"Günün fırsatı: {fp_(f['giris'])} üstünü kırarsa giriş",
                 sub=f"stop {fp_(f['stop'])}   hedef {fp_(f['hedef'])}   şu an {fp_(f['px'])}", tone="bilgi",
                 extra={"lvl": f["giris"], "stop": f["stop"], "tgt": f["hedef"], "tg_skip_plan": 1})
        if tg.ok:
            tg.send(html, {"sym": f["sym"], "title": f"#{f['sym']}  günün fırsatı", "sub": f"{fp_(f['giris'])} üstü kırılırsa",
                           "lines": {"giris": f["giris"], "stop": f["stop"], "hedef": f["hedef"]},
                           "kart": {"yon": 1, "sym": f["sym"], "ad": "Günün fırsatı · öncesi seans tepesi kırılımı",
                                    "etiket": "★", "alt": (tr_or(f["haber"]) or "")[:70],
                                    "rr": f"1:{(f['hedef'] - f['giris']) / (f['giris'] - f['stop']):.1f}",
                                    "pot": f"{(f['hedef'] / f['giris'] - 1) * 100:+.1f}%",
                                    "risk": f"{(f['stop'] / f['giris'] - 1) * 100:.1f}%"}},
                    sym=f["sym"], haber=f["haber"], konu="sinyal")
        if PUSH_PREF.get("push_plan"):
            push.notify(f"⭐ Günün fırsatı: #{f['sym']}", f"{fp_(f['giris'])} üstü kırılırsa giriş · stop {fp_(f['stop'])}",
                        tag=f"firsat-{f['sym']}")


# ----------------------------------------------------------------- "hâlâ girilebilir mi?"
def girilebilir_mi(sig):
    """Sinyalden sonra fiyat nerede: giriş bölgesinde mi, uzaklaştı mı (kovalama), altına mı indi."""
    if sig.get("st") not in ("bekliyor", "açık"):
        return ""
    px = _px(sig["sym"])
    if not px:
        return ""
    e, s_, h, d = sig["e"], sig["s"], sig["h"], sig["dir"]
    risk = abs(e - s_) or e * 0.01
    uz = d * (px - e) / risk
    kalan = d * (h - px) / max(d * (px - s_), 1e-9) if d * (px - s_) > 0 else 0
    deg = (px / e - 1) * 100
    if uz <= -0.6:
        return f"📍 Şimdi {fp_(px)} ({deg:+.1f}%) · stopa yaklaştı, yeni giriş yapma"
    if uz <= 0.35:
        return f"📍 Şimdi {fp_(px)} ({deg:+.1f}%) · ✅ hâlâ giriş bölgesinde (kalan R/Ö 1:{kalan:.1f})"
    if kalan < 1.5:
        return f"📍 Şimdi {fp_(px)} ({deg:+.1f}%) · ⛔ uzaklaştı, kovalama (kalan R/Ö 1:{kalan:.1f})"
    return f"📍 Şimdi {fp_(px)} ({deg:+.1f}%) · girişten uzaklaşıyor (kalan R/Ö 1:{kalan:.1f})"


def spy_karsilastir(eq, cap0):
    """Botun sermaye eğrisi ile 'aynı parayla SPY alıp tutsaydın' eğrisi."""
    spy = (_daily_cache.get("SPY") or (0, []))[1]
    if not eq or len(spy) < 2:
        return []
    t0 = eq[0][0]
    d0 = datetime.fromtimestamp(t0, ET).date().isoformat()
    base = next((x[4] for x in spy if x[0] >= d0), None)
    if not base:
        return []
    out = []
    for t, _ in eq:
        d = datetime.fromtimestamp(t, ET).date().isoformat()
        c = next((x[4] for x in reversed(spy) if x[0] <= d), base)
        out.append([t, round(cap0 * c / base, 2)])
    return out


# ----------------------------------------------------------------- Telegram: komutlar, sonuç takibi, canlı tablo
SES_TR_ = {"pre": "Öncesi seans", "regular": "Normal seans", "post": "Sonrası seans", "closed": "Piyasa kapalı"}
ST_TR_ = {"hedef": "hedef geldi", "stop": "stop oldu", "süre": "süre doldu"}


def _px(sym):
    s_ = summary(sym) or {}
    return s_.get("p")


def tg_durum():
    b = bot.summary()
    c, td = b["capital"], b["today"]
    return (f"<b>ABD·BOT durumu</b> · {SES_TR_.get(cal.session(time.time()), '')}\n"
            f"Bot: {_h(bot.status)}{' · <b>yeni işlem KAPALI</b>' if not BOT_CFG.get('yeni_islem', 1) else ''}\n"
            f"Para: <b>{c['total']:.2f} $</b> · açık pozisyonlarda {c['used']:.0f} $ · boşta {c['free']:.0f} $\n"
            f"Bugün: {td['n']} işlem, {td['pnl']:+.2f} $ ({td['w']} kazanan) · açık {len(b['open'])} pozisyon\n"
            f"Piyasa havası: {_h(HAVA.get('etiket', '—'))} · koşan hisse: {len(scanner.runners)}\n"
            f"Kararlar bugün: {b['dec']['al']} alındı, {b['dec']['atla']} atlandı")


def tg_pozisyon_tablosu(baslik=True):
    b = bot.summary()
    rows = []
    for p in b["open"]:
        px = p.get("last") or _px(p["sym"])
        e = p.get("entry")
        up = p.get("upnl")
        ur = p.get("ur")
        up_s = f"{up:+.2f}" if up is not None else "—"
        ur_s = (f"{p['dir'] * (px / e - 1) * 100:+.1f}%" if px and e else "")
        rows.append(f"{p['sym']:<6}{'AL ' if p['dir'] > 0 else 'SAT'} {fp_(e):>8} {fp_(px):>8} {up_s:>7} {ur_s:>6}")
    now = datetime.now(TR).strftime("%H:%M")
    td = b["today"]
    head = f"📊 <b>Canlı pozisyonlar</b> · {now} TR\n" if baslik else ""
    if not rows:
        body = "Açık pozisyon yok."
    else:
        tot = sum(p.get("upnl") or 0 for p in b["open"])
        body = ("<pre>HİSSE YÖN    GİRİŞ    ŞİMDİ    K/Z $      %\n" + "\n".join(_h(r) for r in rows) +
                f"\nAçık toplam: {tot:+.2f} $</pre>")
    return (head + body + f"\nBugün kapanan: {td['n']} işlem, {td['pnl']:+.2f} $ · Para {b['capital']['total']:.2f} $")


KANAL_ADI = os.getenv("KANAL_ADI", "Kırılım Radarı")
SANAL_BOT = int(os.getenv("SANAL_BOT", "0"))   # 0: eski kurgularla otomatik sanal işlem kapalı · karne KIRDI planlarından


def kirdi_karne(gun_say=30):
    """Kanala giden KIRDI'lar · her plana LOT_USD, plan kurallarıyla (K1/K2 + izleyen stop, stop %10, komisyon dahil)."""
    cut = str(datetime.now(ET).date() - timedelta(days=gun_say))
    L = [r for r in KK["kayit"] if r["gun"] >= cut and _gorunur(r) and r.get("kt") and r["st"] not in ("bekliyor", "kırılmadı", "onaysız")]
    if not L:
        return None
    z = [_tepe_pct(r) or 0 for r in L]
    usd = 0
    for r in L:
        try:
            p_ = _plan_sonuc(r)
            usd += p_[1] if p_ else 0
        except Exception:
            pass
    return {"n": len(L), "k5": round(100 * sum(x >= 5 for x in z) / len(z)), "k20": sum(x >= 20 for x in z),
            "stop": sum(1 for r in L if r["st"] in ("stop", "sahte") and not r.get("k")), "usd": round(usd)}


def kirdi_karne_satir(gun_say=30):
    try:
        k = kirdi_karne(gun_say)
    except Exception:
        return ""
    return (f"{k['n']} KIRDI · +%5 ulaşan %{k['k5']} · +%20 {k['k20']} · K1'siz stop {k['stop']}"
            f" · plana uysaydın {'+' if k['usd'] >= 0 else ''}{k['usd']}$") if k else ""


def tg_karne(gun=None):
    """gun=None: tüm zamanlar; gun=7: son 7 gün (haftalık rapor)."""
    if not SANAL_BOT:
        gs = gun or 30
        return (f"🏁 <b>KIRDI karnesi</b> · son {gs} gün · kanala gidenler\n"
                + (kirdi_karne_satir(gs) or "Henüz sonuçlanmış KIRDI yok")
                + f"\n<i>Her plana {planmod.LOT_USD:g}$ · K1 ve K2'de üçte bir · son parça izleyen stop · stop %10 · komisyon dahil</i>"), None
    b = bot.summary()
    k = b["karne"] or {}
    closed = [p for p in bot.positions if p["st"] == "kapandı" and p.get("pnl") is not None]
    if gun:
        cut = time.time() - gun * 86400
        closed = [p for p in closed if (p.get("xt") or 0) >= cut]
    n = len(closed)
    w = sum(1 for p in closed if p["pnl"] > 0)
    pnl = sum(p["pnl"] for p in closed)
    rs = [p["r"] for p in closed if p.get("r") is not None]
    eq = k.get("eq") or []
    spy = spy_karsilastir(eq, k.get("cap0") or 250)
    bas = "Haftalık rapor (son 7 gün)" if gun else "Karne (tüm zamanlar)"
    txt = [f"🏁 <b>{bas}</b>",
           f"{n} işlem · kazanma %{round(100 * w / n) if n else 0} · işlem başı ort. {_p_(_ort([p.get('pct') for p in closed]))} · "
           f"<b>{pnl:+.2f} $</b>"]
    if eq:
        last = eq[-1][1]
        cap0 = k.get("cap0") or 250
        txt.append(f"Botun parası {last:.2f} $ (başlangıç {cap0:.0f} $, en büyük düşüş {k.get('mdd', 0):.2f} $)")
        if spy:
            bp, sp = (last / cap0 - 1) * 100, (spy[-1][1] / cap0 - 1) * 100
            txt.append(f"Bot {bp:+.1f}% · aynı parayla SPY tutsaydın {sp:+.1f}% → "
                       f"{'bot önde' if bp >= sp else 'SPY önde'} ({abs(bp - sp):.1f} puan)")
    if closed:
        by = {}
        for p in closed:
            by.setdefault(p["setup"], []).append(p["pnl"])
        st = sorted(((sum(v), len(v), k_) for k_, v in by.items()), reverse=True)
        txt.append("En iyi kurgu: " + ", ".join(f"{_h(sinyal.SETUP_AD.get(k_, k_))} {v:+.2f} $ ({m})" for v, m, k_ in st[:2]))
        if len(st) > 2:
            txt.append("En zayıf: " + f"{_h(sinyal.SETUP_AD.get(st[-1][2], st[-1][2]))} {st[-1][0]:+.2f} $ ({st[-1][1]})")
        best = max(closed, key=lambda p: p["pnl"])
        worst = min(closed, key=lambda p: p["pnl"])
        txt.append(f"En iyi işlem #{_h(best['sym'])} {best['pnl']:+.2f} $ · en kötü #{_h(worst['sym'])} {worst['pnl']:+.2f} $")
    png = None
    if gun and eq:
        cut = time.time() - gun * 86400
        idx = [i for i, x in enumerate(eq) if x[0] >= cut]
        if idx:
            i0 = max(0, idx[0] - 1)
            eq = eq[i0:]
            spy = spy[i0:] if spy else spy
            if spy and spy[0][1]:
                spy = [[t_, round(v * eq[0][1] / spy[0][1], 2)] for t_, v in spy]
    if grafik and len(eq) >= 2:
        png = grafik.ciz_karne(eq, spy, eq[0][1] if gun else (k.get("cap0") or 250), bas,
                               f"{n} işlem · {pnl:+.2f} $")
    return "\n".join(txt), png


async def tg_analiz(sym):
    a = await analiz_payload(sym)
    x = a.get("dk15") or {}
    if x.get("yok"):
        return f"#{_h(sym)}: {_h(x['yok'])}", None
    out = [f"🔎 <b>#{_h(sym)} analiz (15 dk)</b>", _h(x.get("ozet", ""))]
    for c in x.get("senaryo") or []:
        out.append(f"\n<b>{_h(c['ad'])}</b>: {_h(c['kosul'])}\nGiriş {fp_(c['giris'])} · stop {fp_(c['stop'])} · "
                   f"hedef {fp_(c['h1'])} / {fp_(c['h2'])} · R/Ö 1:{c.get('rr') or '—'}")
    if x.get("bozulur"):
        out.append(f"\n❌ Görünüm bozulur: {fp_(x['bozulur'])} altında kapanış" + (f". {_h(x['uyari'])}" if x.get("uyari") else ""))
    if a.get("yil"):
        out.append(f"52 hafta tepesine %{a['yil']['tepeye']}")
    b = bilanco_durum(sym)
    if b:
        out.append(f"⚠️ Bilanço {b}")
    png = None
    m = await get_m15(sym)
    if grafik and m and len(m) >= 40:
        fx = await asyncio.to_thread(formasyon.analyze, m[-260:])
        sc = (x.get("senaryo") or [{}])[0]
        png = await asyncio.to_thread(grafik.ciz, m, fx, f"#{sym}  analiz ve plan", x.get("ozet", "")[:110],
                                      {"giris": sc.get("giris"), "stop": sc.get("stop"), "hedef": sc.get("h1")},
                                      None, True, 130, "15 dk")
    return "\n".join(out), png


YARDIM = ("<b>Komutlar</b>\n/liste — ☀️ günün listesi ve durumu\n/girseydin — 💡 bugünkü kırılımlardan girseydin kaç % olurdu\n/hafta — 📅 haftanın özeti (her kırılım + isabet)\n/anket — 🗳 kanala \"bu hafta hangi hisse\" anketi\n/ders 1 — 🎓 mini kurs (5 ders)\n/kurgular — 🧭 kurgu kesici: hangi kurgu açık, hangisi gölgede\n/cikis — 🧪 çıkış laboratuvarı (4 çıkış kuralı karşılaştırması)\n/planlar — 📐 aktif kırılım planları (\"X kırılırsa giriş\")\n/yz QNME — 🧠 yapay zekâ internette araştırıp analiz eder\n/sor soru — 🧠 yapay zekâya sor (botun verisini bilir)\n/yzkarne — yapay zekâ kararlarının karnesi\n/neden VIVK — bot bu hisseye neden girmedi (hangi kurala takıldı)\n/kosantest — koşan küçük hisse kurgularını geçmiş veride test et\n/super — 💎 bugünün süper fırsatları ve karnesi\n/hisse QNME — hisse kartı (resimli)\n/panel — kontrol panelini yeniden kur ve sabitle\n/durum — bot ve para durumu\n/sahip — bu sohbeti bot sahibi yap (sağlık raporları buraya gelir)\n/saglik — 🩺 bot sağlık durumu\n/ekran — 👀 ben olsam bunları takip ederdim listesini kanala şimdi at\n/kuraltest — 🧪 kuralları geçmiş veride karşılaştır\n/pozisyon — açık pozisyonlar\n/karne — tüm sonuçlar + grafik\n"
          "/analiz QNME — 15 dk analiz ve plan (grafikli)\n/alarm QNME 0.90 — fiyat alarmı\n/alarmlar — kurulu alarmlar\n"
          "/alarmsil QNME — alarmı sil\n/yorum — yapay zekalı piyasa yorumu\n/rapor — gün sonu raporunu şimdi gönder\n/dur — yeni işlem açmayı durdur\n"
          "/basla — yeni işlem açmaya devam\n/ogren — bot ne öğrendi (saat, kurgular, model) · /ogren simdi — öğrenme turunu şimdi çalıştır\n"
          "/kanal — iletilen Telegram kanal sinyallerinin karnesi\n"
          "/sinyal @kanal metin — iletmesi kapalı kanal için sinyali elle yaz\n"
          "/kanalekle @kanal — kanalı otomatik izle · /kanalsil @kanal · /kanallar — izlenenler\n"
          "/denetci — Karar Denetçisi: modül karnesi ve gerçek performans\n"
          "Bir kanaldaki sinyal mesajını bana İLETİRSEN gölgede takip edip sonucunu ölçerim.\nSadece paper (sanal) hesap.")


_TG_ADMINS = {"t": 0, "ids": set()}


async def _yetkili(msg):
    """Komutu kim yazabilir: kanalın/grubun kendisi, kanal yöneticileri (özelden) ya da TG_ADMIN."""
    chat = msg.get("chat") or {}
    frm = msg.get("from") or {}
    ids = {str(chat.get("id")), "@" + str(chat.get("username") or "")}
    if TG_CHAT and TG_CHAT in ids and chat.get("type") == "channel":
        return True                                   # kanala sadece yöneticiler yazabilir
    uid = str(frm.get("id") or "")
    if not uid:
        return False
    if TG_ADMIN and uid == TG_ADMIN:
        return True
    if time.time() - _TG_ADMINS["t"] > 600:
        try:
            js = await tg.api("getChatAdministrators", chat_id=TG_CHAT)
            _TG_ADMINS["ids"] = {str((m.get("user") or {}).get("id")) for m in js.get("result") or []}
            _TG_ADMINS["t"] = time.time()
        except Exception:
            pass
    return uid in _TG_ADMINS["ids"]


def _ayar_kaydet():
    backup.data["ayar"] = {**{k: BOT_CFG[k] for k in AYAR_DEF}, **PUSH_PREF, "kapali": BOT_CFG.get("kapali", []), "zorla": BOT_CFG.get("zorla", [])}
    backup.dirty = True
    bot.ver += 1


async def tg_komut(text, chat, thread=None):
    parts = text.strip().split()
    cmd = parts[0].split("@")[0].lower().lstrip("/")
    arg = [x.upper() for x in parts[1:]]
    send = lambda html, png=None, sym=None: tg.send(html, {"png": png} if png else None, sym=sym, chat=chat,
                                                    thread=thread)
    if cmd in ("start", "yardim", "yardım", "help"):
        send(YARDIM_KISA)
    elif cmd in ("tum", "tüm", "tumkomutlar"):
        send(YARDIM)
    elif cmd == "sahip":
        if not sahip_chat() or str(sahip_chat()) == str(chat):
            KK["sahip"] = str(chat)
            kk_kaydet()
            send("✅ Bu sohbet bot sahibi olarak kaydedildi. Sağlık raporları, uyarılar ve kural testi buraya gelecek.\n\n"
                 + "\n".join(saglik_satirlari()))
        else:
            send("Bot sahibi zaten kayıtlı.")
    elif cmd in ("ekran", "takip"):
        if not radar_gonder():
            send("👀 Şu an kırılım seviyesine %4'ten yakın, alıcısı güçlü en az 2 hisse yok.")
    elif cmd == "bellek":
        bar_n = sum(len(v) for v in store.bars.values())
        send("💾 <b>BELLEK</b>\n" + "\n".join([
            f"Toplam {bellek_mb()} MB",
            f"Mum: {len(store.bars)} hisse · {bar_n:,} mum".replace(",", "."),
            f"Sinyal: {len(engine.signals)} · test {len(BT.get('sigs') or [])} · koşan testi {len(KT.get('sigs') or [])}",
            f"Plan: aktif {len(PLAN.planlar)} · geçmiş {len(PLAN.gecmis)} · karne {len(KK['kayit'])}",
            f"Akış: {len(AKIS)} hisse · kote {len(KOTE)}",
            f"Telegram: meta {len(tg.meta)} · msg {len(tg.msg)} · kuyruk {len(tg.queue)}",
            f"Bot günlüğü: {len(bot.journal)} · pozisyon {len(bot.positions)}",
            f"Sadece plan modu: {'açık' if SADECE_PLAN else 'kapalı'} · sinyal geçmişi {SIG_GUN} gün"]))
    elif cmd in ("saglik", "sağlık"):
        send("🩺 <b>SAĞLIK</b>\n" + "\n".join(saglik_satirlari()))
    elif cmd in ("kuraltest", "kural"):
        if KRT["running"]:
            send(f"🧪 Kural testi çalışıyor: {KRT['prog']}")
        elif arg and arg[0] in ("SONUC", "SONUÇ"):
            krt_gonder()
        else:
            KRT["istek"] = 1
            send("🧪 Kural testi sıraya alındı: normal seans kapalıyken başlar (son 10 gün, ~40 koşan hisse, 6 kural seçeneği). "
                 "Bitince sonuç kartı gelecek.")
    elif cmd == "durum":
        send(tg_durum())
    elif cmd == "yorum":
        y = await ai_yorum(cal.session(time.time()) in ("post", "closed"))
        send(y or "Yapay zeka yorumu için Render'da GEMINI_API_KEY girili olmalı (ya da kota doldu, birazdan tekrar dene).")
    elif cmd == "panel":
        tg.table = {}
        await tg_panel(force=True)
    elif cmd in ("pozisyon", "pozisyonlar", "poz"):
        send(tg_pozisyon_tablosu())
    elif cmd == "karne":
        t_, png = tg_karne()
        send(t_, png)
    elif cmd in ("super", "süper"):
        send(super_komut())
    elif cmd in ("yz", "analiz2", "yapayzeka"):
        if not arg:
            send("Kullanım: /yz QNME — yapay zekâ internette araştırıp analiz eder")
            return
        if not YZM.hazir:
            send("Yapay zekâ için Render Environment'a GEMINI_API_KEY girilmeli.")
            return
        sym = re.sub(r"[^A-Z.\-]", "", arg[0])[:8]
        sm = summary(sym) or {}
        txt, kay = await YZM.analiz(sym, {"ad": ADLAR_TR.get(sym, ""), "p": sm.get("p"), "ch": sm.get("ch"), "metin": yz_hisse_metni(sym)})
        if not txt:
            send(f"Yapay zekâ şu an cevap veremedi ({_h(YZM.durum)}). Biraz sonra tekrar dene.")
            return
        send(f"🧠 <b>#{_h(sym)} · yapay zekâ analizi</b>\n{_h(txt[:2800])}"
             + ("\n\n🔗 " + " · ".join(f'<a href="{_h(k["u"])}">{_h(k["t"] or "kaynak")}</a>' for k in kay[:4]) if kay else ""), sym=sym)
    elif cmd in ("sor", "soru"):
        q = text.strip().split(None, 1)[1] if len(text.strip().split(None, 1)) > 1 else ""
        if not q:
            send("Kullanım: /sor bugün neden zarar ettik?")
            return
        txt, kay = await YZM.sor(q[:500], yz_bot_ozeti())
        send(("🧠 " + _h(txt[:3000])) if txt else f"Yapay zekâ şu an cevap veremedi ({_h(YZM.durum)}).")
    elif cmd in ("yzkarne", "yapayzekakarne"):
        k = yz_karne()
        al_, pas_ = k["al"], k["pas"]
        if yz_yetki():
            dur_ = "✅ kararları botu etkiliyor"
        else:
            dur_ = f"⏳ gölgede ölçülüyor (en az {k['min']} sonuç ve AL/PAS farkı +{k['esik']}R gerekli)"
        fr_ = lambda v: "—" if v is None else f"{v:+.2f}R"
        send(f"🧠 <b>Yapay zekâ karnesi</b>\nAL dedikleri: {al_['n']} sinyal, ort. {fr_(al_['avg'])}"
             + (f", %{al_['wr']} kazandı" if al_['wr'] is not None else "") + "\n"
             f"PAS dedikleri: {pas_['n']} sinyal, ort. {fr_(pas_['avg'])}\nAyırt gücü: {fr_(k['guc'])} · {dur_}\n"
             f"Durum: {_h(YZM.durum)}\nModeller: kısa işler {_h(YZM.hafif or '—')}, araştırma {_h(YZM.agir or scanner.ai_model)}")
    elif cmd in ("planlar", "plan", "kirilim", "kırılım"):
        send(planlar_tg())
    elif cmd in ("liste", "gunun", "günün"):
        L = [_liste_durum(x) for x in LISTE.get("liste") or []]
        if not L:
            send("☀️ Bugünün listesi henüz yok. Açılıştan ~25 dk önce hazırlanır.")
        else:
            ik = {"bekliyor": "⏳", "yaklasiyor": "🟡", "kırıldı": "✅", "sahte": "⚠️", "kaçtı": "🏃", "iptal": "✖️", "süre": "⌛"}
            send("☀️ <b>Günün Listesi</b>\n" + "\n".join(
                f"{ik.get(x['st'], '•')} <b>{_h(x['sym'])}</b> <code>{fk(x['giris'])}</code> üstü · şimdi {fk(x['px'])}"
                + (f" · tetiğe {fy(x['uzak'])}" if x['st'] in ('bekliyor', 'yaklasiyor') and x['uzak'] is not None else "")
                + (f" · {_p_(x['pct'])}" if x.get('pct') is not None else "") for x in L))
    elif cmd in ("kurgular", "kesici", "kurgu"):
        k = kesici_ozet()
        dur_ = {"acik": "🟢", "golge": "🌑", "kapali": "⛔"}
        send("🧭 <b>Kurgu kesici</b> · " + ("açık" if k["aktif"] else "kapalı") + f" · {k['acik']}/{k['toplam']} kurgu işlemde\n"
             + "\n".join(f"{dur_.get(x['durum'], '•')} {_h(x['ad'])}: " + (f"{x['n']} sinyal, işlem başı ort. {_p_(x.get('avg_p'))}" if x["n"] else "veri yok")
                         + (" · elle" if x["mod"] != "oto" else "") for x in k["liste"] if x["n"] or x["mod"] != "oto")
             + f"\n<i>Kural: son {k['esik']['gun']} günde {k['esik']['n']}+ sinyal ve ortalaması zarardaysa (riskin %15'inden fazla) → gölge; "
               f"gölgedeki son {k['esik']['ac_n']} sinyal kâra geçince açılır.</i>")
    elif cmd in ("cikis", "çıkış", "lab"):
        send(lab_tg())
    elif cmd in ("girseydin", "girsaydin", "girseydim"):
        girseydin_gonder(zorla=True, chat=chat)
    elif cmd in ("hafta", "haftalik", "haftalık", "ozet", "özet"):
        if not hafta_ozet_gonder(chat=chat):
            send("📅 Bu hafta henüz sonuçlanmış kırılım yok.")
    elif cmd in ("karsilastir", "karşılaştır", "kiyas"):
        send(karsilastir_tg() or "📊 Bu hafta henüz karşılaştırılacak kırılım yok.")
    elif cmd in ("kacan", "kaçan", "kacanlar"):
        send(kacan_dedektif() or "🕵️ Bugün dinlenen kanallardan hisse gelmedi.")
    elif cmd in ("gece", "after"):
        A = gece_adaylari()
        if not A:
            send(f"🌙 Şu an seans sonrası aday yok (bu komut ABD seans sonrasında, {et_tr(16)}–{et_tr(20)} TR arası çalışır).")
        else:
            send("🌙 <b>Gece adayları</b> (kanala ≥" + str(GECE_ESIK) + " puan gider)\n" + "\n".join(
                f"{'✅' if a['puan'] >= GECE_ESIK else '·'} #{_h(a['sym'])} {fk(a['px'])} {fy(a['pct'])} · puan {a['puan']} · {_h(', '.join(a['neden']))}"
                for a in A[:8]))
    elif cmd in ("haftakart",):
        haftalik_gonder(chat=chat)
    elif cmd == "anket":
        ok_ = await anket_gonder(None if not arg else chat)
        send("🗳 Anket kanala gönderildi." if ok_ else "Anket gönderilemedi (botun kanalda anket yetkisi olmalı).")
    elif cmd in ("ders", "kurs"):
        try:
            send(ders_tg(int(arg[0]) - 1 if arg else 0))
        except ValueError:
            send(ders_tg(-1))
    elif cmd in ("neden", "niye"):
        if not arg:
            send("Kullanım: /neden VIVK — bot bu hisseye neden girmedi / girdi")
            return
        sym = re.sub(r"[^A-Z.\-]", "", arg[0])[:8]
        send(f"🔎 <b>#{_h(sym)} · bot neden girmedi?</b>\n" + "\n".join(_h(x) for x in neden_rapor(sym)), sym=sym)
    elif cmd in ("kosantest", "koşantest"):
        if KT["running"]:
            send(f"Koşan hisse testi zaten çalışıyor: {_h(KT['prog'])}")
        else:
            KT["istek"] = 1
            send("🧪 Koşan hisse testi sıraya alındı: normal seans dışında başlar (20 gün, 10–40 dk sürer). Bitince haber veririm.")
    elif cmd == "hisse":
        if not arg:
            send("Kullanım: /hisse QNME")
            return
        sym = re.sub(r"[^A-Z.\-]", "", arg[0])[:8]
        VIEWED[sym] = time.time()
        v = hisse_kart_veri(sym)
        if not v:
            send(f"#{_h(sym)} için fiyat yok. Listede değilse /analiz {sym} ile önce veriyi çektir.")
            return
        png = await asyncio.to_thread(kart.hisse_kart, v) if kart else None
        send(f"🔎 <b>#{_h(sym)}</b> {fp_(v['p'])}" + (f" · {v['ch']:+.2f}%" if v.get("ch") is not None else "")
             + "\n" + " · ".join(f"{a}: {_h(b)}" for a, b in v["satirlar"]), png, sym=sym)
    elif cmd == "analiz":
        if not arg:
            send("Kullanım: /analiz QNME")
            return
        sym = re.sub(r"[^A-Z.\-]", "", arg[0])[:8]
        VIEWED[sym] = time.time()
        try:
            t_, png = await tg_analiz(sym)
            send(t_, png, sym)
        except Exception as e:
            send(f"#{_h(sym)} analiz yapılamadı: {_h(str(e)[:100])}")
    elif cmd == "alarm":
        if len(arg) < 2:
            send("Kullanım: /alarm QNME 0.90")
            return
        sym = re.sub(r"[^A-Z.\-]", "", arg[0])[:8]
        try:
            p = float(arg[1].replace(",", "."))
        except ValueError:
            send("Fiyatı sayı olarak yaz: /alarm QNME 0.90")
            return
        ensure_sym(sym)
        VIEWED[sym] = time.time()
        now_p = _px(sym)
        yon = ("üst" if p >= now_p else "alt") if now_p else "üst"
        tg.alarms = [a for a in tg.alarms if not (a["sym"] == sym and abs(a["p"] - p) < 1e-9)][-299:]
        tg.alarms.append({"sym": sym, "p": p, "yon": yon, "t": int(time.time()), "chat": chat})
        tg.persist()
        send(f"⏰ Alarm kuruldu: #{_h(sym)} {fp_(p)} {'üstüne çıkınca' if yon == 'üst' else 'altına inince'}"
             + (f" (şu an {fp_(now_p)})" if now_p else " (fiyat verisi birkaç dakika içinde gelir)"), sym=sym)
    elif cmd == "alarmlar":
        send("⏰ <b>Alarmlar</b>\n" + ("\n".join(f"#{_h(a['sym'])} {fp_(a['p'])} {a['yon']}" for a in tg.alarms)
                                       or "Kurulu alarm yok."))
    elif cmd == "alarmsil":
        n0 = len(tg.alarms)
        tg.alarms = [a for a in tg.alarms if arg and a["sym"] != arg[0]] if arg else []
        tg.persist()
        send(f"{n0 - len(tg.alarms)} alarm silindi.")
    elif cmd == "rapor":
        html, ch = gunsonu_tg()
        png = await asyncio.to_thread(ch["fn"]) if ch else None
        t_, s_ = gun_sonu_raporu()
        send(html + f"\n<i>{_h(s_)}</i>", png)
    elif cmd in ("ogren", "öğren", "ogrenme"):
        if arg and arg[0] in ("SIMDI", "ŞIMDI", "ŞİMDİ", "CALISTIR", "ÇALIŞTIR"):
            st_ = oto_calistir(duyur=False)
            send("🧠 Öğrenme turu çalıştı:\n" + "\n".join(f"• {_h(b_)}" for _, b_, _ in st_) if st_ else
                 "Kendini ayarlama kapalı (Ayarlar → Kendini ayarlasın).")
        else:
            send(ogren_tg() + "\n\n" + learner.ozet())
    elif cmd in ("modelkarne", "model"):
        send(learner.ozet())
    elif cmd == "kanal":
        send(dis.tg_metin())
    elif cmd in ("denetci", "denetçi", "karar"):
        send(denetci_tg())
    elif cmd == "kanalekle":
        if not arg:
            send("Kullanım: /kanalekle @NasdaqPatronu")
            return
        k = dinle.ekle(parts[1])
        if not k:
            send("Kanal adı geçersiz. Örnek: /kanalekle @NasdaqPatronu ya da t.me/NasdaqPatronu")
            return
        _dinle_kaydet()
        send(f"👂 @{_h(k)} izleniyor. Son 6 günün mesajları da okunup ölçülecek; yeni sinyaller otomatik kaydedilir.\n"
             f"Dinleyici: {_h(dinle.status)}")
    elif cmd == "kanalsil":
        k = dinle.sil(parts[1]) if len(parts) > 1 else None
        if k:
            _dinle_kaydet()
        send(f"@{_h(k)} artık izlenmiyor (eski ölçümler karnede kalır)." if k else "Kullanım: /kanalsil @kanal")
    elif cmd == "kanallar":
        ks = dinle.kanallar
        satir = [f"• @{_h(k)}{' (grup: sadece yöneticiler)' if v.get('tur') == 'grup' else ''} · {v.get('n', 0)} sinyal"
                 + (f" · ⚠️ {_h(v['uyari'])}" if v.get("uyari") else "")
                 + (f" · {v['resim']} resimli mesaj okunamadı" if v.get("resim") else "")
                 + (f" · hata: {_h(v['hata'])}" if v.get("hata") else "") for k, v in ks.items()]
        send("👂 <b>İzlenen kanallar</b>\n" + ("\n".join(satir) or "Yok. Ekle: /kanalekle @kanal")
             + f"\nDinleyici: {_h(dinle.status)}")
    elif cmd == "sinyal":
        # İletmesi kapalı kanallar için: /sinyal @KanalAdi $QNME al 0.85 stop 0.78 hedef 1.05
        rest = text.strip().split(None, 1)[1] if len(text.strip().split(None, 1)) > 1 else ""
        kanal = "elle"
        if rest.startswith("@"):
            kanal, _, rest = rest.partition(" ")
            kanal = kanal.lstrip("@")[:40] or "elle"
        if not rest:
            send("Kullanım: /sinyal @KanalAdi $QNME al 0.85 stop 0.78 hedef 1.05\n(Paylaşım saati olarak şu an alınır.)")
            return
        await dis_iletildi({"text": rest, "chat": {"id": chat}, "date": int(time.time()),
                            "forward_origin": {"type": "channel", "chat": {"username": kanal}, "date": int(time.time())},
                            "message_thread_id": thread, "is_topic_message": bool(thread)})
    elif cmd in ("dur", "durdur"):
        BOT_CFG["yeni_islem"] = 0
        _ayar_kaydet()
        send("⏸ Bot yeni işlem açmayı DURDURDU. Açık pozisyonlar yönetilmeye devam ediyor. Devam için /basla")
    elif cmd in ("basla", "başla", "devam"):
        BOT_CFG["yeni_islem"] = 1
        _ayar_kaydet()
        send("▶️ Bot yeni işlem açmaya devam ediyor.")
    else:
        send("Bilinmeyen komut. /yardim yaz.")


YARDIM_KISA = ("<b>Komutlar</b>\n"
               "/liste — ☀️ günün listesi\n/planlar — 📐 kırılım bekleyen planlar\n/hisse QNME — hisse kartı\n"
               "/analiz QNME — analiz ve plan\n/neden QNME — bot neden vermedi\n/kacan — 🕵️ kanalların verip bizim kaçırdıklarımız\n/karsilastir — 📊 bu hafta kanallarla karşılaştırma\n"
               "/gece — 🌙 gece hissesi adayları\n/hafta — 📅 haftanın özeti\n/karne — tüm sonuçlar\n/saglik — 🩺 bot sağlığı\n\n"
               "<i>Diğer bütün komutlar: /tum</i>")
KOMUTLAR = (("liste", "☀️ Günün listesi"), ("planlar", "📐 Kırılım bekleyen planlar"), ("hisse", "Hisse kartı: /hisse QNME"),
            ("analiz", "Analiz ve plan: /analiz QNME"), ("neden", "Bot neden vermedi: /neden QNME"),
            ("kacan", "🕵️ Kaçan hisseler"), ("karsilastir", "📊 Kanallarla karşılaştırma"), ("gece", "🌙 Gece hissesi adayları"), ("hafta", "📅 Haftanın özeti"),
            ("karne", "Tüm sonuçlar"), ("saglik", "🩺 Bot sağlığı"), ("tum", "Bütün komutlar"))
KOMUTLAR_ESKI = (("planlar", "📐 Aktif kırılım planları"), ("yz", "🧠 Yapay zekâ analizi: /yz QNME"), ("sor", "🧠 Yapay zekâya sor: /sor bugün nasıl gitti"),
            ("neden", "Bot bu hisseye neden girmedi: /neden VIVK"), ("super", "💎 Bugünün süper fırsatları"), ("hisse", "Hisse kartı: /hisse QNME"), ("panel", "Kontrol panelini yeniden kur"), ("durum", "Bot ve para durumu"), ("pozisyon", "Açık pozisyonlar"),
            ("karne", "Sonuçlar + grafik"), ("analiz", "Hisse analizi: /analiz QNME"),
            ("alarm", "Fiyat alarmı: /alarm QNME 0.90"), ("alarmlar", "Kurulu alarmlar"), ("rapor", "Gün sonu raporu"),
            ("yorum", "Yapay zekalı piyasa yorumu"), ("ogren", "Bot ne öğrendi"),
            ("kanal", "Kanal sinyallerinin karnesi"), ("denetci", "Karar Denetçisi karnesi"), ("kanalekle", "Kanalı otomatik izle: /kanalekle @kanal"),
            ("kanallar", "İzlenen kanallar"), ("dur", "Yeni işlemleri durdur"), ("basla", "Yeni işlemlere devam"),
            ("yardim", "Komut listesi"))


async def tg_kurulum():
    """Bot adı, sohbet türü (kanal / konulu grup), konular, komut menüsü ve Mini App menü düğmesi."""
    me = await tg.api("getMe")
    tg.username = ((me or {}).get("result") or {}).get("username") or ""
    ch = ((await tg.api("getChat", chat_id=_chat_id())) or {}).get("result") or {}
    tg.chat_type = ch.get("type", "")
    tg.forum = bool(ch.get("is_forum"))
    cmds = [{"command": c, "description": d} for c, d in KOMUTLAR]
    await tg.api("deleteMyCommands")
    await tg.api("setMyCommands", commands=cmds)            # botun özelinde de aynı sade menü
    if tg.chat_type in ("group", "supergroup"):            # grupta "/" menüsü sadece yöneticilere görünür
        await tg.api("setMyCommands", commands=cmds, scope={"type": "chat_administrators", "chat_id": _chat_id()})
    if MINI_APP:
        await tg.api("setChatMenuButton", menu_button={"type": "web_app", "text": "ABD·BOT",
                                                       "web_app": {"url": SITE_URL}})
    if tg.forum:
        changed = False
        for k, (ad, renk) in TG_KONULAR.items():
            if tg.topics.get(k):
                continue
            js = await tg.api("createForumTopic", chat_id=_chat_id(), name=ad, icon_color=renk)
            tid = ((js or {}).get("result") or {}).get("message_thread_id")
            if tid:
                tg.topics[k] = tid
                changed = True
            else:
                log.warning("Telegram konusu açılamadı (%s): %s", ad, (js or {}).get("description"))
                break
        if changed:
            tg.persist()
    tg.kur_st = f"{'konulu grup' if tg.forum else tg.chat_type or '?'} · @{tg.username or '?'}"
    tg.cmd_st = tg.kur_st


async def tg_komut_loop():
    """Telegram'dan gelen komutları dinler (uzun sorgu, ücretsiz)."""
    await asyncio.sleep(15)
    if not tg.ok:
        tg.cmd_st = "kapalı"
        return
    try:
        await tg.api("deleteWebhook")
        await tg_kurulum()
    except Exception:
        pass
    async with httpx.AsyncClient(timeout=40) as c:
        while True:
            try:
                r = await c.get(f"https://api.telegram.org/bot{TG_TOKEN}/getUpdates",
                                params={"offset": tg.offset, "timeout": 25,
                                        "allowed_updates": json.dumps(["message", "channel_post", "callback_query", "chat_member"])})
                js = r.json() if r.status_code == 200 else {}
                if r.status_code == 409:
                    tg.cmd_st = "başka bir yer de bu botu dinliyor (409)"
                    await asyncio.sleep(60)
                    continue
                tg.cmd_st = "dinliyor · " + getattr(tg, "kur_st", "")
                for u in js.get("result", []):
                    tg.offset = u["update_id"] + 1
                    if u.get("callback_query"):
                        _gorev(_tg_dugme_guvenli(u["callback_query"]))      # beklemeden: düğme anında cevaplanır
                        continue
                    if u.get("chat_member"):
                        davet_katilim(u["chat_member"])
                        continue
                    m = u.get("message") or u.get("channel_post") or {}
                    text = m.get("text") or ""
                    if m.get("forward_origin") or m.get("forward_date"):
                        if await _yetkili(m):
                            try:
                                await dis_iletildi(m)
                            except Exception as e:
                                log.warning("İletilen sinyal hatası: %s", e)
                        continue
                    if not text.startswith("/"):
                        continue
                    if not await _yetkili(m):
                        if (m.get("chat") or {}).get("type") == "private":
                            _gorev(tg_halk_komut(text, m["chat"]["id"]))
                        continue
                    _gorev(_tg_komut_guvenli(text, m["chat"]["id"],
                                             m.get("message_thread_id") if m.get("is_topic_message") else None))
            except Exception as e:
                tg.cmd_st = f"hata: {str(e)[:60]}"
                await asyncio.sleep(10)


def denetci_tg():
    k = DEN.get("karne")
    out = ["🧭 <b>Karar Denetçisi</b>"]
    if not k:
        out.append("Karne henüz hesaplanmadı (açılıştan ~2 dk sonra hazır olur).")
    else:
        kr = k["kararlar"]
        out.append(f"Kararların gerçek sonucu ({k['n']} sinyal):")
        for x, ad in (("AL", "🟢 AL"), ("BEKLE", "🟡 BEKLE"), ("PAS", "🔴 PAS GEÇ")):
            v = kr.get(x) or {}
            if v.get("n"):
                out.append(f"{ad}: {v['n']} sinyal · ort. {v['avg']:+.2f}R · tutma %{v['wr']}")
        out.append("\n<b>Modül karnesi</b> (ayırt gücü = olumlu ort. − olumsuz ort.)")
        for r in k["moduller"]:
            if r["guc"] is None:
                out.append(f"• {r['ad']}: yeterli veri yok")
            else:
                out.append(f"• {r['ad']}: <b>{r['guc']:+.2f}R</b> (olumlu {r['olumlu']:+.2f} / olumsuz {r['olumsuz']:+.2f})")
    p = denetci.performans(bot.positions)
    if p.get("n"):
        kf = p["kar_faktoru"] if p["kar_faktoru"] is not None else "—"
        out.append(f"\n<b>Gerçek performans</b> ({p['n']} işlem)\nBeklenen getiri {(p['beklenen_r'] or 0):+.2f}R · "
                   f"kâr faktörü {kf} · maks. düşüş {p['mdd']:.2f} $ · işlem başı maliyet ~{p['maliyet_islem']:.2f} $")
    return "\n".join(out)


# ---- piyasa kapalıyken (hafta sonu, tatil, gece) Telegram'a sadece gerçekten önemli haber / koşan gider
_TOPLU_HABER = re.compile(r"\b\d+\s+[\w\s&,.-]{0,40}stocks?\s+(are\s+)?moving|stocks moving in|mid-?day movers|"
                          r"market movers|top (gainers|losers)|biggest (gainers|losers|movers)|stocks to watch|"
                          r"movers (in|for|of)\b|(pre-?market|after-?hours|after-market) movers", re.I)
_ONEMLI_HABER = ("fda approv", "fda clear", "to be acquired", "acquisition", "acquire", "merger", "buyout", "tender offer",
                 "take private", "bankruptcy", "chapter 11", "delist", "reverse split", "reverse stock split", "offering",
                 "topline", "phase 3", "trading halt", "sec charges", "fraud")
KOSAN_TG = {}                # sym -> son Telegram duyurusu (yedekte; yeniden başlamada tekrar gitmesin)
KOSAN_TG_ARA = 18 * 3600     # aynı hisse 18 saatte bir kez "koşan" olarak duyurulur


def toplu_haber(h):
    """'12 Industrials Stocks Moving In Friday's Session' gibi liste haberleri: hisseye özel katalizör değil."""
    return bool(h and _TOPLU_HABER.search(h))


def onemli_haber(h, t_iso=None, saat=12):
    """Piyasa kapalıyken de duyurulacak kadar önemli mi: FDA, satın alma, iflas, ihraç… ve son 12 saatte."""
    if not h or toplu_haber(h):
        return False
    hl = h.lower()
    if not any(w in hl for w in _ONEMLI_HABER):
        return False
    return not t_iso or time.time() - _iso_epoch(t_iso) <= saat * 3600


def kosan_tg_izin(sym, ex):
    now = time.time()
    if now - KOSAN_TG.get(sym, 0) < KOSAN_TG_ARA:
        return False
    if cal.session(now) == "closed" and not ex.get("onemli"):
        return False                             # hafta sonu / gece: önemli haber yoksa duyurma
    KOSAN_TG[sym] = now
    for k_ in [k_ for k_, v_ in KOSAN_TG.items() if now - v_ > 3 * 86400]:
        KOSAN_TG.pop(k_, None)
    backup.data["kosan_tg"] = dict(KOSAN_TG)
    backup.dirty = True
    return True


def tr_or(h):
    """Haber başlığının Türkçesi (çevrildiyse), yoksa kendisi."""
    if not h:
        return h
    return ((tg.tr_cache.get(h) or {}).get("tr")) or h


def kanalsiz(txt, it):
    """Telegram mesajlarında kanal adı yazılmaz: '@ad' / 'ad' → 'takip edilen kanal'."""
    ad = str((it or {}).get("kanal") or "").lstrip("@")
    if ad:
        txt = re.sub(r"(kanal\s+)?@?" + re.escape(ad), "takip edilen kanal", txt, flags=re.I)
    return txt


async def dis_iletildi(m):
    """Telegram'dan iletilen kanal mesajı: sinyali kaydet, hisseyi izlemeye al, yanıt ver."""
    chat = m["chat"]["id"]
    thread = m.get("message_thread_id") if m.get("is_topic_message") else None
    it, why = dis.ekle(m, ses_of=cal.session)
    plan_kanal(it)
    if not it:
        tg.send(_h(why), chat=chat, thread=thread)
        return
    backup.data["dis"] = dis.st
    yedek_hemen()
    sym = it["sym"]
    if tarayici.SYM_RE.match(sym):
        ensure_sym(sym)
        VIEWED[sym] = time.time()
        try:
            scanner.recent_news_syms[sym] = time.time()   # seans dışı taramaya aday
        except Exception:
            pass
    tg.send(_h(kanalsiz(dis.kayit_metin(it), it)), sym=sym, chat=chat, thread=thread)
    DIS_TETIK.set()


DIS_TETIK = asyncio.Event()


KANAL_BESLE = int(os.getenv("KANAL_BESLE", "1"))   # 1: dinlenen kanalların hissesi izlemeye alınır · 0: sadece karşılaştırma


async def dis_oto(m):
    """Dinleyicinin okuduğu kanal mesajı. Sinyal değilse sessizce geçer. Döner: kaydedildi mi."""
    it, _ = dis.ekle(m, ses_of=cal.session)
    if KANAL_BESLE:
        plan_kanal(it)
    if not it:
        return False
    backup.data["dis"] = dis.st
    yedek_hemen(60)
    sym = it["sym"]
    if tarayici.SYM_RE.match(sym) and time.time() - it["t"] < 6 * 3600 and KANAL_BESLE:
        if sym not in scanner.runners and sym not in PLAN.planlar and sym not in SYMBOLS:
            KB = backup.data.setdefault("kanal_kaynak", {})          # 👂 bu hisseyi bot kanal sayesinde gördü
            KB.setdefault(_gun_et(), {}).setdefault(sym, int(time.time()))
            for g_ in sorted(KB)[:-15]:
                KB.pop(g_, None)
        ensure_sym(sym)
        VIEWED[sym] = time.time()
        try:
            scanner.recent_news_syms[sym] = time.time()
        except Exception:
            pass
    if not m.get("_eski"):          # ilk eklemede geçmiş mesajlar için bildirim yağdırma
        tg.send(_h(kanalsiz(dis.kayit_metin(it), it)), sym=sym, quiet=True)
    DIS_TETIK.set()
    return True


_YEDEK_HEMEN = {"t": 0.0}


def yedek_hemen(min_ara=180):
    """Önemli değişiklikte yedeği beklemeden al (bot sık yeniden başlarsa kayıt kaybolmasın)."""
    backup.dirty = True
    if backup.enabled and time.time() - _YEDEK_HEMEN["t"] >= min_ara:
        _YEDEK_HEMEN["t"] = time.time()
        asyncio.create_task(backup.save(engine, bot))


def _dinle_kaydet():
    backup.data["dinle"] = dinle.st
    yedek_hemen()


async def dinle_loop():
    await dinle.loop(_dinle_kaydet)


async def dis_loop():
    """İletilen kanal sinyallerini dakikalık veriyle gölgede takip eder (2 dk'da bir ya da yeni mesajda)."""
    await asyncio.sleep(40)
    while True:
        try:
            await asyncio.wait_for(DIS_TETIK.wait(), timeout=120)
        except asyncio.TimeoutError:
            pass
        DIS_TETIK.clear()
        acik = dis.acik()
        if not acik:
            dis.status = f"{len(dis.items)} kayıt, açık yok"
            continue
        syms = sorted({x["sym"] for x in acik if tarayici.SYM_RE.match(x["sym"])})
        try:
            rd = await asyncio.to_thread(yahoo_fetch, syms, "7d") if syms else {}
        except Exception as e:
            rd = {}
            dis.status = f"veri hatası: {str(e)[:60]}"
        degisti = False
        now = time.time()
        for x in acik:
            b = rd.get(x["sym"])
            if not b and x["sym"] in store.bars:
                b = {t: r for t, r in store.bars[x["sym"]].items() if t >= x["t"] - 1800}
            try:
                if dis.degerlendir(x, b or {}, now):
                    degisti = True
                    if x["st"] in ("hedef", "stop", "süre"):
                        tg.send(f"📡 #{_h(x['sym'])} (takip edilen kanal) sonuçlandı: <b>{_h(x['st'])}</b> "
                                f"{_p_(sig_yuzde(x))} · en iyi nokta %{(x.get('mfe') or 0):+.1f}", sym=x["sym"])
            except Exception as e:
                log.debug("Dış sinyal değerlendirme hatası %s: %s", x.get("sym"), e)
        for s_ in syms:
            if any(x["sym"] == s_ and x["st"] in ("bekliyor", "açık") for x in acik):
                VIEWED[s_] = now
        if degisti:
            backup.data["dis"] = dis.st
            yedek_hemen(60)
        dis.status = f"{len(dis.items)} kayıt, {len(dis.acik())} açık"


async def tg_takip_loop():
    """20 sn'de bir: sinyal sonuçlarını eski mesaja yanıt olarak yaz, fiyat alarmlarını kontrol et,
    kanalın başındaki canlı pozisyon tablosunu güncelle."""
    await asyncio.sleep(40)
    tick = 0
    while True:
        await asyncio.sleep(20)
        tick += 1
        if not tg.ok:
            continue
        try:
            # 1) sinyal sonucu (bot girmediyse; girdiyse bot kapanışı zaten yanıt olarak yazar)
            for key in [k for k in list(tg.msg) if k.startswith("s:") and k not in tg.done]:
                sig = engine.by_id.get(key[2:])
                if not sig:
                    tg.done.add(key)          # eski gün: artık takip edilmiyor
                    continue
                if sig.get("st") not in ST_TR_ or sig.get("r") is None:
                    continue
                tg.done.add(key)
                if any(p.get("sig") == sig["id"] for p in bot.positions if p["st"] != "iptal"):
                    continue
                r_ = sig["r"]
                neden = next((j["msg"].split("atlandı:", 1)[1].strip() for j in reversed(bot.journal)
                              if j.get("sym") == sig["sym"] and j["typ"] == "atla" and "atlandı:" in j["msg"]
                              and abs(j["t"] - (sig.get("created") or sig["t"])) < 600), "")
                tg.send(f"{'✅' if r_ > 0 else '❌'} <b>#{_h(sig['sym'])} sinyal sonucu: {ST_TR_[sig['st']]} {_p_(sig_yuzde(sig))}</b>"
                        + (f"\nBot bu işleme girmedi: {_h(neden[:140])}" if neden else "\nBot bu işleme girmedi."),
                        reply=key, quiet=True, konu="sinyal")
                tg.persist()
            # 2) fiyat alarmları
            hit = []
            for a in tg.alarms:
                VIEWED[a["sym"]] = time.time()
                p = _px(a["sym"])
                if p and ((a["yon"] == "üst" and p >= a["p"]) or (a["yon"] == "alt" and p <= a["p"])):
                    hit.append((a, p))
            for a, p in hit:
                tg.alarms.remove(a)
                tg.send(f"⏰ <b>#{_h(a['sym'])} alarm: {fp_(a['p'])} {'üstüne çıktı' if a['yon'] == 'üst' else 'altına indi'}</b>"
                        f"\nŞu an {fp_(p)}",
                        {"sym": a["sym"], "title": f"#{a['sym']}  alarm {fp_(a['p'])}", "sub": f"şu an {fp_(p)}",
                         "lines": {"giris": a["p"]}}, sym=a["sym"], chat=a.get("chat") if a.get("chat") != _chat_id() else None,
                        konu="uyari")
            if hit:
                tg.persist()
            # 3) canlı pozisyon tablosu (dakikada bir, seans açıkken)
            # 3) mesaj durumları (⏳ → 🟢 → ✅) ve kontrol paneli
            await tg_durum_guncelle()
            try:
                await tg_plan_guncelle()
            except Exception as e:
                log.debug("Plan mesajı güncellenemedi: %s", e)
            ses = cal.session(time.time())
            if PUSH_PREF.get("tg_tablo", 1) and ((tick % 3 == 0 and ses != "closed") or tick % 30 == 0 or not tg.table.get("panel")):
                await tg_panel()
        except Exception as e:
            log.warning("Telegram takip hatası: %s", e)


# ---- kanal kontrol paneli: başa sabitlenmiş tek mesaj + düğmeler (basınca aynı mesaj güncellenir)
PANEL_GORUNUM = {"poz": "💼 Pozisyonlar", "durum": "📊 Durum", "karne": "🏁 Karne", "sinyal": "🎯 Sinyaller",
                 "kosan": "🚀 Koşanlar"}


def _chat_id():
    try:
        return int(TG_CHAT)
    except (TypeError, ValueError):
        return TG_CHAT


def panel_klavye():
    dur = BOT_CFG.get("yeni_islem", 1)
    return {"inline_keyboard": [
        [{"text": "💼 Pozisyonlar", "callback_data": "p:poz"}, {"text": "📊 Durum", "callback_data": "p:durum"},
         {"text": "🏁 Karne", "callback_data": "p:karne"}],
        [{"text": "🎯 Bugünkü sinyaller", "callback_data": "p:sinyal"}, {"text": "🚀 Koşanlar", "callback_data": "p:kosan"}],
        [{"text": "⏸ Yeni işlemleri durdur" if dur else "▶️ Yeni işlemlere başla",
          "callback_data": "p:dur" if dur else "p:basla"},
         {"text": "🔄 Yenile", "callback_data": "p:yenile"}],
        ([{"text": "📱 Uygulama (Telegram içinde)", "url": f"https://t.me/{tg.username}?startapp=panel"}]
         if tg.username and MINI_APP else []) + [{"text": "🌐 Tarayıcıda aç", "url": SITE_URL}]]}


def panel_sinyaller():
    today = datetime.now(ET).date().isoformat()
    sg = [x for x in engine.signals if x.get("day") == today and x["conf"] >= BOT_CFG.get("min_conf", 55)][-12:][::-1]
    if not sg:
        return "Bugün henüz sinyal yok."
    rows = []
    for x in sg:
        st = x.get("st")
        res = (f"✅ {_p_(sig_yuzde(x), 1)}" if (x.get("r") or 0) > 0 else f"❌ {_p_(sig_yuzde(x), 1)}") if st in ST_TR_ and x.get("r") is not None \
            else ("🟢 açık" if st == "açık" else "⏳" if st == "bekliyor" else "⏸")
        rows.append(f"{'🟢' if x['dir'] > 0 else '🔴'} #{_h(x['sym'])} · {_h(sinyal.SETUP_AD.get(x['setup'], x['setup'])[:28])} "
                    f"· {x['conf']} · {res}")
    return "\n".join(rows)


def panel_kosanlar():
    rows = scanner.rows()[:12]
    if not rows:
        return "Şu an koşan hisse yok."
    out = []
    for r in rows:
        p = r.get("pct_now") if r.get("pct_now") is not None else r.get("pct")
        nk = r.get("news_kind")
        out.append(f"🚀 #{_h(r['sym'])} {p or 0:+.0f}%" + (" · 📰 olumlu" if nk == "iyi" else " · ⚠️ olumsuz" if nk == "kötü"
                                                         else " · 📰" if r.get("news") else ""))
    return "\n".join(out)


def panel_metni(view):
    now = datetime.now(TR).strftime("%H:%M")
    head = f"🎛 <b>ABD·BOT KONTROL PANELİ</b> · {now} TR · {SES_TR_.get(cal.session(time.time()), '')}\n"
    if view == "durum":
        body = tg_durum()
    elif view == "karne":
        body = tg_karne()[0]
    elif view == "sinyal":
        body = "🎯 <b>Bugünkü sinyaller</b>\n" + panel_sinyaller()
    elif view == "kosan":
        body = "🚀 <b>Koşan hisseler</b>\n" + panel_kosanlar()
    else:
        body = tg_pozisyon_tablosu(baslik=False)
    return head + "\n" + body + f"\n\n<i>Görünüm: {PANEL_GORUNUM.get(view, '')} · Pozisyonlar dakikada bir yenilenir</i>"


async def tg_panel(view=None, force=False):
    """Paneli güncelle; yoksa gönderip sabitle."""
    T = tg.table
    now = time.time()
    if view:
        T["view"], T["vt"] = view, now
    v = T.get("view") or "poz"
    if v != "poz" and now - T.get("vt", 0) > 300:          # 5 dk sonra pozisyonlara dön
        v = T["view"] = "poz"
    txt = panel_metni(v)
    key_txt = re.sub(r"· \d\d:\d\d TR", "", txt) + str(BOT_CFG.get("yeni_islem", 1))
    if T.get("id") and T.get("panel"):
        if T.get("txt") == key_txt and not force:
            return
        js = await tg.api("editMessageText", chat_id=TG_CHAT, message_id=T["id"], text=txt, parse_mode="HTML",
                          reply_markup=panel_klavye(), disable_web_page_preview=True)
        if js.get("ok") or "not modified" in str(js.get("description", "")):
            T["txt"] = key_txt
            return
        if "not found" not in str(js.get("description", "")) and "can't be edited" not in str(js.get("description", "")):
            return
    js = await tg.api("sendMessage", chat_id=TG_CHAT, text=txt, parse_mode="HTML", disable_notification=True,
                      reply_markup=panel_klavye(), disable_web_page_preview=True)
    mid = (js.get("result") or {}).get("message_id")
    if mid:
        if T.get("id"):
            await tg.api("unpinChatMessage", chat_id=TG_CHAT, message_id=T["id"])
        await tg.api("pinChatMessage", chat_id=TG_CHAT, message_id=mid, disable_notification=True)
        tg.table = {"id": mid, "panel": 1, "view": v, "vt": T.get("vt", now), "txt": key_txt}
        tg.persist()


async def _admin_mi(uid):
    uid = str(uid or "")
    if not uid:
        return False
    if TG_ADMIN and uid == TG_ADMIN:
        return True
    if time.time() - _TG_ADMINS["t"] > 600:
        try:
            js = await tg.api("getChatAdministrators", chat_id=TG_CHAT)
            _TG_ADMINS["ids"] = {str((m.get("user") or {}).get("id")) for m in js.get("result") or []}
            _TG_ADMINS["t"] = time.time()
        except Exception:
            pass
    return uid in _TG_ADMINS["ids"]


async def _tg_komut_guvenli(text, chat, thread):
    try:
        await tg_komut(text, chat, thread)
    except Exception as e:
        log.warning("Telegram komut hatası: %s", e)


async def _tg_dugme_guvenli(cq):
    try:
        await tg_dugme(cq)
    except Exception as e:
        log.warning("Telegram düğme hatası: %s", e)
        try:
            await tg.api("answerCallbackQuery", callback_query_id=cq.get("id"), text="Bir hata oldu, tekrar dene.")
        except Exception:
            pass


async def tg_dugme(cq):
    """Paneldeki düğmeye basıldı."""
    data = cq.get("data") or ""
    cid = cq.get("id")
    if data[:2] == "q:":
        p_ = next((q for q in list(PLAN.planlar.values()) + PLAN.gecmis[-80:] if q["id"] == data[2:]), None)
        if not p_:
            txt = "Plan artık kayıtlı değil."
        else:
            tur = " + ".join(planmod.TUR_AD.get(t, t) for t in p_["tur"])
            txt = (f"{p_['sym']} {fk(p_['giris'])}: {tur} (puan {p_['puan']}). Plan kurulurken fiyat seviyenin "
                   f"%{p_['uzak']} altındaydı. Onay: hacim ≥1,5× + mum üst %40'ta kapanış.")
        await tg.api("answerCallbackQuery", callback_query_id=cid, text=txt[:199], show_alert=True)
        return
    if data[:2] == "m:":
        if not await _admin_mi((cq.get("from") or {}).get("id")):
            await tg.api("answerCallbackQuery", callback_query_id=cid, text="Susturmayı sadece kanal yöneticileri yapabilir.",
                         show_alert=True)
            return
        TG_SUSTUR[data[2:]] = datetime.now(ET).date().isoformat()
        await tg.api("answerCallbackQuery", callback_query_id=cid, text=f"{data[2:]} bugün için susturuldu (plan ve sinyal mesajı gelmez).",
                     show_alert=True)
        return
    if data[:2] in ("n:", "b:"):
        sig_ = engine.by_id.get(data[2:])
        txt = "Sinyal artık kayıtlı değil." if not sig_ else (neden_metni(sig_) if data[0] == "n" else bot_girdi_metni(sig_))
        await tg.api("answerCallbackQuery", callback_query_id=cid, text=txt[:199], show_alert=True)
        return
    if not await _admin_mi((cq.get("from") or {}).get("id")):
        await tg.api("answerCallbackQuery", callback_query_id=cid, text="Bu paneli sadece kanal yöneticileri kullanabilir.",
                     show_alert=True)
        return
    act = data[2:] if data.startswith("p:") else ""
    msg = ""
    if act in ("dur", "basla"):
        BOT_CFG["yeni_islem"] = 0 if act == "dur" else 1
        _ayar_kaydet()
        msg = "Bot yeni işlem açmayı durdurdu (açık pozisyonlar yönetiliyor)" if act == "dur" else "Bot yeni işlemlere devam ediyor"
        await tg_panel(force=True)
    elif act in PANEL_GORUNUM:
        await tg_panel(view=act, force=True)
    else:
        await tg_panel(force=True)
        msg = "Yenilendi"
    await tg.api("answerCallbackQuery", callback_query_id=cid, text=msg[:190])


# ----------------------------------------------------------------- 💎 Süper Fırsat + Telegram kartları
def super_olumlu(sid):
    sig_ = engine.by_id.get(sid) or {}
    return sum(1 for v in ((sig_.get("den") or {}).get("mod") or {}).values() if v.get("k") == "olumlu")


def _closes(sym, n=78):
    try:
        data = tg._chart_data({"sym": sym})
        return [x[4] for x in data[0]][-n:] if data else []
    except Exception:
        return []


def super_kart_veri(sig):
    sym = sig["sym"]
    sm = summary(sym) or {}
    f = sig.get("f") or {}
    info = scanner.runners.get(sym) or {}
    alt = []
    if sig.get("runner") or sym in scanner.runners:
        alt.append("Koşan")
    if info.get("news"):
        alt.append("haberli")
    if f.get("volr"):
        alt.append(f"hacim {f['volr']}×")
    if not alt:
        alt.append(sinyal.SETUP_AD.get(sig["setup"], sig["setup"]))
    den = sig.get("den") or {}
    q = den.get("q")
    return {"sym": sym, "alt": " · ".join(alt), "p": sm.get("p") or sig["e"], "ch": sm.get("ch"),
            "closes": _closes(sym) or sm.get("sp") or [],
            "e": sig["e"], "s": sig["s"], "h": sig["h"], "olumlu": super_olumlu(sig["id"]),
            "sira": max(1, round(100 * (1 - q))) if q is not None else None,
            "etiket_sag": datetime.now(TR).strftime("%d.%m %H:%M") + " · paper"}


def super_tg(sig):
    """Süper Fırsat mesajı (resim altı yazısı, 1024 karakter sınırına sığar)."""
    sym = sig["sym"]
    den = sig.get("den") or {}
    sm = summary(sym) or {}
    f = sig.get("f") or {}
    ch = sm.get("ch")
    q = den.get("q")
    rr = abs(sig["h"] - sig["e"]) / abs(sig["e"] - sig["s"]) if sig["e"] != sig["s"] else 0
    mods = den.get("mod") or {}
    kisa = {"firsat": "Fırsat", "teknik": "Teknik", "haber": "Haber", "risk": "Risk", "piyasa": "Piyasa"}
    isaret = {"olumlu": "✅", "nötr": "▫️", "olumsuz": "❌", "küçült": "⚠️", "veto": "⛔"}
    n_ok = super_olumlu(sig["id"])
    satir = " ".join(f"{isaret.get((mods.get(k) or {}).get('k'), '▫️')}{a}" for k, a in kisa.items())
    out = [f"💎💎 <b>SÜPER FIRSAT · #{_h(sym)}</b> 💎💎"]
    hz = []
    if ch is not None:
        hz.append(f"{ch:+.1f}%")
    if f.get("volr"):
        hz.append(f"hacim <b>{_h(f['volr'])}×</b>")
    out.append(f"🚀 <b>{'Yükselişte' if (ch or 0) > 0 else 'Fırsat'}</b>" + (" · " + " · ".join(hz) if hz else "")
               + f" · {_h(sinyal.SETUP_AD.get(sig['setup'], sig['setup']))}")
    out.append(f"💵 Giriş <b>{fp_(sig['e'])}</b> · 🛑 Stop {fp_(sig['s'])} · 🎯 Hedef <b>{fp_(sig['h'])}</b>")
    out.append(f"⚖️ Risk/Ödül <b>1 : {rr:.1f}</b>" + (f" · 🧠 Model en iyi <b>%{max(1, round(100 * (1 - q)))}</b>" if q is not None else ""))
    out.append(f"🧭 <b>{n_ok}/5 modül olumlu</b>  {satir}")
    k = ((DEN.get("karne") or {}).get("kararlar") or {}).get("SUPER") or {}
    o = super_ozet()
    gec = []
    if k.get("n", 0) >= 10 and k.get("avg") is not None:
        gec.append(f"📊 <b>Geçmişte bu sınıf:</b> {k['n']} sinyalin <b>%{k['wr']}</b>'i kazandı, işlem başı ort. <b>{_p_(k['avg'] * rp_ozet()['test'])}</b>")
    if o["n"]:
        gec.append(f"💎 Canlı süper karnesi: {o['n']} sonuç · %{o['wr']} · işlem başı ort. {_p_(o.get('avg_p'))}")
    gec.append("<i>Garanti değil. Stop'a sadık kal, paper hesap.</i>")
    out.append("<blockquote>" + "\n".join(gec) + "</blockquote>")
    return "\n".join(out)


def super_dugmeler(sig):
    sym = sig["sym"]
    url = f"https://t.me/{tg.username}?startapp=s_{sym}" if tg.username and MINI_APP else f"{SITE_URL}/?s={sym}"
    return {"inline_keyboard": [[{"text": "📈 Grafik", "url": url},
                                 {"text": "🧭 Neden?", "callback_data": f"n:{sig['id']}"[:64]},
                                 {"text": "🤖 Bot girdi mi?", "callback_data": f"b:{sig['id']}"[:64]}]]}


def neden_metni(sig):
    den = sig.get("den") or {}
    kisa = {"firsat": "Fırsat", "teknik": "Teknik", "haber": "Haber", "risk": "Risk", "piyasa": "Piyasa"}
    isaret = {"olumlu": "✅", "nötr": "▫️", "olumsuz": "❌", "küçült": "⚠️", "veto": "⛔"}
    out = []
    for k, a in kisa.items():
        m = (den.get("mod") or {}).get(k)
        if m:
            out.append(f"{isaret.get(m['k'], '•')}{a}: {str(m['n'])[:30]}")
    return ("\n".join(out))[:195] or "Denetçi kaydı yok."


def bot_girdi_metni(sig):
    pos = next((p for p in bot.positions if p.get("sig") == sig["id"] and p["st"] != "iptal"), None)
    if pos:
        if pos["st"] == "kapandı" and pos.get("pnl") is not None:
            return f"Evet, kapandı: {pos['pnl']:+.2f} $ ({_p_(pos.get('pct'))})"
        if pos.get("entry"):
            ur = ""
            px = _px(sig["sym"])
            if px and pos.get("entry") and pos.get("stop") and pos["entry"] != pos["stop"]:
                ur = f", şu an {_p_(pos['dir'] * (px / pos['entry'] - 1) * 100)}"
            return f"Evet: {pos['qty']:g} adet @ {fp_(pos['entry'])}{ur}"
        return "Emir verildi, dolum bekleniyor."
    neden = next((j["msg"].split("atlandı:", 1)[1].strip() for j in reversed(bot.journal[-400:])
                  if j.get("sym") == sig["sym"] and j["typ"] == "atla" and "atlandı:" in j["msg"]
                  and abs(j["t"] - (sig.get("created") or sig["t"])) < 600), "")
    return ("Hayır: " + neden)[:195] if neden else "Hayır, bot bu sinyale girmedi (giriş bekleniyor ya da sınırlar dolu)."


def canli_cubuk(sig):
    """Açık sinyalde: şimdiki fiyat, R ve stop→hedef arası 🟩⬜ çubuğu."""
    px = _px(sig["sym"])
    e, s_, h, d = sig.get("fill") or sig["e"], sig["s"], sig["h"], sig["dir"]
    if not px or e == s_ or h == s_:
        return ""
    ur = d * (px - e) / abs(e - s_)
    oran = max(0.0, min(1.0, (px - s_) / (h - s_)))
    n = round(oran * 10)
    bar = "🟩" * n + "⬜" * (10 - n)
    ek = ""
    pos = next((p for p in bot.positions if p.get("sig") == sig["id"] and p["st"] in botmod.OPEN_ST), None)
    if pos and pos.get("be"):
        ek = "\n🔒 Stop giriş fiyatına çekildi"
    return f"📍 Şimdi {fp_(px)} · <b>{_p_(d * (px / e - 1) * 100)}</b>\n🛑 {bar} 🎯{ek}"


def kazanc_serisi():
    cl = sorted([p for p in bot.positions if p["st"] == "kapandı" and p.get("pnl") is not None],
                key=lambda p: p.get("xt") or 0)
    n = 0
    for p in reversed(cl):
        if p["pnl"] > 0:
            n += 1
        else:
            break
    return n


SEVIYE_AD = ["Çaylak", "Gözlemci", "Piyasa Avcısı", "Disiplinli Trader", "Strateji Ustası", "Risk Ustası", "Efsane"]
SEVIYE_ESIK = [0, 300, 800, 1600, 3000, 5000, 8000]


def basari_hesap():
    """Uygulamadaki Başarılar sayfasının aynısı (seviye, XP, rozetler)."""
    b = bot.summary()
    T = b.get("total") or {}
    K = b.get("karne") or {}
    days = K.get("days") or []
    cap = K.get("cap0") or (b.get("capital") or {}).get("total") or 250
    closed = [p for p in bot.positions if p["st"] == "kapandı" and p.get("r") is not None]
    seri = en = 0
    for x in days:
        if x.get("pnl", 0) > 0:
            seri += 1
            en = max(en, seri)
        else:
            seri = 0
    hafta = sum(x.get("pnl", 0) for x in days[-5:]) / cap * 100
    kr = ((DEN.get("karne") or {}).get("kararlar") or {})
    d_ok = (kr.get("AL") or {}).get("n", 0) >= 30 and (kr.get("PAS") or {}).get("avg") is not None and \
        ((kr.get("AL") or {}).get("avg") or -9) > kr["PAS"]["avg"]
    pf = (denetci.performans(bot.positions) or {}).get("kar_faktoru")
    disip = sum(1 for x in days if x.get("pnl", 0) > -BOT_CFG.get("daily_loss", 50))
    n, w = T.get("n", 0), T.get("w", 0)
    R = [("İlk İşlem", n >= 1), ("İlk +2R İşlem", any(p["r"] >= 2 for p in closed)), ("Günlük Kâr", en >= 3),
         ("En İyi Sinyal", any(x.get("conf", 0) >= 90 and (x.get("r") or 0) > 0 for x in engine.signals)),
         ("Haftalık Performans", hafta >= 10), ("10 Kazanç", w >= 10), ("50 İşlem", n >= 50), ("Disiplin", disip >= 10),
         ("Denetçi Doğrulandı", d_ok), ("Kârlı Sistem", bool(pf and n >= 20 and pf >= 1.3)),
         ("Elmas Avcısı", any(x.get("super") and x.get("st") == "hedef" for x in engine.signals))]
    ok = [a for a, v in R if v]
    xp = n * 10 + w * 25 + disip * 15 + len(ok) * 100 + max(0, round(T.get("pnl") or 0)) * 2
    lv = 0
    while lv < len(SEVIYE_ESIK) - 1 and xp >= SEVIYE_ESIK[lv + 1]:
        lv += 1
    return {"xp": xp, "seviye": lv + 1, "ad": SEVIYE_AD[lv], "rozet": ok, "toplam": len(R)}


AYLAR = ["Oca", "Şub", "Mar", "Nis", "May", "Haz", "Tem", "Ağu", "Eyl", "Eki", "Kas", "Ara"]


def gunsonu_kart_veri():
    tc = sorted(bot.today_closed(), key=lambda p: p.get("xt") or 0)
    cap = bot.capital()[0]
    pnl = sum(p["pnl"] for p in tc)
    eq, v = [cap - pnl], cap - pnl
    for p in tc:
        v += p["pnl"]
        eq.append(round(v, 2))
    bugun = datetime.now(ET).date()
    sup = [x for x in engine.signals if x.get("super") and datetime.fromtimestamp(x["t"], ET).date() == bugun]
    sup_ok = sum(1 for x in sup if (x.get("r") or 0) > 0)
    B = basari_hesap()
    now = datetime.now(TR)
    return {"tarih": f"{now.day} {AYLAR[now.month - 1]}", "pnl": pnl, "deger": cap, "eq": eq if len(eq) > 2 else [],
            "n": len(tc), "w": sum(1 for p in tc if p["pnl"] > 0), "super": f"{sup_ok}/{len(sup)}",
            "seviye": B["seviye"], "seviye_ad": B["ad"]}, B


def yeni_rozetler(B):
    eski = set(backup.data.get("rozet") or [])
    yeni = [a for a in B["rozet"] if a not in eski]
    if yeni or len(eski) != len(B["rozet"]):
        backup.data["rozet"] = list(dict.fromkeys(list(eski) + B["rozet"]))
        backup.dirty = True
    return yeni if eski or len(yeni) <= 2 else []        # ilk kurulumda eski rozetleri tek tek ilan etme


def gunsonu_tg():
    veri, B = gunsonu_kart_veri()
    yeni = yeni_rozetler(B)
    html = (f"🌙 <b>Gün sonu · {veri['tarih']}</b>\n"
            f"{'🟢' if veri['pnl'] >= 0 else '🔴'} Bugün <b>{veri['pnl']:+.2f} $</b> · {veri['n']} işlem, {veri['w']} kazanç\n"
            f"💼 Portföy <b>{veri['deger']:.2f} $</b> · 💎 Süper {veri['super']}\n"
            f"🏅 Seviye {B['seviye']} · <b>{_h(B['ad'])}</b> · {B['xp']} XP · {len(B['rozet'])}/{B['toplam']} rozet")
    if yeni:
        html += "\n🏆 <b>Yeni rozet:</b> " + ", ".join(_h(x) for x in yeni)
    ch = {"fn": lambda v=veri: kart.gunsonu_kart(v)} if kart and PUSH_PREF.get("tg_kart", 1) else None
    return html, ch


def sabah_tg():
    """🌅 Sabah brifingi: seans saati, izlenecekler, önemli veri, bilanço, piyasa havası."""
    pl = cal.plan() or {}
    out = [f"🌅 <b>Günaydın · Seans {_h(pl.get('open') or et_tr(9, 30))}'da</b>"]
    izle = [x["s"] for x in (MARKET.get("gain") or [])[:3]] + [r for r, i in scanner.runners.items() if i.get("news")][:3]
    izle = list(dict.fromkeys(izle))[:5]
    if izle:
        out.append("📌 Bugün izlenecek: <b>" + " ".join("#" + _h(x) for x in izle) + "</b>")
    g = [f"{x['s']} {x['ch']:+.0f}%" for x in (MARKET.get("gain") or [])[:4]]
    if g:
        out.append("🚀 Öncesi seans: " + _h(", ".join(g)))
    ev = eko_bugun()
    if ev:
        out.append("📅 " + _h(", ".join(f"{datetime.fromtimestamp(e['t'], TR).strftime('%H:%M')} {e['ad']}" for e in ev[:3]))
                   + " · ⚠️ oynaklık")
    bil = [x["s"] for x in bilanco_hafta() if x["bugun"]]
    if bil:
        out.append("💼 Bilanço: " + _h(", ".join(bil[:8])))
    et = HAVA.get("etiket")
    if et and et != "bilinmiyor":
        ik = "🟢" if "olumlu" in et or "iyi" in et else "🔴" if "riskli" in et or "kötü" in et else "🟡"
        out.append(f"🧭 Piyasa havası: {ik} <b>{_h(et)}</b>")
    if BOT_CFG.get("secici", 1):
        t1, t2 = pencere_tr()
        out.append(f"🎯 Sinyal saatleri: <b>{t1}–{t2}</b> · sadece koşan hisseler (verinin kazandırdığı dilim)")
    o = super_ozet()
    if o["n"]:
        out.append(f"💎 Süper fırsat karnesi: {o['n']} sonuç · %{o['wr']} · işlem başı ort. {_p_(o.get('avg_p'))}")
    return "\n".join(out)


def super_komut():
    o = super_ozet()
    bugun = datetime.now(ET).date()
    L = [x for x in o["son"] if datetime.fromtimestamp(x["t"], ET).date() == bugun]
    st_ad = {"hedef": "🎯", "stop": "🛑", "süre": "⌛", "açık": "🟢", "bekliyor": "⏳", "dolmadı": "⏸"}
    out = ["💎 <b>Bugünün süper fırsatları</b>"]
    if L:
        for i, x in enumerate(L, 1):
            out.append(f"{i}. #{_h(x['sym'])} {st_ad.get(x['st'], '•')} "
                       + (_p_(sig_yuzde(x)) if x.get("r") is not None else f"giriş {fp_(x['e'])} · hedef {fp_(x['h'])}"))
    else:
        out.append("Bugün henüz yok. Günde en fazla " + str(o["gunluk"]) + " tane gelir; çok sıkı bir süzgeç.")
    k = o["sinif"] or {}
    if o["n"]:
        out.append(f"<i>Canlı: {o['n']} sonuç · %{o['wr']} kazandı · işlem başı ort. {_p_(o.get('avg_p'))}</i>")
    if k.get("n"):
        out.append(f"<i>Geçmiş test (aynı sınıf): {k['n']} sinyal · %{k['wr']} · işlem başı ort. {_p_((k['avg'] or 0) * rp_ozet()['test'])}</i>")
    out.append(f"<i>Eşik: model en iyi %{round(100 * (1 - o['esik']))} · 5 modülden Fırsat, Teknik, Piyasa olumlu</i>")
    return "\n".join(out)


def hisse_kart_veri(sym):
    sm = summary(sym) or {}
    if not sm.get("p"):
        return None
    lv = levels(sym) or {}
    sv = []
    if lv.get("res"):
        sv.append(("Direnç", (lv["res"] or {}).get("p") if isinstance(lv["res"], dict) else lv["res"], (255, 122, 138)))
    if lv.get("sup"):
        sv.append(("Destek", (lv["sup"] or {}).get("p") if isinstance(lv["sup"], dict) else lv["sup"], (30, 227, 160)))
    sv = [x for x in sv if isinstance(x[1], (int, float))]
    sat = [("Gün yüksek", fp_(sm.get("dh"))), ("Gün düşük", fp_(sm.get("dl"))), ("Önceki kapanış", fp_(sm.get("pc"))),
           ("Seans", {"pre": "Öncesi", "regular": "Açık", "post": "Sonrası"}.get(cal.session(time.time()), "Kapalı"))]
    return {"sym": sym, "ad": ADLAR_TR.get(sym, ""), "p": sm["p"], "ch": sm.get("ch"), "closes": _closes(sym, 96) or sm.get("sp") or [],
            "seviyeler": sv, "satirlar": sat[:4]}


ADLAR_TR = {"SPY": "S&P 500 ETF", "QQQ": "Nasdaq 100 ETF", "NVDA": "NVIDIA", "TSLA": "Tesla", "AAPL": "Apple",
            "MSFT": "Microsoft", "AMZN": "Amazon", "META": "Meta Platforms", "GOOGL": "Alphabet", "AMD": "AMD",
            "PLTR": "Palantir", "SOUN": "SoundHound AI", "COIN": "Coinbase", "MSTR": "MicroStrategy", "SMCI": "Super Micro"}


# ----------------------------------------------------------------- 🧠 yapay zekâ: araştırır, karar verir, öğrenmeye katılır
_YZ_SAAT = []
_YZK = {"t": 0, "d": None}
_GOREV = set()


def _gorev(coro):
    """Arka plan görevi (referansı tutulur, bitince bırakılır)."""
    try:
        t = asyncio.get_running_loop().create_task(coro)
    except RuntimeError:
        coro.close()
        return None
    _GOREV.add(t)
    t.add_done_callback(_GOREV.discard)
    return t


def yz_karne():
    if _YZK["d"] is None or time.time() - _YZK["t"] > 300:
        _YZK.update(t=time.time(), d=YZM.karne(list(engine.signals)))
    return _YZK["d"]


def yz_yetki():
    """Yapay zekâ botun kararını etkiliyor mu? (0 kapalı · 1 karnesi kanıtlanınca · 2 her zaman)"""
    m = BOT_CFG.get("yz_yetki", 1)
    if not m or not YZM.hazir:
        return False
    return m == 2 or bool(yz_karne().get("kanit"))


def yz_uygun(sig):
    if sig.get("dis") or "yz" in sig or sig["id"] in YZM.bekleyen or not YZM.hazir or not BOT_CFG.get("yz_yetki", 1):
        return False
    if YZM.kalan() < 40:                       # analiz / soru için pay bırak
        return False
    if not sig.get("super"):
        try:
            if secici_neden(sig):              # bot zaten girmeyecek (saat dışı, büyük hisse, kapalı kurgu): kota harcama
                return False
        except Exception:
            pass
    den = (sig.get("den") or {}).get("karar")
    return bool(sig.get("super") or sig.get("setup") == "kirilim" or den in ("AL", "BEKLE"))


def yz_baglam(sig):
    sm = summary(sig["sym"]) or {}
    f = sig.get("f") or {}
    sat = [f"Şimdi {sm.get('p')} $ ({(sm.get('ch') or 0):+.1f}% önceki kapanışa göre) · TR saati {datetime.now(TR):%H:%M}",
           "Koşullar: " + ", ".join(f"{k}={v}" for k, v in f.items() if k in ("volr", "vwap", "trend", "tod", "mtf", "ema50",
                                                                                "obv", "fiyat", "formasyon", "haber", "sec", "yapi"))]
    try:
        p, q = learner.predict(sig["setup"], sig.get("ses"), f) if learner.ready() else (None, None)
        if q is not None:
            sat.append(f"Botun öğrenme modeli: beklenen {p:+.2f}R, sırası {round(100 * q)}/100")
        n, avg = learner.group(sig["setup"], sig.get("ses"))
        if n:
            sat.append(f"Bu kurgunun geçmişi: {n} sonuç, ortalama {avg:+.2f}R" if isinstance(avg, (int, float)) else f"Bu kurgunun geçmişi: {n} sonuç")
    except Exception:
        pass
    den = sig.get("den") or {}
    if den.get("mod"):
        sat.append("5 modül: " + "; ".join(f"{denetci.MOD_AD.get(k, k)} {v['k']} ({v['n']})" for k, v in den["mod"].items()))
    sat.append(f"Piyasa havası: {HAVA.get('etiket')} · SPY {((summary('SPY') or {}).get('ch') or 0):+.2f}%")
    n = ((scanner.runners.get(sig["sym"]) or {}).get("news") or {}).get("headline")
    if n:
        sat.append(f"Son haber başlığı: {n[:160]}")
    return "\n".join(sat)


def yz_kapi(sig):
    """bot.consider içinden: None → kurallarla devam · 'bekle' → yapay zekâ çalışıyor · 'PAS …' → girme."""
    if not yz_yetki() or sig.get("dis"):
        return None
    y = sig.get("yz")
    if y:
        return ("PAS " + f"olasılık %{y.get('p')} < eşik %{y.get('esik')}: {y.get('neden', '')}") if y.get("karar") == "PAS" else None
    if sig["id"] in YZM.bekleyen:
        return "bekle"
    YZM.bekleyen.add(sig["id"])
    if not _gorev(_yz_calis(sig, tekrar=True)):
        YZM.bekleyen.discard(sig["id"])
        return None
    return "bekle"


bot.yz_kapi = yz_kapi


def yz_planla(sig):
    """Yetki yokken de: uygun sinyalleri gölgede değerlendir (karne birikir). Saatte en fazla 15."""
    if not yz_uygun(sig):
        return
    now = time.time()
    _YZ_SAAT[:] = [t for t in _YZ_SAAT if now - t < 3600]
    if len(_YZ_SAAT) >= 8 and not sig.get("super"):
        return
    _YZ_SAAT.append(now)
    YZM.bekleyen.add(sig["id"])
    if not _gorev(_yz_calis(sig, tekrar=False)):
        YZM.bekleyen.discard(sig["id"])


async def _yz_calis(sig, tekrar):
    y = None
    try:
        sm = summary(sig["sym"]) or {}
        if sig["sym"] not in SYMBOLS or sig.get("super"):     # internet araştırması: koşan küçük hisselerde (kota tasarrufu)
            try:
                await asyncio.wait_for(YZM.arastir(sig["sym"], ADLAR_TR.get(sig["sym"], ""), sm.get("p"), sm.get("ch")), 30)
            except asyncio.TimeoutError:
                pass
        y = await asyncio.wait_for(YZM.karar(sig, yz_baglam(sig)), 45)
    except asyncio.TimeoutError:
        YZM.son_hata = "45 sn içinde cevap gelmedi (zaman aşımı)"
        YZM._say("zaman aşımı")
    except Exception as e:
        log.debug("Yapay zekâ kararı alınamadı %s: %s", sig.get("sym"), e)
    finally:
        YZM.bekleyen.discard(sig["id"])
    if not y:
        y = {"karar": "YOK", "neden": f"yapay zekâ cevap vermedi ({(YZM.son_hata or 'kota / hata')[:90]}): kurallarla devam",
             "t": int(time.time())}
    sig["yz"] = y
    f = sig.setdefault("f", {})
    if y.get("ara"):
        f["yz_ara"] = y["ara"]
    if y["karar"] in ("AL", "PAS"):
        f["yz"] = ("AL güçlü" if y["p"] >= y["esik"] + 15 else "AL") if y["karar"] == "AL" else "PAS"
    try:
        engine.dirty_days.add(sig["day"])
        engine.ver += 1
    except Exception:
        pass
    # Telegram'daki sinyal mesajına yapay zekâ satırı
    m = tg.meta.get(f"s:{sig['id']}")
    if m and y["karar"] in ("AL", "PAS") and "🧠" not in m["base"]:
        m["base"] += (f"\n🧠 <b>Yapay zekâ: {'AL' if y['karar'] == 'AL' else 'PAS GEÇ'}</b> · olasılık %{y['p']} (eşik %{y['esik']})"
                      f"\n<i>{_h(y.get('neden', ''))}</i>")
        m["durum"] = None
    if tekrar:
        now = time.time()
        px = _px(sig["sym"])
        risk = abs(sig["e"] - sig["s"]) or sig["e"] * 0.01
        if px and sig["dir"] * (px - sig["e"]) > 0.5 * risk:
            bot.note("atla", f"{'AL' if sig['dir'] > 0 else 'SAT'} {sig['setup']} güven {sig['conf']} — atlandı: yapay zekâ "
                             f"cevap verene kadar fiyat girişten 0,5R uzaklaştı, kovalanmıyor", sig["sym"])
            return
        sig["_yz_tekrar"] = 1
        if SANAL_BOT:
            bot.consider(sig, now, onayli=True)


def yz_bot_ozeti():
    b = bot.summary()
    td, tot = b.get("today") or {}, b.get("total") or {}
    sat = [f"Bugün: {td.get('n', 0)} işlem, {td.get('pnl', 0):+.2f} $ · toplam {tot.get('n', 0)} işlem, {tot.get('pnl', 0):+.2f} $",
           f"Açık pozisyonlar: " + (", ".join(f"{p['sym']} {p.get('ur') or 0:+.2f}R" for p in b.get("open") or []) or "yok")]
    son = [x for x in list(engine.signals)[-8:]]
    if son:
        sat.append("Son sinyaller: " + "; ".join(f"{x['sym']} {x['setup']} {x['st']}" + (f" {x['r']:+.2f}R" if x.get("r") is not None else "")
                                                  for x in son))
    k = yz_karne()
    sat.append(f"Yapay zekâ karnesi: {k['n']} sonuç, AL ort {k['al']['avg']}, PAS ort {k['pas']['avg']}")
    sat.append(f"Piyasa havası: {HAVA.get('etiket')}")
    return "\n".join(sat)


def yz_hisse_metni(sym):
    sm = summary(sym) or {}
    lv = levels(sym) or {}
    sup = (lv.get("sup") or {}).get("p") if isinstance(lv.get("sup"), dict) else lv.get("sup")
    res = (lv.get("res") or {}).get("p") if isinstance(lv.get("res"), dict) else lv.get("res")
    sg = [x for x in engine.signals if x["sym"] == sym][-3:]
    return (f"Fiyat {sm.get('p')} $, değişim {(sm.get('ch') or 0):+.2f}%, gün yüksek {sm.get('dh')}, gün düşük {sm.get('dl')}, "
            f"önceki kapanış {sm.get('pc')}; destek {sup}, direnç {res}. "
            + ("Botun son sinyalleri: " + "; ".join(f"{x['setup']} giriş {x['e']} stop {x['s']} hedef {x['h']} ({x['st']})" for x in sg)
               if sg else "Botun bu hissede yakın sinyali yok."))


async def yz_gun_sonu():
    if not YZM.hazir or YZM.kalan() < 5:
        return None
    t_, s_ = gun_sonu_raporu()
    gun = datetime.now(ET).date().isoformat()
    sg = [x for x in engine.signals if x.get("day") == gun and x.get("r") is not None]
    by = {}
    for x in sg:
        by.setdefault(x["setup"], []).append(x["r"])
    sat = [t_, s_] + [f"{k}: {len(v)} sinyal, ort {sum(v) / len(v):+.2f}R" for k, v in sorted(by.items(), key=lambda kv: -len(kv[1]))[:8]]
    yy = [x for x in sg if (x.get("yz") or {}).get("karar") in ("AL", "PAS")]
    if yy:
        sat.append("Yapay zekâ bugün: " + ", ".join(f"{x['sym']} {x['yz']['karar']} → {x['r']:+.2f}R" for x in yy[:12]))
    return await YZM.gun_dersi("\n".join(sat))


# ----------------------------------------------------------------- 📐 kırılım planı: izleme listesi + Telegram
PLAN_DURUM = {}                # "k:<id>" -> güncel durum satırı
_PLAN_TG = {"gun": None, "n": 0}
PLAN_TG_GUNLUK = int(os.getenv("PLAN_TG_GUNLUK", "12"))
KANAL_MOD = os.getenv("KANAL_MOD", "onay")   # onay: kanala sadece onaylanan kırılımlar · plan: eskisi gibi önce plan mesajı
PLAN_MIN_K1 = float(os.getenv("PLAN_MIN_K1", "3"))        # K1 girişin en az % bu kadar üstünde değilse kanala gitmez
PLAN_TG_UZAK = float(os.getenv("PLAN_TG_UZAK", "3"))      # giriş fiyatın % bu kadardan uzaksa yaklaşınca gönderilir
PLAN_TG_HISSE = 2            # aynı hisse için günde en fazla 2 farklı seviye (yeniden başlamada da korunur)
PLAN_TG_ARA = 30 * 60        # aynı hisseye iki plan mesajı arasında en az 30 dk


def izle_guncelle():
    """Kırılım planı için izlenecek en fazla 12 hisse: kanalın seviye verdiği, koşup sönen, yükselmeye başlayan."""
    now = time.time()
    adaylar = []
    if BOT_CFG.get("liste_oncelik", 1):
        for s_ in PLAN.liste:
            adaylar.append((120, s_, "günün listesi"))
    for s_ in PLAN.kanal:
        adaylar.append((100, s_, "kanal"))
    for al_ in KK["alarm"]:
        adaylar.append((110, al_["sym"], "alarm"))
    for s_, v in scanner.sonen.items():
        if now - v["t"] < 6 * 3600:
            adaylar.append((50 + min(40, (v.get("peak") or 0) / 5), s_, "sönen"))
    for s_, v in scanner.aday.items():
        if now - v["t"] < 900:
            adaylar.append((v["pct"] * 3 + (5 if (v.get("vol") or 0) > 200_000 else 0), s_, "yükselmeye başladı"))
    secilen = {}
    for puan, s_, k_ in sorted(adaylar, reverse=True):
        if s_ in SYMBOLS or s_ in scanner.runners or s_ in secilen:
            continue
        secilen[s_] = {"t": now, "kaynak": k_}
        if len(secilen) >= 12:
            break
    # aktif planı olanı listeden düşürme
    for s_ in list(IZLE):
        if s_ not in secilen and s_ in PLAN.planlar:
            secilen[s_] = IZLE[s_]
    IZLE.clear()
    IZLE.update(secilen)
    for s_ in IZLE:
        VIEWED[s_] = now
        ensure_sym(s_)
    engine.sadece_plan = _Hepsi() if SADECE_PLAN else {s_ for s_ in IZLE if s_ not in scanner.runners and s_ not in SYMBOLS}


# ----------------------------------------------------------------- Telegram v4: seviye merdiveni şablonları
def tg_kisalt(html, n=1024):
    """Resim yazısı sınırı: önce katlanır ayrıntıyı, sonra son satırları atar (HTML etiketi bölünmez)."""
    if len(html) <= n:
        return html
    h2 = re.sub(r"<blockquote expandable>.*?</blockquote>\n?", "", html, flags=re.S)
    if len(h2) <= n:
        return h2
    sat = h2.split("\n")
    while sat and len("\n".join(sat)) > n - 2:
        sat.pop(-2 if len(sat) > 1 else -1)
    return "\n".join(sat)


def v4_veri(ch):
    """Grafik sözlüğünden v4 (seviye merdivenli) grafik verisi. Çizgisi olmayan grafikler eski çizimle kalır."""
    if not gorsel or not PUSH_PREF.get("tg_v4", 1):
        return None
    if ch.get("v4"):
        v = dict(ch["v4"])
    else:
        L = ch.get("lines") or {}
        if not (L.get("giris") and (L.get("stop") or L.get("hedef"))):
            return None
        k = ch.get("kart") or {}
        et = k.get("etiket")
        v = {"giris": L.get("giris"), "stop": L.get("stop"), "hedefler": ch.get("hedefler") or [L.get("hedef")],
             "durum": "giris" if et == "BOT" else ("al" if k.get("yon", 1) > 0 else "sat"),
             "baslik": (k.get("ad") or ch.get("sub") or "")[:60], "alt": (k.get("alt") or "")[:44],
             "neden": ch.get("neden"), "haber": ch.get("haber"), "t_sig": ch.get("sig_t"), "yon": k.get("yon", 1)}
    sym = ch.get("sym")
    s_ = summary(sym) or {}
    v.setdefault("sym", sym)
    v["last"] = v.get("last") or s_.get("p")
    if v.get("ch") is None:
        v["ch"] = s_.get("ch")
    return v


def _yuzde(a, b):
    return (a / b - 1) * 100 if a and b else None


def tg_seviyeler(giris, stop, hedefler, px=None, d=1):
    """🔵 Giriş / 🔴 Stop / 🟢 Hedef satırları (kopyalanabilir fiyatlar)."""
    hed = [h for h in (hedefler or []) if h]
    out = [f"🔵 Giriş  <code>{fk(giris)}</code>" + (f"  <i>{fy(_yuzde(giris, px))}</i>" if px else "")]
    if stop:
        out.append(f"🔴 Stop   <code>{fk(stop)}</code>  <i>{fy(_yuzde(stop, giris))}</i>")
    if hed:
        out.append("🟢 Hedef  " + " · ".join(f"<code>{fk(h)}</code>" for h in hed[:3]))
    if stop and hed and giris != stop:
        rr = abs(hed[min(1, len(hed) - 1)] - giris) / abs(giris - stop)
        out.append(f"⚖️ Risk/ödül <b>1:{rr:.1f}</b>".replace(".", ","))
    return "\n".join(out)


def gun_hacim(sym):
    """Bugünkü toplam işlem adedi (öncesi seans dahil, 1 dk mumlardan)."""
    t0 = datetime.now(ET).replace(hour=4, minute=0, second=0, microsecond=0).timestamp()
    return sum((r[4] or 0) for t, r in (store.bars.get(sym) or {}).items() if t >= t0)


def float_donus(sym):
    fl = (KK["float"].get(sym) or [None, None])[1]
    if not fl:
        return None
    v = gun_hacim(sym)
    return round(v / fl, 2) if v else None


def float_satir(sym):
    """🔹 Float 4,2M · 🔥 küçük · bugün 1,3× döndü"""
    s = float_metin(sym)
    d = float_donus(sym)
    if not s:
        return ""
    if d is not None and d >= 0.3:
        s += f" · bugün {str(d).replace('.', ',')}× döndü" + (" 🔥" if d >= 1 else "")
    return s


def sec_satir(sym):
    s = ((scanner.runners.get(sym) or {}).get("sec")) or {}
    k = s.get("kind")
    if k == "seyreltme":
        return f"⚠️ <b>Hisse satışı (offering) riski:</b> {_h(s.get('form', ''))} {_h(s.get('date', ''))}"
    if k == "dikkat":
        return f"⚠️ Raf kaydı ({_h(s.get('form', ''))}): şirket her an hisse satabilir"
    if k == "temiz":
        return "✅ SEC: son 30 günde hisse satışı bildirimi yok"
    return ""


def piyasa_satir():
    px, vw = spy_vwap_durum()
    if not px or not vw:
        return ""
    f_ = (px / vw - 1) * 100
    return (f"☀️ Piyasa güçlü: SPY VWAP üstünde ({fy(f_)})" if f_ >= 0.1 else
            f"🌧 Piyasa zayıf: SPY VWAP altında ({fy(f_)}) · kırılımlar daha sık bozulur" if f_ <= -0.1 else
            "⛅ Piyasa yatay: SPY VWAP civarında")


def _poc_satir(p):
    try:
        hp = hacim_profili(p["sym"])
    except Exception:
        hp = None
    if not hp:
        return ""
    alt = hp["poc"] < p["giris"]
    return f"🟣 Yoğun hacim (POC) <code>{fk(hp['poc'])}</code> · " + ("seviyenin altında, destek ✅" if alt else "seviyenin üstünde, direnç ⚠️") + "\n"


def _plan_html(p):
    """Kısa plan mesajı: herkesin 3 saniyede anlayacağı 2 satır (detay grafikte)."""
    h = [x for x in (p.get("hedefler") or []) if x][:3]
    ih = (p.get("ih") or {}).get("p")
    return (f"⏳ <b>#{_h(p['sym'])}</b> <b>{fk(p['giris'])}</b> üstü kırarsa al\n"
            f"🔴 Stop <b>{fk(p['stop'])}</b>   🟢 Hedef {' · '.join(fk(x) for x in h)}"
            + (f"\n🧠 Tutma ihtimali %{ih}" if ih is not None else "")
            + ("\n🔔 Açılış hamlesi · ilk 30 dk geçerli" if p.get("acilis") else "\n☀️ Günün listesinde" if p.get("liste") else ""))


OGLE_ISTISNA = int(os.getenv("OGLE_ISTISNA", "15"))   # öğle sınırına takılmayan katalizör puanı (alarm almışsa)
OGLE_MAX = int(os.getenv("OGLE_MAX", "2"))      # ABD 11:00–14:00 (öğle) en fazla bu kadar KIRDI; günlük sınır sabaha kalsın


PLAN_MAX_FIYAT = float(os.getenv("PLAN_MAX_FIYAT", "20"))   # bu fiyatın üstü ve ana listedeki büyük hisseler kanala KIRDI olarak gitmez


def buyuk_kapi(sym, px):
    """Büyük / pahalı hisse: veri 20$ üstü kırılımlarda +%5 oranını %20 gösteriyor; uygulamada ölçülür, kanala gitmez."""
    if sym in SYMBOLS or sym in planmod.HARIC:
        return "büyük hisse (ana liste / fon)"
    if PLAN_MAX_FIYAT > 0 and px and px > PLAN_MAX_FIYAT:
        return f"fiyat {fk(px)} > {fk(PLAN_MAX_FIYAT)} (büyük hisse)"
    return ""


PLAN_TG_POST = int(os.getenv("PLAN_TG_POST", "3"))   # seans sonrasına ayrı KIRDI hakkı (gündüz sınırından bağımsız)


def post_say():
    """Bugün seans sonrasında (16:00 ET sonrası) kanala giden kırılımlar."""
    gun = _gun_et()
    t16 = datetime.now(ET).replace(hour=16, minute=0, second=0, microsecond=0).timestamp()
    return sum(1 for r in KK["kayit"] if r["gun"] == gun and _gorunur(r) and (r.get("kt") or 0) >= t16)


GEC_UYARI = float(os.getenv("GEC_UYARI", "100"))   # hisse bugün bu kadar % yükselmişse KIRDI'ya uyarı
GEC_MAX = float(os.getenv("GEC_MAX", "200"))       # bu kadar yükselmişse KIRDI kanala gitmez (hareketin çoğu geride)


def gun_pct(sym):
    """Bugünkü hareket: bugün 04:00 ET'den sonraki ilk mumun açılışına göre (dünkü haber boşluğu sayılmaz)."""
    try:
        t0 = datetime.now(ET).replace(hour=4, minute=0, second=0, microsecond=0).timestamp()
        b = store.bars.get(sym) or {}
        ilk = min((t for t in b if t >= t0), default=None)
        px = fiyat(sym)
        if ilk is not None and px and b[ilk][0]:
            return round((px / b[ilk][0] - 1) * 100, 1)
    except Exception:
        pass
    r_ = scanner.runners.get(sym) or {}
    return r_.get("pct_now") if r_.get("pct_now") is not None else r_.get("pct")


def gec_kapi(sym):
    g = gun_pct(sym)
    return f"geç kırılım: hisse bugün {fy(g)} (hareketin çoğu geride)" if g is not None and GEC_MAX > 0 and g >= GEC_MAX else ""


TAKIBIM_SEANS = int(os.getenv("TAKIBIM_SEANS", "2"))   # 📌 TAKİBİMDE: seans başına en fazla mesaj (0 = kapalı)
TAKIBIM_UZAK = float(os.getenv("TAKIBIM_UZAK", "5"))  # seviyeye en fazla % uzaklık


def _tkp():
    T = KK["gon"].setdefault("tkp", {})
    if T.get("gun") != _gun_et():
        T.clear()
        T.update(gun=_gun_et(), h={}, ns={})
    return T


def takip_key(sym):
    h = (_tkp().get("h") or {}).get(sym)
    return h["key"] if h else None


_YEDEK_UYARI = {"t": 0}


def yedek_alarm():
    """Yedek 2 saattir alınamıyorsa sahibine Telegram'dan haber (6 saatte bir): bot yeniden başlarsa veri kaybolmasın."""
    if not backup.enabled or not tg.ok or not sahip_chat():
        return
    if backup.last_ok and time.time() - backup.last_ok > 7200 and time.time() - _YEDEK_UYARI["t"] > 6 * 3600:
        _YEDEK_UYARI["t"] = time.time()
        tg.send(f"⚠️ <b>YEDEK ALINAMIYOR</b> · son yedek {int((time.time() - backup.last_ok) / 3600)} saat önce\n"
                f"Durum: {_h(str(backup.status)[:120])}\nGH_TOKEN süresi dolmuş olabilir. Bot yeniden başlarsa son veriler kaybolur.",
                None, chat=sahip_chat(), quiet=False)


def plan_temizle():
    """Gün değişince (ET) önceki günün bekleyen planlarını sil: TAKİBİMDE ve takip listesi sadece bugünkü seviyeleri görsün."""
    gun = _gun_et()
    n = 0
    for sym, p in list(PLAN.planlar.items()):
        if p.get("gun") and p["gun"] != gun:
            p["st"], p["neden"], p["bitis"] = "süre", "gün bitti (eski plan temizlendi)", time.time()
            PLAN.planlar.pop(sym, None)
            PLAN.gecmis.append(p)
            n += 1
    for sym, r in list(PLAN.retest.items()):
        if (r.get("p") or {}).get("gun") != gun:
            PLAN.retest.pop(sym, None)
    if n:
        del PLAN.gecmis[:-300]
        backup.dirty = True
        log.info("Eski plan temizliği: %d plan silindi", n)


def takibim_kontrol():
    """Kaliteli hisse kırılım seviyesine yaklaşınca tek mesaj: '📌 TAKİBİMDE · X kırarsa giriş'. KIRDI bu mesaja yanıt gelir."""
    if TAKIBIM_SEANS <= 0 or not tg.ok or KANAL_MOD != "onay":
        return
    ses_ = cal.session(time.time())
    if ses_ not in ("pre", "regular", "post") or ogle_kapi() != "" or _ogle_mi():
        return
    T = _tkp()
    for sym, h in list(T["h"].items()):                    # kırmadan biten takip: mesaj sessizce güncellenir
        if h.get("bitti"):
            continue
        p_ = PLAN.planlar.get(sym)
        kir_ = any(r["sym"] == sym and r["gun"] == T["gun"] and _gorunur(r) and r.get("kt") for r in KK["kayit"][-120:])
        if kir_:
            h["bitti"] = 1
        elif not p_ or p_.get("id") != h["id"]:
            h["bitti"] = 1
            zincir(h["key"], "❌ kırmadı · takip bitti")
    if T["ns"].get(ses_, 0) >= TAKIBIM_SEANS:
        return
    aday = []
    for sym, p in list(PLAN.planlar.items()):
        if p.get("st") != "bekliyor" or p.get("gun") != T["gun"] or sym in T["h"] or sym in SYMBOLS or sym in planmod.HARIC or sustur_mu(sym):
            continue
        if p["giris"] > PLAN_MAX_FIYAT > 0 or (spread_yuzde(sym) or 0) > _spr_max(p) or gec_kapi(sym):
            continue
        px = fiyat(sym)
        if not px:
            continue
        uz = (p["giris"] / px - 1) * 100
        if not (0.3 <= uz <= TAKIBIM_UZAK):
            continue
        k_ = katalizor(sym)
        haber = bool(_haber(sym))
        if (p.get("puan") or 0) < 3 or not (haber or k_["puan"] >= 8) or k_["puan"] < 0:
            continue
        o_ = akis_ozet(sym, 5)
        if o_ and o_["n"] >= 15 and o_["pct"] < 45:
            continue
        _f, rot, _sh = dolasim(sym)
        skor = (p.get("puan") or 0) * 2 + k_["puan"] / 5 + min(3, rot or 0) - uz / 2
        aday.append((skor, sym, p, px, uz, k_, rot))
    if not aday:
        return
    skor, sym, p, px, uz, k_, rot = max(aday, key=lambda a: a[0])
    h_ = p["hedefler"][:3]
    neden = [e for e in k_["et"][:2]]
    if rot and rot >= 1:
        neden.append(f"🔄 float {str(rot).replace('.', ',')}x döndü")
    hb_ = (_haber(sym).get("headline") or "")
    html = (f"📌 <b>TAKİBİMDE · #{_h(sym)}</b>\n"
            f"<b>{fk(p['giris'])}</b> kırarsa giriş · 🔴 stop {fk(p['stop'])} · 🟢 {' / '.join(fk(x) for x in h_)}\n"
            + (f"📰 {_h(tr_or(hb_)[:110])}\n" if hb_ else "")
            + (_h(" · ".join(neden)) + "\n" if neden else "")
            + f"Şu an {fk(px)} · seviyeye %{str(round(uz, 1)).replace('.', ',')} kaldı\n"
            "<i>Kırılırsa bu mesaja ✅ KIRDI yanıtı gelir · yatırım tavsiyesi değildir</i>")
    key = f"tkp:{p['id']}"
    tg.send(html, plan_grafik_ch(p), key=key, sym=sym, konu="plan", quiet=False)
    T["h"][sym] = {"key": key, "id": p["id"], "giris": p["giris"], "t": int(time.time())}
    T["ns"][ses_] = T["ns"].get(ses_, 0) + 1
    kk_kaydet()


def _ogle_mi():
    n_ = datetime.now(ET)
    return 660 <= n_.hour * 60 + n_.minute < 840


def ogle_kapi(sym=None):
    n_ = datetime.now(ET)
    m = n_.hour * 60 + n_.minute
    if not (660 <= m < 840) or OGLE_MAX < 0:
        return ""
    try:                                                  # istisna: bugün +%30 ve üstü koşan 5$ altı hisse (CRIS +%72)
        g_ = gun_pct(sym) if sym else None
        if g_ is not None and g_ >= 30 and (fiyat(sym) or 99) <= 5:
            return ""
    except Exception:
        pass
    if sym:                                               # istisna: bugün 🚀/📡 alarm almış ve katalizörü güçlü (VCIG +%162)
        G_ = backup.data.get("ani") or {}
        try:
            if G_.get("gun") == _gun_et() and sym in (G_.get("son") or {}) and katalizor(sym)["puan"] >= OGLE_ISTISNA:
                return ""
        except Exception:
            pass
    gun = _gun_et()
    t0 = n_.replace(hour=11, minute=0, second=0, microsecond=0).timestamp()
    say = sum(1 for r in KK["kayit"] if r["gun"] == gun and _gorunur(r) and (r.get("kt") or 0) >= t0)
    return f"öğle saati sınırı ({OGLE_MAX}): bu saatte isabet düşük" if say >= OGLE_MAX else ""


def akis_kapi(sym):
    """Kırılım anında satıcılar baskınsa (son 2 dk alım payı < AKIS_MIN) kanala gitmez; veri yoksa engellemez."""
    if AKIS_MIN <= 0:
        return ""
    o = akis_ozet(sym, 2)
    if o and o["n"] >= 15 and o["pct"] < AKIS_MIN:
        return f"kırılımda satıcılar baskın (alım %{o['pct']})"
    return ""


def benzer_karne(sym, giris, t=None):
    """Geçmişteki benzer kırılımlar (aynı fiyat aralığı + aynı seans): kaçı +%5'e ulaştı, zirve medyanı."""
    kov = lambda g: 0 if g < 1 else 1 if g < 5 else 2 if g < 20 else 3
    def ses_(t_):                                        # takvimden bağımsız: ET saatine göre öncesi / normal / sonrası
        d = datetime.fromtimestamp(t_, ET)
        m = d.hour * 60 + d.minute
        return "pre" if m < 570 else "regular" if m < 960 else "post"
    s0, k0 = ses_(t or time.time()), kov(giris)
    Z = []
    for r in KK["kayit"]:
        if not r.get("kt") or r["sym"] == sym and r["gun"] == _gun_et() or r["st"] in ("bekliyor", "kırılmadı", "onaysız"):
            continue
        if kov(r["giris"]) != k0 or ses_(r["kt"]) != s0:
            continue
        z = _tepe_pct(r)
        if z is not None:
            Z.append(z)
    if len(Z) < 8:
        return None
    Z.sort()
    return {"n": len(Z), "k1": round(100 * sum(1 for z in Z if z >= 5) / len(Z)), "med": Z[len(Z) // 2],
            "ust": Z[int(len(Z) * 0.75)]}


AKILLI_HEDEF = int(os.getenv("AKILLI_HEDEF", "1"))   # 1: hedefler benzer kırılımların zirvesine göre · 0: sabit %5/10/20


def akilli_hedef(sym, giris, t):
    """K1 = medyanın %60'ı (3–5) · K2 = medyan (6–20) · K3 = iyi çeyrek (K2+4 – 50). Yeterli örnek yoksa None."""
    if not AKILLI_HEDEF:
        return None
    bk = benzer_karne(sym, giris, t)
    if not bk:
        return None
    k2 = min(20.0, max(6.0, bk["med"]))
    k1 = min(5.0, max(3.0, bk["med"] * 0.6))
    k3 = min(50.0, max(k2 + 4, bk["ust"]))
    return [round(giris * (1 + k / 100), 4) for k in (k1, k2, k3)]


def dolasim(sym):
    """(float, günlük dönüş katı, açığa satış %) — float finviz'den (günde bir), hacim tarayıcıdan."""
    f = (KK["float"].get(sym) or [None, None])[1]
    sh = (KK["short"].get(sym) or [None, None])[1]
    r_ = scanner.runners.get(sym) or {}
    vol = r_.get("vol") or 0
    try:                                                  # bugünkü mumların toplam hacmi (öncesi seans dahil)
        t0 = datetime.now(ET).replace(hour=4, minute=0, second=0, microsecond=0).timestamp()
        vol = max(vol, sum((v[4] or 0) for t, v in (store.bars.get(sym) or {}).items() if t >= t0))
    except Exception:
        pass
    rot = round(vol / f, 1) if f and vol else None
    return f, rot, sh


def dolasim_satir(sym):
    f, rot, sh = dolasim(sym)
    if not f:
        return None
    fs = f"{f / 1e6:.1f}M".replace(".", ",") if f >= 1e6 else f"{f / 1e3:.0f}K"
    return (f"🔄 Float {fs}" + (f" · hacim float'un <b>{str(rot).replace('.', ',')}x</b>" if rot else "")
            + (f" · açığa satış %{str(sh).replace('.', ',')}" if sh else "")
            + (" · 🩳 squeeze adayı" if sh and sh >= 15 and f <= 20e6 else ""))


def kirilim_html(p, retest=False):
    """Kısa kırılım mesajı."""
    e_ = p.get("e") or p["giris"]
    h = [x for x in (p.get("hedefler") or []) if x][:3]
    px = fiyat(p["sym"])
    bas = (f"🔁 <b>#{_h(p['sym'])}</b> geri çekildi ve tuttu · tekrar giriş <b>{fk(e_)}</b>" if retest
           else f"✅ <b>#{_h(p['sym'])} KIRDI</b> · giriş <b>{fk(e_)}</b>")
    out = [bas, f"🔴 Stop <b>{fk(p['stop'])}</b>   🟢 Hedef {' · '.join(fk(x) for x in h)}",
           f"🏃 K1 ve K2'de üçte bir sat · son üçte bir zirvenin %{KOS_IZ:g} altına inene kadar taşınır"]
    if p.get("acilis"):
        out.append("🔔 Açılış hamlesi")
    g_ = gun_pct(p["sym"])
    if g_ is not None and g_ >= GEC_UYARI:
        out.append(f"⚠️ Hisse bugün {fy(g_)}: hareketin çoğu geride · yarım lot")
    elif p.get("ince") or (_plan_bul(p["id"][:-3], p["sym"]) or {}).get("ince"):
        out.append("⚠️ İnce hacim (öncesi seans) · yarım lot")
    if e_ and e_ < planmod.KURUS and spread_yuzde(p["sym"]) is None:
        out.append("⚠️ Alış-satış farkı bilinmiyor · yarım lot · limit emir kullan")
    for f_ in (lambda: akis_satir(p["sym"]), lambda: dolasim_satir(p["sym"])):
        try:
            x_ = f_()
            if x_:
                out.append(x_)
        except Exception:
            pass
    try:
        bk = benzer_karne(p["sym"], e_, p.get("ot"))
        if bk:
            out.append(f"🎯 Benzer {bk['n']} kırılım: %{bk['k1']}'i +%5'e ulaştı · zirve medyanı {fy(bk['med'])}"
                       f" · iyi olanlar {fy(bk['ust'])}+" + (" · hedefler buna göre" if p.get("akilli") else ""))
    except Exception:
        pass
    hik = ((scanner.runners.get(p["sym"]) or {}).get("sec") or {}).get("hikaye") or []
    if hik:
        out.append("📑 " + _h(hik[0]))
    try:
        _k = katalizor(p["sym"])
        if _k["et"]:
            out.append(_h(" · ".join(_k["et"][:3])))
    except Exception:
        pass
    if px and e_ and px > e_ * 1.02:
        out.append(f"⚠️ Fiyat {fk(px)}, girişten {fy(_yuzde(px, e_))} yukarıda · kovalama")
    return "\n".join(out)


def plan_grafik_ch(p, durum=None):
    """Plan mesajının v4 grafiği (durum rozeti: bekliyor / onaylandı / sahte …)."""
    n = (scanner.runners.get(p["sym"]) or {}).get("news") or {}
    yz = p.get("yz") or {}
    haber = yz.get("katalizor") or (tr_or(n.get("headline")) or "")[:80]
    if yz.get("seyreltme") in ("var", "yok") and haber:
        haber += " · seyreltme " + yz["seyreltme"]
    v = gorsel.plan_veri(p, p["sym"], None, durum=durum, haber=haber or None) if gorsel else None
    if v:
        v["last"] = None
        v["ch"] = (summary(p["sym"]) or {}).get("ch")
        if p.get("ot"):
            v["t_sig"] = p["ot"]
    return {"sym": p["sym"], "v4": v, "title": f"#{p['sym']}  kırılım planı {fp_(p['giris'])}",
            "lines": {"giris": p["giris"], "stop": p["stop"], "hedef": p["hedefler"][1]}}


DURUM_AD = {"yeni": "⏳ <b>bekleniyor</b>", "kaçtı": "🏃 <b>kaçtı</b> · kovalamıyoruz",
            "onaylı": "✅ <b>KIRDI</b>", "sahte": "❌ <b>sahte kırılım</b>", "iptal": "✖️ <b>iptal</b>",
            "süre": "⌛ <b>süre doldu</b>"}
PLAN_FOTO = {}          # key → durum: plan resmi yeni rozetle yeniden çizilecek
TG_SUSTUR = {}          # sym → gün: o gün plan/sinyal mesajı gönderilmez
PLAN_TG_RED = {}        # sym → (zaman, neden): plan kuruldu ama Telegram'a gitmedi
PLAN_ZINCIR = {}        # plan mesajı → olay zinciri (yaklaştı → onaylandı → K1 …): ilk mesajın altında özet


def zincir(key, metin):
    """Hissenin bütün gelişmeleri ilk plan mesajının altında sırayla görünsün."""
    if not key:
        return
    L = PLAN_ZINCIR.setdefault(key, [])
    sa = datetime.now(TR).strftime("%H:%M")
    if L and L[-1].endswith(metin):
        return
    L.append(f"{sa} {metin}")
    if key not in PLAN_DURUM:
        PLAN_DURUM[key] = (tg.meta.get(key) or {}).get("durum", "").split("\n")[0] or DURUM_AD["yeni"]
    if len(PLAN_ZINCIR) > 200:
        for k_ in list(PLAN_ZINCIR)[:80]:
            PLAN_ZINCIR.pop(k_, None)


def sustur_mu(sym):
    return bool(sym) and TG_SUSTUR.get(sym) == datetime.now(ET).date().isoformat()


def _plan_html_eski(p):
    tur = " + ".join(planmod.TUR_AD.get(t, t) for t in p["tur"])
    h_ = p["hedefler"]
    kn = "\n📣 Seviye takip edilen bir kanaldan: onayı bot kendi kuralıyla verecek" if p.get("kanal") else ""
    return (f"👀 <b>KIRILIM PLANI · #{_h(p['sym'])}</b>\n"
            f"🎯 <b>{fp_(p['giris'])}</b> üstü kırılırsa giriş · şu an {fp_(p['px'])} (seviyeye %{p['uzak']})\n"
            f"🛑 Stop {fp_(p['stop'])} · K1 {fp_(h_[0])} · K2 {fp_(h_[1])} · K3 {fp_(h_[2])}\n"
            f"📐 Neden: {_h(tur)} (puan {p['puan']})"
            f"\n<i>Onay: hacimle kırılıp mum üstünde kapanmalı; hemen geri düşerse sahte kırılım sayılır.</i>{kn}")





# ----------------------------------------------------------------- kanal ekleri: karne · radar · ders · hacim profili · alarm · float
def _gun_et():
    return str(datetime.now(ET).date())


def et_tr(h, m=0, gun=None):
    """ABD (ET) saatini Türkiye saatine çevirir: yaz/kış saati farkı otomatik. 'HH:MM'"""
    g = gun or datetime.now(ET).date()
    return datetime(g.year, g.month, g.day, h, m, tzinfo=ET).astimezone(TR).strftime("%H:%M")


_GUN_AD = ["Pazartesi", "Salı", "Çarşamba", "Perşembe", "Cuma", "Cumartesi", "Pazar"]


def duyuru_kontrol():
    """📢 Otomatik bilgilendirme: yaz/kış saati değişimi (3 gün önce) · tatil ve erken kapanış (bir gün önce)."""
    if not tg.ok:
        return
    tr_ = datetime.now(TR)
    if not (11 <= tr_.hour < 22):
        return
    D = KK["gon"].setdefault("duyuru", {})
    if not isinstance(D, dict):
        D = KK["gon"]["duyuru"] = {}
    bugun = datetime.now(ET).date()
    off0 = datetime(bugun.year, bugun.month, bugun.day, 12, tzinfo=ET).utcoffset()
    for i in range(1, 4):                                   # 1) saat değişimi
        d = bugun + timedelta(days=i)
        off = datetime(d.year, d.month, d.day, 12, tzinfo=ET).utcoffset()
        if off == off0:
            continue
        key = f"saat:{d}"
        if key not in D:
            g = d
            while g.weekday() >= 5:
                g += timedelta(days=1)
            kis = off < off0
            html = (f"📢 <b>BİLGİLENDİRME · ABD {'kış' if kis else 'yaz'} saati</b>\n"
                    f"{d.day} {_AY[d.month - 1]} itibarıyla ABD'de {'kış' if kis else 'yaz'} saatine geçiliyor. "
                    f"ABD borsalarının Türkiye saatine göre işlem saatleri <b>1 saat {'ileri' if kis else 'geri'}</b> kayıyor.\n\n"
                    f"📌 <b>{g.day} {_AY[g.month - 1]} {_GUN_AD[g.weekday()]}</b> itibarıyla:\n"
                    f"• Piyasa öncesi: {et_tr(4, 0, g)} – {et_tr(9, 30, g)}\n"
                    f"• Normal seans: {et_tr(9, 30, g)} – {et_tr(16, 0, g)}\n"
                    f"• Seans sonrası: {et_tr(16, 0, g)} – {et_tr(20, 0, g)}\n"
                    f"<i>Bot saatleri kendiliğinden ayarlar</i>")
            tg.send(html, None, key="duyuru:" + key, konu="rapor", quiet=True)
            D[key] = 1
            kk_kaydet()
        break
    if getattr(cal, "source", "") != "alpaca" or not (19 <= tr_.hour < 22):
        return
    y = tr_.date() + timedelta(days=1)                      # 2) yarın (ilk hafta içi günü) tatil / erken kapanış
    while y.weekday() >= 5:
        y += timedelta(days=1)
    if y not in cal.days and y <= max(cal.days, default=y):
        key, msg = f"tatil:{y}", (f"📢 <b>BİLGİLENDİRME</b>\n{y.day} {_AY[y.month - 1]} {_GUN_AD[y.weekday()]} "
                                  f"ABD borsaları <b>tatil nedeniyle kapalı</b>. Piyasa öncesi ve sonrası seans da yok.")
    elif y in cal.days and cal.days[y]["close"] < dtime(16, 0):
        c_ = cal.days[y]["close"]
        key, msg = f"erken:{y}", (f"📢 <b>BİLGİLENDİRME</b>\n{y.day} {_AY[y.month - 1]} {_GUN_AD[y.weekday()]} ABD borsaları "
                                  f"<b>erken kapanıyor</b>: normal seans TR {et_tr(c_.hour, c_.minute, y)}'de biter.")
    else:
        return
    if key not in D:
        tg.send(msg, None, key="duyuru:" + key, konu="rapor", quiet=True)
        D[key] = 1
        for k_ in sorted(D)[:-30]:
            D.pop(k_, None)
        kk_kaydet()


def kk_kaydet():
    backup.data["kk"] = {"kayit": KK["kayit"][-900:], "alarm": KK["alarm"][-40:],
                         "float": dict(list(KK["float"].items())[-300:]), "gon": KK["gon"], "sahip": KK["sahip"],
                         "tgplan": KK["tgplan"], "cizgi": KK["cizgi"][-120:], "tahmin": KK["tahmin"][-200:], "gece": KK["gece"][-300:],
                         "short": dict(list(KK["short"].items())[-300:])}
    backup.dirty = True


def fiyat(sym):
    return _px(sym) or (AKIS.get(sym) or {}).get("p")


def hacim_profili(sym, nb=24):
    """Bugünün 1 dk mumlarından fiyat bölgelerine düşen hacim. POC = en yoğun bölge."""
    bs = store.bars.get(sym) or {}
    t0 = datetime.now(ET).replace(hour=4, minute=0, second=0, microsecond=0).timestamp()
    B = [r for t, r in bs.items() if t >= t0 and (r[4] or 0) > 0]
    if len(B) < 10:
        return None
    hi, lo = max(r[1] for r in B), min(r[2] for r in B)
    if hi <= lo:
        return None
    st_ = (hi - lo) / nb
    prof = [0.0] * nb
    for r in B:
        prof[min(nb - 1, int(((r[1] + r[2] + r[3]) / 3 - lo) / st_))] += r[4]
    m = max(prof) or 1
    i = prof.index(m)
    return {"poc": round(lo + (i + 0.5) * st_, 4), "lo": lo, "hi": hi,
            "bins": [[round(lo + (k + 0.5) * st_, 4), round(v / m, 3)] for k, v in enumerate(prof)]}


def float_metin(sym):
    v = (KK["float"].get(sym) or [None, None])[1]
    if not v:
        return ""
    m = v / 1e6
    et = "🔥 küçük" if m < 10 else "orta" if m < 40 else "büyük"
    return f"🔹 Float {str(round(m, 1)).replace('.', ',')}M · {et}"


async def float_al(sym):
    """Dolaşımdaki hisse (float): finviz sayfasından, günde bir kez."""
    k = KK["float"].get(sym)
    if k and k[0] == _gun_et():
        return k[1]
    try:
        async with httpx.AsyncClient(timeout=12, headers={"User-Agent": "Mozilla/5.0"}) as c:
            r = await c.get(f"https://finviz.com/quote.ashx?t={sym}")
        j = r.text.find("Short Float")
        ms = re.search(r">\s*(?:<b>)?\s*([\d.]+)%", r.text[j:j + 400]) if j >= 0 else None
        if ms:
            KK.setdefault("short", {})[sym] = [_gun_et(), round(float(ms.group(1)), 1)]
        i = r.text.find("Shs Float")
        m = re.search(r">\s*(?:<b>)?\s*([\d.]+)\s*([KMB])\s*<", r.text[i:i + 400]) if i >= 0 else None
        if not m:
            KK["float"][sym] = [_gun_et(), None]
            return None
        v = float(m.group(1)) * {"K": 1e3, "M": 1e6, "B": 1e9}[m.group(2)]
        KK["float"][sym] = [_gun_et(), v]
        kk_kaydet()
        return v
    except Exception as e:
        log.debug("Float alınamadı %s: %s", sym, e)
        return None


async def float_plan(p):
    """Plan mesajı gittikten sonra float gelirse mesajı güncelle."""
    if await float_al(p["sym"]):
        m = tg.meta.get(f"k:{p['id']}")
        if m and "🔹 Float" not in m["base"]:
            m["base"] = _plan_html(p)
            m["durum"] = None


OGREN_ESIK = int(os.getenv("OGREN_ESIK", "40"))      # tutma ihtimali bunun altındaysa plan kanala gitmez
OGREN_MIN = int(os.getenv("OGREN_MIN", "30"))        # filtre ancak bu kadar sonuçlanmış kırılım birikince devreye girer
_OZ_AD = {"tur": "seviye", "fiyat": "fiyat", "saat": "saat", "spr": "spread", "puan": "puan"}


def _oz(giris, tur, spr, puan, t):
    """Plan gönderilirken bilinen özellikler (öğrenme bunlara göre gruplar)."""
    m = (datetime.fromtimestamp(t, ET).hour * 60 + datetime.fromtimestamp(t, ET).minute) - 570
    return {"tur": (tur or ["?"])[0],
            "fiyat": "1$ altı" if giris < 1 else "1–5$" if giris < 5 else "5–20$" if giris < 20 else "20$ üstü",
            "saat": "açılış öncesi" if m < 0 else "ilk saat" if m < 60 else "öğle" if m < 240 else "son saatler" if m < 390 else "kapanış sonrası",
            "spr": "?" if spr is None else "dar" if spr <= 0.5 else "orta" if spr <= 1.5 else "geniş",
            "puan": "?" if puan is None else "güçlü" if puan >= 5 else "orta" if puan >= 3.5 else "zayıf"}


def _oz_r(r):
    return r.get("oz") or _oz(r["giris"], r.get("tur"), r.get("spr"), r.get("puan"), r["t"])


def _oz_etiket(f, v):
    return planmod.TUR_AD.get(v, v) if f == "tur" else f"{_OZ_AD[f]} {v}"


def tutma_ihtimali(oz):
    """Geçmiş kırılımlardan öğrenilen 'K1+'ya ulaşma' ihtimali. Az örnekli gruplar genel orana çekilir (büzme),
    böylece 2 işlemlik '%100' gibi sonuçlar tahmini bozamaz."""
    Rs = [(r, _kk_sonuc(r)[2]) for r in KK["kayit"] if r.get("kt")]
    Rs = [(r, ok) for r, ok in Rs if ok is not None]
    n = len(Rs)
    if n < 10:
        return None
    k = sum(1 for _, ok in Rs if ok)
    p0 = (k + 3) / (n + 6)
    lg = lambda x: math.log(x / (1 - x))
    lo, katki = lg(p0), []
    for f, v in oz.items():
        if v == "?":
            continue
        G = [ok for r, ok in Rs if _oz_r(r).get(f) == v]
        if not G:
            continue
        rate = (sum(G) + 8 * p0) / (len(G) + 8)
        d = (lg(rate) - lg(p0)) * 0.6
        lo += d
        katki.append((d, f, v, sum(G), len(G)))
    pr = 1 / (1 + math.exp(-lo))
    katki.sort(key=lambda x: -abs(x[0]))
    neden = [f"{_oz_etiket(f, v)} %{round(100 * a / b)} ({b})" for d, f, v, a, b in katki[:2] if abs(d) > 0.05]
    return {"p": round(100 * pr), "n": n, "genel": round(100 * k / n), "neden": neden, "aktif": n >= OGREN_MIN}


def _gorunur(r):
    return not r.get("gizli")


KOS_IZ = float(os.getenv("KOS_IZ", "10"))      # son parça: zirvenin %10 altına inince satılır (K2'den sonra)


def _kk_cift(sym, giris, gun):
    """Aynı gün, aynı hisse, aynı seviye (±%1) zaten karnede mi."""
    return next((r for r in reversed(KK["kayit"][-150:]) if r["sym"] == sym and r["gun"] == gun
                 and r.get("giris") and abs(giris / r["giris"] - 1) <= 0.01), None)


def kk_ekle(p, kirildi=False, gizli=False, retest=False):
    e_ = p.get("e") or p["giris"]
    c_ = None if retest else _kk_cift(p["sym"], e_ if kirildi else p["giris"], _gun_et())
    if c_ is not None and c_.get("kt"):                   # 3) aynı seviye bugün zaten kırıldı: ikinci kez sayılmaz (GCTK hatası)
        if not gizli:
            c_.pop("gizli", None)
        kk_kaydet()
        return
    if c_ is not None:                                    # henüz kırılmamış eski kayıt: yenisi yerine geçer
        KK["kayit"].remove(c_)
    _kb = ((backup.data.get("kanal_kaynak") or {}).get(_gun_et()) or {}).get(p["sym"])
    KK["kayit"].append({"id": p["id"], "sym": p["sym"], **({"kaynak": "kanal"} if _kb and _kb < time.time() else {}),
                        **({"retest": 1} if retest else {}), "giris": e_ if kirildi else p["giris"], "stop": p["stop"],
                        "hed": p["hedefler"][:3], "t": int(time.time()), "gun": _gun_et(),
                        "st": "kırıldı" if kirildi else "bekliyor", "kt": time.time() if kirildi else None,
                        "tepe": e_ if kirildi else None, "dip": e_ if kirildi else None, "k": 0, "tur": p.get("tur") or [],
                        "puan": p.get("puan"), "spr": spread_yuzde(p["sym"]),
                        "ab": (akis_ozet(p["sym"]) or {}).get("pct") if kirildi else None,
                        "kural": list(p.get("kurallar") or []), "vr": p.get("vr") if kirildi else None,
                        "oz": _oz(p["giris"], p.get("tur"), spread_yuzde(p["sym"]), p.get("puan"), time.time()),
                        "ih": (p.get("ih") or {}).get("p"), **({"gizli": 1} if gizli else {})})
    del KK["kayit"][:-900]
    kk_kaydet()


def _plan_bul(pid, sym):
    p = PLAN.planlar.get(sym)
    if p and p.get("id") == pid:
        return p
    return next((q for q in reversed(PLAN.gecmis) if q.get("id") == pid), None)


def kk_guncelle():
    """Gönderilen her kırılım planının sonucu: kırıldı mı, K1/K2/K3, stop, sahte, tepe/dip. Fiyat alarmları."""
    gun = _gun_et()
    now = time.time()
    deg = False
    for r in KK["kayit"][-80:]:
        if r.get("kt") and r["gun"] == gun and r["st"] in ("kırıldı", "K3"):   # K3'ten sonra da gün içi zirve izlenir (stop / gün sonu sayılmaz)
            z = _zirve_since(r["sym"], r["kt"])                # kırılımdan sonraki en yüksek mum (gün içinde kalıcı)
            if z and z > (r.get("zirve") or 0):
                r["zirve"] = z
                deg = True
            px_ = fiyat(r["sym"])                                # yükseldikten sonra kırılımın altına döndü mü
            if not r.get("geri") and not r.get("k") and px_ and px_ < r["giris"] and (r.get("zirve") or 0) >= r["giris"] * 1.01:
                r["geri"] = int(now)
                deg = True
            if (r.get("k") or 0) >= 2 and not r.get("kos_cik") and px_:
                r["son_px"] = round(px_, 4)                       # 🏃 son parça: zirvenin %KOS_IZ altına inince çıkış
                if px_ <= max(r.get("zirve") or 0, r.get("tepe") or 0) * (1 - KOS_IZ / 100):
                    r["kos_cik"], r["kos_t"] = round(px_, 4), int(now)
                    deg = True
        elif r.get("kt") and r["gun"] != gun and (r.get("k") or 0) >= 2 and not r.get("kos_cik") and r.get("son_px"):
            r["kos_cik"] = r["son_px"]                        # gün bitti: son parça son fiyattan kapanır
            deg = True
        if r["st"] in ("stop", "K3", "sahte", "kırılmadı", "bitti", "onaysız"):
            continue
        if r["gun"] != gun:                                    # gün bitti
            if r["st"] != "bekliyor" and r.get("kap") is None:
                r["kap"] = fiyat(r["sym"])
            r["st"] = "kırılmadı" if r["st"] == "bekliyor" else "bitti"
            deg = True
            continue
        px = fiyat(r["sym"])
        if not px:
            continue
        if r["st"] == "bekliyor":
            r["ust_max"] = max(r.get("ust_max") or 0, px)
            p = _plan_bul(r["id"], r["sym"])
            pst = (p or {}).get("st")
            if pst == "sahte" and not r.get("kt"):
                r.update(st="sahte", kt=now, tepe=px, dip=px)
                deg = True
            elif pst in ("onaylı", "kaçtı") or (p or {}).get("ot"):
                if p and p.get("kurallar"):
                    r["kural"] = list(dict.fromkeys((r.get("kural") or []) + p["kurallar"]))
                o = akis_ozet(r["sym"])
                r.update(st="kırıldı", kt=now, tepe=px, dip=px, ab=(o or {}).get("pct"), spr=spread_yuzde(r["sym"]) or r.get("spr"),
                         vr=(p or {}).get("vr"))
                deg = True
            elif pst in ("iptal", "süre"):
                r["st"] = "onaysız" if (r.get("ust_max") or 0) >= r["giris"] else "kırılmadı"
                deg = True
            elif p is None and px >= r["giris"]:
                # plan bellekte yok (yeniden başlama) ama fiyat seviyeyi geçti: karne kırılmış sayar
                r.update(st="kırıldı", kt=now, tepe=px, dip=px, kacti=1 if px > r["giris"] * 1.04 else 0)
                deg = True
            continue
        r["tepe"], r["dip"] = max(r["tepe"] or px, px), min(r["dip"] or px, px)
        while r["k"] < len(r["hed"]) and max(px, r.get("zirve") or 0) >= r["hed"][r["k"]]:   # mum tepesi de sayılır
            r["k"] += 1
            deg = True
        if px <= r["stop"]:
            r["st"] = "stop"
            deg = True
        elif r["k"] >= 3:
            r["st"] = "K3"
            deg = True
    # kullanıcının çizdiği kırılım çizgileri
    for c_ in KK["cizgi"][-60:]:
        if c_["st"] in ("kırılmadı", "bitti"):
            continue
        if c_["gun"] != gun:
            c_["st"] = "kırılmadı" if c_["st"] == "bekliyor" else "bitti"
            deg = True
            continue
        px = fiyat(c_["sym"])
        if not px:
            continue
        if c_["st"] == "bekliyor" and px >= c_["fiyat"]:
            c_.update(st="kırıldı", kt=int(now), zirve=px)
            deg = True
            cizgi_gonder(c_, px)
        elif c_["st"] == "kırıldı":
            z = _zirve_since(c_["sym"], c_["kt"])
            if z and z > (c_.get("zirve") or 0):
                c_["zirve"] = z
                deg = True
            if not c_.get("geri") and px < c_["fiyat"] * 0.995 and (c_.get("zirve") or 0) < c_["fiyat"] * 1.02 and (c_.get("zirve") or 0) >= c_["fiyat"] * 1.01:
                c_["geri"] = int(now)
                deg = True
    # fiyat alarmları
    for al in list(KK["alarm"]):
        px = fiyat(al["sym"])
        if not px:
            continue
        if (al["yon"] == "ust" and px >= al["fiyat"]) or (al["yon"] == "alt" and px <= al["fiyat"]):
            KK["alarm"].remove(al)
            deg = True
            alarm_gonder(al, px)
    try:
        ilerleme_kontrol()
    except Exception as e:
        log.warning("İlerleme mesajı hatası: %s", e)
    if deg:
        kk_kaydet()


ILR_ESIK = (10, 20, 35, 50, 100, 200, 300, 500)


def ilerleme_kontrol():
    """Kırılımdan sonra yükseliş: '1. giriş 7,05 → +%121 · 2. giriş 13,75 → +%13 · 250$ ile +302$' (eşik başına bir kez)."""
    if not tg.ok:
        return
    gun = _gun_et()
    gruplar = {}
    for r in KK["kayit"][-120:]:
        if not _gorunur(r):
            continue
        if r["gun"] == gun and r["st"] in ("kırıldı", "K3", "bitti") or (r["gun"] == gun and r["st"] == "stop" and r.get("k")):
            gruplar.setdefault(r["sym"], []).append(r)
    for sym, L in gruplar.items():
        px = fiyat(sym)
        if not px:
            continue
        ilk = L[0]
        pct = (px / ilk["giris"] - 1) * 100
        es = [e for e in ILR_ESIK if pct >= e and e > (ilk.get("ilr") or 0)]
        if not es:
            continue
        ilk["ilr"] = max(es)
        tk = KK["tgplan"].get(sym) or {}
        key = tk.get("key") if tk.get("gun") == gun else None
        tg.send(f"🚀 <b>#{_h(sym)} {fk(px)}</b> · kırılımdan <b>{fy(pct)}</b>" + (" 🔥" if pct >= 25 else ""), None, sym=sym, reply=key, konu="plan", quiet=pct < 50)
        if key:
            zincir(key, f"🚀 kırılımdan {fy(pct)}")
        continue
        sat = []
        for i, r in enumerate(L[:3], 1):
            p_ = (px / r["giris"] - 1) * 100
            kar = planmod.LOT_USD * p_ / 100
            sat.append(f"{i}. giriş <code>{fk(r['giris'])}</code> → <b>{fy(p_)}</b> · 250$ ile <b>{kar:+.0f}$</b>"
                       + (" <i>(kaçtı, kovalanmadı)</i>" if r.get("kacti") else ""))
        sat.append("")
        sat.append("💡 Kârın bir kısmını alıp stopu yukarı taşımak mantıklı." if pct >= 25 else "💡 Stopu girişe çekmek mantıklı.")
        sat.append("<i>Paper takip · yatırım tavsiyesi değildir</i>")
        tg.send("\n".join(sat), None, sym=sym, reply=key, konu="plan", quiet=pct < 50)
        if key:
            zincir(key, f"🚀 kırılımdan {fy(pct)}")
        if pct >= 25:
            p_obj = _plan_bul(ilk["id"], sym) or {"id": ilk["id"], "sym": sym, "giris": ilk["giris"], "stop": ilk["stop"],
                                                   "hedefler": ilk["hed"], "e": ilk["giris"], "ot": ilk.get("kt")}
            _gorev(video_gonder(p_obj, f"KIRILDI ✓ {fy(pct)}"))


def _kk_sonuc(r):
    """(etiket, renk, kazandı mı)"""
    if r["st"] == "sahte":
        return "sahte kırılım", "dn", False
    if r["st"] in ("bekliyor",):
        return "bekliyor", "acc", None
    if r["st"] == "kırılmadı":
        return "kırılmadı", "acc", None
    if r["st"] == "onaysız":
        return "geçti · onay yok", "acc", None
    if r["k"] >= 1:
        return f"K{r['k']} ✅" + (" · sonra stop" if r["st"] == "stop" else ""), "up", True
    if r["st"] == "stop":
        return "stop ❌", "dn", False
    return "açık", "gold", None


def _zirve_since(sym, t0):
    """t0 dakikasından itibaren 1 dk mumların en yükseği + anlık fiyat."""
    b = store.bars.get(sym) or {}
    t0 = int(t0 // 60 * 60)
    hs = [v[1] for t, v in b.items() if t >= t0]
    px = fiyat(sym)
    if px:
        hs.append(px)
    return max(hs) if hs else None


def _geri(r):
    """Kırılım tutmadı: K1'e varamadan tekrar kırılım fiyatının altına döndü. K1+ geldikten sonra düşmek başarı sayılır."""
    if r.get("k"):
        return False
    return bool(r.get("geri")) or (r.get("st") == "stop" and (_tepe_pct(r) or 0) >= 1)


def _tepe_pct(r):
    t = (r.get("tepe") or 0) if r.get("st") == "stop" else max(r.get("tepe") or 0, r.get("zirve") or 0)
    return round((t / r["giris"] - 1) * 100, 1) if t and r.get("giris") else None


def karne_ozet(gun=None, n=30):
    K = [r for r in KK["kayit"] if (gun is None or r["gun"] == gun) and _gorunur(r)]
    kir = [r for r in K if r["st"] not in ("bekliyor", "kırılmadı", "onaysız")]
    son = kir[-n:] if gun is None else kir
    kaz = [r for r in son if _kk_sonuc(r)[2] is True]
    kay = [r for r in son if _kk_sonuc(r)[2] is False]
    tp = [x for x in (_tepe_pct(r) for r in son) if x is not None]
    return {"gonderilen": len(K) if gun else len(KK["kayit"]), "kirilan": len(son), "kazanan": len(kaz), "kaybeden": len(kay),
            "wr": round(100 * len(kaz) / (len(kaz) + len(kay))) if kaz or kay else None,
            "ort_tepe": round(sum(tp) / len(tp), 1) if tp else None,
            "plan_top": sum((_plan_sonuc(r) or (0, 0))[1] for r in son),
            "liste": [dict(r, sonuc=_kk_sonuc(r)[0], renk=_kk_sonuc(r)[1], tepe_pct=_tepe_pct(r), geri=_geri(r),
                           plan_pct=(_plan_sonuc(r) or (None, None))[0], plan_usd=(_plan_sonuc(r) or (None, None))[1],
                           iz=None) for r in reversed(K[-40:])]}


def radar_listesi(n=8):
    out = []
    for sym, p in list(PLAN.planlar.items()):
        if p.get("st") != "bekliyor":
            continue
        px = fiyat(sym)
        if not px or not p.get("giris"):
            continue
        uz = (p["giris"] / px - 1) * 100
        if not (-0.5 <= uz <= 6):
            continue
        o = akis_ozet(sym) or {}
        out.append({"sym": sym, "px": px, "giris": p["giris"], "stop": p["stop"], "uzak": round(uz, 2), "ab": o.get("pct"),
                    "spr": spread_yuzde(sym), "puan": p.get("puan"), "tur": " + ".join(planmod.TUR_AD.get(t, t) for t in p["tur"])})
    out.sort(key=lambda x: x["uzak"])
    return out[:n]


def _ort(L):
    L = [x for x in L if x is not None]
    return sum(L) / len(L) if L else None


def ders_metni(r, iyi, grup=None):
    """İşlemin kendi rakamları + kazananlarla kaybedenlerin farkı. Şablon değil: her işlemde rakamlar değişir."""
    neden = []
    tur = " + ".join(planmod.TUR_AD.get(t, t) for t in (r.get("tur") or []))
    if tur:
        neden.append(f"Seviye: {tur}")
    oz = _oz_r(r)
    bil = []
    if r.get("vr"):
        bil.append(f"hacim {r['vr']:.1f}×".replace(".", ","))
    elif r.get("vr") is not None:
        bil.append("hacim verisi yok (seans dışı)")
    if r.get("ab") is not None:
        bil.append(f"alım %{r['ab']}")
    if r.get("spr") is not None:
        bil.append(f"spread %{str(r['spr']).replace('.', ',')}")
    bil.append(oz["saat"])
    neden.append("Kırılım anı: " + " · ".join(bil))
    tp = _tepe_pct(r)
    if iyi:
        neden.append(f"Sonuç: K{r['k']} geldi, kırılımdan zirve {fy(tp)}")
    else:
        neden.append("Sonuç: " + ("sahte kırılım, fiyat hemen seviyenin altına döndü" if r["st"] == "sahte" else
                                  f"önce zirve {fy(tp)} yaptı, sonra stop oldu" if (tp or 0) >= 1 else "stop oldu"))
    kaz, kay = (grup or ([], []))
    fark = []                                          # bu işlemi kazananlardan / kaybedenlerden ayıran rakamlar
    for ad, f_, iyi_yon in (("hacim", "vr", 1), ("alım baskısı", "ab", 1), ("spread", "spr", -1)):
        v, a_, b_ = r.get(f_), _ort([x.get(f_) for x in kaz]), _ort([x.get(f_) for x in kay])
        if v is None or a_ is None or b_ is None or a_ == b_:
            continue
        ayri = (a_ - b_) * iyi_yon > 0                 # bu özellik kazananları gerçekten ayırıyor mu
        if not ayri:
            continue
        bicim = (lambda x: f"{x:.1f}×".replace(".", ",")) if f_ == "vr" else (lambda x: f"%{x:.0f}") if f_ == "ab" else (lambda x: f"%{x:.1f}".replace(".", ","))
        if iyi and (v - b_) * iyi_yon > 0:
            fark.append((abs(v - b_) / (abs(b_) or 1), f"bu kırılımda {ad} {bicim(v)}, kaybedenlerin ortalaması {bicim(b_)}"))
        if not iyi and (a_ - v) * iyi_yon > 0:
            fark.append((abs(a_ - v) / (abs(a_) or 1), f"bu kırılımda {ad} {bicim(v)}, kazananların ortalaması {bicim(a_)}"))
    fark.sort(key=lambda x: -x[0])
    if fark:
        ders = ("Fark: " if iyi else "Eksik olan: ") + "; ".join(x[1] for x in fark[:2]) + "."
    elif iyi:
        ders = f"Bu hafta {oz['saat']} ve {_oz_etiket('tur', oz['tur'])} kurulumu tuttu; ayırt edici rakam için daha çok örnek gerekiyor."
    else:
        ders = ("Kırılımdan sonra yükselip seviyenin altına döndü; böyle durumlarda +%2'de stopu girişe çekmek zararı önlerdi."
                if (tp or 0) >= 1 else "Kırılım hiç ivme kazanmadı; stop zararı küçük tuttu. Stopsuz girilmemeli.")
    return neden, ders


def ogrenme_ozet():
    """Site için: öğrenme ne biliyor? En iyi / en kötü gruplar (yeterli örnekli)."""
    Rs = [(r, _kk_sonuc(r)[2]) for r in KK["kayit"] if r.get("kt")]
    Rs = [(r, ok) for r, ok in Rs if ok is not None]
    if not Rs:
        return {"n": 0}
    d = {}
    for r, ok in Rs:
        for f, v in _oz_r(r).items():
            if v == "?":
                continue
            x = d.setdefault((f, v), [0, 0])
            x[0] += 1 if ok else 0
            x[1] += 1
    G = [{"ad": _oz_etiket(f, v), "wr": round(100 * a / b), "n": b} for (f, v), (a, b) in d.items() if b >= 4]
    G.sort(key=lambda x: (-x["wr"], -x["n"]))
    return {"n": len(Rs), "genel": round(100 * sum(1 for _, ok in Rs if ok) / len(Rs)), "esik": OGREN_ESIK, "min": OGREN_MIN,
            "aktif": len(Rs) >= OGREN_MIN, "iyi": G[:3], "kotu": [x for x in G[::-1] if x["wr"] < 50][:3],
            "gizli": sum(1 for r in KK["kayit"] if r.get("gizli") and r["gun"] == _gun_et())}


def kural_karnesi(gun_sayi=7):
    """Hangi kural kazandırdı, hangisi kaybettirdi: sonuçlanan kırılımlar kural etiketine göre."""
    t0 = time.time() - gun_sayi * 86400
    d = {}
    for r in KK["kayit"]:
        if r["t"] < t0 or not _gorunur(r):
            continue
        ok = _kk_sonuc(r)[2]
        if ok is None:
            continue
        for k_ in r.get("kural") or ["(kural kaydı yok)"]:
            x = d.setdefault(k_, [0, 0])
            x[0 if ok else 1] += 1
    ad = lambda k_: ("seviye · " + planmod.TUR_AD.get(k_[7:], k_[7:])) if k_.startswith("seviye:") else k_
    out = [{"kural": ad(k_), "kaz": v[0], "kay": v[1], "wr": round(100 * v[0] / (v[0] + v[1]))} for k_, v in d.items()]
    out.sort(key=lambda x: (-(x["kaz"] + x["kay"]), -x["wr"]))
    return out


def ders_listesi(gun_sayi=7):
    t0 = time.time() - gun_sayi * 86400
    K = [r for r in KK["kayit"] if r["t"] >= t0 and r["st"] not in ("bekliyor", "kırılmadı") and _gorunur(r)]
    tum_kaz = [r for r in K if _kk_sonuc(r)[2] is True]
    tum_kay = [r for r in K if _kk_sonuc(r)[2] is False]
    iyi = sorted(tum_kaz, key=lambda r: -(_tepe_pct(r) or 0))[:3]
    kot = sorted(tum_kay, key=lambda r: (r.get("dip") or r["giris"]) / r["giris"])[:3]
    out = []
    for r, ok in [(x, True) for x in iyi] + [(x, False) for x in kot]:
        ne, de = ders_metni(r, ok, (tum_kaz, tum_kay))
        out.append({"sym": r["sym"], "id": r["id"], "iyi": ok, "gun": r["gun"], "giris": r["giris"], "tepe_pct": _tepe_pct(r),
                    "sonuc": _kk_sonuc(r)[0], "neden": ne, "ders": de})
    return out


def _kart(K):
    try:
        return gorsel.liste_kart(K) if gorsel else None
    except Exception as e:
        log.warning("Kart çizilemedi: %s", e)
        return None


def _fy0(x):
    return "—" if x is None else fy(x)


# ----------------------------------------------------------------- ⚡ erken giriş ölçümü · 🕵️ kaçan hisse dedektifi
ERKEN_MAX_FIYAT = float(os.getenv("ERKEN_MAX_FIYAT", "20"))


def erken_ekle(sym, px, haberli, gun_pct):
    """Ani yükseliş anında kırılım beklemeden giriş: sadece uygulamada, ölçülür (kanala gitmez)."""
    kat_ = katalizor(sym)
    if not (planmod.MIN_FIYAT <= px <= ERKEN_MAX_FIYAT) or not (haberli or (gun_pct or 0) >= 20) or kat_["puan"] < 0:
        return
    E = backup.data.setdefault("erken", {"kayit": []})
    gun = _gun_et()
    if any(r["sym"] == sym and r["gun"] == gun for r in E["kayit"]):
        return
    r = {"sym": sym, "gun": gun, "t": int(time.time()), "giris": round(px, 4), "stop": round(px * 0.9, 4),
         "hed": [round(px * (1 + h), 4) for h in planmod.HEDEF_PCT], "tepe": px, "dip": px, "st": "açık", "k": 0}
    E["kayit"].append(r)
    del E["kayit"][:-400]
    backup.dirty = True
    feed_add("plan", sym, f"⚡ ERKEN · {fk(px)} (ölçüm, kanala gitmez)",
             sub=f"stop {fk(r['stop'])}   K1 {fk(r['hed'][0])}   K2 {fk(r['hed'][1])}   K3 {fk(r['hed'][2])}",
             tone="bilgi", extra={"tg_skip_plan": 1, "tg_skip": 1})


def erken_izle():
    """Açık erken girişleri canlı fiyatla izler: önce stop mu, hedef mi."""
    E = backup.data.get("erken") or {}
    gun = _gun_et()
    for r in E.get("kayit") or []:
        if r["st"] != "açık":
            continue
        if r["gun"] != gun:
            r["st"] = f"K{r['k']}" if r["k"] else "süre"
            backup.dirty = True
            continue
        px = fiyat(r["sym"])
        if not px:
            continue
        r["tepe"], r["dip"] = max(r["tepe"], px), min(r["dip"], px)
        k = sum(1 for h in r["hed"] if r["tepe"] >= h)
        if k != r["k"]:
            r["k"] = k
            backup.dirty = True
        if px <= r["stop"]:
            r["st"] = "stop"
            backup.dirty = True
        elif k >= 3:
            r["st"] = "K3"
            backup.dirty = True


def erken_karne(gun_say=10):
    E = [r for r in (backup.data.get("erken") or {}).get("kayit") or [] if r["st"] != "açık"]
    cut = str(datetime.now(ET).date() - timedelta(days=gun_say))
    E = [r for r in E if r["gun"] >= cut]
    if not E:
        return None
    k1 = sum(1 for r in E if r["k"] >= 1)
    st = sum(1 for r in E if r["st"] == "stop" and not r["k"])
    return {"n": len(E), "k1": k1, "stop": st, "wr": round(100 * k1 / len(E))}


def kacan_dedektif():
    """Dinlenen kanalların bugün paylaştığı ama bizim kanala KIRDI vermediğimiz hisseler ve nedenleri (sadece uygulamada)."""
    gun = _gun_et()
    t0 = datetime.fromisoformat(gun).replace(hour=4, tzinfo=ET).timestamp()
    bizim = {r["sym"] for r in KK["kayit"] if r["gun"] == gun and _gorunur(r) and r.get("kt")}
    bizim |= {r["sym"] for r in KK["gece"] if r.get("gitti") and (time.time() - r["t"]) < 30 * 3600}
    kanal = {}
    for i in (dis.st or {}).get("items") or []:
        if (i.get("t") or 0) >= t0 and i.get("sym") and i.get("dir", 1) > 0:
            kanal.setdefault(i["sym"], set()).add(i.get("kanal") or "?")
    kac = [s_ for s_ in kanal if s_ not in bizim]
    if not kanal:
        return None
    sat, kat = [], {}
    for s_ in kac:
        ps = [p for p in PLAN.gecmis if p["sym"] == s_ and p.get("gun") == gun]
        if PLAN.planlar.get(s_):
            n_ = f"plan hâlâ bekliyor ({fk(PLAN.planlar[s_]['giris'])})"
        elif any(p.get("st") == "onaylı" for p in ps):
            kr_ = next((r["kanal_red"] for r in reversed(KK["kayit"][-150:]) if r["sym"] == s_ and r["gun"] == gun and r.get("kanal_red")), None)
            n_ = "kırıldı ama kanala gitmedi: " + (kr_ or (PLAN_TG_RED.get(s_) or (0, "sınır"))[1].split(": ", 1)[-1])
        elif ps:
            n_ = "plan kuruldu ama " + (ps[-1].get("neden") or ps[-1].get("st") or "")
        elif s_ in PLAN.neden:
            n_ = "plan kurulmadı: " + PLAN.neden[s_][1]
        elif s_ in scanner.runners:
            n_ = "listede ama seviye çıkmadı"
        elif s_ in getattr(scanner, "red", {}):
            n_ = "listeye alınmadı: " + scanner.red[s_]["n"]
        else:
            n_ = "hiç görmedi (tarama listesine girmedi)"
        k_ = re.sub(r"[-+]?\d+([.,]\d+)?", "#", n_).split(" (")[0][:45]
        kat.setdefault(k_, []).append(s_)
        sat.append(f"• #{_h(s_)} ({', '.join(sorted(kanal[s_]))[:40]}) · {_h(n_[:110])}")
    A = backup.data.setdefault("kacan", {})
    A[gun] = {k_: len(v) for k_, v in kat.items()}
    for g_ in sorted(A)[:-10]:
        A.pop(g_, None)
    backup.dirty = True
    out = [f"🕵️ <b>Kaçan hisse dedektifi</b> · kanallar {len(kanal)} hisse paylaştı, biz {len(kanal) - len(kac)} tanesini verdik"]
    out += sat[:15] or ["• Kaçan yok 🎉"]
    tekrar = {}
    for g_ in sorted(A)[-5:]:
        for k_, n in A[g_].items():
            tekrar[k_] = tekrar.get(k_, 0) + n
    oner = [(n, k_) for k_, n in tekrar.items() if n >= 3]
    if oner:
        out.append("\n💡 <b>Son 5 günde tekrar eden kör nokta</b>")
        out += [f"• {_h(k_)} · {n} hisse" for n, k_ in sorted(oner, reverse=True)[:3]]
    K10 = [r for r in KK["kayit"] if r.get("kt") and _gorunur(r) and r["gun"] >= str(datetime.now(ET).date() - timedelta(days=10))
           and r["st"] not in ("bekliyor", "kırılmadı", "onaysız")]
    for ad_, L_ in (("🤖 Botun kendi bulduğu", [r for r in K10 if r.get("kaynak") != "kanal"]),
                    ("👂 Kanal sayesinde bulduğu", [r for r in K10 if r.get("kaynak") == "kanal"])):
        if L_:
            out.append(f"{ad_}: {len(L_)} KIRDI · +%5 oranı %{round(100 * sum(1 for r in L_ if (_tepe_pct(r) or 0) >= 5) / len(L_))}")
    ek = erken_karne()
    if ek:
        out.append(f"\n⚡ Erken giriş ölçümü (10 gün): {ek['n']} hisse · K1+ (+%5) <b>%{ek['wr']}</b> · stop {ek['stop']}")
    return "\n".join(out)


RETEST_KANAL = int(os.getenv("RETEST_KANAL", "1"))  # 🔁 ikinci şans (geri çekilip tutunan kırılım) kanala gider
_KANAL_AD = {"NasdaqPatronu": "Patron", "nasdaq_arda1": "Arda", "nasdaqhunter0": "Hunter", "nasdaqkaplani": "Kaplanı",
             "AlperenNsdq": "Alperen", "nasdaqnotlarim01": "Notlarım", "nasdaqakademi": "Akademi"}


def karsilastir_tg(gun_say=None):
    """📊 Bu hafta: bizim KIRDI'lar ile dinlenen kanalların paylaşımları (kanalların sonucu botun gölge ölçümü)."""
    bugun = datetime.now(ET).date()
    bas = bugun - timedelta(days=gun_say or bugun.weekday())
    t0 = datetime(bas.year, bas.month, bas.day, 0, 0, tzinfo=ET).timestamp()
    biz = {}
    for r in KK["kayit"]:
        if r["gun"] >= str(bas) and _gorunur(r) and r.get("kt") and r["st"] not in ("bekliyor", "kırılmadı", "onaysız"):
            k_ = (r["sym"], r["gun"])
            if k_ not in biz or r["kt"] < biz[k_]["kt"]:
                biz[k_] = r
    if not biz:
        return None
    zb = [_tepe_pct(r) or 0 for r in biz.values()]
    stp = sum(1 for r in biz.values() if r["st"] in ("stop", "sahte") and not r.get("k"))
    out = [f"📊 <b>HAFTALIK KARŞILAŞTIRMA</b> · {bas.strftime('%d.%m')}–{bugun.strftime('%d.%m')}",
           f"🤖 <b>Biz</b>: {len(biz)} KIRDI · +%5 <b>%{round(100 * sum(z >= 5 for z in zb) / len(zb))}</b>"
           f" · +%20 {sum(z >= 20 for z in zb)} · K1'siz stop {stp}"]
    K = {}
    for i in (dis.st or {}).get("items") or []:
        if (i.get("t") or 0) >= t0 and i.get("sym") and i.get("dir", 1) > 0:
            gun_ = str(datetime.fromtimestamp(i["t"], ET).date())
            K.setdefault(i.get("kanal") or "?", {}).setdefault((i["sym"], gun_), i)
    sadece_onlar = {}
    for kanal, M in sorted(K.items(), key=lambda kv: -len(kv[1])):
        mf = [x.get("mfe") for x in M.values() if x.get("mfe") is not None]
        ort = [k_ for k_ in M if k_ in biz]
        once = sum(1 for k_ in ort if biz[k_]["kt"] < M[k_]["t"])
        for k_, x in M.items():
            if k_ not in biz:
                sadece_onlar[k_] = max(sadece_onlar.get(k_, -99), x.get("mfe") or 0)
        out.append(f"• <b>{_h(_KANAL_AD.get(kanal, kanal))}</b>: {len(M)} hisse"
                   + (f" · +%5 %{round(100 * sum(m >= 5 for m in mf) / len(mf))}" if mf else "")
                   + f" · ortak {len(ort)} (biz önce {once} / onlar önce {len(ort) - once})")
    if sadece_onlar:
        en = sorted(sadece_onlar.items(), key=lambda kv: -kv[1])[:4]
        out.append(f"\n🙈 Onların verip bizim vermediğimiz: <b>{len(sadece_onlar)}</b> hisse · en iyileri "
                   + ", ".join(f"#{_h(k_[0])} {fy(v)}" for k_, v in en))
    sadece_biz = [k_ for k_ in biz if not any(k_ in M for M in K.values())]
    if sadece_biz:
        out.append(f"✨ Sadece bizim verdiğimiz: <b>{len(sadece_biz)}</b> hisse")
    out.append("<i>Kanalların sonucu, verdikleri seviyeden botun gölge ölçümüdür (en iyi ihtimal: zirve)</i>")
    return "\n".join(out)


def hafta_ozet_gonder(chat=None):
    """Haftalık özet: her kırılım tek satır (giriş → K1 → K2 → K3 | zirve), sonra toplu özet. Tutmayanlar da sayılır."""
    bugun = datetime.now(ET).date()
    pzt = bugun - timedelta(days=bugun.weekday())
    gunler = {str(pzt + timedelta(days=i)) for i in range(5)}
    K = sorted([r for r in KK["kayit"] if r["gun"] in gunler and _gorunur(r) and r.get("kt")
                and r["st"] not in ("bekliyor", "kırılmadı", "onaysız")], key=lambda r: (r["sym"], r["kt"]))
    if not K:
        return False
    say, sat, tut, kaz = {}, [], [], []
    for r in K:
        say[r["sym"]] = say.get(r["sym"], 0) + 1
    no = {}
    for r in K:
        no[r["sym"]] = no.get(r["sym"], 0) + 1
        ad = f"${_h(r['sym'])}" + (f" ({no[r['sym']]}. giriş)" if say[r["sym"]] > 1 else "")
        g, hed, k = r["giris"], [h for h in (r.get("hed") or []) if h][:3], min(r.get("k") or 0, 3)
        zv = max(r.get("tepe") or 0, r.get("zirve") or 0)
        zs = f" | 🔥 Zirve ${fk(zv)} ({_fy0(_tepe_pct(r))})" if zv else ""
        if k:
            parca = " → ".join(f"K{i + 1} ${fk(hed[i])} ({_fy0((hed[i] / g - 1) * 100)})" for i in range(k))
            sat.append(f"✅ <b>{ad}</b> — Kırılım ${fk(g)} → {parca}{zs}")
            kaz.append(((hed[k - 1] / g - 1) * 100, r, k))
        else:
            neden = "sahte kırılım" if r["st"] == "sahte" else "K1'e varmadan stop" if r["st"] == "stop" else "K1 gelmedi"
            tut.append(f"❌ <b>{ad}</b> — Kırılım ${fk(g)} · {neden}{zs}")
    zir = [(_tepe_pct(r) or 0, r) for r in K]
    stp = [((r["stop"] / r["giris"] - 1) * 100) for r in K if not min(r.get("k") or 0, 3) and r.get("stop")]
    tum = [x[0] for x in kaz] + stp
    en_k = max(kaz, key=lambda x: x[0]) if kaz else None
    en_z = max(zir, key=lambda x: x[0])
    k2 = sum(1 for x in kaz if x[2] >= 2)
    bas = (f"📊 <b>ABD BORSA ANALİZ — HAFTANIN ÖZETİ</b> 💚\n"
           f"{pzt.strftime('%d.%m')}–{(pzt + timedelta(days=4)).strftime('%d.%m.%Y')} | {len(say)} hisse, {len(K)} kırılım\n")
    ozet = (f"─────────────────────\n📈 <b>HAFTANIN ÖZETİ</b>\n"
            f"{len(say)} farklı hisse, {len(K)} kırılım · ✅ <b>{len(kaz)} hedef gördü</b> ({k2} K2+, {len(kaz) - k2} yalnız K1) · ❌ {len(K) - len(kaz)} tutmadı\n"
            f"🎯 İsabet: <b>%{round(100 * len(kaz) / len(K))}</b>\n"
            + (f"Hedef görenlerin ortalaması (ulaşılan son hedefe göre): <b>{_fy0(sum(x[0] for x in kaz) / len(kaz))}</b>\n" if kaz else "")
            + (f"Tüm kırılımların ortalaması (tutmayanlar stopla): <b>{_fy0(sum(tum) / len(tum))}</b>\n" if tum else "")
            + (f"En yüksek hedef kazancı: ${_h(en_k[1]['sym'])} <b>{_fy0(en_k[0])}</b> (K{en_k[2]})\n" if en_k else "")
            + f"🔥 En yüksek zirve: ${_h(en_z[1]['sym'])} <b>{_fy0(en_z[0])}</b>\n"
            "<i>Zirve = kırılımdan SONRAKİ en yüksek fiyat · tutmayanlar da listede · yatırım tavsiyesi değildir</i>")
    satirlar = sat + ([""] + tut if tut else [])
    parcalar, cur = [], bas
    for ln in satirlar:
        if len(cur) + len(ln) > 3600:
            parcalar.append(cur)
            cur = ""
        cur += ln + "\n"
    if len(cur) + len(ozet) > 3900:
        parcalar.append(cur)
        cur = ""
    parcalar.append(cur + ozet)
    for m in parcalar[:4]:
        tg.send(m, None, chat=chat, konu="plan", quiet=True)
    return True


# ================================================================ GECE HİSSESİ
# Seans sonrası (after-hours) haberle yükselen, gücünü koruyan hisse; gece taşınır, ertesi sabah piyasa öncesinde satılır.
GECE_ESIK = int(os.getenv("GECE_ESIK", "45"))       # bu puanın altı kanala gitmez (ama ölçülür)
GECE_MAX = int(os.getenv("GECE_MAX", "3"))          # bir gecede en fazla kaç hisse
GECE_HEDEF = float(os.getenv("GECE_HEDEF", "10"))    # sabah en yüksek fiyat girişin en az %X üstüne çıkarsa "tuttu"
GECE_MAX_FIYAT = float(os.getenv("GECE_MAX_FIYAT", "10"))   # veri: 10$ üstü gece hisseleri (BLZE, HLIT, UPWK, LITE, GKOS) tutmadı
GECE_MIN_DV = float(os.getenv("GECE_MIN_DV", "1000000"))   # seans sonrası en az bu kadar $ işlem
GECE_24S = {"gun": "", "s": {}}                          # sym -> True: gece seansında (24 saat) işlem görüyor


async def gece_24s_doldur():
    """Adayların gece seansında işlem görüp görmediğini Alpaca'dan öğren (overnight_tradable). Günde hisse başına 1 istek."""
    if not (ALPACA_KEY and ALPACA_SECRET) or getattr(scanner, "gain_src", None) != "post":
        return
    gun = _gun_et()
    if GECE_24S["gun"] != gun:
        GECE_24S.update(gun=gun, s={})
    S = [g["symbol"] for g in (scanner.gainers or [])[:30] if g.get("symbol") and g["symbol"] not in GECE_24S["s"]]
    if not S:
        return
    async with httpx.AsyncClient(timeout=10, headers=alpaca_headers()) as c:
        for sym in S:
            try:
                r = await c.get(f"https://paper-api.alpaca.markets/v2/assets/{sym}")
                if r.status_code == 200:
                    GECE_24S["s"][sym] = bool(r.json().get("overnight_tradable"))
            except Exception as e:
                log.debug("24 saat kontrolü %s: %s", sym, e)


def _haber_saat(n):
    try:
        return datetime.fromisoformat(str(n.get("t") or "").replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def gece_adaylari():
    """Seans sonrasında yükselen hisseleri puanla. Puan = haber + güç (zirvede tutunma) + hacim + VWAP + spread."""
    if getattr(scanner, "gain_src", None) != "post":
        return []
    now = time.time()
    t16 = datetime.now(ET).replace(hour=16, minute=0, second=0, microsecond=0).timestamp()
    out = []
    for g in (scanner.gainers or [])[:30]:
        sym, pct, px, vol = g["symbol"], g.get("percent_change") or 0, g.get("price") or 0, g.get("volume") or 0
        r_ = scanner.runners.get(sym) or {}
        n_ = r_.get("news") or {}
        sec = (r_.get("sec") or {}).get("kind")
        red = None
        if not (10 <= pct <= 120):
            red = f"seans sonrası %{pct:.0f}"
        elif not (planmod.MIN_FIYAT <= px <= GECE_MAX_FIYAT) or sym in planmod.HARIC or sym in SYMBOLS:
            red = "fiyat aralığı dışı / büyük hisse"
        elif GECE_24S["s"].get(sym):
            red = f"gece seansında işlem görüyor: sabah {_sabah_tr()} açılış hamlesi olmaz"
        elif px * vol < GECE_MIN_DV:
            red = "seans sonrası hacim düşük"
        elif sec in ("seyreltme", "dikkat"):
            red = "SEC: hisse satışı riski"
        elif r_.get("news_kind") == "kötü":
            red = "kötü haber"
        if red:
            continue
        ht = _haber_saat(n_)
        puan, neden = 0, []
        if r_.get("news_kind") == "iyi":
            puan += 12                                   # bilanço "iyi" haberi orta boy hissede sabah koşturmuyor (veri)
            neden.append("güçlü haber")
        elif n_:
            puan += 12
        if GECE_24S["s"].get(sym) is False:
            neden.append(f"gece kapalı: {_sabah_tr()}'de açılıyor")
        if ht and ht >= t16 - 1800:
            puan += 12
            neden.append("haber kapanıştan sonra")
        elif ht and now - ht > 12 * 3600:
            puan -= 10
        # veri: kazananlar AH'de sert koşan ucuz hisseler (MERC +%83, PARA +%54, CLRO +%44, INLF +%27)
        puan += 30 if pct >= 40 else 20 if pct >= 25 else 5 if pct >= 15 else -10
        puan += 15 if px < 1 else 10 if px < 5 else 0
        if px < 5:
            neden.append("ucuz hisse")
        b = store.bars.get(sym) or {}
        A = [(t, *b[t][:5]) for t in sorted(b) if t >= t16]
        son = fiyat(sym) or px
        if len(A) >= 10:
            hi = max(x[2] for x in A)
            vv = sum((x[5] or 0) for x in A)
            vw = sum(((x[2] + x[3] + x[4]) / 3) * (x[5] or 0) for x in A) / vv if vv else None
            if son >= hi * 0.96:
                puan += 20
                neden.append("zirvesinde tutunuyor")
            elif son >= hi * 0.9:
                puan += 8
            else:
                puan -= 15
            if vw and son > vw:
                puan += 10
            onc = [x for x in A if x[0] <= now - 20 * 60]
            if onc and son >= onc[-1][4] * 0.99:
                puan += 8
        dv = px * vol
        puan += 15 if dv >= 2e6 else 8 if dv >= 5e5 else 0
        if dv >= 5e5:
            neden.append(f"seans sonrası {dv / 1e6:.1f}M$ işlem".replace(".", ","))
        spr = spread_yuzde(sym)
        if spr is not None:
            puan += 5 if spr <= 1 else -10 if spr > 3 else 0
        _f, _rot, _sh = dolasim(sym)
        if _rot and _rot >= 1:
            puan += 10
            neden.append(f"hacim float'un {_rot:g}x")
        _k = katalizor(sym)
        puan += _k["puan"]
        neden += [e.split(" ", 1)[-1] for e in _k["et"]]
        hik = (r_.get("sec") or {}).get("hikaye") or []
        if any("424B" in h or "raf kaydı" in h for h in hik):
            puan -= 15                                    # yakın zamanda izahname / raf kaydı: sabah satış baskısı
        out.append({"sym": sym, "pct": round(pct, 1), "px": son, "puan": puan, "neden": neden, "spr": spr, "hikaye": hik,
                    "s24": GECE_24S["s"].get(sym),
                    "haber": tr_or(n_.get("headline")) if n_ else "", "sec": sec})
    out.sort(key=lambda x: -x["puan"])
    return out


def _sabah_tr():
    """Ertesi işlem gününün piyasa öncesi açılışı (04:00 ET) Türkiye saatiyle."""
    d = datetime.now(ET).date() + timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return datetime(d.year, d.month, d.day, 4, 0, tzinfo=ET).astimezone(TR).strftime("%H:%M")


def gece_gonder(zorla=False, chat=None):
    gun = _gun_et()
    if not zorla and any(x["gun"] == gun for x in KK["gece"]):
        return 0
    A = gece_adaylari()
    secilen = [a for a in A if a["puan"] >= GECE_ESIK][:GECE_MAX]
    sabah = _sabah_tr()
    for a in A[:8]:                                   # gönderilmeyenler de ölçülür: eşik ayarı veriyle yapılır
        if any(x["gun"] == gun and x["sym"] == a["sym"] for x in KK["gece"]):
            continue
        rec = dict(a, gun=gun, t=int(time.time()), giris=a["px"], gitti=a in secilen, mid=None)
        KK["gece"].append(rec)
        if a in secilen and tg.ok:
            g_ = a["px"]
            html = (f"🌙 <b>GECE ADAYI · #{_h(a['sym'])}</b>\n"
                    f"Seans sonrası <b>{fy(a['pct'])}</b> · şu an {fk(g_)}\n"
                    f"🌅 <b>Giriş sabah {sabah} açılışta verilir</b> · gece alım yok (hisselerin çoğu sabah aşağı açılıyor)\n"
                    f"<i>Açılış +%{GECE_GAP_MAX:g} üstündeyse atlanır</i>\n"
                    + (f"📰 {_h(a['haber'][:90])}\n" if a.get("haber") else "")
                    + "".join(f"📑 {_h(h)}\n" for h in (a.get("hikaye") or [])[:2])
                    )
            rec["key"] = f"gece:{gun}:{a['sym']}"
            tg.send(html, None, key=rec["key"], sym=a["sym"], chat=chat, konu="plan", quiet=False)
    del KK["gece"][:-300]
    kk_kaydet()
    return len(secilen)


_GS = {"t": 0}
GECE_GAP_MAX = float(os.getenv("GECE_GAP_MAX", "20"))   # sabah açılış AH fiyatının bu kadar üstündeyse atla (CIIT, MERC)


async def gece_sabah():
    """🌅 Öncesi seans açılışı (04:05 ET sonrası): gece adayına sabah girişi. Seviye = ilk 5 dk tepesi, stop = açılışın %8 altı."""
    bugun = _gun_et()
    for r in KK["gece"]:
        if not r.get("gitti") or r["gun"] >= bugun or r.get("sabah") or time.time() - r["t"] > 30 * 3600:
            continue
        try:
            B = await asyncio.to_thread(yahoo_mum, r["sym"], "1d", "1m", True)
        except Exception:
            continue
        g0 = datetime.fromisoformat(bugun).replace(tzinfo=ET)
        t0 = g0.replace(hour=4).timestamp()
        P = [b for b in B if t0 <= b[0] < t0 + 300]
        if len(P) < 3:
            continue
        ac, tepe = P[0][1], max(b[2] for b in P)
        gap = (ac / r["giris"] - 1) * 100
        r["sabah"] = {"ac": round(ac, 4), "gap": round(gap, 1), "lvl": round(tepe, 4)}
        if gap > GECE_GAP_MAX:
            r["sabah"]["atla"] = 1
            if tg.ok:
                tg.send(f"🌅 <b>#{_h(r['sym'])}</b> açıldı {fk(ac)} · gece fiyatına göre <b>{fy(gap)}</b>\n"
                        f"⛔ Gap fazla: giriş yok (açılıştan sonra düşme riski yüksek)",
                        None, sym=r["sym"], reply=r.get("key"), konu="plan", quiet=True)
            continue
        stop_ = round(ac * 0.92, 4)
        PLAN.liste_ekle(r["sym"], tepe, stop=stop_, neden="gece adayı · sabah açılış")
        if tg.ok:
            tg.send(f"🌅 <b>#{_h(r['sym'])} açıldı</b> {fk(ac)} ({fy(gap)} gece fiyatına göre)\n"
                    f"📌 İlk 5 dk tepesi <b>{fk(tepe)}</b> kırılırsa giriş · 🔴 stop {fk(stop_)}\n"
                    f"<i>Kırılınca ✅ KIRDI mesajı gelir</i>",
                    None, sym=r["sym"], reply=r.get("key"), konu="plan", quiet=False)
    kk_kaydet()


async def gece_degerlendir():
    """Ertesi sabah: piyasa öncesi açılış ve en yüksek fiyat (04:00–09:30 ET) → tuttu mu."""
    bugun = _gun_et()
    n_ = datetime.now(ET)
    if n_.hour * 60 + n_.minute < 9 * 60 + 35:
        return
    deg = False
    for r in KK["gece"]:
        if r.get("sonuc") is not None or r["gun"] >= bugun:
            continue
        try:
            B = await asyncio.to_thread(yahoo_mum, r["sym"], "5d", "1m", True)
        except Exception:
            continue
        g0 = datetime.fromisoformat(bugun).replace(tzinfo=ET)
        t0, t1 = g0.replace(hour=4).timestamp(), g0.replace(hour=9, minute=30).timestamp()
        P = [b for b in B if t0 <= b[0] < t1]
        if not P:
            if time.time() - r["t"] > 4 * 86400:
                r["sonuc"] = "veri yok"
                deg = True
            continue
        g = P[0][1]                                        # karne artık sabah açılış fiyatına göre (gece fiyatı değil)
        ac, hi, kp = P[0][1], max(b[2] for b in P), P[-1][4]
        r["baz"] = "açılış"
        ilk = None                                         # hedef mi stop mu önce geldi (mum sırasıyla)
        for b in P:
            if b[3] <= g * 0.9:
                ilk = "stop"
                break
            if b[2] >= g * (1 + GECE_HEDEF / 100):
                ilk = "hedef"
                break
        r.update(acilis=round((ac / r["giris"] - 1) * 100, 1), en_yuksek=round((hi / g - 1) * 100, 1), kapanis=round((kp / g - 1) * 100, 1),
                 sonuc="tuttu" if ilk == "hedef" else "tutmadı", ilk=ilk)
        deg = True
        if r.get("gitti") and tg.ok:
            iki = hi >= g * (1 + 2 * GECE_HEDEF / 100)
            ds_ = ("🎯 +%{:g} hedef ✅".format(2 * GECE_HEDEF if iki else GECE_HEDEF) if ilk == "hedef"
                   else "🔴 stop (−%10) ❌" if ilk == "stop" else "hedefe ulaşmadı ❌")
            tg.send(f"🌅 <b>#{_h(r['sym'])}</b> sabah: açılış <b>{fy(r['acilis'])}</b> · en yüksek <b>{fy(r['en_yuksek'])}</b> · {ds_}",
                    None, sym=r["sym"], reply=r.get("key"), konu="plan", quiet=True)
    if deg:
        kk_kaydet()


def gece_ozet():
    G = [r for r in KK["gece"] if r.get("sonuc") in ("tuttu", "tutmadı")]
    gi = [r for r in G if r.get("gitti")]
    f = lambda L: {"n": len(L), "tuttu": sum(1 for r in L if r["sonuc"] == "tuttu"),
                   "wr": round(100 * sum(1 for r in L if r["sonuc"] == "tuttu") / len(L)) if L else None,
                   "ort_acilis": round(sum(r["acilis"] for r in L) / len(L), 1) if L else None,
                   "ort_yuksek": round(sum(r["en_yuksek"] for r in L) / len(L), 1) if L else None}
    return {"kanal": f(gi), "hepsi": f(G), "esik": GECE_ESIK,
            "liste": [{k: r.get(k) for k in ("sym", "gun", "giris", "pct", "puan", "gitti", "sonuc", "acilis", "en_yuksek", "neden", "haber")}
                      for r in reversed(KK["gece"][-20:])]}


def karne_gonder():
    gun = _gun_et()
    o = karne_ozet(gun)
    if not o["gonderilen"]:
        return
    sat = []
    for r in o["liste"][:10]:
        sat.append({"sym": r["sym"], "alt": f"kırılım {fk(r['giris'])} · " + ("zirveden sonra altına döndü" if r.get("geri") else r['sonuc'].replace(' ✅', '').replace(' ❌', '')),
                    "sag": (f"{_fy0(r['tepe_pct'])} · +{round(planmod.LOT_USD * r['tepe_pct'] / 100)}$" if (r.get("tepe_pct") or 0) > 0
                            else _fy0(r["tepe_pct"])) if r["st"] not in ("kırılmadı", "bekliyor") else "—", "renk": r["renk"],
                    "cubuk": min(1, max(0, (r["tepe_pct"] or 0) / 30)) if r.get("tepe_pct") else None})
    png = _kart({"baslik": f"{KANAL_ADI} · Gün Sonu", "rozet": "KARNE", "renk": "up" if (o["wr"] or 0) >= 50 else "acc",
                 "saat": datetime.now(TR).strftime("%d.%m.%Y"), "alt": "Kanala giden her kırılım planının gerçek sonucu",
                 "kutular": [("Gönderilen", str(o["gonderilen"]), None), ("Kırılan", str(o["kirilan"]), None),
                             ("K1+ oranı", "—" if o["wr"] is None else f"%{o['wr']}", "up" if (o["wr"] or 0) >= 50 else "dn"),
                             ("Ort. tepe", _fy0(o["ort_tepe"]), "up" if (o["ort_tepe"] or 0) > 0 else None)],
                 "satirlar": sat})
    g = karne_ozet(None, 30)
    kaz, top = [], 0                                        # her hisse: kırılımdan zirveye % ve 250$ ile kazanç
    for r in o["liste"]:
        if r["st"] in ("kırılmadı", "bekliyor", "onaysız") or r.get("tepe_pct") is None:
            continue
        usd = round(planmod.LOT_USD * r["tepe_pct"] / 100)
        top += usd
        zv = max(r.get("tepe") or 0, r.get("zirve") or 0)
        geri = r.get("geri")
        pu = r.get("plan_usd")
        kaz.append(f"{'↩️' if geri else '🟢' if r['tepe_pct'] > 0 and r['st'] != 'sahte' else '🔴'} <b>#{_h(r['sym'])}</b> "
                   f"<code>{fk(r['giris'])}</code> → <code>{fk(zv)}</code> · <b>{_fy0(r['tepe_pct'])}</b> · {'+' if usd >= 0 else ''}{usd}$"
                   + (f" · plan {'+' if (pu or 0) >= 0 else ''}{pu}$" if pu is not None else "")
                   + (" · <i>sonra altına döndü</i>" if geri else ""))
    html = (f"📊 <b>GÜNÜN KIRILIM KARNESİ</b>\n"
            f"Gönderilen {o['gonderilen']} · kırılan {o['kirilan']} · ✅ {o['kazanan']} · ❌ {o['kaybeden']}\n"
            + (("\n<b>Kırılımdan zirveye</b> (her plana 250$)\n" + "\n".join(kaz[:8])
                + (f"\n… ve {len(kaz) - 8} hisse daha (tamamı sitede, Karne sekmesinde)" if len(kaz) > 8 else "")
                + f"\n💰 <b>Zirveden toplam: {'+' if top >= 0 else ''}{top}$</b>"
                + f"\n📏 <b>Plana uysaydın: {'+' if o['plan_top'] >= 0 else ''}{o['plan_top']}$</b> <i>(stop ve hedeflerle, komisyon dahil)</i>\n\n") if kaz else "")
            + (f"Son 30 kırılım: K1+ oranı <b>%{g['wr']}</b> · ortalama zirve {_fy0(g['ort_tepe'])}\n" if g["wr"] is not None else "")
            + ("↩️ = K1'e varamadan kırılım fiyatının altına döndü\n" if any(r.get("geri") for r in o["liste"]) else "")
            + "<i>Zirve = kırılımdan sonraki en yüksek fiyat · kazanan da kaybeden de sayıldı · yatırım tavsiyesi değildir</i>")
    tg.send(html, {"png": png} if png else None, konu="plan", quiet=True)


def radar_gonder():
    """'Ben olsam bunları takip ederdim · ekranda olun': kırılım seviyesine yakın, alıcısı güçlü en iyi 4 hisse."""
    L = []
    for x in radar_listesi(10):
        if x["uzak"] > 4 or (x["spr"] or 0) > SPREAD_MAX or (x.get("ab") is not None and x["ab"] < 45):
            continue
        r_ = scanner.runners.get(x["sym"]) or {}
        n_ = r_.get("news") or {}
        x["haber"] = bool(n_) and r_.get("news_kind") != "kötü"
        x["kat"] = kat_etiket(n_.get("headline", "")) if n_ else ""
        x["gun_pct"] = r_.get("pct_now") if r_.get("pct_now") is not None else r_.get("pct")
        x["skor"] = (x.get("puan") or 0) + (2 if x["haber"] else 0) + ((x.get("ab") or 50) - 50) / 10 - x["uzak"] / 2
        L.append(x)
    L.sort(key=lambda x: -x["skor"])
    L = L[:4]
    if len(L) < 2:
        return False
    sat = [{"sym": x["sym"], "alt": f"{fk(x['giris'])} üstü" + (f" · alım %{x['ab']}" if x.get("ab") is not None else "")
            + (" · haberli" if x["haber"] else ""),
            "sag": f"%{str(round(max(0, x['uzak']), 1)).replace('.', ',')} kaldı", "renk": "gold" if x["uzak"] <= 1 else "acc",
            "cubuk": 1 - min(1, max(0, x["uzak"]) / 4)} for x in L]
    png = _kart({"baslik": "Ekranda Olun", "rozet": "TAKİP LİSTESİ", "renk": "gold", "saat": datetime.now(TR).strftime("%H:%M"),
                 "alt": "Ben olsam şu an bu hisseleri takip ederdim", "satirlar": sat,
                 "not_": "Kırılım = direncin üstünde mum kapanışı + 2× hacim · yatırım tavsiyesi değildir"})
    out = [f"👀 <b>BEN OLSAM BUNLARI TAKİP EDERDİM</b> · {datetime.now(TR).strftime('%H:%M')}", ""]
    for x in L:
        out.append(f"✅ <b>#{_h(x['sym'])}</b>" + (f"  <i>{fy(x['gun_pct'])} bugün</i>" if x.get("gun_pct") is not None else ""))
        out.append(f"🟢 LONG: <code>{fk(x['giris'])}</code> üzeri · %{str(round(max(0, x['uzak']), 1)).replace('.', ',')} kaldı")
        out.append(f"🔴 STOP: <code>{fk(x['stop'])}</code> altı")
        neden = []
        if x["haber"]:
            neden.append("📰 " + (trk(x["kat"]) if x.get("kat") else "haberli"))
        if x.get("ab") is not None:
            neden.append(f"📊 alım %{x['ab']}")
        fd_ = float_donus(x["sym"])
        if fd_ and fd_ >= 0.5:
            neden.append(f"🔄 float {str(fd_).replace('.', ',')}× döndü")
        if x.get("tur"):
            neden.append("📐 " + x["tur"])
        if neden:
            out.append("<i>" + _h(" · ".join(neden)) + "</i>")
        out.append("")
    if piyasa_satir():
        out.append(piyasa_satir())
    out += ["🚀 <b>EKRANDA OLUN!</b> Kırılım gelince grafikli mesaj gelecek.",
            "⏱ Kırılım gelmeden girmeyin; seviyenin üstünde mum kapanışı + hacim bekleyin.",
            "<i>Yatırım tavsiyesi değildir</i>"]
    tg.send("\n".join(out), {"png": png} if png else None, konu="plan", quiet=False)
    return True


def ders_gonder():
    KR = kural_karnesi(7)
    if KR:
        sat = [{"sym": x["kural"][:26], "hash": False, "alt": f"{x['kaz']} kazanan · {x['kay']} kaybeden", "sag": f"%{x['wr']}",
                "renk": "up" if x["wr"] >= 50 else "dn", "cubuk": x["wr"] / 100} for x in KR[:10]]
        png = _kart({"baslik": "Haftalık Kural Karnesi", "rozet": "ÖĞRENME", "renk": "vio",
                     "saat": datetime.now(TR).strftime("%d.%m.%Y"), "alt": "Hangi kural kazandırdı, hangisi kaybettirdi",
                     "satirlar": sat})
        en_i = max(KR, key=lambda x: (x["wr"], x["kaz"]))
        en_k = min(KR, key=lambda x: (x["wr"], -x["kay"]))
        tg.send("🧠 <b>HAFTALIK KURAL KARNESİ</b>\n" + "\n".join(
            f"{'✅' if x['wr'] >= 50 else '❌'} {_h(x['kural'])}: {x['kaz']}/{x['kaz'] + x['kay']} (%{x['wr']})" for x in KR[:8])
            + f"\n\n💡 En çok kazandıran: <b>{_h(en_i['kural'])}</b> · en çok kaybettiren: <b>{_h(en_k['kural'])}</b>",
            {"png": png} if png else None, konu="plan", quiet=True)
    D = ders_listesi(7)
    if not D:
        return
    sec = [x for x in D if x["iyi"]][:1] + [x for x in D if not x["iyi"]][:1]
    for x in sec:
        r = next((q for q in KK["kayit"] if q["id"] == x["id"]), None)
        p = _plan_bul(x["id"], x["sym"])
        ch = plan_grafik_ch(p, durum="k1" if x["iyi"] else "sahte") if p else None
        html = ((f"📚 <b>HAFTANIN DERSİ · {'✅ İYİ ÖRNEK' if x['iyi'] else '❌ KÖTÜ ÖRNEK'} · #{_h(x['sym'])}</b>\n")
                + "\n".join("• " + _h(n) for n in x["neden"]) + f"\n\n💡 <b>{_h(x['ders'])}</b>")
        tg.send(html, ch, sym=x["sym"], konu="plan", quiet=True)


def cizgi_gonder(c_, px):
    """Kullanıcının çizdiği çizgi kırıldı: sadece sahibine (kanala gitmez) + telefon bildirimi."""
    html = (f"✏️ <b>SENİN ÇİZGİN KIRILDI · #{_h(c_['sym'])}</b>\n<code>{fk(c_['fiyat'])}</code> üstüne çıktı · şimdi <code>{fk(px)}</code>\n"
            "<i>Onay için çizginin üstünde 1 dk mum kapanışını ve 2× hacmi bekle.</i>")
    if tg.ok and KK.get("sahip"):
        tg.send(html, None, sym=c_["sym"], chat=KK["sahip"], konu="plan", quiet=False)
    try:
        push.notify(f"✏️ {c_['sym']} çizgin kırıldı", f"{fk(c_['fiyat'])} üstü · şimdi {fk(px)}", tag="cizgi", url="/")
    except Exception:
        pass


def _plan_sonuc(r):
    """Plana uysaydın: 250$, üçte biri K1/K2/K3'te satılır, K1'den sonra stop girişe çekilir. Satış başına komisyon düşülür."""
    if not r.get("kt") or r["st"] in ("bekliyor", "kırılmadı", "onaysız"):
        return None
    g, hed, k = r["giris"], [h for h in (r.get("hed") or []) if h][:3], min(r.get("k") or 0, 3)
    if not g:
        return None
    if r["st"] == "sahte" or (r["st"] == "stop" and k == 0):
        pct, satis = (r["stop"] / g - 1) * 100 if r.get("stop") else 0.0, 1
    elif k >= 2 and len(hed) >= 2:                        # 🏃 K1 ve K2'de üçte bir; son üçte bir izleyen stopla
        son = r.get("kos_cik") or (fiyat(r["sym"]) if r["gun"] == _gun_et() else r.get("kap") or r.get("son_px"))
        ex = max(0.0, (son / g - 1) * 100) if son else (hed[1] / g - 1) * 100
        parca = [(hed[0] / g - 1) * 100, (hed[1] / g - 1) * 100, ex]
        pct, satis = sum(parca) / 3, 3
    else:
        parca = [(hed[i] / g - 1) * 100 for i in range(min(k, len(hed)))]
        kalan = 3 - len(parca)
        if kalan:
            if r["st"] == "stop":
                ex = 0.0
            else:
                son = fiyat(r["sym"]) if r["gun"] == _gun_et() else r.get("kap")
                ex = (son / g - 1) * 100 if son else 0.0
                if k >= 1:
                    ex = max(0.0, ex)
            parca += [ex] * kalan
        pct, satis = sum(parca) / 3, len([1 for _ in range(min(k, len(hed)))]) + (1 if kalan else 0)
    usd = planmod.LOT_USD * pct / 100 - KOMISYON * satis
    return round(pct, 1), round(usd)


def alarm_gonder(al, px):
    ok = "⬆️ üstüne çıktı" if al["yon"] == "ust" else "⬇️ altına indi"
    html = (f"🔔 <b>FİYAT ALARMI · #{_h(al['sym'])}</b>\n<code>{fk(al['fiyat'])}</code> {ok} · şimdi <code>{fk(px)}</code>\n"
            + (f"{spread_satir(al['sym'])}\n" if spread_satir(al["sym"]) else "")
            + "<i>Giriş için seviyenin üstünde 1 dk mum kapanışını ve 2× hacmi bekleyin.</i>")
    v = {"sym": al["sym"], "giris": al["fiyat"], "stop": None, "hedefler": [], "durum": "ilerleme" if al["yon"] == "ust" else "bozuldu",
         "baslik": f"Fiyat alarmı · {fp_(al['fiyat'])}", "alt": "alarm", "neden": None, "haber": None, "t_sig": None, "tf": "5 dk"}
    if tg.ok:
        tg.send(html, {"sym": al["sym"], "v4": v}, sym=al["sym"], chat=os.getenv("TG_SAHIP") or None, konu="plan", quiet=False)
    try:
        push.notify(f"🔔 {al['sym']} {fk(al['fiyat'])} {ok}", f"Şimdi {fk(px)}", tag="alarm", url="/")
    except Exception:
        pass


def sahip_chat():
    return os.getenv("TG_SAHIP") or KK.get("sahip") or ""


SAGLIK = {"plan": {}, "uyari": {}, "acik": set(), "rapor": None, "basla_tg": 0}
FINN = {"durum": "kapalı (FINNHUB_KEY yok)" if not os.getenv("FINNHUB_KEY") else "başlıyor", "abone": set(), "son": 0.0}
KRT = {"running": False, "istek": 0, "t": 0, "sonuc": None, "prog": "", "hata": ""}


def _sahip_gonder(html, png=None):
    ch = sahip_chat()
    if ch and tg.ok:
        tg.send(html, {"png": png} if png else None, chat=ch, konu="saglik", quiet=False)


def saglik_satirlari():
    now = time.time()
    son_canli = max((v.get("t") or 0 for v in store.live.values()), default=0)
    son_canli = max(son_canli, FINN["son"])
    gun = _gun_et()
    dun = sorted(k for k in SAGLIK["plan"] if k < gun)[-1:] or [None]
    o = karne_ozet(dun[0]) if dun[0] else None
    bas_bugun = sum(1 for t in backup.data.get("starts", []) if t >= time.time() - 86400)
    _yd = (time.time() - backup.last_ok) / 60 if backup.last_ok else None
    return [f"🏷️ Sürüm: {SURUM}",
            (f"{'✅' if _yd is not None and _yd < 120 else '⚠️'} Yedek: "
             + (f"son {int(_yd)} dk önce" if _yd is not None else "henüz alınamadı") + f" · {backup.status}") if backup.enabled
            else "⚠️ Yedek kapalı (GH_TOKEN yok)",
            f"{'✅' if state.iex == 'bağlı' else '⚠️'} Alpaca IEX: {state.iex} · {len(akis_semboller())} hisse canlı",
            f"{'✅' if FINN['durum'] == 'bağlı' else '➖'} Finnhub: {FINN['durum']}" + (f" · {len(FINN['abone'])} hisse" if FINN["abone"] else ""),
            f"{'✅' if not state.sip_err else '⚠️'} Öncesi/sonrası hacim: " + (f"SIP hata ({state.sip_err[:50]})" if state.sip_err else
                f"SIP ✓ ({state.sip_n} mum)" if state.sip_last else "SIP bekleniyor") + f" · Finnhub {len(FVOL)} hisse",
            f"{'✅' if now - state.yahoo_ok < 600 else '⚠️'} Mum verisi: son {int((now - state.yahoo_ok) // 60) if state.yahoo_ok else '—'} dk önce"
            + (f" ({state.yahoo_err[:60]})" if state.yahoo_err and now - state.yahoo_ok > 600 else ""),
            f"⚡ Son canlı işlem: {int((now - son_canli) // 60) if son_canli else '—'} dk önce",
            f"🚀 Ani yükseliş: bugün {(backup.data.get('ani') or {}).get('n', 0) if (backup.data.get('ani') or {}).get('gun') == _gun_et() else 0} alarm"
            + (f" · son {ANI['son']}" if ANI["son"] else "") + f" · TradingView {ANI['tv']} · {len(ANI_IZ)} hisse izleniyor",
            f"🔔 Açılış listesi: {', '.join(ACILIS['liste']) or ('bugün aday yok' if ACILIS['gun'] == _gun_et() else 'TR açılıştan 5 dk önce')}",
            f"⏱ Canlı onay: {CANLI_ONAY['n']} kez" + (f" · son {CANLI_ONAY['son']}" if CANLI_ONAY["son"] else ""),
            (f"⚡ Hızlı keşif: {HIZLI['n']} aday baktı · son eklenen {', '.join(HIZLI['eklenen'][-3:]) or '—'}" if HIZLI["t"] else "⚡ Hızlı keşif: öncesi/sonrası seansta çalışır"),
            f"📋 Koşan {len(scanner.runners)} · kırılım izleme {len(IZLE)} · aktif plan {len(PLAN.planlar)} · TradingView: {scanner.tv_status}",
            (f"📐 Dün: {o['gonderilen']} plan kanala gitti · {o['kirilan']} kırıldı · K1+ %{o['wr']}" if o and o["wr"] is not None
             else f"📐 Dün: {o['gonderilen']} plan kanala gitti" if o else "📐 Dün: kayıt yok"),
            f"⏸ Halt takibi: {HALT['durum']} · bugün {HALT['n']} · 🎬 video {VIDEO['n']}/{VIDEO_GUNLUK}",
            f"💾 Bellek {bellek_mb()}/512 MB · son 24 saatte {bas_bugun} kez başladı" + (f" · ⚠️ Yahoo yedeğe düştü {_YH['yedek']} kez ({_YH['tur'] or '—'}, son hata: {_YH['son'] or '—'})" if _YH["yedek"] else f" · Yahoo: {_YH['tur'] or '—'}"),
            f"🧪 Kural testi: " + (f"{datetime.fromtimestamp(KRT['t'], TR).strftime('%d.%m')} · {KRT['sonuc']['varyant'][0]['ad']}"
                                   f" K1+ %{KRT['sonuc']['varyant'][0]['wr']}" if KRT.get("sonuc") and KRT["sonuc"].get("varyant") else "henüz yok")]


def _uyari(tur, var, metin, duzeldi):
    """Sorun başlayınca (saatte en fazla bir) uyar, düzelince bir kez haber ver."""
    now = time.time()
    if var:
        if now - SAGLIK["uyari"].get(tur, 0) >= 3600:
            SAGLIK["uyari"][tur] = now
            SAGLIK["acik"].add(tur)
            _sahip_gonder("⚠️ <b>BOT SAĞLIK UYARISI</b>\n" + metin)
    elif tur in SAGLIK["acik"]:
        SAGLIK["acik"].discard(tur)
        SAGLIK["uyari"].pop(tur, None)
        _sahip_gonder("✅ " + duzeldi)


async def saglik_loop():
    """Sahibe özel: açılışta yeniden başlama bildirimi, her iş günü 09:00 ET sağlık raporu, sorun uyarıları."""
    await asyncio.sleep(120)
    if sahip_chat() and tg.ok:
        bas = sum(1 for t in backup.data.get("starts", []) if t >= time.time() - 86400)
        _sahip_gonder(f"🔄 <b>Bot yeniden başladı</b> · bellek {bellek_mb()} MB · son 24 saatte {bas}. başlama"
                      + ("\n⚠️ Çok sık başlıyor: bellek taşıyor olabilir (Render'da MEM_DAYS=2 olmalı)" if bas >= 4 else ""))
    while True:
        await asyncio.sleep(60)
        try:
            if not sahip_chat() or not tg.ok:
                continue
            n = datetime.now(ET)
            ses = cal.session(time.time())
            gun = str(n.date())
            if n.weekday() < 5 and n.hour == 9 and n.minute < 10 and SAGLIK["rapor"] != gun:
                SAGLIK["rapor"] = gun
                _sahip_gonder("🩺 <b>GÜNLÜK SAĞLIK RAPORU</b>\n" + "\n".join(saglik_satirlari()))
            if ses in ("pre", "regular"):
                now = time.time()
                son = max((v.get("t") or 0 for v in store.live.values()), default=0)
                son = max(son, FINN["son"])
                _uyari("veri", son and now - son > 900, f"15 dakikadır hiç canlı işlem gelmiyor (IEX: {state.iex}).",
                       "Canlı veri tekrar akıyor.")
                _uyari("mum", state.yahoo_ok and now - state.yahoo_ok > 900,
                       f"15 dakikadır mum verisi güncellenmiyor: {state.yahoo_err[:80] or 'bilinmeyen hata'}", "Mum verisi tekrar geliyor.")
                acik_dk = (n.hour * 60 + n.minute) - 570
                _uyari("plan", ses == "regular" and acik_dk >= 120 and not SAGLIK["plan"].get(gun),
                       "Açılıştan 2 saat geçti, bugün hiç kırılım planı kurulmadı. Hisse sayfasında 'Neden mesaj gelmedi?' ile bak.",
                       "Kırılım planları tekrar kuruluyor.")
            _uyari("bellek", bellek_mb() > BELLEK_SINIR + 60, f"Bellek {bellek_mb()} MB (sınır 512): yakında yeniden başlayabilir.",
                   "Bellek normale döndü.")
        except Exception as e:
            log.warning("Sağlık kontrolü hatası: %s", e)


# ------------------------------------------------------------------ ani yükseliş alarmı
ANI_PCT = float(os.getenv("ANI_PCT", "5"))          # 3 dk içinde en az % yükseliş
ANI_KAT = float(os.getenv("ANI_KAT", "5"))          # hacim hızı önceki 20 dk'nın en az bu katı
ANI_DV = float(os.getenv("ANI_DV", "50000"))        # pencerede en az bu kadar $ işlem
ANI_GUNLUK = int(os.getenv("ANI_GUNLUK", "14"))     # günde en fazla alarm (0 = kapalı)
ANI_PRE = int(os.getenv("ANI_PRE", "4"))             # seans başına ayrı hak: gündüz dolan hak geceyi yemesin
ANI_REG = int(os.getenv("ANI_REG", "6"))
ANI_POST = int(os.getenv("ANI_POST", "4"))
FCUM = {}                                           # sym -> Finnhub birikimli hacim (adet)
ANI_IZ = {}                                         # (kaynak, sym) -> [(t, fiyat, birikimli hacim)] son 25 dk
ANI = {"tv": "başlıyor", "tv_t": 0, "son": ""}


async def ani_tv_tara(c, ses):
    """TradingView: seansın en çok yükselenleri (gün içi değişim ≥ %3) — fiyat + birikimli hacim (30 sn'de bir)."""
    k = {"pre": "premarket_", "post": "postmarket_"}.get(ses, "")
    ch, px, vol = (f"{k}change", f"{k}close", f"{k}volume") if k else ("change", "close", "volume")
    body = {"markets": ["america"], "symbols": {"query": {"types": []}, "tickers": []}, "options": {"lang": "en"},
            "columns": ["name", ch, px, vol, "type"],
            "filter": [{"left": "type", "operation": "in_range", "right": ["stock", "dr"]},
                       {"left": "exchange", "operation": "in_range", "right": ["NASDAQ", "NYSE", "AMEX"]},
                       {"left": px, "operation": "greater", "right": planmod.MIN_FIYAT},
                       {"left": vol, "operation": "greater", "right": 20000},
                       {"left": ch, "operation": "greater", "right": 3}],
            "sort": {"sortBy": ch, "sortOrder": "desc"}, "range": [0, 150]}
    r = await c.post("https://scanner.tradingview.com/america/scan", json=body, headers={
        "User-Agent": "Mozilla/5.0", "Origin": "https://www.tradingview.com", "Referer": "https://www.tradingview.com/"})
    r.raise_for_status()
    out = []
    for row in (r.json() or {}).get("data") or []:
        d = row.get("d") or []
        try:
            sym = str(d[0] or "").upper()
            if sym and float(d[2] or 0) > 0:
                out.append((sym, float(d[1] or 0), float(d[2]), float(d[3] or 0)))
        except (TypeError, ValueError):
            continue
    return out


RADAR_KAT = float(os.getenv("RADAR_KAT", "50"))       # 📡 hacim radarı: dakikalık hacim hızı önceki 20 dk'nın ≥ 50 katı
RADAR_PCT = float(os.getenv("RADAR_PCT", "3"))        # ve fiyat ≥ +%3
RADAR_DV = float(os.getenv("RADAR_DV", "20000"))      # ve ≥ 20 bin $ işlem


def _radar(L, once, t0, p0, v0, t1, p1, v1, pct, dv, now):
    """Hacim radarı: fiyat henüz az yükselmişken hacim patlaması (seans dışında en erken uyarı)."""
    if pct < RADAR_PCT or dv < RADAR_DV or t1 <= t0:
        return None
    hiz = max(0.0, v1 - v0) / max(30.0, t1 - t0)
    if once:
        ta, pa, va = once[0]
        hiz_once = max(0.0, v0 - va) / max(60.0, t0 - ta)
        kat = hiz / hiz_once if hiz_once > 0 else 999.0
    elif L[0][0] > now - 300 and cal.session(now) in ("pre", "post"):
        kat = 999.0                                    # listeye yeni düştü (önceden hacimsiz/yatay): seans dışında patlama
    else:
        return None
    if kat < RADAR_KAT:
        return None
    return {"pct": round(pct, 1), "dv": dv, "kat": kat, "dk": max(1, round((t1 - t0) / 60)), "px": p1,
            "tepe": max(x[1] for x in L if x[0] >= now - 180), "radar": 1}


def _ani_kontrol(key, now):
    """Son 3 dk'da ≥ ANI_PCT yükseliş + hacim hızı önceki 20 dk'nın ≥ ANI_KAT katı (+ en az ANI_DV $)."""
    L = ANI_IZ.get(key) or []
    if len(L) < 2:
        return None
    t1, p1, v1 = L[-1]
    pen = [x for x in L if x[0] >= now - 180]
    if len(pen) < 2:
        return None
    t0, p0, v0 = min(pen, key=lambda x: x[1])                # pencerenin dibi
    if t0 >= t1 or p0 <= 0:
        return None
    pct = (p1 / p0 - 1) * 100
    dv = max(0.0, v1 - v0) * p1
    once = [x for x in L if now - 1500 <= x[0] < t0 - 60]
    radar = _radar(L, once, t0, p0, v0, t1, p1, v1, pct, dv, now)
    if radar:
        return radar
    if pct < ANI_PCT or dv < ANI_DV:
        return None
    kat = None
    if once:
        ta, pa, va = once[0]
        hiz_once = max(0.0, v0 - va) / max(60.0, t0 - ta)
        hiz = max(0.0, v1 - v0) / max(30.0, t1 - t0)
        kat = hiz / hiz_once if hiz_once > 0 else 99.0
        if kat < ANI_KAT:
            return None
    tepe = max(x[1] for x in pen)
    return {"pct": round(pct, 1), "dv": dv, "kat": kat, "dk": max(1, round((t1 - t0) / 60)), "px": p1, "tepe": tepe}


async def ani_alarm(c, sym, a, gun_pct=None):
    G = backup.data.setdefault("ani", {})
    gun = _gun_et()
    if G.get("gun") != gun:
        G.clear()
        G.update(gun=gun, n=0, son={})
    ses_ = cal.session(time.time())
    hak = {"pre": ANI_PRE, "regular": ANI_REG, "post": ANI_POST}.get(ses_, 0)
    ns = G.setdefault("ns", {})
    if G["n"] >= ANI_GUNLUK or ns.get(ses_, 0) >= hak or time.time() - G["son"].get(sym, 0) < 1800:
        return
    if sym in planmod.HARIC or sym in SYMBOLS or sustur_mu(sym) or a["px"] < planmod.MIN_FIYAT or a["px"] > PLAN_MAX_FIYAT > 0:
        return
    if hak - ns.get(ses_, 0) <= 2:                    # son 2 hak: sadece haberli / güçlü katalizörlü hisseye
        try:
            kat_ = katalizor(sym)
        except Exception:
            kat_ = {"puan": 0}
        if not ((scanner.runners.get(sym) or {}).get("news") or kat_["puan"] >= 10):
            return
    if (spread_yuzde(sym) or 0) > 3:
        return
    G["son"][sym] = time.time()
    G["n"] += 1
    ns[ses_] = ns.get(ses_, 0) + 1
    lvl = planmod.guzel(max(a["tepe"], a["px"]) * 1.002)
    try:
        ensure_sym(sym)
        await scanner._add(c, sym, gun_pct if gun_pct is not None else a["pct"], a["px"], "ani yükseliş")
    except Exception as e:
        log.debug("Ani yükseliş listeye eklenemedi %s: %s", sym, e)
    if sym not in PLAN.planlar:
        PLAN.liste_ekle(sym, lvl, neden="ani yükseliş")
    try:
        erken_ekle(sym, a["px"], bool(((scanner.runners.get(sym) or {}).get("news") or {}).get("headline")), gun_pct)
    except Exception as e:
        log.debug("Erken giriş kaydı %s: %s", sym, e)
    kat = (f" · hacim {a['kat']:.0f}x" if a["kat"] < 50 else " · hacim 50x+") if a.get("kat") else f" · {a['dv'] / 1e3:.0f}K$ işlem"
    n_ = ((scanner.runners.get(sym) or {}).get("news") or {}).get("headline")
    html = ((f"📡 <b>#{_h(sym)} hacim patlaması</b> · {a['dk']} dk'da +%{str(a['pct']).replace('.', ',')}{kat}\n") if a.get("radar") else
            f"🚀 <b>#{_h(sym)} ani yükseliş</b> · {a['dk']} dk'da +%{str(a['pct']).replace('.', ',')}{kat}\n"
            f"Şimdi <b>{fk(a['px'])}</b> · kırılım seviyesi <b>{fk(lvl)}</b>\n"
            + (f"📰 {_h(tr_or(n_)[:90])}\n" if n_ else "")
            + "<i>Üstünde hacimli kapanış gelirse ✅ KIRDI mesajı gelir · kovalamayın</i>")
    ANI["son"] = f"{sym} {datetime.now(TR).strftime('%H:%M')}"
    if tg.ok and KANAL_MOD == "onay":
        tg.send(html, None, key=f"ani:{gun}:{sym}:{G['n']}", sym=sym, konu="ani", quiet=False)
    log.info("Ani yükseliş: %s %+.1f%% (%s dk)", sym, a["pct"], a["dk"])
    backup.dirty = True


async def ani_loop():
    """Her 10 sn: Finnhub'ın canlı dinlediği hisseler; her 30 sn: TradingView yükselenler. Ani sıçrama → kanala alarm + plan."""
    if ANI_GUNLUK <= 0:
        return
    await asyncio.sleep(120)
    async with httpx.AsyncClient(timeout=15) as c:
        while True:
            await asyncio.sleep(10)
            try:
                now = time.time()
                ses = cal.session(now)
                if ses == "closed":
                    continue
                guncel = []
                if now - ANI["tv_t"] >= 30:
                    ANI["tv_t"] = now
                    try:
                        for sym, ch, px, vol in await ani_tv_tara(c, ses):
                            ANI_IZ.setdefault(("tv", sym), []).append((now, px, vol))
                            guncel.append((("tv", sym), ch))
                        ANI["tv"] = "çalışıyor"
                    except Exception as e:
                        ANI["tv"] = f"hata: {str(e)[:40]}"
                for sym, c1 in list(CANLI1.items()):
                    if not c1 or sym not in FCUM:
                        continue
                    px = c1[max(c1)][3]
                    ANI_IZ.setdefault(("fh", sym), []).append((now, px, FCUM[sym]))
                    guncel.append((("fh", sym), None))
                for key, ch in guncel:
                    L = ANI_IZ[key]
                    while L and L[0][0] < now - 1500:
                        L.pop(0)
                    a = _ani_kontrol(key, now)
                    if a:
                        await ani_alarm(c, key[1], a, ch)
                for k_ in [k_ for k_, L in ANI_IZ.items() if not L or L[-1][0] < now - 1500]:
                    del ANI_IZ[k_]
            except Exception as e:
                log.warning("Ani yükseliş hatası: %s", e)


ACILIS_N = int(os.getenv("ACILIS_N", "3"))                # açılış listesindeki en fazla hisse (0 = kapalı)
ACILIS = {"gun": "", "liste": []}


def acilis_adaylari():
    """Öncesi seansta güçlü: haberliyse ≥ +%10 ve ≥ 1 M$; habersizse (ücretsiz kaynaklar haberi sık kaçırıyor) ≥ +%20 ve
    ≥ 2 M$. Tepesine %10 yakın, offering yok. Sıra: hacim (haberli olan 1,5 kat sayılır)."""
    out = []
    gun = datetime.now(ET).date()
    for sym, r_ in list(scanner.runners.items()):
        if sym in SYMBOLS or sym in planmod.HARIC:
            continue
        haber = bool((r_ or {}).get("news"))
        if ((r_.get("sec") or {}).get("kind")) == "seyreltme":
            continue
        bs = store.bars.get(sym) or {}
        pre = [(t, b) for t, b in bs.items() if datetime.fromtimestamp(t, ET).date() == gun and cal.session(t) == "pre"]
        if len(pre) < 20:
            continue
        pmh = max(b[1] for _, b in pre)
        dv = sum((b[4] or 0) * b[3] for _, b in pre)
        px = fiyat(sym) or pre[-1][1][3]
        pc = (summary(sym) or {}).get("pc")
        pct = r_.get("pct_now") if r_.get("pct_now") is not None else r_.get("pct")
        min_pct, min_dv = (10, 1_000_000) if haber else (20, 2_000_000)
        if not px or px < planmod.MIN_FIYAT or (pct or 0) < min_pct or dv < min_dv or px < pmh * 0.90 or px >= pmh:
            continue
        out.append({"sym": sym, "pmh": round(pmh, 4), "px": px, "pct": pct, "dv": dv, "pc": pc, "haber": haber})
    out.sort(key=lambda a: -a["dv"] * (1.5 if a["haber"] else 1))
    return out


async def acilis_loop():
    """Normal seanstan 5 dk önce (09:25 ET): en güçlü haberli öncesi seans hisseleri açılış hamlesi planına alınır."""
    await asyncio.sleep(60)
    while True:
        await asyncio.sleep(20)
        try:
            n = datetime.now(ET)
            gun = str(n.date())
            if ACILIS_N <= 0 or ACILIS["gun"] == gun or cal.session(time.time()) != "pre" or not (n.hour == 9 and 25 <= n.minute < 30):
                continue
            ACILIS["gun"] = gun
            L = acilis_adaylari()[:ACILIS_N]
            ACILIS["liste"] = [a["sym"] for a in L]
            for a in L:
                if a["sym"] in PLAN.planlar:
                    PLAN._bitir(PLAN.planlar[a["sym"]], "iptal", "açılış hamlesi planıyla değişti")
                PLAN.acilis_ekle(a["sym"], a["pmh"])
            log.info("Açılış listesi: %s", ACILIS["liste"])
        except Exception as e:
            log.warning("Açılış listesi hatası: %s", e)


CANLI1 = {}   # sym -> {dakika: [a, y, d, k, hacim]} Finnhub işlemlerinden canlı 1 dk mumlar (son 10 dk)
CANLI_ONAY = {"n": 0, "son": ""}


async def canli_onay_loop():
    """Kırılım onayını Yahoo'yu (60–90 sn gecikme) beklemeden ver: bekleyen planı olan hissede dakika kapanır kapanmaz
    Finnhub'dan kurulan canlı mum yazılır ve sinyal motoru hemen çalıştırılır (bütün filtreler aynı). Yahoo mumu
    sonra gelince onun üstüne yazar. Ayar: CANLI_ONAY=0 kapatır."""
    if os.getenv("CANLI_ONAY", "1") == "0":
        return
    await asyncio.sleep(120)
    while True:
        await asyncio.sleep(3)
        try:
            now = time.time()
            if cal.session(now) == "closed":
                continue
            son_tam = int((now - 4) // 60 * 60) - 60          # kapanmış son dakika (4 sn geç gelen işlemler için)
            for sym, p in list(PLAN.planlar.items()):
                if p.get("st") != "bekliyor":
                    continue
                c1 = CANLI1.get(sym)
                bars = store.bars.get(sym)
                if not c1 or bars is None or son_tam not in c1:
                    continue
                son_bak = engine.last_eval.get(sym)
                if son_bak is None or son_bak >= son_tam:
                    continue
                if c1[son_tam][1] < p["giris"]:                # dakikanın tepesi seviyeye bile ulaşmadı: acele yok
                    continue
                yaz = 0
                for T in sorted(t_ for t_ in c1 if son_bak < t_ <= son_tam):
                    eski = bars.get(T)
                    if eski is not None and eski[5] == "yahoo":
                        continue
                    a, y, d, k, v = c1[T]
                    xv = store.xvol.get(sym, {}).get(T)
                    bars[T] = [a, y, d, k, max(v, xv or 0), "yahoo"]
                    store.ver[sym] = store.ver.get(sym, 0) + 1
                    yaz += 1
                if not yaz:
                    continue
                before = len(engine.signals)
                engine.process(sym, son_tam + 60, now)
                CANLI_ONAY["n"] += 1
                CANLI_ONAY["son"] = f"{sym} {datetime.fromtimestamp(now, TR).strftime('%H:%M:%S')}"
                if len(engine.signals) > before:
                    log.info("Canlı onay: %s yeni sinyal (Yahoo beklenmeden)", sym)
        except Exception as e:
            log.debug("Canlı onay hatası: %s", e)


FVOL = {}   # sym -> {dakika: hacim} öncesi/sonrası seans, Finnhub (tüm borsalar)


def fvol_yaz():
    """Finnhub dakikalık hacmini mumlara yaz (Yahoo bu saatlerde 0 verir, IEX 08:00 ET'den önce boş)."""
    cut = time.time() - 240
    for s_, m_ in list(FVOL.items()):
        if m_:
            store.set_xvol(s_, dict(m_))
        for k_ in [k_ for k_ in m_ if k_ < cut]:
            del m_[k_]
        if not m_:
            FVOL.pop(s_, None)


async def finnhub_loop():
    """Ücretsiz Finnhub websocket: IEX'in 30 hisse sınırının ötesindeki 50 hisse daha (alım/satım akışı ve canlı fiyat)."""
    key = os.getenv("FINNHUB_KEY", "")
    if not key:
        return
    geri = 5
    while True:
        try:
            async with websockets.connect(f"wss://ws.finnhub.io?token={key}", ping_interval=20, max_size=2 ** 22) as ws:
                FINN["durum"] = "bağlı"
                FINN["abone"] = set()
                geri = 5

                async def abone():
                    while True:
                        ext = cal.session(time.time()) in ("pre", "post")      # IEX bu saatlerde neredeyse boş
                        L_ = akis_semboller(tum=True)
                        if ext:                                                # önce planlar ve koşanlar (ana liste sonra)
                            run_ = [k for k, _ in sorted(scanner.runners.items(), key=lambda kv: -((kv[1] or {}).get("pct") or 0))]
                            L_ = list(dict.fromkeys(list(PLAN.planlar) + run_ + list(IZLE) + L_))
                        if not ext:                                            # normal seansta da önce aktif planlar (canlı onay için tam hacim)
                            L_ = list(dict.fromkeys(list(PLAN.planlar) + L_[IEX_MAX:]))
                        yeni = set(L_[:50])
                        fvol_yaz()
                        for x in FINN["abone"] - yeni:
                            await ws.send(json.dumps({"type": "unsubscribe", "symbol": x}))
                        for x in yeni - FINN["abone"]:
                            await ws.send(json.dumps({"type": "subscribe", "symbol": x}))
                        FINN["abone"] = yeni
                        await asyncio.sleep(60)
                g_ = asyncio.create_task(abone())
                try:
                    async for raw in ws:
                        m = json.loads(raw)
                        if m.get("type") == "trade":
                            ext = cal.session(time.time()) in ("pre", "post")
                            for d in m.get("data") or []:
                                s_, p_, v_, t_ = d.get("s"), float(d.get("p") or 0), float(d.get("v") or 0), (d.get("t") or 0) / 1000
                                akis_islem(s_, p_, v_, t_)
                                if s_:
                                    FCUM[s_] = FCUM.get(s_, 0.0) + v_
                                if s_ and p_ > 0:
                                    c1 = CANLI1.setdefault(s_, {})
                                    k1 = int(t_ // 60 * 60)
                                    b1 = c1.get(k1)
                                    if b1 is None:
                                        c1[k1] = [p_, p_, p_, p_, v_]
                                        for o_ in [o_ for o_ in c1 if o_ < k1 - 600]:
                                            del c1[o_]
                                    else:
                                        b1[1], b1[2], b1[3], b1[4] = max(b1[1], p_), min(b1[2], p_), p_, b1[4] + v_
                                if ext and s_ and p_ > 0:
                                    store.on_trade(s_, p_, t_)                     # canlı fiyat (IEX kapalıyken)
                                    m_ = FVOL.setdefault(s_, {})
                                    k_ = int(t_ // 60 * 60)
                                    m_[k_] = m_.get(k_, 0.0) + v_
                            FINN["son"] = time.time()
                            if time.time() - FINN.get("fv", 0) > 20:
                                FINN["fv"] = time.time()
                                fvol_yaz()
                        elif m.get("type") == "error":
                            FINN["durum"] = f"hata: {str(m.get('msg'))[:60]}"
                finally:
                    g_.cancel()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            FINN["durum"] = f"koptu: {str(e)[:60]}"
        await asyncio.sleep(geri)
        geri = min(300, geri * 2)


async def krt_run(n_days=10):
    KRT.update(running=True, prog="başlıyor…", hata="")

    def prog(i, n, sym=""):
        KRT["prog"] = sym if not n else f"{i}/{n} hisse-gün · {sym}"

    try:
        r = await asyncio.to_thread(geriye.kural_test, ALPACA_KEY, ALPACA_SECRET, n_days, ET, prog,
                                    lambda: cal.session(time.time()) == "regular")
        if r.get("hata"):
            KRT["hata"] = r["hata"]
        else:
            KRT.update(sonuc=r, t=int(time.time()))
            backup.data["krt"] = {"sonuc": r, "t": KRT["t"]}
            backup.dirty = True
            krt_gonder()
        bellek_bosalt()
    except Exception as e:
        KRT["hata"] = str(e)[:160]
        log.warning("Kural testi hatası: %s", e)
    KRT.update(running=False, prog="", istek=0)


def krt_gonder():
    r = KRT.get("sonuc") or {}
    V = [v for v in r.get("varyant") or [] if v["n"]]
    if not V:
        return
    en = max(V, key=lambda v: (v["avg"] or -9, v["n"]))
    kisa = {"Şu anki kurallar (1 dk kapanış · 2× hacim)": "Şu anki kurallar", "Uyarlanır (hızlı piyasada 1 dk)": "Uyarlanır", "Tükenme / düşen tepe filtresi kapalı": "Filtreler kapalı"}
    sat = [{"sym": kisa.get(v["ad"], v["ad"])[:22], "hash": False, "alt": f"{v['n']} kırılım · K1+ %{v['wr']}", "sag": f"{(v['avg'] or 0):+.2f}R".replace(".", ","),
            "renk": "up" if (v["avg"] or 0) > 0 else "dn", "cubuk": (v["wr"] or 0) / 100} for v in V]
    png = _kart({"baslik": "Kural Testi", "rozet": "GEÇMİŞ TEST", "renk": "vio", "saat": datetime.now(TR).strftime("%d.%m.%Y"),
                 "alt": f"Son {r.get('gun')} gün · {r.get('aday')} koşan hisse-gün · kuralların seçenekleri", "satirlar": sat,
                 "not_": "R = riske göre kazanç (1R = stop mesafesi) · geçmiş veri · yatırım tavsiyesi değildir"})
    html = (f"🧪 <b>KURAL TESTİ · son {r.get('gun')} gün</b>\n" + "\n".join(
        f"{'✅' if (v['avg'] or 0) > 0 else '❌'} {_h(v['ad'])}: {v['n']} kırılım · K1+ %{v['wr']} · ort. "
        + f"{(v['avg'] or 0):+.2f}R".replace(".", ",")
        for v in V) + f"\n\n💡 En iyi: <b>{_h(en['ad'])}</b>")
    ch = sahip_chat()
    if tg.ok:
        tg.send(html, {"png": png} if png else None, chat=ch or None, konu="plan", quiet=True)


async def krt_loop():
    """Kural testi: istenince ya da her Cumartesi (normal seans dışında, başka test çalışmıyorken)."""
    await asyncio.sleep(300)
    while True:
        await asyncio.sleep(60)
        if KRT["running"] or KT["running"] or BT["running"] or not (ALPACA_KEY and ALPACA_SECRET):
            continue
        if cal.session(time.time()) == "regular":
            continue
        n = datetime.now(ET)
        if KRT["istek"] or (n.weekday() == 5 and time.time() - (KRT["t"] or 0) > 3 * 86400):
            await krt_run(10)


VIDEO = {"gun": None, "n": 0, "plan": set()}
VIDEO_GUNLUK = int(os.getenv("VIDEO_GUNLUK", "4"))


async def video_gonder(p, etiket):
    """Kırılım hedefe ulaşınca 9:16 kısa animasyon (GIF → Telegram'da video): kanala, plan mesajına yanıt."""
    if not gorsel or not tg.ok or not hasattr(gorsel, "kirilim_video"):
        return
    gun = _gun_et()
    if VIDEO["gun"] != gun:
        VIDEO.update(gun=gun, n=0, plan=set())
    if p["id"] in VIDEO["plan"] or VIDEO["n"] >= VIDEO_GUNLUK:
        return
    VIDEO["plan"].add(p["id"])
    VIDEO["n"] += 1
    sym = p["sym"]
    t0 = (p.get("ot") or time.time()) - 50 * 60
    bs = store.bars.get(sym) or {}
    B = [(t, *bs[t][:5]) for t in sorted(bs) if t >= t0]
    if len(B) > 60:                                   # 2 dk mumlar
        B2 = []
        for i in range(0, len(B) - 1, 2):
            a_, b_ = B[i], B[i + 1]
            B2.append((a_[0], a_[1], max(a_[2], b_[2]), min(a_[3], b_[3]), b_[4], a_[5] + b_[5]))
        B = B2
    e_ = p.get("e") or p["giris"]
    px = fiyat(sym) or B[-1][4]
    d_ = {"sym": sym, "giris": p["giris"], "stop": p["stop"], "hedefler": p["hedefler"], "etiket": etiket,
          "sonuc_pct": round((px / e_ - 1) * 100, 1), "alt": f"Kırılım {fp_(p['giris'])} · {p.get('tf', 1)} dk kapanış"}
    try:
        gif = await asyncio.to_thread(gorsel.kirilim_video, B, d_)
    except Exception as e:
        log.warning("Kırılım videosu çizilemedi: %s", e)
        return
    if not gif:
        return
    cap = (f"🎬 <b>#{_h(sym)} {_h(etiket)}</b>\nKırılım <code>{fk(p['giris'])}</code> → şimdi <code>{fk(px)}</code>\n"
           "<i>$ABDBOT · yatırım tavsiyesi değildir</i>")
    data = {"chat_id": str(TG_CHAT), "caption": cap, "parse_mode": "HTML"}
    mid = tg.msg.get(f"k:{p['id']}")
    if mid:
        data.update(reply_to_message_id=str(mid), allow_sending_without_reply="true")
    try:
        async with httpx.AsyncClient(timeout=60) as c:
            r = await c.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendAnimation", data=data,
                             files={"animation": ("kirilim.gif", gif, "image/gif")})
        if r.status_code != 200:
            log.warning("Video gönderilemedi: %s", r.text[:150])
    except Exception as e:
        log.warning("Video gönderilemedi: %s", e)
    del gif
    bellek_bosalt()


HALT = {"gun": None, "aktif": {}, "n": 0, "durum": "—"}
HALT_GUNLUK = 6


async def halt_loop():
    """Nasdaq işlem durdurma (halt) listesi: kanala plan giden ya da koşan hisselerde ⏸ HALT / ▶️ AÇILDI."""
    await asyncio.sleep(90)
    while True:
        await asyncio.sleep(30)
        try:
            ses = cal.session(time.time())
            if ses not in ("pre", "regular", "post") or not tg.ok:
                continue
            gun = _gun_et()
            if HALT["gun"] != gun:
                HALT.update(gun=gun, aktif={}, n=0)
            async with httpx.AsyncClient(timeout=15, headers={"User-Agent": "Mozilla/5.0"}) as c:
                r = await c.get("https://www.nasdaqtrader.com/rss.aspx?feed=tradehalts")
            if r.status_code != 200:
                HALT["durum"] = f"hata {r.status_code}"
                continue
            HALT["durum"] = "çalışıyor"
            ilgili = {s for s, k in KK["tgplan"].items() if k.get("gun") == gun} | set(scanner.runners) | set(PLAN.planlar)
            bugun_us = datetime.now(ET).strftime("%m/%d/%Y")
            for it in re.findall(r"<item>(.*?)</item>", r.text, re.S):
                g = lambda tag: (re.search(rf"<ndaq:{tag}>(.*?)</ndaq:{tag}>", it, re.S) or [None, ""])[1].strip()
                sym, tarih = g("IssueSymbol"), g("HaltDate")
                if not sym or sym not in ilgili or tarih != bugun_us:
                    continue
                anahtar = f"{sym}:{g('HaltTime')}"
                h = HALT["aktif"].get(anahtar)
                devam = g("ResumptionTradeTime")
                if not h:
                    try:                                          # halt kaç dakika önce oldu (ABD saati)
                        hh, mm, ss = [float(x) for x in g("HaltTime").split(":")[:3]]
                        n_ = datetime.now(ET)
                        yas = (n_.hour * 3600 + n_.minute * 60 + n_.second) - (hh * 3600 + mm * 60 + ss)
                    except Exception:
                        yas = 9999
                    if devam or yas > 600 or HALT["n"] >= HALT_GUNLUK:
                        # çoktan açılmış / eski halt (ör. yeniden başlamada listede görülen): sessizce not et
                        HALT["aktif"][anahtar] = {"px": None, "acildi": True, "t": time.time(), "sessiz": True}
                        continue
                    HALT["n"] += 1
                    px = fiyat(sym)
                    HALT["aktif"][anahtar] = h = {"px": px, "acildi": False, "t": time.time()}
                    neden = {"LUDP": "volatilite (LULD) durdurması", "T1": "haber bekleniyor", "T12": "ek bilgi isteniyor",
                             "H10": "SEC askıya aldı", "M": "volatilite durdurması"}.get(g("ReasonCode"), g("ReasonCode"))
                    tgk = KK["tgplan"].get(sym) or {}
                    c5 = sorted((CANLI1.get(sym) or {}).items())
                    yon5 = (px / c5[0][1][0] - 1) * 100 if px and c5 and c5[0][1][0] else None
                    if yon5 is not None and g("ReasonCode") in ("LUDP", "M"):
                        neden += " · 🚀 yükselişte durdu (limit up)" if yon5 > 3 else " · 🔻 düşüşte durdu (limit down)" if yon5 < -3 else ""
                    tg.send(f"⏸ <b>HALT · #{_h(sym)}</b> {g('HaltTime')[:5]} (ABD)\n{_h(neden)}"
                            + (f" · son fiyat <code>{fk(px)}</code>" if px else "")
                            + "\n<i>İşlem durdu. Açılışta yön önemli: açılış mumunu bekleyin.</i>",
                            sym=sym, reply=tgk.get("key") if tgk.get("gun") == gun else None, konu="plan", quiet=False)
                    if tgk.get("gun") == gun:
                        zincir(tgk.get("key"), "⏸ halt")
                elif devam and not h["acildi"] and time.time() - h["t"] > 120:
                    px2 = fiyat(sym)
                    if not px2:
                        continue
                    h["acildi"] = True
                    yon = (px2 / h["px"] - 1) * 100 if h.get("px") else None
                    tgk = KK["tgplan"].get(sym) or {}
                    tg.send(f"▶️ <b>AÇILDI · #{_h(sym)}</b> {devam[:5]} (ABD)\nŞimdi <code>{fk(px2)}</code>"
                            + (f" · halt öncesine göre <b>{fy(yon)}</b> " + ("🚀 yukarı açıldı" if yon > 1 else "🔻 aşağı açıldı" if yon < -1 else "yatay")
                               if yon is not None else ""),
                            sym=sym, reply=tgk.get("key") if tgk.get("gun") == gun else None, konu="plan", quiet=True)
                    if tgk.get("gun") == gun:
                        zincir(tgk.get("key"), f"▶️ açıldı {fy(yon) if yon is not None else ''}")
        except Exception as e:
            HALT["durum"] = f"hata: {str(e)[:50]}"


def canli_listesi():
    """Canlı kırılım ekranı: aktif planlar + bugün kanala giden planlar, canlı fiyat ve durumla."""
    gun = _gun_et()
    out = {}
    for sym, p in list(PLAN.planlar.items()):
        px = fiyat(sym)
        uz = round((p["giris"] / px - 1) * 100, 2) if px else None
        st = "kırıldı" if p.get("st") in ("onaylı", "kaçtı") else ("yaklaşıyor" if uz is not None and 0 < uz <= 1.5 else "bekliyor")
        out[sym] = {"sym": sym, "giris": p["giris"], "stop": p["stop"], "hed": p["hedefler"][:2], "px": px, "uzak": uz, "st": st,
                    "ab": (akis_ozet(sym) or {}).get("pct"), "kanal": sym in KK["tgplan"] and KK["tgplan"][sym].get("gun") == gun}
    for r in KK["kayit"]:
        if r["gun"] != gun or r["sym"] in out and out[r["sym"]]["st"] != "bekliyor":
            continue
        if r["st"] in ("kırıldı", "stop", "K3", "sahte", "bitti"):
            px = fiyat(r["sym"])
            out[r["sym"]] = {"sym": r["sym"], "giris": r["giris"], "stop": r["stop"], "hed": r["hed"][:2], "px": px,
                             "uzak": round((r["giris"] / px - 1) * 100, 2) if px else None,
                             "st": {"sahte": "sahte", "stop": "stop"}.get(r["st"], "kırıldı"), "k": r["k"],
                             "pct": round((px / r["giris"] - 1) * 100, 1) if px else None,
                             "ab": (akis_ozet(r["sym"]) or {}).get("pct"), "kanal": not r.get("gizli")}
    sira = {"kırıldı": 0, "yaklaşıyor": 1, "bekliyor": 2, "sahte": 3, "stop": 4}
    L = sorted(out.values(), key=lambda x: (sira.get(x["st"], 5), x["uzak"] if x["uzak"] is not None else 99))[:20]
    for x in L:                                       # mini grafik: son ~60 dk, 20 nokta
        bs = store.bars.get(x["sym"]) or {}
        ts = sorted(bs)[-60:]
        x["sp"] = [round(bs[t][3], 4) for t in ts[::3]][-20:]
        r_ = scanner.runners.get(x["sym"]) or {}
        x["gun"] = r_.get("pct_now") if r_.get("pct_now") is not None else r_.get("pct")
    return L


def girseydin_listesi(sym, px):
    """Bugün bu hissede kanala verilen her seviye: durum + 'buradan girseydin şimdi %X · 250$ ile ±Y$'."""
    out = []
    for r in [r for r in KK["kayit"] if r["sym"] == sym and r["gun"] == _gun_et() and _gorunur(r)][-4:]:
        et, renk, _ = _kk_sonuc(r)
        x = {"giris": r["giris"], "stop": r["stop"], "hed": r.get("hed"), "st": r["st"], "etiket": et, "renk": renk,
             "t": r.get("t"), "kt": r.get("kt"), "tepe": _tepe_pct(r), "k": r.get("k", 0),
             "zirve": max(r.get("tepe") or 0, r.get("zirve") or 0) or None, "geri": _geri(r),
             "plan_pct": (_plan_sonuc(r) or (None, None))[0], "plan_usd": (_plan_sonuc(r) or (None, None))[1], "ih": r.get("ih")}
        if px and r["st"] not in ("bekliyor", "kırılmadı"):
            x["pct"] = round((px / r["giris"] - 1) * 100, 1)            # şimdi
            x["usd"] = round(planmod.LOT_USD * x["pct"] / 100)
            if x["tepe"] is not None:                                  # kırılımdan zirveye (kalıcı)
                x["tepe_usd"] = round(planmod.LOT_USD * x["tepe"] / 100)
        elif px:
            x["kalan"] = round((r["giris"] / px - 1) * 100, 1)
        out.append(x)
    return out


def _kapanislar(sym, t0, t1):
    """t0..t1 arası 1 dk kapanışlar: önce bellek, yoksa veritabanı (20 gün tutulur)."""
    b = store.bars.get(sym) or {}
    L = [(t, b[t][3]) for t in sorted(b) if t0 <= t <= t1]
    if len(L) < 5:
        try:
            L = store.db.execute("SELECT ts, c FROM bars WHERE symbol=? AND ts BETWEEN ? AND ? ORDER BY ts", (sym, t0, t1)).fetchall()
        except Exception:
            L = []
    return L


def _iz(r):
    """Kırılımın izi: kırılımdan önceki 15 dk ve sonraki 60 dk, kırılım fiyatına göre %. Bir kez hesaplanıp saklanır."""
    if r.get("iz"):
        return r["iz"]
    kt = int((r.get("kt") or 0) // 60 * 60)
    if not kt or time.time() - kt < 65 * 60:
        return None
    L = dict(_kapanislar(r["sym"], kt - 15 * 60, kt + 60 * 60))
    if len(L) < 20:
        r["iz"] = {"yok": 1}
        return r["iz"]
    g, son, on, last = r["giris"], [], [], None
    for i in range(-15, 61):
        v = L.get(kt + i * 60, last)
        last = v if v is not None else last
        x = round((last / g - 1) * 100, 2) if last else 0.0
        (on if i < 0 else son).append(x)
    r["iz"] = {"on": on, "son": son}
    return r["iz"]


def benzer_kirilimlar(sym, giris, kt=None, n=3):
    """Şu anki kuruluma (kırılımdan önceki 15 dk'nın şekli) en çok benzeyen geçmiş kırılımlar ve sonrası."""
    ref = int((kt or time.time()) // 60 * 60)
    L = dict(_kapanislar(sym, ref - 15 * 60, ref - 60))
    if len(L) < 8 or not giris:
        return []
    on, last = [], None
    for i in range(-15, 0):
        v = L.get(ref + i * 60, last)
        last = v if v is not None else last
        on.append((last / giris - 1) * 100 if last else 0.0)
    bugun = _gun_et()
    aday = []
    for r in KK["kayit"]:
        if not r.get("kt") or r["st"] in ("bekliyor", "kırılmadı", "onaysız") or (r["sym"] == sym and r["gun"] == bugun):
            continue
        iz = _iz(r)
        if not iz or iz.get("yok"):
            continue
        d = math.sqrt(sum((a - b) ** 2 for a, b in zip(on, iz["on"])) / 15)
        aday.append((d, r, iz))
    aday.sort(key=lambda x: x[0])
    out = []
    for d, r, iz in aday[:n]:
        out.append({"sym": r["sym"], "gun": r["gun"], "son": iz["son"][::2], "tepe": _tepe_pct(r), "sonuc": _kk_sonuc(r)[0],
                    "renk": _kk_sonuc(r)[1], "geri": _geri(r), "benzerlik": max(0, round(100 - d * 25))})
    return out


_BENZER = {}


def kurulum_gecmisi(tur):
    """Aynı tip seviyeden (ana seviye türü) geçmişte kurulan planlar nasıl sonuçlandı."""
    if not tur:
        return None
    ana = tur[0]
    K = [r for r in KK["kayit"] if ana in (r.get("tur") or []) and r["gun"] != _gun_et()]
    if not K:
        return {"ad": planmod.TUR_AD.get(ana, ana), "n": 0}
    kir = [r for r in K if r["st"] not in ("bekliyor", "kırılmadı", "onaysız")]
    kaz = [r for r in kir if _kk_sonuc(r)[2] is True]
    kay = [r for r in kir if _kk_sonuc(r)[2] is False]
    tp = [x for x in (_tepe_pct(r) for r in kir) if x is not None]
    return {"ad": planmod.TUR_AD.get(ana, ana), "n": len(K), "kirilan": len(kir), "kazanan": len(kaz), "kaybeden": len(kay),
            "wr": round(100 * len(kaz) / (len(kaz) + len(kay))) if kaz or kay else None,
            "ort_tepe": round(sum(tp) / len(tp), 1) if tp else None, "geri": sum(1 for r in kir if _geri(r)),
            "sahte": sum(1 for r in K if r["st"] == "sahte")}


def hisse_gecmis(sym):
    K = [r for r in KK["kayit"] if r["sym"] == sym and _gorunur(r)][-10:]
    satir = [{"gun": r["gun"], "giris": r["giris"], "sonuc": _kk_sonuc(r)[0], "renk": _kk_sonuc(r)[1], "tepe": _tepe_pct(r)} for r in reversed(K)]
    kir = [r for r in K if r["st"] not in ("bekliyor", "kırılmadı")]
    return {"n": len(K), "kirilan": len(kir), "kazanan": sum(1 for r in kir if _kk_sonuc(r)[2] is True),
            "sahte": sum(1 for r in K if r["st"] == "sahte"), "liste": satir}

PIN_MAX = int(os.getenv("PIN_MAX", "4"))        # aynı anda sabit kalabilecek plan mesajı


def tg_plan_ayni(p, key):
    """Bugün bu hisseye aynı seviyeden (%2) plan zaten gittiyse yeni mesaj atma: yeni planı eski mesaja bağla
    (onay, yaklaşma, K1 mesajları eski mesaja yanıt olarak gider; tek fiyat korunur)."""
    k = KK["tgplan"].get(p["sym"])
    if not k or k.get("gun") != _gun_et() or k.get("bitti") or not k.get("giris"):
        return False
    if abs(p["giris"] / k["giris"] - 1) > 0.02:
        return False
    mid = tg.msg.get(k["key"]) or k.get("mid")
    if not mid:
        return False
    p["giris"] = k["giris"]                           # tek fiyat: kanala verilen seviye değişmez
    tg.msg[key] = mid
    tg.meta[key] = dict(tg.meta.get(k["key"]) or {"base": _plan_html(p), "durum": None, "photo": True, "sym": p["sym"]})
    PLAN_DURUM.setdefault(key, DURUM_AD["yeni"])
    if k["key"] in PLAN_ZINCIR and key not in PLAN_ZINCIR:
        PLAN_ZINCIR[key] = PLAN_ZINCIR[k["key"]]
    for r in reversed(KK["kayit"]):                  # karne kaydı yeni plana bağlanır
        if r["id"] == k.get("id"):
            r["id"] = p["id"]
            break
    k.update(key=key, id=p["id"])
    return True


def hareketli(sym):
    """Son 5 dk hacmi önceki 30 dk ortalamasının ≥ 2 katı ve fiyat 5 dk'da ≥ +%1: hisse şu an canlanıyor."""
    bs = store.bars.get(sym) or {}
    ts = sorted(bs)[-36:]
    if len(ts) < 12:
        return False
    v5 = sum(bs[t][4] or 0 for t in ts[-5:]) / 5
    once = ts[:-5]
    v30 = sum(bs[t][4] or 0 for t in once) / max(1, len(once))
    c0, c1 = bs[ts[-6]][3], bs[ts[-1]][3]
    return bool(v30 > 0 and v5 >= 2 * v30 and c0 and (c1 / c0 - 1) * 100 >= 1)


TAKIP_N = int(os.getenv("TAKIP_N", "5"))
KESIF_N = int(os.getenv("KESIF_N", "3"))                 # takip listesinde erken keşif satırı (0 = kapalı)
KESIF_PCT = float(os.getenv("KESIF_PCT", "30"))          # günlük en az % yükseliş
KESIF_MAX_FIYAT = float(os.getenv("KESIF_MAX_FIYAT", "20"))


def takip_metni():
    ses = cal.session(time.time())
    _ks = kirdi_karne_satir()
    sat = [f"⚡ <b>{_h(KANAL_ADI)}</b> · ABD küçük hisse kırılımları\n"
           "📌 TAKİBİMDE = seviye yaklaştı · ✅ KIRDI = giriş/stop/hedef · 🚀 = ilerleme · 🌙 = gece adayı (giriş sabah)\n"
           + (f"🏁 30 gün: {_ks}\n" if _ks else "")
           + "<i>Kazanan da kaybeden de yazılır · yatırım tavsiyesi değildir</i>\n",
           f"📋 <b>TAKİP LİSTESİ</b> · {datetime.now(TR).strftime('%H:%M')} TR · {SES_TR_.get(ses, '')}"]
    L = []
    for sym, p in list(PLAN.planlar.items()):
        if p.get("st") != "bekliyor" or p.get("kanal_red"):
            continue
        px = fiyat(sym)
        if not px:
            continue
        uz = (p["giris"] / px - 1) * 100
        if 0 < uz <= 8:
            L.append((uz, sym, p, px))
    L.sort(key=lambda a: a[0])
    if L:
        sat.append("<i>Kırılıma en yakın hisseler · kırılınca ayrıca ✅ KIRDI mesajı gelir</i>")
        for uz, sym, p, px in L[:TAKIP_N]:
            h = hareketli(sym)
            _f, _rot, _sh = dolasim(sym)
            sat.append(f"{'🔥' if h else '⏳'} <b>#{_h(sym)}</b> {fk(p['giris'])} kırarsa · %{str(round(uz, 1)).replace('.', ',')} kaldı"
                       + (" · <b>hacim artıyor</b>" if h else "") + (" · 🔔 açılış" if p.get("acilis") else "")
                       + (f" · 🔄 {str(_rot).replace('.', ',')}x" if _rot and _rot >= 1 else "")
                       + (" · 🩳" if _sh and _sh >= 15 and _f and _f <= 20e6 else "")
                       + (" · 🧬" if katalizor(sym)["puan"] >= 20 else ""))
    elif ses != "closed":
        sat.append("<i>Şu an kırılıma yakın hisse yok · bot tarıyor</i>")
    if ses in ("pre", "regular") and KESIF_N > 0:
        # 🚀 Erken keşif: ani yükseliş alarmı veren ya da +%30 üstü giden ucuz hisseler, kırılımdan ÖNCE listede
        G_ = backup.data.get("ani") or {}
        ani_ = set(G_.get("son") or {}) if G_.get("gun") == _gun_et() else set()
        gor = {a_[1] for a_ in L[:TAKIP_N]}
        K = {}
        for g in (scanner.gainers or []):
            s_, pc, px_ = g.get("symbol"), g.get("percent_change") or 0, g.get("price") or 0
            if s_ and pc >= KESIF_PCT and planmod.MIN_FIYAT <= px_ <= KESIF_MAX_FIYAT:
                K[s_] = (pc, px_)
        for s_ in ani_:
            r_ = scanner.runners.get(s_) or {}
            K.setdefault(s_, (r_.get("pct") or 0, fiyat(s_) or r_.get("price") or 0))
        K = sorted(((s_ in ani_, pc, s_, px_) for s_, (pc, px_) in K.items()
                    if s_ not in gor and s_ not in planmod.HARIC and s_ not in SYMBOLS and px_), reverse=True)[:KESIF_N]
        if K:
            sat.append("\n🚀 <b>Erken keşif</b> · <i>hacimle koşanlar, seviye kırılınca KIRDI gelir</i>")
            for ani_mi, pc, s_, px_ in K:
                p_ = PLAN.planlar.get(s_)
                sv = f"seviye <b>{fk(p_['giris'])}</b>" if p_ and p_.get("st") == "bekliyor" else "seviye hazırlanıyor"
                sat.append(f"{'⚡' if ani_mi else '•'} <b>#{_h(s_)}</b> +%{str(round(pc, 1)).replace('.', ',')} · {fk(px_)} · {sv}")
    B = [r for r in KK["kayit"] if r["gun"] == _gun_et() and _gorunur(r) and r.get("kt") and r["st"] != "sahte"]
    if B:
        iyi = sum(1 for r in B if _kk_sonuc(r)[2] is True)
        sat.append(f"\n📊 Bugün kanalda {len(B)} kırılım · {iyi}'i K1+")
    if ses == "post" and getattr(scanner, "gain_src", None) == "post":
        if GECE_24S["gun"] != _gun_et() or len(GECE_24S["s"]) < 10:
            try:
                _gorev(gece_24s_doldur())
            except Exception:
                pass
        aday_ = {g["sym"]: g for g in gece_adaylari() if g.get("puan", 0) >= GECE_ESIK}
        Y = [g for g in (scanner.gainers or []) if g.get("symbol") not in SYMBOLS and g.get("symbol") not in planmod.HARIC
             and (g.get("percent_change") or 0) >= 5][:5]
        if Y:
            sat.append("\n🌙 <b>Kapanıştan sonra en çok yükselenler</b>")
            for g in Y:
                sym_ = g["symbol"]
                n_ = ((scanner.runners.get(sym_) or {}).get("news") or {}).get("headline")
                sat.append(f"{'⭐' if sym_ in aday_ else '•'} <b>#{_h(sym_)}</b> +%{str(round(g.get('percent_change') or 0, 1)).replace('.', ',')}"
                           + (f" · {_h(tr_or(n_)[:60])}" if n_ else ""))
            if aday_:
                sat.append("<i>⭐ gece hissesi adayı · seçilenler AH kapanmadan ~40 dk önce ayrıca gelir</i>")
    sat.append("\n<i>Yatırım tavsiyesi değildir</i>")
    return "\n".join(sat)


async def takip_loop():
    """Kanalın en üstünde tek, sabit, kendini güncelleyen takip listesi (düzenleme bildirim göndermez). TAKIP_N=0 kapatır."""
    if TAKIP_N <= 0:
        return
    await asyncio.sleep(150)
    while True:
        try:
            if tg.ok and TG_CHAT and (cal.session(time.time()) != "closed" or not backup.data.get("takip", {}).get("kapali")):
                T = backup.data.setdefault("takip", {})
                txt = takip_metni()
                anahtar = re.sub(r"· \d\d:\d\d TR", "", txt)
                if T.get("txt") != anahtar:
                    ok_ = False
                    if T.get("id"):
                        js = await tg.api("editMessageText", chat_id=TG_CHAT, message_id=T["id"], text=txt, parse_mode="HTML",
                                          disable_web_page_preview=True)
                        ok_ = bool(js.get("ok")) or "not modified" in str(js.get("description", ""))
                    if not ok_:
                        js = await tg.api("sendMessage", chat_id=TG_CHAT, text=txt, parse_mode="HTML",
                                          disable_notification=True, disable_web_page_preview=True)
                        mid = (js.get("result") or {}).get("message_id")
                        if mid:
                            await tg.api("pinChatMessage", chat_id=TG_CHAT, message_id=mid, disable_notification=True)
                            T["id"] = mid
                            ok_ = True
                    if ok_:
                        T["txt"] = anahtar
                        backup.dirty = True
                T["kapali"] = 1 if cal.session(time.time()) == "closed" else 0
        except Exception as e:
            log.warning("Takip listesi hatası: %s", e)
        await asyncio.sleep(120)


async def pin_yonet():
    """Bekleyen plan mesajını sabitle; kırılım mesajı gittikten 15 dk sonra (ya da sahte / iptal olunca) sabitlemeyi kaldır."""
    if not tg.ok or not TG_CHAT:
        return
    gun = _gun_et()
    now = time.time()
    degisti = False
    sabit = sum(1 for k in KK["tgplan"].values() if k.get("pin"))
    for sym, k in list(KK["tgplan"].items()):
        if not k.get("mid") and tg.msg.get(k["key"]):
            k["mid"] = tg.msg[k["key"]]
            degisti = True
        if k.get("eski_mid"):
            await tg.api("unpinChatMessage", chat_id=TG_CHAT, message_id=k["eski_mid"])
            k["eski_mid"] = None
            sabit -= 1
            degisti = True
        if not k.get("mid"):
            continue
        aktif = k.get("gun") == gun and (not k.get("bitti") or (k["bitti"] == "onaylı" and now - (k.get("bitti_t") or 0) < 900))
        if aktif and not k.get("pin") and not k.get("bitti") and sabit < PIN_MAX:
            js = await tg.api("pinChatMessage", chat_id=TG_CHAT, message_id=k["mid"], disable_notification=True)
            if js.get("ok"):
                k["pin"] = 1
                sabit += 1
                degisti = True
        elif not aktif and k.get("pin"):
            await tg.api("unpinChatMessage", chat_id=TG_CHAT, message_id=k["mid"])
            k["pin"] = 0
            sabit -= 1
            degisti = True
        if k.get("gun") != gun and not k.get("pin") and now - (k.get("t") or 0) > 2 * 86400:
            KK["tgplan"].pop(sym, None)
            degisti = True
    if degisti:
        kk_kaydet()


async def kanal_loop():
    """Zamanlı kanal mesajları (ET): 'ekranda olun' 9:50, 11:00, 13:30 · karne 16:10 · ders Cuma 16:20. Her biri günde bir kez."""
    while True:
        await asyncio.sleep(30)
        try:
            await pin_yonet()
        except Exception as e:
            log.warning("Sabitleme hatası: %s", e)
        try:
            duyuru_kontrol()
        except Exception as e:
            log.warning("Duyuru hatası: %s", e)
        try:
            erken_izle()
        except Exception as e:
            log.warning("Erken giriş izleme hatası: %s", e)
        try:
            yedek_alarm()
        except Exception as e:
            log.warning("Yedek alarmı hatası: %s", e)
        try:
            plan_temizle()
        except Exception as e:
            log.warning("Plan temizliği hatası: %s", e)
        try:
            takibim_kontrol()
        except Exception as e:
            log.warning("Takibimde hatası: %s", e)
        try:
            if not tg.ok or not PUSH_PREF.get("tg_plan", 1):
                continue
            n = datetime.now(ET)
            if n.weekday() >= 5:
                continue
            gun, hm = str(n.date()), n.hour * 60 + n.minute
            G = KK["gon"]
            for ad, dk in ((() if KANAL_MOD == "onay" else (("radar1", 590), ("radar2", 660), ("radar3", 810)))):   # onay modunda 📌 TAKİBİMDE var
                if dk <= hm < dk + 20 and G.get(ad) != gun:
                    if radar_gonder() or hm >= dk + 19:
                        G[ad] = gun
                        kk_kaydet()
            if 1160 <= hm < 1185 and G.get("gece") != gun:
                G["gece"] = gun
                kk_kaydet()
                try:
                    await gece_24s_doldur()
                except Exception as e:
                    log.warning("24 saat kontrolü: %s", e)
                gece_gonder()
            if 245 <= hm < 330 and time.time() - _GS["t"] > 90:
                _GS["t"] = time.time()
                _gorev(gece_sabah())
            if 575 <= hm < 700 and G.get("gece_deg") != gun:
                G["gece_deg"] = gun
                _gorev(gece_degerlendir())
            if 970 <= hm < 1000 and G.get("karne") != gun:
                G["karne"] = gun
                kk_kaydet()
                karne_gonder()
            if 980 <= hm < 1010 and G.get("kacan") != gun:
                G["kacan"] = gun
                kk_kaydet()
                k_ = kacan_dedektif()
                if k_:
                    feed_add("rapor", "", "🕵️ Kaçan hisse dedektifi", sub=re.sub(r"<[^>]+>", "", k_)[:1500],
                             tone="bilgi", extra={"tg_skip": 1, "tg_html": k_})
            if n.weekday() == 4 and 1000 <= hm < 1030 and G.get("karsi") != gun:
                G["karsi"] = gun
                kk_kaydet()
                k_ = karsilastir_tg()
                if k_:
                    feed_add("rapor", "", "📊 Haftalık karşılaştırma", sub=re.sub(r"<[^>]+>", "", k_)[:1500],
                             tone="bilgi", extra={"tg_skip": 1, "tg_html": k_})
                    if sahip_chat():
                        tg.send(k_, None, chat=sahip_chat(), quiet=True)
            if n.weekday() == 4 and 995 <= hm < 1025 and G.get("ozet") != gun:
                G["ozet"] = gun
                kk_kaydet()
                hafta_ozet_gonder()
            if n.weekday() == 4 and 980 <= hm < 1010 and G.get("ders") != gun:
                G["ders"] = gun
                kk_kaydet()
                ders_gonder()
        except Exception as e:
            log.warning("Kanal ekleri hatası: %s", e)


def plan_olaylari():
    """Plan motorunun olaylarını Telegram'a, akışa ve uygulamaya aktar; onaylı planlarda K1/K2'yi izle."""
    if not PLAN.olay and not any(p_.get("st") == "onaylı" for p_ in PLAN.gecmis[-30:]):
        return
    olay, PLAN.olay = PLAN.olay[:], []
    gun = datetime.now(ET).date()
    if _PLAN_TG["gun"] != gun:                                  # yeniden başlasa da bugünkü gönderimler sayılır
        _PLAN_TG.update(gun=gun, n=sum(v.get("n", 0) for v in KK["tgplan"].values() if v.get("gun") == _gun_et()), sym={})
    for ev, p in olay:
        key = f"k:{p['id']}"
        sym = p["sym"]
        if ev == "yeni":
            SAGLIK["plan"][_gun_et()] = SAGLIK["plan"].get(_gun_et(), 0) + 1
            if tg_plan_ayni(p, key):
                continue                                   # aynı hisse, aynı seviye: yeni mesaj yok, eski mesaj sürüyor
            kucuk = sym not in SYMBOLS
            feed_add("plan", sym, f"{fp_(p['giris'])} üstü kırılırsa giriş",
                     sub=f"stop {fp_(p['stop'])}   K1 {fp_(p['hedefler'][0])}   K2 {fp_(p['hedefler'][1])}   "
                         f"{' + '.join(planmod.TUR_AD.get(t, t) for t in p['tur'])}",
                     tone="bilgi", extra={"lvl": p["giris"], "stop": p["stop"], "tgt": p["hedefler"][1], "tg_skip_plan": 1,
                                          "plan": p["id"]})
            hs = _PLAN_TG.setdefault("sym", {}).setdefault(sym, [0, 0])
            tk_ = KK["tgplan"].get(sym) or {}
            if tk_.get("gun") == _gun_et():                 # yeniden başlasa da bugünkü gönderimler sayılır
                hs[0], hs[1] = max(hs[0], tk_.get("n", 0)), max(hs[1], tk_.get("t", 0))
            _sec_ = ((scanner.runners.get(sym) or {}).get("sec") or {}).get("kind")
            _neden_tg = ("SEC: son 3 günde hisse satışı (offering) bildirimi var" if _sec_ == "seyreltme"
                         else "Telegram kapalı" if not tg.ok else "plan bildirimi kapalı" if not PUSH_PREF.get("tg_plan", 1)
                         else f"puan {p['puan']} (ana listedeki hisse için en az 3,5)" if not (kucuk or p["puan"] >= 3.5)
                         else f"günlük plan sınırı doldu ({PLAN_TG_GUNLUK})" if _PLAN_TG["n"] >= PLAN_TG_GUNLUK
                         else f"spread %{spread_yuzde(sym)} > %{_spr_max(p)}" if (spread_yuzde(sym) or 0) > _spr_max(p)
                         else "hisse bugün susturuldu" if sustur_mu(sym)
                         else f"bu hisseye bugün {PLAN_TG_HISSE} plan gitti" if hs[0] >= PLAN_TG_HISSE
                         else "aynı hisseye 30 dk içinde ikinci plan" if time.time() - hs[1] < PLAN_TG_ARA else "")
            try:
                p["ih"] = tutma_ihtimali(_oz(p["giris"], p.get("tur"), spread_yuzde(sym), p.get("puan"), time.time()))
            except Exception as e:
                p["ih"] = None
                log.debug("Öğrenme tahmini hatası: %s", e)
            _ih = p.get("ih") or {}
            _ogren_red = bool(_ih.get("aktif") and _ih["p"] < OGREN_ESIK and not p.get("liste"))
            if _ogren_red and not _neden_tg:
                _neden_tg = f"öğrenme: tutma ihtimali %{_ih['p']} (< %{OGREN_ESIK})"
            _k1p = (p["hedefler"][0] / p["giris"] - 1) * 100 if p.get("giris") else 0
            _px0 = fiyat(sym)
            _uz0 = (p["giris"] / _px0 - 1) * 100 if _px0 else 0
            _kal = (f"K1 hedefi %{_k1p:.1f} (en az %{PLAN_MIN_K1:g})" if _k1p < PLAN_MIN_K1
                    else f"giriş fiyatın %{_uz0:.1f} üstünde: %{PLAN_TG_UZAK:g}'e yaklaşınca gönderilecek"
                    if _uz0 > PLAN_TG_UZAK and not p.get("acilis") else "")
            p["ertele"] = 1 if _kal.startswith("giriş") else 0
            if _kal and not _neden_tg:
                _neden_tg = _kal
            if _neden_tg:
                PLAN_TG_RED[sym] = (time.time(), f"{fp_(p['giris'])} planı: {_neden_tg}")
            if _ogren_red and _sec_ != "seyreltme" and not any(r_["id"] == p["id"] for r_ in KK["kayit"][-60:]):
                kk_ekle(p, gizli=True)                       # kanala gitmez ama sonucu ölçülür: öğrenme kör kalmaz
            if KANAL_MOD == "onay":                          # plan sadece uygulamada; kanala kırılım onaylanınca gider
                if (KK["float"].get(sym) or [None])[0] != _gun_et():
                    _gorev(float_al(sym))
                p["ertele"] = 0
                _red_ = "" if _neden_tg.startswith(("giriş fiyatın", "günlük plan", "bu hisseye bugün", "aynı hisseye")) else _neden_tg
                p["kanal_red"] = _red_ or ("SEC: hisse satışı bildirimi" if _sec_ == "seyreltme" else "")
                if not any(r_["id"] == p["id"] for r_ in KK["kayit"][-80:]):
                    kk_ekle(p, gizli=True)
                continue
            if not _kal and not _ogren_red and _sec_ != "seyreltme" and tg.ok and PUSH_PREF.get("tg_plan", 1) and (kucuk or p["puan"] >= 3.5) and _PLAN_TG["n"] < PLAN_TG_GUNLUK \
                    and (spread_yuzde(sym) or 0) <= _spr_max(p) \
                    and not sustur_mu(sym) and hs[0] < PLAN_TG_HISSE and time.time() - hs[1] >= PLAN_TG_ARA:
                hs[0] += 1
                hs[1] = time.time()
                _PLAN_TG["n"] += 1
                PLAN_DURUM[key] = DURUM_AD["yeni"]
                tg.send(_plan_html(p), plan_grafik_ch(p), key=key, sym=sym, quiet=not p.get("liste"), konu="plan",
                        durum=DURUM_AD["yeni"], mk=plan_dugmeler(p))
                kk_ekle(p)
                tgp_ = KK["tgplan"].get(sym) or {}
                KK["tgplan"][sym] = {"gun": _gun_et(), "giris": p["giris"], "key": key, "id": p["id"], "mid": None,
                                     "pin": 0, "bitti": 0, "n": (tgp_.get("n", 0) + 1) if tgp_.get("gun") == _gun_et() else 1,
                                     "t": int(time.time()), "eski_mid": tgp_.get("mid") if tgp_.get("pin") else None}
                YEDEK_ACIL[0] = time.time()
                kk_kaydet()
                if sym not in KK["float"]:
                    _gorev(float_plan(p))
                if kucuk and YZM.hazir and BOT_CFG.get("yz_yetki", 1) and YZM.kalan() > 60:
                    _gorev(plan_yz(p))
            continue
        if KANAL_MOD == "onay" and ev in ("onaylı", "retest") and not p.get("bitis") \
                and not (p.get("rt_tg") if ev == "retest" else p.get("onay_tg")) and (ev == "onaylı" or RETEST_KANAL):
            kok_ = key                                       # 🔁 tekrar giriş kendi mesajıyla gider, ilk KIRDI'ya yanıt olarak
            if kok_ not in tg.meta:
                ana_ = p if ev == "onaylı" else (_plan_bul(p["id"][:-3], sym) or p)
                hs_ = _PLAN_TG.setdefault("sym", {}).setdefault(sym, [0, 0])
                tk_ = KK["tgplan"].get(sym) or {}
                if tk_.get("gun") == _gun_et():
                    hs_[0] = max(hs_[0], tk_.get("n", 0))
                neden_ = (ana_.get("kanal_red") or ("Telegram kapalı" if not tg.ok else "")
                          or ("hisse susturuldu" if sustur_mu(sym) else "")
                          or ((f"seans sonrası sınırı doldu ({PLAN_TG_POST})" if post_say() >= PLAN_TG_POST else "")
                              if cal.session(time.time()) == "post" else
                              (f"günlük sınır doldu ({PLAN_TG_GUNLUK})" if _PLAN_TG["n"] - post_say() >= PLAN_TG_GUNLUK else ""))
                          or (f"bu hisseye bugün {PLAN_TG_HISSE} kırılım gitti" if hs_[0] >= PLAN_TG_HISSE else "")
                          or (f"spread %{spread_yuzde(sym)}" if (spread_yuzde(sym) or 0) > _spr_max(p) else "")
                          or akis_kapi(sym)
                          or ogle_kapi(sym)
                          or gec_kapi(sym)
                          or buyuk_kapi(sym, ana_.get("e") or ana_.get("giris")))
                if neden_:
                    PLAN_TG_RED[sym] = (time.time(), f"{fp_(p['giris'])} kırılımı kanala gitmedi: {neden_}")
                    r_k = next((r_ for r_ in reversed(KK["kayit"][-120:]) if r_["id"] == ana_["id"]), None)
                    if r_k is not None and r_k.get("kanal_red") != neden_:
                        r_k["kanal_red"] = neden_[:120]            # kalıcı: kaçan analizi yeniden başlamada da nedeni bilir
                        kk_kaydet()
                else:
                    p["rt_tg" if ev == "retest" else "onay_tg"] = 1
                    hs_[0] += 1
                    hs_[1] = time.time()
                    _PLAN_TG["n"] += 1
                    PLAN_DURUM[kok_] = DURUM_AD["onaylı"]
                    tg.send(kirilim_html(p, retest=ev == "retest"), plan_grafik_ch(p, durum="onaylı"), key=kok_, sym=sym,
                            reply=(("k:" + p["id"][:-3]) if ev == "retest" and ("k:" + p["id"][:-3]) in tg.meta else takip_key(sym)),
                            konu="plan", quiet=False, durum=DURUM_AD["onaylı"], mk=plan_dugmeler(p))
                    r_ = next((r_ for r_ in reversed(KK["kayit"][-120:]) if r_["id"] == ana_["id"]), None) if ev != "retest" else None
                    if ev == "retest":
                        kk_ekle(p, kirildi=True, retest=True)     # ikinci şans ayrı ölçülür
                    elif r_ is not None:
                        r_.pop("gizli", None)                 # artık kanalda: karnede görünür
                    else:
                        kk_ekle(p, kirildi=True)
                    KK["tgplan"][sym] = {"gun": _gun_et(), "giris": p.get("e") or p["giris"], "key": kok_, "id": ana_["id"],
                                         "mid": None, "pin": 0, "bitti": "onaylı", "bitti_t": int(time.time()),
                                         "n": (tk_.get("n", 0) + 1) if tk_.get("gun") == _gun_et() else 1,
                                         "t": int(time.time()), "eski_mid": tk_.get("mid") if tk_.get("pin") else None}
                    YEDEK_ACIL[0] = time.time()
                    kk_kaydet()
                    zincir(kok_, f"🟢 onaylandı {fk(p.get('e') or p['giris'])}")
                    if sym not in KK["float"]:
                        _gorev(float_plan(p))
                continue
        if ev == "retest":
            kok = "k:" + p["id"][:-3]
            if (kok in tg.meta or kok in PLAN_DURUM) and tg.ok and not sustur_mu(sym):
                tg.send(kirilim_html(p, retest=True), plan_grafik_ch(p, durum="onaylı"), sym=sym, reply=kok, konu="plan", quiet=False)
                kk_ekle(p, kirildi=True)
                zincir(kok, f"🔁 tekrar test girişi {fk(p.get('e'))}")
            continue
        if key not in tg.meta and key not in PLAN_DURUM:
            continue
        if ev == "red":
            if tg.ok and not p.get("red_tg"):
                p["red_tg"] = 1
                tg.send(f"⚠️ <b>#{_h(sym)}</b> tükendi · şimdilik alma", None, sym=sym, reply=key, konu="plan", quiet=True)
                zincir(key, "⚠️ tükenme uyarısı · alım yok")
            continue
        if ev in ("sahte", "iptal", "süre") or (ev == "onaylı" and not p.get("bitis")):
            tgp_ = KK["tgplan"].get(sym)
            if tgp_ and not tgp_.get("bitti"):
                tgp_["bitti"], tgp_["bitti_t"] = ev, int(time.time())
                YEDEK_ACIL[0] = YEDEK_ACIL[0] or time.time()
        if ev == "onaylı" and not p.get("bitis") and tg.ok and not p.get("onay_tg") and key in tg.meta:   # kanala gitmeyen plana onay mesajı yok
            p["onay_tg"] = 1
            tg.send(kirilim_html(p), plan_grafik_ch(p, durum="onaylı"), sym=sym, reply=key, konu="plan", quiet=False)
            zincir(key, f"🟢 onaylandı {fk(p.get('e') or p['giris'])} ({p.get('tf', 1)} dk)")
        sa = datetime.fromtimestamp(p.get("ot") or p.get("bitis") or time.time(), TR).strftime("%H:%M")
        if ev == "onaylı" and BOT_CFG.get("secici", 1) and KANAL_MOD != "onay":
            sg_ = engine.by_id.get(p.get("sig") or "")
            if sg_ is not None and not secili_mi(sg_):
                sa += " · 👁 <i>seçili saat dışında: izleme</i>"
        if ev == "onaylı" and p.get("bitis"):
            e_ = engine.by_id.get(p.get("sig") or "", {}).get("e") or p["giris"]
            PLAN_DURUM[key] = DURUM_AD["onaylı"] + f" {sa} · giriş <code>{fk(e_)}</code> · kırılım tuttu"
        elif ev == "onaylı":
            PLAN_DURUM[key] = DURUM_AD["onaylı"] + f" {sa}" + (" (retest)" if p.get("tip") == "retest" else "")
            PLAN_FOTO[key] = "onaylı"
        elif ev == "sahte":
            PLAN_DURUM[key] = DURUM_AD["sahte"] + f" · {_h(p.get('neden', ''))}"
            PLAN_FOTO[key] = "sahte"
            if tg.ok:
                bot_ic = p.get("sig") and any(q.get("sig") == p["sig"] and q["st"] in botmod.OPEN_ST for q in bot.positions)
                tg.send(f"❌ <b>#{_h(sym)}</b> takip dışı · sahte kırılım", None, sym=sym, reply=key, konu="plan", quiet=not bot_ic)
                zincir(key, "❌ sahte kırılım")
        elif ev == "kaçtı":
            PLAN_DURUM[key] = DURUM_AD["kaçtı"]
            PLAN_FOTO[key] = "kaçtı"
            px_ = fiyat(sym) or p.get("px")
            if tg.ok and not p.get("kacti_tg"):
                p["kacti_tg"] = 1
                tg.send(f"🏃 <b>#{_h(sym)}</b> kırdı ama kaçtı ({fk(px_)}) · kovalama, geri çekilirse haber veririm", None,
                        sym=sym, reply=key, konu="plan", quiet=False)
                zincir(key, f"🏃 kırdı ama kaçtı {fk(px_)}")
        else:
            PLAN_DURUM[key] = DURUM_AD.get(ev, ev) + (f" · {_h(p.get('neden'))}" if p.get("neden") else "")
    try:
        engine.ver += 1
    except Exception:
        pass
    # onaylı planlarda kademe bildirimleri
    gun_ = str(datetime.now(ET).date())
    for p in PLAN.gecmis[-40:]:
        if p.get("st") != "onaylı" or not p.get("sig") or p.get("k2") or p.get("gun") != gun_:
            continue
        sg = engine.by_id.get(p["sig"])
        if not sg or sg.get("st") not in ("açık", "hedef"):
            continue
        px = _px(p["sym"])
        if not px:
            continue
        h_ = p["hedefler"]
        for i, nm in ((0, "k1"), (1, "k2")):
            if not p.get(nm) and px >= h_[i]:
                p[nm] = 1
                if tg.ok and f"k:{p['id']}" in tg.meta:
                    PLAN_DURUM[f"k:{p['id']}"] = DURUM_AD["onaylı"] + f" · 🎯 <b>K{i + 1} geldi</b> <code>{fk(h_[i])}</code>"
                    PLAN_FOTO[f"k:{p['id']}"] = "k1" if i == 0 else "k2"
                    pos_ = next((q for q in bot.positions if q.get("sig") == p["sig"]), None)
                    tg.send(f"🎯 <b>#{_h(p['sym'])}</b> K{i + 1} geldi <b>{fk(h_[i])}</b> ({fy((h_[i] / p['giris'] - 1) * 100)})",
                            None, sym=p["sym"], reply=f"k:{p['id']}", konu="plan", quiet=i == 0)
                    zincir(f"k:{p['id']}", f"🎯 K{i + 1} geldi {fk(h_[i])}")
                    if i == 1:
                        _gorev(video_gonder(p, f"K2 ✓ {fy((h_[1] / (p.get('e') or p['giris']) - 1) * 100)}"))
    try:
        plan_takip()
    except Exception as e:
        log.warning("Plan takip hatası: %s", e)


TAKIP_ESIK = (8, 15, 25, 50, 100)   # kırılım seviyesinden % yükseliş adımları
TAKIP_HISSE_GUN = 3                   # hisse başına günde en fazla takip mesajı


YAKLAS_YUZDE = float(os.getenv("YAKLAS_YUZDE", "1.0"))   # girişe bu kadar % kala "yaklaşıyor" mesajı
YAKLAS_GUNLUK = 12


def yaklasma_kontrol():
    """Kanala giden plan kırılım seviyesine yaklaşınca (%1) planın altına bir kez 'hazır ol' mesajı."""
    if not tg.ok or not PUSH_PREF.get("tg_plan", 1):
        return
    gun = _gun_et()
    say = _PLAN_TG.setdefault("yaklas", {})
    if say.get("gun") != gun:
        say.clear()
        say["gun"], say["n"] = gun, 0
    for sym, p in list(PLAN.planlar.items()):
        key = f"k:{p['id']}"
        if p.get("ertele") and p.get("st") == "bekliyor" and key not in tg.meta:
            px_ = fiyat(sym)                                   # uzak plan: girişe %3 kalınca kanala gönder
            if px_ and 0 < (p["giris"] / px_ - 1) * 100 <= PLAN_TG_UZAK:
                p["ertele"] = 0
                PLAN.olay.append(("yeni", p))
            continue
        if p.get("st") == "bekliyor" and key in tg.meta:
            # seviye geçildi ama onay yok: yeni mesaj atmadan plan mesajının altına yaz (kapanış saati / neden)
            px_ = fiyat(sym)
            if px_ and px_ >= p["giris"] and not p.get("ustte_z"):
                p["ustte_z"] = 1
                n_ = datetime.now(TR)
                zincir(key, f"⏳ {fk(px_)} ile seviye üstünde · 1 dk kapanışı bekleniyor")
            nd_ = PLAN.neden.get(sym)
            if nd_ and "onay yok" in nd_[1] and p.get("red_z") != nd_[1]:
                p["red_z"] = nd_[1]
                zincir(key, "🚫 " + nd_[1].split("onay yok: ")[-1])
        if p.get("st") != "bekliyor" or p.get("yaklas_tg") or say["n"] >= YAKLAS_GUNLUK:
            continue
        if key not in tg.meta or sustur_mu(sym):
            continue
        px = fiyat(sym)
        if not px or not p.get("giris"):
            continue
        uz = (p["giris"] / px - 1) * 100
        if not (0 < uz <= YAKLAS_YUZDE):
            continue
        o = akis_ozet(sym) or {}
        if o.get("pct") is not None and o["pct"] < 45:      # satıcılar baskınsa "hazır ol" deme
            continue
        p["yaklas_tg"] = 1
        say["n"] += 1
        sat = [f"🎯 <b>KIRILIMA YAKLAŞIYOR · #{_h(sym)}</b>",
               f"Şimdi <code>{fk(px)}</code> → kırılım <code>{fk(p['giris'])}</code> · <b>%{str(round(uz, 2)).replace('.', ',')} kaldı</b>"]
        if o.get("pct") is not None:
            sat.append(f"📊 Alım baskısı %{o['pct']} · son 5 dk")
        sp = spread_satir(sym)
        if sp:
            sat.append(sp)
        sat.append("⏱ Hazır olun: seviyenin üstünde 1 dk mum kapanışı + 2× hacim gelirse "
                   "<b>KIRILIM ONAYLANDI</b> mesajı gelecek. Önceden girmeyin.")
        ch = plan_grafik_ch(p, durum="yaklasiyor")
        try:
            ch["v4"]["last"] = px
        except Exception:
            pass
        tg.send("\n".join(sat), ch, sym=sym, reply=key, konu="plan", quiet=False)
        zincir(key, f"🎯 yaklaştı {fk(px)} (%{str(round(uz, 1)).replace('.', ',')} kaldı)")


def plan_takip():
    """Onaylı kırılımları gün boyu izle: seviyeden +%10/20/30… ilerleme ve seviyenin altına dönüş (kırılım bozuldu).
    Resimli, plan mesajına yanıt olarak; hisse başına günde en fazla TAKIP_HISSE_GUN mesaj."""
    if not tg.ok or not PUSH_PREF.get("tg_plan", 1):
        return
    gun_ = str(datetime.now(ET).date())
    say = _PLAN_TG.setdefault("takip", {})
    for k_ in [k for k in say if not k.startswith(gun_)]:
        del say[k_]
    for p in PLAN.gecmis[-60:]:
        if p.get("st") != "onaylı" or p.get("gun") != gun_ or p.get("bozuldu"):
            continue
        key = f"k:{p['id']}"
        if key not in tg.meta and key not in PLAN_DURUM:
            continue                                  # kanala hiç gitmemiş plan: takip mesajı da gitmesin
        px = _px(p["sym"])
        lvl = p.get("lvl") or p.get("giris")
        if not px or not lvl:
            continue
        p["tepe"] = max(p.get("tepe") or px, px)
        tepe_pct = (p["tepe"] / lvl - 1) * 100
        sk = f"{gun_}:{p['sym']}"
        if say.get(sk, 0) >= TAKIP_HISSE_GUN:
            continue

        def gonder(html, durum):
            say[sk] = say.get(sk, 0) + 1
            ch = plan_grafik_ch(p, durum=durum)
            try:
                ch["v4"]["last"] = px
            except Exception:
                pass
            tg.send(html, ch, sym=p["sym"], reply=key, konu="plan", quiet=durum != "bozuldu")
            zincir(key, "⚠️ kırılım bozuldu" if durum == "bozuldu" else f"🚀 kırılımdan {fy(tepe_pct)}")
            if durum != "bozuldu" and tepe_pct >= 15:
                _gorev(video_gonder(p, f"KIRILDI ✓ {fy(tepe_pct)}"))

        # kırılım bozuldu: onaydan sonra fiyat seviyenin %1 altına döndü
        if px < lvl * 0.99:
            p["bozuldu"] = int(time.time())
            r_ = next((r for r in reversed(KK["kayit"][-150:]) if r["id"] == p["id"]
                       or r["sym"] == p["sym"] and r["gun"] == gun_ and r.get("kt") and abs((r.get("giris") or 0) / lvl - 1) <= 0.03), None)
            if r_ is not None:
                # tepe karnedeki kalıcı kayıttan (yeniden başlamada sıfırlanmasın)
                tepe_pct = max(tepe_pct, _tepe_pct(r_) or -99)
                if r_.get("bozuldu_tg") or (r_.get("k") or 0) >= 1:
                    continue                          # K1+ gelmiş ya da zaten bildirilmiş: mesaj yok (hedefler alındı)
                r_["bozuldu_tg"] = 1
                kk_kaydet()
            if time.time() - (p.get("ot") or p.get("t") or 0) > 45 * 60:
                continue                              # kırılımın üstünden 45 dk geçti: geç uyarı anlamsız
            gonder(f"⚠️ <b>KIRILIM ZAYIFLADI · #{_h(p['sym'])}</b>\n"
                   f"Fiyat <code>{fk(px)}</code> kırılım seviyesi <code>{fk(lvl)}</code> altına döndü, K1 gelmedi.\n"
                   f"🔴 Stop <code>{fk(p['stop'])}</code> geçerli · seviye geri alınmadan yeni giriş yok.", "bozuldu")
            continue
        # ilerleme: seviyeden +%10, +%20 … (her eşik bir kez)
        es = []          # ilerleme mesajları artık karne kayıtlarından (ilerleme_kontrol): yeniden başlamada da sürer
        if es:
            p["takip_es"] = max(es)
            gonder(f"🚀 <b>#{_h(p['sym'])} KIRILIMDAN {fy(tepe_pct)}</b>\n"
                   f"Kırılım <code>{fk(lvl)}</code> → şimdi <code>{fk(px)}</code> · tepe <code>{fk(p['tepe'])}</code>\n"
                   "<i>Kırılım tuttu · paper trade · yatırım tavsiyesi değildir</i>", "ilerleme")


async def plan_yz(p):
    """Küçük hisse planına yapay zekâ araştırması: katalizör ve seyreltme riski satırı."""
    try:
        sm = summary(p["sym"]) or {}
        x = await asyncio.wait_for(YZM.arastir(p["sym"], "", sm.get("p"), sm.get("ch")), 40)
    except Exception:
        return
    if not x:
        return
    d = x["d"]
    p["yz"] = {"katalizor": d.get("katalizor"), "seyreltme": d.get("seyreltme"), "skor": d.get("skor")}
    m = tg.meta.get(f"k:{p['id']}")
    if m and "🧠" not in m["base"]:
        m["base"] = _plan_html(p)
        m["durum"] = None


async def tg_plan_guncelle():
    """Plan mesajlarının alt satırı: ⏳ → 🏃 / ✅ / ❌ / ⌛"""
    for key, d in list(PLAN_DURUM.items()):
        m = tg.meta.get(key)
        z_ = PLAN_ZINCIR.get(key)
        if z_:
            d = d + "\n" + "\n".join(z_[-6:])
        if not m or key not in tg.msg or m.get("durum") == d:
            continue
        text = m["base"] + "\n\n" + d
        mk = m.get("mk") or tg._markup(m.get("sym"))
        yeni_foto = PLAN_FOTO.pop(key, None)
        if m.get("photo") and yeni_foto and gorsel:
            p_ = next((q for q in list(PLAN.planlar.values()) + PLAN.gecmis[-60:] if f"k:{q['id']}" == key), None)
            png = None
            if p_:
                try:
                    png = await tg._png(plan_grafik_ch(p_, durum=yeni_foto))
                except Exception as e:
                    log.debug("Plan resmi yenilenemedi: %s", e)
            if png:
                ok_ = await tg_foto_degistir(tg.msg[key], png, text[:1024], mk)
                if ok_:
                    m["durum"] = d
                    if d.startswith(("Durum: ✖️", "Durum: ⌛")) or "tuttu" in d:
                        PLAN_DURUM.pop(key, None)
                    await asyncio.sleep(0.4)
                    continue
        if m.get("photo"):
            text = tg_kisalt(text, 1024)
            js = await tg.api("editMessageCaption", chat_id=TG_CHAT, message_id=tg.msg[key], caption=text,
                              parse_mode="HTML", reply_markup=mk)
        else:
            js = await tg.api("editMessageText", chat_id=TG_CHAT, message_id=tg.msg[key], text=text,
                              parse_mode="HTML", reply_markup=mk, disable_web_page_preview=True)
        if js.get("ok") or "not modified" in str(js.get("description", "")):
            m["durum"] = d
        if d.startswith(("Durum: ✖️", "Durum: ⌛", "Durum: ⚠️")):
            PLAN_DURUM.pop(key, None)
        await asyncio.sleep(0.4)
    if len(PLAN_DURUM) > 200:
        for k_ in list(PLAN_DURUM)[:100]:
            PLAN_DURUM.pop(k_, None)


async def tg_foto_degistir(mid, png, caption, mk=None):
    """Plan mesajının resmini (durum rozeti değişti) ve yazısını yerinde günceller."""
    try:
        data = {"chat_id": str(TG_CHAT), "message_id": str(mid),
                "media": json.dumps({"type": "photo", "media": "attach://foto", "caption": caption, "parse_mode": "HTML"})}
        if mk:
            data["reply_markup"] = json.dumps(mk)
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.post(f"https://api.telegram.org/bot{TG_TOKEN}/editMessageMedia", data=data,
                             files={"foto": ("grafik.png", png, "image/png")})
        js = r.json()
        return bool(js.get("ok")) or "not modified" in str(js.get("description", ""))
    except Exception as e:
        log.debug("editMessageMedia: %s", e)
        return False


def plan_dugmeler(p):
    sym = p["sym"]
    url = f"https://t.me/{tg.username}?startapp=s_{sym}" if tg.username and MINI_APP else f"{SITE_URL}/?s={sym}"
    return {"inline_keyboard": [[{"text": "🧠 Neden bu hisse?", "callback_data": f"q:{p['id']}"[:60]}]]}


def plan_ozet():
    now = time.time()
    akt = [{k: p.get(k) for k in ("id", "sym", "giris", "stop", "hedefler", "tur", "puan", "st", "t", "px", "uzak", "kanal", "lvl")}
           for p in PLAN.planlar.values()]
    for a in akt:
        a["simdi"] = _px(a["sym"])
        a["yz"] = (PLAN.planlar.get(a["sym"]) or {}).get("yz")
    gun = str(datetime.now(ET).date())
    son = [{k: p.get(k) for k in ("id", "sym", "giris", "stop", "hedefler", "tur", "st", "neden", "t", "kanal", "sig", "tip")}
           for p in PLAN.gecmis[-60:] if p.get("gun") == gun][-15:][::-1]
    karne = PLAN.karne(engine.signals)
    ps = {}
    for s_ in engine.signals:
        if s_.get("setup") == "kirilim" and s_.get("r") is not None and s_.get("st") in ("hedef", "stop", "süre"):
            for t in (s_.get("plan_tur") or []):
                ps.setdefault(t, []).append(sig_yuzde(s_))
    for r_ in karne:
        r_["avg_p"] = _ort(ps.get(r_["k"]) or [])
    return {"aktif": akt, "son": son, "karne": karne, "izle": len(IZLE),
            "yetki": BOT_CFG.get("kirilim_yetki", 1), "golge": golge_kurgu("kirilim")}


def planlar_tg():
    akt = sorted(PLAN.planlar.values(), key=lambda p: p.get("uzak") or 99)
    if not akt:
        return "📐 Şu an aktif kırılım planı yok. Yükselmeye başlayan ve koşup sönen hisseler izleniyor (" + str(len(IZLE)) + " hisse)."
    out = ["📐 <b>Aktif kırılım planları</b>"]
    for p in akt[:12]:
        px = _px(p["sym"]) or p["px"]
        out.append(f"#{_h(p['sym'])} <b>{fp_(p['giris'])}</b> üstü · şu an {fp_(px)} (%{(p['giris'] / px - 1) * 100:.1f}) · "
                   f"stop {fp_(p['stop'])} · {'🏃 kaçtı' if p['st'] == 'kaçtı' else '⏳'}")
    return "\n".join(out)


# ---- sinyal mesajının alt satırı (durum) sonuca göre kendini günceller
def sinyal_durumu(sig):
    st = sig.get("st")
    if st == "bekliyor":
        d = "⏳ Giriş bekleniyor"
    elif st == "açık":
        d = f"🟢 Girildi {fp_(sig.get('fill'))} · takipte"
    elif st in ST_TR_ and sig.get("r") is not None:
        r_ = sig["r"]
        d = {"hedef": "✅ Hedef geldi", "stop": "❌ Stop oldu", "süre": "⌛ Süre doldu"}[st] + f" <b>{_p_(sig_yuzde(sig))}</b>"
    elif st == "dolmadı":
        d = "⏸ Giriş seviyesine gelmedi"
    else:
        d = "⏳ Takipte"
    yas = time.time() - (sig.get("created") or sig["t"])
    canli = canli_cubuk(sig) if st == "açık" else ""
    if canli:
        d += "\n" + canli
    elif st in ("bekliyor", "açık") and 240 <= yas <= 1800:
        g = girilebilir_mi(sig)
        if g:
            d += "\n" + g
    pos = next((p for p in bot.positions if p.get("sig") == sig["id"] and p["st"] != "iptal"), None)
    if pos:
        if pos["st"] == "kapandı" and pos.get("pnl") is not None:
            d += f"\n🤖 Bot: {pos['pnl']:+.2f} $ ({_p_(pos.get('pct'))})"
        elif pos.get("entry"):
            d += f"\n🤖 Bot içerde: {pos['qty']:g} adet @ {fp_(pos['entry'])}"
        else:
            d += "\n🤖 Bot emir verdi"
    else:
        neden = next((j["msg"].split("atlandı:", 1)[1].strip() for j in reversed(bot.journal[-400:])
                      if j.get("sym") == sig["sym"] and j["typ"] == "atla" and "atlandı:" in j["msg"]
                      and abs(j["t"] - (sig.get("created") or sig["t"])) < 600), "")
        if neden:
            d += f"\n🤖 Bot girmedi: {_h(neden[:90])}"
    return d


async def tg_durum_guncelle():
    for key, m in list(tg.meta.items()):
        if not key.startswith("s:") or key not in tg.msg or m.get("bitti"):
            continue
        sig = engine.by_id.get(key[2:])
        if not sig:
            m["bitti"] = 1
            continue
        d = sinyal_durumu(sig)
        if d == m.get("durum"):
            continue
        ilk = (m.get("durum") or "").split("\n📍")[0]
        if d.split("\n📍")[0] == ilk and time.time() - m.get("dt", 0) < 150:
            continue                                   # sadece fiyat satırı değişti: en fazla 2,5 dk'da bir güncelle
        text = m["base"] + "\n\n" + d
        mk = m.get("mk") or tg._markup(m.get("sym"))
        if m.get("photo"):
            if len(text) > 1024:
                continue
            js = await tg.api("editMessageCaption", chat_id=TG_CHAT, message_id=tg.msg[key], caption=text,
                              parse_mode="HTML", reply_markup=mk)
        else:
            js = await tg.api("editMessageText", chat_id=TG_CHAT, message_id=tg.msg[key], text=text,
                              parse_mode="HTML", reply_markup=mk, disable_web_page_preview=True)
        if js.get("ok") or "not modified" in str(js.get("description", "")):
            m["durum"] = d
            m["dt"] = time.time()
            if sig.get("st") in ST_TR_ or sig.get("st") == "dolmadı":
                pos = next((p for p in bot.positions if p.get("sig") == sig["id"] and p["st"] != "iptal"), None)
                if not pos or pos["st"] == "kapandı":
                    m["bitti"] = 1
            tg.persist()
        else:
            m["bitti"] = 1      # silinmiş / düzenlenemiyor
        await asyncio.sleep(0.5)


def bot_dusunce(sym):
    """'Bot bu hisse hakkında ne düşünüyor?' kartı."""
    today = datetime.now(ET).date().isoformat()
    sigs = [engine.slim(x) for x in engine.signals if x["sym"] == sym and x.get("day") == today][-12:]
    jr = [j for j in bot.journal if j.get("sym") == sym and j.get("day") == today][-15:]
    pos = [p for p in bot.open_positions() if p["sym"] == sym]
    fx = (levels(sym) or {}).get("fx") or {}
    return {"type": "dusun", "sym": sym, "sigs": sigs, "jr": jr, "pos": pos,
            "pat": fx.get("pat", []), "zones": fx.get("zones", []), "bil": bilanco_durum(sym),
            "fvg": fx.get("fvg") or [], "kanal": fx.get("kanal"), "yapi": fx.get("yapi"), "fib": fx.get("fib"),
            "sek": sektor.sektor_of(sym), "runner": scanner.runners.get(sym), "hava": HAVA.get("etiket")}


VIEWED = {}        # listede olmayan ama uygulamada açılan hisseler: 30 dk boyunca dakikalık veri çekilir


def viewed_syms():
    now = time.time()
    return [v for v, t in VIEWED.items() if now - t < 1800 and v not in SYMBOLS and v not in scanner.runners]


_m15_cache = {}


def m15_fetch(sym):
    """Kısa vade analizi için 60 günlük 15 dk mumlar (Yahoo, normal seans)."""
    try:
        return yahoo_mum(sym, "60d", "15m", False)
    except Exception:
        _YH["yedek"] += 1
    import pandas as pd, yfinance as yf
    df = yf.download(sym, period="60d", interval="15m", auto_adjust=False, progress=False, threads=False, prepost=False)
    if df is None or df.empty:
        return []
    if isinstance(df.columns, pd.MultiIndex):
        lv0 = df.columns.get_level_values(0)
        df = df[sym] if sym in lv0 else (df.xs(sym, axis=1, level=1) if sym in df.columns.get_level_values(1)
                                         else df.droplevel(1, axis=1))
    out = []
    for idx, r in df.iterrows():
        try:
            o, h, l, c = float(r["Open"]), float(r["High"]), float(r["Low"]), float(r["Close"])
            v = float(r["Volume"]) if r["Volume"] == r["Volume"] else 0.0
        except Exception:
            continue
        if c != c or o != o:
            continue
        ts = idx.tz_localize("UTC") if idx.tzinfo is None else idx
        out.append((int(ts.timestamp()), o, h, l, c, v))
    return out


async def get_m15(sym):
    hit = _m15_cache.get(sym)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    try:
        bars = await asyncio.to_thread(m15_fetch, sym)
    except Exception as e:
        log.warning("15 dk veri hatası %s: %s", sym, e)
        bars = hit[1] if hit else []
    if bars:
        _m15_cache[sym] = (time.time(), bars)
        if len(_m15_cache) > 60:
            _m15_cache.pop(min(_m15_cache, key=lambda k: _m15_cache[k][0]), None)
    return bars


async def analiz_payload(sym):
    d = await get_daily(sym)
    daily = []
    for x in d:
        try:
            daily.append((int(datetime.strptime(x[0], "%Y-%m-%d").replace(tzinfo=UTC).timestamp()),
                          x[1], x[2], x[3], x[4], x[5]))
        except Exception:
            continue
    m = await get_m15(sym)
    res = await asyncio.to_thread(analiz.full, daily, m)
    res.update(sym=sym, sektor=sektor.sektor_of(sym), t=int(time.time()))
    return res


def replay_payload(pid):
    pos = next((p for p in bot.positions if p.get("id") == pid), None)
    if not pos:
        return None
    sym = pos["sym"]
    t0 = (pos.get("et") or pos["opened"]) - 45 * 60
    t1 = (pos.get("xt") or time.time()) + 30 * 60
    bars = store.bars.get(sym) or {}
    rows = [bar_out(t, bars[t]) for t in sorted(bars) if t0 <= t <= t1]
    sig = engine.by_id.get(pos.get("sig")) or {}
    return {"type": "replay", "pos": pos, "bars": rows, "why": sig.get("why", []),
            "ad": sinyal.SETUP_AD.get(pos["setup"], pos["setup"])}


async def bot_loop():
    while True:
        await asyncio.sleep(2)
        try:
            await bot.manage()
        except Exception as e:
            log.warning("Bot döngüsü hatası: %s", e)


def compare_rows():
    """Tüm sinyaller vs botun seçtikleri vs botun gerçek işlemleri."""
    def pack(k, rs, extra=None):
        n = len(rs)
        row = {"k": k, "n": n, "wr": round(100 * sum(1 for r in rs if r > 0) / n, 1) if n else None,
               "avg": round(sum(rs) / n, 3) if n else None, "tot": round(sum(rs), 2)}
        if extra:
            row.update(extra)
        return row
    closed = [s for s in engine.signals if s.get("r") is not None and s["st"] in ("hedef", "stop", "süre")]
    chosen = {p["sig"] for p in bot.positions if p["st"] != "iptal"}
    real = [p for p in bot.positions if p["st"] == "kapandı" and p.get("r") is not None]
    return [pack("Tüm sinyaller (gölge)", [s["r"] for s in closed]),
            pack("Botun seçtikleri (gölge)", [s["r"] for s in closed if s["id"] in chosen]),
            pack("Botun gerçek işlemleri (Alpaca)", [p["r"] for p in real],
                 {"usd": round(sum(p["pnl"] for p in real), 2)})]


LAG = {"max": 0.0, "son": 0.0, "t": 0.0}


async def housekeeping():
    n = 0
    while True:
        t0 = time.monotonic()
        await asyncio.sleep(15)
        lag = time.monotonic() - t0 - 15
        LAG["son"] = round(lag, 1)
        if lag > LAG["max"] or time.time() - LAG["t"] > 3600:
            LAG["max"], LAG["t"] = round(max(lag, 0.0), 1), time.time()
        if lag > 8:
            log.warning("Ana döngü %.1f sn kilitlendi", lag)
        n += 1
        try:
            store.flush()
            mb = bellek_mb()
            BELLEK["mb"], BELLEK["max"] = mb, max(BELLEK["max"], mb)
            if mb > BELLEK_SINIR:
                bellek_acil()
            elif n % 20 == 0:  # 5 dk'da bir: eski mumları at, belleği sisteme geri ver
                store.prune(aktif_semboller())
                try:
                    engine.hafiflet(datetime.now(ET).date().isoformat())
                except Exception as e:
                    log.debug("Sinyal hafifletme hatası: %s", e)
                bellek_bosalt()
            if n % 240 == 0:   # saatte bir
                await cal.refresh()
                store.prune(aktif_semboller())
                store.prune_xvol()
            if backup.enabled and (n * 15) % BACKUP_SEC < 15:
                await backup.save(engine, bot)
            elif backup.enabled and YEDEK_ACIL[0] and time.time() - YEDEK_ACIL[0] > 60:
                YEDEK_ACIL[0] = 0
                await backup.save(engine, bot)
            elif backup.enabled and bot.dirty_days and time.time() - (backup.last_ok or 0) > 300:
                # İşlem açılıp kapandıkça dakikada bir yedekle: yeniden başlamada kayıt kaybolmasın
                await backup.save(engine, bot)
        except Exception as e:
            log.warning("Bakım hatası: %s", e)


# ----------------------------------------------------------------- uygulama
@asynccontextmanager
async def lifespan(app):
    if not SITE_PASSWORD:
        log.warning("SITE_PASSWORD boş: site şifresiz açık!")
    await cal.refresh(force=True)        # önce takvim: bellek kesimi işlem gününe göre hesaplanır
    store.load()
    sigs, botdays = await backup.restore()
    engine.load(sigs)
    bot.load(botdays)
    await bt_load()
    await kt_load()
    dis.st = backup.data.setdefault("dis", {"items": []})
    dinle.st = backup.data.setdefault("dinle", {"kanallar": {}})
    for _k in re.split(r"[,\s]+", os.getenv("TG_KANALLAR", "")):   # Render'da sabit liste: @a,@b
        if _k.strip():
            dinle.ekle(_k)
    dinle.on_msg = dis_oto
    learner.rebuild(engine.signals + BT["sigs"] + dis.as_signals())
    apply_ayar(backup.data.get("ayar"))
    if isinstance(backup.data.get("krt"), dict) and backup.data["krt"].get("sonuc"):
        KRT.update(sonuc=backup.data["krt"]["sonuc"], t=backup.data["krt"].get("t") or 0)
    if isinstance(backup.data.get("kk"), dict):
        for k_ in ("kayit", "alarm", "float", "gon", "sahip", "tgplan", "cizgi", "tahmin", "gece", "short"):
            if isinstance(backup.data["kk"].get(k_), type(KK[k_])):
                KK[k_] = backup.data["kk"][k_]
        _gor, _tek = [], []                           # aynı gün + hisse + seviye (±%1) çift kayıtlar: ilk kalır
        for r in KK["kayit"]:
            q_ = next((q for q in reversed(_gor[-60:]) if q["sym"] == r["sym"] and q["gun"] == r["gun"] and q.get("giris")
                       and r.get("giris") and abs(r["giris"] / q["giris"] - 1) <= 0.01), None)
            if q_ is not None:
                gor_ = not (q_.get("gizli") and r.get("gizli"))
                if r.get("kt") and not q_.get("kt"):      # kırılmış olan kalır
                    q_.clear()
                    q_.update(r)
                if gor_:
                    q_.pop("gizli", None)             # kanala giden kopya varsa kayıt görünür kalır
                continue
            _gor.append(r)
            _tek.append(r)
        KK["kayit"] = _tek
        for r in KK["kayit"]:                         # eski kayıtlar: K1/K2/K3'ü mum tepesine göre düzelt
            z = (r.get("tepe") or 0) if r.get("st") == "stop" else max(r.get("tepe") or 0, r.get("zirve") or 0)
            hed = [h for h in (r.get("hed") or []) if h]
            if r.get("kt") and r.get("st") != "sahte" and z:
                k_ = sum(1 for h in hed[:3] if z >= h)
                if k_ > (r.get("k") or 0):
                    r["k"] = k_
                    if k_ >= 3 and r.get("st") in ("stop", "kırıldı", "bitti"):
                        r["st"] = "K3"
    if isinstance(backup.data.get("liste"), dict):
        LISTE.update({k: v for k, v in backup.data["liste"].items() if k in ("gun", "t", "liste", "gecmis")})
        if LISTE.get("gun") == datetime.now(ET).date().isoformat():
            for x in LISTE.get("liste") or []:
                PLAN.liste_ekle(x["sym"], x["giris"], None, x["hedefler"], x.get("kat") or "liste", x.get("t"))
    if isinstance(backup.data.get("sicil"), dict):
        SICIL.update({k: v for k, v in backup.data["sicil"].items() if isinstance(v, (int, float))})
    if isinstance(backup.data.get("kosan_tg"), dict):
        KOSAN_TG.update({k: v for k, v in backup.data["kosan_tg"].items() if isinstance(v, (int, float))})
    pa_ = backup.data.get("plan_aktif")
    if isinstance(pa_, dict) and pa_.get("gun") == _gun_et():
        for s_, p_ in (pa_.get("planlar") or {}).items():
            if isinstance(p_, dict) and p_.get("giris") and s_ not in PLAN.planlar:
                PLAN.planlar[s_] = p_
                IZLE.setdefault(s_, {"t": time.time(), "kaynak": "kanal planı"})
                ensure_sym(s_)
        for s_, r_ in (pa_.get("retest") or {}).items():
            if isinstance(r_, dict) and r_.get("p"):
                PLAN.retest[s_] = r_
        log.info("Aktif planlar geri yüklendi: %d", len(PLAN.planlar))
    if isinstance(backup.data.get("plan_gecmis"), list) and not PLAN.gecmis:
        PLAN.gecmis[:] = [p for p in backup.data["plan_gecmis"] if isinstance(p, dict) and p.get("sym")][-300:]
    if isinstance(backup.data.get("kademe"), dict):
        KADEME.update({k: v for k, v in backup.data["kademe"].items() if k in ("gun", "ok", "say", "sym")})
    if isinstance(backup.data.get("girseydin"), dict):
        GIRSEYDIN.update(backup.data["girseydin"])
    if isinstance(backup.data.get("oto"), dict):
        OTO.update({k: v for k, v in backup.data["oto"].items() if k in ("pencere", "kotu", "ana", "t", "gun")})
    if isinstance(backup.data.get("tahmin"), dict):
        TAHMIN.update({k: v for k, v in backup.data["tahmin"].items() if k in ("t", "o") and isinstance(v, dict)})
        tahmin_temizle()
    if isinstance(backup.data.get("davet"), dict):
        DAVET.update({k: v for k, v in backup.data["davet"].items() if isinstance(v, dict)})
    if isinstance(backup.data.get("ogren_gunluk"), list):
        OGREN_GUNLUK[:] = [x for x in backup.data["ogren_gunluk"] if isinstance(x, dict) and x.get("b")][-40:]
    push.load(backup.data)
    tg.load(backup.data)
    for k_ in list(tg.msg):                     # sicil: yedekte olmayan eski Telegram sinyallerini de ekle
        if k_.startswith("s:") and k_[2:] not in SICIL and k_[2:] in engine.by_id:
            x_ = engine.by_id[k_[2:]]
            SICIL[k_[2:]] = int(x_.get("created") or x_.get("t") or time.time())
    feed_seed()
    bot.on_note = feed_bot_note
    bot.extra_mult = extra_mult
    bot.rejim = rejim_neden
    bot.sector_of = sektor.sektor_of
    engine.bilanco = bilanco_durum
    engine.hava = lambda: HAVA["etiket"]
    engine.gunluk = gunluk_trend
    PLAN.cgd = cgd_seviye
    bot.engel = eko_engel
    backup.record_start()
    await backup.save(engine, bot)
    try:
        await bot.reconcile()
    except Exception as e:
        log.warning("Bot senkron hatası: %s", e)
    tasks = [asyncio.create_task(f()) for f in (yahoo_loop, alpaca_loop, broadcaster, signal_loop, housekeeping,
                                                  scan_loop, bot_loop, fast_loop, news_loop, pattern_loop,
                                                  market_loop, push.loop, earnings_loop, bt_loop, tg.loop,
                                                  rapor_loop, uyanik_loop, font_task, tg_komut_loop, tg_takip_loop, dis_loop, dinle_loop, denetci_loop, spread_loop, kt_loop, piyasa_uyari_loop, eko_loop, gun_trend_loop, cgd_loop, hizli_kesif_loop, canli_onay_loop, acilis_loop, takip_loop, ani_loop, oto_loop, secili_saat_loop, haberci_loop, kanal_loop, saglik_loop, finnhub_loop, krt_loop, halt_loop)]
    yield
    for t in tasks:
        t.cancel()
    store.flush()
    await backup.save(engine, bot)


app = FastAPI(lifespan=lifespan)
from fastapi.middleware.gzip import GZipMiddleware
app.add_middleware(GZipMiddleware, minimum_size=800)   # veri tasarrufu: cevaplar ~%75 küçülür (Render bandwidth)
TOKEN = hashlib.sha256(f"{SITE_USER}:{SITE_PASSWORD}:abdbot".encode()).hexdigest() if SITE_PASSWORD else ""


def authorized(request: Request) -> bool:
    if not SITE_PASSWORD:
        return True
    if request.cookies.get("tk") == TOKEN:
        return True
    h = request.headers.get("authorization", "")
    if h.startswith("Basic "):
        try:
            u, _, p = base64.b64decode(h[6:]).decode("utf-8").partition(":")
        except Exception:
            return False
        return secrets.compare_digest(u, SITE_USER) and secrets.compare_digest(p, SITE_PASSWORD)
    return False


ADMIN_TOKEN = hashlib.sha256(f"admin:{ADMIN_PASSWORD}:abdbot".encode()).hexdigest() if ADMIN_PASSWORD else ""


def _basic(h):
    if not h.startswith("Basic "):
        return None, None
    try:
        u, _, p_ = base64.b64decode(h[6:]).decode("utf-8").partition(":")
        return u, p_
    except Exception:
        return None, None


def admin_mi(cookies, auth=""):
    """Yönetici mi? ADMIN_PASSWORD varsa onunla; yoksa (eski kurulum) site şifresini bilen yöneticidir.
    Hiç şifre yoksa kimse yönetici değildir: site herkese salt okunur açılır."""
    u, p_ = _basic(auth or "")
    if ADMIN_PASSWORD:
        return cookies.get("ak") == ADMIN_TOKEN or (p_ is not None and secrets.compare_digest(p_, ADMIN_PASSWORD))
    if SITE_PASSWORD:
        return cookies.get("tk") == TOKEN or (p_ is not None and secrets.compare_digest(p_, SITE_PASSWORD))
    return False


def is_admin(request: Request) -> bool:
    return admin_mi(request.cookies, request.headers.get("authorization", ""))


def sadece_admin():
    return JSONResponse({"hata": "Bu işlem sadece yönetici içindir"}, status_code=403)


def tg_link():
    if TG_LINK:
        return TG_LINK
    c = str(TG_CHAT or "")
    return f"https://t.me/{c[1:]}" if c.startswith("@") else ""


_SAYAC_T = {"gun": None, "set": set()}
SES_TR = {"pre": "öncesi seans", "regular": "piyasa açık", "post": "sonrası seans", "closed": "piyasa kapalı"}


def _anahtar(request):
    ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "") or "?").split(",")[0].strip()
    return hashlib.sha1(f"{ip}|{request.headers.get('user-agent', '')}|{date.today()}".encode()).hexdigest()[:12]


def sayac(tur=None, anahtar=None, sayfa=None, kaynak=None):
    """Ziyaretçi sayacı (sadece yönetici görür): günlük tekil kişi, açılış, tanıtım, sayfa ve kaynak."""
    g = datetime.now(TR).date().isoformat()
    S = backup.data.setdefault("sayac", {})
    d = S.setdefault(g, {"tekil": 0, "acilis": 0, "tanitim": 0, "sayfa": {}, "kaynak": {}})
    if _SAYAC_T["gun"] != g:
        _SAYAC_T.update(gun=g, set=set())
    if anahtar and anahtar not in _SAYAC_T["set"]:
        _SAYAC_T["set"].add(anahtar)
        d["tekil"] += 1
    if tur in ("acilis", "tanitim"):
        d[tur] += 1
    for alan, v in (("sayfa", sayfa), ("kaynak", kaynak)):
        if v:
            v = re.sub(r"[^\w.\-]", "", str(v))[:30] or "?"
            if v in d[alan] or len(d[alan]) < 40:
                d[alan][v] = d[alan].get(v, 0) + 1
    for k_ in sorted(S)[:-60]:
        S.pop(k_, None)
    backup.dirty = True


def site_kok():
    return SITE_URL


def bot_durum_kisa():
    son = max((x.get("created") or x.get("t") or 0 for x in engine.signals[-200:]), default=0)
    return {"calisiyor": bool(bot.active), "seans": SES_TR.get(cal.session(time.time()), ""), "son_sinyal": son or None}


def ask_login():
    return Response("Giriş gerekli", status_code=401)


LOGIN_HTML = """<!doctype html><html lang="tr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover"><meta name="theme-color" content="#0B2A22">
<meta name="apple-mobile-web-app-capable" content="yes"><meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="ABD·BOT"><link rel="apple-touch-icon" href="/apple-touch-icon.png">
<link rel="manifest" href="/manifest.webmanifest"><link rel="icon" href="/ikon-192.png">
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;600;700;800&display=swap" rel="stylesheet">
<title>ABD·BOT · Giriş</title><style>
body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:radial-gradient(120% 80% at 50% 0%,#14503F 0%,#0B2A22 60%);color:#EAF5EF;font:500 16px Inter,-apple-system,sans-serif}
form{width:100%;max-width:360px;margin:16px;padding:28px 22px;text-align:center;background:rgba(16,54,44,.85);border:1px solid #1E4A3E;border-radius:24px;backdrop-filter:blur(12px)}
img{width:76px;height:76px;border-radius:20px;margin-bottom:14px;box-shadow:0 10px 30px rgba(56,189,248,.25)}
h1{margin:0 0 4px;font-size:26px;font-weight:800;letter-spacing:-.5px}p{margin:0 0 22px;color:#8FB3A5;font-size:14px}
input{width:100%;box-sizing:border-box;font:600 16px Inter,sans-serif;padding:14px 16px;border-radius:14px;border:1px solid #2A5C4D;background:#0D3027;color:#EAF5EF;margin-bottom:12px;outline:none}
input:focus{border-color:#E9C46A}
button{width:100%;font:700 16px Inter,sans-serif;padding:14px;border:0;border-radius:14px;background:#E9C46A;color:#1A1405;cursor:pointer}
button:active{opacity:.85}
.err{color:#fca5a5;background:rgba(239,68,68,.12);border-radius:12px;padding:9px;font-size:14px;margin:0 0 12px}</style></head><body>
<form method="post" action="/giris"><img src="/ikon-192.png" alt=""><h1>ABD·BOT</h1><p>Canlı sinyal ve sanal işlem botu</p>
__ERR__<input type="password" name="sifre" placeholder="Şifre" autocomplete="current-password" autofocus required>
<button type="submit">Giriş yap</button></form>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<script>try{const W=window.Telegram&&Telegram.WebApp;if(W&&W.initData){W.ready();W.expand();const f=document.querySelector('form');
f.innerHTML='<img src="/ikon-192.png" alt=""><h1>ABD·BOT</h1><p>Telegram ile giriş yapılıyor…</p>';
fetch('/tg/webapp',{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json'},body:JSON.stringify({initData:W.initData})})
.then(r=>r.json()).then(j=>{if(j.ok)location.replace('/'+(location.search||''));else f.innerHTML+='<div class="err">'+(j.hata||'Giriş olmadı')+'</div>'})
.catch(()=>{f.innerHTML+='<div class="err">Bağlantı hatası</div>'})}}catch(e){}</script></body></html>"""


def login_page(err=""):
    msg = f'<div class="err">{err}</div>' if err else ""
    return HTMLResponse(LOGIN_HTML.replace("__ERR__", msg).replace("</title>", "</title>" + tanitim.OG.replace("__SITE__", site_kok()), 1),
                        headers={"Cache-Control": "no-store"})



@app.get("/api/tape")
def api_tape(sym: str):
    """Hisse sayfası Time & Sales: son IEX işlemleri + alış/satış kotesi."""
    sym = sym.upper()
    a = AKIS.get(sym) or {}
    k = KOTE.get(sym)
    return {"sym": sym, "son": list(reversed((a.get("son") or [])[-20:])),
            "bid": k[0] if k else None, "ask": k[1] if k else None, "spr": spread_yuzde(sym), "ab": akis_ozet(sym),
            "prof": hacim_profili(sym), "float": (KK["float"].get(sym) or [None, None])[1],
            "alarm": [x for x in KK["alarm"] if x["sym"] == sym], "gecmis": hisse_gecmis(sym),
            "fd": float_donus(sym)}


@app.get("/api/hisse")
async def api_hisse(request: Request, sym: str, bars: int = 0):
    """Uygulamanın hisse sayfası: fiyat, plan, akış, kote, float, SEC, haber, geçmiş (+ bugünün 1 dk mumları)."""
    if not authorized(request):
        return JSONResponse({"hata": "giriş gerekli"}, status_code=401)
    sym = re.sub(r"[^A-Z.\-]", "", sym.upper())[:8]
    if not sym:
        return JSONResponse({"hata": "hisse yok"}, status_code=400)
    VIEWED[sym] = time.time()
    if sym not in store.bars:
        ensure_sym(sym)
        try:
            rd = await asyncio.to_thread(yahoo_fetch, [sym], "5d")
            if rd and rd.get(sym):
                store.merge_yahoo(sym, rd[sym])
        except Exception as e:
            log.debug("Hisse verisi alınamadı %s: %s", sym, e)
    sm = summary(sym) or {}
    p = PLAN.planlar.get(sym)
    kr = next((r for r in reversed(KK["kayit"]) if r["sym"] == sym and r["gun"] == _gun_et()), None)
    plan = None
    if p:
        plan = {"giris": p["giris"], "stop": p["stop"], "hed": p["hedefler"][:3], "st": p.get("st"),
                "tur": " + ".join(planmod.TUR_AD.get(t, t) for t in p.get("tur") or [])}
    elif kr:
        plan = {"giris": kr["giris"], "stop": kr["stop"], "hed": kr["hed"], "st": kr["st"], "sonuc": _kk_sonuc(kr)[0]}
    r_ = scanner.runners.get(sym) or {}
    n_ = r_.get("news") or {}
    k = KOTE.get(sym)
    out = {"sym": sym, "p": sm.get("p") or fiyat(sym), "ch": sm.get("ch"), "plan": plan, "ab": akis_ozet(sym),
           "bid": k[0] if k else None, "ask": k[1] if k else None, "spr": spread_yuzde(sym),
           "son": list(reversed(((AKIS.get(sym) or {}).get("son") or [])[-25:])),
           "float": (KK["float"].get(sym) or [None, None])[1], "fd": float_donus(sym),
           "sec": (r_.get("sec") or {}).get("kind"), "haber": tr_or(n_.get("headline")) if n_ else None,
           "gun_pct": r_.get("pct_now") if r_.get("pct_now") is not None else r_.get("pct"),
           "poc": (hacim_profili(sym) or {}).get("poc"), "gecmis": hisse_gecmis(sym),
           "zincir": PLAN_ZINCIR.get((KK["tgplan"].get(sym) or {}).get("key"), [])[-6:],
           "alarm": [x for x in KK["alarm"] if x["sym"] == sym], "girseydin": girseydin_listesi(sym, sm.get("p") or fiyat(sym)),
           "cizgi": [c for c in KK["cizgi"] if c["sym"] == sym and c["gun"] == _gun_et()], "komisyon": KOMISYON}
    tur_ = (p or {}).get("tur") or (kr or {}).get("tur") or []
    try:
        if p:
            out["ih"] = tutma_ihtimali(_oz(p["giris"], p.get("tur"), spread_yuzde(sym), p.get("puan"), time.time()))
    except Exception:
        pass
    try:
        out["kurulum"] = kurulum_gecmisi(tur_)
        g0 = next((g for g in out["girseydin"] if g.get("kt")), None) or (out["girseydin"][0] if out["girseydin"] else None)
        gir_ = (g0 or {}).get("giris") or (plan or {}).get("giris")
        c_ = _BENZER.get(sym)
        if c_ and time.time() - c_[0] < 90 and c_[1] == gir_:
            out["benzer"] = c_[2]
        else:
            out["benzer"] = await asyncio.to_thread(benzer_kirilimlar, sym, gir_, (g0 or {}).get("kt")) if gir_ else []
            _BENZER[sym] = (time.time(), gir_, out["benzer"])
            if len(_BENZER) > 40:
                _BENZER.pop(min(_BENZER, key=lambda k: _BENZER[k][0]), None)
    except Exception as e:
        log.debug("benzer/kurulum hatası %s: %s", sym, e)
    if bars:
        bs = store.bars.get(sym) or {}
        t0 = datetime.now(ET).replace(hour=4, minute=0, second=0, microsecond=0).timestamp()
        B = [[t, *[round(v, 4) for v in bs[t][:4]], int(bs[t][4] or 0)] for t in sorted(bs) if t >= t0]
        if not B:
            B = [[t, *[round(v, 4) for v in bs[t][:4]], int(bs[t][4] or 0)] for t in sorted(bs)[-390:]]
        out["bars"] = B[-480:]
    return out


@app.get("/api/bildirim")
def api_bildirim(request: Request):
    if not authorized(request):
        return JSONResponse({"hata": "giriş gerekli"}, status_code=401)
    return {"liste": list(reversed(BILDIRIM[-60:]))}


HABER_C = {}


def _haber_cek(sym):
    """Finnhub ücretsiz şirket haberleri: son 3 gün, en yeni 8 başlık."""
    key = os.getenv("FINNHUB_KEY", "")
    if not key:
        return []
    bit = datetime.now(ET).date()
    r = httpx.get("https://finnhub.io/api/v1/company-news", timeout=8,
                  params={"symbol": sym, "from": str(bit - timedelta(days=3)), "to": str(bit), "token": key})
    L = r.json() if r.status_code == 200 else []
    out = []
    for h in sorted(L if isinstance(L, list) else [], key=lambda x: -(x.get("datetime") or 0))[:8]:
        b = str(h.get("headline") or "").strip()
        if b:
            out.append({"t": int(h.get("datetime") or 0), "k": str(h.get("source") or "")[:30], "b": tr_or(b)[:200],
                        "u": str(h.get("url") or "")[:400]})
    return out


@app.get("/api/haber")
async def api_haber(request: Request, sym: str):
    """Hisse sayfası haber listesi (10 dk önbellek, en fazla 40 hisse tutulur)."""
    if not authorized(request):
        return JSONResponse({"hata": "giriş gerekli"}, status_code=401)
    sym = re.sub(r"[^A-Z.\-]", "", sym.upper())[:8]
    c = HABER_C.get(sym)
    if c and time.time() - c[0] < 600:
        return {"liste": c[1]}
    try:
        L = await asyncio.to_thread(_haber_cek, sym)
    except Exception as e:
        log.debug("Haber alınamadı %s: %s", sym, e)
        L = c[1] if c else []
    HABER_C[sym] = (time.time(), L)
    if len(HABER_C) > 40:
        HABER_C.pop(min(HABER_C, key=lambda k: HABER_C[k][0]), None)
    return {"liste": L}


def hafta_ozet():
    """Son 7 günün karnesi: kırılım, K1'e ulaşan, isabet."""
    bas = str((datetime.now(ET) - timedelta(days=6)).date())
    son = [r for r in KK["kayit"] if r["gun"] >= bas and _gorunur(r) and r["st"] not in ("bekliyor", "kırılmadı", "onaysız")]
    kaz = sum(1 for r in son if _kk_sonuc(r)[2] is True)
    kay = sum(1 for r in son if _kk_sonuc(r)[2] is False)
    return {"kirilan": len(son), "kazanan": kaz, "kaybeden": kay, "wr": round(100 * kaz / (kaz + kay)) if kaz + kay else None}


@app.get("/api/canli")
def api_canli():
    L = canli_listesi()
    tp, gun = {}, _gun_et()                                     # bugün kırılan planların kalıcı zirve yüzdesi
    for r in KK["kayit"][-80:]:
        if r["gun"] == gun and r.get("kt") and _gorunur(r):
            z = _tepe_pct(r)
            if z is not None:
                tp[r["sym"]] = max(z, tp.get(r["sym"], -99))
    for x in L:
        if x.get("sym") in tp:
            x["tepe"] = tp[x["sym"]]
    return {"liste": L, "piyasa": piyasa_satir(), "t": int(time.time())}


@app.get("/api/kk")
def api_kk():
    """Kırılım karnesi + radar + haftanın dersleri + kural testi + sağlık."""
    return {"karne": karne_ozet(None, 30), "bugun": karne_ozet(_gun_et()), "radar": radar_listesi(), "ders": ders_listesi(7),
            "kural": kural_karnesi(7), "test": KRT.get("sonuc"), "test_t": KRT.get("t"), "test_run": KRT["running"],
            "test_prog": KRT.get("prog"), "saglik": saglik_satirlari(), "cizgi": cizgi_karne(), "ogrenme": ogrenme_ozet(), "gece": gece_ozet(), "hafta": hafta_ozet()}


@app.post("/api/kuraltest")
async def api_kuraltest(request: Request):
    if not authorized(request):
        return JSONResponse({"ok": 0, "hata": "giriş gerekli"}, status_code=401)
    KRT["istek"] = 1
    return {"ok": 1, "running": KRT["running"]}


@app.post("/api/alarm")
async def api_alarm(req: Request):
    if not authorized(req):
        return JSONResponse({"ok": False, "hata": "giriş gerekli"}, status_code=401)
    d = await req.json()
    sym = str(d.get("sym", "")).upper().strip()[:8]
    try:
        f_ = float(str(d.get("fiyat")).replace(",", "."))
    except Exception:
        return {"ok": False, "hata": "fiyat"}
    if not re.fullmatch(r"[A-Z.\-]{1,8}", sym) or f_ <= 0:
        return {"ok": False, "hata": "hisse"}
    if len(KK["alarm"]) >= 20:
        return {"ok": False, "hata": "en fazla 20 alarm"}
    px = fiyat(sym)
    yon = d.get("yon") or ("alt" if px and f_ < px else "ust")
    al = {"id": secrets.token_hex(4), "sym": sym, "fiyat": f_, "yon": "alt" if yon == "alt" else "ust", "t": int(time.time())}
    KK["alarm"].append(al)
    ensure_sym(sym)
    izle_guncelle()
    kk_kaydet()
    if sym not in KK["float"]:
        _gorev(float_al(sym))
    return {"ok": True, "alarm": al}


@app.post("/api/cizgi")
async def api_cizgi(req: Request):
    if not authorized(req):
        return JSONResponse({"ok": False, "hata": "giriş gerekli"}, status_code=401)
    d = await req.json()
    sym = str(d.get("sym", "")).upper().strip()[:8]
    try:
        f_ = round(float(str(d.get("fiyat")).replace(",", ".")), 4)
    except Exception:
        return {"ok": False, "hata": "fiyat"}
    if not re.fullmatch(r"[A-Z.\-]{1,8}", sym) or f_ <= 0:
        return {"ok": False, "hata": "hisse"}
    gun = _gun_et()
    if sum(1 for c in KK["cizgi"] if c["sym"] == sym and c["gun"] == gun) >= 4:
        return {"ok": False, "hata": "bir hisseye en fazla 4 çizgi"}
    px = fiyat(sym)
    c_ = {"id": secrets.token_hex(4), "sym": sym, "fiyat": f_, "gun": gun, "t": int(time.time()),
          "st": "kırıldı" if px and px >= f_ else "bekliyor", "kt": int(time.time()) if px and px >= f_ else None,
          "zirve": px if px and px >= f_ else None, "puan": d.get("puan")}
    KK["cizgi"].append(c_)
    del KK["cizgi"][:-120]
    ensure_sym(sym)
    izle_guncelle()
    kk_kaydet()
    return {"ok": True, "cizgi": c_}


def _mum_aralik(sym, t0, t1):
    """t0..t1 arası 1 dk OHLCV: önce bellek, yoksa veritabanı."""
    b = store.bars.get(sym) or {}
    L = [[t, *b[t][:5]] for t in sorted(b) if t0 <= t <= t1]
    if len(L) < 10:
        try:
            L = [list(x) for x in store.db.execute("SELECT ts, o, h, l, c, v FROM bars WHERE symbol=? AND ts BETWEEN ? AND ? ORDER BY ts",
                                                     (sym, t0, t1)).fetchall()]
        except Exception:
            L = []
    return [[int(x[0]), *[round(v or 0, 4) for v in x[1:5]], int(x[5] or 0)] for x in L]


_OYUN_C = {}


@app.get("/api/oyun/grafik")
def api_oyun_grafik(request: Request):
    """Grafik okuma / çizgi avcısı: geçmiş gerçek bir kırılım (öncesi 40 dk + sonrası 60 dk) ve sonucu."""
    if not authorized(request):
        return JSONResponse({"hata": "giriş gerekli"}, status_code=401)
    A = [r for r in KK["kayit"] if r.get("kt") and _kk_sonuc(r)[2] is not None and r["gun"] != _gun_et()]
    random.shuffle(A)
    for r in A[:12]:
        kt = int(r["kt"] // 60 * 60)
        B = _OYUN_C.get(r["id"]) or _mum_aralik(r["sym"], kt - 40 * 60, kt + 60 * 60)
        if len(B) < 50:
            continue
        _OYUN_C[r["id"]] = B
        if len(_OYUN_C) > 30:
            _OYUN_C.pop(next(iter(_OYUN_C)))
        ok = _kk_sonuc(r)[2]
        return {"ok": True, "id": r["id"], "sym": r["sym"], "gun": r["gun"], "bars": B, "kt": kt, "giris": r["giris"],
                "stop": r.get("stop"), "hed": r.get("hed"), "tuttu": ok, "sonuc": _kk_sonuc(r)[0], "tepe": _tepe_pct(r),
                "tur": " + ".join(planmod.TUR_AD.get(t, t) for t in (r.get("tur") or []))}
    return {"ok": False, "hata": "Henüz oyun için yeterli geçmiş kırılım yok. Birkaç gün sonra tekrar dene."}


def _tahmin_sonuc():
    """Canlı tahminleri sonuçlandır: plan kırıldı mı (fiyat girişi geçti mi) ve K1'e gitti mi."""
    deg = False
    for t_ in KK["tahmin"][-120:]:
        if t_.get("dogru") is not None:
            continue
        r = next((x for x in reversed(KK["kayit"]) if x["sym"] == t_["sym"] and x["gun"] == t_["gun"]
                  and abs(x["giris"] - t_["giris"]) / t_["giris"] < 0.005), None)
        kirdi = None
        if r is not None and r.get("kt"):
            kirdi = r["st"] != "sahte"                     # sahte kırılım = kırmadı sayılır
        elif r is None and t_["gun"] == _gun_et():
            z = _zirve_since(t_["sym"], t_["t"])
            kirdi = True if z and z >= t_["giris"] * 1.002 else None
        elif t_["gun"] != _gun_et():                       # gün bitti, kırılım kaydı yok
            B = _mum_aralik(t_["sym"], t_["t"], t_["t"] + 8 * 3600)
            kirdi = bool(B and max(b[2] for b in B) >= t_["giris"] * 1.002) if r is None else False
        if kirdi is None:
            continue
        t_["kirdi"] = kirdi
        t_["dogru"] = (t_["tahmin"] == "kirar") == kirdi
        deg = True
    if deg:
        kk_kaydet()


@app.get("/api/oyun")
def api_oyun(request: Request):
    if not authorized(request):
        return JSONResponse({"hata": "giriş gerekli"}, status_code=401)
    _tahmin_sonuc()
    T = KK["tahmin"]
    S = [t for t in T if t.get("dogru") is not None]
    seri = 0
    for t in reversed(S):
        if not t["dogru"]:
            break
        seri += 1
    bek = [x for x in canli_listesi() if x.get("st") in ("bekliyor", "yaklasiyor", "yaklaşıyor")]
    return {"bugun": [t for t in T if t["gun"] == _gun_et()], "bekleyen": bek[:12],
            "puan": sum(10 for t in S if t["dogru"]), "dogru": sum(1 for t in S if t["dogru"]), "n": len(S), "seri": seri,
            "son": list(reversed(S[-10:]))}


@app.post("/api/oyun/tahmin")
async def api_oyun_tahmin(req: Request):
    if not authorized(req):
        return JSONResponse({"ok": False}, status_code=401)
    d = await req.json()
    sym = str(d.get("sym", "")).upper()[:8]
    try:
        g = float(d.get("giris"))
    except Exception:
        return {"ok": False, "hata": "giriş"}
    th = "kirar" if d.get("tahmin") == "kirar" else "kirmaz"
    gun = _gun_et()
    eski = next((t for t in KK["tahmin"] if t["sym"] == sym and t["gun"] == gun and abs(t["giris"] - g) < 1e-6), None)
    if eski:
        if eski.get("dogru") is not None:
            return {"ok": False, "hata": "bu planın sonucu belli oldu"}
        eski["tahmin"] = th
    else:
        KK["tahmin"].append({"sym": sym, "giris": g, "tahmin": th, "gun": gun, "t": int(time.time()), "px": fiyat(sym)})
        del KK["tahmin"][:-200]
    kk_kaydet()
    return {"ok": True}


@app.delete("/api/cizgi/{cid}")
def api_cizgi_sil(cid: str, request: Request):
    if not authorized(request):
        return JSONResponse({"ok": False}, status_code=401)
    KK["cizgi"] = [x for x in KK["cizgi"] if x["id"] != cid]
    kk_kaydet()
    return {"ok": True}


def cizgi_karne():
    C = [c for c in KK["cizgi"] if c["st"] in ("kırıldı", "bitti") and c.get("kt")]
    tp = [round((c["zirve"] / c["fiyat"] - 1) * 100, 1) for c in C if c.get("zirve")]
    return {"n": len(KK["cizgi"]), "kirilan": len(C), "tuttu": sum(1 for c in C if (c.get("zirve") or 0) >= c["fiyat"] * 1.02),
            "geri": sum(1 for c in C if c.get("geri")), "ort_tepe": round(sum(tp) / len(tp), 1) if tp else None,
            "puan": round(sum(c["puan"] for c in KK["cizgi"] if c.get("puan") is not None) / max(1, sum(1 for c in KK["cizgi"] if c.get("puan") is not None))) if any(c.get("puan") is not None for c in KK["cizgi"]) else None,
            "liste": [dict(c, tepe=round((c["zirve"] / c["fiyat"] - 1) * 100, 1) if c.get("zirve") and c.get("kt") else None) for c in reversed(KK["cizgi"][-12:])]}


@app.delete("/api/alarm/{aid}")
def api_alarm_sil(aid: str, request: Request):
    if not authorized(request):
        return JSONResponse({"ok": False}, status_code=401)
    KK["alarm"] = [x for x in KK["alarm"] if x["id"] != aid]
    kk_kaydet()
    return {"ok": True}

@app.get("/eski")
async def index_eski(request: Request):
    return await index(request)


@app.get("/")
async def index(request: Request):
    if not authorized(request):
        return login_page()
    if not is_admin(request):
        try:
            sayac("acilis", _anahtar(request))
        except Exception:
            pass
    sayfa = "eski.html" if request.url.path == "/eski" and (BASE / "eski.html").exists() else "index.html"
    resp = HTMLResponse((BASE / sayfa).read_text(encoding="utf-8").replace("__SITE__", site_kok()),
                        headers={"Cache-Control": "no-store"})
    if SITE_PASSWORD:
        tgw = bool(request.cookies.get("tgw"))      # Telegram Web (iframe) içinde: çerez üçüncü taraf bağlamında da gitsin
        resp.set_cookie("tk", TOKEN, max_age=30 * 86400, httponly=True, samesite="none" if tgw else "lax",
                        secure=tgw or request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https")
    return resp


_login_fail = {"n": 0, "t": 0.0}


def tg_initdata(init):
    """Telegram Mini App kimlik doğrulaması (initData HMAC). Geçerliyse kullanıcı bilgisi, değilse None."""
    from urllib.parse import parse_qsl
    if not TG_TOKEN or not init:
        return None
    pairs = dict(parse_qsl(init, keep_blank_values=True))
    h = pairs.pop("hash", "")
    dcs = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", TG_TOKEN.encode(), hashlib.sha256).digest()
    if not hmac.compare_digest(hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest(), h):
        return None
    try:
        if time.time() - int(pairs.get("auth_date", "0")) > 86400:
            return None
        return json.loads(pairs.get("user") or "{}")
    except Exception:
        return None


@app.post("/tg/webapp")
async def tg_webapp(request: Request):
    """Telegram içinden açılan uygulama: şifre sormadan, Telegram hesabıyla giriş (sadece kanal yöneticileri)."""
    try:
        d = await request.json()
    except Exception:
        d = {}
    u = tg_initdata(d.get("initData", ""))
    if not u:
        return JSONResponse({"ok": 0, "hata": "Telegram doğrulaması geçmedi"})
    if not await _admin_mi(u.get("id")):
        return JSONResponse({"ok": 0, "hata": "Bu uygulamayı sadece kanal yöneticileri açabilir"})
    resp = JSONResponse({"ok": 1})
    if SITE_PASSWORD:
        resp.set_cookie("tk", TOKEN, max_age=30 * 86400, httponly=True, samesite="none", secure=True)
        resp.set_cookie("tgw", "1", max_age=30 * 86400, httponly=True, samesite="none", secure=True)
    if ADMIN_PASSWORD:
        resp.set_cookie("ak", ADMIN_TOKEN, max_age=30 * 86400, httponly=True, samesite="none", secure=True)
    return resp


@app.post("/giris")
async def giris(request: Request):
    """Site şifresi → ziyaretçi; yönetici şifresi (ADMIN_PASSWORD) → yönetici (ayarlar açılır)."""
    from urllib.parse import parse_qs
    if not SITE_PASSWORD and not ADMIN_PASSWORD:
        return Response(status_code=303, headers={"Location": "/"})
    # Kaba kuvvet denemelerine karşı: üst üste 5 hatalı denemeden sonra 60 sn bekletir
    if _login_fail["n"] >= 5 and time.time() - _login_fail["t"] < 60:
        return login_page("Çok fazla hatalı deneme. 1 dakika sonra tekrar dene.")
    body = (await request.body()).decode("utf-8", "ignore")
    pw = (parse_qs(body).get("sifre") or [""])[0]
    adm = bool(ADMIN_PASSWORD) and secrets.compare_digest(pw, ADMIN_PASSWORD)
    ziy = bool(SITE_PASSWORD) and secrets.compare_digest(pw, SITE_PASSWORD)
    if not adm and not ziy:
        _login_fail["n"] += 1
        _login_fail["t"] = time.time()
        await asyncio.sleep(1)
        return login_page("Şifre yanlış.")
    _login_fail["n"] = 0
    resp = Response(status_code=303, headers={"Location": "/"})
    gv = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    if SITE_PASSWORD:
        resp.set_cookie("tk", TOKEN, max_age=30 * 86400, httponly=True, samesite="lax", secure=gv)
    if adm:
        resp.set_cookie("ak", ADMIN_TOKEN, max_age=30 * 86400, httponly=True, samesite="lax", secure=gv)
    return resp


@app.get("/yonetici")
async def yonetici_sayfa(request: Request):
    """Yönetici girişi (site herkese açıkken de)."""
    if is_admin(request):
        return Response(status_code=303, headers={"Location": "/"})
    return login_page("" if ADMIN_PASSWORD or SITE_PASSWORD else "Render'da ADMIN_PASSWORD girilmemiş.")


@app.get("/cikis")
async def cikis_yap(request: Request):
    resp = Response(status_code=303, headers={"Location": "/"})
    resp.delete_cookie("ak")
    return resp


MANIFEST = {
    "name": "ABD·BOT", "short_name": "ABD·BOT", "description": "ABD borsası canlı sinyal ve sanal işlem botu",
    "start_url": "/", "scope": "/", "display": "standalone", "orientation": "portrait",
    "background_color": "#0B2A22", "theme_color": "#0B2A22", "lang": "tr",
    "icons": [
        {"src": "/ikon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
        {"src": "/ikon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
    ],
}
SW_JS = """// ABD·BOT servis çalışanı: uygulama olarak yüklenebilmesi için. Canlı veri asla önbelleğe alınmaz.
const C='abdbot-v2';
self.addEventListener('install',e=>{self.skipWaiting();e.waitUntil(caches.open(C).then(c=>c.addAll(['/ikon-192.png','/ikon-512.png'])))});
self.addEventListener('activate',e=>e.waitUntil(self.clients.claim()));
self.addEventListener('fetch',e=>{const u=new URL(e.request.url);
  if(u.pathname.startsWith('/ikon-'))e.respondWith(caches.match(e.request).then(r=>r||fetch(e.request)));});
self.addEventListener('push',e=>{let d={};try{d=e.data.json()}catch(x){d={title:'ABD·BOT',body:e.data?e.data.text():''}}
  e.waitUntil(self.registration.showNotification(d.title||'ABD·BOT',{body:d.body||'',tag:d.tag||undefined,renotify:!!d.tag,
    icon:'/ikon-192.png',badge:'/ikon-192.png',data:{url:d.url||'/'},vibrate:d.vib?[220,90,220,90,420]:undefined,requireInteraction:!!d.vib}))});
self.addEventListener('notificationclick',e=>{e.notification.close();const url=(e.notification.data&&e.notification.data.url)||'/';
  e.waitUntil(self.clients.matchAll({type:'window',includeUncontrolled:true}).then(cs=>{for(const c of cs){if('focus' in c){c.focus();return}}
    return self.clients.openWindow(url)}))});
"""


@app.get("/manifest.webmanifest")
async def manifest():
    return JSONResponse(MANIFEST, media_type="application/manifest+json")


@app.get("/sw.js")
async def sw():
    return Response(SW_JS, media_type="application/javascript", headers={"Cache-Control": "no-cache"})


@app.get("/ikon-192.png")
async def ikon192():
    return Response(ikon.ICON192, media_type="image/png", headers={"Cache-Control": "public, max-age=604800"})


@app.get("/ikon-512.png")
async def ikon512():
    return Response(ikon.ICON512, media_type="image/png", headers={"Cache-Control": "public, max-age=604800"})


@app.get("/apple-touch-icon.png")
async def apple_icon():
    return Response(ikon.APPLE, media_type="image/png", headers={"Cache-Control": "public, max-age=604800"})


@app.api_route("/saglik", methods=["GET", "HEAD"])
async def saglik():
    # Şifresiz, veri içermez. Uyanık tutma servisi (UptimeRobot) bunu yoklar.
    return Response("ok", media_type="text/plain")


@app.get("/tg-giris")
async def tg_giris_sayfa(request: Request):
    if not authorized(request):
        return login_page()
    if not is_admin(request):
        return HTMLResponse("Bu sayfa sadece yönetici içindir.", status_code=403)
    if not SITE_PASSWORD:
        return HTMLResponse("Önce Render'da SITE_PASSWORD gir; bu sayfa şifresiz sitede açılmaz.", status_code=403)
    return HTMLResponse(dinleyici.GIRIS_HTML.replace("__DURUM__", _h(dinle.status)),
                        headers={"Cache-Control": "no-store"})


@app.post("/api/tg-giris")
async def tg_giris_api(request: Request):
    if not authorized(request) or not SITE_PASSWORD:
        return JSONResponse({"hata": "giriş gerekli"}, status_code=401)
    if not is_admin(request):
        return sadece_admin()
    try:
        d = await request.json()
    except Exception:
        return JSONResponse({"hata": "geçersiz veri"}, status_code=400)
    adim = d.get("adim")
    try:
        if adim == "kod":
            r = await dinle.giris_kod(str(d.get("tel") or ""))
        elif adim == "onay":
            r = await dinle.giris_onay(kod=str(d.get("kod") or ""))
        elif adim == "sifre":
            r = await dinle.giris_onay(sifre=str(d.get("sifre") or ""))
        else:
            r = {"hata": "bilinmeyen adım"}
    except Exception as e:
        r = {"hata": str(e)[:150]}
    return JSONResponse(r, headers={"Cache-Control": "no-store"})


@app.post("/api/ayar")
async def ayar_kaydet(request: Request):
    if not authorized(request):
        return JSONResponse({"hata": "giriş gerekli"}, status_code=401)
    if not is_admin(request):
        return sadece_admin()
    try:
        d = await request.json()
    except Exception:
        return JSONResponse({"hata": "geçersiz veri"}, status_code=400)
    apply_ayar(d)
    backup.data["ayar"] = {**{k: BOT_CFG[k] for k in AYAR_DEF}, **PUSH_PREF, "kapali": BOT_CFG.get("kapali", []), "zorla": BOT_CFG.get("zorla", [])}
    backup.dirty = True
    bot.ver += 1
    asyncio.create_task(backup.save(engine, bot))
    return JSONResponse({"ok": 1, "cfg": BOT_CFG, "push": PUSH_PREF})


@app.get("/api/kurgular")
async def api_kurgular(request: Request):
    if not authorized(request):
        return JSONResponse({"hata": "giriş gerekli"}, status_code=401)
    try:
        gun = max(1, min(90, int(request.query_params.get("gun") or 30)))
    except ValueError:
        gun = 30
    return JSONResponse({"list": kurgu_istat(gun)})


@app.post("/api/simulasyon")
async def api_simulasyon(request: Request):
    if not authorized(request):
        return JSONResponse({"hata": "giriş gerekli"}, status_code=401)
    if not is_admin(request):
        return sadece_admin()
    try:
        p = await request.json()
    except Exception:
        p = {}
    try:
        return JSONResponse(await asyncio.to_thread(simulasyon, p))
    except Exception as e:
        return JSONResponse({"hata": str(e)[:120]})


@app.post("/api/yz")
async def api_yz(request: Request):
    if not authorized(request):
        return JSONResponse({"hata": "giriş gerekli"}, status_code=401)
    if not is_admin(request):
        return sadece_admin()
    try:
        d = await request.json()
    except Exception:
        d = {}
    if not YZM.hazir:
        return JSONResponse({"metin": "Yapay zekâ kapalı: Render Environment'a GEMINI_API_KEY girilmeli.", "kaynak": []})
    sym = re.sub(r"[^A-Z.\-]", "", str(d.get("s") or "").upper())[:8]
    q = str(d.get("q") or "").strip()[:500]
    if q:
        txt, kay = await YZM.sor(q + (f" (konu hisse: {sym})" if sym else ""),
                                 yz_bot_ozeti() + ("\n" + yz_hisse_metni(sym) if sym else ""))
    elif sym:
        sm = summary(sym) or {}
        txt, kay = await YZM.analiz(sym, {"ad": ADLAR_TR.get(sym, ""), "p": sm.get("p"), "ch": sm.get("ch"),
                                          "metin": yz_hisse_metni(sym)})
    else:
        return JSONResponse({"hata": "hisse ya da soru yok"}, status_code=400)
    return JSONResponse({"metin": txt or f"Yapay zekâ şu an cevap veremedi ({YZM.durum}). Biraz sonra tekrar dene.",
                         "kaynak": kay or [], "ara": (YZM.arastirma(sym) or {}).get("d") if sym else None})


@app.get("/api/neden")
async def api_neden(request: Request):
    if not authorized(request):
        return JSONResponse({"hata": "giriş gerekli"}, status_code=401)
    sym = re.sub(r"[^A-Z.\-]", "", (request.query_params.get("s") or "").upper())[:8]
    if not sym:
        return JSONResponse({"hata": "hisse yok"}, status_code=400)
    return JSONResponse({"sym": sym, "satir": neden_rapor(sym)})


@app.post("/api/kosantest")
async def api_kosantest(request: Request):
    if not authorized(request):
        return JSONResponse({"hata": "giriş gerekli"}, status_code=401)
    if not is_admin(request):
        return sadece_admin()
    if not KT["running"]:
        KT["istek"] = 1
    return JSONResponse({"ok": 1, "running": KT["running"]})


@app.get("/api/gunluk")
async def api_gunluk(request: Request):
    if not authorized(request):
        return JSONResponse({"hata": "giriş gerekli"}, status_code=401)
    try:
        gun = max(1, min(365, int(request.query_params.get("gun") or 30)))
    except ValueError:
        gun = 30
    return JSONResponse({"list": gunluk_payload(gun)})


@app.get("/api/karsilastir")
async def api_karsilastir(request: Request):
    if not authorized(request):
        return JSONResponse({"hata": "giriş gerekli"}, status_code=401)
    syms = [x for x in re.split(r"[\s,;]+", (request.query_params.get("s") or "").upper()) if tarayici.SYM_RE.match(x)][:4]
    d = request.query_params.get("d") or "gun"
    if d not in ("gun", "hafta", "ay", "3ay", "yil"):
        d = "gun"
    return JSONResponse({"seri": await karsilastir_payload(syms, d) if syms else {}})


@app.post("/api/gecmis")
async def gecmis_baslat(request: Request):
    if not authorized(request):
        return JSONResponse({"hata": "giriş gerekli"}, status_code=401)
    if not is_admin(request):
        return sadece_admin()
    try:
        d = await request.json()
    except Exception:
        d = {}
    n = int(min(25, max(3, int(d.get("gun") or 15))))
    if BT["running"]:
        return JSONResponse({"ok": 0, "durum": "zaten çalışıyor"})
    BT["bekliyor"] = n
    _bt_ver[0] += 1
    acik = cal.session(time.time()) == "regular"
    return JSONResponse({"ok": 1, "durum": "seans kapanınca başlayacak" if acik else "birkaç saniye içinde başlıyor"})


@app.post("/tg/test")
async def tg_test(request: Request):
    if not authorized(request):
        return JSONResponse({"hata": "giriş gerekli"}, status_code=401)
    if not is_admin(request):
        return sadece_admin()
    if not tg.ok:
        chats = []
        try:
            chats = await tg.find_chats()
        except Exception:
            pass
        return JSONResponse({"ok": 0, "durum": tg.status, "sohbetler": chats})
    tg.send("✅ <b>ABD·BOT bağlandı.</b> Planlar, işlemler ve raporlar bu kanala grafikleriyle düşecek.")
    sym = "SPY" if store.bars.get("SPY") else next((x for x in SYMBOLS if store.bars.get(x)), None)
    if sym:
        lv = levels(sym) or {}
        tg.send(f"📈 <b>#{sym} deneme grafiği</b>\nÇizgiler: destek/direnç, formasyon, alıcı bölgesi.",
                {"sym": sym, "title": f"#{sym}  deneme grafiği", "sub": "destek/direnç, formasyon, alıcı bölgesi",
                 "lines": {}, "pat": next((p["ad"] for p in (lv.get("fx") or {}).get("pat", [])), None), "zone": True})
    return JSONResponse({"ok": 1, "durum": tg.status})


@app.get("/push/key")
async def push_key(request: Request):
    if not authorized(request):
        return JSONResponse({"hata": "giriş gerekli"}, status_code=401)
    return JSONResponse({"key": push.pub if push.ok else None, "durum": push.status})


@app.post("/push/sub")
async def push_sub(request: Request):
    if not authorized(request):
        return JSONResponse({"hata": "giriş gerekli"}, status_code=401)
    if not is_admin(request):
        return sadece_admin()
    try:
        ok = push.add(await request.json())
    except Exception:
        ok = False
    if ok:
        asyncio.create_task(backup.save(engine, bot))
        push.notify("Bildirimler açık", "Bot işlem açınca, kapatınca ve plan yazınca buraya düşecek.", tag="test")
    return JSONResponse({"ok": ok, "n": len(push.subs)})


@app.post("/push/test")
async def push_test(request: Request):
    if not authorized(request):
        return JSONResponse({"hata": "giriş gerekli"}, status_code=401)
    if not is_admin(request):
        return sadece_admin()
    push.notify("Deneme bildirimi", "Bunu görüyorsan bildirimler çalışıyor.", tag="test")
    return JSONResponse({"ok": push.ok, "n": len(push.subs), "durum": push.status})


@app.get("/og.jpg")
async def og_resim():
    f = BASE / "og.jpg"
    if f.exists():
        return Response(f.read_bytes(), media_type="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})
    return Response(ikon.ICON512 if isinstance(getattr(ikon, "ICON512", None), bytes) else b"", media_type="image/png")


@app.get("/api/haberci")
async def api_haberci():
    """Haber kaynaklarının durumu: hangisi çalışıyor, son okuma, kaç başlık."""
    return JSONResponse({"kaynaklar": HB.durum, "bildirim": HB_ACIK,
                         "son_bildirimler": {k: int(v) for k, v in HB_SON.items()}},
                        headers={"Cache-Control": "no-store"})


@app.get("/saglik")
async def saglik():
    return JSONResponse({"ok": 1, "t": int(time.time()), "bot": bool(bot.active)}, headers={"Cache-Control": "no-store"})


@app.get("/tanitim")
async def tanitim_sayfa(request: Request):
    try:
        ref = request.headers.get("referer", "")
        kaynak = request.query_params.get("k") or (re.sub(r"^https?://(www\.)?", "", ref).split("/")[0] if ref else "doğrudan")
        sayac("tanitim", _anahtar(request), kaynak=kaynak)
    except Exception:
        pass
    return HTMLResponse(tanitim.sayfa(site_kok()), headers={"Cache-Control": "no-store"})


_TAN = {"t": 0.0, "d": None}


@app.get("/api/tanitim")
async def api_tanitim():
    """Tanıtım sayfasının herkese açık özeti (60 sn önbellek)."""
    if _TAN["d"] is None or time.time() - _TAN["t"] > 60:
        S = sicil_ozet(30)
        son = [{k: x.get(k) for k in ("sym", "ad", "pct", "t")} for x in S["liste"] if x.get("pct") is not None][:8]
        ka = list(reversed(backup.data.get("kademe_arsiv") or []))[:2]
        ga = sorted((backup.data.get("girseydin_arsiv") or {}).keys())
        _TAN.update(t=time.time(), d={"sicil": {"ozet": S["ozet"]}, "son": son,
                                       "kademe": [{"sid": a["sid"], "sym": a["sym"]} for a in ka],
                                       "girseydin": ga[-1] if ga else None, "durum": bot_durum_kisa(),
                                       "tg_link": tg_link(), "grup_link": TG_GRUP_LINK})
    return JSONResponse(_TAN["d"], headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------- v18 uç noktaları
def _yasak():
    return JSONResponse({"hata": "giriş gerekli"}, status_code=401)


@app.get("/api/karne2")
async def api_karne2(request: Request):
    if not authorized(request):
        return _yasak()
    return JSONResponse(karne2(), headers={"Cache-Control": "no-store"})


@app.get("/api/benzer")
async def api_benzer(request: Request, id: str = ""):
    if not authorized(request):
        return _yasak()
    d = benzer(id[:80])
    return JSONResponse(d or {"n": 0}, headers={"Cache-Control": "no-store"})


@app.get("/api/isi")
async def api_isi(request: Request):
    if not authorized(request):
        return _yasak()
    return JSONResponse(isi_haritasi(), headers={"Cache-Control": "no-store"})


@app.get("/api/quiz")
async def api_quiz(request: Request):
    if not authorized(request):
        return _yasak()
    if not is_admin(request) and not oyun_sinir(_anahtar(request), "quiz", 120):
        return JSONResponse({"hata": "Bugünlük bu kadar, yarın yeni sorular gelecek"})
    q = await quiz_soru()
    return JSONResponse(q or {"hata": "Henüz soru hazırlanacak kadar sonuçlanmış sinyal yok"}, headers={"Cache-Control": "no-store"})


def _sor_baglam():
    t1, t2 = pencere_tr()
    K = karne2()
    son = [f"{datetime.fromtimestamp(y['t'], TR).strftime('%d.%m %H:%M')} {y['sym']} {sinyal.SETUP_AD.get(y['setup'], y['setup'])} "
           f"giriş {y['e']} stop {y['s']} hedef {y['h']} → {y['st']}" + (f" ({y['pct']:+.1f}%)" if y.get("pct") is not None else "")
           for y in K["liste"][:15]]
    return (yz_bot_ozeti() + f"\\nSeçici süzgeç: sinyaller sadece {t1}–{t2} TR arası, koşan küçük hisselerde Telegram'a ve bota gider. "
            f"Kapalı kurgular: {', '.join(sinyal.SETUP_AD.get(k, k) for k in sorted(secici_kotu()))}. "
            f"Canlı karne ({K['bas']}'den beri): {K['n']} sonuç, kazanma %{K['wr']}, sinyal başı ort. {K['avg_p']}%.\\n"
            "Son seçili sinyaller:\\n" + "\\n".join(son))


@app.post("/api/sor")
async def api_sor(request: Request):
    if not authorized(request):
        return _yasak()
    adm = is_admin(request)
    try:
        q = str((await request.json()).get("q") or "").strip()[:400]
    except Exception:
        q = ""
    if len(q) < 3:
        return JSONResponse({"hata": "Sorunu yaz: ör. WFF neden seçildi?"})
    if not YZM.hazir:
        return JSONResponse({"hata": "Yapay zekâ şu an kapalı"})
    if not adm:
        if YZM.kalan() < 40:
            return JSONResponse({"hata": "Bugünkü yapay zekâ kotası doldu, yarın tekrar dene"})
        if not oyun_sinir(_anahtar(request), "sor", 3):
            return JSONResponse({"hata": "Günde 3 soru sorabilirsin, yarın yine bekleriz"})
    txt, _k = await YZM.sor(q, _sor_baglam())
    return JSONResponse({"metin": (txt or "")[:2500] or f"Şu an cevap veremedim ({YZM.durum})."})


@app.post("/api/tahmin")
async def api_tahmin(request: Request):
    if not authorized(request):
        return _yasak()
    try:
        b = await request.json()
    except Exception:
        b = {}
    uid, sid, tah = str(b.get("uid") or ""), str(b.get("sid") or "")[:80], str(b.get("tah") or "")
    if not _RX_UID.match(uid) or tah not in ("h", "s"):
        return JSONResponse({"hata": "geçersiz istek"}, status_code=400)
    if not oyun_sinir(_anahtar(request), "tahmin", 60):
        return JSONResponse({"hata": "Bugünlük tahmin hakkın doldu"})
    h_ = tahmin_kaydet(uid, b.get("ad"), sid, tah)
    return JSONResponse({"hata": h_} if h_ else {"ok": 1, **lig(uid)})


@app.get("/api/lig")
async def api_lig(request: Request, uid: str = ""):
    if not authorized(request):
        return _yasak()
    return JSONResponse(lig(uid if _RX_UID.match(uid or "") else None), headers={"Cache-Control": "no-store"})


@app.post("/api/davet")
async def api_davet(request: Request):
    if not authorized(request):
        return _yasak()
    try:
        b = await request.json()
    except Exception:
        b = {}
    uid = str(b.get("uid") or "")
    if not _RX_UID.match(uid):
        return JSONResponse({"hata": "geçersiz istek"}, status_code=400)
    if not oyun_sinir(_anahtar(request), "davet", 20):
        return JSONResponse({"hata": "çok fazla istek"})
    return JSONResponse(await davet_al(uid, b.get("ad")))


@app.get("/api/ozet")
async def api_ozet(request: Request):
    if not authorized(request):
        return _yasak()
    return JSONResponse(gunluk_ozet(), headers={"Cache-Control": "no-store"})


@app.get("/api/botdurum")
async def api_botdurum(request: Request):
    if not is_admin(request):
        return JSONResponse({"yetki": 0}, headers={"Cache-Control": "no-store"})
    try:
        d = bot.summary()
    except Exception:
        return JSONResponse({"yetki": 1, "hata": "Bot özeti alınamadı"}, headers={"Cache-Control": "no-store"})

    def poz(p):
        o = {k: p.get(k) for k in ("id", "sym", "dir", "setup", "ses", "st", "qty", "notional", "entry", "plan", "stop",
                                   "target", "last", "upnl", "ur", "pnl", "pct", "r", "exit", "xt", "opened", "conf")}
        o["ad"] = sinyal.SETUP_AD.get(p.get("setup"), p.get("setup"))
        return o
    return JSONResponse({"yetki": 1, "aktif": d.get("active"), "durum": d.get("status"), "kasa": d.get("capital"),
                         "bugun": d.get("today"), "toplam": d.get("total"), "limit": d.get("limit_hit"),
                         "acik": [poz(p) for p in d.get("open") or []],
                         "son": [poz(p) for p in (d.get("recent") or [])[:12]], "karar": d.get("dec")},
                        headers={"Cache-Control": "no-store"})


try:
    import webull                       # emir defteri ekranı (/emirdefteri) ve analiz API'si; sadece yönetici
    webull.kur(app, admin=is_admin)
except Exception:
    pass

_EMIR_C, _EMIR_Y = {}, {}      # sembol -> (zaman, veri): emir defteri 3 sn, yapay zekâ yorumu 45 sn önbellekte


def _emir_sembol(s):
    return re.sub(r"[^A-Z0-9.]", "", (s or "").upper())[:8] or "NVDA"


def _emir_izin(request):
    # EMIR_HERKES=0 yapılırsa sadece yönetici görür (varsayılan: siteyi açabilen herkes)
    return authorized(request) and (os.getenv("EMIR_HERKES", "1") == "1" or is_admin(request))


async def _emir_veri(sym):
    w = globals().get("webull")
    if not w:
        return {"hata": "Emir defteri modülü yok", "sembol": sym}
    c = _EMIR_C.get(sym)
    if c and time.time() - c[0] < 3:
        return c[1]
    d = await asyncio.to_thread(w.emir_defteri, sym)
    _EMIR_C[sym] = (time.time(), d)
    if len(_EMIR_C) > 60:
        for k in sorted(_EMIR_C, key=lambda k: _EMIR_C[k][0])[:20]:
            _EMIR_C.pop(k, None)
    return d


@app.get("/api/emirtani")
async def api_emirtani(request: Request, symbol: str = "NVDA"):
    def yaz(d, kod=200):
        return Response(content=json.dumps(d, ensure_ascii=False, indent=1), status_code=kod,
                        media_type="text/plain; charset=utf-8", headers={"Cache-Control": "no-store"})
    if not is_admin(request):
        return yaz({"sonuc": "Yönetici girişi yok. Önce bu tarayıcıda /yonetici adresinden giriş yap, sonra bu adresi tekrar aç."}, 403)
    w = globals().get("webull")
    if not w:
        return yaz({"sonuc": "webull.py yüklenmemiş (repoda app.py ile aynı klasörde olmalı)"})
    return yaz(await asyncio.to_thread(w.tani, _emir_sembol(symbol)))


@app.get("/api/emir")
async def api_emir(request: Request, symbol: str = "NVDA"):
    if not _emir_izin(request):
        return _yasak()
    return JSONResponse(await _emir_veri(_emir_sembol(symbol)), headers={"Cache-Control": "no-store"})


@app.get("/api/emiryorum")
async def api_emiryorum(request: Request, symbol: str = "NVDA"):
    if not _emir_izin(request):
        return _yasak()
    sym = _emir_sembol(symbol)
    c = _EMIR_Y.get(sym)
    if c and time.time() - c[0] < 45:
        return JSONResponse(c[1], headers={"Cache-Control": "no-store"})
    d = await _emir_veri(sym)
    if d.get("hata"):
        return JSONResponse({"yorum": None, "hata": d["hata"]}, headers={"Cache-Control": "no-store"})
    res = {"yorum": d["not"], "kaynak": "kural"}
    if YZM.hazir and YZM.kalan() >= 120:
        def duvar(l):
            return ", ".join(f"{x[0]:g} ({x[1]:.0f})" for x in sorted(l[:20], key=lambda x: -x[1])[:3])
        er = "; ".join(f"{e['taraf']} wall {e['fiyat']:g} {e['eski']:.0f}->{e['yeni']:.0f} ({e['durum']})"
                       for e in d["erime"]) or "none"
        prompt = ("You are a concise US stock order book (Level 2) analyst. Write exactly 3 short Turkish sentences "
                  "for a retail trader: who dominates (buyers or sellers), the key bid/ask walls with price levels, "
                  "and what to watch next. No investment advice, no buy/sell commands. "
                  "If fewer than 3 levels are available per side, say the data is too thin to judge. "
                  'Answer ONLY JSON: {"yorum": "..."}\n'
                  f"Symbol: {sym}\nLevels available per side: {d['seviye']}\nBuyer share of top 10 levels: {d['oran']}%\nSpread: {d['fark']}\n"
                  f"Best bid {d['bid'][0][0]:g}, best ask {d['ask'][0][0]:g}\n"
                  f"Largest bid walls, price (size): {duvar(d['bid'])}\nLargest ask walls: {duvar(d['ask'])}\n"
                  f"Walls melting or consumed in the last seconds: {er}\nAuto note: {d['not']}")
        try:
            txt, _ = await YZM.cagir(prompt, sicaklik=0.3, en_fazla_bekle=4, uzun=1024, hafif=True, json_=True)
            js = json.loads(txt[txt.find("{"):txt.rfind("}") + 1]) if txt else {}
            y = str(js.get("yorum", "")).strip()[:420]
            if y:
                res = {"yorum": y, "kaynak": "yz"}
        except Exception:
            pass
    _EMIR_Y[sym] = (time.time(), res)
    if len(_EMIR_Y) > 60:
        for k in sorted(_EMIR_Y, key=lambda k: _EMIR_Y[k][0])[:20]:
            _EMIR_Y.pop(k, None)
    return JSONResponse(res, headers={"Cache-Control": "no-store"})


@app.post("/push/abone")
async def push_abone(request: Request):
    if not authorized(request):
        return _yasak()
    if not oyun_sinir(_anahtar(request), "abone", 10):
        return JSONResponse({"ok": False})
    try:
        sub = await request.json()
        ok = push.add_z(sub)
    except Exception:
        ok, sub = False, None
    if ok:
        t1, t2 = pencere_tr()
        asyncio.create_task(asyncio.to_thread(push.tek, sub, {"title": "🎯 Bildirimler açık",
                                                               "body": f"Seçili saat ({t1}–{t2}) başlayınca ve seçili sinyal gelince haber vereceğim.",
                                                               "tag": "hos", "url": "/"}))
    return JSONResponse({"ok": ok})


@app.post("/push/birak")
async def push_birak(request: Request):
    if not authorized(request):
        return _yasak()
    try:
        push.del_z(str((await request.json()).get("endpoint") or ""))
    except Exception:
        pass
    return JSONResponse({"ok": 1})


_HK = {}


@app.get("/hkart/{sym}.png")
async def hisse_kart_png(sym: str):
    """Hisse linki önizleme resmi (herkese açık, 5 dk önbellek)."""
    sym = re.sub(r"[^A-Z.\-]", "", sym.upper())[:8]
    c = _HK.get(sym)
    if c and time.time() - c[0] < 300:
        return Response(c[1], media_type="image/png", headers={"Cache-Control": "public, max-age=300"})
    png = None
    try:
        v = hisse_kart_veri(sym)
        if v and kart:
            png = await asyncio.to_thread(kart.hisse_kart, v)
    except Exception as e:
        log.debug("Hisse kartı çizilemedi %s: %s", sym, e)
    if not png:
        f = BASE / "og.jpg"
        return Response(f.read_bytes() if f.exists() else b"", media_type="image/jpeg")
    if len(_HK) > 200:
        _HK.clear()
    _HK[sym] = (time.time(), png)
    return Response(png, media_type="image/png", headers={"Cache-Control": "public, max-age=300"})


@app.get("/h/{sym}")
async def hisse_linki(sym: str):
    """Paylaşılabilir hisse linki: WhatsApp / Telegram'da grafikli kartla açılır, tıklayınca sitede o hisse."""
    sym = re.sub(r"[^A-Z.\-]", "", sym.upper())[:8] or "SPY"
    sm = summary(sym) or {}
    ac = []
    if sm.get("p"):
        ac.append(f"Şimdi {fp_(sm['p'])}" + (f" · bugün {sm['ch']:+.1f}%" if sm.get("ch") is not None else ""))
    son = next((x for x in reversed(engine.signals[-800:]) if x["sym"] == sym and secili_mi(x)), None)
    if son:
        ad = sinyal.SETUP_AD.get(son["setup"], son["setup"])
        if son.get("st") in ("hedef", "stop", "süre") and son.get("r") is not None:
            ac.append(f"Son seçili sinyal: {ad} → {'hedef' if son['r'] > 0 else 'stop'} ({sig_yuzde(son):+.1f}%)")
        else:
            ac.append(f"Seçili sinyal: {ad} · giriş {fp_(son['e'])} · hedef {fp_(son['h'])}")
    acik = _h(" · ".join(ac) or "ABD borsası kırılım takibi · paper trade")
    u = f"{SITE_URL}/h/{sym}"
    html = (f'<!doctype html><html lang="tr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>#{sym} · ABD·BOT</title><meta name="description" content="{acik}">'
            f'<meta property="og:type" content="website"><meta property="og:title" content="#{sym} · ABD·BOT">'
            f'<meta property="og:description" content="{acik}"><meta property="og:image" content="{SITE_URL}/hkart/{sym}.png">'
            f'<meta property="og:url" content="{u}"><meta name="twitter:card" content="summary_large_image">'
            f'<meta http-equiv="refresh" content="0;url=/?s={sym}"><meta name="theme-color" content="#0B2A22"></head>'
            f'<body style="background:#0B2A22;color:#EAF5EF;font-family:sans-serif;display:grid;place-items:center;min-height:90vh">'
            f'<a href="/?s={sym}" style="color:#E9C46A">#{sym} grafiğini aç</a><script>location.replace("/?s={sym}")</script></body></html>')
    return HTMLResponse(html, headers={"Cache-Control": "public, max-age=120"})


@app.get("/api/sayac")
async def api_sayac(request: Request):
    if not is_admin(request):
        return sadece_admin()
    S = backup.data.get("sayac") or {}
    return JSONResponse({"gunler": [dict(v, gun=k) for k, v in sorted(S.items())][-30:],
                         "canli": sum(1 for c_ in clients if not c_.admin)}, headers={"Cache-Control": "no-store"})


@app.get("/api/sicil")
async def api_sicil(request: Request):
    if not authorized(request):
        return ask_login()
    try:
        gun = max(1, min(120, int(request.query_params.get("gun") or 30)))
    except ValueError:
        gun = 30
    return JSONResponse(sicil_ozet(gun), headers={"Cache-Control": "no-store"})


@app.get("/api/arsiv")
async def api_arsiv(request: Request):
    if not authorized(request):
        return ask_login()
    G = backup.data.get("girseydin_arsiv") or {}
    gs = [{k: v for k, v in g.items() if k != "hisseler"} | {"hisseler": [{k: v for k, v in h.items() if k != "seri"}
                                                                         for h in g.get("hisseler") or []]}
          for _, g in sorted(G.items(), reverse=True)]
    return JSONResponse({"girseydin": gs, "kademe": list(reversed(backup.data.get("kademe_arsiv") or []))[:80],
                         "hafta": [v for _, v in sorted((backup.data.get("hafta_arsiv") or {}).items(), reverse=True)]},
                        headers={"Cache-Control": "no-store"})


@app.get("/kart/{tur}/{anahtar}.png")
async def arsiv_kart_png(tur: str, anahtar: str, request: Request):
    if tur not in ("girseydin", "kademe", "hafta") or not re.fullmatch(r"[\w.\-]{1,80}", anahtar) or not gorsel:
        return Response(status_code=404)
    try:
        png = await asyncio.to_thread(arsiv_kart, tur, anahtar)
    except Exception as e:
        log.debug("Arşiv kartı çizilemedi: %s", e)
        png = None
    if not png:
        return Response(status_code=404)
    return Response(png, media_type="image/png", headers={"Cache-Control": "public, max-age=600"})


@app.post("/api/geri")
async def api_geri(request: Request):
    if not authorized(request):
        return ask_login()
    try:
        d = await request.json()
    except Exception:
        return JSONResponse({"hata": "geçersiz veri"}, status_code=400)
    metin = str(d.get("metin") or "").strip()
    if len(metin) < 3:
        return JSONResponse({"hata": "Mesaj çok kısa"}, status_code=400)
    ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "") or "?").split(",")[0].strip()
    h = geri_bildirim_ekle(metin, str(d.get("iletisim") or "").strip(), ip)
    if h:
        return JSONResponse({"hata": h}, status_code=429)
    return JSONResponse({"ok": 1})


@app.get("/api/geri")
async def api_geri_liste(request: Request):
    if not is_admin(request):
        return sadece_admin()
    return JSONResponse({"liste": list(reversed(backup.data.get("geri") or []))[:100]}, headers={"Cache-Control": "no-store"})


@app.get("/api/durum")
async def durum(request: Request):
    if not authorized(request):
        return ask_login()
    return JSONResponse({**status_payload(), "semboller": len(SYMBOLS),
                         "mum": sum(len(b) for b in store.bars.values()), "istemci": len(clients)})


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    if SITE_PASSWORD and ws.cookies.get("tk") != TOKEN:
        await ws.close(code=4401)
        return
    adm = admin_mi(ws.cookies)
    await ws.accept()
    if not adm and sum(1 for c_ in clients if not c_.admin) >= MAX_ZIYARETCI:
        try:
            await ws.send_text(json.dumps({"type": "yogun", "n": MAX_ZIYARETCI}))
            await ws.close(code=4429)
        except Exception:
            pass
        return
    cl = Client(ws)
    cl.admin = adm
    clients.add(cl)
    try:
        await cl.send({"type": "hello", "symbols": SYMBOLS, "iex": IEX_SYMBOLS, "rol": "admin" if adm else "ziyaretci",
                       "tg_link": tg_link(), "bot_ad": tg.username or "", "admin_var": bool(ADMIN_PASSWORD or SITE_PASSWORD),
                       "grup_link": TG_GRUP_LINK, "durum": bot_durum_kisa(), "dersler": DERSLER})
        await send_wl(cl, full=True)
        await send_sig(cl)
        await send_bot(cl)
        await send_scan(cl)
        await cl.send({"type": "feed", "items": list(FEED)[-(150 if adm else 80):], "full": 1})
        cl.mktv = _mkt_ver[0]
        await cl.send({"type": "mkt", **MARKET})
        while True:
            msg = json.loads(await ws.receive_text())
            if msg.get("gor") or msg.get("kaynak"):
                if not cl.admin:
                    k_ = ("gor", msg.get("gor"))
                    if time.time() - cl.son_istek.get(k_, 0) > 30:
                        cl.son_istek[k_] = time.time()
                        sayac(None, sayfa=msg.get("gor"), kaynak=msg.get("kaynak") if not cl.son_istek.get("kay") else None)
                        if msg.get("kaynak") and not cl.son_istek.get("kay"):
                            davet_ziyaret(msg.get("kaynak"))
                        if msg.get("kaynak"):
                            cl.son_istek["kay"] = 1
                continue
            if msg.get("daily"):
                dsym = str(msg["daily"]).upper()[:8]
                if dsym in store.bars:
                    await cl.send({"type": "daily", "sym": dsym, "bars": await get_daily(dsym)})
                continue
            if msg.get("analiz"):
                asym = str(msg["analiz"]).upper()[:8]
                if not cl.admin and time.time() - cl.son_istek.get("analiz", 0) < 15:
                    continue                      # ziyaretçi: 15 sn'de bir analiz
                cl.son_istek["analiz"] = time.time()
                if tarayici.SYM_RE.match(asym):
                    try:
                        await cl.send({"type": "analiz", **(await analiz_payload(asym))})
                    except Exception as e:
                        await cl.send({"type": "analiz", "sym": asym, "hata": str(e)[:120]})
                continue
            if msg.get("dusun"):
                dsym = str(msg["dusun"]).upper()[:8]
                await cl.send(bot_dusunce(dsym))
                continue
            if msg.get("replay"):
                rp = replay_payload(str(msg["replay"]))
                await cl.send(rp or {"type": "replay", "hata": "işlem bulunamadı"})
                continue
            sym = str(msg.get("sub", "")).upper()[:8]
            if sym and sym not in store.bars and not cl.admin:
                # ziyaretçi listede olmayan hisse açarsa: 20 sn'de bir ve aynı anda en fazla 25 ek hisse
                ek_ = sum(1 for s_, t_ in VIEWED.items() if s_ not in SYMBOLS and time.time() - t_ < 1800)
                if time.time() - cl.son_istek.get("sub", 0) < 20 or ek_ >= 25:
                    await cl.send({"type": "snap_yok", "sym": sym, "neden": "Şu an yeni hisse eklenemiyor, biraz sonra tekrar dene."})
                    continue
                cl.son_istek["sub"] = time.time()
            if sym and sym not in store.bars and tarayici.SYM_RE.match(sym):
                # listede olmayan hisse: dakikalık veriyi hemen çek, 30 dk izle
                ensure_sym(sym)
                VIEWED[sym] = time.time()
                try:
                    rd = await asyncio.to_thread(yahoo_fetch, [sym], "5d")
                    for s_, b_ in rd.items():
                        store.merge_yahoo(s_, b_)
                        store.snap_ver[s_] = store.snap_ver.get(s_, 0) + 1
                except Exception as e:
                    log.debug("Görüntülenen hisse verisi alınamadı %s: %s", sym, e)
            if sym in store.bars:
                if sym not in SYMBOLS:
                    VIEWED[sym] = time.time()
                cl.sym = sym
                await send_snap(cl)
    except WebSocketDisconnect:
        pass
    except Exception as e:
        log.debug("İstemci hatası: %s", e)
    finally:
        clients.discard(cl)
