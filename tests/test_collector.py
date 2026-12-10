import json

import pytest

from agent_quota.providers import ProviderError
from agent_quota.state import read_snapshot_file


def test_collector_exports_normalized_quota_only_and_preserves_last_good_file(
    tmp_path, monkeypatch
):
    from agent_quota import collector

    output = tmp_path / "quota.json"
    monkeypatch.setattr(
        collector,
        "fetch_agy",
        lambda: {
            "command": {
                "data": {
                    "groups": [
                        {
                            "name": "Gemini",
                            "buckets": [{"window": "5h", "remaining_fraction": 0.4}],
                        }
                    ]
                }
            },
            "private_extra": "not for export",
        },
    )
    collector.collect_once("agy", output)
    snapshot = read_snapshot_file(output, "agy")
    assert snapshot is not None and snapshot.windows[0].remaining == 40
    exported = output.read_bytes()
    assert b"private_extra" not in exported
    assert json.loads(exported)["provider"] == "agy"
    assert output.stat().st_mode & 0o777 == 0o600
    collector.collect_once("agy", output, group_readable=True)
    assert output.stat().st_mode & 0o777 == 0o640
    exported = output.read_bytes()

    def failed():
        raise ProviderError("Synthetic unavailable provider")

    monkeypatch.setattr(collector, "fetch_agy", failed)
    with pytest.raises(ProviderError):
        collector.collect_once("agy", output)
    assert output.read_bytes() == exported


def test_quota_file_keeps_observation_time_instead_of_becoming_fresh_on_read(tmp_path):
    output = tmp_path / "quota.json"
    output.write_text(
        json.dumps(
            {
                "provider": "agy",
                "observed_at": 1_800_000_000,
                "windows": [
                    {
                        "group": "Gemini",
                        "minutes": 300,
                        "remaining": 40,
                        "resets_at": None,
                    }
                ],
            }
        )
    )
    snapshot = read_snapshot_file(output, "agy")
    assert snapshot is not None
    assert snapshot.observed_at == 1_800_000_000
    assert snapshot.is_stale(1_800_001_000)


def test_interrupted_one_shot_export_reports_failure(tmp_path, monkeypatch):
    from agent_quota import collector
    from agent_quota.__main__ import main

    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(collector, "collect_once", interrupted)
    output = str(tmp_path / "usage.json")
    assert main(["collect", "agy", "--output", output]) == 130
    assert main(["collect", "agy", "--output", output, "--watch"]) == 0
