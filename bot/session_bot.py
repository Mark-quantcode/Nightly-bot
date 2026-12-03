#!/usr/bin/env python3
"""Session-open multiplier bot. PAPER ONLY: fake money, no account, no token.

At each market-session open (Sydney, Tokyo, London, New York) it looks at what the market did
and takes simulated Deriv-style Multiplier trades at several multipliers. It then writes a log of
what it observed, per session and per multiplier, to docs/data/session_log.json (shown in the app).

How a session is handled (all times UTC):
  open            the session's opening time, the price then is P0
  +5 min          the bot looks at the first 5 minutes. Direction = which way price moved.
  +5 min          entry. Two strategies are simulated side by side:
                    momentum = trade WITH that first move, fade = trade AGAINST it
  +65 min         exit (a 60 minute hold), unless the position was stopped out first
Each trade is repeated for every multiplier in MULTS, so you can see which multiplier works.

The prices are Deriv's real 1-minute history from the public feed, so the bot does not have to be running
at the open: it fetches the finished session afterwards and replays it. Trades cannot be placed here.

Usage:
  python bot/session_bot.py            # process every finished session not yet logged
  python bot/session_bot.py --offline  # fake random-walk prices, for testing
"""
import json, os, sys, time, math, random, argparse
from datetime import datetime, timezone, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "docs", "data", "session_log.json")
WS_URL = "wss://api.derivws.com/trading/v1/options/ws/public"

# ---------------- settings you can edit ----------------
INSTRUMENTS = [  # (Deriv symbol, display name, group)
    ("cryBTCUSD", "BTC/USD", "Crypto"),
    ("cryETHUSD", "ETH/USD", "Crypto"),
    ("frxEURUSD", "EUR/USD", "Forex"),
    ("frxUSDJPY", "USD/JPY", "Forex"),
    ("R_100", "Volatility 100 (control)", "Synthetic"),   # random by design: a good yardstick, nothing should work here
]
MULTS = {"Crypto": [2, 5, 10, 20], "Forex": [20, 50, 100, 200], "Synthetic": [50, 100, 200, 300]}  # estimates, see the app note
SESSIONS = {"Sydney": 22, "Tokyo": 0, "London": 8, "New York": 13}   # opening hour, UTC
STAKE = 10.0
FEE = 0.0005            # about 0.05% of stake x multiplier when a trade opens (estimate)
SLIP = 0.0002           # 0.02% slippage per side
OBSERVE_MIN = 5
HOLD_MIN = 60
MIN_MOVE = 0.00005      # a first-5-minute move smaller than 0.005% counts as flat: no trade
BACKFILL_DAYS = 7
KEEP = 400              # sessions kept in the log
# --------------------------------------------------------

STRATS = ("momentum", "fade")


def now_utc():
    return datetime.now(timezone.utc)


# ---------------- data ----------------
class Feed:
    def __init__(self, offline):
        self.offline, self.ws, self.unavailable = offline, None, set()
        if not offline:
            try:
                import websocket
            except ImportError:
                sys.exit("Missing library. Run:  pip install websocket-client")
            self.ws = websocket.create_connection(WS_URL, timeout=30)

    def candles(self, sym, start, count):
        """1-minute candles starting at epoch `start`. Returns a list of dicts or None if unavailable."""
        if sym in self.unavailable:
            return None
        if self.offline:
            return fake_candles(sym, start, count)
        rid = int(time.time() * 1000) % 1000000000
        self.ws.send(json.dumps({"ticks_history": sym, "style": "candles", "granularity": 60,
                                 "start": start, "end": start + count * 60, "count": count, "req_id": rid}))
        while True:
            r = json.loads(self.ws.recv())
            if r.get("req_id") != rid:
                continue
            if "error" in r:
                msg = json.dumps(r["error"])[:160]
                print(f"  {sym}: feed says {msg}")
                if any(w in msg.lower() for w in ("symbol", "invalid", "not found", "unknown")):
                    self.unavailable.add(sym)
                return None
            return [{"t": int(c["epoch"]), "o": float(c["open"]), "h": float(c["high"]),
                     "l": float(c["low"]), "c": float(c["close"])} for c in r.get("candles", [])]


def fake_candles(sym, start, count):
    rnd = random.Random(f"{sym}{start}")
    p = 100.0 * (1 + sum(ord(c) for c in sym) % 9)
    out = []
    for i in range(count):
        o = p
        c = o * (1 + rnd.gauss(0, 0.0004))
        out.append({"t": start + 60 * i, "o": o, "h": max(o, c) * (1 + abs(rnd.gauss(0, 0.0002))),
                    "l": min(o, c) * (1 - abs(rnd.gauss(0, 0.0002))), "c": c})
        p = c
    return out


