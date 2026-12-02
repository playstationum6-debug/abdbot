import os, time, threading, requests
from collections import deque

TK = os.environ.get("WEBULL_TOKEN", "")
DID = os.environ.get("WEBULL_DID", "")
BS = "https://quotes-gw.webullfintech.com/api"
HD = {"User-Agent": "Mozilla/5.0", "access_token": TK, "did": DID, "hl": "en", "os": "web", "app": "global", "appid": "wb_web_app", "ver": "3.39.18"}
DB = {"NVDA": 913257561, "TSLA": 913255598, "MU": 913256046, "AMC": 913254559, "JEM": 951007033}
GECMIS = {}
KILIT = threading.Lock()


def get_tid(sym):
    if sym in DB:
        return DB[sym]
    try:
        r = requests.get(BS + "/search/pc/tickers", params={"keyword": sym, "regionId": 6, "pageIndex": 1, "pageSize": 20}, headers=HD, timeout=5).json()
        for x in r.get("data", []) or []:
            if str(x.get("symbol") or x.get("disSymbol") or "").upper() == sym and x.get("tickerId"):
                DB[sym] = x.get("tickerId")
                return DB[sym]
    except Exception:
        pass
    return None


def _seviyeler(liste):
    out = {}
    if isinstance(liste, dict):          # bu uç nokta en iyi alış/satışı tek kayıt (dict) olarak veriyor
        liste = [liste]
    if not isinstance(liste, list):
        return out
    for x in liste:
        if isinstance(x, dict):
            p = x.get("price", x.get("p"))
            v = x.get("volume", x.get("size", x.get("v")))
        elif isinstance(x, (list, tuple)) and len(x) >= 2:
            p, v = x[0], x[1]
        else:
            continue
        try:
            p = round(float(p), 4)
            v = float(v)
        except Exception:
            continue
        if v > 0:
            out[p] = out.get(p, 0) + v
    return out


def _cek(sym):
    if not TK:
        return None, "WEBULL_TOKEN tanımlı değil"
    tid = get_tid(sym)
    if not tid:
        return None, "Sembol bulunamadı"
    try:
        ob = requests.get(BS + "/bgw/quote/orderBook", params={"ids": tid, "depth": 50}, headers=HD, timeout=5).json()
        io = ob[0] if isinstance(ob, list) and ob else ob
        if isinstance(io, dict) and isinstance(io.get("data"), (dict, list)):
            io = io["data"][0] if isinstance(io["data"], list) and io["data"] else io["data"]
        if not isinstance(io, dict):
            return None, "Webull veri göndermedi (token süresi dolmuş olabilir)"
        b = _seviyeler(io.get("bidList") or io.get("bids"))
        a = _seviyeler(io.get("askList") or io.get("asks"))
        if not b or not a:
            return None, "Webull emir defteri boş döndü (bu hisse için seviye 2 yok ya da token süresi dolmuş)"
        return (b, a), None
    except Exception:
        return None, "Webull bağlantı hatası"


