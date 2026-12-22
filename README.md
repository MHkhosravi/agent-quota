# Agent Quota

A Linux tray app for quota remaining in Claude Code, Codex, Google Antigravity,
Kiro CLI, GitHub Copilot, and Mistral Vibe. Time-window quotas show remaining
percentages and refill times; Kiro and Copilot show their reported credit or
request allowance, and Vibe its monthly budget.
Codex also shows redeemable resets and sends one desktop alert per confirmed
reset within 24 hours of expiry. Temporary extras, such as a doubled-usage period
or a gifted reset, appear on the card of each account that has them.

![Agent Quota tray popup showing demo quotas, promotions, and a gifted reset](docs/agent-quota-preview.png)

*Demo data.*

## Open the app

Agent Quota is tested on Ubuntu GNOME. Install Python 3.12 and `uv`, and sign
in to the agent CLIs you want to monitor. Desktop expiry alerts use `notify-send`.

```sh
git clone https://github.com/MHkhosravi/agent-quota.git
cd agent-quota
uv sync --locked
uv run agent-quota install-launcher
uv run agent-quota
```

After installing the launcher, open **Agent Quota** from Activities. On Ubuntu
GNOME, double-click the tray icon or select **Open Agent Quota** from its menu.
The same menu offers **Refresh**, **Start at login**, and **Quit**.

Agent Quota uses existing CLI sign-ins and refreshes on launch, every five
minutes, and when you select **Refresh**. The last successful reading remains
visible when a provider is temporarily unavailable. Quota bars age independently
after their scheduled refill. Cards arrange in a two-column grid when multiple
accounts are monitored, with dynamic green-to-red colors on bars, percentages,
and card borders reflecting quota remaining. Five-hour, weekly, and monthly bars
carry a marker for now at the share of the period's time that is left, and the
line above gives the elapsed time (for example `3h 6m of 5h`, `day 3 of 7`, or
`day 15 of 31`). Because the bars show quota remaining, a bar that reaches
past the marker is lasting longer than the period. When a fresh window or monthly
allowance is close to resetting with at least 15% unused (under 30 minutes for
5-hour windows, or under 24 hours for weekly and monthly quotas), the tray icon
pulses with a glow, its tooltip lists the affected accounts, and matching cards
show a **Use before reset** badge.

Antigravity displays the five-hour and weekly quotas for each model group.

### Promotions and gifted resets

Each refresh looks for active extras and removes them when they end:

- **Claude Code:** the offers that Claude Code caches for each signed-in account,
  such as extra usage or a free limit reset, with their end dates. Claude does not
  report whether a reset was used, so it stays listed until its deadline. Select
  **Usage** on the card to use it.
- **Codex:** redeemable resets and their expiry. Codex reports no other promotions.
- **Kiro CLI:** bonus credits, when its usage report lists them.

The Antigravity, GitHub Copilot, and Mistral Vibe usage reports that the app reads
have no known promotion fields, so check those accounts directly.

## Monitor multiple accounts

Open **Accounts** in the popup or **Manage accounts** in the tray menu. The initial provider cards use
each CLI's **current sign-in**. Switching a CLI's active account changes that
card's source.

For another Codex or Claude Code account:

1. Select **Add Codex** or **Add Claude** and give the account a name.
2. Select the new account and click **Sign in to selected Codex account** or **Sign in to selected Claude Code account**.
3. Complete the browser sign-in using the intended account.

Additional Codex and Claude Code accounts use separate CLI configuration
directories under `${XDG_DATA_HOME:-~/.local/share}/agent-quota/accounts`
(child-process-only `CODEX_HOME` with file credentials for Codex, and
child-process-only `CLAUDE_CONFIG_DIR` for Claude Code). Their sign-ins do not
replace your usual CLI login. Each account has independent quota readings,
refresh errors, cached snapshots, and reset-alert history. Removing an account
stops monitoring it; it preserves its sign-in files and cached readings.

### Additional Antigravity accounts

Antigravity shares its active login across the app, CLI, and IDE for the same
desktop user. A separate configuration directory has not been verified to
provide a second independent login. Agent Quota therefore does not offer a
second direct Antigravity sign-in under the same Ubuntu user.

To monitor another account independently, run a collector under a separate
Linux user or on another computer with that account signed in:

```sh
uv run agent-quota collect agy --output /path/to/antigravity-second.json --watch
```

Transfer only the exported quota file to a location readable by the desktop
user, keeping it updated, then select **Manage accounts > Add quota file**.
The collector exports normalized quota fields, without credentials or raw CLI
output. It leaves the last valid file intact on refresh errors. Quota-file
cards retain the collector's original timestamp, so a stopped collector becomes
visibly stale. The collector also supports `codex`, `claude`, `kiro`, `copilot`, and `vibe`.

