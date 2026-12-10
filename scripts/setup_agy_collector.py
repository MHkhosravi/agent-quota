#!/usr/bin/env python3
"""Set up a dedicated Linux-user collector for a SECOND Antigravity (agy) account.

Run in your own terminal:   sudo python3 setup_agy_collector.py --desktop-user YOU
Preview with no changes:    python3 setup_agy_collector.py --desktop-user YOU --dry-run

What it creates (deterministic names, nothing else is touched):
  user/group   agent-quota-agy2         system user, locked password, home 0700
  home         /var/lib/agent-quota/agy2   (private; holds the NATIVE agy login + keyring)
  binary       <home>/bin/agy           copy of the installed agy executable only (0755)
  helper       /usr/local/libexec/agent-quota-agy2.py   (root-owned 0755)
  collector    /usr/local/lib/agent-quota-agy2/agent_quota/   (root-owned copy of the
               app's Python sources; the service never imports from your checkout)
  unit         /etc/systemd/system/agent-quota-agy2.service
  shared dir   /var/lib/agent-quota/quotas/agy2   (owner service user, group = your
               primary group, mode 2750); the only thing the desktop user can read:
               usage.json (normalized quota numbers, mode 0640, no credentials)

Your own agy login, keyring, D-Bus session, groups and app settings are never modified.
Standard library only, Python >= 3.12.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import pwd
import re
import shlex
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

SERVICE_USER = "agent-quota-agy2"
STATE_ROOT = Path("/var/lib/agent-quota")
SERVICE_HOME = STATE_ROOT / "agy2"
QUOTA_ROOT = STATE_ROOT / "quotas"
QUOTA_DIR = QUOTA_ROOT / "agy2"
OUTPUT = QUOTA_DIR / "usage.json"
HELPER_PATH = Path("/usr/local/libexec/agent-quota-agy2.py")
UNIT_NAME = "agent-quota-agy2.service"
UNIT_PATH = Path("/etc/systemd/system") / UNIT_NAME
COLLECTOR_LIB = Path("/usr/local/lib/agent-quota-agy2")
DEFAULT_REPO = Path(__file__).resolve().parents[1]
SYSTEM_PYTHON = "/usr/bin/python3"
DBUS_RUN_SESSION = "/usr/bin/dbus-run-session"
KEYRING_BIN = "/usr/bin/gnome-keyring-daemon"
SAFE_PATH_RE = re.compile(
    r"^/[A-Za-z0-9_./+@-]+$"
)  # no spaces/quotes: used inside the unit

# --------------------------------------------------------------------------
# Helper script installed to /usr/local/libexec. Constants are injected with
# repr() (no shell interpolation, no format-string expansion of user values).
# --------------------------------------------------------------------------
HELPER_TEMPLATE = r'''#!/usr/bin/python3
"""agent-quota-agy2 helper. Must run as the dedicated service user inside a PRIVATE
dbus-run-session. Never reads or prints credentials; the keyring password is empty
and is passed on stdin only (never in argv, environment, or logs)."""
import os
import pwd
import secrets
import stat
import subprocess
import sys
import tempfile

SERVICE_USER = __SERVICE_USER__
SERVICE_HOME = __SERVICE_HOME__
AGY = __AGY__
PYTHON = __PYTHON__
KEYRING_BIN = __KEYRING_BIN__
OUTPUT = __OUTPUT__
SECRET_PATH = __SECRET_PATH__
PATH_ENV = __PATH_ENV__
PYTHONPATH_ENV = __PYTHONPATH_ENV__


def die(msg, code=2):
    print("agent-quota-agy2: " + msg, file=sys.stderr)
    raise SystemExit(code)


def check_identity():
    if os.geteuid() == 0:
        die("refusing to run as root")
    pw = pwd.getpwuid(os.geteuid())
    if pw.pw_name != SERVICE_USER or pw.pw_dir != SERVICE_HOME:
        die("must run as %s with home %s" % (SERVICE_USER, SERVICE_HOME))
    # HOME is NOT set here; it must come from systemd User= or runuser -u.
    if os.environ.get("HOME") != SERVICE_HOME:
        die("HOME is %r, expected %r; run via systemd or 'runuser -u %s'"
            % (os.environ.get("HOME"), SERVICE_HOME, SERVICE_USER))
    if not os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        die("no private D-Bus session; start via 'dbus-run-session -- python3 helper'")


# Only these inherited variables survive into children (strict allowlist). Everything
# else (XDG_*, LD_LIBRARY_PATH, PYTHONHOME, AGY_*, ANTIGRAVITY_*, GEMINI_API_KEY,
# GOOGLE_*, other DBUS_*, DISPLAY, ...) is dropped. HOME is passed through unchanged
# (it comes from runuser/systemd) and is never reassigned here.
KEEP_ENV = frozenset(("HOME", "USER", "LOGNAME", "LANG", "LANGUAGE", "TERM",
                      "COLORTERM", "TZ"))


def build_env(environ, home, path_env, pythonpath, extra=None):
    env = {k: v for k, v in environ.items() if k in KEEP_ENV or k.startswith("LC_")}
    if "HOME" not in env:
        raise ValueError("HOME is not set (expected from runuser/systemd)")
    bus = environ.get("DBUS_SESSION_BUS_ADDRESS", "")
    if not bus:
        raise ValueError("no private D-Bus session address")
    if "/run/user/" in bus:
        raise ValueError("D-Bus address looks like a login-session bus; refusing")
    env["DBUS_SESSION_BUS_ADDRESS"] = bus
    env["PATH"] = path_env
    env["PYTHONPATH"] = pythonpath
    env["XDG_CONFIG_HOME"] = home + "/.config"
    env["XDG_DATA_HOME"] = home + "/.local/share"
    env["XDG_CACHE_HOME"] = home + "/.cache"
    env["XDG_STATE_HOME"] = home + "/.local/state"
    rt = environ.get("XDG_RUNTIME_DIR", "")
    real = os.path.realpath(rt) if rt else ""
    if not real or not (real == home or real.startswith(home + os.sep)):
        rt = home + "/.run"
    env["XDG_RUNTIME_DIR"] = rt
    if extra:
        env.update(extra)
    return env


def ensure_private_dir(path):
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) \
            or st.st_uid != os.geteuid():
        die("unsafe directory (symlink/not a dir/wrong owner): " + path)
    if stat.S_IMODE(st.st_mode) & 0o077:
        os.chmod(path, 0o700)


def prepare_dirs(env, home):
    for rel in (".config", ".local", ".local/share", ".local/state", ".cache"):
        ensure_private_dir(os.path.join(home, rel))
    ensure_private_dir(env["XDG_RUNTIME_DIR"])


def child_env(extra=None):
    try:
        env = build_env(os.environ, SERVICE_HOME, PATH_ENV, PYTHONPATH_ENV, extra)
    except ValueError as e:
        die(str(e))
    prepare_dirs(env, SERVICE_HOME)
    return env


def load_or_create_secret(path, home):
    """Return the collector-local keyring-unlock secret (ASCII hex bytes), creating it
    once with O_EXCL|O_NOFOLLOW at mode 0600. An existing secret is preserved; an unsafe
    one (symlink, wrong type/owner/mode/link count, malformed) is rejected, never
    replaced. The value is never put in argv, env or logs."""
    hst = os.lstat(home)
    if stat.S_ISLNK(hst.st_mode) or not stat.S_ISDIR(hst.st_mode) \
            or hst.st_uid != os.geteuid() or stat.S_IMODE(hst.st_mode) & 0o077:
        die("service home is not a private directory: " + home)
    new = None
    for _ in range(2):
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            if new is not None:
                die("keyring secret vanished during creation")
            new = secrets.token_hex(32).encode("ascii")
            try:
                wfd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                              0o600)
            except FileExistsError:
                new = None
                continue  # lost a race: read the winner's file
            with os.fdopen(wfd, "wb") as f:
                f.write(new)
                f.flush()
                os.fsync(f.fileno())
            return new
        except OSError:
            die("keyring secret path is unsafe (symlink?): " + path)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() \
                or stat.S_IMODE(st.st_mode) != 0o600 or st.st_nlink != 1:
            os.close(fd)
            die("keyring secret has unsafe type/owner/mode: " + path)
        with os.fdopen(fd, "rb") as f:
            data = f.read(257)
        if len(data) != 64 or any(c not in b"0123456789abcdef" for c in data):
            die("keyring secret is malformed; not replacing it automatically: " + path)
        return data
    die("could not obtain keyring secret")


def start_keyring():
    """Start the native Secret Service in this private D-Bus session and unlock the
    login keyring (creating it on first run) with the collector-local secret, passed on
    stdin only. An EMPTY password does not create the default collection (live pilot),
    so a random nonempty secret is used."""
    env = child_env()
    secret = load_or_create_secret(SECRET_PATH, SERVICE_HOME)
    with tempfile.TemporaryFile() as err:
        r = subprocess.run(
            [KEYRING_BIN, "--components=secrets", "--unlock"],
            input=secret, stdout=subprocess.DEVNULL, stderr=err,
            env=env, timeout=60, check=False,
        )
        if r.returncode != 0:
            err.seek(0)
            tail = err.read()[-400:].decode("utf-8", "replace")
            die("gnome-keyring-daemon failed (%d): %s" % (r.returncode, tail))


def collect_argv(watch):
    argv = [PYTHON, "-m", "agent_quota", "collect", "agy", "--output", OUTPUT,
            "--group-readable"]
    if watch:
        argv.append("--watch")
    return argv


def main(argv):
    check_identity()
    mode = argv[1] if len(argv) > 1 else ""
    if mode == "--login":
        start_keyring()
        env = child_env({"SSH_CONNECTION": "127.0.0.1 40000 127.0.0.1 22"})
        print("Sign in to the SECOND Google account (browser URL + manual code).")
        print("When signed in, type /exit. Do NOT send any model prompt.")
        return subprocess.call([AGY], env=env, cwd=SERVICE_HOME)
    if mode == "--once":
        start_keyring()
        return subprocess.call(collect_argv(False), env=child_env(), cwd=SERVICE_HOME)
    if mode == "":
        start_keyring()
        a = collect_argv(True)
        os.execve(a[0], a, child_env())
    die("usage: %s [--login | --once]" % argv[0])


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
'''


def render_helper(repo_src: Path, service_home: Path = SERVICE_HOME) -> str:
    consts = {
        "__SERVICE_USER__": SERVICE_USER,
        "__SERVICE_HOME__": str(service_home),
        "__AGY__": str(service_home / "bin" / "agy"),
        "__PYTHON__": SYSTEM_PYTHON,
        "__KEYRING_BIN__": KEYRING_BIN,
        "__OUTPUT__": str(OUTPUT),
        "__SECRET_PATH__": str(service_home / ".keyring-unlock"),
        "__PATH_ENV__": f"{service_home}/bin:/usr/bin:/bin",
        "__PYTHONPATH_ENV__": str(repo_src),
    }
    text = HELPER_TEMPLATE
    for k, v in consts.items():
        text = text.replace(k, repr(v))
    return text


def render_unit(repo_src: Path) -> str:
    return f"""[Unit]
