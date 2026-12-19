"""Remote live sync.

A tiny helper on the player's PC pushes lobby snapshots here; any browser reads them with an 8-character
code. Nothing touches the disk: sessions live in memory and disappear a few hours after the helper stops.

The code is derived from a random secret that only the helper knows, so it survives server restarts
(the helper simply re-creates its session) and nobody can push to a code without that secret.

Agent picking (optional, off by default in the helper): the helper also sends the hash of a separate control
key. Only a device that has that key (from the helper's pairing QR) can queue a hover/lock; the view code alone
is never enough. The helper long-polls for queued commands, runs them on the PC and reports back."""
import asyncio, hashlib, hmac, re, secrets, time

import analysis, henrik

PARSE = None                                    # app.py sets this to its match parser
SKIP_QUEUES = {"deathmatch", "hurm"}            # no rounds, so K/D, ACS, win% would be meaningless
ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # 32 symbols, no I/O/0/1 so codes are easy to type
REGIONS = {"na", "eu", "ap", "kr", "latam", "br"}
UUID = re.compile(r"^[0-9a-fA-F-]{36}$")
HEX64 = re.compile(r"^[0-9a-f]{64}$")
ONLINE_FOR, KEEP_FOR, MAX_SESSIONS = 75, 6 * 3600, 5000   # 75 s: three missed 25 s heartbeats before "offline"
CMD_TTL = 8                                     # a pick the helper hasn't collected within 8 s is dropped

SESSIONS, _stats, _tasks, _miss = {}, {}, set(), {}
_by_match = {}     # match id -> codes of the helpers that are live in it
_refreshing = set()   # stats keys being re-fetched quietly (the old numbers stay on screen meanwhile)
_sver = [0]        # bumps whenever some player's stats finish loading
_purged = 0.0


def code_of(secret):
    n = int.from_bytes(hashlib.sha256(b"code:" + secret.encode()).digest()[:5], "big")
    return "".join(ALPHABET[(n >> (5 * i)) & 31] for i in range(8))


def norm(code):
    return "".join(ch for ch in str(code).upper() if ch in ALPHABET)


def _bind(secret):
    return hashlib.sha256(b"bind:" + secret.encode()).hexdigest()


def pick_hash(key):                             # must match agent.py
    return hashlib.sha256(b"pick:" + key.encode()).hexdigest()


# ---------------------------------------------------------------- input from the helper is untrusted
def _s(v, n=64):
    return v[:n] if isinstance(v, str) else None

def _i(v):
    return v if isinstance(v, int) and not isinstance(v, bool) and -1 < v < 10**6 else None

def _scope(queue):
    """Ranked lobbies show ranked form; every other queue shows form from all of a player's games."""
    return "competitive" if (queue or "").lower() == "competitive" else "all"

def _side(v):
    return v if v in ("attack", "defend") else None

def _rank(v):
    """Rank the new helper reads straight from Riot. None for old helpers, so they keep the HenrikDev path."""
    if not isinstance(v, dict):
        return None
    t = _i(v.get("tier"))
    if t is None or t < 3 or t > 27:             # 0 = no rating read for this act (not played yet), not "Unranked":
        return None                              # HenrikDev knows the rank they last held, so it takes over
    pk, ps = _i(v.get("peak")), v.get("peak_season")
    return dict(tier=t, rr=_i(v.get("rr")), place=_i(v.get("place")) or None,
                peak=pk if pk and 3 <= pk <= 27 else None,
                peak_season=ps.lower() if isinstance(ps, str) and UUID.match(ps) else None)

def _key(p, scope):
    """Stats cache key. Players with a helper rank only need match history, so they get their own entry:
    a viewer on an old helper in the same match still gets the full HenrikDev lookup."""
    return f'{p["puuid"]}:{scope}' + (":r" if p.get("rank") else "")

def _alt(p, scope):
    """The other cache key of the same player (with / without the helper's rank)."""
    return f'{p["puuid"]}:{scope}' + ("" if p.get("rank") else ":r")

def _fresh(st, mid):
    """Nothing to fetch: a fetch is running, it was done in this very match (a match can't change it), or it is recent."""
    if not st:
        return False
    if st["state"] == "loading" or (st["state"] == "ready" and mid and st.get("m") == mid):
        return True
    return time.time() - st["t"] < 600

