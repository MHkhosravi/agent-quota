"""Export quota from a collector with its own CLI sign-in."""

import json
from dataclasses import asdict, replace
from pathlib import Path
from time import time

from .promotions import read_claude_promotions
from .providers import (
    ProviderError,
    fetch_agy,
    fetch_claude,
    fetch_codex,
    fetch_copilot,
    fetch_kiro,
    fetch_vibe,
)
from .quota import (
    Provider,
    parse_agy,
    parse_claude_usage,
    parse_codex,
    parse_copilot,
    parse_kiro_usage,
    parse_vibe,
)
from .state import write_atomic


def collect_once(
    provider: Provider, output: Path, *, group_readable: bool = False
) -> None:
    if provider == "agy":
        snapshot = parse_agy(fetch_agy(), int(time()))
    elif provider == "codex":
        snapshot = parse_codex(fetch_codex(), int(time()))
    elif provider == "kiro":
        snapshot = parse_kiro_usage(fetch_kiro(), time())
    elif provider == "copilot":
        snapshot = parse_copilot(fetch_copilot(), time())
    elif provider == "vibe":
        snapshot = parse_vibe(fetch_vibe(), time())
    else:
        report, now = fetch_claude(), time()
        snapshot = replace(
            parse_claude_usage(report, now), promotions=read_claude_promotions(now)
        )
    if (
        not snapshot.windows
        and not snapshot.balances
        and not snapshot.notices
        and snapshot.reset_count is None
    ):
        raise ProviderError("The provider returned no quota")
    write_atomic(
        output, json.dumps(asdict(snapshot)), mode=0o640 if group_readable else 0o600
    )