Description=Agent Quota collector for the second Antigravity account
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User={SERVICE_USER}
Group={SERVICE_USER}
WorkingDirectory={SERVICE_HOME}
UMask=0077
Environment="PATH={SERVICE_HOME}/bin:/usr/bin:/bin"
Environment="PYTHONPATH={repo_src}"
ExecStart={DBUS_RUN_SESSION} -- {SYSTEM_PYTHON} {HELPER_PATH}
Restart=on-failure
RestartSec=30

[Install]
WantedBy=multi-user.target
"""


# --------------------------------------------------------------------------
def own(uid: int, gid: int) -> str:
    return f"{SERVICE_USER if uid == -1 else uid}:{SERVICE_USER if gid == -1 else gid}"


class SetupError(Exception):
    pass


class Ctx:
    def __init__(self, dry: bool):
        self.dry = dry
        self.warnings: list[str] = []

    def say(self, msg: str) -> None:
        print(("[plan] " if self.dry else "[do]   ") + msg)

    def run(
        self, argv: list[str], check: bool = True, **kw
    ) -> subprocess.CompletedProcess | None:
        self.say(shlex.join(argv))
        if self.dry:
            return None
        r = subprocess.run(argv, check=False, **kw)
        if check and r.returncode != 0:
            raise SetupError(f"command failed ({r.returncode}): {shlex.join(argv)}")
        return r


def lstat_or_none(p: Path):
    try:
        return os.lstat(p)
    except FileNotFoundError:
        return None


def require_plain_dir(p: Path, what: str, owner: int | None = None) -> None:
    st = lstat_or_none(p)
    if st is None:
        raise SetupError(f"{what} {p} does not exist")
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise SetupError(f"{what} {p} is a symlink or not a directory; refusing")
    if owner is not None and st.st_uid != owner:
        raise SetupError(f"{what} {p} not owned by uid {owner}; refusing")


def ensure_dir(
    ctx: Ctx,
    p: Path,
    mode: int,
    uid: int,
    gid: int,
    what: str,
    adopt_owner: bool = True,
) -> None:
    """Create dir if missing; if present require a real directory (no symlink) and
    (when not adopt_owner) the expected owner; then set mode/owner.

    Ownership and mode are checked and changed through one O_NOFOLLOW directory
    descriptor, so a path swapped after the check cannot redirect root's changes."""
    try:
        st = lstat_or_none(p)
    except PermissionError:
        if not ctx.dry:
            raise
        ctx.say(
            f"ensure {p} mode {mode:04o} owner {own(uid, gid)} (needs root to inspect)"
        )
        return
    created = st is None
    if created:
        ctx.say(f"mkdir {p} mode {mode:04o} owner {own(uid, gid)}")
        if ctx.dry:
            return
        os.mkdir(p, 0o700)
    elif stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise SetupError(f"{what} {p} is a symlink or not a directory; refusing")
    elif ctx.dry:
        if not adopt_owner and st.st_uid != uid:
            raise SetupError(
                f"{what} {p} owned by uid {st.st_uid}, expected {uid}; refusing"
            )
        if (stat.S_IMODE(st.st_mode), st.st_uid, st.st_gid) != (mode, uid, gid):
            ctx.say(f"chown/chmod {p} -> {own(uid, gid)} {mode:04o}")
        return
    try:
        fd = os.open(p, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as e:
        raise SetupError(f"{what} {p} is a symlink or not a directory; refusing") from e
    try:
        st = os.fstat(fd)
        if not created and not adopt_owner and st.st_uid != uid:
            raise SetupError(
                f"{what} {p} owned by uid {st.st_uid}, expected {uid}; refusing"
            )
        if (stat.S_IMODE(st.st_mode), st.st_uid, st.st_gid) != (mode, uid, gid):
            if not created:
                ctx.say(f"chown/chmod {p} -> {own(uid, gid)} {mode:04o}")
            os.fchown(fd, uid, gid)
            os.fchmod(fd, mode)
    finally:
        os.close(fd)


def write_atomic(
    ctx: Ctx,
    dest: Path,
    data: bytes,
    mode: int,
    uid: int,
    gid: int,
    what: str,
    parent_owner: int | None = 0,
) -> None:
    st = lstat_or_none(dest)
    if st is not None and (stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode)):
        raise SetupError(f"{what} destination {dest} is a symlink/non-file; refusing")
    if st is not None:
        try:
            if (
                hashlib.sha256(dest.read_bytes()).digest()
                == hashlib.sha256(data).digest()
                and stat.S_IMODE(st.st_mode) == mode
                and st.st_uid == uid
                and st.st_gid == gid
            ):
                ctx.say(f"{what}: {dest} already up to date")
                return
        except PermissionError:
            pass
    ctx.say(f"write {what} -> {dest} ({len(data)} bytes, {mode:04o}, {own(uid, gid)})")
    if ctx.dry:
        return
    require_plain_dir(dest.parent, f"{what} parent", parent_owner)
    tmp = dest.parent / f".{dest.name}.new{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fchown(f.fileno(), uid, gid)
            os.fchmod(f.fileno(), mode)
        os.replace(tmp, dest)
    finally:
        if lstat_or_none(tmp) is not None:
            os.unlink(tmp)