def clean(snap):
    st = snap.get("status")
    if st not in ("no_client", "waiting", "live"):
        st = "no_client"
    if st != "live":
        out = {"status": st}
        mm = snap.get("mm")                      # in queue / match found (new helpers, from your own presence)
        if st == "waiting" and isinstance(mm, dict) and mm.get("state") in ("queue", "found"):
            t0 = mm.get("t0")
            out["mm"] = dict(state=mm["state"], queue=_s(mm.get("queue"), 32),
                             t0=float(t0) if isinstance(t0, (int, float)) and not isinstance(t0, bool) else None)
        return out
    ps = []
    for p in (snap.get("players") or [])[:12]:
        if not isinstance(p, dict) or not UUID.match(str(p.get("puuid") or "")):
            continue
        ps.append(dict(puuid=p["puuid"], hidden=bool(p.get("hidden")), name=_s(p.get("name")), tag=_s(p.get("tag"), 16),
                       ally=bool(p.get("ally")), me=bool(p.get("me")), agent_id=(_s(p.get("agent_id")) or "").lower(),
                       sel=_s(p.get("sel"), 16), card=_s(p.get("card")), level=_i(p.get("level")), tier=_i(p.get("tier")),
                       rank=None if p.get("hidden") else _rank(p.get("rank"))))
    sc = snap.get("score")
    score = None
    if isinstance(sc, dict) and _i(sc.get("ally")) is not None and _i(sc.get("enemy")) is not None:
        score = dict(ally=sc["ally"], enemy=sc["enemy"], kind=_s(sc.get("kind"), 32))
    ph = snap.get("phase_s")
    region = snap.get("region")
    rd = snap.get("rounds")
    rd = rd if isinstance(rd, str) and len(rd) <= 60 and re.fullmatch(r"[WL?]*", rd) else ""
    half = snap.get("half")
    half = "OT" if half == "OT" else _i(half) if _i(half) in (1, 2) else None
    swap = _i(snap.get("swap"))
    return dict(status="live", stage=_s(snap.get("stage"), 32), match_id=_s(snap.get("match_id")),
                map_id=_s(snap.get("map_id"), 128), queue=_s(snap.get("queue"), 32),
                region=region if region in REGIONS else None, players=ps, score=score,
                side=_side(snap.get("side")), start_side=_side(snap.get("start_side")), round=_i(snap.get("round")),
                half=half, swap=swap if swap and swap <= 30 else None, rounds=rd,
                phase_s=ph if isinstance(ph, (int, float)) and 0 < ph < 600 else None)


# ---------------------------------------------------------------- sessions
class Session:
    def __init__(s, sh):
        s.sh, s.seen, s.v = sh, time.time(), 1
        s.status, s.raw, s.live, s.phase_end, s.at = "no_client", None, None, None, None
        s.pick, s.owned, s.cmd, s.acks = None, None, None, {}     # agent picking (None = turned off in the helper)
        s.ended, s.left_live, s.mm_since = None, None, None       # last finished match, when the lobby ended, queue start
        s.ua, s.watch, s.born = "", {}, time.time()               # helper version, viewers (ip -> last poll), for admin


def _end(s, now):
    """The helper left a live lobby. If it was a real match (not agent select), keep a small summary of it."""
    s.left_live = now
    c = s.live
    if not c or c.get("stage") != "In match":
        return
    me = next((p for p in c["players"] if p["me"]), None)
    s.ended = dict(match_id=c["match_id"], map_id=c["map_id"], queue=c["queue"], score=c["score"], rounds=c["rounds"],
                   region=c["region"], name=me and me["name"], tag=me and me["tag"], at=now)


def _stale(s):
    """The old lobby is no longer shown once a match has ended, or a minute after leaving any lobby
    (the minute covers the short gap between agent select and the match loading)."""
    return s.status != "live" and s.live is not None and (
        s.ended is not None or (s.left_live is not None and time.time() - s.left_live > 60))


