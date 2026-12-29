"""Local command interface. Results go to stdout, errors to stderr, both as JSON."""

import argparse
import math
import os
from pathlib import Path
import sqlite3
import sys
import time

from . import agents, scheduler, watcher
from .config import init_project
from .db import Database
from .models import authorize, canonical_json


class UsageError(ValueError):
    pass


class Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, allow_abbrev=False, **kwargs)
        # An absent subcommand option must not erase a preceding global --repo.
        self.add_argument("--repo", type=Path, default=argparse.SUPPRESS,
                          help="Git 仓库路径，默认使用当前目录")

    def error(self, message):
        raise UsageError(f"命令参数有误。{message}")


def build_parser() -> Parser:
    parser = Parser(
        prog="rex-flow", description="本地任务状态与 Git 安全合并工具。默认输出 JSON。",
        epilog="成功返回 0，操作失败返回 1，参数错误返回 2，权限不足返回 3。",
    )
    commands = parser.add_subparsers(dest="command", required=True, title="可用命令")

    def command(name, help_text, *, task=False):
        sub = commands.add_parser(name, help=help_text, description=help_text)
        if task:
            sub.add_argument("task_id", help="项目内任务编号，例如 T-001")
        return sub

    init = command("init", "在仓库外注册项目并初始化状态库")
    init.add_argument("--target-ref", default="main", help="合入的本地分支，默认 main")
    add = command("add", "登记新任务并校验依赖")
    add.add_argument("title", help="任务标题")
    add.add_argument("--brief", default="", help="任务简报正文")
    add.add_argument("--attach", action="append", default=[], help="人工添加本机文件，可重复")
    add.add_argument("--owned-path", action="append", default=[],
                     help="仓库相对路径，可重复。省略时独占整个仓库")
    add.add_argument("--shared-resource", action="append", default=[],
                     help="额外预约的共享资源，可重复，例如 xcode_project")
    add.add_argument("--depends-on", action="append", default=[], help="上游任务编号，可重复")
    add.add_argument("--ui-scope", choices=("none", "ios", "web", "v8", "design_spec"),
                     default="none", help="声明的界面影响范围")
    update = command("update", "补全尚未派发的排队任务", task=True)
    update.add_argument("--title", help="新任务标题")
    update.add_argument("--brief", help="替换任务简报正文")
    update.add_argument("--ui-scope", choices=("none", "ios", "web", "v8", "design_spec"))
    for flag, field, label in (("owned-path", "owned_paths", "预约路径"),
                               ("shared-resource", "shared_resources", "手动预约的共享资源"),
                               ("depends-on", "depends_on", "上游任务编号")):
        group = update.add_mutually_exclusive_group()
        group.add_argument("--" + flag, dest=field, action="append", help=f"替换{label}，可重复")
        group.add_argument("--clear-" + field.replace("_", "-"), dest=field,
                           action="store_const", const=[], help=f"清空{label}")
    lead = command("lead", "查看、绑定或交接项目的 Rex Lead（仅人工）")
    lead.add_argument("operation", choices=("context", "inspect", "status", "new", "bind", "use-global",
                                            "forget-global", "open", "view", "unbind", "resolve", "listen"))
    lead.add_argument("--session-id")
    lead.add_argument("--lead-block")
    lead.add_argument("--group", help="新建分组名，与 --session-id 二选一")
    lead.add_argument("--agent", choices=("agy", "codex", "claude"))
    lead.add_argument("--mode", choices=("board3", "lead3"), default="board3")
    lead.add_argument("--target-ref", help="已确认的目标分支短名")
    lead.add_argument("--register", action="store_true", help="确认初始化尚未注册的项目")
    lead.add_argument("--external-listener", action="store_true", help=argparse.SUPPRESS)
    lead.add_argument("--share", action="store_true", help="将本对话设为其他项目可选的全局 Lead")
    lead.add_argument("--choose-repo", action="store_true", help="确认给无 Git 目录的对话指定项目")
    lead.add_argument("--expect", help="lead status 返回的项目绑定版本 generation")
    lead.add_argument("--confirm", help="已核对的对话指纹或待核对投递 ID")
    lead.add_argument("--outcome", choices=("received", "retry"))
    done = command("coder-done", "通知 Lead 审核已提交的任务分支，保持当前会话打开")
    done.add_argument("--summary", default="", help="本轮简短摘要（最多记录 200 字）")
    watch = command("watch-lead", "监听项目事件并唤醒指定的 Rex Lead 窗格")
    watch.add_argument("--session-id", required=True, help="显式指定 Rex 会话")
    watch.add_argument("--lead-block", required=True, help="Lead 窗格完整 ID")
    watch.add_argument("--events", default=watcher.DEFAULT_EVENTS, help="触发事件，默认 " + watcher.DEFAULT_EVENTS)
    watch.add_argument("--debounce", type=float, default=3.0, help="合并事件的秒数，默认 3")
    watch.add_argument("--poll-timeout", type=float, default=5.0, help="单次轮询等待秒数，默认 5")
    watch.add_argument("--from-seq", type=int, help="显式指定从该序号之后读取，可能重放历史")
    watch.add_argument("--consumer", help="持久游标名称，默认由会话与窗格确定")
    watch.add_argument("--once", action="store_true", help="完成一轮后输出 JSON 并退出")
    status = command("status", "列出项目任务或按操作号查询合入进度")
    lookup = status.add_mutually_exclusive_group()
    lookup.add_argument("--board-identity", action="store_true", help="查询 Rex 看板项目身份")
    lookup.add_argument("--op-id", help="仅查询此操作 UUID，不重复执行")
    show = command("show", "读取任务详情", task=True)
    show.add_argument("--with-merge", action="store_true", help="附带最近的合入操作")
    board = command("board", "实时任务看板，图形界面可按权限添加任务，按 q 退出")
    board.add_argument("--panel", choices=("all", "composer", "arch", "tasks"), default="all",
                       help="完整看板、任务录入、流程架构或任务列表，默认 all")
    board.add_argument("--once", action="store_true", help="输出一次快照后退出")
    board.add_argument("--workspace-root", type=Path, help=argparse.SUPPRESS)
    board.add_argument("--json", action="store_true", help="输出供 Rex Block 使用的只读任务摘要后退出")
    board.add_argument("--plain", action="store_true", help="纯文本快照，适合手机和非交互终端")
    board.add_argument("--osc-status", action="store_true", help="在本终端限量上报 OSC 7501 状态")
    web = command("web", "启动本地实时 Web 看板，默认只读，Ctrl+C 停止")
    web.add_argument("--allow-add", action="store_true", help="仅人工显式启用任务和附件录入")
    web.add_argument("--leaf", action="store_true", help="在当前终端用 Leaf 打开，退出 Leaf 后停止")
    workspace = command("workspace", "创建或聚焦一个三窗格 Rex 工作区")
    workspace.add_argument("--session-id", required=True, help="目标 Rex 会话编号")
    workspace.add_argument("--mode", choices=("board3", "lead3"), default="board3",
                           help="board3 录入、架构和任务，lead3 交互 Lead、架构和任务")
    for name, default_wait in (("events", 0), ("wait-events", 30)):
        events = command(name, "按序读取事件，读取本身不会推进游标")
        events.add_argument("--after", type=int, help="只返回该序号之后的事件，默认从已确认游标读取")
        events.add_argument("--timeout", type=float, default=default_wait,
                            help=f"最长等待秒数，默认 {default_wait}")
        events.add_argument("--consumer", help="使用指定消费者的独立持久游标")
        events.add_argument("--ack", type=int, help="显式确认已处理到的事件序号，需指定 --consumer")
    design = command("approve-design", "人工批准指定版本的设计提案", task=True)
    design.add_argument("--proposal-version", required=True, help="已核对的提案版本")
    accept = command("accept-ui", "人工确认当前候选的界面验收证据", task=True)
    accept.add_argument("--manifest", required=True, type=Path,
                        help="含 candidate_key 和 scenes 的 JSON 清单，证据路径相对于清单目录")
    request = command("request-merge", "提请单项合入，返回操作号与候选信息，等待人工确认", task=True)
    mode = request.add_mutually_exclusive_group()
    mode.add_argument("--op-id", help="重试时沿用的操作 UUID，首次省略则自动生成")
    mode.add_argument("--preview", action="store_true", help="只读预览，取消不留操作记录")
    merge = command("merge", "人工确认并快进合入已审查的固定提交，不推送", task=True)
    merge.add_argument("--op-id", required=True, help="request-merge 返回的一次性操作 UUID")
    merge.add_argument("--confirm", required=True, help="人工核对后填写完整的候选键 candidate_key")
    merge.add_argument("--enqueue", action="store_true", help="人工确认预览后只登记待执行操作")
    merge.add_argument("--version", type=int, help="预览的任务版本，入队时必填")
    merge.add_argument("--evidence-digest", help="预览的证据摘要，入队时必填")
    run_merge = commands.add_parser("_run-merge", description="执行已人工确认入队的单一合入操作")
    run_merge.add_argument("--op-id", required=True)
    command("cancel", "取消任务，保留分支与工作树", task=True)
    reconcile = command("reconcile", "按本地 Git 实际状态核对中断的合并操作")
    reconcile.add_argument("--adopt-merged", action="store_true",
                           help="同时登记已由外部合入目标分支的任务，不执行合并")
    preset = command("apply-preset", "将可信外部预设应用到本机项目配置")
    preset.add_argument("preset_path", type=Path, help="仓库外的可信预设 JSON 文件")
    command("doctor", "检查工具、项目状态目录和隔离设置，存在阻断项时退出码为 1")
    reopen = command("reopen", "将任务打回修复，保留原工作树", task=True)
    reopen.add_argument("--reason", required=True, help="打回原因及修复要求")
    dispatch = command("dispatch", "在独立工作树中派发编写任务", task=True)
    dispatch.add_argument("--note", help="追加到本轮 Coder 简报的补充说明")
    dispatch.add_argument("--session-id", help="目标 Rex 会话编号，使用 tab 时必填")
    dispatch.add_argument("--launch-mode", choices=("tab", "local"), default="tab",
                          help="默认新开 Rex Tab，指定 local 可在当前终端运行")
    command("seal", "校验并补封存已中断的 Coder 交付", task=True)
    command("prepare", "核对交付并准备候选提交", task=True)
    review = command("review", "对固定候选执行跨模型只读审查", task=True)
    for sub in (dispatch, review):
        sub.add_argument("--cli", choices=("agy", "codex"), help="指定模型命令行工具")
        sub.add_argument("--model", help="指定模型名称，需同时指定 --cli")
        sub.add_argument("--effort", help="指定推理力度，需同时指定 --cli codex")
    verify = command("verify-next", "验证队列中下一项可执行的任务")
    verify.add_argument("--simulator-udid", help="专用测试模拟器标识")
    cleanup = command("cleanup", "清理已合并或确认停止的已取消任务工作树", task=True)
    cleanup.add_argument("--force-ignored", action="store_true",
                         help="允许随工作树删除所有 Git 忽略项，仍拒绝未提交或未跟踪的源码")
    cleanup.add_argument("--allowed-generated-path", action="append", default=[],
                         help="明确允许移除的忽略生成物相对路径，可重复")
    ticket = commands.add_parser("_run-coder", description="由受信调度器使用一次性票据启动 Coder")
    ticket.add_argument("task_id")
    ticket.add_argument("--attempt-id", required=True)
    ticket.add_argument("--state-dir", type=Path, required=True)
    return parser


