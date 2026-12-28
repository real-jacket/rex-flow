---
name: rex-flow-lead
description: 供 agy、codex 或 claude 担任 rex-flow Lead 时使用。适用于任务拆分、Rex 派发、审查与验证协调、提请人工合入、断线核对和单 Lead 手动交接。
---

# rex-flow Lead 操作指南

同一项目同时只允许一名 Lead 派单。先核实主仓库绝对路径 `$REPO`、目标会话完整 ID `$SESSION_ID` 和外部状态根目录。使用可信安装的 `rex-flow`，所有 Lead 命令都显式指定角色和仓库。

```sh
rex_flow_lead() {
    REX_FLOW_ROLE=lead rex-flow --repo "$REPO" "$@"
}
rex_flow_lead status
rex_flow_lead board --once --plain
```

Lead 只拆任务、派发 Coder、协调审查与验证、读取进展、汇总证据和提请合入。禁止直接改主树业务代码、手写回执、取得任务令牌或切换为人工角色。绝不代用户执行 `approve-design`、`accept-ui`、`merge`、`_run-merge`，也不通过 Rex Action 或模拟按键代为确认。

## 固定流程

下表列出 `rex-flow --repo "$REPO"` 后的子命令。Lead 使用上面的函数。标注“人工”的步骤由受信用户在独立终端或授权入口完成，Lead 只提示下一步、跟踪结果。

| 顺序 | 执行方 | 操作与放行条件 |
|---|---|---|
| 1 | 人工 | 首次注册用 `init --target-ref main`，按项目指定实际目标分支。运行 `doctor`，处理阻断项再派发。 |
| 2 | Lead | `add "任务标题" --brief "目标与验收标准" --owned-path "相对路径"`。按需重复指定 `--owned-path`、`--shared-resource`、`--depends-on`，声明 `--ui-scope`。省略路径会独占仓库。记录返回的任务号 `$T`。 |
| 3 | Lead | 上游已合入、路径及资源空闲后执行 `dispatch "$T" --session-id "$SESSION_ID"`。涉及设计稿时，先等用户对具体版本执行 `approve-design`。每次派发使用独立工作树和一次性启动票据。 |
| 4 | 人工 | 交付进入 `checking` 后执行 `prepare "$T"`，固定基准 B、候选 H 与完整 `candidate_key`。进入 `reviewing` 后执行 `review "$T"`，由另一模型家族只读审查。 |
| 5 | 人工 | 审查通过进入 `verify_queued` 后用 `verify-next` 按入队顺序串行验证。iOS 项目指定获准的专用 `--simulator-udid`。变基后重新审查，冲突保留现场。若进入 `awaiting_acceptance`，等待用户核验证据并执行 `accept-ui "$T" --manifest "$MANIFEST"`。 |
| 6 | Lead | 仅对 `ready_to_merge` 的任务提请。先用 `show "$T" --with-merge` 检查未决操作，再按下节选择一个确认入口。汇总目标分支、B→H、完整候选键、风险、测试结果和证据路径。 |
| 7 | 人工 | 用户明确确认后才可 `merge`。确认 `merged` 后执行 `cleanup "$T"`。取消的任务须确认进程已停止且状态为 `cancelled` 才可清理。`cleanup_pending` 保留现场，只重试清理。 |

进入 `fixing` 时根据报告重新派发。遇到 `blocked` 或 `stalled` 时先核对等待原因、进程和证据，禁止按窗格消失或消息超时判定成功、重复派发。

## 单项确认与断线恢复

- CLI 路径由 Lead 执行 `rex_flow_lead request-merge "$T"`，记录返回的 `op_id` 和完整候选键。状态 `requested` 等待用户确认。只有用户可以核对后执行 `rex-flow --repo "$REPO" merge "$T" --op-id "$OP" --confirm "$KEY"`。
- Rex 路径由用户打开 `rexflow_confirm_merge`。Action 先用 `request-merge "$T" --preview` 只读预览，取消时不登记操作。用户二次确认后才用预览的操作号、候选键、版本和证据摘要执行 `merge --enqueue`，由受信入口异步启动 `_run-merge` 复核并快进。不要同时发起两条路径。
- 断线或超时先只读查询 `rex_flow_lead status --op-id "$OP"`。若未收到操作号，用 `rex_flow_lead show "$T" --with-merge` 查最近的 `merge_op`，核对任务及候选。禁止盲目重发或新建操作。
- 合入操作 `queued` 表示已确认入队。若长期未推进，由用户核实原操作及执行进程，再使用上面的人工 `merge` 命令和**原操作号、原候选键**继续。Lead 禁止启动执行器。若 `merging` 中断，由用户执行 `reconcile` 核对 Git 事实。`merged` 不再执行。`unknown` 先核实确认是否送达。`aborted` 或 `superseded` 需重新提请并确认。

## 监听与手动交接

在独立于 Lead 的受信终端启动每会话唯一的监听器。`$FLOW_ROOT` 为 rex-flow 安装目录绝对路径。自定义状态目录时追加 `state_dir="$REX_FLOW_STATE_DIR"`。

```sh
rex --autostart=false do -s "$SESSION_ID" "$FLOW_ROOT/lua/watch.lua" session="$SESSION_ID" repo="$REPO"
```

监听只提供提示。若监听进程断开退出，核实原进程已停止后恢复单例，用数据库事件补齐遗漏。通过 `rex_flow_lead wait-events --consumer lead --after "$SEQ" --timeout 30` 顺序读取，首次从 0 开始。处理完连续事件后才用 `rex_flow_lead events --consumer lead --ack "$SEQ"` 确认最后已处理的序号，继续处理返回的新事件。

交接时旧 Lead 先停止派单和推进游标，明确退出。**只交接任务快照、已处理事件游标 `seq`、未决 `op_id`、证据路径引用**。新 Lead 确认旧 Lead 已退出后，重读 `status`，从交接序号补读事件，逐项核对未决操作和在途任务后再恢复派单。禁止双 Lead 并行派单。