def forex_closed(ts):
    d = datetime.fromtimestamp(ts, timezone.utc)
    day, hr = d.weekday(), d.hour + d.minute / 60   # Mon=0
    return (day == 4 and hr >= 22) or day == 5 or (day == 6 and hr < 22)


# ---------------- one session ----------------
def pct(a, b):
    return round((a / b - 1) * 100, 4)


def trade(candles, entry_price, direction, mult, entry_i):
    """Replay a multiplier trade over candles[entry_i:]. Returns the result dict."""
    d = 1 if direction == "up" else -1
    entry = entry_price * (1 + d * SLIP)
    expo = STAKE * mult
    fee = expo * FEE
    mfe = mae = 0.0
    for k in range(entry_i, len(candles)):
        c = candles[k]
        worst = c["l"] if d == 1 else c["h"]       # worst case first: assume the bad extreme came before the good one
        best = c["h"] if d == 1 else c["l"]
        mae = min(mae, expo * (worst / entry - 1) * d)
        mfe = max(mfe, expo * (best / entry - 1) * d)
        if mae <= -STAKE:
            return {"result": "stopped out", "minutes": k - entry_i + 1, "pnl": -STAKE, "net": round(-STAKE - fee, 2),
                    "mfe": round(mfe, 2), "mae": round(-STAKE, 2)}
    exit_px = candles[-1]["c"] * (1 - d * SLIP)
    pnl = max(-STAKE, expo * (exit_px / entry - 1) * d)
    return {"result": "held to end", "minutes": len(candles) - entry_i, "pnl": round(pnl, 2), "net": round(pnl - fee, 2),
            "mfe": round(mfe, 2), "mae": round(max(mae, -STAKE), 2)}


def analyse(feed, inst, session, open_ts):
    sym, name, group = inst
    need = OBSERVE_MIN + HOLD_MIN
    cs = feed.candles(sym, open_ts, need + 2)
    if not cs:
        return None
    cs = [c for c in cs if open_ts <= c["t"] < open_ts + need * 60]
    if len(cs) < need - 5:
        return None                                      # market was closed or data is thin: nothing to learn
    p0 = cs[0]["o"]
    at = lambda m: cs[min(m, len(cs)) - 1]["c"]          # price at the end of minute m
    hi, lo = max(c["h"] for c in cs), min(c["l"] for c in cs)
    p5, pend = at(OBSERVE_MIN), cs[-1]["c"]
    m5 = p5 / p0 - 1
    moves = {str(m): pct(at(m), p0) for m in (5, 15, 30, 60) if m <= len(cs)}
    moves["end"] = pct(pend, p0)
    follow = None
    if abs(m5) >= MIN_MOVE:
        follow = (pend / p5 - 1) * (1 if m5 > 0 else -1) > 0       # did price keep going the same way after minute 5?
    d = datetime.fromtimestamp(open_ts, timezone.utc)
    rec = {"id": f"{sym}|{session}|{d.date()}", "inst": sym, "name": name, "group": group, "session": session,
           "date": str(d.date()), "open_ts": open_ts, "p0": round(p0, 5), "moves": moves,
           "hi_pct": pct(hi, p0), "lo_pct": pct(lo, p0), "range_pct": round((hi - lo) / p0 * 100, 4),
           "first_dir": "up" if m5 > 0 else "down", "follow": follow, "trades": [], "skipped": None}
    if abs(m5) < MIN_MOVE:
        rec["skipped"] = "first 5 minutes were flat, no trade"
        return rec
    first = "up" if m5 > 0 else "down"
    fade = "down" if first == "up" else "up"
    tail = cs[OBSERVE_MIN:]                                # candles after the entry minute
    for strat, direction in (("momentum", first), ("fade", fade)):
        for mult in MULTS[group]:
            r = trade(tail, p5, direction, mult, 0)
            r.update({"strat": strat, "mult": mult, "dir": direction})
            rec["trades"].append(r)
    return rec


