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


def analyze(snap, roles):
    ps = snap.get("players") or []
    ally = [p for p in ps if p.get("ally")]
    enemy = [p for p in ps if not p.get("ally")]
    out = {}
    if snap.get("stage") == "Agent select" and ally:
        out["dodge"] = dodge_check(ally, roles)
    if ally and enemy:
        out["win"] = win_probability(ally, enemy)
    return out