def _set_pick(s, pick):
    """Every push carries the picking state, so turning it off in the helper takes effect on the next push."""
    if isinstance(pick, dict) and isinstance(pick.get("hash"), str) and HEX64.match(pick["hash"]):
        s.pick = pick["hash"]
        ow = pick.get("owned")
        ow = [a.lower() for a in ow[:80] if isinstance(a, str) and UUID.match(a)] if isinstance(ow, list) else []
        s.owned = ow or None                     # None = unknown, so the page shows every agent
    else:
        s.pick = s.owned = s.cmd = None


def accept(secret, snap, pick=None, ua=""):
    """Called for every push from a helper. snap=None is a heartbeat. Returns (code, need_full_snapshot)."""
    global _purged
    now = time.time()
    if now - _purged > 300:
        _purged = now
        for k in [k for k, s in SESSIONS.items() if now - s.seen > KEEP_FOR]:
            del SESSIONS[k]
        for m in list(_by_match):
            _by_match[m] &= SESSIONS.keys()
            if not _by_match[m]:
                del _by_match[m]
    code, sh = code_of(secret), _bind(secret)
    s = SESSIONS.get(code)
    if s and s.sh != sh:
        raise PermissionError
    if not s:
        if len(SESSIONS) >= MAX_SESSIONS:
            raise OverflowError
        s = SESSIONS[code] = Session(sh)
    s.seen = now
    if ua:
        s.ua = ua[:40]
    _set_pick(s, pick)
    if snap is not None:
        at = snap.get("at")
        if isinstance(at, (int, float)) and not isinstance(at, bool):
            s.at = float(at)                     # helper's clock; only ever compared with itself
        c = clean(snap)
        ph = c.pop("phase_s", None)
        s.phase_end = now + ph if ph else None
        mm = c.get("mm")
        if mm and mm["t0"] is not None and s.at is not None:
            s.mm_since = now - min(max(s.at - mm["t0"], 0), 7200)    # helper clock -> server clock, no skew
        elif mm:
            s.mm_since = s.mm_since or now
        else:
            s.mm_since = None
        if c != s.raw:
            was_live = s.status == "live"
            s.raw, s.v, s.status = c, s.v + 1, c["status"]
            if c["status"] == "live":
                if s.ended and c.get("match_id") != s.ended["match_id"]:
                    s.ended = None               # a new lobby started: the old match summary goes away
                s.live, s.left_live = c, None
                mid = c.get("match_id")
                if mid:                          # helpers in the same match can lend each other the round score
                    _by_match.setdefault(mid, set()).add(code)
                    for o in _by_match[mid]:
                        if o != code and o in SESSIONS:
                            SESSIONS[o].v += 1   # so their viewers pick up the new score
                _kick(s)
            elif was_live:
                _end(s, now)
    return code, snap is None and s.raw is None


def helper(secret):
    """The helper's own session, for the command channel. Never creates one: a push does that."""
    s = SESSIONS.get(code_of(secret))
    if not s:
        raise LookupError
    if not hmac.compare_digest(s.sh, _bind(secret)):
        raise PermissionError
    s.seen = time.time()
    return s


def online(s):
    return time.time() - s.seen < ONLINE_FOR

def ver(s):
    """Changes whenever anything a viewer would see changes (including the helper going offline/online)."""
    return s.v + _sver[0] + (0 if online(s) else 10**9) + (5 * 10**8 if _stale(s) else 0)

def _limit(ip):
    """Count one wrong guess (code or control key) for this IP. True once it passes 15 a minute."""
    t = time.time()
    hits = [x for x in _miss.get(ip, []) if t - x < 60] + [t]
    if len(_miss) > 5000:
        _miss.clear()
    _miss[ip] = hits
    return len(hits) > 15

def find(code, ip):
    s = SESSIONS.get(norm(code))
    if s:
        return s
    raise LookupError("limited" if _limit(ip) else "missing")   # at most 15 wrong guesses a minute per IP

def bad_key(ip):
    return _limit(ip)


