# rex-flow

**English** · [简体中文](README.zh-CN.md)

rex-flow is a community **[Rex](https://www.superlogical.com/rex) Lua plugin and companion Python CLI** for managing coding agents from your Mac or iPhone. Add a task with a screenshot, let a Lead conversation dispatch the work, and review the exact commit before it lands on your local branch.

[Quick start](#quick-start) · [Install the plugin](#install-the-rex-plugin) · [Connect a Lead](#connect-a-lead) · [User guide](docs/USAGE.md) · [Mobile board](docs/tui-board-shots/tasks-mobile.png) · [Web board](docs/rex-web-desktop.png)

![Terminal board with a filterable task list on the left and the selected task, its evidence and next steps on the right](docs/tui-board-shots/tasks-desktop.png)

The terminal board and Rex actions currently use Chinese labels. The [English guide](docs/USAGE.md) pairs key labels with their English meanings.

## How a task reaches your branch

Suppose you want a clear button in a search field. Drop a screenshot into the board and describe the behavior. The Lead can fill in the acceptance criteria and reserve the component and its tests. A Coder works in a separate Git worktree. A different model family reviews the resulting patch, and the verifier runs your project's tests.

```mermaid
flowchart TD
    A["Terminal board, CLI or write-enabled web board"] --> B["Local project queue · SQLite"]
    B -->|Batched notifications| C["Lead conversation"]
    C -->|Refine the brief and reserve paths| B
    C -->|Dispatch| D["Coder · isolated Git worktree"]
    D --> E["Check scope, rebase and pin the commit"]
    E --> F["Reviewer · read-only cross-model review"]
    F -->|Changes requested| D
    F -->|Approved| G["Verifier · run tests in sequence"]
    G -->|UI changes| H["Human UI acceptance"]
    G -->|No UI acceptance required| I["Ready to merge"]
    H --> I
    I -->|Human confirmation| J["Local fast-forward merge"]
```

- **Parallel work has boundaries.** Dispatch checks dependencies, paths and shared resources. A task with no reserved paths takes exclusive access to the repository. The default limit is one active Coder.
- **Evidence follows the commit.** Review, verification and acceptance refer to one candidate. Moving the target branch or changing the candidate invalidates the previous approval.
- **You decide what lands.** The Lead can request a merge. A human approves design changes, accepts UI evidence and confirms the merge. rex-flow only fast-forwards the local branch and never pushes automatically.

## Quick start

On macOS, install Git and Python 3.14. The basic CLI and plain-text snapshot use the Python standard library. The interactive board uses Textual and Rich.

```bash
git clone https://github.com/real-jacket/rex-flow.git
cd rex-flow
python3.14 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
export PATH="$PWD/.venv/bin:$PWD/bin:$PATH"
rex-flow --help
```

The export applies to this shell. For regular use, add the checkout's `bin` directory to your shell's `PATH`. Keep `.venv` next to `bin` so the interactive launcher can find it.

### Try one task without an agent

This creates a temporary Git repository with its own state directory. You can try the board without connecting a Lead or signing in to a model provider.

```bash
(
  set -e
  demo="$(mktemp -d)"
  echo "Demo directory $demo"
  git init -q -b main "$demo/project"
  cd "$demo/project"
  git -c user.name=Demo -c user.email=demo@example.invalid commit -q --allow-empty -m "Initial commit"
  export REX_FLOW_STATE_DIR="$demo/state"
  rex-flow init --target-ref main
  rex-flow add "Add a clear button to the search field" --owned-path web/search --ui-scope web
  rex-flow board
)
```

Look for `T-001` marked **待派发** (queued). Press `i` to start another task, type a title, use `Ctrl+J` for a multiline brief and press `Enter` to queue it. Press `Esc` to return to the list and `q` to quit. The demo stays in the printed directory. For a one-time snapshot, replace the last command with `rex-flow board --once --plain`.

## Install the Rex plugin

The Lua module registers seven [custom actions](https://www.superlogical.com/rex/docs/customize/actions) on the Rex host. Python runs the board in ordinary terminal panes. This integration works with Rex Server 1.0.1. On Rex Server 1.1.0-preview.4, the plugin also supports [restoring a workspace and reconnecting a verified Lead](docs/USAGE.md#server-restore). The [read-only Lua Block preview](docs/USAGE.md#native-block) is optional.

After the quick start, use `pwd` in the checkout to get the absolute path. Add this snippet once to [Rex's configuration file](https://www.superlogical.com/rex/docs/customize/config) on the host, usually `~/.config/rex/init.lua`. Replace the example path.

```lua
local root = "/absolute/path/to/rex-flow"
dofile(root .. "/lua/rex_flow_plugin.lua").setup {
    bin = root .. "/bin/rex-flow",
}
```

Run `rex --autostart=false config check` first. If the check succeeds, run `rex config reload` on the same host. Search for `rex-flow` in the command palette. See the [action list and troubleshooting guide](docs/USAGE.md#rex-actions).

## Connect a Lead

A **Rex group** determines where the conversation lives. The **Git worktree** determines which project owns the tasks. You can use the board on its own or connect a dedicated agent conversation to receive task notifications.

1. In Rex on Mac, press `⇧⌘P` and search for **打开任务看板** (Open task board).
2. Use the current conversation or choose a group and an existing pane. The wizard identifies the project from that conversation's working directory. If it is outside Git, select the project manually. To start a new conversation, choose a project, an agent and an existing or new group.
3. Check the full path, target branch and pending task count before confirming. A global Lead requires authorization for each project. Choose **仅查看看板** (View only) to browse a registered project without binding a Lead.
4. In `board3`, enter tasks at the top left, follow the pipeline at the top right and browse tasks below. Drag images into the composer on Mac or use Rex Compose in the input pane on iPhone.

The managed listener batches notifications and waits until the Lead reports idle and its pane is out of focus. Keep that pane free of unsent drafts. To reconnect or hand off, use **管理 Lead** (Manage Lead) or check `rex-flow lead status`. See [Lead setup and recovery](docs/USAGE.md#lead-setup).

## Use your own project

The full workflow uses Rex, Codex CLI (`codex`) and Antigravity CLI (`agy`) on the host. Claude Code can also serve as Lead. Start from a local branch with at least one commit.

```bash
# Run at the root of the project you want to manage. Adjust the branch name.
rex-flow init --target-ref main
rex-flow doctor
rex-flow board
```

**Configure a trusted test command before dispatching work.** A new project has an empty `verify_cmd`, which blocks verification. Check the [external policy and verification requirements](docs/USAGE.md#verification-policy), including shared resources, project paths and any iOS isolation rules.

| Stage | Who acts | Commands |
| --- | --- | --- |
| Plan and dispatch | Human or Lead | `add`, `update`, `dispatch`. A human runs `approve-design` first when required. |
| Prepare and check | Human initiates each check | `prepare`, `review`, `verify-next`, then `accept-ui` when required |
| Merge and clean up | Human or Lead requests, human confirms | `request-merge` → inspect the operation ID and candidate key → `merge` → `cleanup` |

Project configuration, SQLite state, attachment copies, worktrees and review evidence live under `~/.local/state/rex-flow/<project_id>/` by default. Use the same state root for the board and listener. Keep the full web board URL private.

## Documentation and development

- [User guide](docs/USAGE.md) covers shortcuts, attachments, agent handoff, recovery and merges. [中文操作手册](docs/USAGE.zh-CN.md) and the [interactive handbook](docs/index.html) are available in Chinese.
- [Lead instructions](skills/rex-flow-lead/SKILL.md) and the [screenshot gallery](docs/tui-board-shots/README.md) are in Chinese.
- The [Python package](src/rex_flow/) handles scheduling, Git, storage and boards. The [Lua integration](lua/) connects Rex actions, panes and conversations.

Run the full test suite from the rex-flow checkout with the Rex CLI available.

```bash
.venv/bin/python -m unittest discover -s tests -q
```
