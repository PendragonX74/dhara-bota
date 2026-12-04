"""Dhara Bota helper (Windows).

Reads YOUR OWN Valorant lobby from the Riot client running on this PC and sends it to the website, so you
can watch it from any device by typing the code this helper shows. It never sees your password, and the
Riot tokens it uses never leave this PC: only the lobby (names, agents, ranks, map, score) is sent.

Optional, off by default: agent picking. When you turn it on, a phone you pair with the QR code can hover and
lock your agent during agent select. The phone only sends "pick Jett"; this helper does the actual request on
this PC with your local Riot session. The view code alone can never pick: pairing uses a separate key.

Built to stay out of the way of the game:
  * runs at below-normal CPU priority
  * Riot client closed: one file check every 10 s. In the client but not in a game: 2 tiny requests every 5 s
  * only sends when something changed, plus a ~100 byte heartbeat every 25 s
  * logins, region and version are cached, the big log file is read once
"""
import base64, ctypes, hashlib, json, os, queue, re, secrets, socket, subprocess, sys, threading, time, webbrowser
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import requests, urllib3
import pystray
import tkinter as tk
import tkinter.font as tkfont
from tkinter import messagebox
from PIL import Image, ImageDraw, ImageTk

try:
    import qrcode                                  # pip install qrcode  (only for the pairing QR)
except ImportError:
    qrcode = None

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

SERVER = os.environ.get("DHARA_SERVER", "https://dhara-bota.vercel.app/").rstrip("/")   # <- your website
APP = "Dhara Bota"
LOCAL = os.environ.get("LOCALAPPDATA", "")
CONF = os.path.join(os.environ.get("APPDATA", "."), "DharaBota", "agent.json")
ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"      # must match livesync.py
GLZ_RE = re.compile(rb"https://glz-([a-z0-9]+)-1\.([a-z0-9]+)\.a\.pvp\.net")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
HEARTBEAT = 25

# Which side your team starts on. The client only says "Blue" or "Red". Checked in real matches: Red attacks first.
# If the site ever shows the wrong side again, flip this one value and rebuild.
BLUE_ATTACKS_FIRST = False
HALF = {"competitive": 12, "unrated": 12, "premier": 12, "newmap": 12, "swiftplay": 4}   # rounds per half, by queue
SIDES = set(HALF) | {"spikerush"}     # queues with attack/defend; spikerush only gets its start side (swap rule unknown)

# Agent picking. The store lists bought/unlocked agents under this item type; the 5 starter agents are not listed.
AGENT_ITEM = "01bb38e1-da47-4e6a-9b3d-945fe4655707"
BASE_AGENTS = {"9f0d8ba9-4140-b941-57d3-a7ad57c6b417",   # Brimstone
               "add6443a-41bd-e414-f6ad-e58d267f4e95",   # Jett
               "eb93336a-449b-9c1b-0a54-a891f7921d69",   # Phoenix
               "569fdd95-4d10-43ab-ca70-79becc718b46",   # Sage
               "320b2a48-4d9b-a075-30f1-1f93a9b638fa"}   # Sova
PICK = {"on": False, "ctrl": "", "dirty": False}         # loaded from the config file in main()
KICK = threading.Event()                                 # wakes the sync loop early (after a pick, or a setting change)


def code_of(secret):                               # must match livesync.code_of
    n = int.from_bytes(hashlib.sha256(b"code:" + secret.encode()).digest()[:5], "big")
    return "".join(ALPHABET[(n >> (5 * i)) & 31] for i in range(8))

def pick_hash(key):                                # must match livesync.pick_hash
    return hashlib.sha256(b"pick:" + key.encode()).hexdigest()

def pick_link(code):
    """Everything after # stays in the phone's browser: the control key is never sent in a URL to any server."""
    return f"{SERVER}/pick#c={code}&k={PICK['ctrl']}"

fmt = lambda c: c[:4] + "-" + c[4:]


def side_info(queue, start, score):
    """Side you are on right now, from your start side and the round score.
    Same info the game shows you. Unknown (None) in overtime and in queues without halves."""
    q = (queue or "").lower()
    n = HALF.get(q)
    out = dict(side=None, start_side=None, round=None, half=None, swap=n)
    if not start or q not in SIDES:
        return out
    out["start_side"] = start
    if not n:                                       # known start side, but no rule for when it flips
        return out
    if not score:                                   # agent select, or no score yet
        out["side"] = start
        return out
    played = score["ally"] + score["enemy"]
    out["round"] = played + 1
    if played < n:
        out.update(side=start, half=1)
    elif played < 2 * n:
        out.update(side="defend" if start == "attack" else "attack", half=2)
    else:
        out["half"] = "OT"
    return out


# ---------------------------------------------------------------- small Windows helpers
def msgbox(text, title=APP):
    ctypes.windll.user32.MessageBoxW(0, text, title, 0x40 | 0x40000)     # info icon, always on top

def copy(text):
    subprocess.run("clip", input=text.encode("ascii", "ignore"), creationflags=0x08000000, check=False)

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"

def startup_on():
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, APP)
            return True
    except OSError:
        return False

def set_startup(on):
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if on:
            winreg.SetValueEx(k, APP, 0, winreg.REG_SZ, f'"{sys.executable}" --background')
        else:
            try: winreg.DeleteValue(k, APP)
            except FileNotFoundError: pass

