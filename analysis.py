"""Heuristic lobby analysis for the Live tab. Pure functions, no network.

Every weight below is an educated guess, NOT fitted to data. Matchmaking tries to make
teams even, so expect probabilities mostly between 40% and 60%. Tune the constants at the
top of the file as you compare predictions with real results."""

PERF_ACS, PERF_KD, PERF_WR = 600, 300, 4   # rating points per +100% ACS / +100% K/D / +1 win-rate point
PERF_CAP = 200                              # max rating points form can add or remove
SHRINK = 5                                  # games needed before form counts half (n / (n + SHRINK))
P_MIN, P_MAX = 0.20, 0.80                   # never claim more certainty than this


def rank_pts(tier, rr=None):
    """Iron 1 (tier 3) = 0, +100 per tier, + RR inside the tier. None for unrated."""
    if tier is None or tier < 3:
        return None
    return (tier - 3) * 100 + min(rr or 0, 99)


def _tier_rr(p):
    s = p.get("stats") or {}
    rk = s.get("rank") or {}
    tier = rk.get("tier") if rk.get("tier") is not None else p.get("tier")
    return tier, rk.get("rr")


def _mean(v):
    v = list(v)
    return sum(v) / len(v) if v else None


def lobby_refs(players):
    vis = [p for p in players if not p.get("hidden")]
    recs = [r for r in ((p.get("stats") or {}).get("recent") for p in vis) if r]
    ranks = [x for x in (rank_pts(*_tier_rr(p)) for p in vis) if x is not None]
    return dict(acs=_mean(r["acs"] for r in recs if r.get("acs")),
                kd=_mean(r["kd"] for r in recs if r.get("kd")),
                rank=_mean(ranks))


def rate(p, ref):
    """Rating = rank points + shrunk recent-form points (relative to the other players in the lobby)."""
    base, known, perf, conf = ref["rank"] or 0, False, 0.0, 0.0
    b = rank_pts(*_tier_rr(p))          # hidden players still have a tier in the lobby data
    if b is not None:
        base, known = b, True
    if not p.get("hidden"):
        r = (p.get("stats") or {}).get("recent")
        if r and ref["acs"] and ref["kd"]:
            n = r.get("games", 0)
            conf = n / (n + SHRINK)
            perf = PERF_ACS * (r["acs"] / ref["acs"] - 1) + PERF_KD * (r["kd"] / ref["kd"] - 1)
            if r.get("wr") is not None:
                perf += PERF_WR * (r["wr"] - 50)
            perf = max(-PERF_CAP, min(PERF_CAP, perf)) * conf
    return dict(rating=base + perf, base=base, perf=perf, conf=conf, known=known)


def win_probability(ally, enemy):
    ref = lobby_refs(ally + enemy)
    ra = [(p, rate(p, ref)) for p in ally]
    re = [(p, rate(p, ref)) for p in enemy]
    ma, me = _mean(r["rating"] for _, r in ra), _mean(r["rating"] for _, r in re)
    diff = ma - me
    prob = min(P_MAX, max(P_MIN, 1 / (1 + 10 ** (-diff / 400))))
    informed = sum(1 for _, r in ra + re if r["conf"] > 0)
    conf = "low" if informed < 6 else "medium" if informed < 9 else "high"
    notes = []
    ba = _mean(r["base"] for _, r in ra if r["known"])
    be = _mean(r["base"] for _, r in re if r["known"])
    if ba is not None and be is not None and abs(ba - be) >= 30:
        notes.append(f"Avg rank: {'you' if ba > be else 'them'} +{abs(ba - be) / 100:.1f} tiers")
    pa, pe = _mean(r["perf"] for _, r in ra), _mean(r["perf"] for _, r in re)
    if abs(pa - pe) >= 25:
        notes.append(f"Recent form favours {'you' if pa > pe else 'them'}")
    hot = [p.get("name") or "?" for p, r in re if r["perf"] >= 120 and r["conf"] > 0.5]
    if hot:
        notes.append("Enemy playing above their rank: " + ", ".join(hot))
    hid = sum(1 for p in ally + enemy if p.get("hidden"))
    if hid:
        notes.append(f"{hid} hidden player(s) counted as average")
    loading = sum(1 for p in ally + enemy if not p.get("hidden") and (not p.get("stats") or p["stats"].get("state") == "loading"))
    if loading:
        notes.append(f"{loading} player(s) still loading")
    return dict(p=round(prob, 3), ally=round(ma), enemy=round(me), conf=conf, notes=notes)


