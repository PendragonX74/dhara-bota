"""Valorant career lookup: FastAPI backend. Run: uvicorn app:app --reload"""
import asyncio, base64, gzip, hmac, json, math, os, re, secrets, time
from pathlib import Path
import aiohttp
from datetime import datetime
from dotenv import load_dotenv
load_dotenv()
from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.middleware.gzip import GZipMiddleware
import henrik

app = FastAPI()
app.add_middleware(GZipMiddleware, minimum_size=800)
_cache = {}

# Optional shared cache (Upstash Redis, free tier). Vercel runs several server copies that each forget everything
# when they go to sleep; this lets them share what was already fetched. Without the variables it is simply off.
REDIS_URL = os.environ.get("UPSTASH_REDIS_REST_URL") or os.environ.get("KV_REST_API_URL")
REDIS_TOKEN = os.environ.get("UPSTASH_REDIS_REST_TOKEN") or os.environ.get("KV_REST_API_TOKEN")

async def _redis(*cmd):
    """One Redis command over HTTPS. Any problem just means "not cached"."""
    if not (REDIS_URL and REDIS_TOKEN):
        return None
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=2)) as s:
            async with s.post(REDIS_URL, json=list(cmd), headers={"Authorization": f"Bearer {REDIS_TOKEN}"}) as r:
                return (await r.json(content_type=None)).get("result")
    except Exception:
        return None

async def cached(key, ttl, fn, post=lambda d: d, fresh=False):
    """Memory first, then the shared cache, then the provider. fresh=True (the refresh button) only accepts
    copies under 30s old, to spare the rate limit."""
    age = min(ttl, 30) if fresh else ttl
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < age:
        return hit[1]
    raw = await _redis("GET", "db2:" + key)
    if raw:
        try:
            t, val = json.loads(gzip.decompress(base64.b64decode(raw)))
            if time.time() - t < age:
                _cache[key] = (t, val)
                return val
        except (ValueError, OSError, TypeError):
            pass
    status, data = await fn()
    if status != 200:
        raise HTTPException(status or 502, {429: "Rate limited by data provider, retry shortly",
                                            404: "Not found"}.get(status, f"Data provider returned {status}"))
    val = post(data.get("data"))
    now = time.time()
    _cache[key] = (now, val)
    if REDIS_URL:
        packed = base64.b64encode(gzip.compress(json.dumps([now, val]).encode(), 5)).decode()
        await _redis("SET", "db2:" + key, packed, "EX", int(ttl))
    return val

def cdn(value, seconds, fresh=False):
    """Let Vercel's edge answer repeat requests without running the server at all (free, no setup)."""
    cc = "no-store" if fresh else f"public, max-age=0, s-maxage={seconds}, stale-while-revalidate={seconds}"
    return JSONResponse(value, headers={"Cache-Control": cc})

NO_ROUNDS = {"deathmatch", "hurm", "ggteam", "onefa", "escalation", "snowball"}   # modes without real rounds