def _player(p, scope, shorts):
    """One player for viewers: cached stats, with the helper's rank and peak filled in the moment they arrive."""
    q = dict(p)
    rk = q.pop("rank", None)
    st = _stats.get(_key(p, scope))
    if not st or st["state"] == "loading":      # same player cached under the other key: show that, not a blank row
        alt = _stats.get(_alt(p, scope))
        if alt and alt["state"] == "ready":
            st = alt
    if rk:
        st = dict(st or {"state": "loading", "t": 0})
        st["rank"] = dict(tier=rk["tier"], rr=rk["rr"], place=rk["place"])
        if rk["peak"]:
            st["peak"] = dict(tier=rk["peak"], season=(shorts or {}).get(rk["peak_season"]))
        q["tier"] = rk["tier"]
    q["stats"] = st
    return q


_FLIP = str.maketrans("WLwl", "LWlw")


def _borrow(s, c):
    """This helper sent no round score (its Riot client does not expose one). Another helper in the same match
    may have it: the score is the same for everyone in the match, only "ally" and "enemy" swap between teams."""
    mid = c.get("match_id")
    me = next((p["puuid"] for p in c["players"] if p.get("me")), None)
    if not mid or not me:
        return None
    for code in _by_match.get(mid, ()):
        o = SESSIONS.get(code)
        if o is None or o is s or not online(o) or _stale(o) or not o.live or o.live.get("match_id") != mid or not o.live.get("score"):
            continue
        mine = next((p for p in o.live["players"] if p["puuid"] == me), None)
        if not mine:
            continue
        sc, same = o.live["score"], bool(mine.get("ally"))
        flip = (lambda x: x) if same else (lambda x: {"attack": "defend", "defend": "attack"}.get(x))
        return dict(score=dict(ally=sc["ally"] if same else sc["enemy"], enemy=sc["enemy"] if same else sc["ally"], kind=sc.get("kind")),
                    rounds=(o.live.get("rounds") or "") if same else (o.live.get("rounds") or "").translate(_FLIP),
                    round=o.live.get("round"), half=o.live.get("half"), swap=o.live.get("swap"),
                    side=flip(o.live.get("side")), start_side=flip(o.live.get("start_side")))
    return None


def snapshot(s, roles, shorts=None):
    on, now = online(s), time.time()
    out = dict(v=ver(s), at=s.at, now=now, online=on, status=s.status if on else "agent_offline", stage=None, match_id=None,
               map_id=None, queue=None, score=None, phase_end=None, players=[], analysis=None,
               side=None, start_side=None, round=None, half=None, swap=None, rounds="", mm=None, ended=None)
    mm = (s.raw or {}).get("mm")
    if on and s.status == "waiting" and mm:
        out["mm"] = dict(state=mm["state"], queue=mm["queue"], since=s.mm_since)
    if s.ended and s.status != "live" and now - s.ended["at"] < 3 * 3600:
        out["ended"] = dict(s.ended)
    c = None if _stale(s) else s.live            # a finished lobby is not shown as if it were current
    if c:
        out.update(stage=c["stage"], match_id=c["match_id"], map_id=c["map_id"], queue=c["queue"], score=c["score"],
                   side=c["side"], start_side=c["start_side"], round=c["round"], half=c["half"], swap=c["swap"],
                   rounds=c["rounds"], phase_end=s.phase_end, players=[_player(p, _scope(c["queue"]), shorts) for p in c["players"]])
        if c["score"] is None and c["stage"] == "In match":
            b = _borrow(s, c)
            if b:
                out.update(score=b["score"], score_shared=True)
                for k in ("rounds", "round", "half", "swap", "side", "start_side"):
                    if not out.get(k) and b.get(k):
                        out[k] = b[k]
    try:
        out["analysis"] = analysis.analyze(out, roles) if out["players"] else None
    except Exception as e:
        print("[analysis]", repr(e))
    return out


# ---------------------------------------------------------------- agent picking
def can_pick(s, key):
    return bool(s.pick) and isinstance(key, str) and 16 <= len(key) <= 128 and hmac.compare_digest(s.pick, pick_hash(key))


def check(s, agent):
    """Why a pick can't be sent right now, or None if it can."""
    if not online(s):
        return "Your helper is offline"
    c = s.live
    if s.status != "live" or not c or c.get("stage") != "Agent select":
        return "You are not in agent select"
    me = next((p for p in c["players"] if p["me"]), None)
    if not me:
        return "Could not find you in this lobby"
    if me.get("sel") == "locked":
        return "You already locked in"
    # Ownership is not checked here: Riot's owned-agents list can be incomplete, and the game itself refuses an
    # agent you don't own (the phone then shows the game's own message).
    if any(p["ally"] and not p["me"] and p["agent_id"] == agent and p.get("sel") == "locked" for p in c["players"]):
        return "A teammate already locked that agent"
    return None