def save_conf(conf):
    os.makedirs(os.path.dirname(CONF), exist_ok=True)
    with open(CONF, "w") as f:
        json.dump(conf, f)

def load_conf():
    """{"secret", "ctrl", "pick"} plus whether this is the first run. Older files (secret only) are upgraded."""
    try:
        with open(CONF) as f:
            conf, first = json.load(f), False
        if not isinstance(conf.get("secret"), str):
            raise ValueError
    except (OSError, ValueError, AttributeError):
        conf, first = {"secret": secrets.token_urlsafe(32)}, True
    changed = first
    if not isinstance(conf.get("ctrl"), str) or len(conf["ctrl"]) < 16:
        conf["ctrl"], changed = secrets.token_urlsafe(24), True
    if not isinstance(conf.get("pick"), bool):
        conf["pick"], changed = False, True             # agent picking starts OFF
    if changed:
        save_conf(conf)
    return conf, first

CONFIG = {}

def set_pick(on):
    PICK["on"] = CONFIG["pick"] = bool(on)
    save_conf(CONFIG)
    PICK["dirty"] = True                                # tell the website right away
    KICK.set()

def new_pick_key():
    """A fresh key: every phone paired with the old QR stops working."""
    PICK["ctrl"] = CONFIG["ctrl"] = secrets.token_urlsafe(24)
    save_conf(CONFIG)
    PICK["dirty"] = True
    KICK.set()


# ---------------------------------------------------------------- talking to the local Riot client
def lockfile():
    try:
        with open(os.path.join(LOCAL, "Riot Games", "Riot Client", "Config", "lockfile")) as f:
            _, _, port, pw, _ = f.read().split(":")
        return port, pw
    except (OSError, ValueError):
        return None

def find_region():
    """Region and shard from the Valorant log. Read in 1 MB chunks, stop at the first hit, cached by the caller."""
    try:
        with open(os.path.join(LOCAL, "VALORANT", "Saved", "Logs", "ShooterGame.log"), "rb") as f:
            tail = b""
            while True:
                chunk = f.read(1 << 20)
                if not chunk:
                    return None
                m = GLZ_RE.search(tail + chunk)
                if m:
                    return m.group(1).decode(), m.group(2).decode()
                tail = chunk[-80:]
    except OSError:
        return None