def parse(m, puuid):
    """Reduce one v4 match to the numbers needed for the logged-in player's stats."""
    me = next((p for p in m["players"] if p["puuid"] == puuid), None)
    if not me: return None
    md, team, st = m["metadata"], me["team_id"], me["stats"]
    mine = next((t for t in m["teams"] if t["team_id"] == team), {})
    rw, rl = mine.get("rounds", {}).get("won", 0), mine.get("rounds", {}).get("lost", 0)
    mates = {p["puuid"] for p in m["players"] if p["team_id"] == team}
    by_round = {}
    for k in m.get("kills", []):
        by_round.setdefault(k["round"], []).append(k)
    kast = fb = flaw = k3 = k4 = k5 = cl = fd = 0
    dl, kl, dw, dtb = [], [], {}, [0, 0, 0, 0]
    rounds = m.get("rounds") or []
    q = (md.get("queue") or {}).get("id") or "unknown"
    for rd in rounds:
        ks = sorted(by_round.get(rd["id"], []), key=lambda k: k["time_in_round_in_ms"])
        mk = sum(k["killer"]["puuid"] == puuid for k in ks)
        died = next((k for k in ks if k["victim"]["puuid"] == puuid), None)
        assisted = any(a["puuid"] == puuid for k in ks for a in k.get("assistants", []))
        traded = bool(died) and any(
            k["victim"]["puuid"] == died["killer"]["puuid"] and k["killer"]["puuid"] in mates
            and 0 <= k["time_in_round_in_ms"] - died["time_in_round_in_ms"] <= 5000 for k in ks)
        kast += bool(mk or assisted or not died or traded)
        fd += bool(ks) and ks[0]["victim"]["puuid"] == puuid
        def _loc(k):
            l = k.get("location") or {}
            return [int(l["x"]), int(l["y"])] if l.get("x") is not None and l.get("y") is not None else None
        if died:
            t = died["time_in_round_in_ms"] / 1000
            dtb[0 if t < 25 else 1 if t < 50 else 2 if t < 75 else 3] += 1
            wn = (died.get("weapon") or {}).get("name") or "Ability"
            dw[wn] = dw.get(wn, 0) + 1
            if _loc(died): dl.append(_loc(died))
        for k in ks:
            if k["killer"]["puuid"] == puuid and _loc(k): kl.append(_loc(k))
        fb += bool(ks) and ks[0]["killer"]["puuid"] == puuid
        flaw += rd.get("winning_team") == team and not any(k["victim"]["puuid"] in mates for k in ks)
        k3 += mk == 3; k4 += mk == 4; k5 += mk >= 5
        dead, cst = set(), 0
        for k in ks:
            dead.add(k["victim"]["puuid"])
            alm, ale = len(mates) - len(dead & mates), (len(m["players"]) - len(mates)) - len(dead - mates)
            if cst == 0 and puuid not in dead and alm == 1 and ale >= 1: cst = ale
        if cst and rd.get("winning_team") == team: cl = max(cl, cst)
    ppl = [[p["puuid"], p.get("name"), p.get("tag"), p["team_id"] == team, (p.get("agent") or {}).get("id")]
           for p in m["players"] if p["puuid"] != puuid]
    # people: my party, and per player [my kills on them, their kills on me, their assists on my kills,
    # my assists on their kills, deaths of mine they avenged, deaths of theirs I avenged]
    pid = me.get("party_id")
    party = [p["puuid"] for p in m["players"] if pid and p["puuid"] != puuid and p.get("party_id") == pid]
    vs = {}
    def tally(who, i):
        if who != puuid: vs.setdefault(who, [0] * 9)[i] += 1
    for ks in by_round.values():
        for k in ks:
            killer, victim = k["killer"]["puuid"], k["victim"]["puuid"]
            helpers = [a["puuid"] for a in k.get("assistants", [])]
            if killer == puuid:
                tally(victim, 0)
                for h in helpers: tally(h, 2)
            elif puuid in helpers:
                tally(killer, 3)
            if victim == puuid:
                tally(killer, 1)
            # a trade: a teammate of the victim kills the killer within 5 seconds
            avenger = next((x["killer"]["puuid"] for x in ks if x["victim"]["puuid"] == killer
                            and 0 <= x["time_in_round_in_ms"] - k["time_in_round_in_ms"] <= 5000), None)
            if victim == puuid and avenger in mates:
                tally(avenger, 4)
            elif avenger == puuid and victim in mates:
                tally(victim, 5)
        # aces: five kills by one player in a round. A stolen ace: one teammate had four of the five kills
        # and another took the last one
        team_k = sorted((k for k in ks if k["killer"]["puuid"] in mates and k["victim"]["puuid"] not in mates),
                        key=lambda k: k["time_in_round_in_ms"])
        by = {}
        for k in team_k:
            by[k["killer"]["puuid"]] = by.get(k["killer"]["puuid"], 0) + 1
        for who, n in by.items():
            if n >= 5: tally(who, 6)
        if len(team_k) == 5:
            last = team_k[-1]["killer"]["puuid"]
            robbed = next((w for w, n in by.items() if n == 4 and w != last), None)
            if robbed and last == puuid: tally(robbed, 7)        # I took the ace from them
            elif robbed == puuid and robbed: tally(last, 8)      # they took it from me
    pm = {p["puuid"]: [p["stats"]["kills"], p["stats"]["deaths"], p["stats"]["assists"], p["stats"]["score"]]
          for p in m["players"] if p["puuid"] in party}
    wp = {}
    for k in m.get("kills", []):
        if k["killer"]["puuid"] == puuid:
            w = (k.get("weapon") or {}).get("name") or "Ability"
            wp[w] = wp.get(w, 0) + 1
    # lobby context for the rank estimate: how strong the lobby was, and how I did against exactly those players
    rn = len(rounds) or rw + rl or 1
    rk = [(p.get("tier") or {}).get("id") or 0 for p in m["players"]]
    rk = [t for t in rk if t >= 3]
    lt = round(sum(rk) / len(rk), 2) if len(rk) >= 5 else None
    rows = {p["puuid"]: (p["stats"]["score"] / rn, p["stats"]["damage"]["dealt"] / rn,
                         math.log((p["stats"]["kills"] + .5) / (p["stats"]["deaths"] + .5))) for p in m["players"]}
    z = None
    if len(rows) >= 6 and puuid in rows:
        zs = []
        for i in range(3):
            col = [r[i] for r in rows.values()]
            mu = sum(col) / len(col)
            sd = (sum((x - mu) ** 2 for x in col) / len(col)) ** .5
            if sd < 1e-9: zs = None; break
            zs.append((rows[puuid][i] - mu) / sd)
        if zs: z = round(sum(zs) / 3, 3)
    ffa = q == "deathmatch"
    nr = q in NO_ROUNDS
    pl = streak = None
    if nr:    # the whole game is one fake "round", so nothing per round means anything
        kast = fb = flaw = k3 = k4 = k5 = cl = fd = 0
        dtb = [0, 0, 0, 0]
    if ffa:   # everyone plays alone: placement by kills, and the best run of kills without dying
        pl = 1 + sum(1 for p in m["players"] if p["stats"]["kills"] > st["kills"])
        run = streak = 0
        for k in sorted(m.get("kills", []), key=lambda k: (k.get("round") or 0, k.get("time_in_match_in_ms", k["time_in_round_in_ms"]))):
            if k["killer"]["puuid"] == puuid:
                run += 1
                streak = max(streak, run)
            elif k["victim"]["puuid"] == puuid:
                run = 0
    return dict(ppl=ppl, vs=vs, party=party, pm=pm, psize=len(party) + 1 if pid else None, wp=wp, id=md["match_id"], t=md.get("started_at"), len=md.get("game_length_in_ms") or 0,
                map=(md.get("map") or {}).get("name"), agent=(me.get("agent") or {}).get("name"),
                season=(md.get("season") or {}).get("short"), tier=(me.get("tier") or {}).get("name"), tid=(me.get("tier") or {}).get("id"),
                win=None if ffa or rw == rl else bool(mine.get("won")), rw=rw, rl=rl, rounds=len(rounds) or rw + rl or 1, mode=q, aid=(me.get("agent") or {}).get("id"),
                k=st["kills"], d=st["deaths"], a=st["assists"], score=st["score"],
                dmg=st["damage"]["dealt"], dmgr=st["damage"]["received"],
                hs=st["headshots"], bs=st["bodyshots"], ls=st["legshots"],
                kast=kast, fb=fb, flaw=flaw, k3=k3, k4=k4, k5=k5, cl=cl, fd=fd, dl=dl, kl=kl, dw=dw, dtb=dtb, lt=lt, z=z,
                nr=nr, ffa=ffa, pl=pl, np=len(m["players"]) if ffa else None, streak=streak, av=1)

