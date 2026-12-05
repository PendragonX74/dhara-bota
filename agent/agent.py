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
  * windows never pop up or take focus while VALORANT (or any full-screen app) is in front
  * never opens or reads the game's process: it only talks to the Riot client's local API and reads the game's log
  * backs off when Riot or the website says "slow down"; a Pause switch in the tray stops everything at once
  * keeps a small log (%APPDATA%/DharaBota/agent.log, no tokens or names) and restarts its own threads if one crashes
"""
import base64, ctypes, hashlib, json, logging, logging.handlers, os, queue, re, secrets, socket, subprocess, sys, threading, time, webbrowser
from ctypes import wintypes as wt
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
VERSION = "1.2.1"
UA = f"DharaBota/{VERSION}"
# Agent picking has real account-ban risk, so it is OFF by default, switches itself off on every restart, and
# needs a big warning + a ticked box before it can be turned on. One build with this feature goes to everyone.
# Set False only if you ever want to ship a copy where the feature does not exist at all.
ALLOW_PICKING = True
# Auto-update: paste the public key that `python release.py keygen` prints (it fills this in for you).
# Empty = this build never updates itself. Updates are only installed if signed by YOUR secret key.
UPDATE_PUBKEY = "VHfB154JapGsQiiZSLaW/iV3KwK9hFyzz8dCQi92z1M="
CHANNEL = "friends"                                  # the single release channel: one build for everyone
LOCAL = os.environ.get("LOCALAPPDATA", "")
CONF_DIR = os.path.join(os.environ.get("APPDATA", "."), "DharaBota")
CONF = os.path.join(CONF_DIR, "agent.json")
LOG_FILE = os.path.join(CONF_DIR, "agent.log")
IPC_PORT = 47213                                   # a second launch asks the first one to show its window here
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
PAUSED = threading.Event()                               # tray switch: while set, nothing is read from the game or sent

BAN_TEXT = ("Riot does not support or approve this. Picking an agent from your phone sends game requests on your behalf, "
            "and Riot can treat that as a Terms of Service violation: your account could be warned, restricted or "
            "permanently banned, and Dhara Bota cannot prevent or undo that.\n\n"
            "Only use it on an account you can afford to lose. It is off by default and switches itself off every time "
            "the helper restarts.")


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


# ---------------------------------------------------------------- logging and small Windows helpers
log = logging.getLogger("dhara")
_last_err = {}


def setup_logging():
    """Small rotating log (600 KB at most) so any problem can be traced. It never holds tokens, passwords or names."""
    try:
        os.makedirs(CONF_DIR, exist_ok=True)
        h = logging.handlers.RotatingFileHandler(LOG_FILE, maxBytes=200_000, backupCount=2, encoding="utf-8")
    except OSError:
        h = logging.NullHandler()
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S"))
    log.addHandler(h)
    log.setLevel(logging.INFO)
    log.propagate = False


def log_error(key, msg):
    """Log the exception being handled, at most once per 5 minutes per key, so a repeating fault can't fill the log."""
    now = time.time()
    if now - _last_err.get(key, 0) >= 300:
        _last_err[key] = now
        log.exception(msg)


def install_hooks():
    """Anything that escapes a thread ends up in the log instead of vanishing."""
    def hook(t, v, tb):
        log.critical("unhandled error", exc_info=(t, v, tb))

    def thook(args):
        log.critical("unhandled error in thread %s", getattr(args.thread, "name", "?"),
                     exc_info=(args.exc_type, args.exc_value, args.exc_traceback))
    sys.excepthook = hook
    threading.excepthook = thook


_u32 = _k32 = None

def _api():
    """user32 / kernel32 with proper 64-bit argument types (ctypes' defaults truncate window handles)."""
    global _u32, _k32
    if _u32 is None:
        u, k = ctypes.WinDLL("user32", use_last_error=True), ctypes.WinDLL("kernel32", use_last_error=True)
        u.GetForegroundWindow.restype = wt.HWND
        u.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
        u.GetWindowThreadProcessId.restype = wt.DWORD
        u.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
        u.GetClassNameW.restype = ctypes.c_int
        u.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
        u.GetWindowTextW.restype = ctypes.c_int
        u.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
        u.GetWindowRect.restype = wt.BOOL
        u.GetSystemMetrics.argtypes = [ctypes.c_int]
        u.GetSystemMetrics.restype = ctypes.c_int
        k.CreateMutexW.argtypes = [ctypes.c_void_p, wt.BOOL, wt.LPCWSTR]
        k.CreateMutexW.restype = wt.HANDLE
        k.CloseHandle.argtypes = [wt.HANDLE]
        k.CloseHandle.restype = wt.BOOL
        _u32, _k32 = u, k
    return _u32, _k32


def foreground_busy():
    """True while a game has the screen (VALORANT, or any full-screen window). Our windows must never pop up over
    it or take its focus. Only asks Windows about the foreground *window* (class, title, size): it never opens
    the game's process, so Vanguard has nothing to see."""
    try:
        u, _ = _api()
        hwnd = u.GetForegroundWindow()
        if not hwnd:
            return False
        pid = wt.DWORD(0)
        u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value == os.getpid():
            return False
        cls, title = ctypes.create_unicode_buffer(256), ctypes.create_unicode_buffer(256)
        u.GetClassNameW(hwnd, cls, 256)
        u.GetWindowTextW(hwnd, title, 256)
        if cls.value in ("Progman", "WorkerW", "Shell_TrayWnd"):          # the desktop and taskbar are full-screen-sized
            return False
        if cls.value == "UnrealWindow" and title.value.strip().upper().startswith("VALORANT"):
            return True
        r = wt.RECT()
        if not u.GetWindowRect(hwnd, ctypes.byref(r)):
            return False
        return r.left <= 0 and r.top <= 0 and r.right >= u.GetSystemMetrics(0) and r.bottom >= u.GetSystemMetrics(1)
    except Exception:
        log_error("fg", "foreground check failed")
        return False


