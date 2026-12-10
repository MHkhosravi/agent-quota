"""Offline tests for setup_agy_collector.py. Uses only temp dirs: no root, no useradd,
no systemctl, no login, no real keyring. Run: python3 test_setup_agy_collector.py -v"""

import importlib.util
import json
import os
import pwd
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parents[1] / "scripts"


def load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


S = load(HERE / "setup_agy_collector.py", "setup_agy_collector")
UID, GID = os.getuid(), os.getgid()


def good(now=None, **over):
    now = time.time() if now is None else now
    doc = {
        "provider": "agy",
        "observed_at": now - 5,
        "windows": [
            {
                "group": "Gemini",
                "minutes": 300,
                "remaining": 80.0,
                "resets_at": int(now) + 600,
            }
        ],
    }
    doc.update(over)
    return doc


class VerifyOutputTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.path = self.dir / "usage.json"

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, doc, mode=0o640, raw=None):
        self.path.write_text(raw if raw is not None else json.dumps(doc))
        os.chmod(self.path, mode)

    def check(self, uid=UID, gid=GID):
        return S.verify_output(self.path, time.time(), uid, gid)

    def test_good(self):
        self.write(good())
        self.assertIsNone(self.check())

    def test_weekly_window_ok(self):
        self.write(good(windows=[{"group": "g", "minutes": 10080, "remaining": 0}]))
        self.assertIsNone(self.check())

    def test_missing(self):
        self.assertIn("not created", self.check())

    def test_symlink(self):
        self.write(good())
        link = self.dir / "link.json"
        link.symlink_to(self.path)
        self.assertIn("symlink", S.verify_output(link, time.time(), UID, GID))

    def test_mode_0600_rejected(self):
        self.write(good(), mode=0o600)
        self.assertIn("0640", self.check())

    def test_mode_0644_rejected(self):
        self.write(good(), mode=0o644)
        self.assertIn("0640", self.check())

    def test_wrong_owner(self):
        self.write(good())
        self.assertIn("owner", self.check(uid=UID + 12345))

    def test_wrong_group(self):
        self.write(good())
        self.assertIn("group", self.check(gid=GID + 12345))

    def test_invalid_json(self):
        self.write(None, raw="{nope")
        self.assertIn("valid JSON", self.check())

    def test_list_rejected(self):
        self.write([good()])
        self.assertIn("not a JSON object", self.check())

    def test_empty_dict_rejected(self):
        self.write({})
        self.assertIn("wrong provider", self.check())

    def test_unreadable(self):
        if os.geteuid() == 0:
            self.skipTest("root can read anything")
        self.write(good(), mode=0o000)
        self.assertIn("unreadable", self.check())


class PayloadTests(unittest.TestCase):
    def c(self, doc, now=None):
        return S.check_quota_payload(doc, time.time() if now is None else now)

    def test_wrong_provider(self):
        for p in ("codex", "claude", None, 5):
            self.assertIn("provider", self.c(good(provider=p)))

    def test_missing_observed(self):
        d = good()
        del d["observed_at"]
        self.assertIn("observed_at", self.c(d))

    def test_observed_types(self):
        for v in ("2026-01-01T00:00:00Z", True, None, float("nan"), float("inf")):
            self.assertIn("observed_at", self.c(good(observed_at=v)))

    def test_stale(self):
        now = time.time()
        self.assertIn("stale", self.c(good(observed_at=now - 601), now))
        self.assertIsNone(self.c(good(observed_at=now - 599), now))

    def test_future(self):
        now = time.time()
        self.assertIn("future", self.c(good(observed_at=now + 61), now))
        self.assertIsNone(self.c(good(observed_at=now + 30), now))

    def test_windows_not_list(self):
        for w in (None, {}, "x"):
            self.assertIn("windows", self.c(good(windows=w)))

    def test_no_valid_window(self):
        bad = [
            {"group": "g", "minutes": 300, "remaining": 100.5},
            {"group": "g", "minutes": 300, "remaining": -0.1},
            {"group": "g", "minutes": 300, "remaining": True},
            {"group": "g", "minutes": 300, "remaining": "50"},
            {"group": "g", "minutes": 300, "remaining": float("nan")},
            {"group": "g", "minutes": 60, "remaining": 50},
            {"group": "g", "minutes": True, "remaining": 50},
            {"group": "", "minutes": 300, "remaining": 50},
            {"group": 7, "minutes": 300, "remaining": 50},
            {"group": "g", "minutes": 300, "remaining": 50, "resets_at": "soon"},
            "not-a-dict",
        ]
        for w in bad:
            self.assertIn("no valid", self.c(good(windows=[w])), w)
        self.assertIn("no valid", self.c(good(windows=[])))

    def test_one_valid_among_invalid(self):
        ws = [
            {"group": "g", "minutes": 7, "remaining": 1},
            {"group": "ok", "minutes": 10080, "remaining": 100, "resets_at": None},
        ]
        self.assertIsNone(self.c(good(windows=ws)))