def _ms(v):
    """Normalise a unix-seconds, unix-ms or ISO date to milliseconds."""
    try:
        if isinstance(v, (int, float)): return int(v * 1000 if v < 1e12 else v)
        if isinstance(v, str) and v: return int(datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError: pass
    return None

def rr_merge(hist, stored):
    """One list of ranked RR changes (newest first) from the recent and the stored history."""
    out = {}
    for x in stored or []:
        if not x.get("match_id"): continue
        t = x.get("tier"); t = t.get("id") if isinstance(t, dict) else t
        out[x["match_id"]] = dict(id=x["match_id"], rr=x.get("last_mmr_change"), rip=x.get("ranking_in_tier"), tier=t, t=_ms(x.get("date")))
    for x in hist or []:
        if not x.get("match_id"): continue
        d = out.setdefault(x["match_id"], {"id": x["match_id"]})
        d.update(rr=x.get("mmr_change_to_last_game"), rip=x.get("ranking_in_tier"), tier=x.get("currenttier"))
        d["t"] = _ms(x.get("date_raw")) or d.get("t")
    return sorted(out.values(), key=lambda d: d.get("t") or 0, reverse=True)

@app.get("/api/profile")
async def profile(name: str, tag: str, fresh: bool = False):
    key = f"{name.lower()}#{tag.lower()}"
    acc = await cached("a:" + key, 300, lambda: henrik.get_account(name, tag), fresh=fresh)
    region, puuid = acc["region"], acc["puuid"]
    async def opt(k, fn):
        try: return await cached(k, 300, fn, fresh=fresh)
        except HTTPException: return None
    mmr, hist, stored = await asyncio.gather(
        opt("m:" + key, lambda: henrik.get_mmr(region, name, tag)),
        opt("h:" + key, lambda: henrik.get_mmr_history(region, name, tag)),
        opt("s:" + key, lambda: henrik.get_stored_rr(region, puuid)))
    # a partly failed answer must not be remembered
    return cdn({"account": acc, "mmr": mmr, "rr": rr_merge(hist, stored)}, 120,
               fresh or None in (mmr, hist, stored))

def career_summary(d):
    """All-time competitive totals from HenrikDev's stored matches: one request, no round-by-round data."""
    def blank(): return dict(g=0, w=0, l=0, k=0, d=0, score=0, rounds=0, hs=0, shots=0)
    total, acts, agents = blank(), {}, {}
    for m in d or []:
        try:
            meta, st, teams = m["meta"], m["stats"], m["teams"]
            mine = st["team"].lower()
            us, them = teams[mine] or 0, teams["blue" if mine == "red" else "red"] or 0
            sh = st["shots"]
            groups = [total, acts.setdefault((meta.get("season") or {}).get("short") or "?", blank()),
                      agents.setdefault((st.get("character") or {}).get("name") or "?", blank())]
            for g in groups:
                g["g"] += 1; g["w"] += us > them; g["l"] += us < them
                g["k"] += st["kills"]; g["d"] += st["deaths"]; g["score"] += st["score"]; g["rounds"] += us + them
                g["hs"] += sh["head"]; g["shots"] += sh["head"] + sh["body"] + sh["leg"]
        except (KeyError, TypeError, AttributeError):
            continue
    def done(name, g):
        return dict(name=name, games=g["g"], wr=100 * g["w"] / (g["w"] + g["l"]) if g["w"] + g["l"] else None,
                    kd=g["k"] / max(1, g["d"]), acs=g["score"] / max(1, g["rounds"]),
                    hs=100 * g["hs"] / g["shots"] if g["shots"] else None)
    order = lambda s: tuple(int(x) for x in re.findall(r"\d+", s))
    return dict(total=done("All", total),
                acts=[done(k, acts[k]) for k in sorted(acts, key=order, reverse=True)],
                agents=[done(k, v) for k, v in sorted(agents.items(), key=lambda x: -x[1]["g"])[:5]])

@app.get("/api/career")
async def career(region: str, puuid: str, fresh: bool = False):
    if not livesync.UUID.match(puuid) or region not in livesync.REGIONS:
        raise HTTPException(400, "Bad request")
    val = await cached(f"career:{puuid}", 900, lambda: henrik.get_stored_matches(region, puuid), career_summary, fresh)
    return cdn(val, 600, fresh)

def act_games(d):
    """Competitive games played per act, from the rank record. Counts games whose match data is missing."""
    out = {}
    for s in (d or {}).get("seasonal") or []:
        act = (s.get("season") or {}).get("short")
        if act:
            out[act] = s.get("games") or 0
    return {"acts": out}

@app.get("/api/acts")
async def acts(region: str, puuid: str, fresh: bool = False):
    if not livesync.UUID.match(puuid) or region not in livesync.REGIONS:
        raise HTTPException(400, "Bad request")
    val = await cached(f"acts:{puuid}", 900, lambda: henrik.get_rank_record(region, puuid), act_games, fresh)
    return cdn(val, 600, fresh)

def ffa_board(m):
    """Deathmatch: one leaderboard and a flat kill list. There are no rounds and no teams."""
    md = m["metadata"]
    ps = []
    for p in m["players"]:
        s = p["stats"]; sh = s["headshots"] + s["bodyshots"] + s["legshots"]
        card = (p.get("customization") or {}).get("card"); card = card.get("id") if isinstance(card, dict) else card
        ps.append(dict(puuid=p["puuid"], name=p.get("name"), tag=p.get("tag"), agent=(p.get("agent") or {}).get("name"),
                       aid=(p.get("agent") or {}).get("id"), card=card, k=s["kills"], d=s["deaths"], a=s["assists"],
                       score=s["score"], dmg=(s.get("damage") or {}).get("dealt") or 0,
                       hs=100 * s["headshots"] / sh if sh else None))
    ps.sort(key=lambda p: (-p["k"], p["d"], -p["score"]))
    for p in ps:
        p["pl"] = 1 + sum(1 for x in ps if x["k"] > p["k"])
    ks = sorted(m.get("kills", []), key=lambda k: (k.get("round") or 0, k.get("time_in_match_in_ms", k["time_in_round_in_ms"])))
    return dict(ffa=True, id=md["match_id"], t=md.get("started_at"), len=md.get("game_length_in_ms"),
                map=(md.get("map") or {}).get("name"), mode="deathmatch", players=ps,
                kills=[[k["killer"]["puuid"], k["victim"]["puuid"], k.get("time_in_match_in_ms", k["time_in_round_in_ms"]),
                        (k.get("weapon") or {}).get("name") or "Ability"] for k in ks])

def board(m):
    """Full scoreboard and round timeline for one match."""
    if ((m["metadata"].get("queue") or {}).get("id")) == "deathmatch":
        return ffa_board(m)
    md, rounds = m["metadata"], m.get("rounds") or []
    n, fb, fdth, byr = len(rounds) or 1, {}, {}, {}
    for k in m.get("kills", []): byr.setdefault(k["round"], []).append(k)
    for ks in byr.values():
        ks.sort(key=lambda k: k["time_in_round_in_ms"])
        fb[ks[0]["killer"]["puuid"]] = fb.get(ks[0]["killer"]["puuid"], 0) + 1
        fdth[ks[0]["victim"]["puuid"]] = fdth.get(ks[0]["victim"]["puuid"], 0) + 1
    team_of = {p["puuid"]: p["team_id"] for p in m["players"]}
    # per player: rounds with a kill/assist/survival/trade, rounds with 3+ kills, plants and defuses
    kast, multi, plants, defuses = {}, {}, {}, {}
    for r in rounds:
        ks = byr.get(r.get("id"), [])
        for puuid in team_of:
            killed = sum(1 for k in ks if k["killer"]["puuid"] == puuid)
            if killed >= 3: multi[puuid] = multi.get(puuid, 0) + 1
            dead = next((k for k in ks if k["victim"]["puuid"] == puuid), None)
            ok = killed > 0 or dead is None or any(puuid in [(a.get("puuid") if isinstance(a, dict) else a) for a in (k.get("assistants") or [])] for k in ks)
            if not ok and dead:   # traded: a teammate killed my killer within 5 seconds
                ok = any(k["victim"]["puuid"] == dead["killer"]["puuid"] and team_of.get(k["killer"]["puuid"]) == team_of[puuid]
                         and 0 <= k["time_in_round_in_ms"] - dead["time_in_round_in_ms"] <= 5000 for k in ks)
            if ok: kast[puuid] = kast.get(puuid, 0) + 1
        for key, store in (("plant", plants), ("defuse", defuses)):
            who = ((r.get(key) or {}).get("player") or {}).get("puuid")
            if who: store[who] = store.get(who, 0) + 1
    ps = []
    for p in m["players"]:
        s = p["stats"]; sh = s["headshots"] + s["bodyshots"] + s["legshots"]
        card = (p.get("customization") or {}).get("card"); card = card.get("id") if isinstance(card, dict) else card
        eco = ((p.get("economy") or {}).get("spent") or {}).get("average")
        ps.append(dict(puuid=p["puuid"], name=p["name"], tag=p["tag"], team=p["team_id"], agent=(p.get("agent") or {}).get("name"),
            aid=(p.get("agent") or {}).get("id"), tid=(p.get("tier") or {}).get("id"), card=card, lvl=p.get("account_level"),
            k=s["kills"], d=s["deaths"], a=s["assists"], acs=s["score"] / n, adr=s["damage"]["dealt"] / n,
            dd=(s["damage"]["dealt"] - s["damage"].get("received", 0)) / n,
            hs=100 * s["headshots"] / sh if sh else 0, fb=fb.get(p["puuid"], 0), fd=fdth.get(p["puuid"], 0),
            kast=100 * kast.get(p["puuid"], 0) / n, mk=multi.get(p["puuid"], 0),
            hit=[s["headshots"], s["bodyshots"], s["legshots"]], eco=eco,
            sp=plants.get(p["puuid"], 0), df=defuses.get(p["puuid"], 0)))
    def buy(r):
        tot, cnt = {}, {}
        for x in r.get("stats") or []:
            who = (x.get("player") or {}).get("puuid"); lv = (x.get("economy") or {}).get("loadout_value")
            if who in team_of and lv is not None:
                t = team_of[who]; tot[t] = tot.get(t, 0) + lv; cnt[t] = cnt.get(t, 0) + 1
        return {t: tot[t] / cnt[t] for t in tot}
    def spike(r, key):
        x = r.get(key)
        if not x: return None
        return [x.get("site"), x.get("round_time_in_ms"), (x.get("player") or {}).get("puuid")]
    return dict(id=md["match_id"], t=md.get("started_at"), len=md.get("game_length_in_ms"), map=(md.get("map") or {}).get("name"),
        mode=(md.get("queue") or {}).get("id"), players=ps,
        teams=[dict(id=t["team_id"], won=t.get("won"), rw=t["rounds"]["won"], rl=t["rounds"]["lost"]) for t in m["teams"]],
        rounds=[dict(w=r.get("winning_team"), r=r.get("result"), ec=buy(r), pl=spike(r, "plant"), df=spike(r, "defuse"),
            ks=[[k["killer"]["puuid"], k["victim"]["puuid"], k["time_in_round_in_ms"], (k.get("weapon") or {}).get("name") or "Ability",
                 [(a.get("puuid") if isinstance(a, dict) else a) for a in (k.get("assistants") or [])]]
                for k in byr.get(r.get("id"), [])]) for r in rounds], v=3)

@app.get("/api/match")
async def match(region: str, id: str):
    return cdn(await cached(f"match3:{id}", 86400, lambda: henrik.get_match(region, id), board), 86400)

@app.get("/api/matches")
async def matches(region: str, name: str, tag: str, puuid: str, start: int = 0, mode: str = "all", fresh: bool = False):
    """One page of 10 games (all queues by default), newest first. `raw` < 10 means the history has ended."""
    raw = {}
    def post(d):
        raw["n"] = len(d or [])
        return {"matches": [x for x in (parse(m, puuid) for m in d or []) if x], "raw": raw["n"]}
    val = await cached(f"mt:{puuid}:{mode}:{start}", 600,
                       lambda: henrik.get_matches(region, name, tag, 10, start, mode), post, fresh)
    return cdn(val, 120, fresh)

@app.get("/")
async def index():
    return FileResponse(Path(__file__).parent / "static" / "index.html")

# ---------------------------------------------------------------- extras for the new frontend
VAPI = "https://valorant-api.com/v1"

async def vapi(path):
    """Public valorant-api.com (no key needed). Returns (status, json) like henrik._get."""
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as s:
            async with s.get(VAPI + path) as r:
                return r.status, await r.json(content_type=None)
    except Exception:
        return 0, {}

def _season(items):
    now = time.time() * 1000
    byid = {x["uuid"]: x for x in items}
    for x in items:
        if "Act" not in (x.get("type") or ""): continue
        a, b = _ms(x.get("startTime")), _ms(x.get("endTime"))
        if a and b and a <= now < b:
            ep = byid.get(x.get("parentUuid"), {}).get("displayName")
            lab = " ".join(filter(None, [(ep or "").title(), (x.get("displayName") or "").title().replace("Iii", "III").replace("Ii", "II").replace("Iv", "IV").replace("Vi", "VI")]))
            return dict(start=x["startTime"], end=x["endTime"], label=lab or "Current act")
    return dict(start=None, end=None, label="Current act")

def _shorts(items):
    """Act id -> HenrikDev-style label ("e11a6"), so peaks from the helper read the same as the rest of the site.
    Episodes have no type in this data, so each act is read from its parent: "EPISODE 9" is e9, "V25" is e10,
    "V26" is e11, and so on. A year split into two halves keeps one number (acts I-VI)."""
    items = [x for x in items or [] if isinstance(x, dict) and x.get("uuid")]
    byid = {x["uuid"]: x for x in items}
    roman = {"I": 1, "II": 2, "III": 3, "IV": 4, "V": 5, "VI": 6}
    out = {}
    for a in items:
        if "Act" not in (a.get("type") or ""):
            continue
        parent = (byid.get(a.get("parentUuid")) or {}).get("displayName") or ""
        ep, year = re.search(r"EPISODE\s*(\d+)", parent, re.I), re.fullmatch(r"V(\d\d)", parent, re.I)
        num = roman.get((a.get("displayName") or "").upper().replace("ACT", "").strip())
        if num and (ep or year):
            out[a["uuid"].lower()] = f"e{int(ep.group(1)) if ep else int(year.group(1)) - 15}a{num}"
    return out

async def season_shorts():
    try:
        return await cached("season_shorts", 86400, lambda: vapi("/seasons"), _shorts)
    except HTTPException:
        return {}

@app.get("/api/season")
async def season():
    return await cached("season", 3600, lambda: vapi("/seasons"), _season)

@app.get("/api/live/assets")
async def live_assets():
    async def build():
        ag, mp, tr, wp = await asyncio.gather(vapi("/agents?isPlayableCharacter=true"), vapi("/maps"), vapi("/competitivetiers"), vapi("/weapons"))
        if 200 not in (ag[0], mp[0], tr[0]): return 502, {}
        agents = {a["uuid"]: dict(name=a["displayName"], role=(a.get("role") or {}).get("displayName"),
                                  role_icon=(a.get("role") or {}).get("displayIcon"),
                                  colors=a.get("backgroundGradientColors")) for a in ag[1]["data"]}
        maps = {}
        for m in mp[1]["data"]:
            v = dict(name=m["displayName"], splash=m.get("splash"), icon=m.get("displayIcon"), xm=m.get("xMultiplier"), ym=m.get("yMultiplier"), xa=m.get("xScalarToAdd"), ya=m.get("yScalarToAdd"),
                     calls=[[f'{c.get("superRegionName") or ""} {c.get("regionName") or ""}'.strip(), c["location"]["x"], c["location"]["y"]]
                            for c in m.get("callouts") or [] if c.get("location")])
            maps[m["uuid"]] = v
            if m.get("mapUrl"): maps[m["mapUrl"]] = v
        tiers = {t["tier"]: dict(name=t["tierName"].title(), icon=t.get("smallIcon") or t.get("largeIcon"))
                 for t in tr[1]["data"][-1]["tiers"] if t.get("tierName")}
        weapons = {w["displayName"]: w.get("displayIcon") for w in (wp[1].get("data") or [])} if wp[0] == 200 else {}
        return 200, {"data": dict(agents=agents, maps=maps, tiers=tiers, weapons=weapons)}
    return await cached("live_assets", 86400, build)

# ---------------------------------------------------------------- remote live sync (see livesync.py)
import livesync
livesync.PARSE = parse

def _ip(req: Request):
    return (req.headers.get("x-forwarded-for") or (req.client.host if req.client else "?")).split(",")[0].strip()

def _secret(body):
    secret = body.get("secret")
    if not isinstance(secret, str) or not 24 <= len(secret) <= 128:
        raise HTTPException(400, "Bad secret")
    return secret

def _wait(v, top):
    try:
        return min(max(int(v or 0), 0), top)
    except (TypeError, ValueError):
        return 0

@app.post("/api/agent/push")
async def agent_push(request: Request, body: dict = Body(...)):
    """The PC helper calls this: a full snapshot when something changed, or snap=null as a heartbeat.
    `pick` carries the agent-picking state (control-key hash + owned agents), or null when it is turned off."""
    secret, snap = _secret(body), body.get("snap")
    try:
        code, need = livesync.accept(secret, snap if isinstance(snap, dict) else None, body.get("pick"),
                                     request.headers.get("user-agent", ""))
    except PermissionError:
        raise HTTPException(403, "Secret does not match this code")
    except OverflowError:
        raise HTTPException(503, "Server is full, try again later")
    return {"code": code, "need": need}

@app.post("/api/agent/cmd")
async def agent_cmd(body: dict = Body(...)):
    """The helper long-polls here during agent select. Replies the moment a pick is queued, or {cmd: null}."""
    secret = _secret(body)
    try:
        s = livesync.helper(secret)
    except PermissionError:
        raise HTTPException(403, "Secret does not match this code")
    except LookupError:
        raise HTTPException(404, "No session yet")
    end = time.time() + _wait(body.get("wait"), 20)
    while True:
        c = livesync.take(s)
        if c or time.time() >= end or not s.pick:
            return {"cmd": c}
        await asyncio.sleep(0.2)

@app.post("/api/agent/ack")
async def agent_ack(body: dict = Body(...)):
    """The helper reports how a pick went, so the phone can say "locked in" or show the game's error."""
    try:
        s = livesync.helper(_secret(body))
    except PermissionError:
        raise HTTPException(403, "Secret does not match this code")
    except LookupError:
        raise HTTPException(404, "No session yet")
    livesync.ack(s, body.get("id"), body.get("ok"), body.get("err"))
    return {"ok": True}

def _pick_session(request, body):
    """The session for a pick request, only when the caller holds the control key (not just the view code)."""
    try:
        s = livesync.find(body.get("code") or "", _ip(request))
    except LookupError as e:
        limited = str(e) == "limited"
        raise HTTPException(429 if limited else 404, "Too many wrong codes, wait a minute" if limited else "Code not found")
    if not livesync.can_pick(s, body.get("key")):
        if livesync.bad_key(_ip(request)):
            raise HTTPException(429, "Too many wrong tries, wait a minute")
        raise HTTPException(403, "Agent picking is off, or this link was replaced. Scan the QR in the helper again.")
    return s

@app.post("/api/pick/info")
async def pick_info(request: Request, body: dict = Body(...)):
    """For the /pick page: which agents you own, and the server clock (to show the agent-select timer)."""
    s = _pick_session(request, body)
    return {"owned": s.owned, "now": time.time()}

@app.post("/api/pick")
async def pick(request: Request, body: dict = Body(...)):
    """Hover (select) or lock an agent. Waits up to ~9 s for the helper to report back."""
    s = _pick_session(request, body)
    action, agent = body.get("action"), body.get("agent")
    if action not in ("select", "lock") or not isinstance(agent, str) or not livesync.UUID.match(agent):
        raise HTTPException(400, "Bad request")
    agent = agent.lower()
    err = livesync.check(s, agent)
    if err:
        raise HTTPException(409, err)
    cid = livesync.queue(s, action, agent)
    end = time.time() + 9
    while time.time() < end:
        a = s.acks.get(cid)
        if a:
            if a["ok"]:
                return {"ok": True}
            raise HTTPException(409, a["err"] or "The game refused that pick")
        await asyncio.sleep(0.2)
    return {"ok": False, "pending": True}

# ---------------------------------------------------------------- owner-only admin page
# Set ADMIN_TOKEN in Vercel (Settings -> Environment Variables) to a long random string. Without it, /admin is off.
# Nobody else can list codes: no public endpoint ever returns them, and /api/live needs the exact code.
INSTANCE, STARTED = secrets.token_hex(3), time.time()

@app.get("/api/admin/sessions")
async def admin_sessions(request: Request):
    tok = os.environ.get("ADMIN_TOKEN", "")
    if len(tok) < 16:
        raise HTTPException(404, "Not found")
    given = request.headers.get("x-admin-token", "")
    if not hmac.compare_digest(given.encode(), tok.encode()):
        if livesync.bad_key(_ip(request)):
            raise HTTPException(429, "Too many wrong tries, wait a minute")
        raise HTTPException(403, "Wrong admin token")
    rows = livesync.admin_list()
    return {"instance": INSTANCE, "up": round(time.time() - STARTED), "count": len(rows),
            "online": sum(r["online"] for r in rows), "sessions": rows}

@app.get("/api/agent/release")
async def agent_release(channel: str = "friends"):
    """The newest helper release for a channel, from release.json (written by release.py). The helper only installs it
    if the signature matches the public key built into it, so this file being public is fine."""
    import json
    try:
        data = json.loads((Path(__file__).parent / "release.json").read_text())
    except (OSError, ValueError):
        data = {}
    m = data.get(channel) if channel in ("friends", "owner") and isinstance(data, dict) else None
    return JSONResponse(m if isinstance(m, dict) else {}, headers={"Cache-Control": "no-store"})

@app.get("/admin")
async def admin_page():
    return FileResponse(Path(__file__).parent / "static" / "admin.html", headers={"X-Robots-Tag": "noindex", "Cache-Control": "no-store"})

@app.get("/pick")
async def pick_page():
    return FileResponse(Path(__file__).parent / "static" / "pick.html", headers={"X-Robots-Tag": "noindex", "Cache-Control": "no-store"})

@app.get("/api/live")
async def live(request: Request, code: str, v: int = 0, wait: int = 0):
    """Viewers read a lobby with its code. Pass the last `v` you saw plus wait=20 to long-poll: the reply
    comes the moment something changes, or as a tiny {same: true} after the wait."""
    try:
        s = livesync.find(code, _ip(request))
    except LookupError as e:
        limited = str(e) == "limited"
        raise HTTPException(429 if limited else 404, "Too many wrong codes, wait a minute" if limited else "Code not found")
    livesync.watched(s, _ip(request))
    end = time.time() + min(max(wait, 0), 25)
    while v and livesync.ver(s) == v and time.time() < end:
        await asyncio.sleep(0.4)
    cur = livesync.ver(s)
    if v and cur == v:
        return {"v": cur, "same": True, "online": livesync.online(s)}
    try:
        roles = {k.lower(): ag.get("role") for k, ag in (await live_assets())["agents"].items()}
    except Exception:
        roles = {}
    out = livesync.snapshot(s, roles, await season_shorts())
    out["inst"] = INSTANCE                       # which server copy answered (shows up on /admin too)
    return out