def open_agy_source(src: Path, desktop: pwd.struct_passwd):
    """Open (and sanity-check) the agy executable for reading; caller closes it.
    Only a regular, non-group/world-writable ELF owned by root or the desktop user is
    accepted. No credential file is ever opened."""
    resolved = Path(os.path.realpath(src))
    # O_NONBLOCK: a FIFO must be rejected by the fstat check, not block the open.
    f = os.fdopen(os.open(resolved, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb")
    try:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise SetupError(f"{resolved} is not a regular file")
        if st.st_uid not in (0, desktop.pw_uid):
            raise SetupError(f"{resolved} owned by uid {st.st_uid}; refusing")
        if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise SetupError(f"{resolved} is group/world writable; refusing")
        if not st.st_mode & stat.S_IXUSR:
            raise SetupError(f"{resolved} is not executable")
        if f.read(4) != b"\x7fELF":
            raise SetupError(f"{resolved} is not an ELF executable (refusing to copy)")
        f.seek(0)
        return f
    except BaseException:
        f.close()
        raise


def sha256_of(f) -> str:
    h = hashlib.sha256()
    for chunk in iter(lambda: f.read(1 << 20), b""):
        h.update(chunk)
    f.seek(0)
    return h.hexdigest()


def copy_agy(ctx: Ctx, src: Path, desktop, dest: Path, uid: int, gid: int) -> None:
    """Copy ONLY the agy executable to dest (0755), atomically; skip if identical."""
    try:
        st = lstat_or_none(dest)
    except PermissionError:
        if not ctx.dry:
            raise
        st = None
    if st is not None and (stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode)):
        raise SetupError(f"agy destination {dest} is a symlink/non-file; refusing")
    if ctx.dry:
        ctx.say(
            f"copy executable {src} -> {dest} (0755, owner {SERVICE_USER}); skipped if identical"
        )
        return
    with open_agy_source(src, desktop) as f:
        if st is not None:
            fd = os.open(dest, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as d:
                st = os.fstat(d.fileno())
                if not stat.S_ISREG(st.st_mode):
                    raise SetupError(f"agy destination {dest} is not a regular file")
                if (
                    sha256_of(d) == sha256_of(f)
                    and stat.S_IMODE(st.st_mode) == 0o755
                    and st.st_uid == uid
                    and st.st_gid == gid
                ):
                    ctx.say(f"agy executable {dest} already up to date")
                    return
        ctx.say(f"copy executable {src} -> {dest}")
        require_plain_dir(dest.parent, "agy bin dir", uid)
        tmp = dest.parent / f".agy.new{os.getpid()}"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, "wb") as o:
                shutil.copyfileobj(f, o, 1 << 20)
                o.flush()
                os.fchown(o.fileno(), uid, gid)
                os.fchmod(o.fileno(), 0o755)
            os.replace(tmp, dest)
        finally:
            if lstat_or_none(tmp) is not None:
                os.unlink(tmp)


def service_user_problems(existing, desktop, home: Path = SERVICE_HOME) -> list[str]:
    """Reasons an already-existing service account is unacceptable (empty = fine)."""
    out = []
    if existing.pw_uid == 0:
        out.append("service user has UID 0; refusing")
    if existing.pw_uid == desktop.pw_uid:
        out.append(
            f"service user shares UID {existing.pw_uid} with the desktop user "
            "(an alias is not an independent account); refusing"
        )
    if existing.pw_gid == desktop.pw_gid:
        out.append(
            "service user's primary group is the desktop user's group; refusing "
            "(would broaden desktop group access)"
        )
    if existing.pw_dir != str(home):
        out.append(
            f"existing {SERVICE_USER} has home {existing.pw_dir}, expected {home}"
        )
    return out


def validate(ctx: Ctx, args) -> tuple[pwd.struct_passwd, Path, Path]:
    errors: list[str] = []

    def err(msg: str) -> None:
        errors.append(msg)

    if sys.version_info < (3, 12):  # noqa: UP036 - this is also a standalone system setup helper
        err(f"this script needs Python >= 3.12 (running {sys.version.split()[0]})")
    try:
        r = subprocess.run(
            [SYSTEM_PYTHON, "-c", "import sys;print(sys.version_info>=(3,12))"],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        if r.stdout.strip() != "True":
            err(f"{SYSTEM_PYTHON} is not Python >= 3.12")
    except OSError as e:
        err(f"cannot run {SYSTEM_PYTHON}: {e}")

    try:
        desktop = pwd.getpwnam(args.desktop_user)
    except KeyError:
        raise SetupError(f"desktop user {args.desktop_user!r} not found")
    if desktop.pw_uid == 0:
        err("desktop user must not be root")
    if desktop.pw_name == SERVICE_USER:
        err("desktop user must not be the service user")

    repo = Path(args.repo)
    repo_src = repo / "src"
    if not (repo_src / "agent_quota").is_dir():
        err(f"{repo_src}/agent_quota not found")
    for p in (COLLECTOR_LIB, SERVICE_HOME):
        if not SAFE_PATH_RE.match(str(p)):
            err(f"path {p} contains characters unsafe for the systemd unit")

    src = (
        Path(args.agy_path)
        if args.agy_path
        else Path(desktop.pw_dir) / ".local/bin/agy"
    )
    try:
        open_agy_source(src, desktop).close()
    except (OSError, SetupError) as e:
        err(f"agy source {src}: {e}")

    for b in (
        "/usr/sbin/useradd",
        "/usr/sbin/usermod",
        "/usr/sbin/runuser",
        "/usr/bin/systemctl",
        DBUS_RUN_SESSION,
        KEYRING_BIN,
    ):
        if not (Path(b).exists() or shutil.which(Path(b).name)):
            err(f"missing {b} (e.g. apt install gnome-keyring dbus util-linux)")

    try:
        existing = pwd.getpwnam(SERVICE_USER)
    except KeyError:
        existing = None
    if existing is not None:
        for problem in service_user_problems(existing, desktop):
            err(problem)
    elif lstat_or_none(SERVICE_HOME) is not None:
        err(
            f"{SERVICE_HOME} exists but user {SERVICE_USER} does not; refusing to adopt it"
        )
    for p in (
        STATE_ROOT,
        QUOTA_ROOT,
        QUOTA_DIR,
        SERVICE_HOME,
        OUTPUT,
        HELPER_PATH,
        UNIT_PATH,
        COLLECTOR_LIB,
        COLLECTOR_LIB / "agent_quota",
    ):
        st = lstat_or_none(p)
        if st is not None and stat.S_ISLNK(st.st_mode):
            err(f"{p} is a symlink; refusing")

    if errors:
        if not ctx.dry:
            raise SetupError("validation failed:\n  - " + "\n  - ".join(errors))
        for e in errors:
            print(f"[warn] {e}")
        ctx.warnings.extend(errors)
    return desktop, src, repo_src


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument(
        "--desktop-user",
        required=True,
        help="your normal login user (group of the shared quota directory)",
    )
    ap.add_argument(
        "--agy-path", help="override source agy binary (default: ~/.local/bin/agy)"
    )
    ap.add_argument(
        "--repo",
        default=str(DEFAULT_REPO),
        help="Agent Quota checkout to install the collector from "
        "(default: the checkout containing this script)",
    )
    ap.add_argument(
        "--dry-run", action="store_true", help="print the exact plan; write nothing"
    )
    args = ap.parse_args()
    ctx = Ctx(args.dry_run)

    if not ctx.dry and os.geteuid() != 0:
        print(
            "error: real mode needs root (use sudo), or pass --dry-run", file=sys.stderr
        )
        return 1
    try:
        return run_setup(ctx, args)
    except SetupError as e:
        print(
            f"\nERROR: {e}\nNo default sign-in, keyring, or desktop-user setting was changed "
            "by this helper. Fix the problem and re-run (it is idempotent).",
            file=sys.stderr,
        )
        return 1


def run_setup(ctx: Ctx, args) -> int:
    desktop, src, repo_src = validate(ctx, args)
    gid = desktop.pw_gid
    print(f"desktop user: {desktop.pw_name} (uid {desktop.pw_uid}, primary gid {gid})")
    print(f"agy source:   {src}\nrepo src:     {repo_src}\n")

    # 1. parents (root-owned, traversable)
    ensure_dir(ctx, STATE_ROOT, 0o755, 0, 0, "state root")
    ensure_dir(ctx, QUOTA_ROOT, 0o755, 0, 0, "quota root")

    # 2. service user (create only when missing)
    try:
        svc = pwd.getpwnam(SERVICE_USER)
        ctx.say(f"user {SERVICE_USER} already exists (uid {svc.pw_uid}); not modified")
    except KeyError:
        svc = None
        ctx.run(
            [
                "/usr/sbin/useradd",
                "--system",
                "--create-home",
                "--user-group",
                "--home-dir",
                str(SERVICE_HOME),
                "--shell",
                "/bin/bash",
                "--comment",
                "Agent Quota second agy account",
                SERVICE_USER,
            ]
        )
        ctx.run(["/usr/sbin/usermod", "--lock", SERVICE_USER])  # locked password
        if not ctx.dry:
            svc = pwd.getpwnam(SERVICE_USER)
    if ctx.dry and svc is None:
        suid = sgid = -1
    else:
        if svc is None:
            raise SetupError("The collector user was not created")
        suid, sgid = svc.pw_uid, svc.pw_gid
        problems = service_user_problems(svc, desktop)
        if problems:
            raise SetupError("service user mismatch: " + "; ".join(problems))

    # 3. private home + bin + copied executable only
    ensure_dir(ctx, SERVICE_HOME, 0o700, suid, sgid, "service home", adopt_owner=False)
    ensure_dir(
        ctx, SERVICE_HOME / "bin", 0o755, suid, sgid, "service bin", adopt_owner=False
    )
    agy_dest = SERVICE_HOME / "bin" / "agy"
    copy_agy(ctx, src, desktop, agy_dest, suid, sgid)

    # 4. shared normalized-quota directory (only thing shared)
    ensure_dir(ctx, QUOTA_DIR, 0o2750, suid, gid, "quota dir")

    # 5. root-owned collector sources, helper + unit
    stage_collector(ctx, repo_src)
    require_libexec(ctx)
    write_atomic(
        ctx, HELPER_PATH, render_helper(COLLECTOR_LIB).encode(), 0o755, 0, 0, "helper"
    )
    write_atomic(
        ctx,
        UNIT_PATH,
        render_unit(COLLECTOR_LIB).encode(),
        0o644,
        0,
        0,
        "systemd unit",
    )
    ctx.run(["/usr/bin/systemctl", "daemon-reload"])

    # 6. interactive native OAuth as the service user, private D-Bus + keyring
    login = [
        "/usr/sbin/runuser",
        "-u",
        SERVICE_USER,
        "--",
        DBUS_RUN_SESSION,
        "--",
        SYSTEM_PYTHON,
        str(HELPER_PATH),
        "--login",
    ]
    print("\n==================================================================")
    print("NEXT: sign in to the SECOND Google account in the Antigravity CLI.")
    print("Open the printed URL in a browser, paste the code back, then type")
    print("/exit once authenticated. Do NOT send any model prompt.")
    print("Your primary agy login and keyring are not touched.")
    print()
    print("About the keyring: this account uses a PRIVATE native GNOME keyring that is")
    print(
        "unlocked unattended with a random local secret generated once by this collector"
    )
    print(
        f"({SERVICE_HOME}/.keyring-unlock, mode 0600). It is NOT your OS or Google password"
    )
    print(
        "and nobody types it. The secret and the keyring credentials are protected only by"
    )
    print(
        f"the dedicated OS user's permissions: home {SERVICE_HOME} is mode 0700, owned by"
    )
    print(
        f"{SERVICE_USER}. Only normalized quota numbers are shared with the desktop user."
    )
    print("==================================================================")
    ctx.run(login)

    # 7. verify one collection before enabling the service
    once = [
        "/usr/sbin/runuser",
        "-u",
        SERVICE_USER,
        "--",
        DBUS_RUN_SESSION,
        "--",
        SYSTEM_PYTHON,
        str(HELPER_PATH),
        "--once",
    ]
    ctx.say("verify: one collection must create valid JSON at " + str(OUTPUT))
    r = ctx.run(once, check=False)
    if not ctx.dry:
        problem = None
        if r is None or r.returncode != 0:
            problem = "one-shot collection failed"
        else:
            problem = verify_output(OUTPUT, time.time(), suid, gid)
        if problem:
            raise SetupError(
                f"{problem}. The service was NOT enabled or started. "
                f"You can re-run this helper to retry sign-in."
            )
    # `enable --now` would leave an already-running watcher on its old configuration.
    ctx.run(["/usr/bin/systemctl", "enable", UNIT_NAME])
    ctx.run(["/usr/bin/systemctl", "restart", UNIT_NAME])

    if ctx.dry:
        print(
            "\nDry run complete: nothing was written. Remaining unverified items are listed "
            "in the header comments of this script."
        )
    else:
        print(
            f"\nDone. Quota file: {OUTPUT}\nTell the maintainer sign-in succeeded so the "
            "quota file can be attached to the app. Check: systemctl status "
            + UNIT_NAME
        )
    return 0


def read_source_file(path: Path) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise SetupError(f"collector source {path} is not a regular file")
        return f.read()


def stage_collector(
    ctx: Ctx, repo_src: Path, lib: Path = COLLECTOR_LIB, uid: int = 0, gid: int = 0
) -> None:
    """Copy the app's Python sources to a root-owned directory for the service.

    The service user then cannot run code from a desktop-writable checkout."""
    package = repo_src / "agent_quota"
    try:
        sources = sorted(
            entry for entry in package.iterdir() if entry.name.endswith(".py")
        )
    except OSError as e:
        raise SetupError(f"cannot list collector sources in {package}: {e}") from e
    if not sources:
        raise SetupError(f"no collector sources found in {package}")
    ensure_dir(ctx, lib, 0o755, uid, gid, "collector dir")
    ensure_dir(ctx, lib / "agent_quota", 0o755, uid, gid, "collector package")
    for source in sources:
        try:
            data = read_source_file(source)
        except OSError as e:
            raise SetupError(f"cannot read collector source {source}: {e}") from e
        write_atomic(
            ctx,
            lib / "agent_quota" / source.name,
            data,
            0o644,
            uid,
            gid,
            "collector source",
            parent_owner=uid,
        )


def require_libexec(ctx: Ctx) -> None:
    d = HELPER_PATH.parent
    st = lstat_or_none(d)
    if st is None:
        ensure_dir(ctx, d, 0o755, 0, 0, "libexec dir")
    elif stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise SetupError(f"{d} is a symlink or not a directory; refusing")


MAX_AGE_S = 600  # matches the app's STALE_SECONDS
MAX_FUTURE_S = 60
FIVE_HOURS, WEEK = 300, 10080


def _num(v) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return float(v) if math.isfinite(v) else None


def check_quota_payload(doc, now: float) -> str | None:
    """Return a failure reason, or None if doc is a fresh normalized agy snapshot."""
    if not isinstance(doc, dict):
        return "output is not a JSON object"
    if doc.get("provider") != "agy":
        return f"wrong provider {doc.get('provider')!r} (expected 'agy')"
    observed = _num(doc.get("observed_at"))
    if observed is None:
        return "observed_at missing or not a number"
    if observed > now + MAX_FUTURE_S:
        return "observed_at is in the future"
    if now - observed > MAX_AGE_S:
        return f"output is stale ({int(now - observed)}s old, limit {MAX_AGE_S}s)"
    windows = doc.get("windows")
    if not isinstance(windows, list):
        return "windows missing or not a list"
    for w in windows:
        if not isinstance(w, dict):
            continue
        remaining = _num(w.get("remaining"))
        group = w.get("group")
        resets = w.get("resets_at")
        if (
            w.get("minutes") in (FIVE_HOURS, WEEK)
            and not isinstance(w.get("minutes"), bool)
            and remaining is not None
            and 0 <= remaining <= 100
            and isinstance(group, str)
            and group.strip()
            and (resets is None or _num(resets) is not None)
        ):
            return None
    return (
        "no valid 5h/weekly window (needs minutes 300|10080, remaining 0..100, group)"
    )


def verify_output(path: Path, now: float, svc_uid: int, desktop_gid: int) -> str | None:
    """Failure reason or None. Checks file type, owner, group, exact 0640, then content."""
    st = lstat_or_none(path)
    if st is None:
        return f"{path} was not created"
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return f"{path} is a symlink or not a regular file"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as f:
            st = os.fstat(f.fileno())
            raw = f.read(2_000_000)
    except OSError as e:
        return f"{path} is unreadable ({e.strerror})"
    if st.st_uid != svc_uid:
        return f"{path} owner uid {st.st_uid}, expected service uid {svc_uid}"
    if st.st_gid != desktop_gid:
        return (
            f"{path} group gid {st.st_gid}, expected desktop primary gid {desktop_gid}"
        )
    if stat.S_IMODE(st.st_mode) != 0o640:
        return f"{path} mode {stat.S_IMODE(st.st_mode):04o}, expected exactly 0640"
    try:
        doc = json.loads(raw)
    except ValueError as e:
        return f"{path} is not valid JSON ({e})"
    return check_quota_payload(doc, now)


if __name__ == "__main__":
    raise SystemExit(main())
