<!-- wally:sop_token_report:start -->
## Current conversation token snapshot

Project maintainers ship the repository scripts and SOP rules through `wally-init`. Developers use those files directly after opening the project. Setup, task creation and reports do not install user-level hooks or require project client directories.

1. After updating the overview for a phase transition, run `python3 .wally/scripts/token_report.py --quiet`. Omit `--quiet` for Commit preparation.
2. If the client provides no unique session ID, run `python3 .wally/scripts/token_report.py --new-session-marker` in the current conversation. In a separate tool call, paste the printed marker literally into `python3 .wally/scripts/token_report.py --quiet --session-marker <marker>`. Retry with the same marker after the tool result is persisted if logging lags. Generate a fresh marker for each phase transition. If the exact session is known, pass `--client <client> --session-id <id>` instead.
3. At task creation, pass a fresh marker from the opening turn to `create_task.py --session-marker <marker>` to recover that turn's timestamp. If the log lacks a timestamp, supply a known time with `--opened-at <timezone-aware ISO timestamp>`. Codex can still detect its active turn.
4. CodeBuddy, Claude Code and Antigravity read workspace-owned local logs. Cursor can identify the conversation, but regular chat logs do not expose verifiable turn usage. When a team already provides a Cursor Admin API JSON export with a `usageEvents` array, point `WALLY_CURSOR_USAGE_EXPORT` at its readable file. The report reads only the current session and task time window without admin credentials. Without an independent usage source it reports unobserved. Later records appear on subsequent refreshes.

The default Antigravity sandbox may expose the current transcript while denying reads of the workspace index. In that case, refresh from a regular terminal in the project root with the same recorded marker and keep the sandbox settings.
<!-- wally:sop_token_report:end -->