class Riot:
    def __init__(self):
        self.http = requests.Session()
        self.key = self.rs = self.ver = self.ctx = None
        self.ctx_at = 0.0
        self.names = {}
        self.last = "pregame"
        self.hist = {}                                      # round-by-round W/L of the current match
        self.pre_mid = None                                 # match id while you are in agent select (for picking)
        self.own, self.own_at = None, 0.0                   # (puuid, owned agent ids), cached
        self.mmr = {}                                       # puuid -> (fetched at, rank dict or None)
        self.acts, self.acts_at = None, 0.0                 # (current act id, {season id: start time})

    # ------------------------------------------------ ranks straight from Riot (instant, no HenrikDev needed)
    def acts_info(self, c):
        """Current act and every season's start time, from the game's own content list. Cached for an hour."""
        if self.acts and time.time() - self.acts_at < 3600:
            return self.acts
        try:
            r = self.http.get(f"https://shared.{c['shard']}.a.pvp.net/content-service/v3/content", headers=c["h"], timeout=8)
            if r.status_code == 200:
                cur, starts = None, {}
                for s in r.json().get("Seasons") or []:
                    sid = str(s.get("ID") or "").lower()
                    try:
                        starts[sid] = datetime.fromisoformat(str(s.get("StartTime")).replace("Z", "+00:00")).timestamp()
                    except ValueError:
                        pass
                    if str(s.get("Type")).lower() == "act" and s.get("IsActive"):
                        cur = sid
                if cur:
                    self.acts, self.acts_at = (cur, starts), time.time()
                    return self.acts
        except (requests.RequestException, ValueError, AttributeError):
            pass
        self.acts_at = time.time() - 3300                   # failed: try again in about 5 minutes
        return self.acts

    @staticmethod
    def peak(seasons, starts):
        """Highest tier ever won a game at (Riot's own definition of peak) and the act it happened in.
        Acts before Episode 5 used old numbers for Immortal/Radiant (21-24): they are shifted to today's 24-27."""
        best = (0, 0.0, None)
        for sid, si in seasons.items():
            start = starts.get(sid.lower(), 0.0)
            old = 0 < start < 1655769600                    # before Episode 5 Act 1 (June 2022), when Ascendant arrived
            for t, n in (si.get("WinsByTier") or {}).items():
                try:
                    t = int(t)
                except ValueError:
                    continue
                if not n or t < 3:
                    continue
                if old and t >= 21:
                    t += 3
                t = min(t, 27)
                if (t, start) > best[:2]:
                    best = (t, start, sid.lower())
        return best[0] or None, best[2]

    def ranks(self, c, puuids):
        """Rank, RR, leaderboard place and peak for these players. One request each, 5 at a time, cached 15 min."""
        cur = self.acts_info(c)
        if not cur or not puuids:
            return {}
        act, starts = cur
        now = time.time()
        need = [u for u in puuids if not (u in self.mmr and now - self.mmr[u][0] < 900)]
        if need:
            def one(u):
                try:
                    r = self.http.get(f"https://pd.{c['shard']}.a.pvp.net/mmr/v1/players/{u}", headers=c["h"], timeout=6)
                    return u, r.json() if r.status_code == 200 else None
                except (requests.RequestException, ValueError):
                    return u, None
            with ThreadPoolExecutor(5) as ex:
                for u, d in ex.map(one, need):
                    if not isinstance(d, dict):
                        self.mmr[u] = (now - 840, None)     # failed: HenrikDev covers it, retry in a minute
                        continue
                    seasons = ((d.get("QueueSkills") or {}).get("competitive") or {}).get("SeasonalInfoBySeasonID") or {}
                    si = next((v for k, v in seasons.items() if k.lower() == act), None) or {}
                    tier = si.get("CompetitiveTier") or 0
                    rr, lb = si.get("RankedRating"), si.get("LeaderboardRank")
                    pt, ps = self.peak(seasons, starts)
                    self.mmr[u] = (now, dict(tier=int(tier), rr=rr if tier and isinstance(rr, int) else None,
                                             place=lb if isinstance(lb, int) and lb > 0 else None, peak=pt, peak_season=ps))
            if len(self.mmr) > 500:
                self.mmr = {u: v for u, v in self.mmr.items() if u in puuids}
        return {u: self.mmr[u][1] for u in puuids if u in self.mmr and self.mmr[u][1]}

    def context(self, port, pw):
        if self.key != (port, pw):                          # Riot client was (re)started
            self.key, self.rs, self.ctx = (port, pw), None, None
        if self.ctx and time.time() - self.ctx_at < 600:
            return self.ctx
        self.rs = self.rs or find_region()
        if not self.rs:
            return None
        r = self.http.get(f"https://127.0.0.1:{port}/entitlements/v1/token", auth=("riot", pw), verify=False, timeout=5)
        if r.status_code != 200:
            return None
        ent = r.json()
        if not self.ver:
            self.ver = requests.get("https://valorant-api.com/v1/version", timeout=10).json()["data"]["riotClientVersion"]
        platform = base64.b64encode(json.dumps({"platformType": "PC", "platformOS": "Windows",
            "platformOSVersion": "10.0.19042.1.256.64bit", "platformChipset": "Unknown"}).encode()).decode()
        self.ctx = dict(me=ent["subject"], region=self.rs[0], shard=self.rs[1], port=port, pw=pw,
                        h={"Authorization": f"Bearer {ent['accessToken']}", "X-Riot-Entitlements-JWT": ent["token"],
                           "X-Riot-ClientVersion": self.ver, "X-Riot-ClientPlatform": platform})
        self.ctx_at = time.time()
        return self.ctx

    def owned(self):
        """Agents you can pick (bought or unlocked, plus the 5 starters). Cached for 15 minutes. None = unknown."""
        c = self.ctx
        if not c:
            return self.own[1] if self.own else None
        if self.own and self.own[0] == c["me"] and time.time() - self.own_at < 900:
            return self.own[1]
        try:
            r = self.http.get(f"https://pd.{c['shard']}.a.pvp.net/store/v1/entitlements/{c['me']}/{AGENT_ITEM}",
                              headers=c["h"], timeout=8)
            if r.status_code == 200:
                ids = {str(e.get("ItemID") or "").lower() for e in r.json().get("Entitlements") or []}
                ids = {i for i in ids if UUID_RE.match(i)} | BASE_AGENTS
                self.own, self.own_at = (c["me"], sorted(ids)), time.time()
                return self.own[1]
        except (requests.RequestException, ValueError, AttributeError):
            pass
        self.own_at = time.time() - 840                     # failed: try again in about a minute
        return self.own[1] if self.own and self.own[0] == c["me"] else None

    def score(self, c):
        """Round score from your own presence (the only place the client exposes it)."""
        try:
            r = self.http.get(f"https://127.0.0.1:{c['port']}/chat/v4/presences", auth=("riot", c["pw"]), verify=False, timeout=5)
            for p in r.json().get("presences", []):
                if p.get("puuid") == c["me"] and p.get("product") == "valorant" and p.get("private"):
                    d = json.loads(base64.b64decode(p["private"]))
                    pp = d.get("partyPresenceData") or {}
                    a, e = pp.get("partyOwnerMatchScoreAllyTeam"), pp.get("partyOwnerMatchScoreEnemyTeam")
                    if a is not None and e is not None:
                        return dict(ally=a, enemy=e, kind=(d.get("matchPresenceData") or {}).get("gameScoreType"))
        except (requests.RequestException, ValueError, KeyError, TypeError):
            pass
        return None

    def reset(self):
        """Forget tokens and connections so the next scan starts clean (used when reading the game keeps failing)."""
        try:
            self.http.close()
        except Exception:
            pass
        self.http = requests.Session()
        self.key = self.ctx = None

    def track(self, mid, score, pre):
        """Round history as a string like "WLWWL" (? = a round we did not see). Kept per match, a few bytes."""
        h = self.hist
        if h.get("mid") != mid:
            h.clear()
            h.update(mid=mid, seq="", last=(0, 0) if pre else None)   # seen from agent select: rounds start at 0-0
        if score:
            a, e = score["ally"], score["enemy"]
            if h["last"] is None:                           # joined mid-match: we only know how many rounds were played
                h["seq"] = "?" * (a + e)
            else:
                da, de = a - h["last"][0], e - h["last"][1]
                if da < 0 or de < 0:
                    h["seq"] = "?" * (a + e)
                elif da + de:
                    h["seq"] += ("W" * da + "L" * de) if da + de == 1 else "?" * (da + de)
            h["last"] = (a, e)
        return h["seq"]

    def scan(self):
        """One snapshot: {"status": no_client | waiting | live, ...}. None means a hiccup: keep the last state."""
        lk = lockfile()
        if not lk:
            self.ctx = self.pre_mid = None
            return {"status": "no_client"}
        try:
            c = self.context(*lk)
            if not c:
                self.pre_mid = None
                return {"status": "no_client"}                   # client open, Valorant not started yet
            glz = f"https://glz-{c['region']}-1.{c['shard']}.a.pvp.net"
            # Still in the same agent select? Read that match directly: one request instead of two.
            if self.pre_mid:
                r = self.http.get(f"{glz}/pregame/v1/matches/{self.pre_mid}", headers=c["h"], timeout=8)
                if r.status_code == 200:
                    return self.snapshot(c, "Agent select", "pregame", self.pre_mid, r.json())
                if r.status_code in (401, 403):
                    self.ctx = None
                    return None
                if r.status_code != 404:
                    return None                                  # rate limit / server hiccup: keep the last state
            order = (("In match", "core-game"), ("Agent select", "pregame")) if self.last == "core-game" else \
                    (("Agent select", "pregame"), ("In match", "core-game"))
            for stage, base in order:
                r = self.http.get(f"{glz}/{base}/v1/players/{c['me']}", headers=c["h"], timeout=8)
                if r.status_code in (401, 403):
                    self.ctx = None                              # token expired: fetch a new one next time
                    return None
                if r.status_code == 404:
                    continue                                     # 404 is the only real "not in this stage"
                if r.status_code != 200:
                    return None                                  # 429 / 5xx: never report "waiting" because of it
                mid = r.json()["MatchID"]
                r = self.http.get(f"{glz}/{base}/v1/matches/{mid}", headers=c["h"], timeout=8)
                if r.status_code == 404:
                    continue
                if r.status_code != 200:
                    return None
                self.last = base
                return self.snapshot(c, stage, base, mid, r.json())
            self.pre_mid = None
            return {"status": "waiting"}
        except (requests.RequestException, ValueError, KeyError):
            return None

    def snapshot(self, c, stage, base, mid, d):
        phase_s = score = None
        self.pre_mid = mid if base == "pregame" else None
        if base == "pregame":
            team = d.get("AllyTeam") or (d.get("Teams") or [{}])[0]
            players, my_team, queue = team.get("Players", []), team.get("TeamID"), d.get("QueueID")
            ns = d.get("PhaseTimeRemainingNS")
            phase_s = round(ns / 1e9) if ns else None
        else:
            players, queue = d["Players"], (d.get("MatchmakingData") or {}).get("QueueID")
            my_team = next((p.get("TeamID") for p in players if p["Subject"] == c["me"]), None)
            score = self.score(c)
        hide = lambda p: bool((p.get("PlayerIdentity") or {}).get("Incognito"))
        need = [p["Subject"] for p in players if not hide(p) and p["Subject"] not in self.names]
        if need:
            nr = self.http.put(f"https://pd.{c['shard']}.a.pvp.net/name-service/v2/players", headers=c["h"], json=need, timeout=8)
            if len(self.names) > 500:
                self.names.clear()
            for n in (nr.json() if nr.ok else []):
                self.names[n["Subject"]] = (n["GameName"], n["TagLine"])
        try:
            rk = self.ranks(c, [p["Subject"] for p in players if not hide(p)])   # hidden players stay hidden
        except Exception:
            rk = {}
        out = []
        for p in players:
            ident, nm = p.get("PlayerIdentity") or {}, self.names.get(p["Subject"])
            out.append(dict(puuid=p["Subject"], hidden=hide(p), name=nm[0] if nm else None, tag=nm[1] if nm else None,
                ally=base == "pregame" or p.get("TeamID") == my_team, me=p["Subject"] == c["me"],
                agent_id=(p.get("CharacterID") or "").lower(), sel=p.get("CharacterSelectionState"),
                card=ident.get("PlayerCardID"), level=None if ident.get("HideAccountLevel") else ident.get("AccountLevel"),
                tier=p.get("CompetitiveTier"), rank=rk.get(p["Subject"])))
        out.sort(key=lambda p: not p["ally"])
        start = None
        if my_team in ("Blue", "Red"):
            start = "attack" if (my_team == "Blue") == BLUE_ATTACKS_FIRST else "defend"
        return dict(status="live", stage=stage, match_id=mid, map_id=d.get("MapID"), queue=queue, players=out,
                    region=c["region"], phase_s=phase_s, score=score,
                    rounds=self.track(mid, score, base == "pregame"), **side_info(queue, start, score))


