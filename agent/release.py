"""Dhara Bota release tool. Everyone (you and friends) runs the same single-file exe, and it updates itself.

You normally never run this by hand: double-click "Dhara Bota Publish.bat". It runs  python release.py  which
  - pushes your website/code changes to GitHub (Vercel puts them live in about a minute), and
  - if agent.py changed since the last release: bumps the version, builds the exe, signs it, uploads it to a
    GitHub release and pushes release.json, so every helper updates itself within ~6 hours.

  One time:    python release.py keygen     (makes your secret signing key, writes the public key into agent.py)
  Test build:  python release.py build      (dist\\DharaBota.exe on your PC, publishes nothing)

The secret key lives in your user folder (never in the project, so it can't be pushed to GitHub by accident).
Back it up. Without it you can't publish updates, and friends would need a new exe sent by hand once.
"""
import argparse, base64, hashlib, json, os, re, shutil, subprocess, sys, webbrowser

HERE = os.path.dirname(os.path.abspath(__file__))
KEY_FILE = os.path.join(os.path.expanduser("~"), ".dharabota", "release_key.secret")
# release.json must sit next to the website's app.py: the folder above when release.py lives in an "agent" folder
RELEASE_JSON = os.path.join(os.path.dirname(HERE) if os.path.exists(os.path.join(os.path.dirname(HERE), "app.py"))
                            and not os.path.exists(os.path.join(HERE, "app.py")) else HERE, "release.json")
AGENT = os.path.join(HERE, "agent.py")