def watched(s, ip):
    """A viewer polled this session (for the admin page's viewer count). Only a short hash of the IP is kept."""
    now = time.time()
    s.watch[hashlib.sha256(ip.encode()).hexdigest()[:10]] = now
    if len(s.watch) > 50:
        s.watch = {k: t for k, t in s.watch.items() if now - t < 120}


def admin_list():
    """Every session this server copy holds, newest activity first. For the owner's /admin page only."""
    now, out = time.time(), []
    for code, s in SESSIONS.items():
        c = None if _stale(s) else s.live
        me = next((p for p in (c or {}).get("players", []) if p["me"]), None) if c else None
        mm = (s.raw or {}).get("mm")
        out.append(dict(code=code, online=online(s), status=s.status, stage=c and c["stage"], queue=c and c["queue"],
                        map_id=c and c["map_id"], score=c and c["score"], players=len(c["players"]) if c else 0,
                        me=me and me["name"] and f'{me["name"]}#{me["tag"]}', lvl=me and me.get("level"), mm=mm and mm["state"], mm_queue=mm and mm["queue"],
                        seen=round(now - s.seen), age=round(now - s.born), ua=s.ua, picking=bool(s.pick),
                        viewers=sum(1 for t in s.watch.values() if now - t < 60),
                        ended=s.ended and dict(score=s.ended["score"], map_id=s.ended["map_id"], ago=round(now - s.ended["at"]))))
    out.sort(key=lambda r: (not r["online"], r["seen"]))
    return out


def queue(s, action, agent):
    """Only the newest pick matters: a new tap replaces one the helper hasn't collected yet."""
    cid = secrets.token_hex(6)
    s.cmd = dict(id=cid, action=action, agent=agent, match_id=s.live["match_id"], t=time.time())
    return cid


def take(s):
    c = s.cmd
    if c and time.time() - c["t"] > CMD_TTL:
        s.cmd = c = None
    if c:
        s.cmd = None
        return {k: c[k] for k in ("id", "action", "agent", "match_id")}
    return None


def ack(s, cid, ok, err):
    if not isinstance(cid, str) or len(cid) > 32:
        return
    s.acks[cid] = dict(ok=bool(ok), err=_s(err, 140), t=time.time())
    if len(s.acks) > 20:
        for k in sorted(s.acks, key=lambda k: s.acks[k]["t"])[:-20]:
            s.acks.pop(k, None)


# ---------------------------------------------------------------- HenrikDev enrichment (shared between sessions)
def _kick(s):
    c = s.live
    if not c or c.get("region") is None:
        return
    scope, mid = _scope(c["queue"]), c.get("match_id")
    for p in c["players"]:
        if p["hidden"] or not p["name"] or not p["tag"]:
            continue
        key = _key(p, scope)
        st = _stats.get(key)
        if _fresh(st, mid) or key in _refreshing:
            continue
        sup = _stats.get(_alt(p, scope)) if p.get("rank") else None
        if sup and sup["state"] in ("loading", "ready") and _fresh(sup, mid):
            continue                                     # the full lookup (rank + history) is already cached or on its way
        if st and st["state"] == "ready":
            _refreshing.add(key)                         # old numbers stay on screen until the new ones arrive
        else:
            _stats[key] = {"state": "loading", "t": time.time()}
        t = asyncio.create_task(_enrich(p, c["region"], scope, key, mid))
        _tasks.add(t)
        t.add_done_callback(_tasks.discard)


def _why(j):
    """HenrikDev's own error text, so a 400 says what was wrong with the request."""
    try:
        errs = j.get("errors") or []
        if errs and isinstance(errs[0], dict):
            return errs[0].get("message") or errs[0].get("details") or ""
        return j.get("message") or j.get("error") or ""
    except AttributeError:
        return ""