HELPER_TEXT_POISON = {
    "HOME": "/var/lib/agent-quota/agy2",
    "USER": "svc",
    "LANG": "C.UTF-8",
    "LC_ALL": "C",
    "TERM": "xterm",
    "PATH": "/home/primary/bin:/usr/bin",
    "XDG_CONFIG_HOME": "/home/primary/.config",
    "XDG_DATA_HOME": "/home/primary/.local/share",
    "XDG_CACHE_HOME": "/home/primary/.cache",
    "XDG_STATE_HOME": "/home/primary/.local/state",
    "XDG_RUNTIME_DIR": "/run/user/1000",
    "LD_LIBRARY_PATH": "/evil",
    "PYTHONHOME": "/evil",
    "PYTHONPATH": "/evil",
    "AGY_ADC_AUTH": "true",
    "AGY_ACCOUNT": "primary",
    "GEMINI_API_KEY": "SECRET-KEY",
    "GOOGLE_APPLICATION_CREDENTIALS": "/home/primary/c.json",
    "GOOGLE_CLOUD_QUOTA_PROJECT": "proj",
    "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:1",
    "ANTIGRAVITY_CSRF_TOKEN": "tok",
    "ANTIGRAVITY_SIDECAR_UI_TOKEN": "tok",
    "ANTIGRAVITY_CONFIG_REL_DIR": "x",
    "DISPLAY": ":0",
    "WAYLAND_DISPLAY": "w",
    "DBUS_SESSION_BUS_ADDRESS": "unix:path=/tmp/dbus-private",
    "DBUS_STARTER_ADDRESS": "x",
    "DBUS_SESSION_BUS_PID": "1",
    "SSH_AUTH_SOCK": "/s",
    "SSL_CERT_FILE": "/c",
}


class HelperTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = os.path.realpath(self.tmp.name)
        text = S.render_helper(Path("/repo/src"), service_home=Path(self.home))
        self.hp = Path(self.home) / "helper.py"
        self.hp.write_text(text)
        self.H = load(self.hp, "agy2_helper")

    def tearDown(self):
        self.tmp.cleanup()

    def env(self, **over):
        e = dict(HELPER_TEXT_POISON)
        e["HOME"] = self.home
        e.update(over)
        return self.H.build_env(e, self.home, self.H.PATH_ENV, self.H.PYTHONPATH_ENV)

    def test_generated_helper_compiles_and_constants_are_repr(self):
        compile(self.hp.read_text(), "h", "exec")
        self.assertEqual(self.H.SERVICE_HOME, self.home)
        self.assertEqual(self.H.PYTHONPATH_ENV, "/repo/src")
        self.assertEqual(self.H.PATH_ENV, f"{self.home}/bin:/usr/bin:/bin")

    def test_hostile_values_stay_inert(self):
        evil = Path("/r/s\"; rm -rf /; echo 'x")
        text = S.render_helper(evil)
        compile(text, "h", "exec")
        ns = {}
        code = compile(
            text.replace('if __name__ == "__main__":', "if False:"), "h", "exec"
        )
        exec(code, ns)  # noqa: S102 - exercise the locally generated helper
        self.assertEqual(ns["PYTHONPATH_ENV"], str(evil))

    def test_dropped_variables(self):
        env = self.env()
        for k in (
            "LD_LIBRARY_PATH",
            "PYTHONHOME",
            "AGY_ADC_AUTH",
            "AGY_ACCOUNT",
            "GEMINI_API_KEY",
            "GOOGLE_APPLICATION_CREDENTIALS",
            "GOOGLE_CLOUD_QUOTA_PROJECT",
            "DISPLAY",
            "WAYLAND_DISPLAY",
            "DBUS_STARTER_ADDRESS",
            "DBUS_SESSION_BUS_PID",
            "SSH_AUTH_SOCK",
            "SSL_CERT_FILE",
        ):
            self.assertNotIn(k, env, k)
        self.assertFalse([k for k in env if k.startswith("ANTIGRAVITY_")])
        self.assertFalse([k for k in env if k.startswith("AGY_")])

    def test_values_replaced_not_inherited(self):
        env = self.env()
        self.assertEqual(env["PYTHONPATH"], "/repo/src")
        self.assertEqual(env["PATH"], f"{self.home}/bin:/usr/bin:/bin")
        self.assertEqual(env["XDG_CONFIG_HOME"], self.home + "/.config")
        self.assertEqual(env["XDG_DATA_HOME"], self.home + "/.local/share")
        self.assertEqual(env["XDG_CACHE_HOME"], self.home + "/.cache")
        self.assertEqual(env["XDG_STATE_HOME"], self.home + "/.local/state")
        self.assertEqual(env["XDG_RUNTIME_DIR"], self.home + "/.run")
        for k, v in env.items():
            self.assertNotIn("/home/primary", v, k)
            self.assertNotIn("SECRET", v, k)

    def test_only_private_bus_and_home_preserved(self):
        env = self.env()
        self.assertEqual(env["DBUS_SESSION_BUS_ADDRESS"], "unix:path=/tmp/dbus-private")
        self.assertEqual(env["HOME"], self.home)  # passed through, not reassigned
        self.assertEqual(env["LC_ALL"], "C")
        allowed = {
            "HOME",
            "USER",
            "LANG",
            "LC_ALL",
            "TERM",
            "PATH",
            "PYTHONPATH",
            "XDG_CONFIG_HOME",
            "XDG_DATA_HOME",
            "XDG_CACHE_HOME",
            "XDG_STATE_HOME",
            "XDG_RUNTIME_DIR",
            "DBUS_SESSION_BUS_ADDRESS",
        }
        self.assertEqual(set(env) - allowed, set())

    def test_runtime_dir_inside_home_is_kept(self):
        rt = self.home + "/custom-run"
        os.mkdir(rt)
        self.assertEqual(self.env(XDG_RUNTIME_DIR=rt)["XDG_RUNTIME_DIR"], rt)

    def test_runtime_dir_escape_via_symlink_replaced(self):
        link = Path(self.home) / "lnk"
        link.symlink_to("/tmp")
        self.assertEqual(
            self.env(XDG_RUNTIME_DIR=str(link))["XDG_RUNTIME_DIR"], self.home + "/.run"
        )

    def test_login_session_bus_refused(self):
        with self.assertRaises(ValueError):
            self.env(DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/1000/bus")

    def test_missing_bus_or_home_refused(self):
        e = dict(HELPER_TEXT_POISON, HOME=self.home)
        e.pop("DBUS_SESSION_BUS_ADDRESS")
        with self.assertRaises(ValueError):
            self.H.build_env(e, self.home, "p", "q")
        e = dict(HELPER_TEXT_POISON)
        e.pop("HOME")
        with self.assertRaises(ValueError):
            self.H.build_env(e, self.home, "p", "q")

    def test_extra_overrides_and_ssh_marker(self):
        env = self.H.build_env(
            dict(HELPER_TEXT_POISON, HOME=self.home),
            self.home,
            "p",
            "q",
            {"SSH_CONNECTION": "a b c d"},
        )
        self.assertEqual(env["SSH_CONNECTION"], "a b c d")
        self.assertNotIn("DISPLAY", env)

    def test_prepare_dirs_private_0700(self):
        env = self.env()
        # ensure_private_dir/die use geteuid ownership; all dirs are ours in the temp home
        self.H.prepare_dirs(env, self.home)
        for rel in (
            ".config",
            ".local",
            ".local/share",
            ".local/state",
            ".cache",
            ".run",
        ):
            st = os.lstat(os.path.join(self.home, rel))
            self.assertEqual(stat.S_IMODE(st.st_mode), 0o700, rel)

    def test_prepare_dirs_tightens_loose_and_rejects_symlink(self):
        os.mkdir(self.home + "/.config", 0o755)
        os.chmod(self.home + "/.config", 0o755)
        self.H.ensure_private_dir(self.home + "/.config")
        self.assertEqual(stat.S_IMODE(os.lstat(self.home + "/.config").st_mode), 0o700)
        os.symlink("/tmp", self.home + "/.cache")
        with self.assertRaises(SystemExit):
            self.H.ensure_private_dir(self.home + "/.cache")

    def test_helper_refuses_root_or_wrong_identity(self):
        r = subprocess.run(
            [sys.executable, str(self.hp), "--once"],
            capture_output=True,
            text=True,
            env={"PATH": "/usr/bin", "HOME": self.home, "GEMINI_API_KEY": "SECRET-KEY"},
            check=False,
        )
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn("SECRET-KEY", r.stdout + r.stderr)


class ServiceUserTests(unittest.TestCase):
    D = SimpleNamespace(pw_uid=1000, pw_gid=1000, pw_name="me")

    def u(self, uid=990, gid=990, home="/var/lib/agent-quota/agy2"):
        return SimpleNamespace(pw_uid=uid, pw_gid=gid, pw_dir=home)

    def test_ok(self):
        self.assertEqual(S.service_user_problems(self.u(), self.D), [])

    def test_uid_zero(self):
        self.assertTrue(
            any("UID 0" in p for p in S.service_user_problems(self.u(uid=0), self.D))
        )

    def test_alias_of_desktop_uid(self):
        p = S.service_user_problems(self.u(uid=1000), self.D)
        self.assertTrue(any("shares UID" in x for x in p))

    def test_primary_group_is_desktop_group(self):
        p = S.service_user_problems(self.u(gid=1000), self.D)
        self.assertTrue(any("desktop user's group" in x for x in p))

    def test_wrong_home(self):
        p = S.service_user_problems(self.u(home="/home/x"), self.D)
        self.assertTrue(any("expected" in x for x in p))


class FileSafetyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(os.path.realpath(self.tmp.name))
        self.ctx = S.Ctx(False)

    def tearDown(self):
        self.tmp.cleanup()

    def test_write_atomic_roundtrip_and_idempotent(self):
        dest = self.d / "f"
        S.write_atomic(self.ctx, dest, b"hi", 0o644, UID, GID, "t", parent_owner=UID)
        self.assertEqual(dest.read_bytes(), b"hi")
        self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o644)
        ino = dest.stat().st_ino
        S.write_atomic(self.ctx, dest, b"hi", 0o644, UID, GID, "t", parent_owner=UID)
        self.assertEqual(dest.stat().st_ino, ino)  # untouched when identical

    def test_write_atomic_refuses_symlink_dest(self):
        victim = self.d / "victim"
        victim.write_text("keep")
        link = self.d / "lnk"
        link.symlink_to(victim)
        with self.assertRaises(S.SetupError):
            S.write_atomic(self.ctx, link, b"x", 0o644, UID, GID, "t", parent_owner=UID)
        self.assertEqual(victim.read_text(), "keep")

    def test_write_atomic_refuses_symlink_parent(self):
        real = self.d / "real"
        real.mkdir()
        (self.d / "pl").symlink_to(real)
        with self.assertRaises(S.SetupError):
            S.write_atomic(
                self.ctx,
                self.d / "pl" / "f",
                b"x",
                0o644,
                UID,
                GID,
                "t",
                parent_owner=UID,
            )

    def test_dry_run_writes_nothing(self):
        dest = self.d / "nope"
        S.write_atomic(S.Ctx(True), dest, b"x", 0o644, UID, GID, "t")
        S.ensure_dir(S.Ctx(True), self.d / "newdir", 0o700, UID, GID, "d")
        self.assertFalse(dest.exists() or (self.d / "newdir").exists())

    def test_ensure_dir_refuses_symlink(self):
        (self.d / "t").mkdir()
        (self.d / "s").symlink_to(self.d / "t")
        with self.assertRaises(S.SetupError):
            S.ensure_dir(self.ctx, self.d / "s", 0o700, UID, GID, "d")

    def test_ensure_dir_sets_setgid_mode(self):
        S.ensure_dir(self.ctx, self.d / "q", 0o2750, UID, GID, "q")
        self.assertEqual(stat.S_IMODE((self.d / "q").stat().st_mode), 0o2750)

    def test_agy_source_checks(self):
        desktop = SimpleNamespace(pw_uid=UID)
        elf = self.d / "agy"
        elf.write_bytes(b"\x7fELF" + b"\0" * 64)
        os.chmod(elf, 0o755)
        S.open_agy_source(elf, desktop).close()
        txt = self.d / "script"
        txt.write_bytes(b"#!/bin/sh\n")
        os.chmod(txt, 0o755)
        with self.assertRaises(S.SetupError):
            S.open_agy_source(txt, desktop)
        os.chmod(elf, 0o777)
        with self.assertRaises(S.SetupError):
            S.open_agy_source(elf, desktop)
        os.chmod(elf, 0o644)
        with self.assertRaises(S.SetupError):
            S.open_agy_source(elf, desktop)

    def test_copy_agy_dry_run_copies_nothing(self):
        S.copy_agy(
            S.Ctx(True),
            self.d / "x",
            SimpleNamespace(pw_uid=UID),
            self.d / "dest",
            UID,
            GID,
        )
        self.assertFalse((self.d / "dest").exists())

    def test_copy_agy_real_copy_and_idempotent(self):
        desktop = SimpleNamespace(pw_uid=UID)
        src = self.d / "agy"
        src.write_bytes(b"\x7fELF" + b"A" * 1000)
        os.chmod(src, 0o755)
        (self.d / "bin").mkdir(mode=0o755)
        dest = self.d / "bin" / "agy"
        S.copy_agy(self.ctx, src, desktop, dest, UID, GID)
        self.assertEqual(dest.read_bytes(), src.read_bytes())
        self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o755)
        ino = dest.stat().st_ino
        S.copy_agy(self.ctx, src, desktop, dest, UID, GID)
        self.assertEqual(dest.stat().st_ino, ino)