_MUTEX = None

def already_running():
    """Named mutex: reliable even if some other program happens to hold our window-request port."""
    global _MUTEX
    _, k = _api()
    _MUTEX = k.CreateMutexW(None, False, "Local\\DharaBotaHelper")
    return ctypes.get_last_error() == 183                                 # ERROR_ALREADY_EXISTS


def msgbox(text, title=APP):
    ctypes.windll.user32.MessageBoxW(0, text, title, 0x40)               # info icon; not forced on top of anything


def copy(text):
    try:
        subprocess.run("clip", input=text.encode("ascii", "ignore"), creationflags=0x08000000, check=False, timeout=5)
    except (OSError, subprocess.SubprocessError):
        log_error("clip", "copy failed")


RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"

def startup_command():
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" --background'
    pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    return f'"{pyw if os.path.exists(pyw) else sys.executable}" "{os.path.abspath(__file__)}" --background'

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
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
            if on:
                winreg.SetValueEx(k, APP, 0, winreg.REG_SZ, startup_command())
            else:
                try:
                    winreg.DeleteValue(k, APP)
                except FileNotFoundError:
                    pass
        log.info("start with Windows: %s", "on" if on else "off")
    except OSError:
        log_error("startup", "could not change the startup entry")

def startup_heal():
    """If 'Start with Windows' is on but points at an old location (the folder was moved), repair it."""
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE) as k:
            cur, _ = winreg.QueryValueEx(k, APP)
            if cur != startup_command():
                winreg.SetValueEx(k, APP, 0, winreg.REG_SZ, startup_command())
                log.info("startup entry repaired")
    except OSError:
        pass

def save_conf(conf):
    """Written to a temp file first, then swapped in, so a crash or power cut can't leave a half-written settings file."""
    try:
        os.makedirs(CONF_DIR, exist_ok=True)
        tmp = CONF + ".tmp"
        with open(tmp, "w") as f:
            json.dump(conf, f)
        os.replace(tmp, CONF)
    except OSError:
        log_error("conf", "could not save settings")

def load_conf():
    """{"secret", "ctrl", "pick"} plus whether this is the first run. Older files (secret only) are upgraded.
    An unreadable file is kept as agent.json.bad instead of being silently overwritten."""
    try:
        with open(CONF) as f:
            conf, first = json.load(f), False
        if not isinstance(conf.get("secret"), str):
            raise ValueError
    except (OSError, ValueError, AttributeError) as e:
        if os.path.exists(CONF):
            log.warning("settings file unreadable (%s): kept as agent.json.bad, starting fresh", type(e).__name__)
            try:
                os.replace(CONF, CONF + ".bad")
            except OSError:
                pass
        conf, first = {"secret": secrets.token_urlsafe(32)}, True
    changed = first
    if not isinstance(conf.get("ctrl"), str) or len(conf["ctrl"]) < 16:
        conf["ctrl"], changed = secrets.token_urlsafe(24), True
    if conf.get("pick") is not False:
        conf["pick"], changed = False, True             # agent picking always starts OFF; it is never remembered as on
    if changed:
        save_conf(conf)
    return conf, first

CONFIG = {}

def set_pick(on):
    PICK["on"] = bool(on) and ALLOW_PICKING             # deliberately not saved: every restart starts with picking off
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

_region_miss = {"size": -1}

def find_region():
    """Region and shard from the Valorant log. Read in 1 MB chunks, stop at the first hit, cached by the caller.
    After a miss the file is not read again until it has grown (it only ever grows while the game runs)."""
    path = os.path.join(LOCAL, "VALORANT", "Saved", "Logs", "ShooterGame.log")
    try:
        size = os.path.getsize(path)
        if size == _region_miss["size"]:
            return None
        with open(path, "rb") as f:
            tail = b""
            while True:
                chunk = f.read(1 << 20)
                if not chunk:
                    _region_miss["size"] = size
                    return None
                m = GLZ_RE.search(tail + chunk)
                if m:
                    return m.group(1).decode(), m.group(2).decode()
                tail = chunk[-80:]
    except OSError:
        return None