For a dedicated second Antigravity account on Ubuntu, preview the setup helper:

```sh
python3 scripts/setup_agy_collector.py --desktop-user "$USER" --dry-run
```

Run it with `sudo /usr/bin/python3` when ready. It creates a dedicated system
user and a private native keyring, asks you to sign in to the second Google
account, verifies a quota export, and then enables and restarts its collector
service. The service runs a root-owned copy of the collector in
`/usr/local/lib/agent-quota-agy2`, taken from the checkout that contains the
script, so later edits to your checkout do not run with the second account's
credentials. Rerun the helper after updating the checkout to refresh that copy. Type
`/exit` after sign-in rather than sending a model prompt. Only normalized quota
is shared at `/var/lib/agent-quota/quotas/agy2/usage.json`; the desktop user's
Antigravity credentials are not copied. This setup requires administrator access.
The private keyring uses a generated local unlock secret for unattended operation;
its credential files and unlock secret remain in the service user's private home.

### Kiro CLI and GitHub Copilot

Kiro uses its built-in noninteractive `/usage` command. Its card shows plan
credits remaining and the reported reset date. A date without a time zone is
displayed as a date rather than an invented reset timestamp.

Copilot uses the CLI's headless `account.getQuota` RPC, without creating a model
session. It displays AI credits for token-based plans or premium requests for
legacy plans. The percentage is the provider's reported remaining percentage;
used/limit counters may be rounded independently by the provider. Unlimited
entitlement is labelled explicitly, and stale readings stay labelled stale.

Both connections use existing CLI sign-ins and also support quota-file collectors.
Native polling has been checked with Kiro CLI 3.9.0 and Copilot CLI 1.0.121.

### Mistral Vibe

Vibe has no noninteractive usage command, so Agent Quota reads the same
Mistral billing endpoints that Vibe uses for its own plan and budget display:
`/v1/billing/subscription` and `/v1/billing/budget`. The request runs under
the Python interpreter of the installed `vibe` command, which finds the sign-in
the way Vibe does: a browser sign-in, or an API key from the environment, then
`~/.vibe/.env`, then the system keyring. The credential is not read by Agent Quota
itself and is not stored; Vibe renews a browser sign-in itself. The card
shows the monthly Vibe allowance in the reported currency, the plan, and the
reset time. Usage past the allowance shows 0% left, with a note when
pay-as-you-go is on. A key without permission to see usage gets a note instead
of a budget. Checked with Vibe 3.2.7.

Account names and connection paths are stored in
`${XDG_CONFIG_HOME:-~/.config}/agent-quota/accounts.json`. Extra accounts keep
snapshots in separate subdirectories of the app's state directory. Existing
single-account snapshots remain usable.

Provider references: [Codex state directories](https://learn.chatgpt.com/docs/config-file/config-advanced),
[Codex credential storage](https://learn.chatgpt.com/docs/auth),
[Antigravity authentication](https://antigravity.google/docs/install/), and
[Antigravity quota command](https://antigravity.google/docs/cli/commands/usage/).
See also [Kiro's usage command](https://kiro.dev/docs/cli/reference/slash-commands/)
and [Copilot account quota](https://docs.github.com/en/copilot/how-tos/copilot-sdk/features/usage-and-billing#account-quota-and-premium-interactions).

## Connect Claude Code

Claude Code 2.1.273 or later provides account quota through the structured
`/usage` report. The command runs without a model turn, so Agent Quota can refresh
while Claude Code is idle. Agent Quota shows quota remaining, while Claude's
Usage screen shows quota used. **Usage** opens Claude's account Usage page.

To enable status-line capture as a fallback, open **Accounts**, select
**Copy Claude setup**, and merge the copied `statusLine` entry into `~/.claude/settings.json`. Claude Code
sends quota data through its terminal status line after an API response.

The copied setup preserves an existing user status line. If a project overrides
your status line, use the copied absolute helper path with
`capture-claude --then '<existing command>'` in the project settings. The helper
forwards the original input and displays the original command's output.

Normalized quota snapshots and alert history live under
`${XDG_STATE_HOME:-~/.local/state}/agent-quota`. The app uses the public
CLI interfaces to collect status and stores the supplied quota fields locally.

## Checks

```sh
uv run --locked pytest
uv run --locked ruff check
uv run --locked ruff format --check
uv run --locked ty check
```

## License

Agent Quota is available under the [MIT License](LICENSE).
