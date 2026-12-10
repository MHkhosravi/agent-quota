from agent_quota.quota import Snapshot

NOW = 1_800_000_000


def test_copilot_preserves_reported_remaining_percentage_and_credit_units():
    from agent_quota.quota import parse_copilot

    snapshot = parse_copilot(
        {
            "quotaSnapshots": {
                "premium_interactions": {
                    "entitlementRequests": 200,
                    "usedRequests": 30,
                    "remainingPercentage": 84.9,
                    "tokenBasedBilling": True,
                    "hasQuota": True,
                    "resetDate": "2027-01-01T00:00:00Z",
                },
                "chat": {"isUnlimitedEntitlement": True, "entitlementRequests": 0},
            }
        },
        NOW,
    )
    assert snapshot.provider == "copilot"
    (balance,) = snapshot.balances
    assert (balance.label, balance.used, balance.limit, balance.unit) == (
        "Plan AI credits",
        30,
        200,
        "credits",
    )
    assert balance.remaining_percent == 84.9
    assert balance.resets_at == 1798761600


def test_copilot_legacy_requests_and_unlimited_are_not_confused_with_exhaustion():
    from agent_quota.quota import parse_copilot

    snapshot = parse_copilot(
        {
            "quotaSnapshots": {
                "premium_interactions": {
                    "entitlementRequests": 300,
                    "usedRequests": 12,
                    "tokenBasedBilling": False,
                    "remainingPercentage": 96,
                    "resetDate": "2027-01-01",
                }
            }
        },
        NOW,
    )
    assert snapshot.balances[0].unit == "requests"
    assert snapshot.balances[0].reset_date == "2027-01-01"
    unlimited = parse_copilot(
        {
            "quotaSnapshots": {
                "premium_interactions": {
                    "isUnlimitedEntitlement": True,
                    "entitlementRequests": -1,
                }
            }
        },
        NOW,
    )
    assert not unlimited.balances
    assert unlimited.notices == ("Premium requests: Unlimited",)
    assert not parse_copilot({}, NOW).balances


def test_balance_metadata_survives_normalized_cache(tmp_path):
    import json
    from dataclasses import asdict

    from agent_quota.quota import CreditBalance
    from agent_quota.state import read_snapshot_file

    snapshot = Snapshot(
        "copilot",
        NOW,
        (),
        balances=(
            CreditBalance(
                "Plan AI credits",
                30,
                200,
                unit="credits",
                remaining_percent=84.9,
                resets_at=1798761600,
            ),
        ),
        notices=("Reported by Copilot",),
    )
    path = tmp_path / "copilot.json"
    path.write_text(json.dumps(asdict(snapshot)))
    assert read_snapshot_file(path, "copilot") == snapshot