def dodge_check(ally, roles):
    """Judges only your own side: the enemy team is not visible during agent select."""
    ref = lobby_refs(ally)
    rs = [(p, rate(p, ref)) for p in ally]
    mates = [(p, r) for p, r in rs if not p.get("me")]
    risk, why, tips = 0, [], []

    bases = [r["base"] for _, r in rs if r["known"]]
    if len(bases) >= 3 and max(bases) - min(bases) > 400:
        risk += 15
        why.append(f"Wide rank spread: {(max(bases) - min(bases)) / 100:.0f} tiers between highest and lowest")

    slump = [p for p, _ in mates if (((p.get("stats") or {}).get("recent") or {}).get("wr") is not None
             and p["stats"]["recent"]["wr"] <= 30 and p["stats"]["recent"]["games"] >= 8)]
    if slump:
        risk += min(20, 10 * len(slump))
        why.append("Losing streak form (30% win rate or less): " + ", ".join(p.get("name") or "?" for p in slump))

    weak = [p for p, r in mates if r["perf"] <= -120 and r["conf"] > 0.5]
    if weak:
        risk += min(20, 10 * len(weak))
        why.append("Playing well below the lobby average: " + ", ".join(p.get("name") or "?" for p in weak))

    wrs = [p["stats"]["recent"]["wr"] for p, _ in mates if ((p.get("stats") or {}).get("recent") or {}).get("wr") is not None]
    if len(wrs) >= 3 and _mean(wrs) < 42:
        risk += 10
        why.append(f"Teammates average a {_mean(wrs):.0f}% win rate recently")

    hid = sum(1 for p in ally if p.get("hidden"))
    if hid >= 2:
        risk += 10
        why.append(f"{hid} teammates are hidden, so they can't be assessed")

    locked = [p for p in ally if p.get("sel") == "locked"]
    rl = [roles.get(p.get("agent_id")) for p in locked]
    duel = rl.count("Duelist")
    if duel >= 3:
        risk += 15
        why.append(f"{duel} Duelists locked in")
    if len(locked) >= 4 and "Controller" not in rl:
        if len(locked) == 5:
            risk += 15
            why.append("No Controller on the team")
        else:
            tips.append("Nobody has locked a Controller yet; the last pick could fix that")

    level = "stay" if risk < 35 else "caution" if risk < 60 else "dodge"
    verdict = {"stay": "Stay in", "caution": "Caution", "dodge": "Consider dodging"}[level]
    return dict(risk=min(risk, 100), level=level, verdict=verdict,
                reasons=why or ["No red flags in the data we can see"], tips=tips, locked=len(locked))


def _tier_name(t):
    n = ["Iron", "Bronze", "Silver", "Gold", "Platinum", "Diamond", "Ascendant", "Immortal", "Radiant"]
    if t is None or t < 3:
        return "Unranked"
    return "Radiant" if t >= 27 else f"{n[(t - 3) // 3]} {(t - 3) % 3 + 1}"