class SecretLifecycleTests(unittest.TestCase):
    """Collector-local keyring-unlock secret (temp dirs only; values never printed)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = os.path.realpath(self.tmp.name)  # mkdtemp => 0700, owned by us
        self.hp = Path(self.home) / "helper.py"
        self.hp.write_text(
            S.render_helper(Path("/repo/src"), service_home=Path(self.home))
        )
        self.H = load(self.hp, "agy2_helper_secret")
        self.path = self.H.SECRET_PATH

    def tearDown(self):
        self.tmp.cleanup()

    def test_secret_path_under_home(self):
        self.assertEqual(self.path, self.home + "/.keyring-unlock")

    def test_created_once_0600_nonempty_hex_and_reused(self):
        a = self.H.load_or_create_secret(self.path, self.home)
        st = os.lstat(self.path)
        self.assertEqual(stat.S_IMODE(st.st_mode), 0o600)
        self.assertEqual(st.st_uid, os.geteuid())
        self.assertEqual(len(a), 64)
        self.assertTrue(set(a) <= set(b"0123456789abcdef"))
        self.assertEqual(Path(self.path).read_bytes(), a)
        b = self.H.load_or_create_secret(self.path, self.home)
        self.assertEqual(a, b)  # preserved, not regenerated
        self.assertEqual(os.lstat(self.path).st_ino, st.st_ino)

    def test_distinct_across_homes(self):
        with tempfile.TemporaryDirectory() as other:
            a = self.H.load_or_create_secret(self.path, self.home)
            b = self.H.load_or_create_secret(other + "/s", os.path.realpath(other))
            self.assertNotEqual(a, b)

    def test_rejects_symlink(self):
        victim = Path(self.home) / "victim"
        victim.write_text("keep")
        os.symlink(victim, self.path)
        with self.assertRaises(SystemExit):
            self.H.load_or_create_secret(self.path, self.home)
        self.assertEqual(victim.read_text(), "keep")

    def test_rejects_broad_permissions_without_changing_them(self):
        for mode in (0o644, 0o660, 0o604, 0o400, 0o700):
            Path(self.path).write_bytes(b"a" * 64)
            os.chmod(self.path, mode)
            with self.assertRaises(SystemExit):
                self.H.load_or_create_secret(self.path, self.home)
            self.assertEqual(stat.S_IMODE(os.lstat(self.path).st_mode), mode)
            os.unlink(self.path)

    def test_rejects_non_regular_and_hardlinked(self):
        os.mkdir(self.path, 0o700)
        with self.assertRaises(SystemExit):
            self.H.load_or_create_secret(self.path, self.home)
        os.rmdir(self.path)
        Path(self.path).write_bytes(b"a" * 64)
        os.chmod(self.path, 0o600)
        os.link(self.path, self.home + "/other-link")
        with self.assertRaises(SystemExit):
            self.H.load_or_create_secret(self.path, self.home)

    def test_rejects_malformed_and_never_overwrites(self):
        for bad in (b"", b"short", b"A" * 64, b"a" * 63 + b"\n", b"a" * 65, b"g" * 64):
            Path(self.path).write_bytes(bad)
            os.chmod(self.path, 0o600)
            with self.assertRaises(SystemExit):
                self.H.load_or_create_secret(self.path, self.home)
            self.assertEqual(Path(self.path).read_bytes(), bad)  # preserved
            os.unlink(self.path)

    def test_rejects_non_private_home(self):
        os.chmod(self.home, 0o755)
        try:
            with self.assertRaises(SystemExit):
                self.H.load_or_create_secret(self.path, self.home)
            self.assertFalse(os.path.lexists(self.path))
        finally:
            os.chmod(self.home, 0o700)

    def test_rejects_symlinked_home(self):
        link = self.home + "-link"
        os.symlink(self.home, link)
        try:
            with self.assertRaises(SystemExit):
                self.H.load_or_create_secret(link + "/.keyring-unlock", link)
        finally:
            os.unlink(link)

    def test_secret_only_on_stdin_never_argv_env_or_output(self):
        captured = {}
        orig = self.H.subprocess.run

        def fake_run(argv, **kw):
            captured.update(argv=argv, kw=kw)
            return SimpleNamespace(returncode=0)

        self.H.subprocess.run = fake_run
        old = dict(os.environ)
        os.environ.update(
            {"HOME": self.home, "DBUS_SESSION_BUS_ADDRESS": "unix:path=/tmp/x"}
        )
        try:
            import contextlib
            import io

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                self.H.start_keyring()
        finally:
            self.H.subprocess.run = orig
            os.environ.clear()
            os.environ.update(old)
        secret = Path(self.path).read_bytes()
        self.assertEqual(captured["kw"]["input"], secret)
        self.assertGreater(len(captured["kw"]["input"]), 0)
        self.assertEqual(
            captured["argv"], [self.H.KEYRING_BIN, "--components=secrets", "--unlock"]
        )
        text = secret.decode()
        self.assertFalse(any(text in a for a in captured["argv"]))
        self.assertFalse(any(text in v for v in captured["kw"]["env"].values()))
        self.assertNotIn(text, buf.getvalue())
        self.assertNotIn("--start", captured["argv"])

    def test_failure_message_does_not_leak_secret(self):
        import contextlib
        import io

        orig = self.H.subprocess.run
        self.H.subprocess.run = lambda argv, **kw: SimpleNamespace(returncode=3)
        old = dict(os.environ)
        os.environ.update(
            {"HOME": self.home, "DBUS_SESSION_BUS_ADDRESS": "unix:path=/tmp/x"}
        )
        out, err = io.StringIO(), io.StringIO()
        try:
            with (
                contextlib.redirect_stdout(out),
                contextlib.redirect_stderr(err),
                self.assertRaises(SystemExit) as raised,
            ):
                self.H.start_keyring()
        finally:
            self.H.subprocess.run = orig
            os.environ.clear()
            os.environ.update(old)
        secret = Path(self.path).read_bytes().decode()
        self.assertEqual(len(secret), 64)
        for text in (out.getvalue(), err.getvalue(), str(raised.exception.code)):
            self.assertNotIn(secret, text)

    def test_helper_has_no_empty_password_bootstrap(self):
        text = self.hp.read_text()
        self.assertNotIn('input=b""', text)
        self.assertNotIn('"--start"', text)


class OwnershipIdempotenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(os.path.realpath(self.tmp.name))
        self.ctx = S.Ctx(False)

    def tearDown(self):
        self.tmp.cleanup()

    def test_write_atomic_does_not_skip_on_wrong_owner(self):
        class Rec(S.Ctx):
            msgs: list

            def say(self, m):
                self.msgs.append(m)

        dest = self.d / "f"
        S.write_atomic(self.ctx, dest, b"hi", 0o644, UID, GID, "t", parent_owner=UID)
        rec = Rec(False)
        rec.msgs = []
        try:  # expected owner differs: skip must not be taken (chown then fails non-root)
            S.write_atomic(
                rec, dest, b"hi", 0o644, UID + 4242, GID, "t", parent_owner=UID
            )
        except OSError:
            pass
        self.assertFalse([m for m in rec.msgs if "up to date" in m])
        self.assertTrue([m for m in rec.msgs if m.startswith("write ")])
        self.assertEqual(dest.read_bytes(), b"hi")
        self.assertFalse([p for p in self.d.iterdir() if p.name.startswith(".f.new")])

    def test_write_atomic_does_not_skip_on_wrong_gid_or_mode(self):
        dest = self.d / "f"
        S.write_atomic(self.ctx, dest, b"hi", 0o644, UID, GID, "t", parent_owner=UID)
        ino = dest.stat().st_ino
        S.write_atomic(self.ctx, dest, b"hi", 0o600, UID, GID, "t", parent_owner=UID)
        self.assertNotEqual(dest.stat().st_ino, ino)  # mode differs -> rewritten
        self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o600)

    def test_write_atomic_does_not_skip_on_gid_mismatch_alone(self):
        class Rec(S.Ctx):
            msgs: list

            def say(self, m):
                self.msgs.append(m)

        dest = self.d / "f"
        S.write_atomic(self.ctx, dest, b"hi", 0o644, UID, GID, "t", parent_owner=UID)
        rec = Rec(False)
        rec.msgs = []
        try:  # same content, mode and owner; only the group differs
            S.write_atomic(
                rec, dest, b"hi", 0o644, UID, GID + 4242, "t", parent_owner=UID
            )
        except OSError:
            pass  # a non-root fchown to a foreign group fails after the skip check
        self.assertFalse([m for m in rec.msgs if "up to date" in m])
        self.assertTrue([m for m in rec.msgs if m.startswith("write ")])

    def test_write_atomic_skips_only_when_owner_gid_mode_and_content_match(self):
        dest = self.d / "f"
        S.write_atomic(self.ctx, dest, b"hi", 0o644, UID, GID, "t", parent_owner=UID)
        ino = dest.stat().st_ino
        S.write_atomic(self.ctx, dest, b"hi", 0o644, UID, GID, "t", parent_owner=UID)
        self.assertEqual(dest.stat().st_ino, ino)

    def test_copy_agy_rewrites_on_wrong_owner_and_keeps_symlink_guard(self):
        desktop = SimpleNamespace(pw_uid=UID)
        src = self.d / "agy"
        src.write_bytes(b"\x7fELF" + b"A" * 100)
        os.chmod(src, 0o755)
        (self.d / "bin").mkdir(mode=0o755)
        dest = self.d / "bin" / "agy"
        S.copy_agy(self.ctx, src, desktop, dest, UID, GID)
        ino = dest.stat().st_ino

        class Rec(S.Ctx):
            def say(self, m):
                self.msgs.append(m)

        rec = Rec(False)
        rec.msgs = []
        if os.geteuid() != 0:
            # Root could really chown the copy to the foreign UID, which would make
            # the later "up to date" assertions meaningless.
            try:  # wrong expected owner: must not be treated as identical/up to date
                S.copy_agy(rec, src, desktop, dest, UID + 4242, GID)
            except (OSError, S.SetupError):
                pass
            self.assertFalse([m for m in rec.msgs if "up to date" in m])
            rec.msgs = []
        S.copy_agy(rec, src, desktop, dest, UID, GID)  # correct owner: skipped
        self.assertTrue([m for m in rec.msgs if "up to date" in m])
        self.assertEqual(dest.stat().st_ino, ino)
        dest2 = self.d / "bin" / "link"
        dest2.symlink_to(dest)
        with self.assertRaises(S.SetupError):
            S.copy_agy(self.ctx, src, desktop, dest2, UID, GID)


class CollectorHardeningTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(os.path.realpath(self.tmp.name))
        self.ctx = S.Ctx(False)

    def tearDown(self):
        self.tmp.cleanup()

    def test_ensure_dir_changes_the_checked_directory_not_a_swapped_path(self):
        target = self.d / "svc"
        target.mkdir(mode=0o755)
        victim = self.d / "victim"
        victim.mkdir(mode=0o755)
        real_lstat = S.lstat_or_none

        def swap_after_check(p):
            st = real_lstat(p)
            if p == target:  # replace the path with a symlink after the lstat check
                target.rename(self.d / "moved")
                target.symlink_to(victim)
            return st

        S.lstat_or_none = swap_after_check
        try:
            with self.assertRaises(S.SetupError):
                S.ensure_dir(self.ctx, target, 0o700, UID, GID, "d")
        finally:
            S.lstat_or_none = real_lstat
        self.assertEqual(stat.S_IMODE(victim.stat().st_mode), 0o755)

    def test_ensure_dir_tightens_an_existing_directory(self):
        target = self.d / "svc"
        target.mkdir(mode=0o755)
        S.ensure_dir(self.ctx, target, 0o700, UID, GID, "d")
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o700)

    def test_fifo_agy_source_is_rejected_without_blocking(self):
        fifo = self.d / "agy"
        os.mkfifo(fifo, 0o755)
        started = time.monotonic()
        with self.assertRaises(S.SetupError):
            S.open_agy_source(fifo, SimpleNamespace(pw_uid=UID))
        self.assertLess(time.monotonic() - started, 2)

    def test_collector_sources_are_staged_outside_the_checkout(self):
        src = self.d / "repo" / "src"
        (src / "agent_quota").mkdir(parents=True)
        (src / "agent_quota" / "__init__.py").write_text("")
        (src / "agent_quota" / "collector.py").write_text("X = 1\n")
        (src / "agent_quota" / "notes.txt").write_text("skip")
        lib = self.d / "lib"
        S.stage_collector(self.ctx, src, lib, UID, GID)
        staged = lib / "agent_quota"
        self.assertEqual(
            sorted(p.name for p in staged.iterdir()), ["__init__.py", "collector.py"]
        )
        self.assertEqual((staged / "collector.py").read_text(), "X = 1\n")
        self.assertEqual(stat.S_IMODE((staged / "collector.py").stat().st_mode), 0o644)
        self.assertEqual(stat.S_IMODE(staged.stat().st_mode), 0o755)

    def test_staging_rejects_symlinked_sources(self):
        src = self.d / "repo" / "src"
        (src / "agent_quota").mkdir(parents=True)
        outside = self.d / "outside.py"
        outside.write_text("SECRET = 1\n")
        (src / "agent_quota" / "evil.py").symlink_to(outside)
        with self.assertRaises(S.SetupError):
            S.stage_collector(self.ctx, src, self.d / "lib", UID, GID)

    def test_default_checkout_is_the_scripts_parent(self):
        self.assertEqual(S.DEFAULT_REPO, HERE.parent)

    def test_setup_restarts_the_watcher_after_verification(self):
        text = (HERE / "setup_agy_collector.py").read_text()
        self.assertNotIn('"enable", "--now"', text)
        enable = text.index('"/usr/bin/systemctl", "enable", UNIT_NAME')
        restart = text.index('"/usr/bin/systemctl", "restart", UNIT_NAME')
        self.assertLess(text.index("verify_output(OUTPUT"), enable)
        self.assertLess(enable, restart)


class RenderTests(unittest.TestCase):
    def test_unit_contents(self):
        u = S.render_unit(Path("/repo/src"))
        for needle in (
            "User=agent-quota-agy2",
            "Group=agent-quota-agy2",
            "UMask=0077",
            "Restart=on-failure",
            "RestartSec=30",
            "WorkingDirectory=/var/lib/agent-quota/agy2",
            (
                "ExecStart=/usr/bin/dbus-run-session -- /usr/bin/python3 "
                "/usr/local/libexec/agent-quota-agy2.py"
            ),
            'Environment="PATH=/var/lib/agent-quota/agy2/bin:/usr/bin:/bin"',
            'Environment="PYTHONPATH=/repo/src"',
        ):
            self.assertIn(needle, u)
        self.assertNotIn("HOME=", u)

    def test_default_helper_compiles(self):
        compile(S.render_helper(Path("/repo/src")), "helper", "exec")

    def test_dry_run_cli_has_keyring_notice_and_no_writes(self):
        r = subprocess.run(
            [
                sys.executable,
                str(HERE / "setup_agy_collector.py"),
                "--desktop-user",
                pwd.getpwuid(os.getuid()).pw_name,
                "--dry-run",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("random local secret", r.stdout)
        self.assertIn("NOT your OS or Google password", r.stdout)
        i = r.stdout.index("random local secret")
        j = r.stdout.index("--login")
        self.assertLess(i, j)  # keyring explanation precedes the login command


if __name__ == "__main__":
    unittest.main()