def _agent_spec(args):
    if not args.cli:
        if args.model is not None or args.effort is not None:
            raise UsageError("指定模型或推理力度时需要 --cli")
        return None
    if args.effort is not None and args.cli != "codex":
        raise UsageError("--effort 仅适用于 --cli codex")
    return agents.AgentSpec(args.cli, args.model, args.effort)


def _run_coder(repo, args):
    if not args.state_dir.is_absolute():
        raise UsageError("--state-dir 必须为绝对路径")
    if "REX_FLOW_ATTEMPT_TOKEN" in os.environ:
        raise PermissionError("持有任务令牌的进程不能启动包装器")
    previous = os.environ.get("REX_FLOW_STATE_DIR")
    os.environ["REX_FLOW_STATE_DIR"] = str(args.state_dir)
    try:
        with Database(repo) as db:
            return scheduler.run_ticket(db, args.task_id, args.attempt_id)
    finally:
        if previous is None:
            os.environ.pop("REX_FLOW_STATE_DIR", None)
        else:
            os.environ["REX_FLOW_STATE_DIR"] = previous


def _events(db, args, role, worker_task, token):
    if not math.isfinite(args.timeout) or args.timeout < 0:
        raise UsageError("等待秒数必须为非负有限值")
    if any(seq is not None and not 0 <= seq < 2**63 for seq in (args.after, args.ack)):
        raise UsageError("事件序号必须为非负的 64 位有符号整数")
    if args.consumer is not None and not args.consumer.strip():
        raise UsageError("消费者名称不能为空")
    if args.ack is not None:
        if role not in {"lead", "human"}:
            raise PermissionError("只有 Lead 或用户可确认事件游标")
        if not args.consumer:
            raise UsageError("确认游标需要 --consumer")
        db.acknowledge(args.consumer, args.ack)
    after = args.after if args.after is not None else (db.cursor(args.consumer) if args.consumer else 0)
    if not worker_task:
        return db.wait_events(after, args.timeout)

    # A scoped worker cannot read other tasks or be stranded behind their events.
    deadline = time.monotonic() + args.timeout
    while True:
        rows = db.wait_events(after, max(0, deadline - time.monotonic()))
        # A long poll can outlive the attempt, including when cancellation woke it.
        db.validate_token(role, token)
        visible = [row for row in rows if row["task_id"] == worker_task]
        if visible or not rows:
            return visible
        after = rows[-1]["seq"]


