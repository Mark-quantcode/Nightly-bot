"""
variants_bot.py - DEMO ONLY. Several small forward tests on a Deriv DEMO account, one $1 trade per variant per day.
  python variants_bot.py test     -> connect to demo, show each variant's price, buy nothing
  python variants_bot.py trade    -> place the variants whose entry time is about to come (waits for it)
  python variants_bot.py settle   -> fill in results of past contracts and print a summary per variant
Reads APP_ID and the token from ~/.deriv_env. Never prints the token.
There is no code path to a real account: it only accepts a demo websocket URL.

Why variants? The main USDJPY bot tests one idea. These test neighbours of it, so you can see
what actually matters: the direction, the hour, or the pair.
"""
import csv, json, os, sys, time, urllib.request, urllib.error
from datetime import datetime, timezone, timedelta

try:
    import websocket
except ImportError:
    sys.exit("Missing library. Run:  pip install websocket-client")

STAKE = 1.0
FILE = os.environ.get("TRADES_FILE", "variants_trades.csv")
BASE = "https://api.derivws.com"
HEAD = ["variant", "date", "contract_id", "buy_price", "payout", "status", "profit"]

# id: (label, symbol, contract, hour UTC, duration hours, weekdays allowed (Mon=0))
VARIANTS = {
    "rise_jpy_19":  ("USDJPY Rise 4h @19:00 UTC (opposite of the main bot)", "frxUSDJPY", "CALL", 19, 4, (0, 1, 2, 3)),
    "fall_jpy_13":  ("USDJPY Fall 4h @13:00 UTC (New York open)",             "frxUSDJPY", "PUT",  13, 4, (0, 1, 2, 3, 4)),
    "fall_jpy_07":  ("USDJPY Fall 4h @07:00 UTC (London open)",               "frxUSDJPY", "PUT",   7, 4, (0, 1, 2, 3, 4)),
    "fall_eur_19":  ("EURUSD Fall 4h @19:00 UTC (different pair)",            "frxEURUSD", "PUT",  19, 4, (0, 1, 2, 3)),
}
EARLY = timedelta(hours=3)      # a job that starts up to 3 hours before an entry time just waits for it (GitHub starts jobs late)
LATE = timedelta(minutes=5)     # still allowed up to 5 min after it


def read_env():
    app = tok = None
    names = []
    with open(os.path.expanduser("~/.deriv_env")) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.replace("export ", "").strip().upper()
            v = v.strip().strip("\"'")
            names.append(k)
            if "APP_ID" in k:
                app = v
            elif any(x in k for x in ("TOKEN", "PAT", "API_KEY")):
                tok = v
    if not app or not tok:
        sys.exit("Could not find APP_ID and a token in ~/.deriv_env. Names found: " + ", ".join(names))
    return app, tok


def rest(method, path, app, tok):
    req = urllib.request.Request(
        BASE + path, method=method, data=(b"{}" if method == "POST" else None),
        headers={"Authorization": "Bearer " + tok, "Deriv-App-ID": app,
                 "Content-Type": "application/json", "User-Agent": "Mozilla/5.0"})
    try:
        return json.loads(urllib.request.urlopen(req, timeout=30).read())
    except urllib.error.HTTPError as e:
        sys.exit(f"HTTP {e.code} on {path}: {e.read().decode()[:300]}")


def connect():
    app, tok = read_env()
    accts = rest("GET", "/trading/v1/options/accounts", app, tok)["data"]
    demo = [a for a in accts if a["account_type"] == "demo" and a["status"] == "active"]
    if not demo:
        sys.exit("No active DEMO account found. Stopping.")
    a = demo[0]
    url = rest("POST", f"/trading/v1/options/accounts/{a['account_id']}/otp", app, tok)["data"]["url"]
    if "/ws/demo" not in url:
        sys.exit("Safety stop: not a demo websocket URL.")
    return websocket.create_connection(url, timeout=30), a


def call(ws, msg):
    rid = int(time.time() * 1000) % 1000000000
    msg["req_id"] = rid
    ws.send(json.dumps(msg))
    while True:
        r = json.loads(ws.recv())
        if r.get("req_id") == rid:
            return r


def proposal(ws, acct, symbol, contract, hours):
    return call(ws, {"proposal": 1, "amount": STAKE, "basis": "stake", "contract_type": contract,
                     "currency": acct["currency"], "duration": hours, "duration_unit": "h",
                     "underlying_symbol": symbol})