def tani(sym):
    """Yönetici için: Webull bağlantısının hangi adımda takıldığını gösterir (token değerleri gösterilmez)."""
    sym = (sym or "NVDA").upper()[:8]
    out = {"sembol": sym, "WEBULL_TOKEN_var": bool(TK), "WEBULL_DID_var": bool(DID)}
    tid = get_tid(sym)
    out["tickerId"] = tid
    if not tid:
        out["sonuc"] = "Sembol Webull aramasında bulunamadı (arama başarısız ya da token geçersiz)"
        return out
    try:
        r = requests.get(BS + "/bgw/quote/orderBook", params={"ids": tid, "depth": 50}, headers=HD, timeout=6)
        out["http"] = r.status_code
        out["ham"] = r.text[:600]
        try:
            j = r.json()
            io = j[0] if isinstance(j, list) and j else j
            if isinstance(io, dict) and isinstance(io.get("data"), (dict, list)):
                io = io["data"][0] if isinstance(io["data"], list) and io["data"] else io["data"]
            if isinstance(io, dict):
                out["anahtarlar"] = list(io.keys())[:15]
                out["bid_sayisi"] = len(_seviyeler(io.get("bidList") or io.get("bids")))
                out["ask_sayisi"] = len(_seviyeler(io.get("askList") or io.get("asks")))
        except Exception:
            pass
    except Exception as e:
        out["sonuc"] = "Bağlantı hatası: " + str(e)[:160]
    denemeler = [
        (BS + "/bgw/quote/orderBook", {"ids": tid, "depth": 50, "level": 2}),
        (BS + "/bgw/quote/orderBook", {"ids": tid, "count": 50}),
        (BS + "/bgw/quote/orderBook", {"ids": tid, "size": 50}),
        (BS + "/bgw/quote/depth", {"ids": tid}),
        (BS + "/bgw/quote/depth", {"tickerId": tid}),
        (BS + "/quote/depth", {"tickerId": tid}),
        (BS + "/bgw/quote/level2", {"ids": tid}),
    ]
    adaylar = []
    for url, prm in denemeler:
        try:
            r = requests.get(url, params=prm, headers=HD, timeout=5)
            adaylar.append({"yol": url.replace(BS, ""), "param": list(prm), "http": r.status_code, "uzunluk": len(r.text), "bas": r.text[:110]})
        except Exception as e:
            adaylar.append({"yol": url.replace(BS, ""), "hata": str(e)[:60]})
    out["adaylar"] = adaylar
    return out


def _erime(sym, t, b, a, eb, ea):
    eski = None
    with KILIT:
        for kayit in reversed(GECMIS.get(sym, [])):
            if t - kayit[0] >= 10:
                eski = kayit
                break
    if not eski:
        return []
    ts, ob, oa = eski
    sn = int(t - ts)
    out = []
    for taraf, eskiM, yeniM in (("satıcı", oa, a), ("alıcı", ob, b)):
        ort = sum(eskiM.values()) / max(len(eskiM), 1)
        yakin = sorted(eskiM, reverse=(taraf == "alıcı"))[:15]
        for p in yakin:
            v = eskiM[p]
            if v < ort * 2.5:
                continue
            yeni = yeniM.get(p, 0)
            yenildi = (ea > p) if taraf == "satıcı" else (eb < p)
            if yeni > v * 0.4 and not yenildi:
                continue
            durum = "yenildi" if yenildi else ("çekildi" if yeni == 0 else "eriyor")
            out.append({"taraf": taraf, "fiyat": p, "eski": v, "yeni": yeni, "durum": durum, "sn": sn})
    return out[:4]


def _kum(liste):
    c, out = 0, []
    for p, v in liste:
        c += v
        out.append([p, v, c])
    return out


def _hesapla(sym):
    sym = (sym or "NVDA").upper()[:8]
    veri, hata = _cek(sym)
    if hata:
        return {"hata": hata, "sembol": sym}
    b, a = veri
    t = time.time()
    bids = sorted(b.items(), reverse=True)[:50]
    asks = sorted(a.items())[:50]
    eb, ea = bids[0][0], asks[0][0]
    erime = _erime(sym, t, b, a, eb, ea)
    with KILIT:
        GECMIS.setdefault(sym, deque(maxlen=60)).append((t, b, a))
    alici = sum(v for _, v in bids[:10])
    satici = sum(v for _, v in asks[:10])
    oran = round(alici / (alici + satici) * 100)
    sat_er = [e for e in erime if e["taraf"] == "satıcı"]
    al_er = [e for e in erime if e["taraf"] == "alıcı"]
    if sat_er and oran >= 50 and not al_er:
        nt = "Alıcı baskısı arttı, direnç eriyor, kırılım ihtimali yüksek"
    elif al_er:
        nt = "Alıcı duvarı eriyor, dikkat"
    elif oran >= 65:
        nt = "Alıcı baskın"
    elif oran <= 35:
        nt = "Satıcı baskın, kırılım zayıf"
    else:
        nt = "Dengeli, net baskı yok"
    seviye = min(len(bids), len(asks))
    if seviye < 3:
        nt = f"Şu an sadece {seviye} seviye veri alınabiliyor (en iyi alış/satış), alıcı/satıcı oranı güvenilir değil"
    return {
        "sembol": sym, "bid": _kum(bids), "ask": _kum(asks),
        "alici": alici, "satici": satici, "oran": oran,
        "erime": erime, "not": nt, "onay": oran >= 55 and not al_er,
        "fark": round(ea - eb, 4), "zaman": int(t), "seviye": seviye,
    }


