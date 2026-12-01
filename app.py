"""Valorant career lookup: FastAPI backend. Run: uvicorn app:app --reload"""
import asyncio, time
from pathlib import Path
from datetime import datetime
from dotenv import load_dotenv
load_dotenv()
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
import henrik

app = FastAPI()
_cache = {}

async def cached(key, ttl, fn, post=lambda d: d):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    status, data = await fn()
    if status != 200:
        raise HTTPException(status or 502, {429: "Rate limited by data provider, retry shortly",
                                            404: "Not found"}.get(status, f"Data provider returned {status}"))
    val = post(data.get("data"))
    _cache[key] = (time.time(), val)
    return val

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
    kast = fb = flaw = k3 = k4 = k5 = 0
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
        fb += bool(ks) and ks[0]["killer"]["puuid"] == puuid
        flaw += rd.get("winning_team") == team and not any(k["victim"]["puuid"] in mates for k in ks)
        k3 += mk == 3; k4 += mk == 4; k5 += mk >= 5
    return dict(id=md["match_id"], t=md.get("started_at"), len=md.get("game_length_in_ms") or 0,
                map=(md.get("map") or {}).get("name"), agent=(me.get("agent") or {}).get("name"),
                season=(md.get("season") or {}).get("short"), tier=(me.get("tier") or {}).get("name"), tid=(me.get("tier") or {}).get("id"),
                win=None if rw == rl else bool(mine.get("won")), rw=rw, rl=rl, rounds=len(rounds) or rw + rl or 1, mode=q, aid=(me.get("agent") or {}).get("id"),
                k=st["kills"], d=st["deaths"], a=st["assists"], score=st["score"],
                dmg=st["damage"]["dealt"], dmgr=st["damage"]["received"],
                hs=st["headshots"], bs=st["bodyshots"], ls=st["legshots"],
                kast=kast, fb=fb, flaw=flaw, k3=k3, k4=k4, k5=k5)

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
async def profile(name: str, tag: str):
    key = f"{name.lower()}#{tag.lower()}"
    acc = await cached("a:" + key, 300, lambda: henrik.get_account(name, tag))
    region, puuid = acc["region"], acc["puuid"]
    async def opt(k, fn):
        try: return await cached(k, 300, fn)
        except HTTPException: return None
    mmr, hist, stored = await asyncio.gather(
        opt("m:" + key, lambda: henrik.get_mmr(region, name, tag)),
        opt("h:" + key, lambda: henrik.get_mmr_history(region, name, tag)),
        opt("s:" + key, lambda: henrik.get_stored_rr(region, puuid)))
    return {"account": acc, "mmr": mmr, "rr": rr_merge(hist, stored)}

def board(m):
    """Full scoreboard and round timeline for one match."""
    md, rounds = m["metadata"], m.get("rounds") or []
    n, fb, byr = len(rounds) or 1, {}, {}
    for k in m.get("kills", []): byr.setdefault(k["round"], []).append(k)
    for ks in byr.values():
        f = min(ks, key=lambda k: k["time_in_round_in_ms"])["killer"]["puuid"]; fb[f] = fb.get(f, 0) + 1
    ps = []
    for p in m["players"]:
        s = p["stats"]; sh = s["headshots"] + s["bodyshots"] + s["legshots"]
        card = (p.get("customization") or {}).get("card"); card = card.get("id") if isinstance(card, dict) else card
        ps.append(dict(puuid=p["puuid"], name=p["name"], tag=p["tag"], team=p["team_id"], agent=(p.get("agent") or {}).get("name"),
            aid=(p.get("agent") or {}).get("id"), tid=(p.get("tier") or {}).get("id"), card=card, lvl=p.get("account_level"),
            k=s["kills"], d=s["deaths"], a=s["assists"], acs=s["score"] / n, adr=s["damage"]["dealt"] / n,
            hs=100 * s["headshots"] / sh if sh else 0, fb=fb.get(p["puuid"], 0)))
    return dict(id=md["match_id"], t=md.get("started_at"), len=md.get("game_length_in_ms"), map=(md.get("map") or {}).get("name"),
        mode=(md.get("queue") or {}).get("id"), players=ps,
        teams=[dict(id=t["team_id"], won=t.get("won"), rw=t["rounds"]["won"], rl=t["rounds"]["lost"]) for t in m["teams"]],
        rounds=[dict(w=r.get("winning_team"), r=r.get("result")) for r in rounds])

@app.get("/api/match")
async def match(region: str, id: str):
    return await cached(f"match:{id}", 3600, lambda: henrik.get_match(region, id), board)

@app.get("/api/matches")
async def matches(region: str, name: str, tag: str, puuid: str, start: int = 0, mode: str = "all"):
    """One page of 10 games (all queues by default), newest first. `raw` < 10 means the history has ended."""
    raw = {}
    def post(d):
        raw["n"] = len(d or [])
        return {"matches": [x for x in (parse(m, puuid) for m in d or []) if x], "raw": raw["n"]}
    return await cached(f"mt:{puuid}:{mode}:{start}", 600, lambda: henrik.get_matches(region, name, tag, 10, start, mode), post)

@app.get("/")
async def index():
    return FileResponse(Path(__file__).parent / "static" / "index.html")