def act(riot, cmd, http):
    """Run one pick from the phone: hover (select) or lock an agent in the current agent select."""
    action, agent = cmd.get("action"), str(cmd.get("agent") or "").lower()
    if action not in ("select", "lock") or not UUID_RE.match(agent):
        return False, "Bad command"
    c, mid = riot.ctx, riot.pre_mid
    if not c:
        return False, "Helper is reconnecting to the game, try again"
    if not mid or cmd.get("match_id") != mid:
        return False, "That agent select is over"
    glz = f"https://glz-{c['region']}-1.{c['shard']}.a.pvp.net"
    try:
        r = http.post(f"{glz}/pregame/v1/matches/{mid}/{action}/{agent}", headers=c["h"], timeout=8)
    except requests.RequestException:
        return False, "Could not reach the game server"
    if r.status_code == 200:
        return True, None
    try:
        why = r.json().get("message")
    except (ValueError, AttributeError):
        why = None
    return False, why or f"The game refused it ({r.status_code})"


# ---------------------------------------------------------------- sync loop
STATUS = {"live": "In a match", "waiting": "Riot client open, no match", "no_client": "Waiting for Valorant"}

def sync_loop(secret, riot, icon, stop):
    web = requests.Session()
    sent, last_push, fails, shown = None, 0.0, 0, None

    def pick_state():
        if not PICK["on"]:
            return None
        return {"hash": pick_hash(PICK["ctrl"]), "owned": riot.owned()}

    def push(snap):
        nonlocal fails
        try:
            r = web.post(f"{SERVER}/api/agent/push", json={"secret": secret, "snap": snap, "pick": pick_state()}, timeout=10)
            fails = 0 if r.status_code == 200 else fails + 1
            if r.status_code == 200:
                PICK["dirty"] = False
                return r.json()
            return None
        except (requests.RequestException, ValueError):
            fails += 1
            return None

    def tip(text, kind="idle"):
        nonlocal shown
        UI_STATE.update(text=text, kind=kind)
        if text != shown:
            shown = text
            try:
                icon.title = f"{APP} · {text}"
            except Exception:                                # a tray hiccup must never kill the sync thread
                pass

    miss, miss_since = 0, 0.0                                # scans in a row that failed to read the game
    while not stop.is_set():
        wait = 5
        try:
            try:
                snap = riot.scan()
            except Exception:
                snap = None
            now = time.time()
            if snap is not None:
                miss = 0
                wait = 10 if snap["status"] == "no_client" else 3 if snap["status"] == "live" else 5
                if PICK["on"] and riot.pre_mid:
                    wait = 2                                 # agent select with picking on: quick, but under Riot's rate limit
                snap["at"] = round(now, 2)                   # when this was read: lets the site drop stale copies
                sig = json.dumps({k: v for k, v in snap.items() if k not in ("phase_s", "at")}, sort_keys=True)
                if sig != sent or now - last_push >= HEARTBEAT or PICK["dirty"]:
                    res = push(snap)                         # heartbeats carry the full lobby too (about 3 KB)
                    if res is not None:
                        last_push = now
                        sent = sig
                        if res.get("need"):
                            sent = None                      # server lost our session: send everything again
                tip("Can't reach the website" if fails else STATUS.get(snap["status"], ""),
                    "bad" if fails else "ok" if snap["status"] == "live" else "idle")
            else:                                            # reading the game failed (token, timeout, odd reply)
                if miss == 0:
                    miss_since = now
                miss += 1
                if miss == 3:
                    riot.reset()                             # start from fresh tokens and connections
                if now - miss_since < 90 and (now - last_push >= HEARTBEAT or PICK["dirty"]):
                    res = push(None)                         # keep the session alive while we recover
                    if res is not None:
                        last_push = now
                        if res.get("need"):
                            sent = None
                if fails:
                    tip("Can't reach the website", "bad")
                elif miss >= 3:
                    tip("Can't read the game, retrying...", "bad")
                if riot.pre_mid:
                    wait = 3                                 # hiccup in agent select: retry soon, not in 5 s
        except Exception:
            pass                                             # whatever happened, this thread must keep running
        KICK.wait(min(20, max(wait, 5 * fails)))
        KICK.clear()


