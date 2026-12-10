import json
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path

from agent_quota.quota import CreditBalance, Snapshot, Window, parse_kiro_usage
from agent_quota.state import read_snapshot_file

NOW = 1_800_000_000


def report(credits="Credits (0.00 of 1000 covered in plan), 0.0%", reset="2027-01-01"):
    return (
        f"Estimated Usage | resets on {reset} | KIRO STUDENT\n{credits}\n"
        "Manage your plan at https://app.kiro.dev/account/usage\n"
    )


class Model(unittest.TestCase):
    def test_balance(self):
        b = CreditBalance("Plan credits", 3.0, 10.0)
        self.assertEqual((b.remaining, b.unit, b.reset_date), (7.0, "credits", None))
        self.assertEqual(CreditBalance("x", 12, 10).remaining, 0)

    def test_snapshot_compat(self):
        s = Snapshot("kiro", NOW, (), None, ())
        self.assertEqual(s.balances, ())
        self.assertEqual(Snapshot("copilot", NOW, ()).provider, "copilot")
        w = Window("g", 300, 50.0, NOW + 5)
        self.assertTrue(Snapshot("claude", NOW, (w,)).is_stale(int(NOW) + 10, w))
        self.assertTrue(Snapshot("claude", NOW, ()).is_stale(int(NOW) + 600))


class Kiro(unittest.TestCase):
    def test_native(self):
        s = parse_kiro_usage(report(), NOW)
        self.assertEqual((s.provider, s.observed_at, s.windows), ("kiro", NOW, ()))
        self.assertEqual(
            s.balances, (CreditBalance("Plan credits", 0.0, 1000.0, "2027-01-01"),)
        )

    def test_values(self):
        for text, used, limit in [
            ("Credits (12.34 of 1,000.5 covered in plan), 1.2%", 12.34, 1000.5),
            ("Credits (1,234 of 5,000 covered in plan), 24%", 1234.0, 5000.0),
            ("Credits (5 of 0 covered in plan), 0%", 5.0, 0.0),
            ("Credits (1200 of 1000 covered in plan), 120%", 1200.0, 1000.0),
        ]:
            with self.subTest(text):
                (b,) = parse_kiro_usage(report(text), NOW).balances
                self.assertEqual((b.used, b.limit), (used, limit))

    def test_ansi(self):
        text = "\x1b[1mEstimated Usage\x1b[0m | resets on \x1b[32m2027-01-01\x1b[0m\n"
        text += "Credits (\x1b[1m2.5\x1b[0m of 50 covered in plan), 5%\n"
        (b,) = parse_kiro_usage(text, NOW).balances
        self.assertEqual((b.used, b.limit, b.reset_date), (2.5, 50.0, "2027-01-01"))

    def test_no_or_bad_reset(self):
        for r in ("2027-13-45", "tomorrow"):
            (b,) = parse_kiro_usage(report(reset=r), NOW).balances
            self.assertIsNone(b.reset_date)
        text = "Credits (1 of 10 covered in plan), 10%"
        self.assertIsNone(parse_kiro_usage(text, NOW).balances[0].reset_date)

    def test_ignores_unrelated(self):
        text = report() + "Bonus credits: 3 of 9 expire in 5 days\nOverages $0.00\n"
        self.assertEqual(len(parse_kiro_usage(text, NOW).balances), 1)

    def test_unknown(self):
        for text in (
            "",
            "garbage",
            "Credits (abc of 10 covered in plan)",
            "Credits (1 of covered in plan)",
            "Credits (-1 of 10 covered in plan)",
            "Credits (nan of 10 covered in plan)",
            "Credits (1 of inf covered in plan)",
            "Credits (1e999 of 10 covered in plan)",
            "Credits (1 of 10 covered in plan)\nCredits (2 of 20 covered in plan)",
        ):
            with self.subTest(text):
                s = parse_kiro_usage(text, NOW)
                self.assertEqual((s.provider, s.balances), ("kiro", ()))


class Roundtrip(unittest.TestCase):
    def read(self, data, provider="kiro"):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "s.json"
            p.write_text(json.dumps(data))
            return read_snapshot_file(p, provider)

    def base(self, **bal):
        row = {
            "label": "Plan credits",
            "used": 1.5,
            "limit": 10,
            "reset_date": "2027-01-01",
            "unit": "credits",
        }
        row.update(bal)
        return {
            "provider": "kiro",
            "observed_at": NOW,
            "windows": [],
            "balances": [row],
        }

    def test_roundtrip(self):
        s = parse_kiro_usage(report(), NOW)
        r = self.read(asdict(s))
        self.assertEqual(r, s)
        r = self.read(
            asdict(
                Snapshot(
                    "copilot",
                    NOW,
                    (),
                    balances=(CreditBalance("Premium", 3, 300, None, "requests"),),
                )
            ),
            "copilot",
        )
        self.assertEqual(r.balances[0].unit, "requests")

    def test_balance_only_valid_and_old_cache(self):
        self.assertEqual(len(self.read(self.base()).balances), 1)
        old = {
            "provider": "claude",
            "observed_at": NOW,
            "windows": [
                {"group": "g", "minutes": 300, "remaining": 50, "resets_at": None}
            ],
        }
        self.assertEqual(self.read(old, "claude").balances, ())
        self.assertIsNone(
            self.read({"provider": "kiro", "observed_at": NOW, "windows": []})
        )

    def test_invalid_rows_dropped(self):
        bad = [
            {"used": True},
            {"limit": False},
            {"used": float("nan")},
            {"limit": float("inf")},
            {"used": -1},
            {"limit": -5},
            {"used": "1"},
            {"unit": "tokens"},
            {"unit": None},
            {"label": ""},
            {"label": 3},
            {"reset_date": "2027-02-30"},
            {"reset_date": "2027-01-01T00:00:00Z"},
            {"reset_date": 5},
            {"reset_date": "01/01/2027"},
        ]
        for b in bad:
            with self.subTest(b):
                self.assertIsNone(self.read(self.base(**b)))

    def test_oversized_numbers_rejected(self):
        for field in ("used", "limit"):
            for value in (10**1000, -(10**1000), 10**400):
                with self.subTest(field=field, value=value):
                    self.assertIsNone(self.read(self.base(**{field: value})))

    def test_provider_validation_retained(self):
        self.assertIsNone(self.read(self.base(), "copilot"))

    def test_mixed_rows_keep_valid(self):
        d = self.base()
        d["balances"].append({"label": "", "used": 1, "limit": 2, "unit": "credits"})
        self.assertEqual(len(self.read(d).balances), 1)


if __name__ == "__main__":
    unittest.main()
