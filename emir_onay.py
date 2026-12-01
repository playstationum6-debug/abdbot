import time
import requests

TK = "dc_us_tech1.1a232b4201a-b97123ece52448cfb1f563d15af347e5"
ID = "06072beb6b7244079df3d731c90110b8"
HD = {"User-Agent": "Mozilla/5.0", "access_token": TK, "did": ID, "hl": "en", "os": "web", "app": "global", "appid": "wb_web_app", "ver": "3.39.18"}
BS = "https://" + "".join(["quotes-gw", ".", "webullfintech", ".", "com"]) + "/api"
CACHE = {}

def ticker_id_bul(sembol):
    sembol = sembol.upper().strip()
    if sembol in CACHE:
        return CACHE[sembol]
    res = requests.get(BS + "/search/pc/tickers", params={"keyword": sembol, "pageIndex": 1, "pageSize": 5}, headers=HD, timeout=5).json()
    for item in res.get("data", []):
        if item.get("symbol") == sembol:
            CACHE[sembol] = item.get("tickerId")
            return item.get("tickerId")
    return None

def kirilim_emir_onayi(sembol, izleme_saniyesi=1):
    """
    Kırılım tespit edilen hissenin emir defterini analiz eder.
    Dönüş: (onaylandi_mi: bool, skor: int, detay: dict)
    """
    tid = ticker_id_bul(sembol)
    if not tid:
        return False, 0, {"hata": "Hisse ID bulunamadi"}

    ornekler = []
    adim = max(1, int(izleme_saniyesi))
    for i in range(adim):
        try:
            r = requests.get(BS + "/bgw/quote/orderBook", params={"ids": tid}, headers=HD, timeout=4).json()
            veri = next(iter(r), {}) if isinstance(r, list) else r
            bid = veri.get("bidList", {})
            ask = veri.get("askList", {})
            if bid.get("price") and ask.get("price"):
                ornekler.append({
                    "bp": float(bid["price"]),
                    "bv": int(bid.get("volume", 0)),
                    "ap": float(ask["price"]),
                    "av": int(ask.get("volume", 0))
                })
        except Exception:
            pass
        if i < adim - 1:
            time.sleep(1)

    if not ornekler:
        return False, 0, {"hata": "Yetersiz emir defteri verisi"}

    ilk = next(iter(ornekler))
    son = ornekler[-1]
    skor = 0
    nedenler = []

    # 1. Kriter: Alıcı / Satıcı Oranı (Alış baskısı güçlü mü?)
    oran = son["bv"] / max(son["av"], 1)
    if oran >= 1.5:
        skor += 45
        nedenler.append(f"Guclu alis baskisi ({oran:.1f}x)")
    elif oran >= 1.0:
        skor += 25
        nedenler.append(f"Dengeli alis ({oran:.1f}x)")

    # 2. Kriter: Çoklu ölçümde satış duvarı erimesi veya anlık hacim büyüklüğü
    if len(ornekler) >= 2:
        if son["ap"] > ilk["ap"] or (son["ap"] == ilk["ap"] and son["av"] < ilk["av"]):
            skor += 30
            nedenler.append("Satis kademesi eriyor / yukari itiliyor")
    else:
        if son["bv"] >= 500:
            skor += 25
            nedenler.append(f"Yuksek alis lotu ({son['bv']} lot)")

    # 3. Kriter: Spread (Makas) Kontrolü (%0.8 altı sağlıklı kırılım)
    spread_yuzde = ((son["ap"] - son["bp"]) / max(son["bp"], 0.01)) * 100
    if spread_yuzde <= 0.8:
        skor += 30
        nedenler.append(f"Dar spread (%{spread_yuzde:.2f})")

    onay = skor >= 60
    detay = {
        "sembol": sembol,
        "skor": skor,
        "alis": f"{son['bp']} ({son['bv']} lot)",
        "satis": f"{son['ap']} ({son['av']} lot)",
        "spread_yuzde": round(spread_yuzde, 2),
        "analiz": nedenler
    }
    return onay, skor, detay