def cmd_loop(secret, riot, stop):
    """Only while picking is on AND you are in agent select: wait for a pick from the phone, run it, report back."""
    web, http = requests.Session(), requests.Session()
    while not stop.is_set():
        if not (PICK["on"] and riot.pre_mid and riot.ctx):
            stop.wait(1)
            continue
        try:
            r = web.post(f"{SERVER}/api/agent/cmd", json={"secret": secret, "wait": 15}, timeout=25)
            cmd = r.json().get("cmd") if r.status_code == 200 else None
            if r.status_code != 200:
                stop.wait(3)                                 # no session yet (first push pending) or server trouble
                continue
        except (requests.RequestException, ValueError):
            stop.wait(3)
            continue
        if not isinstance(cmd, dict):
            continue
        try:
            ok, err = act(riot, cmd, http)
        except Exception:
            ok, err = False, "Helper error"
        try:
            web.post(f"{SERVER}/api/agent/ack", json={"secret": secret, "id": cmd.get("id"), "ok": ok, "err": err}, timeout=10)
        except requests.RequestException:
            pass
        KICK.set()                                           # re-read the lobby now so the phone sees the pick

# ---------------------------------------------------------------- code window (matches the website's look)
BG, CARD, CARD2, LINE = "#0f1012", "#15171a", "#1a1d21", "#25282d"
TX, MUTE, AC, AC_HOVER, GREEN, AMBER = "#f2f3f5", "#8b9098", "#ff4655", "#ff6270", "#34d399", "#f5c542"
UI_STATE = {"text": "Starting...", "kind": "idle"}          # sync_loop writes it, the window shows it
KIND_COLOR = {"ok": GREEN, "idle": MUTE, "bad": AC}


def rrect(c, x1, y1, x2, y2, r, **kw):
    pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2, x2 - r, y2,
           x1 + r, y2, x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
    return c.create_polygon(pts, smooth=True, **kw)


