"""Dhara Bota release tool: signs a new helper exe so friends' helpers can update themselves safely.

Only YOU run this, on your own PC. It needs no extra packages.

  One time:          python release.py keygen
                     (makes your secret signing key and writes the matching public key into agent.py)

  Every release:     1. bump VERSION in agent.py, build the exe (friends' build: ALLOW_PICKING = False, --onefile)
                     2. upload the exe to a GitHub release (public repo) and copy the file's download link
                     3. python release.py sign dist\\DharaBota.exe --url <that link>
                     4. commit + push release.json  ->  Vercel redeploys, helpers see the update within ~6 hours

The secret key lives in your user folder (never in the project, so it can't be pushed to GitHub by accident).
Back it up. Without it you can't publish updates, and friends would need a new exe sent by hand once.
"""
import argparse, base64, hashlib, json, os, re, sys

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


FRIENDS_DIR = os.path.join(HERE, "build_friends")


def prepare(args):
    """Makes build_friends/agent.py: your agent.py with agent picking switched off. Your own agent.py is not touched."""
    src = open(AGENT, encoding="utf-8").read()
    if re.search(r'^UPDATE_PUBKEY\s*=\s*""', src, re.M):
        sys.exit("UPDATE_PUBKEY in agent.py is empty. Run first:  python release.py keygen")
    out, n = re.subn(r"^ALLOW_PICKING\s*=\s*True\b", "ALLOW_PICKING = False", src, count=1, flags=re.M)
    if not re.search(r"^ALLOW_PICKING = False\b", out, re.M):
        sys.exit("Could not find the ALLOW_PICKING line in agent.py")
    os.makedirs(FRIENDS_DIR, exist_ok=True)
    with open(os.path.join(FRIENDS_DIR, "agent.py"), "w", encoding="utf-8") as f:
        f.write(out)
    print(f"Friends' copy ready (agent picking removed), version {agent_value('VERSION')}")


def sign_cmd(args):
    seed = load_seed()
    version = args.version or agent_value("VERSION")
    if not version or not re.fullmatch(r"\d+(\.\d+){1,3}", version):
        sys.exit("Could not read VERSION from agent.py. Pass it:  --version 1.3.0")
    if not args.url.startswith("https://"):
        sys.exit("--url must be an https:// link straight to the exe")
    built = os.path.join(FRIENDS_DIR, "agent.py")
    built_from_prepare = os.path.exists(built) and re.search(r"^ALLOW_PICKING = False\b", open(built, encoding="utf-8").read(), re.M)
    if args.channel == "friends" and agent_value("ALLOW_PICKING") == "True" and not built_from_prepare:
        print("WARNING: agent.py has ALLOW_PICKING = True right now. Only continue if this exe was BUILT with it False.")
        if input("Type yes to continue: ").strip().lower() != "yes":
            sys.exit("Stopped.")
    data = open(args.exe, "rb").read()
    m = dict(version=version, url=args.url, sha256=hashlib.sha256(data).hexdigest(), size=len(data), notes=args.notes or "")
    m["sig"] = base64.b64encode(sign(seed, release_message(args.channel, m))).decode()
    assert verify(public_key(seed), release_message(args.channel, m), base64.b64decode(m["sig"]))
    pub = agent_value("UPDATE_PUBKEY")
    if pub and pub != base64.b64encode(public_key(seed)).decode():
        print("WARNING: agent.py's UPDATE_PUBKEY is not your current key. Helpers built with it will refuse this update.")
    try:
        rel = json.load(open(RELEASE_JSON))
    except (OSError, ValueError):
        rel = {}
    rel[args.channel] = m
    with open(RELEASE_JSON, "w") as f:
        json.dump(rel, f, indent=2)
        f.write("\n")
    print(f"Signed {os.path.basename(args.exe)} v{version} for '{args.channel}' ({len(data) / 2**20:.1f} MB).")
    print(f"Updated {RELEASE_JSON}. Make sure the exe is already uploaded at the link, then commit + push release.json.")


def main():
    ap = argparse.ArgumentParser(description="Sign Dhara Bota helper releases")
    sub = ap.add_subparsers(dest="cmd", required=True)
    k = sub.add_parser("keygen", help="one time: make your signing key and put the public key into agent.py")
    k.add_argument("--force", action="store_true")
    sub.add_parser("prepare", help="make build_friends/agent.py with agent picking off (used by release_friends.bat)")
    s = sub.add_parser("sign", help="sign a built exe and write release.json")
    s.add_argument("exe")
    s.add_argument("--url", required=True, help="direct https download link of the uploaded exe")
    s.add_argument("--channel", default="friends", choices=["friends", "owner"])
    s.add_argument("--version", help="defaults to VERSION in agent.py")
    s.add_argument("--notes", help="short text shown in the update prompt")
    a = ap.parse_args()
    {"keygen": keygen, "prepare": prepare, "sign": sign_cmd}[a.cmd](a)


if __name__ == "__main__":
    main()