# ---------------------------------------------------------------- Ed25519 (RFC 8032), pure Python
P = 2 ** 255 - 19
L = 2 ** 252 + 27742317777372353535851937790883648493
D = -121665 * pow(121666, P - 2, P) % P
SQRT_M1 = pow(2, (P - 1) // 4, P)


def _add(a, b):
    A = (a[1] - a[0]) * (b[1] - b[0]) % P
    B = (a[1] + a[0]) * (b[1] + b[0]) % P
    C = 2 * a[3] * b[3] * D % P
    Dd = 2 * a[2] * b[2] % P
    E, F, G, H = B - A, Dd - C, Dd + C, B + A
    return (E * F % P, G * H % P, F * G % P, E * H % P)


def _mul(s, pt):
    q = (0, 1, 1, 0)
    while s > 0:
        if s & 1:
            q = _add(q, pt)
        pt = _add(pt, pt)
        s >>= 1
    return q


def _x(y, sign):
    if y >= P:
        return None
    x2 = (y * y - 1) * pow(D * y * y + 1, P - 2, P)
    if x2 == 0:
        return None if sign else 0
    x = pow(x2, (P + 3) // 8, P)
    if (x * x - x2) % P:
        x = x * SQRT_M1 % P
    if (x * x - x2) % P:
        return None
    return P - x if (x & 1) != sign else x


_GY = 4 * pow(5, P - 2, P) % P
_GX = _x(_GY, 0)
G = (_GX, _GY, 1, _GX * _GY % P)


def _enc(pt):
    zi = pow(pt[2], P - 2, P)
    x, y = pt[0] * zi % P, pt[1] * zi % P
    return int.to_bytes(y | ((x & 1) << 255), 32, "little")


def _dec(b):
    if len(b) != 32:
        return None
    y = int.from_bytes(b, "little")
    x = _x(y & ((1 << 255) - 1), y >> 255)
    return None if x is None else (x, y & ((1 << 255) - 1), 1, x * (y & ((1 << 255) - 1)) % P)


def _h(b):
    return int.from_bytes(hashlib.sha512(b).digest(), "little") % L


def _expand(seed):
    h = hashlib.sha512(seed).digest()
    a = int.from_bytes(h[:32], "little")
    a = (a & ((1 << 254) - 8)) | (1 << 254)
    return a, h[32:]


def public_key(seed):
    return _enc(_mul(_expand(seed)[0], G))


def sign(seed, msg):
    a, prefix = _expand(seed)
    pub = _enc(_mul(a, G))
    r = _h(prefix + msg)
    R = _enc(_mul(r, G))
    s = (r + _h(R + pub + msg) * a) % L
    return R + int.to_bytes(s, 32, "little")


def verify(pub, msg, sig):
    if len(pub) != 32 or len(sig) != 64:
        return False
    A, R = _dec(pub), _dec(sig[:32])
    s = int.from_bytes(sig[32:], "little")
    if A is None or R is None or s >= L:
        return False
    a, b = _mul(s, G), _add(R, _mul(_h(sig[:32] + pub + msg), A))
    return (a[0] * b[2] - b[0] * a[2]) % P == 0 and (a[1] * b[2] - b[1] * a[2]) % P == 0


def release_message(channel, m):        # must match agent.py
    return f"dharabota-update|{channel}|{m['version']}|{m['sha256']}|{m['size']}|{m['url']}".encode()


# ---------------------------------------------------------------- commands
def load_seed():
    try:
        seed = base64.b64decode(open(KEY_FILE).read().strip())
        assert len(seed) == 32
        return seed
    except (OSError, ValueError, AssertionError):
        sys.exit(f"No signing key at {KEY_FILE}. Run:  python release.py keygen")


def agent_value(name):
    try:
        m = re.search(rf'^{name}\s*=\s*(.+?)\s*(#.*)?$', open(AGENT, encoding="utf-8").read(), re.M)
        return m and m.group(1).strip().strip('"\'')
    except OSError:
        return None


def keygen(args):
    if os.path.exists(KEY_FILE) and not args.force:
        seed = load_seed()
        print(f"You already have a key ({KEY_FILE}). Keeping it. (--force makes a new one, which breaks updates for")
        print("everyone on the old one until they get a new exe by hand.)")
    else:
        seed = os.urandom(32)
        os.makedirs(os.path.dirname(KEY_FILE), exist_ok=True)
        with open(KEY_FILE, "w") as f:
            f.write(base64.b64encode(seed).decode())
        print(f"New secret key saved to {KEY_FILE}")
        print("BACK IT UP somewhere private (USB stick, password manager). Never share it or put it on GitHub.")
    pub = base64.b64encode(public_key(seed)).decode()
    print(f"\nPublic key: {pub}")
    try:
        src = open(AGENT, encoding="utf-8").read()
        new, n = re.subn(r'^UPDATE_PUBKEY\s*=\s*".*?"', f'UPDATE_PUBKEY = "{pub}"', src, count=1, flags=re.M)
        if n:
            if new != src:
                open(AGENT, "w", encoding="utf-8").write(new)
            print("Written into agent.py (UPDATE_PUBKEY). Rebuild the exe; that build and every later one can update itself.")
        else:
            print('Put it into agent.py yourself:  UPDATE_PUBKEY = "' + pub + '"')
    except OSError:
        print('agent.py not found next to this script. Put it in yourself:  UPDATE_PUBKEY = "' + pub + '"')


# ---------------------------------------------------------------- one build for everyone
def src_hash():
    """Fingerprint of agent.py without the VERSION line. If it differs from the last release, friends need a new exe."""
    src = open(AGENT, encoding="utf-8").read()
    src = re.sub(r"^VERSION\s*=.*$", "", src, flags=re.M)
    return hashlib.sha256(src.encode()).hexdigest()


def load_release():
    try:
        d = json.load(open(RELEASE_JSON))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def build_exe():
    """The one and only build: a single exe (it can update itself), with agent picking included."""
    run([sys.executable, "-m", "pip", "install", "-q", "--upgrade", "requests", "pystray", "pillow", "qrcode", "pyinstaller"])
    run([sys.executable, "-c", "from agent import icon_image; icon_image().save('icon.ico', sizes=[(16,16),(32,32),(48,48),(256,256)])"])
    run([sys.executable, "-m", "PyInstaller", "--onefile", "--noconsole", "--clean", "--noconfirm", "--name", "DharaBota",
         "--icon", os.path.join(HERE, "icon.ico"), "--distpath", os.path.join(HERE, "dist"),
         "--workpath", os.path.join(HERE, "build", "work"), "--specpath", os.path.join(HERE, "build"),
         "--exclude-module", "numpy", "--exclude-module", "unittest", AGENT])
    return os.path.join(HERE, "dist", "DharaBota.exe")


def sign_cmd(args):
    seed = load_seed()
    version = args.version or agent_value("VERSION")
    if not version or not re.fullmatch(r"\d+(\.\d+){1,3}", version):
        sys.exit("Could not read VERSION from agent.py. Pass it:  --version 1.3.0")
    if not args.url.startswith("https://"):
        sys.exit("--url must be an https:// link straight to the exe")
    data = open(args.exe, "rb").read()
    m = dict(version=version, url=args.url, sha256=hashlib.sha256(data).hexdigest(), size=len(data), notes=args.notes or "")
    m["sig"] = base64.b64encode(sign(seed, release_message("friends", m))).decode()
    assert verify(public_key(seed), release_message("friends", m), base64.b64decode(m["sig"]))
    pub = agent_value("UPDATE_PUBKEY")
    if pub and pub != base64.b64encode(public_key(seed)).decode():
        print("WARNING: agent.py's UPDATE_PUBKEY is not your current key. Helpers built with it will refuse this update.")
    rel = load_release()
    rel["friends"] = m
    rel["_agent_src"] = src_hash()          # remembers which agent.py this release was built from
    with open(RELEASE_JSON, "w") as f:
        json.dump(rel, f, indent=2)
        f.write("\n")
    print(f"Signed {os.path.basename(args.exe)} v{version} ({len(data) / 2**20:.1f} MB) and updated {RELEASE_JSON}.")


# ---------------------------------------------------------------- one-click publishing (used by Dhara Bota Publish.bat)
def vtuple(v):
    try:
        return tuple(int(x) for x in str(v).split("."))
    except ValueError:
        return ()


def run(cmd, cwd=HERE):
    print("\n> " + " ".join(f'"{c}"' if " " in c else c for c in cmd))
    r = subprocess.run(cmd, cwd=cwd)
    if r.returncode:
        raise SystemExit(f"\nStopped: that step failed (code {r.returncode}). Nothing was published.")


def out(cmd, cwd):
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else ""


def ask(q, default=""):
    try:
        a = input(f"{q}" + (f" [{default}]" if default else "") + ": ").strip()
    except EOFError:
        a = ""
    return a or default


def git_root():
    root = out(["git", "rev-parse", "--show-toplevel"], HERE)
    if not root:
        sys.exit("This folder is not inside your git project.")
    return root


def repo_slug(root):
    m = re.search(r"github\.com[:/]([^/\s]+/[^/\s]+?)(?:\.git)?/?$", out(["git", "remote", "get-url", "origin"], root))
    if not m:
        sys.exit("Could not find your GitHub repository (git remote 'origin').")
    return m.group(1)


def set_version(v):
    raw = open(AGENT, "rb").read().decode("utf-8")          # bytes, so Windows line endings stay as they are
    new, n = re.subn(r'^VERSION\s*=\s*"[^"]*"', f'VERSION = "{v}"', raw, count=1, flags=re.M)
    if not n:
        sys.exit("Could not find the VERSION line in agent.py")
    open(AGENT, "wb").write(new.encode("utf-8"))


def ignore_build_files(root):
    """Keeps build output (a 20 MB exe, temp folders, your secret icon cache) out of git."""
    path = os.path.join(root, ".gitignore")
    try:
        have = open(path, encoding="utf-8").read()
    except OSError:
        have = ""
    want = [x for x in ("dist/", "dist_friends/", "build/", "build_friends/", "icon.ico", "__pycache__/", "*.spec")
            if x not in have.split()]
    if want:
        with open(path, "a", encoding="utf-8") as f:
            f.write(("\n" if have and not have.endswith("\n") else "") + "\n".join(want) + "\n")


def git_publish(root, msg):
    run(["git", "add", "."], root)
    if not out(["git", "status", "--porcelain"], root):
        print("\nNothing changed, so there was nothing to push.")
        return
    run(["git", "commit", "-m", msg], root)
    run(["git", "push"], root)


def auto_message(root, prefix="update"):
    names = [os.path.basename(l[3:].strip().strip('"').split(" -> ")[-1]) for l in out(["git", "status", "--short"], root).splitlines()]
    names = [n for n in dict.fromkeys(names) if n]
    return f"{prefix}: " + ", ".join(names[:4]) + (f" +{len(names) - 4} more" if len(names) > 4 else "") if names else prefix


def next_version(cur):
    rel = (load_release().get("friends") or {}).get("version")
    base = max([cur, rel] if rel else [cur], key=vtuple)
    parts = base.split(".")
    return ".".join(parts[:-1] + [str(int(parts[-1]) + 1)]) if re.fullmatch(r"\d+(\.\d+)+", base) else "1.0.0"


def ship(root, notes):
    """New helper version: bump, build, sign, upload to GitHub, push. Stops safely (and undoes the bump) on any error."""
    slug = repo_slug(root)
    load_seed()
    cur = agent_value("VERSION") or "0.0.0"
    v = next_version(cur)
    print(f"\nHelper code changed: building version {v} (was {cur}).")
    set_version(v)
    try:
        exe = build_exe()
    except SystemExit:
        set_version(cur)
        print(f"VERSION put back to {cur}.")
        raise
    sign_cmd(argparse.Namespace(exe=exe, url=f"https://github.com/{slug}/releases/latest/download/DharaBota.exe",
                                version=v, notes=notes))
    gh, uploaded = shutil.which("gh"), False
    if gh:
        print("\nUploading to GitHub...")
        r = subprocess.run([gh, "release", "create", "v" + v, exe, "--repo", slug, "--title", f"Dhara Bota {v}",
                            "--notes", notes or f"Dhara Bota {v}", "--latest"], cwd=HERE)
        if r.returncode:   # tag already exists from an earlier attempt: replace the file on it
            r = subprocess.run([gh, "release", "upload", "v" + v, exe, "--repo", slug, "--clobber"], cwd=HERE)
        uploaded = r.returncode == 0
        if not uploaded:
            print("The GitHub upload didn't work (not logged in? run:  gh auth login). Doing it by hand instead:")
    if not uploaded:
        print(f"\n1. Your browser opens GitHub's new-release page and a folder with the exe opens.")
        print(f"2. Tag: v{v}  -  drag DharaBota.exe in  -  tick 'Set as the latest release'  -  Publish release.")
        webbrowser.open(f"https://github.com/{slug}/releases/new?tag=v{v}&title=Dhara%20Bota%20{v}")
        try:
            os.startfile(os.path.dirname(exe))
        except (AttributeError, OSError):
            pass
        if ask("\nType done once it's published (anything else stops here, nothing is pushed)", "").lower() != "done":
            sys.exit(f"\nStopped before pushing. Once v{v} is uploaded on GitHub, run this again and it will just push.")
    git_publish(root, auto_message(root, f"release {v}") + (f" ({notes})" if notes else ""))
    print(f"\nDONE. Helper {v} is out and the website is updated. Friends get the update within about 6 hours (or on restart).")
    return v


def publish_cmd(args):
    """The one command: works out what you changed and does the right thing, with no questions about versions."""
    root = git_root()
    ignore_build_files(root)
    changed = out(["git", "status", "--short"], root)
    helper_changed = load_release().get("_agent_src") != src_hash()
    if not changed and not helper_changed:
        print("Nothing new since the last publish.")
        return
    print("Changed files:\n" + (changed or "(none)") + "\n")
    if helper_changed:
        ship(root, args.notes if args.notes is not None else ask("What's new for friends? One line, or just Enter to skip", ""))
    else:
        git_publish(root, auto_message(root))
        print("\nPushed. The website is live with it in about a minute. (The helper didn't change, so friends need nothing.)")


def build_cmd(args):
    """Just builds dist\\DharaBota.exe on your PC for testing. Publishes nothing."""
    exe = build_exe()
    print(f"\nBuilt {exe}")


def main():
    ap = argparse.ArgumentParser(description="Dhara Bota: one-click publishing and update signing")
    sub = ap.add_subparsers(dest="cmd")
    k = sub.add_parser("keygen", help="one time: make your signing key and put the public key into agent.py")
    k.add_argument("--force", action="store_true")
    p = sub.add_parser("publish", help="(default) push website changes; if agent.py changed, also release a new helper")
    p.add_argument("--notes", help="what's new, shown to friends in the update prompt")
    sub.add_parser("build", help="build dist\\DharaBota.exe for local testing only")
    s = sub.add_parser("sign", help="advanced: sign an already built exe and write release.json")
    s.add_argument("exe")
    s.add_argument("--url", required=True, help="direct https download link of the uploaded exe")
    s.add_argument("--version", help="defaults to VERSION in agent.py")
    s.add_argument("--notes", help="short text shown in the update prompt")
    a = ap.parse_args(sys.argv[1:] or ["publish"])
    {"keygen": keygen, "publish": publish_cmd, "build": build_cmd, "sign": sign_cmd}[a.cmd](a)


if __name__ == "__main__":
    main()