def qr_image(text, px):
    """Black-on-white QR code as a PIL image, or None when the qrcode package isn't installed."""
    if qrcode is None:
        return None
    q = qrcode.QRCode(border=2, error_correction=qrcode.constants.ERROR_CORRECT_M)
    q.add_data(text)
    q.make(fit=True)
    im = q.make_image(fill_color="black", back_color="white").convert("RGB")
    return im.resize((px, px), Image.NEAREST)


class Btn(tk.Canvas):
    """Flat rounded button: filled red (primary) or outlined (secondary)."""
    def __init__(self, parent, text, cmd, k, font, primary=True, h=44):
        super().__init__(parent, height=round(h * k), bg=parent["bg"], highlightthickness=0, cursor="hand2")
        self.k, self.cmd, self.text, self.font, self.primary, self.hover = k, cmd, text, font, primary, False
        self.bind("<Configure>", lambda e: self.draw())
        self.bind("<Enter>", lambda e: self.set_hover(True))
        self.bind("<Leave>", lambda e: self.set_hover(False))
        self.bind("<ButtonRelease-1>", lambda e: cmd())

    def set_hover(self, on):
        self.hover = on
        self.draw()

    def set_text(self, text):
        self.text = text
        self.draw()

    def draw(self):
        self.delete("all")
        w, h = self.winfo_width(), self.winfo_height()
        if self.primary:
            fill = AC_HOVER if self.hover else AC
            rrect(self, 1, 1, w - 1, h - 1, round(9 * self.k), fill=fill, outline=fill)
        else:
            rrect(self, 1, 1, w - 1, h - 1, round(9 * self.k), fill=CARD2 if self.hover else CARD, outline=LINE)
        self.create_text(w / 2, h / 2, text=self.text, fill="#ffffff" if self.primary else TX, font=self.font)