IZLE = {}
_IZ_KILIT = threading.Lock()
_iz_thread = None
ORAN_MIN = float(os.environ.get("EMIR_ORAN_MIN", "50"))


def _orneklem():
    while True:
        time.sleep(4)
        simdi = time.time()
        with _IZ_KILIT:
            for s in [s for s, t in IZLE.items() if simdi - t >= 600]:
                IZLE.pop(s, None)
            liste = list(IZLE)
        if not liste:
            return
        for s in liste:
            try:
                _hesapla(s)
            except Exception:
                pass


def izle(sym):
    """Sembolü 10 dk boyunca 4 sn'de bir örnekle (erime için geçmiş birikir). En fazla 10 sembol."""
    global _iz_thread
    sym = (sym or "").upper()[:8]
    if not sym:
        return
    with _IZ_KILIT:
        IZLE[sym] = time.time()
        if len(IZLE) > 10:
            IZLE.pop(min(IZLE, key=IZLE.get), None)
        if _iz_thread is None or not _iz_thread.is_alive():
            _iz_thread = threading.Thread(target=_orneklem, daemon=True)
            _iz_thread.start()


def emir_defteri(sym):
    izle(sym)
    return _hesapla(sym)


def onay(sym):
    # Veri yoksa onay None döner: botu engellememeli. False: alıcı oranı düşük veya alıcı duvarı eriyor.
    d = emir_defteri(sym)
    if d.get("hata"):
        return {"onay": None, "oran": None, "not": d["hata"], "satici_eriyor": False}
    if d.get("seviye", 0) < 3:          # tek seviyeli veriyle karar verme: botu engellemez
        return {"onay": None, "oran": d["oran"], "not": d["not"], "satici_eriyor": False}
    al_er = any(e["taraf"] == "alıcı" for e in d["erime"])
    sat_er = any(e["taraf"] == "satıcı" for e in d["erime"])
    return {"onay": d["oran"] >= ORAN_MIN and not al_er, "oran": d["oran"], "not": d["not"], "satici_eriyor": sat_er}


def _html():
    yol = os.path.join(os.path.dirname(os.path.abspath(__file__)), "emirdefteri.html")
    with open(yol, encoding="utf-8") as f:
        return f.read()


def kur(app, admin=None):
    anahtar = os.environ.get("EMIR_KEY", "")

    def izinli(request, k):
        if admin:
            try:
                if admin(request):
                    return True
            except Exception:
                pass
            return bool(anahtar) and k == anahtar
        return (not anahtar) or k == anahtar

    if hasattr(app, "add_url_rule"):
        from flask import request, jsonify, Response

        def emir_api():
            if not izinli(request, request.args.get("k", "")):
                return jsonify({"hata": "yetkisiz"}), 403
            return jsonify(emir_defteri(request.args.get("symbol", "NVDA")))

        def emir_sayfa():
            if not izinli(request, request.args.get("k", "")):
                return "yetkisiz", 403
            return Response(_html(), mimetype="text/html")

        app.add_url_rule("/api/emirdefteri", "emir_api", emir_api)
        app.add_url_rule("/emirdefteri", "emir_sayfa", emir_sayfa)
    elif hasattr(app, "add_api_route"):
        from fastapi import Request
        from fastapi.responses import JSONResponse, HTMLResponse

        def emir_api(request: Request, symbol: str = "NVDA", k: str = ""):
            if not izinli(request, k):
                return JSONResponse({"hata": "yetkisiz"}, status_code=403)
            return emir_defteri(symbol)

        def emir_sayfa(request: Request, k: str = ""):
            if not izinli(request, k):
                return HTMLResponse("yetkisiz", status_code=403)
            return HTMLResponse(_html())

        app.add_api_route("/api/emirdefteri", emir_api, methods=["GET"])
        app.add_api_route("/emirdefteri", emir_sayfa, methods=["GET"], response_class=HTMLResponse)