# ---------------- summary ----------------
def summarise(sessions):
    rows = {}
    for s in sessions:
        for t in s["trades"]:
            k = f"{s['inst']}|{s['session']}|{t['strat']}|{t['mult']}"
            r = rows.setdefault(k, {"inst": s["inst"], "name": s["name"], "group": s["group"], "session": s["session"],
                                    "strat": t["strat"], "mult": t["mult"], "n": 0, "wins": 0, "stops": 0, "net": 0.0, "minutes": 0})
            r["n"] += 1
            r["wins"] += 1 if t["net"] > 0 else 0
            r["stops"] += 1 if t["result"] == "stopped out" else 0
            r["net"] += t["net"]
            r["minutes"] += t["minutes"]
    for r in rows.values():
        r["net"] = round(r["net"], 2)
        r["win_rate"] = round(100 * r["wins"] / r["n"], 1)
        r["stop_rate"] = round(100 * r["stops"] / r["n"], 1)
        r["avg_net"] = round(r["net"] / r["n"], 2)
        r["avg_minutes"] = round(r["minutes"] / r["n"], 1)
        del r["minutes"]
    obs = {}
    for s in sessions:
        k = f"{s['inst']}|{s['session']}"
        o = obs.setdefault(k, {"inst": s["inst"], "name": s["name"], "group": s["group"], "session": s["session"],
                               "n": 0, "follow_n": 0, "follow_yes": 0, "abs5": 0.0, "range": 0.0, "up": 0})
        o["n"] += 1
        o["range"] += s["range_pct"]
        o["abs5"] += abs(s["moves"].get("5", 0))
        o["up"] += 1 if s["first_dir"] == "up" else 0
        if s["follow"] is not None:
            o["follow_n"] += 1
            o["follow_yes"] += 1 if s["follow"] else 0
    for o in obs.values():
        o["avg_range_pct"] = round(o.pop("range") / o["n"], 3)
        o["avg_first5_pct"] = round(o.pop("abs5") / o["n"], 3)
        o["up_first_pct"] = round(100 * o.pop("up") / o["n"])
        o["follow_rate"] = round(100 * o["follow_yes"] / o["follow_n"]) if o["follow_n"] else None
    return rows, obs


def notes(rows, obs):
    out = []
    for o in sorted(obs.values(), key=lambda x: (x["name"], x["session"])):
        if o["n"] < 3 or o["follow_rate"] is None:
            continue
        mine = [r for r in rows.values() if r["inst"] == o["inst"] and r["session"] == o["session"]]
        best = max(mine, key=lambda r: r["net"], default=None)
        line = (f"{o['session']} open on {o['name']}: after the first 5 minutes' move, price kept going the same way in {o['follow_yes']} of "
                f"{o['follow_n']} sessions ({o['follow_rate']}%), average range {o['avg_range_pct']}% over the hour.")
        if best:
            line += f" Best so far: {best['strat']} x{best['mult']}, net ${best['net']:+.2f} over {best['n']} trades."
        if o["n"] < 30:
            line += " (Too few sessions to trust yet.)"
        out.append(line)
    return out


# ---------------- main ----------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--offline", action="store_true")
    ap.add_argument("--backfill", type=int, default=BACKFILL_DAYS)
    args = ap.parse_args()

    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    log = json.load(open(OUT)) if os.path.exists(OUT) else {"sessions": []}
    have = {s["id"] for s in log["sessions"]}
    now = now_utc()
    feed = Feed(args.offline)
    new, tried = 0, 0
    day0 = (now - timedelta(days=args.backfill)).replace(hour=0, minute=0, second=0, microsecond=0)
    days = [day0 + timedelta(days=i) for i in range(args.backfill + 2)]
    for day in days:
        for session, hour in SESSIONS.items():
            open_dt = day.replace(hour=hour)
            open_ts = int(open_dt.timestamp())
            if open_dt + timedelta(minutes=OBSERVE_MIN + HOLD_MIN + 5) > now or open_dt < now - timedelta(days=args.backfill):
                continue
            for inst in INSTRUMENTS:
                sid = f"{inst[0]}|{session}|{open_dt.date()}"
                if sid in have:
                    continue
                if inst[2] == "Forex" and (forex_closed(open_ts) or forex_closed(open_ts + 3600)):
                    continue
                tried += 1
                rec = analyse(feed, inst, session, open_ts)
                if rec:
                    log["sessions"].append(rec)
                    have.add(sid)
                    new += 1
                if not args.offline:
                    time.sleep(0.15)
    sessions = sorted(log["sessions"], key=lambda s: s["open_ts"])[-KEEP:]
    rows, obs = summarise(sessions)
    log.update({"updated": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "paper_only": True, "sessions": sessions,
                "summary": list(rows.values()), "observations": list(obs.values()), "notes": notes(rows, obs),
                "unavailable": sorted(feed.unavailable),
                "settings": {"stake": STAKE, "fee_pct_of_exposure": FEE * 100, "slippage_pct_per_side": SLIP * 100,
                             "observe_min": OBSERVE_MIN, "hold_min": HOLD_MIN, "sessions_utc": SESSIONS, "mults": MULTS}})
    json.dump(log, open(OUT, "w"), separators=(",", ":"))
    print(f"Checked {tried} session windows, logged {new} new. Total sessions in log: {len(sessions)}.")
    if feed.unavailable:
        print("Not offered by the feed (skipped):", ", ".join(sorted(feed.unavailable)))
    for n in log["notes"][:6]:
        print("-", n)
    return 0


if __name__ == "__main__":
    sys.exit(main())
