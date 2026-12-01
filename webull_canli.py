import json, os, threading, urllib.parse, webbrowser, requests
from http.server import BaseHTTPRequestHandler, HTTPServer

TK = "dc_us_tech1.1a232b4201a-b97123ece52448cfb1f563d15af347e5"
ID = "06072beb6b7244079df3d731c90110b8"
HD = {"User-Agent": "Mozilla/5.0", "access_token": TK, "did": ID, "hl": "en", "os": "web", "app": "global", "appid": "wb_web_app", "ver": "3.39.18"}
BS = "https://" + "".join(["quotes-gw", ".", "webullfintech", ".", "com"]) + "/api"
YH = "https://" + "".join(["query1", ".", "finance", ".", "yahoo", ".", "com"]) + "/v8/finance/chart/"
DB = {"NVDA": 913257561, "TSLA": 913255598, "MU": 913256046, "AMC": 913254559, "JEM": 951007033}

def get_tid(sym):
    if sym in DB: return DB.get(sym)
    res = requests.get(BS + "/search/pc/tickers", params={"keyword": sym, "pageIndex": 1, "pageSize": 5}, headers=HD, timeout=5).json()
    for x in res.get("data", []):
        if x.get("symbol") == sym:
            DB.update({sym: x.get("tickerId")})
            return x.get("tickerId")
    return 913257561

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        p = urllib.parse.urlparse(self.path)
        if p.path == "/":
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            yol = os.path.join(os.path.dirname(os.path.abspath(__file__)), "terminal.html")
            with open(yol, "rb") as f: self.wfile.write(f.read())
        elif p.path == "/api/data":
            qs = urllib.parse.parse_qs(p.query)
            sym = next(iter(qs.get("symbol", ["NVDA"])), "NVDA").upper()
            tf = next(iter(qs.get("tf", ["1m"])), "1m")
            tid = get_tid(sym)
            candles, bid, ask = [], {}, {}
            try:
                yr = requests.get(YH + sym, params={"interval": tf, "range": "1d" if tf in ("1m", "5m") else "5d", "includePrePost": "true"}, headers={"User-Agent": "Mozilla/5.0"}, timeout=5).json()
                res = next(iter(yr.get("chart", {}).get("result", [])))
                q = next(iter(res.get("indicators", {}).get("quote", [])))
                for o, h, l, c, v in zip(q.get("open", []), q.get("high", []), q.get("low", []), q.get("close", []), q.get("volume", [])):
                    if o is not None and c is not None: candles.append({"o": o, "h": h, "l": l, "c": c, "v": v or 0})
            except Exception: pass
            try:
                ob = requests.get(BS + "/bgw/quote/orderBook", params={"ids": tid}, headers=HD, timeout=5).json()
                io = next(iter(ob), {}) if isinstance(ob, list) else ob
                bid, ask = io.get("bidList", {}), io.get("askList", {})
            except Exception: pass
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"candles": candles, "bid": bid, "ask": ask}).encode("utf-8"))

def terminali_baslat(hisse="NVDA", tarayici_ac=True):
    srv = HTTPServer(("127.0.0.1", 0), H)
    url = f"http://127.0.0.1:{srv.server_port}/?s={hisse.upper()}"
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    if tarayici_ac: webbrowser.open(url)
    return url