class Ui(threading.Thread):
    """One Tk thread for the whole helper. The tray asks for windows through a queue."""
    def __init__(self, code):
        super().__init__(daemon=True)
        self.code, self.q, self.win, self.pwin = code, queue.Queue(), None, None

    def show(self):
        self.q.put("code")

    def show_pick(self):
        self.q.put("pick")

    def run(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self.k = self.root.winfo_fpixels("1i") / 96
        fams = set(tkfont.families())
        disp = "Bahnschrift SemiBold Condensed" if "Bahnschrift SemiBold Condensed" in fams else "Segoe UI Semibold"
        self.f_code = (disp, 34, "bold")
        self.f_head = (disp, 15, "bold")
        self.f_btn = ("Segoe UI Semibold", 10)
        self.f_small = ("Segoe UI", 9)
        self.f_label = ("Segoe UI Semibold", 8)
        self.img = ImageTk.PhotoImage(icon_image(64))
        self.root.after(200, self.pump)
        self.root.mainloop()

    def pump(self):
        try:
            while True:
                what = self.q.get_nowait()
                if what == "pick":
                    self.open_pick()
                else:
                    self.open()
        except queue.Empty:
            pass
        if self.win is not None:
            try:
                self.refresh()
            except tk.TclError:
                self.win = None
        self.root.after(400, self.pump)

    def S(self, n):
        return round(n * self.k)

    def header(self, w, pad):
        S = self.S
        head = tk.Frame(w, bg=BG)
        head.pack(fill="x", padx=pad, pady=(pad, S(18)))
        logo = tk.Canvas(head, width=S(30), height=S(30), bg=BG, highlightthickness=0)
        rrect(logo, 1, 1, S(30) - 1, S(30) - 1, S(8), fill=AC, outline=AC)
        logo.create_polygon(S(8), S(9), S(22), S(9), S(15), S(21), fill="#ffffff", outline="")
        logo.pack(side="left")
        tk.Label(head, text="DHARA BOTA", bg=BG, fg=TX, font=self.f_head).pack(side="left", padx=(S(10), 0))

    def place(self, w):
        w.update_idletasks()
        x, y = (w.winfo_screenwidth() - w.winfo_reqwidth()) // 2, (w.winfo_screenheight() - w.winfo_reqheight()) // 3
        w.geometry(f"{self.S(420)}x{w.winfo_reqheight()}+{x}+{y}")
        self.dark_titlebar(w)
        w.attributes("-topmost", True)                 # come to the front once, then behave like a normal window
        w.after(400, lambda: w.winfo_exists() and w.attributes("-topmost", False))
        w.focus_force()

    def open(self):
        if self.win is not None and self.win.winfo_exists():
            self.win.deiconify()
            self.win.lift()
            self.win.focus_force()
            return
        S = self.S
        w = self.win = tk.Toplevel(self.root)
        w.title(APP)
        w.configure(bg=BG)
        w.resizable(False, False)
        w.iconphoto(True, self.img)
        pad = S(24)
        self.header(w, pad)

        tk.Label(w, text="YOUR LINK CODE", bg=BG, fg=MUTE, font=self.f_label, anchor="w").pack(fill="x", padx=pad)

        # code card (click it to copy)
        card = tk.Frame(w, bg=CARD, highlightbackground=LINE, highlightcolor=LINE, highlightthickness=1, cursor="hand2")
        card.pack(fill="x", padx=pad, pady=(S(8), S(12)))
        shown = "\u2009".join(fmt(self.code))
        lab = tk.Label(card, text=shown, bg=CARD, fg=TX, font=self.f_code, cursor="hand2")
        lab.pack(pady=S(16))
        for wd in (card, lab):
            wd.bind("<ButtonRelease-1>", lambda e: self.copy_code())

        # buttons
        row = tk.Frame(w, bg=BG)
        row.pack(fill="x", padx=pad)
        row.columnconfigure((0, 1), weight=1, uniform="b")
        self.copy_btn = Btn(row, "Copy code", self.copy_code, self.k, self.f_btn, primary=True)
        self.copy_btn.grid(row=0, column=0, sticky="ew", padx=(0, S(5)))
        Btn(row, "Open website", lambda: webbrowser.open(SERVER), self.k, self.f_btn, primary=False).grid(
            row=0, column=1, sticky="ew", padx=(S(5), 0))

        tk.Label(w, text="On the website open Live and type this code. It works on any device, so you can watch from your phone.",
                 bg=BG, fg=MUTE, font=self.f_small, justify="left", anchor="w", wraplength=S(372)).pack(fill="x", padx=pad, pady=(S(14), 0))

        lk = tk.Label(w, text="Pick agents from your phone  \u203a", bg=BG, fg=TX, font=self.f_btn, cursor="hand2", anchor="w")
        lk.pack(fill="x", padx=pad, pady=(S(10), 0))
        lk.bind("<ButtonRelease-1>", lambda e: self.open_pick())
        lk.bind("<Enter>", lambda e: lk.config(fg=AC))
        lk.bind("<Leave>", lambda e: lk.config(fg=TX))

        # status + footer
        tk.Frame(w, bg=LINE, height=1).pack(fill="x", padx=pad, pady=(S(16), S(10)))
        st = tk.Frame(w, bg=BG)
        st.pack(fill="x", padx=pad)
        self.dot = tk.Canvas(st, width=S(10), height=S(10), bg=BG, highlightthickness=0)
        self.dot_item = self.dot.create_oval(1, 1, S(10) - 1, S(10) - 1, fill=MUTE, outline="")
        self.dot.pack(side="left")
        self.status = tk.Label(st, text="", bg=BG, fg=TX, font=self.f_small)
        self.status.pack(side="left", padx=(S(8), 0))
        tk.Label(w, text="Closing this window keeps the helper running. Right-click the tray icon to quit.",
                 bg=BG, fg=MUTE, font=self.f_small, justify="left", anchor="w", wraplength=S(372)).pack(
            fill="x", padx=pad, pady=(S(6), pad))

        self.refresh()
        self.place(w)

    def open_pick(self):
        """Pairing window: on/off switch, QR for the phone, copy link, replace link."""
        if self.pwin is not None:
            try:
                self.pwin.destroy()
            except tk.TclError:
                pass
        S = self.S
        w = self.pwin = tk.Toplevel(self.root)
        w.title(f"{APP} · Agent picking")
        w.configure(bg=BG)
        w.resizable(False, False)
        w.iconphoto(True, self.img)
        pad, on = S(24), PICK["on"]
        self.header(w, pad)

        top = tk.Frame(w, bg=BG)
        top.pack(fill="x", padx=pad)
        tk.Label(top, text="AGENT PICKING", bg=BG, fg=MUTE, font=self.f_label).pack(side="left")
        tk.Label(top, text="ON" if on else "OFF", bg=BG, fg=GREEN if on else MUTE, font=self.f_label).pack(side="right")

        if on:
            link = pick_link(self.code)
            im = qr_image(link, S(220))
            card = tk.Frame(w, bg=CARD, highlightbackground=LINE, highlightthickness=1)
            card.pack(fill="x", padx=pad, pady=(S(8), S(12)))
            if im:
                self.qr = ImageTk.PhotoImage(im)
                tk.Label(card, image=self.qr, bg=CARD, bd=0).pack(pady=S(16))
            else:
                tk.Label(card, text="Use Copy link and open it on your phone.\n(Install the qrcode package to show a QR code here.)",
                         bg=CARD, fg=MUTE, font=self.f_small, justify="center").pack(pady=S(22), padx=S(10))
            tk.Label(w, text="Scan this with your phone camera. During agent select, that phone can hover and lock your agent. "
                             "Anyone with this QR can pick for you, so don't share it. Your normal link code stays watch-only.",
                     bg=BG, fg=MUTE, font=self.f_small, justify="left", anchor="w", wraplength=S(372)).pack(fill="x", padx=pad)
            row = tk.Frame(w, bg=BG)
            row.pack(fill="x", padx=pad, pady=(S(14), 0))
            row.columnconfigure((0, 1), weight=1, uniform="b")
            self.plink_btn = Btn(row, "Copy link", lambda: self.copy_pick(link), self.k, self.f_btn, primary=True)
            self.plink_btn.grid(row=0, column=0, sticky="ew", padx=(0, S(5)))
            Btn(row, "New link", self.rotate_pick, self.k, self.f_btn, primary=False).grid(row=0, column=1, sticky="ew", padx=(S(5), 0))
            Btn(w, "Turn off", lambda: self.toggle_pick(False), self.k, self.f_btn, primary=False).pack(
                fill="x", padx=pad, pady=(S(10), 0))
        else:
            tk.Label(w, text="Turn this on to hover and lock your agent from your phone while you're in agent select. "
                             "Your PC still does the picking, the phone only tells it which agent.",
                     bg=BG, fg=TX, font=self.f_small, justify="left", anchor="w", wraplength=S(372)).pack(
                fill="x", padx=pad, pady=(S(10), S(14)))
            Btn(w, "Turn on", lambda: self.toggle_pick(True), self.k, self.f_btn, primary=True).pack(fill="x", padx=pad)

        tk.Frame(w, bg=LINE, height=1).pack(fill="x", padx=pad, pady=(S(16), S(10)))
        tk.Label(w, text="This uses the same game requests as clicking in the client. Riot doesn't officially support "
                         "tools that act on the client, so use it at your own risk.",
                 bg=BG, fg=MUTE, font=self.f_small, justify="left", anchor="w", wraplength=S(372)).pack(
            fill="x", padx=pad, pady=(0, pad))
        self.place(w)

    def toggle_pick(self, on):
        if on and not messagebox.askyesno(
                "Agent picking",
                "A phone paired with the QR code will be able to hover and lock your agent during agent select.\n\n"
                "Riot doesn't officially support tools that act on the client. Use it at your own risk.\n\nTurn it on?",
                parent=self.pwin):
            return
        set_pick(on)
        self.open_pick()

    def rotate_pick(self):
        if messagebox.askyesno("New link", "Phones paired with the current QR will stop working. Make a new one?", parent=self.pwin):
            new_pick_key()
            self.open_pick()

    def copy_pick(self, link):
        self.root.clipboard_clear()
        self.root.clipboard_append(link)
        self.root.update()
        self.plink_btn.set_text("Copied \u2713")
        b = self.plink_btn
        self.pwin.after(1600, lambda: b.winfo_exists() and b.set_text("Copy link"))

    def dark_titlebar(self, w):
        try:
            w.update_idletasks()
            hwnd = ctypes.windll.user32.GetParent(w.winfo_id())
            dwm = ctypes.windll.dwmapi
            on = ctypes.c_int(1)
            for attr in (20, 19):                                   # immersive dark mode (new / old Windows 10 id)
                dwm.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(on), 4)
            for attr, rgb in ((35, 0x12100F), (36, 0xF3F2F0)):      # title bar colour and text (Windows 11)
                dwm.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(ctypes.c_int(rgb)), 4)
        except Exception:
            pass

    def refresh(self):
        self.status.config(text=UI_STATE["text"])
        self.dot.itemconfig(self.dot_item, fill=KIND_COLOR.get(UI_STATE["kind"], MUTE))

    def copy_code(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(fmt(self.code))
        self.root.update()
        self.copy_btn.set_text("Copied \u2713")
        self.win.after(1600, lambda: self.win is not None and self.win.winfo_exists() and self.copy_btn.set_text("Copy code"))


# ---------------------------------------------------------------- tray
def icon_image(size=256):
    s = size / 64
    im = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((4 * s, 4 * s, 60 * s, 60 * s), 12 * s, fill=(255, 70, 85, 255))
    d.polygon([(17 * s, 20 * s), (47 * s, 20 * s), (32 * s, 46 * s)], fill=(255, 255, 255, 255))
    return im


def main():
    try:    # crisp window on high-DPI screens
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    try:    # below-normal priority: the game always wins
        k = ctypes.windll.kernel32
        k.SetPriorityClass(k.GetCurrentProcess(), 0x4000)
    except Exception:
        pass
    guard = socket.socket()
    try:
        guard.bind(("127.0.0.1", 47213))                          # only one helper at a time
    except OSError:                                               # already running: ask that copy to show its window
        try:
            with socket.create_connection(("127.0.0.1", 47213), timeout=2) as c:
                c.sendall(b"show")
        except OSError:
            msgbox("Dhara Bota is already running.\n\nLook for the red icon near the clock (click the ^ arrow if it is hidden).")
        return
    guard.listen(4)
    conf, first = load_conf()
    CONFIG.update(conf)
    PICK.update(on=conf["pick"], ctrl=conf["ctrl"])
    secret = conf["secret"]
    code = code_of(secret)
    stop = threading.Event()
    riot = Riot()
    ui = Ui(code)
    ui.start()

    def listen():                                                 # a second launch knocks here
        while True:
            try:
                conn, _ = guard.accept()
            except OSError:
                return
            with conn:
                conn.settimeout(1)
                try:
                    if conn.recv(8) == b"show":
                        ui.show()
                except OSError:
                    pass
    threading.Thread(target=listen, daemon=True).start()

    def quit_app(icon, item=None):
        stop.set()
        KICK.set()
        icon.stop()

    menu = pystray.Menu(
        pystray.MenuItem(lambda item: f"Code: {fmt(code)}", None, enabled=False),
        pystray.MenuItem("Show code", lambda: ui.show(), default=True),
        pystray.MenuItem("Copy code", lambda: copy(fmt(code))),
        pystray.MenuItem("Open website", lambda: webbrowser.open(SERVER)),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem(lambda item: f"Agent picking: {'On' if PICK['on'] else 'Off'}...", lambda: ui.show_pick()),
        pystray.MenuItem("Start with Windows", lambda: set_startup(not startup_on()), checked=lambda item: startup_on()),
        pystray.MenuItem("Quit", quit_app))
    icon = pystray.Icon(APP, icon_image(), APP, menu)
    threading.Thread(target=sync_loop, args=(secret, riot, icon, stop), daemon=True).start()
    threading.Thread(target=cmd_loop, args=(secret, riot, stop), daemon=True).start()
    if "--background" not in sys.argv:                            # Windows startup passes --background: stay in the tray
        ui.show()
    icon.run()


if __name__ == "__main__":
    main()