async def _enrich(p, region, scope, key, mid=None):
    henrik.background.set(True)   # people searching in the Lookup tab go first
    prev = _stats.get(key) if key in _refreshing else None
    out = {"state": "ready", "t": time.time(), "m": mid}
    try:
        # Same mode value the Lookup tab sends ("all", never None), so the request is identical in shape.
        mode = "competitive" if scope == "competitive" else "all"
        if p.get("rank"):                        # new helper already sent rank + peak: only match history needed
            ms, mj = 200, {}
            xs, xj = await henrik.get_matches(region, p["name"], p["tag"], 10, 0, mode)
        else:
            (ms, mj), (xs, xj) = await asyncio.gather(henrik.get_rank_record(region, p["puuid"]),
                                                      henrik.get_matches(region, p["name"], p["tag"], 10, 0, mode))
        if ms == 200 and not p.get("rank"):
            d = mj.get("data") or {}
            cur, pk = d.get("current") or {}, d.get("peak") or {}
            lp = cur.get("leaderboard_placement")
            out["rank"] = dict(tier=(cur.get("tier") or {}).get("id"), rr=cur.get("rr"), place=lp.get("rank") if isinstance(lp, dict) else lp)
            out["peak"] = dict(tier=(pk.get("tier") or {}).get("id"), season=(pk.get("season") or {}).get("short"))
        if not p.get("rank") and (out.get("rank") or {}).get("tier") is None:
            vs, vj = await henrik._get(f"/v2/by-puuid/mmr/{region}/{p['puuid']}")
            if vs == 200:
                d = vj.get("data") or {}
                cd, hr = d.get("current_data") or {}, d.get("highest_rank") or {}
                out["rank"] = dict(tier=cd.get("currenttier"), rr=cd.get("ranking_in_tier"), place=None)
                out["peak"] = dict(tier=hr.get("tier"), season=hr.get("season"))
        rows = []
        if xs == 200:
            for m in xj.get("data") or []:
                try:
                    r = PARSE(m, p["puuid"])
                    if r and r["mode"] not in SKIP_QUEUES:
                        rows.append(r)
                except (KeyError, TypeError):
                    pass
        if rows:
            n = sum(r["rounds"] for r in rows)
            shots = sum(r["hs"] + r["bs"] + r["ls"] for r in rows)
            wl = [r["win"] for r in rows if r["win"] is not None]
            ag = {}
            for r in rows:
                a = ag.setdefault(r["aid"], dict(aid=r["aid"], name=r["agent"], n=0))
                a["n"] += 1
            out["recent"] = dict(games=len(rows), kd=sum(r["k"] for r in rows) / max(1, sum(r["d"] for r in rows)),
                acs=sum(r["score"] for r in rows) / n, adr=sum(r["dmg"] for r in rows) / n,
                hs=100 * sum(r["hs"] for r in rows) / shots if shots else 0, kast=100 * sum(r["kast"] for r in rows) / n,
                wr=100 * sum(wl) / len(wl) if wl else None, form=[[r["win"], r["mode"]] for r in rows],
                agents=sorted(ag.values(), key=lambda a: -a["n"])[:3])
        if xs != 200:                                   # recent games failed: keep the rank and peak we did get
            out["state"] = "error"
            if xs in (400, 404):                        # our request is wrong / name unknown: retrying won't help soon
                why = _why(xj) if isinstance(xj, dict) else ""
                print(f"[enrich] matches {xs} for {p['name']}#{p['tag']} region={region} mode={mode}: {why or xj}")
                out["msg"] = "stats not found" if xs == 404 else "stats unavailable"
            else:
                out["msg"], out["t"] = f"HenrikDev {xs or ms}", time.time() - 540     # retry in ~60s
    except Exception as e:
        print("[enrich]", repr(e))
        out = {"state": "error", "t": time.time() - 540, "msg": "failed"}
    _refreshing.discard(key)
    if out["state"] != "ready" and prev and prev.get("state") == "ready":
        out = dict(prev, t=time.time() - 540)            # quiet refresh failed: keep what is shown, retry in ~60s
    _stats[key] = out
    _sver[0] += 1
    if len(_stats) > 3000:                       # keep memory flat on a long-running server
        for k in sorted(_stats, key=lambda k: _stats[k]["t"])[:1000]:
            _stats.pop(k, None)
