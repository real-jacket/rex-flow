# rex-flow

[English](README.md) · **简体中文**

rex-flow 是一款管理多个 AI 编程任务的社区 **[Rex](https://www.superlogical.com/rex) Lua 插件**，配有 Python 命令行工具。你在 Mac 或 iPhone 上写需求、贴截图，Lead 对话负责补全任务和派发。每个任务在独立的 Git 工作树中开发，经过另一种模型审查、串行测试和必要的界面验收，最后由你确认合入本地分支。

[安装与试用](#安装与试用) · [安装插件](#安装-rex-插件) · [绑定 Lead](#绑定-lead) · [操作手册](docs/USAGE.zh-CN.md) · [手机看板](docs/tui-board-shots/tasks-mobile.png) · [Web 看板](docs/rex-web-desktop.png)

![终端任务列表和详情并排显示，可按状态筛选并查看当前任务的下一步操作](docs/tui-board-shots/tasks-desktop.png)

## 从录入到合入

以「给搜索框加一个清空按钮」为例，你可以先在看板上传一张截图。Lead 读完需求后补上验收条件，预约搜索组件和测试文件。其他任务可以在不争用这些文件和共享资源的前提下并行开发。你可以从任务详情查看当前提交、受阻原因、审查结果和下一步命令。

```mermaid
flowchart TD
    A["终端看板 · CLI · 允许录入的 Web 看板"] --> B["本机项目队列 · SQLite"]
    B -->|监听器汇总任务提醒| C["Lead 对话"]
    C -->|补全需求与预约路径| B
    C -->|派发| D["Coder · 独立 Git 工作树"]
    D --> E["核对变更范围，变基并固定候选提交"]
    E --> F["Reviewer · 跨模型只读审查"]
    F -->|通过| G["Verifier · 串行运行项目测试"]
    F -->|需修改，重新派发| D
    G -->|涉及界面| H["人工验收界面"]
    G -->|无需界面验收| I["待确认"]
    H --> I
    I -->|人工核对候选| J["本地快进合入"]
```

- **任务隔离**　派发前检查依赖、预约路径和共享资源。未填路径时，该任务独占仓库。默认同时运行 1 个 Coder。
- **证据对应到提交**　审查、测试和验收绑定同一候选。目标分支或候选提交变化后，旧批准不能直接复用。
- **人工保留决定权**　Lead 可以派发和提请合入。设计批准、界面验收和最终合入由人确认。合入只执行本地 `ff-only`，不会自动推送远端。

## 安装与试用

在 Mac 上准备 Git 和 Python 3.14。基础命令和纯文本快照只用 Python 标准库，交互式看板使用 Textual 和 Rich。

```bash
git clone https://github.com/real-jacket/rex-flow.git
cd rex-flow
python3.14 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
export PATH="$PWD/.venv/bin:$PWD/bin:$PATH"
rex-flow --help
```

上面的 `PATH` 只在当前终端生效。长期使用可将安装目录下的 `bin` 加入 shell 的 `PATH`，保留同级 `.venv` 供看板自动加载。

### 在临时项目中试一条任务

这段示例会新建一个临时 Git 仓库和独立状态目录。无需绑定 Lead 或登录模型服务，也不会启动 Agent。

```bash
(
  set -e
  demo="$(mktemp -d)"
  echo "演示目录 $demo"
  git init -q -b main "$demo/project"
  cd "$demo/project"
  git -c user.name=Demo -c user.email=demo@example.invalid commit -q --allow-empty -m "初始提交"
  export REX_FLOW_STATE_DIR="$demo/state"
  rex-flow init --target-ref main
  rex-flow add "给搜索框加一个清空按钮" --owned-path web/search --ui-scope web
  rex-flow board
)
```

看到 `T-001` 处于「待派发」就说明录入成功。按 `i` 新建下一条，首行写标题，`Ctrl+J` 换行补充简报，`Enter` 入队。按 `Esc` 返回列表，`q` 退出。只想查看快照可将最后一条命令换成 `rex-flow board --once --plain`。退出后演示数据保留在打印出的临时目录中。

## 安装 Rex 插件

Lua 模块在 Rex 主机上注册 7 个[自定义动作](https://www.superlogical.com/rex/docs/customize/actions)。Python 看板运行在普通终端窗格中，兼容 Rex Server 1.0.1。Rex Server 1.1.0-preview.4 还支持[重启后恢复看板并重连已核验的 Lead](docs/USAGE.zh-CN.md#server-restore)，也可单独试用[只读 Lua Block](docs/USAGE.zh-CN.md#native-block)。

完成安装后，在 rex-flow 目录执行 `pwd`，用输出的绝对路径替换下方示例路径。将片段加入主机上的 [Rex 配置文件](https://www.superlogical.com/rex/docs/customize/config)，通常为 `~/.config/rex/init.lua`。同一配置只加载一次。

```lua
local root = "/absolute/path/to/rex-flow"
dofile(root .. "/lua/rex_flow_plugin.lua").setup {
    bin = root .. "/bin/rex-flow",
}
```

先运行 `rex --autostart=false config check`，检查通过后在同一主机运行 `rex config reload`。打开命令面板搜索 `rex-flow`，可查看[全部动作与排查说明](docs/USAGE.zh-CN.md#rex-actions)。

## 绑定 Lead

**Rex 分组决定对话放在哪里，Git 工作树决定任务属于哪个项目。** 单独运行 `rex-flow board` 可以查看和录入任务。需要自动提醒 Lead 时，再按下面的步骤绑定。

1. 在 Mac 的 Rex 中按 `⇧⌘P`，搜索「打开任务看板」。
2. **已有专用对话**可直接使用当前对话，或依次选分组和窗格。向导从对话工作目录识别 Git 主工作树。对话位于仓库外时，再手动选择项目。**新建对话**则先选项目、Agent 和已有或新建的分组。
3. 核对完整目录、目标分支和待处理任务数，再确认绑定。全局 Lead 也要按项目授权。只想浏览已登记项目时，选择「仅查看看板」。
4. 在 `board3` 的左上窗格录入任务，右上查看流程，下方查看任务列表。Mac 可拖入图片，iPhone 可切到录入窗格后用 Rex 的 Compose 发送图文。

托管监听会合并短时间内的提醒，等待专用对话离开焦点并报告空闲后再发送。请勿在该对话保留未发草稿。对话离线或需要交接时，使用「管理 Lead」或先运行 `rex-flow lead status`。[查看绑定与恢复步骤](docs/USAGE.zh-CN.md#lead-setup)

## 接入实际项目

完整的跨模型流程需要本机可用的 Rex、Codex CLI（`codex`）和 Antigravity CLI（`agy`）。Lead 也可使用 Claude Code。目标分支应已有至少一次提交。

```bash
# 在要管理的项目根目录中运行，main 换成实际目标分支
rex-flow init --target-ref main
rex-flow doctor
rex-flow board
```

首次注册后，**先配置项目测试命令再派发**。默认 `verify_cmd` 为空，验证阶段会阻止继续。请人工核对[外部预设和验证要求](docs/USAGE.zh-CN.md#verification-policy)，特别是工程路径、共享资源和 iOS 隔离规则。

| 阶段 | 谁来操作 | 常用命令 |
| --- | --- | --- |
| 录入与派发 | 人或 Lead | `add`、`update`、`dispatch`。涉及设计规范时，先由人执行 `approve-design` |
| 准备与检查 | 人发起，工具执行 | `prepare`、`review`、`verify-next`，按需 `accept-ui` |
| 合入与清理 | 人或 Lead 提请，人确认 | `request-merge` → 核对操作号和候选键 → `merge` → `cleanup` |

项目配置、SQLite 状态、附件副本、工作树和审查证据默认存放在 `~/.local/state/rex-flow/<project_id>/`。同一项目的面板和监听应使用相同的状态根目录。不要分享 Web 看板的完整授权链接。

## 开发与文档

- [操作手册](docs/USAGE.zh-CN.md)涵盖命令、附件、快捷键、故障恢复和合入流程。克隆后可在浏览器打开 [docs/index.html](docs/index.html) 查阅交互版。
- [Lead 操作指南](skills/rex-flow-lead/SKILL.md)说明角色分工和交接要求。[看板截图](docs/tui-board-shots/README.md)展示不同终端尺寸的布局。
- [Python 核心](src/rex_flow/)负责调度、Git 操作、状态存储和看板。[Lua 插件](lua/)负责 Rex 命令面板、对话选择和客户端交互。

确保本机可用 Rex CLI，在 rex-flow 仓库根目录运行完整测试集。

```bash
.venv/bin/python -m unittest discover -s tests -q
```