class Riot:
    def __init__(self):
        self.http = self.new_session()
        self.key = self.rs = self.ver = self.ctx = None
        self.cool_until = self.ver_retry = 0.0              # Riot asked us to slow down / version lookup failed
        self.name_fail = {}                                 # puuid -> don't ask for this name again before
        self.ctx_at = 0.0
        self.names = {}
        self.last = "pregame"
        self.hist = {}                                      # round-by-round W/L of the current match
        self.pre_mid = None                                 # match id while you are in agent select (for picking)
        self.own, self.own_at = None, 0.0                   # (puuid, owned agent ids), cached
        self.mmr = {}                                       # puuid -> (fetched at, rank dict or None)
        self.acts, self.acts_at = None, 0.0                 # (current act id, {season id: start time})
        self.mm_first = None                                # (state, first time we saw it) for the queue timer

    @staticmethod
    def new_session():
        s = requests.Session()
        s.headers["User-Agent"] = UA                        # say who we are instead of pretending to be a browser
        return s

    def req(self, method, url, **kw):
        """Every request to Riot goes through here: a 429 puts the whole helper on a short cooldown."""
        r = self.http.request(method, url, **kw)
        if r.status_code == 429:
            try:
                wait = int(r.headers.get("Retry-After", ""))
            except ValueError:
                wait = 30
            wait = min(max(wait, 5), 120)
            self.cool_until = time.time() + wait
            log.warning("Riot asked us to slow down: pausing %s s", wait)
        return r

    # ------------------------------------------------ ranks straight from Riot (instant, no HenrikDev needed)
    def acts_info(self, c):
        """Current act and every season's start time, from the game's own content list. Cached for an hour."""
        if self.acts and time.time() - self.acts_at < 3600:
            return self.acts
        try:
            r = self.req("GET", f"https://shared.{c['shard']}.a.pvp.net/content-service/v3/content", headers=c["h"], timeout=8)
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
                    r = self.req("GET", f"https://pd.{c['shard']}.a.pvp.net/mmr/v1/players/{u}", headers=c["h"], timeout=6)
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
        r = self.req("GET", f"https://127.0.0.1:{port}/entitlements/v1/token", auth=("riot", pw), verify=False, timeout=5)
        if r.status_code != 200:
            return None
        ent = r.json()
        if not self.ver:
            if time.time() < self.ver_retry:
                raise ValueError("client version unavailable")      # looked a moment ago and failed: don't hammer it
            try:
                self.ver = requests.get("https://valorant-api.com/v1/version", timeout=10,
                                        headers={"User-Agent": UA}).json()["data"]["riotClientVersion"]
            except (requests.RequestException, ValueError, KeyError, TypeError):
                self.ver_retry = time.time() + 60
                raise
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
            r = self.req("GET", f"https://pd.{c['shard']}.a.pvp.net/store/v1/entitlements/{c['me']}/{AGENT_ITEM}",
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

    def presence(self, c):
        """Your own presence, from the Riot client on this PC (local only: no request ever reaches Riot's servers)."""
        try:
            r = self.req("GET", f"https://127.0.0.1:{c['port']}/chat/v4/presences", auth=("riot", c["pw"]), verify=False, timeout=5)
            for p in r.json().get("presences", []):
                if p.get("puuid") == c["me"] and p.get("product") == "valorant" and p.get("private"):
                    d = json.loads(base64.b64decode(p["private"]))
                    return d if isinstance(d, dict) else None
        except (requests.RequestException, ValueError, KeyError, TypeError):
            pass
        return None

    def score(self, c):
        """Round score from your own presence (the only place the client exposes it)."""
        d = self.presence(c)
        if not d:
            return None
        pp = d.get("partyPresenceData") or {}
        a, e = pp.get("partyOwnerMatchScoreAllyTeam"), pp.get("partyOwnerMatchScoreEnemyTeam")
        if a is not None and e is not None:
            return dict(ally=a, enemy=e, kind=(d.get("matchPresenceData") or {}).get("gameScoreType"))
        return None

    def matchmaking(self, c):
        """In queue or match found, with the queue and when you joined it. Same presence data your friends list
        shows ("In Queue 2:13"). Works with both the old flat and the newer nested presence layout."""
        d = self.presence(c)
        if not d:
            self.mm_first = None
            return None
        parts = [d] + [v for v in d.values() if isinstance(v, dict)]
        get = lambda k: next((x[k] for x in parts if x.get(k) not in (None, "")), None)
        state = {"MATCHMAKING": "queue", "MATCHMADE_GAME_STARTING": "found"}.get(str(get("partyState") or "").upper())
        if not state:
            self.mm_first = None
            return None
        now = time.time()
        if not self.mm_first or self.mm_first[0] != state:
            self.mm_first = (state, now)
        t0 = self.mm_first[1]
        try:                                                # "2026.12.05-13.40.12", UTC
            t = datetime.strptime(str(get("queueEntryTime")), "%Y.%m.%d-%H.%M.%S").replace(
                tzinfo=__import__("datetime").timezone.utc).timestamp()
            if 0 <= now - t < 7200:
                t0 = t
        except (ValueError, TypeError):
            pass
        return dict(state=state, queue=str(get("queueId") or "")[:32] or None, t0=round(t0, 1))

    def reset(self):
        """Forget tokens and connections so the next scan starts clean (used when reading the game keeps failing)."""
        log.info("resetting connections to the Riot client")
        try:
            self.http.close()
        except Exception:
            pass
        self.http = self.new_session()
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
                r = self.req("GET", f"{glz}/pregame/v1/matches/{self.pre_mid}", headers=c["h"], timeout=8)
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
                r = self.req("GET", f"{glz}/{base}/v1/players/{c['me']}", headers=c["h"], timeout=8)
                if r.status_code in (401, 403):
                    self.ctx = None                              # token expired: fetch a new one next time
                    return None
                if r.status_code == 404:
                    continue                                     # 404 is the only real "not in this stage"
                if r.status_code != 200:
                    return None                                  # 429 / 5xx: never report "waiting" because of it
                mid = r.json()["MatchID"]
                r = self.req("GET", f"{glz}/{base}/v1/matches/{mid}", headers=c["h"], timeout=8)
                if r.status_code == 404:
                    continue
                if r.status_code != 200:
                    return None
                self.last = base
                return self.snapshot(c, stage, base, mid, r.json())
            self.pre_mid = None
            out = {"status": "waiting"}
            mm = self.matchmaking(c)
            if mm:
                out["mm"] = mm
            return out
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
        need = [p["Subject"] for p in players if not hide(p) and p["Subject"] not in self.names
                and time.time() >= self.name_fail.get(p["Subject"], 0)]
        if need:
            nr = self.req("PUT", f"https://pd.{c['shard']}.a.pvp.net/name-service/v2/players", headers=c["h"], json=need, timeout=8)
            if len(self.names) > 500:
                self.names.clear()
            for n in (nr.json() if nr.ok else []):
                self.names[n["Subject"]] = (n["GameName"], n["TagLine"])
            for u in need:
                if u not in self.names:
                    self.name_fail[u] = time.time() + 30        # no answer: don't ask again on every scan
            if len(self.name_fail) > 200:
                self.name_fail.clear()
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
    if not (ALLOW_PICKING and PICK["on"]):
        return False, "Agent picking is turned off on the PC"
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
    web.headers["User-Agent"] = UA
    sent, last_push, fails, shown, last_state = None, 0.0, 0, None, None

    def pick_state():
        if not (ALLOW_PICKING and PICK["on"]):
            return None
        return {"hash": pick_hash(PICK["ctrl"]), "owned": riot.owned()}

    def push(snap):
        nonlocal fails
        try:
            r = web.post(f"{SERVER}/api/agent/push", json={"secret": secret, "snap": snap, "pick": pick_state()}, timeout=10)
            if r.status_code == 200:
                if fails:
                    log.info("website reachable again")
                fails = 0
                PICK["dirty"] = False
                return r.json()
            fails += 1
            if fails == 1:
                log.warning("website answered %s", r.status_code)
            return None
        except (requests.RequestException, ValueError) as e:
            fails += 1
            if fails == 1:
                log.warning("website unreachable (%s)", type(e).__name__)
            return None

    def tip(text, kind="idle"):
        nonlocal shown
        UI_STATE.update(text=text, kind=kind)
        if text != shown:
            shown = text
            try:
                icon.title = f"{APP} \u00b7 {text}"
            except Exception:                                # a tray hiccup must never kill the sync thread
                pass

    miss, miss_since, errors = 0, 0.0, 0                     # scans in a row that failed to read the game
    while not stop.is_set():
        wait = 5
        try:
            now = time.time()
            if PAUSED.is_set():
                sent = None                                  # on resume, send everything again
                tip("Paused: not reading the game, not sending anything")
                wait = 1
            elif riot.cool_until > now:
                tip("Riot asked for a short break, waiting...")
                wait = min(30, riot.cool_until - now)
                if now - last_push >= HEARTBEAT or PICK["dirty"]:
                    res = push(None)                         # Riot paused us, the website must not think we're gone
                    if res is not None:
                        last_push = now
                        if res.get("need"):
                            sent = None
                wait = min(wait, max(1, HEARTBEAT - (now - last_push)))
            else:
                try:
                    snap = riot.scan()
                except Exception:
                    log_error("scan", "reading the game failed")
                    snap = None
                now = time.time()
                if snap is not None:
                    if miss:
                        log.info("reading the game works again")
                    miss = 0
                    GAME["live"] = snap["status"] == "live"
                    state = snap["status"] + (":" + str(snap.get("stage")) if snap["status"] == "live" else "")
                    if state != last_state:
                        log.info("state: %s", state)
                        last_state = state
                    wait = 10 if snap["status"] == "no_client" else 3 if snap["status"] == "live" else 5
                    if ALLOW_PICKING and PICK["on"] and riot.pre_mid:
                        wait = 2                             # agent select with picking on: quick, but under Riot's rate limit
                    snap["at"] = round(now, 2)               # when this was read: lets the site drop stale copies
                    sig = json.dumps({k: v for k, v in snap.items() if k not in ("phase_s", "at")}, sort_keys=True)
                    if sig != sent or now - last_push >= HEARTBEAT or PICK["dirty"]:
                        res = push(snap)                     # heartbeats carry the full lobby too (about 3 KB)
                        if res is not None:
                            last_push = now
                            sent = sig
                            if res.get("need"):
                                sent = None                  # server lost our session: send everything again
                    tip("Can't reach the website" if fails else STATUS.get(snap["status"], ""),
                        "bad" if fails else "ok" if snap["status"] == "live" else "idle")
                else:                                        # reading the game failed (token, timeout, odd reply)
                    if miss == 0:
                        miss_since = now
                        log.warning("could not read the game")
                    miss += 1
                    if miss == 3:
                        riot.reset()                         # start from fresh tokens and connections
                    if now - miss_since < 90 and (now - last_push >= HEARTBEAT or PICK["dirty"]):
                        res = push(None)                     # keep the session alive while we recover
                        if res is not None:
                            last_push = now
                            if res.get("need"):
                                sent = None
                    if fails:
                        tip("Can't reach the website", "bad")
                    elif miss >= 3:
                        tip("Can't read the game, retrying...", "bad")
                    wait = min(60, 5 * 2 ** min(miss - 1, 4))     # keeps failing: 5, 10, 20, 40, 60 s instead of hammering
                    if riot.pre_mid:
                        wait = min(3 * miss, 15)             # hiccup in agent select: retry soon, but still backing off
            errors = 0
        except Exception:
            errors += 1
            log_error("loop", "sync loop error")             # whatever happened, this thread must keep running
            wait = min(60, 5 * errors)
        KICK.wait(min(60, max(wait, min(20, 5 * fails))))
        KICK.clear()


def cmd_loop(secret, riot, stop):
    """Only while picking is on AND you are in agent select: wait for a pick from the phone, run it, report back."""
    web, http = requests.Session(), requests.Session()
    web.headers["User-Agent"] = http.headers["User-Agent"] = UA
    bad = 0
    while not stop.is_set():
        if not (ALLOW_PICKING and PICK["on"] and not PAUSED.is_set() and riot.pre_mid and riot.ctx):
            stop.wait(1)
            continue
        try:
            r = web.post(f"{SERVER}/api/agent/cmd", json={"secret": secret, "wait": 15}, timeout=25)
            if r.status_code != 200:
                bad += 1
                stop.wait(min(30, 3 * bad))                  # no session yet (first push pending) or server trouble
                continue
            bad = 0
            cmd = r.json().get("cmd")
        except (requests.RequestException, ValueError):
            bad += 1
            stop.wait(min(30, 3 * bad))
            continue
        if not isinstance(cmd, dict):
            continue
        try:
            ok, err = act(riot, cmd, http)
        except Exception:
            log_error("act", "pick failed")
            ok, err = False, "Helper error"
        log.info("pick %s: %s", cmd.get("action"), "ok" if ok else err)
        try:
            web.post(f"{SERVER}/api/agent/ack", json={"secret": secret, "id": cmd.get("id"), "ok": ok, "err": err}, timeout=10)
        except requests.RequestException:
            pass
        KICK.set()                                           # re-read the lobby now so the phone sees the pick


def supervised(fn, name, stop):
    """Run a worker thread; if it ever crashes, log why and start it again (waiting longer each time)."""
    def run(*args):
        delay = 2
        while not stop.is_set():
            try:
                fn(*args)
                return
            except Exception:
                log.exception("%s thread crashed, restarting in %s s", name, delay)
                stop.wait(delay)
                delay = min(delay * 2, 60)
    return run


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
        self.enabled = True
        self.bind("<ButtonRelease-1>", lambda e: self.enabled and cmd())

    def set_enabled(self, on):
        self.enabled = on
        self.draw()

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
            fill = (AC_HOVER if self.hover else AC) if self.enabled else "#3a1f23"
            rrect(self, 1, 1, w - 1, h - 1, round(9 * self.k), fill=fill, outline=fill)
        else:
            rrect(self, 1, 1, w - 1, h - 1, round(9 * self.k), fill=CARD2 if self.hover else CARD, outline=LINE)
        self.create_text(w / 2, h / 2, text=self.text, fill=("#ffffff" if self.primary else TX) if self.enabled else MUTE, font=self.font)


class Ui(threading.Thread):
    """One Tk thread for the whole helper. The tray asks for windows through a queue."""
    def __init__(self, code):
        super().__init__(daemon=True)
        self.code, self.q, self.win, self.pwin = code, queue.Queue(), None, None
        self.pending = set()                                # window requests waiting for the game to leave the foreground

    def show(self):
        self.q.put("code")

    def show_pick(self):
        if ALLOW_PICKING:
            self.q.put("pick")

    def request_quit(self):
        self.q.put("quit")

    def run(self):
        try:
            self.root = tk.Tk()
            self.root.report_callback_exception = lambda t, v, tb: log.error("window error", exc_info=(t, v, tb))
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
        except Exception:
            log.exception("window system failed; the tray icon keeps working")

    def pump(self):
        try:
            while True:
                what = self.q.get_nowait()
                if what == "quit":
                    self.root.quit()
                    return
                self.pending.add(what)
        except queue.Empty:
            pass
        if self.pending and not foreground_busy():          # never pop up over a game: wait until it is no longer in front
            todo, self.pending = self.pending, set()
            for what in sorted(todo):
                try:
                    if what == "pick":
                        self.open_pick()
                    else:
                        self.open()
                except Exception:
                    log_error("open", "could not open a window")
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
        if not foreground_busy():                      # never grab focus from a game
            w.attributes("-topmost", True)             # come to the front once, then behave like a normal window
            w.after(400, lambda: w.winfo_exists() and w.attributes("-topmost", False))
            w.focus_force()

    def ban_warning(self, w, pad):
        """Big red box at the top of the picking window: not a small grey footnote."""
        S, RB = self.S, "#2a1114"
        box = tk.Frame(w, bg=RB, highlightbackground=AC, highlightcolor=AC, highlightthickness=2)
        box.pack(fill="x", padx=pad, pady=(0, S(16)))
        tk.Label(box, text="\u26A0  ACCOUNT BAN RISK", bg=RB, fg=AC, font=self.f_head, anchor="w").pack(
            fill="x", padx=S(14), pady=(S(12), S(4)))
        tk.Label(box, text=BAN_TEXT, bg=RB, fg=TX, font=self.f_small, justify="left", anchor="w",
                 wraplength=S(340)).pack(fill="x", padx=S(14), pady=(0, S(14)))

    def confirm_ban_risk(self, parent):
        """Can't be clicked through by accident: the box must be ticked, and the highlighted button is Cancel."""
        S, result = self.S, {"ok": False}
        d = tk.Toplevel(parent)
        d.title("Account ban risk")
        d.configure(bg=BG)
        d.resizable(False, False)
        d.transient(parent)
        pad = S(24)
        tk.Label(d, text="\u26A0  RISK OF A PERMANENT BAN", bg=BG, fg=AC, font=self.f_head, anchor="w").pack(
            fill="x", padx=pad, pady=(pad, S(10)))
        tk.Label(d, text=BAN_TEXT, bg=BG, fg=TX, font=self.f_small, justify="left", anchor="w",
                 wraplength=S(372)).pack(fill="x", padx=pad)
        var = tk.BooleanVar(value=False)
        tk.Checkbutton(d, text="I understand my Riot account could be banned, and I accept that risk.", variable=var,
                       command=lambda: turn.set_enabled(var.get()), bg=BG, fg=TX, selectcolor=CARD2,
                       activebackground=BG, activeforeground=TX, font=self.f_small, justify="left",
                       wraplength=S(350), anchor="w").pack(fill="x", padx=pad, pady=(S(14), S(12)))
        row = tk.Frame(d, bg=BG)
        row.pack(fill="x", padx=pad, pady=(0, pad))
        row.columnconfigure((0, 1), weight=1, uniform="b")

        def accept():
            result["ok"] = True
            d.destroy()
        Btn(row, "Cancel", d.destroy, self.k, self.f_btn, primary=True).grid(row=0, column=0, sticky="ew", padx=(0, S(5)))
        turn = Btn(row, "I accept, turn on", accept, self.k, self.f_btn, primary=False)
        turn.grid(row=0, column=1, sticky="ew", padx=(S(5), 0))
        turn.set_enabled(False)
        d.protocol("WM_DELETE_WINDOW", d.destroy)
        self.place(d)
        parent.wait_window(d)
        return result["ok"]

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

        if ALLOW_PICKING:
            lk = tk.Label(w, text="Pick agents from your phone (account ban risk)  \u203a", bg=BG, fg=AMBER, font=self.f_btn,
                          cursor="hand2", anchor="w")
            lk.pack(fill="x", padx=pad, pady=(S(10), 0))
            lk.bind("<ButtonRelease-1>", lambda e: self.open_pick())
            lk.bind("<Enter>", lambda e: lk.config(fg=AC))
            lk.bind("<Leave>", lambda e: lk.config(fg=AMBER))
        tk.Label(w, text="Unofficial tool, not made or approved by Riot Games. It reads your own lobby. It never controls "
                         "your mouse or keyboard and never changes any game files.",
                 bg=BG, fg=MUTE, font=self.f_small, justify="left", anchor="w", wraplength=S(372)).pack(
            fill="x", padx=pad, pady=(S(10), 0))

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
        self.ban_warning(w, pad)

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

        tk.Frame(w, bg=BG, height=pad).pack()
        self.place(w)

    def toggle_pick(self, on):
        if on and not self.confirm_ban_risk(self.pwin):
            return
        set_pick(on)
        log.info("agent picking turned %s", "on" if on else "off")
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


# ---------------------------------------------------------------- auto-update (signed, asks first, never mid-match)
UPDATE_EVERY = 6 * 3600
MAX_EXE = 300 * 2 ** 20
OK_FILE = os.path.join(CONF_DIR, "update_ok")
GAME = {"live": False}                       # sync_loop keeps this current: no update in agent select or a match
_GUARD = None                                # the "show window" socket, closed while handing over to a new version

# Ed25519 signature check (RFC 8032), pure Python: no extra packages in the exe. Same math as release.py.
_P = 2 ** 255 - 19
_L = 2 ** 252 + 27742317777372353535851937790883648493
_D = -121665 * pow(121666, _P - 2, _P) % _P
_I = pow(2, (_P - 1) // 4, _P)

def _ed_add(a, b):
    A, B = (a[1] - a[0]) * (b[1] - b[0]) % _P, (a[1] + a[0]) * (b[1] + b[0]) % _P
    C, D = 2 * a[3] * b[3] * _D % _P, 2 * a[2] * b[2] % _P
    E, F, G, H = B - A, D - C, D + C, B + A
    return (E * F % _P, G * H % _P, F * G % _P, E * H % _P)

def _ed_mul(s, pt):
    q = (0, 1, 1, 0)
    while s > 0:
        if s & 1:
            q = _ed_add(q, pt)
        pt, s = _ed_add(pt, pt), s >> 1
    return q

def _ed_x(y, sign):
    if y >= _P:
        return None
    x2 = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P)
    if x2 == 0:
        return None if sign else 0
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P:
        x = x * _I % _P
    if (x * x - x2) % _P:
        return None
    return _P - x if (x & 1) != sign else x

def _ed_pt(b):
    if len(b) != 32:
        return None
    n = int.from_bytes(b, "little")
    y = n & ((1 << 255) - 1)
    x = _ed_x(y, n >> 255)
    return None if x is None else (x, y, 1, x * y % _P)

_GY = 4 * pow(5, _P - 2, _P) % _P
_G = (_ed_x(_GY, 0), _GY, 1, _ed_x(_GY, 0) * _GY % _P)

def ed_verify(pub, msg, sig):
    if len(pub) != 32 or len(sig) != 64:
        return False
    A, R, s = _ed_pt(pub), _ed_pt(sig[:32]), int.from_bytes(sig[32:], "little")
    if A is None or R is None or s >= _L:
        return False
    h = int.from_bytes(hashlib.sha512(sig[:32] + pub + msg).digest(), "little") % _L
    a, b = _ed_mul(s, _G), _ed_add(R, _ed_mul(h, A))
    return (a[0] * b[2] - b[0] * a[2]) % _P == 0 and (a[1] * b[2] - b[1] * a[2]) % _P == 0

def release_message(channel, m):             # must match release.py
    return f"dharabota-update|{channel}|{m['version']}|{m['sha256']}|{m['size']}|{m['url']}".encode()

def vtuple(v):
    try:
        return tuple(int(x) for x in str(v).split("."))
    except ValueError:
        return ()

def onefile():
    """A single-file exe can swap itself. Script or --onedir builds get a download link instead."""
    if not getattr(sys, "frozen", False):
        return False
    mei = os.path.abspath(getattr(sys, "_MEIPASS", "") or "")
    return bool(mei) and not mei.lower().startswith(os.path.dirname(os.path.abspath(sys.executable)).lower())

def release_lock():
    """Let the new version take over the single-instance lock and the show-window port."""
    global _MUTEX, _GUARD
    try:
        if _MUTEX:
            _api()[1].CloseHandle(_MUTEX)
    except Exception:
        pass
    _MUTEX = None
    if _GUARD:
        try:
            _GUARD.close()
        except OSError:
            pass
        _GUARD = None

def cleanup_update_files():
    """Leftovers of an update: the old exe can only be deleted once the old copy has fully exited."""
    if not getattr(sys, "frozen", False):
        return
    exe = os.path.abspath(sys.executable)
    def run():
        for _ in range(40):
            left = [f for f in (exe + ".old", exe + ".bad", exe + ".download") if os.path.exists(f)]
            for f in left:
                try:
                    os.remove(f)
                except OSError:
                    pass
            if not left:
                return
            time.sleep(1.5)
    threading.Thread(target=run, daemon=True).start()


class Updater:
    """Every 6 hours: ask the website for the newest signed release of this build's channel. If there is one, the
    tray menu offers "Install update". Nothing is downloaded or replaced until you click it, and never in a match."""

    def __init__(self, stop):
        self.stop, self.avail, self.busy, self.icon, self.quit = stop, None, False, None, None
        self.web = requests.Session()
        self.web.headers["User-Agent"] = UA

    def enabled(self):
        return bool(UPDATE_PUBKEY) and getattr(sys, "frozen", False)

    def check(self):
        r = self.web.get(f"{SERVER}/api/agent/release", params={"channel": CHANNEL, "v": VERSION}, timeout=10)
        if r.status_code != 200:
            return None
        m = r.json()
        if not isinstance(m, dict) or vtuple(m.get("version")) <= vtuple(VERSION):
            return None
        try:
            ok = (isinstance(m["size"], int) and 0 < m["size"] <= MAX_EXE and re.fullmatch(r"[0-9a-f]{64}", m["sha256"])
                  and str(m["url"]).startswith("https://")
                  and ed_verify(base64.b64decode(UPDATE_PUBKEY), release_message(CHANNEL, m), base64.b64decode(m["sig"])))
        except (KeyError, TypeError, ValueError):
            ok = False
        if not ok:
            log.warning("ignored update %s: not signed with this build's key", str(m.get("version"))[:20])
            return None
        return m

    def loop(self):
        if not self.enabled():
            return
        self.stop.wait(90)
        while not self.stop.is_set():
            try:
                m = self.check()
                if m and (not self.avail or self.avail["version"] != m["version"]):
                    self.avail = m
                    log.info("update %s available", m["version"])
                    if self.icon:
                        self.icon.update_menu()
                        if not foreground_busy():
                            self.notify(f"Version {m['version']} is ready. Right-click the tray icon, then Install update.")
            except (requests.RequestException, ValueError):
                pass
            self.stop.wait(UPDATE_EVERY)

    def notify(self, text):
        try:
            self.icon.notify(text, APP)
        except Exception:
            pass

    def install(self):
        if self.busy or not self.avail:
            return
        if GAME["live"]:
            msgbox("Finish your match first. The update installs in a few seconds once you're back in the menu.")
            return
        self.busy = True
        threading.Thread(target=self._install, args=(self.avail,), daemon=True).start()

    def _ok(self, version):
        try:
            return open(OK_FILE).read().strip() == version
        except OSError:
            return False

    def _install(self, m):
        exe = os.path.abspath(sys.executable)
        tmp, old = exe + ".download", exe + ".old"
        swapped = False
        try:
            if not onefile():
                webbrowser.open(m["url"])
                msgbox("This copy can't replace itself (it isn't a single-file build), so the new version is downloading "
                       "in your browser. Quit Dhara Bota and run the new file instead.")
                return
            self.notify(f"Downloading version {m['version']}...")
            h, n = hashlib.sha256(), 0
            with self.web.get(m["url"], stream=True, timeout=(10, 60)) as r, open(tmp, "wb") as f:
                r.raise_for_status()
                for chunk in r.iter_content(1 << 16):
                    n += len(chunk)
                    if n > m["size"]:
                        raise ValueError("download is bigger than the signed release")
                    h.update(chunk)
                    f.write(chunk)
            if n != m["size"] or h.hexdigest() != m["sha256"]:
                raise ValueError("download does not match the signed release")
            if GAME["live"]:
                msgbox("A match started, so the update waits. Click Install update again afterwards.")
                return
            for f in (old, OK_FILE):
                try:
                    os.remove(f)
                except OSError:
                    pass
            os.replace(exe, old)                  # Windows lets a running exe be renamed, just not overwritten
            try:
                os.replace(tmp, exe)
            except OSError:
                os.replace(old, exe)
                raise
            swapped = True
            release_lock()
            env = {k: v for k, v in os.environ.items()     # a fresh start, not sharing this copy's unpacked files
                   if not k.startswith(("_PYI", "_MEI")) and not (getattr(sys, "_MEIPASS", None) and str(v).startswith(sys._MEIPASS))}
            env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
            p = subprocess.Popen([exe, "--updated"], env=env, close_fds=True, creationflags=0x00000008 | 0x00000200)
            for _ in range(60):                   # the new version writes OK_FILE once it is up
                if self._ok(m["version"]) or p.poll() is not None:
                    break
                time.sleep(0.5)
            if self._ok(m["version"]):
                log.info("updated to %s, handing over", m["version"])
                self.quit()
                return
            log.error("version %s did not start, rolling back", m["version"])
            try:
                p.kill()
                p.wait(10)
            except Exception:
                pass
            time.sleep(1)
            os.replace(exe, exe + ".bad")
            os.replace(old, exe)
            swapped = False
            already_running()                     # take the single-instance lock back
            msgbox("The update didn't start properly, so Dhara Bota kept the old version. It keeps working as before.")
        except Exception as e:
            log.error("update failed: %s", type(e).__name__)
            if swapped and not os.path.exists(exe) and os.path.exists(old):
                try:
                    os.replace(old, exe)
                except OSError:
                    pass
            msgbox("The update couldn't be installed, so Dhara Bota kept the old version. It keeps working as before.\n\n"
                   "You can try again later from the tray menu.")
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
            self.busy = False
            if self.icon:
                self.icon.update_menu()


def main():
    setup_logging()
    install_hooks()
    log.info("starting v%s (%s)", VERSION, "exe" if getattr(sys, "frozen", False) else "script")
    try:    # crisp window on high-DPI screens
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    try:    # below-normal priority: the game always wins
        k = ctypes.windll.kernel32
        k.SetPriorityClass(k.GetCurrentProcess(), 0x4000)
    except Exception:
        pass
    if already_running():                                         # a second launch only asks the first copy to show itself
        log.info("already running: asked the first copy to show its window")
        try:
            with socket.create_connection(("127.0.0.1", IPC_PORT), timeout=2) as c:
                c.sendall(b"show")
        except OSError:
            msgbox("Dhara Bota is already running.\n\nLook for the red icon near the clock (click the ^ arrow if it is hidden).")
        return
    guard = socket.socket()
    try:
        guard.bind(("127.0.0.1", IPC_PORT))
        guard.listen(4)
    except OSError:                                               # port taken by something else: only "show window" is lost
        log.warning("window-request port is busy: a second launch cannot open the window")
        guard.close()
        guard = None
    global _GUARD
    _GUARD = guard
    cleanup_update_files()
    conf, first = load_conf()
    CONFIG.update(conf)
    PICK.update(on=False, ctrl=conf["ctrl"])                      # picking always starts off
    startup_heal()
    secret = conf["secret"]
    code = code_of(secret)
    stop = threading.Event()
    riot = Riot()
    updater = Updater(stop)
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
    if guard:
        threading.Thread(target=listen, daemon=True).start()

    def quit_app(icon, item=None):
        log.info("quit")
        stop.set()
        KICK.set()
        ui.request_quit()
        icon.stop()

    def toggle_pause():
        if PAUSED.is_set():
            PAUSED.clear()
        else:
            PAUSED.set()
        log.info("paused: %s", PAUSED.is_set())
        KICK.set()

    def toggle_startup():
        set_startup(not startup_on())

    def open_logs():
        try:
            os.startfile(CONF_DIR)
        except OSError:
            pass

    items = [
        pystray.MenuItem(lambda item: f"Code: {fmt(code)}", None, enabled=False),
        pystray.MenuItem("Show code", lambda: ui.show(), default=True),
        pystray.MenuItem("Copy code", lambda: copy(fmt(code))),
        pystray.MenuItem("Open website", lambda: webbrowser.open(SERVER)),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Pause (stop reading and sending)", toggle_pause, checked=lambda item: PAUSED.is_set()),
    ]
    if ALLOW_PICKING:
        items.append(pystray.MenuItem(lambda item: f"Agent picking: {'On' if PICK['on'] else 'Off'} (ban risk)...",
                                      lambda: ui.show_pick()))
    items += [
        pystray.MenuItem("Start with Windows", toggle_startup, checked=lambda item: startup_on()),
        pystray.MenuItem("Open log folder", open_logs),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem(lambda item: f"Install update {updater.avail['version']}..." if updater.avail else "Install update",
                         lambda: updater.install(), visible=lambda item: bool(updater.avail) and not updater.busy),
        pystray.MenuItem(f"Version {VERSION}", None, enabled=False),
        pystray.MenuItem("Quit", quit_app),
    ]
    icon = pystray.Icon(APP, icon_image(), APP, pystray.Menu(*items))
    updater.icon, updater.quit = icon, lambda: quit_app(icon)

    def boot():
        if "--background" in sys.argv:                            # started with Windows: let the system finish logging in first
            stop.wait(15)
        if stop.is_set():
            return
        if "--updated" in sys.argv:                               # tell the old copy we started fine, so it can exit
            try:
                with open(OK_FILE, "w") as f:
                    f.write(VERSION)
            except OSError:
                pass
            log.info("running the new version %s", VERSION)
            stop.wait(3)
            updater.notify(f"Updated to version {VERSION}.")
        threading.Thread(target=supervised(updater.loop, "update", stop), daemon=True).start()
        threading.Thread(target=supervised(sync_loop, "sync", stop), args=(secret, riot, icon, stop), daemon=True).start()
        threading.Thread(target=supervised(cmd_loop, "command", stop), args=(secret, riot, stop), daemon=True).start()
    threading.Thread(target=boot, daemon=True).start()
    if "--background" not in sys.argv and "--updated" not in sys.argv:   # started with Windows or by an update: tray only
        ui.show()
    icon.run()
    stop.set()
    try:
        riot.http.close()
    except Exception:
        pass
    log.info("stopped")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log.exception("fatal error")
        try:
            msgbox(f"Dhara Bota hit an unexpected error and had to close.\n\nDetails were saved to:\n{LOG_FILE}")
        except Exception:
            pass