def run(args: argparse.Namespace):
    cmd = args.command
    repo = getattr(args, "repo", Path.cwd())
    if cmd == "board" and args.workspace_root is not None:
        authorize("lead")  # Only human workspaces can be restored in a fresh terminal.
        root = args.workspace_root
        if (not root.is_absolute() or not repo.is_absolute() or root.is_symlink()
                or args.panel == "all" or args.once or args.plain or args.osc_status or args.json):
            raise UsageError("工作区恢复需要明确的项目、状态目录与交互面板")
        from .config import state_root
        if "REX_FLOW_STATE_DIR" in os.environ and state_root() != root.resolve():
            raise UsageError("工作区状态目录已变化，请重新打开看板")
        from . import board
        previous = os.environ.get("REX_FLOW_STATE_DIR")
        os.environ["REX_FLOW_STATE_DIR"] = str(root)
        try:
            return board.run(repo, panel=args.panel, workspace=True)
        finally:
            if previous is None:
                del os.environ["REX_FLOW_STATE_DIR"]
            else:
                os.environ["REX_FLOW_STATE_DIR"] = previous
    if cmd == "board" and "REX_FLOW_ATTEMPT_TOKEN" in os.environ:
        # An authenticated worker may view only the equivalent of its own
        # show/events in Textual. Never fall back to the project-wide board.
        role = authorize("show")
        if (role not in {"coder", "reviewer", "verifier"} or args.once
                or args.plain or args.osc_status or args.json):
            raise PermissionError("任务令牌不能读取项目看板")
        from . import board
        with Database(repo, readonly=True) as db:
            db.validate_token(role, os.environ["REX_FLOW_ATTEMPT_TOKEN"])
        return board.run_worker_gui(repo, panel=args.panel)
    role = authorize(cmd)
    if cmd == "lead":
        from . import lead
        return lead.command(repo, args)
    if cmd == "board":
        from . import board
        if args.json:
            if args.plain or args.osc_status or args.panel != "all":
                raise UsageError("--json 不能与 --plain、--osc-status 或分面板同时使用")
            return board.block_snapshot(repo)
        return board.run(repo, once=args.once, plain=args.plain, osc_status=args.osc_status,
                         panel=args.panel)
    if cmd == "web":
        from . import web
        return web.run(repo, allow_add=args.allow_add, leaf=args.leaf)
    if cmd == "workspace":
        if "REX_FLOW_ATTEMPT_TOKEN" in os.environ:
            raise PermissionError("任务令牌不能打开项目工作区")
        if not args.session_id.strip():
            raise UsageError("请显式指定 --session-id")
        from . import rex_bridge
        # Resolve worktree aliases and check the WAL before opening any panes.
        with Database(repo, readonly=True) as db:
            main = db.repo
        return rex_bridge.open_workspace(args.session_id, main, args.mode)
    if cmd == "doctor":
        return scheduler.doctor(repo)
    if cmd == "apply-preset":
        return scheduler.apply_preset(repo, args.preset_path)
    if cmd == "_run-coder":
        return _run_coder(repo, args)
    if cmd == "dispatch" and args.launch_mode == "tab" and not (args.session_id or "").strip():
        raise UsageError("派发到 Rex 需要 --session-id，本地运行请显式指定 --launch-mode local")
    if cmd == "init":
        init_project(repo, args.target_ref)
    readonly = cmd in {"status", "show"} or (cmd == "request-merge" and args.preview)
    with Database(repo, readonly=readonly) as db:
        if role in {"lead", "human"} and cmd not in {"status", "show", "events", "wait-events", "_run-merge"}:
            from .lead import check_origin
            check_origin(db.directory, role, cmd)
        token = os.environ.get("REX_FLOW_ATTEMPT_TOKEN")
        worker_task = db.validate_token(role, token) if token else None
        if cmd == "init":
            return db.config
        if cmd == "add":
            return db.add(args.title, brief=args.brief, owned_paths=args.owned_path,
                          shared_resources=args.shared_resource, depends_on=args.depends_on,
                          ui_scope=args.ui_scope, attachment_paths=args.attach)
        if cmd == "update":
            fields = {name: getattr(args, name) for name in
                      ("title", "brief", "owned_paths", "shared_resources", "depends_on", "ui_scope")}
            if all(value is None for value in fields.values()):
                raise UsageError("请至少指定一个要更新的字段")
            return db.update(args.task_id, **fields)
        if cmd == "coder-done":
            return db.notify_coder_ready(worker_task, token=token, summary=args.summary)
        if cmd == "watch-lead":
            try:
                return watcher.watch_lead(db, args.session_id, args.lead_block, debounce=args.debounce,
                                          events=args.events, from_seq=args.from_seq, consumer=args.consumer,
                                          poll_timeout=args.poll_timeout, once=args.once)
            except watcher.InvalidOptions as exc:
                raise UsageError(str(exc)) from exc
        if cmd == "status":
            if args.board_identity:
                authorize("board")
                if worker_task:
                    raise PermissionError("任务令牌不能查询项目身份")
                from . import board
                return board.identity(db.config, db.directory)
            if args.op_id is not None:
                if worker_task:
                    raise PermissionError("任务令牌不能查询合入操作")
                return db.operation_status(args.op_id)
            return [db.task(worker_task)] if worker_task else db.tasks()
        if cmd == "show":
            if worker_task and worker_task != args.task_id:
                raise PermissionError("当前令牌无权查看该任务")
            task = db.task(args.task_id)
            if args.with_merge:
                if worker_task:
                    raise PermissionError("任务令牌不能查询合入操作")
                task["merge_op"] = db.latest_operation(args.task_id)
            return task
        if cmd in {"events", "wait-events"}:
            return _events(db, args, role, worker_task, token)
        if cmd == "approve-design":
            return db.approve_design(args.task_id, args.proposal_version)
        if cmd == "accept-ui":
            return db.accept_ui(args.task_id, args.manifest)
        if cmd == "request-merge":
            if args.preview:
                return db.preview_merge(args.task_id)
            return db.request_merge(args.task_id, op_id=args.op_id)
        if cmd == "merge":
            if args.enqueue:
                if args.version is None or not args.evidence_digest:
                    raise UsageError("入队必须指定 --version 与 --evidence-digest")
                return db.enqueue_merge(args.task_id, args.op_id, args.confirm,
                                        args.version, args.evidence_digest)
            if args.version is not None or args.evidence_digest is not None:
                raise UsageError("预览版本和证据摘要只能用于 --enqueue")
            return db.merge(args.task_id, args.op_id, args.confirm)
        if cmd == "_run-merge":
            return db.run_queued_merge(args.op_id)
        if cmd == "cancel":
            return db.cancel(args.task_id)
        if cmd == "reconcile":
            return db.reconcile(adopt_merged=args.adopt_merged)
        if cmd == "reopen":
            return db.reopen_for_fix(args.task_id, args.reason)
        if cmd == "dispatch":
            extra = {"note": args.note} if args.note is not None else {}
            return scheduler.dispatch_coder(db, args.task_id, session_id=args.session_id,
                                            coder_spec=_agent_spec(args), launch_mode=args.launch_mode, **extra)
        if cmd == "seal":
            return db.seal_stalled_coding(args.task_id)
        if cmd == "prepare":
            return db.prepare(args.task_id)
        if cmd == "review":
            return scheduler.review_task(db, args.task_id, spec=_agent_spec(args))
        if cmd == "verify-next":
            lease = {"udid": args.simulator_udid} if args.simulator_udid is not None else None
            return scheduler.process_verify_queue(db, simulator_lease=lease, limit=1)
        if cmd == "cleanup":
            extra = {"force_ignored": True} if args.force_ignored else {}
            return scheduler.cleanup_task(db, args.task_id,
                                          allowed_generated_paths=args.allowed_generated_path, **extra)
        raise UsageError("未知命令")


def main(argv=None) -> int:
    try:
        args = build_parser().parse_args(argv)
        result = run(args)
        if args.command not in {"board", "web"} or (args.command == "board" and args.json):
            print(canonical_json(result))
        if args.command == "doctor" and any(item["ok"] is not True for item in result):
            return 1
        return 0
    except UsageError as exc:
        code, message = 2, str(exc)
    except PermissionError as exc:
        code, message = 3, f"权限不足。{exc}"
    except (OSError, ValueError, sqlite3.Error, OverflowError) as exc:
        code, message = 1, f"操作失败。{exc}"
    except KeyboardInterrupt:
        code, message = 130, "操作中断，请核对任务状态"
    print(canonical_json({"error": message}), file=sys.stderr)
    return code
