# Agent Quota

Agent Quota is a local Linux tray app for Claude Code, Codex, Google Antigravity, Kiro CLI, GitHub Copilot, and Mistral Vibe. The popup shows quota remaining in each provider's native units, refill dates/times, and available Codex resets. Ubuntu GNOME is the primary desktop target.

## Development

- Use Python 3.12 and `uv sync --locked` from this directory. Use `uv add` for dependency changes and include the updated `uv.lock`.
- Use `uv run agent-quota` to open the popup. Run `uv run agent-quota install-launcher` from this checkout to register it in the desktop app menu.
- Keep provider calls off the Qt event loop. Keep the last valid reading on refresh errors and label stale, missing, and unsupported data accurately.

## Provider interfaces

- Codex uses the local App Server's `account/rateLimits/read` request. Use the reported reset count and expiry details for badges and notifications.
- Antigravity uses its built-in `agy -p /usage --output-format json` command. Prefer structured quota buckets and keep the text report fallback.
- Claude Code sends quota fields through the opt-in `capture-claude` status-line helper. Preserve an existing status-line command when offering setup. Claude's redeemable resets are used through its Usage page; the usage report omits them.
- Claude promotions come from the notices Claude Code caches in each account's `.claude.json`. Match them by shape and active dates, because feature names change per campaign. Store only the offer text and dates, and never state that a reset is unused.
- Use existing CLI sign-ins. Keep normalized snapshots and alert history in the user's XDG state directory. Use synthetic provider payloads in committed tests and logs.
- Kiro uses the native noninteractive `/usage` command. Preserve plan-credit counters and date-only resets without inventing a time zone.
- Mistral Vibe has no noninteractive usage command. Run the billing read under the `vibe` launcher's own Python so Vibe resolves the API key or browser sign-in, let Vibe's own code renew browser tokens, read `/v1/billing/subscription` and `/v1/billing/budget`, and show only `vibe_budget`. Report failures with fixed messages, never subprocess output.
- Copilot uses headless stdio JSON-RPC `connect` followed by `account.getQuota`, without model sessions. Respect token-based AI credits versus legacy requests, reported remaining percentages, unlimited entitlement and missing values.

## Multiple accounts

- Keep the default provider IDs and legacy state paths for existing current-sign-in connections. Additional account IDs own separate snapshots, errors and notification histories.
- Additional Codex accounts use a child-process-only `CODEX_HOME` and file credential storage for both login and quota reads. Do not change the shell's environment or the usual CLI sign-in.
- Additional Claude Code accounts use a child-process-only `CLAUDE_CONFIG_DIR` (with API key/token overrides stripped) for both `claude auth login --claudeai` and `/usage` reads. Do not change the shell's environment or the usual CLI sign-in.
- Antigravity's shared local login has no verified independent account selector. Use a normalized quota-file collector from a separate sign-in environment for additional accounts; do not duplicate the active login under a second account label.
- Quota-file reads must preserve the original observation timestamp. Removing a monitored account must not delete credentials or cached quota files.

## Verification

```sh
uv run --locked pytest
uv run --locked ruff check
uv run --locked ruff format --check
uv run --locked ty check
```

For changes to the popup or launcher, check tray activation and reopening the existing instance on Ubuntu. Confirm the cards fit at 100% and 150% scaling. For provider changes, compare the normalized quota fields with the provider's native output.