def load():
    if not os.path.exists(FILE):
        return []
    with open(FILE) as f:
        return [r for r in csv.reader(f) if r and r[0] != "variant"]


def save(rows):
    os.makedirs(os.path.dirname(os.path.abspath(FILE)), exist_ok=True)
    with open(FILE, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(HEAD)
        w.writerows(rows)


def target_for(vid, now):
    hour = VARIANTS[vid][3]
    return now.replace(hour=hour, minute=0, second=2, microsecond=0)


def do_test():
    ws, a = connect()
    print(f"Connected to DEMO account {a['account_id']}, balance {a['balance']} {a['currency']}")
    for vid, (label, sym, ct, hr, dur, days) in VARIANTS.items():
        p = proposal(ws, a, sym, ct, dur)
        if "error" in p:
            print(f"{vid}: proposal error {json.dumps(p['error'])[:160]}")
        else:
            print(f"{vid}: ask {p['proposal']['ask_price']}, payout {p['proposal']['payout']}")
    print("Nothing was bought. Wiring works.")
    ws.close()


def do_trade():
    now = datetime.now(timezone.utc)
    today = str(now.date())
    done = {(r[0], r[1]) for r in load()}
    due = []
    for vid, (label, sym, ct, hr, dur, days) in VARIANTS.items():
        if now.weekday() not in days or (vid, today) in done:
            continue
        gap = target_for(vid, now) - now
        if -LATE <= gap <= EARLY:
            due.append(vid)
    if not due:
        sys.exit("Nothing due right now (no variant is within its entry window, or already traded today).")
    print("Due now:", ", ".join(due))
    for vid in sorted(due, key=lambda v: VARIANTS[v][3]):
        wait = (target_for(vid, datetime.now(timezone.utc)) - datetime.now(timezone.utc)).total_seconds() - 30
        if wait > 0:
            print(f"Waiting {wait/60:.1f} min for {vid}...")
            time.sleep(wait)
    ws, a = connect()
    for vid in due:
        label, sym, ct, hr, dur, days = VARIANTS[vid]
        wait = (target_for(vid, datetime.now(timezone.utc)) - datetime.now(timezone.utc)).total_seconds()
        if wait > 0:
            time.sleep(wait)
        p = proposal(ws, a, sym, ct, dur)
        if "error" in p:
            print(f"{vid}: skipped, proposal error {json.dumps(p['error'])[:200]}")
            continue
        prop = p["proposal"]
        if prop["ask_price"] > STAKE * 1.02:
            print(f"{vid}: skipped, price moved to {prop['ask_price']}")
            continue
        b = call(ws, {"buy": prop["id"], "price": prop["ask_price"]})
        if "error" in b:
            print(f"{vid}: skipped, buy error {json.dumps(b['error'])[:200]}")
            continue
        buy = b["buy"]
        rows = load()
        rows.append([vid, today, buy["contract_id"], buy["buy_price"], buy["payout"], "open", ""])
        save(rows)
        print(f"{vid}: bought DEMO contract {buy['contract_id']} for {buy['buy_price']}, payout {buy['payout']}")
    ws.close()


def do_settle():
    rows = load()
    todo = [r for r in rows if r[5] == "open"]
    if todo:
        ws, a = connect()
        for r in todo:
            res = call(ws, {"proposal_open_contract": 1, "contract_id": int(r[2])})
            c = res.get("proposal_open_contract")
            if not c:
                print("No result yet for", r[2]); continue
            if c.get("is_sold") == 1 or c.get("status") in ("won", "lost", "sold"):
                r[5] = c.get("status") or "sold"
                r[6] = c.get("profit", "")
        ws.close()
        save(rows)
    for vid in VARIANTS:
        done = [r for r in rows if r[0] == vid and r[5] in ("won", "lost", "sold")]
        n = len(done)
        w = sum(1 for r in done if r[5] == "won")
        pnl = sum(float(r[6]) for r in done if r[6] != "")
        print(f"{vid}: closed {n}, wins {w}" + (f" ({100*w/n:.0f}%)" if n else "") + f", net {pnl:+.2f}, open {sum(1 for r in rows if r[0] == vid and r[5] == 'open')}")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    {"test": do_test, "trade": do_trade, "settle": do_settle}.get(cmd, lambda: print(__doc__))()
