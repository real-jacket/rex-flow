# rex-flow user guide

**English** · [简体中文](USAGE.zh-CN.md)

[Quick start](../README.md#quick-start) · [Rex actions](#rex-actions) · [Lead setup](#lead-setup) · [Server restart](#server-restore) · [Read-only preview](#native-block) · [Board controls](#board-controls) · [Test policy](#verification-policy) · [Task workflow](#task-workflow) · [Manual listener](#watch-lead) · [Recovery](#recovery)

For a trial without any agent or existing project, use the [temporary repository demo](../README.md#try-one-task-without-an-agent). For a real project, run the following in its main worktree. Check that the path and branch are the ones you intend to manage.

```bash
REPO="$(git rev-parse --show-toplevel)"
echo "$REPO"
git branch --show-current
```

The examples below use that shell variable. A **project** owns its queue and Git history. A **Rex group** is a session that can hold multiple projects. A **Lead** is a dedicated interactive agent in one pane. A **board** displays the project queue even when the Lead is offline.

<a id="rex-actions"></a>

## Set up the Rex plugin

Follow [Install the Rex plugin](../README.md#install-the-rex-plugin) on the Mac that runs the Rex server. Keep the checkout together. The Lua entry point loads its sibling `lead.lua`, and the actions call `bin/rex-flow`, which loads the Python package. You can optionally add `repo = "/path/to/your-repo"` to the setup table as a fallback when no pane is open.

In Rex on Mac, press `⇧⌘P` and search for `rex-flow`. The actions have Chinese titles prefixed with `rex-flow ·`. Run `rex actions` to check which actions the server has loaded.

| Action name | Palette title | Purpose |
| --- | --- | --- |
| `rexflow_board` | 打开任务看板 | Connect a Lead, open the board or return to the existing tab |
| `rexflow_lead` | 管理 Lead · 绑定与交接 | Reconnect, hand off, unbind or resolve an interrupted delivery |
| `rexflow_workspace` | 打开工作区 · 三窗格或只读 | Choose `board3`, `lead3` or a read-only task list |
| `rexflow_web` | 打开只读 Web 看板链接 | Open or focus the tab that serves the read-only web board |
| `rexflow_add` | 添加任务 | Queue a title from a native prompt |
| `rexflow_status` | 查看任务状态 | Inspect tasks and merge operations |
| `rexflow_confirm_merge` | 确认合入固定提交 | Inspect one candidate and explicitly confirm its merge |

**Compatibility.** The module uses Rex [custom actions](https://www.superlogical.com/rex/docs/customize/actions) and [native prompts and pickers](https://www.superlogical.com/rex/docs/customize/custom-ui). The seven actions work with Rex Server 1.0.1, target local sessions and require no third-party plugin manager. The optional Block below is disabled by default.

If actions are missing, check the [server configuration path](https://www.superlogical.com/rex/docs/customize/config), the absolute paths in the snippet and the executable bit on `bin/rex-flow`. Load the module only once. Recheck the file and reload on the same host. Reloading affects connected clients. Rex limits a picker to 2,000 items. The task picker paginates, but the group and conversation pickers currently do not.

To disable the plugin, resolve any pending deliveries in Manage Lead and unbind projects as needed. Remove the snippet, check the configuration and reload. Removing the actions leaves existing processes, worktrees and task data intact.

<a id="native-block"></a>

### Try the read-only Lua Block

Open the [five captured views](rex-native-preview.html) in a browser from your checkout. The demo uses an isolated server and sample tasks. The 48-column views simulate a narrow pane.

Mac and Server versions differ. For example, [Mac Snapshot 1.0.3 build 2528](https://blob.superlogical.com/public/rex-app/snapshot-arm64/appcast.xml) bundles [Rex Server 1.1.0-preview.4](https://www.superlogical.com/rex/changelog?platform=server). Check the running server's `rex_version` with `rex --autostart=false server status --json`. The separate `rex version` command identifies the CLI. If you switch servers in [Settings → Server → Server Version](https://www.superlogical.com/rex/docs/reference/mac-settings), save your work first. Restarting the server can interrupt active programs.

To test the read-only Block and workspace recovery without updating your server, run the following from the checkout with an official preview CLI. The tests use temporary projects, private sockets and isolated configurations. Only the test server restarts. With the stable 1.0.1 CLI, the optional Block declaration is ignored and the server restart test is skipped.

```bash
REX_BIN="/absolute/path/to/preview/rex" .venv/bin/python -m unittest \
  tests/test_rex_block.py tests/test_rex_restore.py -v
```

To enable it on a trusted **preview server**, keep the seven actions above. Create `rex_flow_preview.lua` next to that server's `init.lua`. Use absolute paths and choose a project already registered with `rex-flow init`. The module checks the project at load time. Anyone with access to the Block can read task titles, status, reasons and brief excerpts. Enable it only where everyone is authorized to read this project.

```lua
local root = "/absolute/path/to/rex-flow"
dofile(root .. "/lua/rex_flow_block.lua").setup {
    bin = root .. "/bin/rex-flow", repo = "/absolute/path/to/project",
}
```

Add the following to that server's `init.lua`. The block runs in its own Lua module.

```lua
if rex.plugin then
    rex.plugin{name="io.github.real-jacket.rexflow", module="rex_flow_preview"}
end
```

Run `rex --autostart=false config check` and, on success, `rex --autostart=false config reload`. Check `rex block types` for `io.github.real-jacket.rexflow.board_<key>`. The 16-character suffix is the `key` from `rex-flow --repo "$REPO" status --board-identity`. It identifies the main repository, state directory and target branch. To disable the Block, close its panes, remove the declaration and reload.

In the command palette, choose **rex-flow · 打开工作区 · 三窗格或只读 → 仅查看看板** and select the project. You can also use the full group ID from `rex --autostart=false session list --short=false`.

```bash
rex-flow --repo "$REPO" lead view --session-id "$REX_SESSION_ID"
```

This opens or focuses the matching tab without binding or waking a Lead. The CLI checks the running server for the project's specific terminal Block. If the CLI or server lacks support, the module is absent or the project differs, the action opens the standard read-only task pane. A failed creation is never retried automatically.

The Block refreshes every five seconds through `rex-flow board --json`. **↑/↓** or **j/k** move, **←/→** filter, **Enter** opens details, **Esc** returns and **r** refreshes. Counts cover up to 100 recently updated tasks. The list and details sit side by side at 108 columns or wider. Below 64 columns, each task uses two lines. The minimum size is 40 × 12. This preview supports keyboard navigation. Use the standard board for touch controls, task entry, attachments and Lead management.

The [native UI evaluation (Chinese)](REX-NATIVE-UI-REVIEW.md) compares keyboard response, refresh costs and narrow layouts.

<a id="lead-setup"></a>

## Choose or hand off a Lead

Start with **打开任务看板** (Open task board). The wizard checks the local pane's directory. For a new project, confirm the main worktree, target branch and pending task count before registration.

| Choice | What happens |
| --- | --- |
| 使用当前对话 · Use current conversation | Select the current interactive agent. Start with a dedicated conversation and an empty prompt. |
| 选择已有对话 · Choose an existing conversation | Select the group, then the exact pane. The wizard detects the Git project from the chosen conversation. A directory outside Git requires you to choose a project. Existing processes keep their original environment. |
| 新建 Lead 对话 · Create a Lead | Choose the project, Codex, Claude Code or Antigravity CLI, and a new or existing group. The process starts with `REX_FLOW_ROLE=lead`. Complete any sign-in or trust prompts, then reuse the conversation if needed. |
| 使用全局 Lead · Use global Lead | A conversation marked as a global candidate still requires confirmation for each project. Replacing the candidate leaves prior bindings intact. Use the repository and state directory in each reminder. |
| 仅查看看板 · View only | Browse a registered project's tasks and details without an input box, a binding change or a new listener. |

A first binding or handoff sends a summary of tasks still queued, blocked, stalled or ready to merge. The managed listener then batches new triggers over three seconds and acknowledges a notification after delivery. Reconnecting the same conversation preserves progress. Only one listener can run per project. Stop a manual listener before switching to a managed one.

**Keep the dedicated pane free of drafts.** Rex cannot reliably detect unsent input in a background agent. The managed listener waits for the pane to lose focus and report idle. Use **管理 Lead** (Manage Lead) to reconnect, switch or unbind. A handoff leaves the previous conversation open and dispatched tasks running.

| Status | What to do |
| --- | --- |
| 在线 · Online | The listener is ready for task changes. |
| 忙碌 · Busy | Finish the current interaction and return to the board. Wait for the next idle report. |
| 待就绪 · Waiting | Check the agent's Rex status integration or run `rex-flow status` manually. |
| 离线 / 未绑定 · Offline / Unbound | Reconnect or choose another conversation. Queued tasks remain available. |
| 待核对 · Check delivery | Inspect the target's prompt and history first. Confirm receipt in Manage Lead or clear the draft and allow a retry only after confirming non-delivery. |

You can also bind without editing Rex configuration. For a registered project on `main`, first run `rex-flow --repo "$REPO" lead status`. Only proceed if `registered` is true, `generation` is `none` and you recognize the pending tasks. The first command below creates a real group and agent. With an existing binding, use only the second command.

```bash
rex-flow --repo "$REPO" lead new --agent codex --group "Engineering" --target-ref main --expect none
rex-flow --repo "$REPO" lead open
```

To reuse a group, replace `--group "Engineering"` with `--session-id "$REX_SESSION_ID"` from the next section. If the command times out, inspect the group and Lead status before retrying.

<a id="server-restore"></a>

### After a Rex Server restart

Reopening the Mac or iPhone client leaves the server processes running. When the server itself restarts, Rex [restores the session and panes](https://www.superlogical.com/rex/docs/features/session-restore) and uses each program's resume record to restart it. The following behavior was tested on Rex Server 1.1.0-preview.4.

1. With the plugin loaded, newly launched **board panes** include the project, panel and state root in their arguments. The [resume rule](https://www.superlogical.com/rex/docs/customize/resume-rules) named `rexflow-board` matches only the installed board command. Relaunch older panes once to pick up the new arguments. This does not reopen deliberately closed tabs or restore drafts, filters or scroll positions.
2. The pipeline pane in the original group checks the **bound Lead** at startup and every 15 seconds while offline. Once Rex restores the agent, rex-flow verifies the host, group, window, pane, working directory and executable. A new process or server instance also requires the same trusted conversation ID before and after restart. One listener resumes from the saved event cursor. Standalone boards and read-only lists never start a listener.
3. If the pane contains a shell, the agent has no trusted conversation ID or the conversation changed, use **管理 Lead** to verify and select the correct conversation. For **待核对**, check the last delivery first. Recovery never guesses the focused pane, starts a replacement agent or repeats an uncertain delivery.

An **Online** badge confirms the listener can receive events now. Reconnecting after a restart also requires a trusted conversation record for the agent pane.

| What you see | What to do |
| --- | --- |
| A board tab was closed deliberately | Choose **打开任务看板** to reopen it for the existing binding. For a read-only tab, use **仅查看看板**. |
| The tab returned but its panes show shell prompts | Check that the server loaded the rule and the installation path is still valid. Reopening an existing tab only focuses it. Once you have verified all three panes are unused shells, close that old `board3` tab and open a fresh one. Keep the dedicated Lead pane open. |
| The board is back but the Lead is offline | Check the original conversation in **管理 Lead**. If its process changed without a verified conversation ID, explicitly select the correct conversation. Do not start a second listener. |

On the server host, check the rule with `rex --autostart=false config check` and the listener with `rex-flow --repo "$REPO" lead status`. To diagnose a pane, set `sid` and `bid` to its full IDs and run `rex --autostart=false block call -s "$sid" -b "$bid" program_resume_records`. Inspect `chosen`, `trusted` and `rule`. **Keep the output private. It may contain sensitive arguments or environment variables.** To disable the board rule, add `resume = false` to the plugin's `setup` table, check the configuration and reload. This leaves Lead bindings intact.

## Open or restore a board

Run the command that matches your needs in a registered project.

```bash
rex-flow board --repo "$REPO"                    # Single responsive board
rex-flow board --repo "$REPO" --panel composer   # Task input
rex-flow board --repo "$REPO" --panel arch       # Pipeline and events
rex-flow board --repo "$REPO" --panel tasks      # List and details
rex-flow board --repo "$REPO" --once --plain     # Plain-text snapshot
```

To restore a three-pane workspace from a shell, list the sessions, copy the full session ID, then select **one** layout. The workspace command arranges panes without establishing a Lead binding.

```bash
rex --autostart=false session list --short=false
REX_SESSION_ID='session:replace-with-the-full-session-id'
rex-flow workspace --repo "$REPO" --session-id "$REX_SESSION_ID" --mode board3
```

- **board3** uses the top row for the composer and pipeline at a 40/60 width split. The task list and details occupy the bottom row. The height split is 43/57. The composer keeps three recent receipts.
- **lead3** puts an interactive Lead on the left and stacks the pipeline and list on the right. Use `--mode lead3` to select it.
- Reopening the same workspace focuses it without rearranging panes. Mac and iPhone share the tab when they use the same Rex session, project and state root. Changing tabs may affect another connected client.
- Queued tasks persist across boards. Unsent drafts live in the composer process. Closing that process loses the draft. Text still in Rex Compose stays on the client until sent.

## Board controls

In the single board, click **新建任务** (New task) or press `i`. In the dedicated composer, start typing. The first line becomes the title and subsequent lines form the brief. Soft wrapping keeps long titles intact. A normal paste edits the draft. Press `Enter` or click **入队** (Queue) to submit.

| Key or gesture | Result |
| --- | --- |
| `Ctrl+J` | Insert a newline. Some terminals also support `Shift+Enter` or `Alt+Enter`. A trailing backslash followed by Enter works when the terminal cannot distinguish modifiers. |
| `Ctrl+A` / `Ctrl+E` | Move to the start or end of the line. |
| `↑` / `↓` in the composer | Move between lines. At the edges, recall up to 50 submitted texts or return to the current draft. History excludes attachments, paths and UI scope. |
| `Tab` / `Shift+Tab` | Cycle focus. In a command or file dialog, stay inside it. |
| `j` / `k` or `↓` / `↑` | Select a task from the list. Click or tap a row to inspect it. |
| `←` / `→` | Switch status filters in the list or tab bar. |
| `Enter` / `Esc` | Open details or return to the original row. Esc in the composer keeps the draft. |
| `1`–`8` / `0` | Filter by stage or show all tasks. Enter or Space on a stage also filters. The standalone pipeline pane filters its own events. |
| `r` / `q` | Refresh or quit. Leave the editor with Esc first. |

Press `/` in an empty composer or the list to open commands. With an existing draft, click **/ 命令** (Commands). Enter applies a setting and Esc cancels it. Neither queues the task. Settings reset after a successful submission.

| Command | Meaning |
| --- | --- |
| `/paths src/a,src/b` | Reserve repository-relative paths. Use `/paths` to edit, `/paths -` to clear. An empty list reserves the whole repository at dispatch. |
| `/scope web` | Set `ios`, `web`, `v8` or `design_spec`. Setting `none` clears the manual scope. Path-based checks still apply. |
| `/files` | Inspect, add or remove local attachments as a human. |

The list groups tasks under **进行中** (active), **需处理** (needs attention), **待确认** (waiting for confirmation) and **已合入** (merged). **全部** (all) also includes cancelled tasks. Stage `8/8` covers several states. Only **✓ 已合入** means the merge succeeded. An open detail stays on the same task across refreshes and filter changes.

See the [desktop list](tui-board-shots/tasks-desktop.png) and [mobile list](tui-board-shots/tasks-mobile.png). From 72 columns the task pane fits one task per row. At 100 columns it adds a details pane. On narrower screens, tap either line of a task. The single board at 48×44 has overview, pipeline and task pages.

### Send text and images from iPhone

1. Swipe to **任务录入** (Task input) in `board3`, or select the writable single board. Check any existing draft first. Incoming text inserts at the cursor or replaces the selection.
2. Open Rex Compose. Enter a title and optional brief, attach images and send. When Rex sends Return after the content, the whole draft is queued. If you see **已加入 T-…** (Added), avoid pressing Enter again.
3. For images alone, supply a title. Confirm ambiguous paths in the attachment editor. Enter in a command or file editor edits that field without submitting a task.

Rex [keyboard settings](https://www.superlogical.com/rex/docs/reference/ios-settings) apply across terminals on that device. Keep **Open Keyboard Manually** off for ordinary tap-to-type behavior in other tabs. When [Remote Control](https://www.superlogical.com/rex/docs/reference/ios-actions) is allowed, the board can request keyboard changes from the focused pane's connected iOS owner. The client may still open the keyboard first. The keyboard button and Compose remain available.

### Attach files on Mac

Drag an image from Finder or paste a screenshot into the composer. Rex transfers it to the host and pastes its path. The board inserts a marker such as `[图片 #1]`. Delete the marker to remove the image, or use `Ctrl+Z` to undo. Typing the marker by hand will not attach a file.

Use [the file editor](tui-board-shots/files.png) for ambiguous paths and other files. Enter one absolute host path per line. Quoted paths, escaped spaces and local `file://` URLs are supported. For the CLI, repeat `--attach`.

```bash
rex-flow --repo "$REPO" add "Fix the list layout" --attach "/tmp/Reference image.png" --attach /tmp/brief.pdf
```

Only humans can attach local files. Each task accepts up to 12 regular files totaling 64 MiB. Review what you share with the Coder. The project keeps read-only copies under `briefs/files-*/`. Use `show` to inspect paths and SHA-256 digests. Attachments grant no write permissions and do not replace acceptance evidence.

### Use the web board

```bash
rex-flow web --repo "$REPO"              # Read-only by default
rex-flow web --repo "$REPO" --leaf       # Use an installed Leaf browser on Mac
rex-flow web --repo "$REPO" --allow-add  # Human only, enables task and file submission
```

Open the printed link in a browser. **Anyone with the complete URL can use its permissions.** Keep it out of recordings and shared terminals. The server listens on loopback at a random port. Access from an iPhone depends on local port forwarding and preservation of the URL fragment. Physical-device forwarding and file selection remain unverified.

The [desktop](rex-web-desktop.png) and [mobile](rex-web-mobile.png) views refresh every three seconds while active. The page can show next steps but cannot dispatch, approve or merge. With entry enabled, use the browser file picker. If submission is interrupted, check the list before retrying. Reloading loses the draft. Stop the server with `Ctrl+C`. Closing an ordinary browser tab leaves it running.

<a id="verification-policy"></a>

## Register a project and configure verification

Run the following as a human. Replace `main` with the actual local target branch. Make sure that branch has at least one commit.

```bash
rex-flow init --repo "$REPO" --target-ref main
rex-flow doctor --repo "$REPO"
```

The health check inspects Git, Rex, `agy`, `codex`, the state directory and configured isolation rules. **The initial test command is empty.** A successful health check alone does not enable verification.

Review the project's test command and save the policy as an independent JSON file outside the target repository, every worktree and the Git directory. This example is for a Python project whose tests can run in a fresh worktree.

```json
{
  "verify_cmd": ["python3.14", "-m", "unittest", "discover", "-s", "tests", "-q"]
}
```

```bash
rex-flow apply-preset --repo "$REPO" /absolute/path/to/project-policy.json
rex-flow doctor --repo "$REPO"
```

- A preset replaces the fields it supplies. Check `shared_resources`, `resource_triggers`, `ui_watch_paths` and `design_spec_paths` against your repository.
- The verifier runs the command in the candidate worktree. Review the code it will execute and make sure the runner reports the number of tests. A build alone or zero executed tests cannot pass verification.
- The included [iOS preset](../presets/ai-finance-assistant.json) targets a specific project layout and test host. It requires a dedicated simulator UDID and the SHA-256 of a reviewed script. Review and adapt the rules before using them with another project.

## Task workflow

Use the actual task IDs returned by your project. Run these examples one step at a time and inspect the result after each transition.

### Queue and dispatch

```bash
rex-flow add --repo "$REPO" "Add a clear button" \
  --brief "Clear both the search term and the filtered results. Cover empty input." \
  --owned-path web/search --owned-path tests/search --ui-scope web
rex-flow show --repo "$REPO" T-001
```

A human or Lead can refine a queued task before the first active attempt. The following example assumes that T-002 already exists and depends on T-001.

```bash
rex-flow update --repo "$REPO" T-002 \
  --title "Export filtered results" --brief "Export visible rows. Test empty results." \
  --owned-path src/export.py --owned-path tests/test_export.py \
  --shared-resource export_schema --depends-on T-001 --ui-scope none
```

Supply at least one change. Omitted fields stay unchanged. A supplied list replaces that whole list. Use `--clear-owned-paths`, `--clear-shared-resources` or `--clear-depends-on` to reset a list, and `--brief ""` to clear the brief. Path-based locks and acceptance rules still apply. A changed brief digest invalidates design approval. Missing, self-referencing or circular dependencies reject the update.

For tasks that require design approval, a human must first inspect the proposal and run `rex-flow approve-design --repo "$REPO" T-001 --proposal-version "$VERSION"` with the reviewed version. Once dependencies, reservations and approvals are satisfied, dispatch to a dedicated worktree and Rex tab.

```bash
rex-flow dispatch --repo "$REPO" T-001 --session-id "$REX_SESSION_ID" --cli codex
```

Use `--launch-mode local` instead of `--session-id "$REX_SESSION_ID"` to run in the foreground. A task token does not authorize a worker to act as a human or Lead.

### Notify the Lead after each local commit

From the active Coder tab, verify the changes, commit locally and run `rex-flow coder-done --summary "Fixed retry handling"`. The attempt token selects the task. A dirty worktree is rejected. Keep the tab open for follow-up edits and repeat after each round. The managed Lead or default manual listener receives the latest commit and summary for independent review while the task is still in `coding`. This notification leaves the attempt active and all review, acceptance and merge gates in place.

### Prepare, review and verify

After the Coder delivers a clean commit and the task reaches `checking`, a human starts each check. The example assumes Codex wrote the change. Use Codex for review when Antigravity wrote it.

```bash
rex-flow prepare --repo "$REPO" T-001
rex-flow review --repo "$REPO" T-001 --cli agy
rex-flow verify-next --repo "$REPO"
```

Preparation checks scope, rebases and fixes the candidate key. Review runs against a read-only snapshot. Verification takes the next eligible task in queue order. With iOS isolation enabled, append `--simulator-udid "$ISOLATED_SIM_UDID"` to the verification command.

If the task reaches `awaiting_acceptance`, a human must inspect the UI evidence for that exact candidate before proceeding. The manifest must contain the matching `candidate_key` and `scenes`. Resolve evidence paths relative to the manifest directory.

```bash
rex-flow accept-ui --repo "$REPO" T-001 --manifest /absolute/path/to/ui-manifest.json
```

### Confirm one local merge

When the task is `ready_to_merge`, check for an existing operation before requesting a new one. Choose one confirmation path. In Rex, use **确认合入固定提交** to preview the candidate and confirm it. For the CLI, a Lead or human can request a merge.

```bash
rex-flow show --repo "$REPO" T-001 --with-merge
rex-flow request-merge --repo "$REPO" T-001
```

The request leaves the branch unchanged. A human checks the target branch, base and head commits, review, tests and acceptance evidence. Set `OP_ID` and `CANDIDATE_KEY` to the exact returned values only after that check. The following command performs the local fast-forward merge.

```bash
rex-flow merge --repo "$REPO" T-001 --op-id "$OP_ID" --confirm "$CANDIDATE_KEY"
```

After verifying `merged`, run `rex-flow cleanup --repo "$REPO" T-001` if desired. Cleanup also accepts cancelled tasks once the process has stopped. It preserves the task branch and refuses uncommitted source changes. Inspect ignored files carefully. The optional `--force-ignored` permits deletion of **all** ignored files in the worktree, including local data.

<a id="watch-lead"></a>

## Manual listener

Use `watch-lead` only for a project without a managed binding. Choose a dedicated interactive Lead with an empty prompt. Never target a shell, a board, a Coder or another project's pane. From a separate terminal, inspect the session and obtain the full `block_id` under windows → layers → blocks. Use the board's state root.

```bash
rex --autostart=false session list --short=false
sid='session:replace-with-the-full-session-id'
rex --autostart=false api call -s "$sid" session.view '{}'
bid='block:replace-with-the-full-lead-pane-id'
rex-flow --repo "$REPO" watch-lead --session-id "$sid" --lead-block "$bid" \
  --events created,coder_ready,ready_to_merge,blocked,stalled --debounce 3 --poll-timeout 5
```

Only a human or Lead without a task token can start a listener. The listener checks the target at startup and delivery. It never substitutes the focused pane. It limits text length and strips control characters. Treat incoming task text as untrusted. The listener sends reminders, leaving dispatch, approval and merge to their authorized operators.

| Option | Behavior |
| --- | --- |
| `--events` | Comma-separated triggers. Creation requires a still-queued task. Status events must match the current state. |
| `--debounce` | Deduplicate by task and trigger in a fixed window, three seconds by default. Zero disables waiting. |
| `--poll-timeout` | Positive finite wait per poll, five seconds by default. |
| `--consumer NAME` | The default cursor is specific to a session and pane. A new cursor starts at the end of history. Keep separate cursors for different targets. |
| `--from-seq N` | Read after sequence N for this run. **This can replay history.** Omit during normal restarts. |
| `--once` | One poll with a JSON result including `sent`, `events`, `tasks` and `last_seq`. It can send a real reminder. |

Stale or unrelated events may advance the cursor immediately. Relevant events are acknowledged only after successful submission. If delivery fails, inspect the prompt and history before restarting. A crash between submission and acknowledgment can result in duplicate delivery. Stop with `Ctrl+C` or `SIGTERM`.

## Recovery

Start by inspecting the current task and audit trail.

```bash
rex-flow status --repo "$REPO"
rex-flow show --repo "$REPO" T-001 --with-merge
rex-flow events --repo "$REPO"
```

- **Changes requested.** Use `reopen` with a reason if the task needs to return to the repair stage. Dispatch again with a note to retain the worktree and explain the fix.
- **Interrupted Coder.** If the wrapper stopped during coding, confirm the process has stopped and inspect the worktree. For a clean committed delivery in `stalled` from coding, use `rex-flow seal --repo "$REPO" T-001`.
- **Uncertain merge.** Inspect `rex-flow status --repo "$REPO" --op-id "$OP_ID"` before retrying. Use `reconcile` for an interrupted merge. Only use `reconcile --adopt-merged` to record an external merge confirmed by local Git history.
- **Cleanup pending.** Retry cleanup after checking the worktree. The merge already succeeded.

```bash
rex-flow reopen --repo "$REPO" T-001 --reason "The button remains visible when the field is empty"
rex-flow dispatch --repo "$REPO" T-001 --session-id "$REX_SESSION_ID" \
  --cli codex --note "Cover clearing an already empty search field"
```

### Local data

By default, each project has a directory under `~/.local/state/rex-flow/<project_id>/`. Keep any `REX_FLOW_STATE_DIR` override outside the project and all its worktrees. Use the same root for every process working on that project.

| Path | Contents |
| --- | --- |
| `config.json` | Target branch, concurrency, resource rules and verification policy |
| `state.db` | SQLite task state, operations and audit events. Use the CLI for changes. |
| `lead.json` | Managed binding, event cursor and any delivery awaiting confirmation. Use **管理 Lead** to resolve it. |
| `briefs/` | Task briefs and attachment copies |
| `worktrees/` | Isolated Git worktrees |
| `artifacts/` | Review inputs, patches and reports |
| `runs/` | Execution logs and temporary verification or rebase data |