def _team(ps, roles, in_match):
    vis = [p for p in ps if not p.get("hidden")]
    recs = [r for r in ((p.get("stats") or {}).get("recent") for p in vis) if r and r.get("games")]
    ranks = [x for x in (rank_pts(*_tier_rr(p)) for p in vis) if x is not None]
    comp = {}
    for p in ps:
        if p.get("agent_id") and (in_match or p.get("sel") == "locked"):
            role = roles.get(p["agent_id"])
            if role:
                comp[role] = comp.get(role, 0) + 1
    w = lambda k: _mean(r[k] for r in recs if r.get(k) is not None)
    return dict(tier=(_mean(ranks) / 100 + 3) if ranks else None, acs=w("acs"), kd=w("kd"), hs=w("hs"), kast=w("kast"),
                wr=w("wr"), known=len(recs), size=len(ps), comp=comp)


def _tags(p, ref, r):
    """Short, factual flags about one player. Each one states the number it is based on."""
    s = p.get("stats") or {}
    rec = s.get("recent") or {}
    out = []
    g = rec.get("games", 0)
    if g >= 5:
        form = [f[0] for f in (rec.get("form") or [])[:5] if f and f[0] is not None]
        if len(form) >= 5:
            w = sum(1 for x in form if x)
            if w >= 4:
                out.append(f"Won {w} of last 5")
            elif w <= 1:
                out.append(f"Lost {5 - w} of last 5")
        ag = (rec.get("agents") or [None])[0]
        if ag and g >= 6 and ag["n"] / g >= 0.7:
            out.append(f"Mostly {ag['name']} ({ag['n']} of {g})")
        if rec.get("hs") is not None and rec["hs"] >= 30:
            out.append(f"{rec['hs']:.0f}% headshots")
        if r["conf"] > 0.5 and r["perf"] >= 100:
            out.append("Playing above their rank")
        elif r["conf"] > 0.5 and r["perf"] <= -100:
            out.append("Playing below their rank")
        lvl = p.get("level")
        if lvl is not None and lvl <= 60 and ref["acs"] and rec.get("acs") and rec["acs"] >= 1.2 * ref["acs"] and rec.get("kd", 0) >= 1.2:
            out.append(f"Level {lvl} with strong numbers")
    pk, cur = (s.get("peak") or {}).get("tier"), _tier_rr(p)[0]
    if pk and cur and cur >= 3 and pk - cur >= 4:
        out.append(f"Peaked {_tier_name(pk)}, now {_tier_name(cur)}")
    return out


def lobby_read(ally, enemy, roles, in_match):
    ref = lobby_refs(ally + enemy)
    rated = [(p, rate(p, ref)) for p in ally + enemy]
    watch = []
    for p, r in rated:
        if p.get("hidden") or p.get("me"):
            continue
        t = _tags(p, ref, r)
        if t:
            watch.append(dict(puuid=p.get("puuid"), name=p.get("name") or "?", ally=bool(p.get("ally")), tags=t, rating=round(r["rating"])))
    watch.sort(key=lambda w: (-len(w["tags"]), -w["rating"]))
    threats = []
    for p, r in sorted((x for x in rated if not x[0].get("ally") and not x[0].get("hidden")), key=lambda x: -x[1]["rating"])[:3]:
        rec = (p.get("stats") or {}).get("recent") or {}
        threats.append(dict(puuid=p.get("puuid"), name=p.get("name") or "?", rating=round(r["rating"]),
                            acs=rec.get("acs"), kd=rec.get("kd"), games=rec.get("games", 0)))
    return dict(ally=_team(ally, roles, in_match), enemy=_team(enemy, roles, in_match), watch=watch[:8], threats=threats)


def analyze(snap, roles):
    ps = snap.get("players") or []
    ally = [p for p in ps if p.get("ally")]
    enemy = [p for p in ps if not p.get("ally")]
    out = {}
    if snap.get("stage") == "Agent select" and ally:
        out["dodge"] = dodge_check(ally, roles)
    if ally and enemy:
        out["win"] = win_probability(ally, enemy)
    if ally:
        out["lobby"] = lobby_read(ally, enemy, roles, snap.get("stage") == "In match")
    return out
