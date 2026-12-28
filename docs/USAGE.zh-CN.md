# rex-flow 本地操作手册

[English](USAGE.md) · **简体中文**

`rex-flow` 是一套基于 Superlogical Rex 的跨项目多 Agent 编排工具。所有状态、隔离 worktree 和审查证据均保存在仓库外的 `~/.local/state/rex-flow/<project_id>/`，不污染目标项目 Git 仓库。

[安装和演示](../README.zh-CN.md#安装与试用) · [任务流程](../README.zh-CN.md#从录入到合入) · [首次绑定 Lead](#lead-setup) · [服务器重启](#server-restore) · [只读预览](#native-block) · [项目验证配置](#verification-policy)

下文的 `REPO` 指要管理的项目。在该项目的主工作树中执行以下命令，确认路径与本地目标分支。尚未注册时，可先按[首次接入步骤](#verification-policy)操作，或通过 Rex 的绑定向导确认注册。

```bash
REPO="$(git rev-parse --show-toplevel)"
echo "$REPO"
git branch --show-current
```

---

## 一、如何打开 / 重新打开看板（误删 Tab 时直接用这里）

### 1. 打开三窗格工作区（iPhone 和 Mac）

接入 [Rex 原生命令面板](#rex-actions) 后，点「打开任务看板」。首次会先[选择 Lead](#lead-setup)，已绑定时直接检查并恢复监听。Mac 和 iPhone 在同一 Rex 会话中打开同一项目、使用相同状态目录时，共用一个 `board3` 标签页。再次打开会回到原工作区。想独立使用单窗时，直接执行 `rex-flow board`。

在 iPhone 上左右滑动或使用 Rex 窗格切换器，依次查看「任务录入」「流程架构」「任务看板」。需要用 Compose 发送图文时，先切到「任务录入」。同一录入窗格中的草稿可跨端接着写，Compose 里还没发送的文字仅在本机可见。iPad 上的窗格排列由 Rex 决定。

单窗与三窗格共用同一项目的已入队任务。未提交的草稿保存在各自的录入进程中，切换窗格或重新聚焦同一工作区可继续编辑，关闭录入进程后无法恢复。打开工作区可能改变共享会话的活动标签，不重排已有单窗。

在任意终端执行以下命令；如果目标会话里已经存在同类工作区会自动聚焦，被删掉则会立即重建：

```bash
# 1) 选择目标会话，记录完整 session:… ID
rex --autostart=false session list --short=false
REX_SESSION_ID='session:替换为目标分组的完整ID'

# 2) 重新打开「三窗格看板」（任务录入 + 流程架构 + 任务列表）
rex-flow workspace \
  --repo "$REPO" \
  --session-id "$REX_SESSION_ID" \
  --mode board3

# 3) 或打开「总控三窗格」（交互式 Lead + 流程架构 + 任务列表）
rex-flow workspace \
  --repo "$REPO" \
  --session-id "$REX_SESSION_ID" \
  --mode lead3
```

新建 `board3` 的上排左侧是录入，右侧是架构，左右宽度为 **40:60**。下排任务列表与详情占满整行，上下高度为 **43:57**。录入窗保留最近 3 条回执。任务窗格宽度达到 72 列时每行一条任务，达到 100 列时并排显示详情。窄屏每条占两行，点任一行可查看详情。`lead3` 保持左侧交互式 Lead、右侧上下两窗的原布局。重新聚焦已有工作区不会重排窗格。

直接运行 `workspace` 只安排窗格，不创建项目绑定。可以从 Rex 的「管理 Lead」接管已有的专用对话，也可以在未托管项目中[手动启动事件监听](#watch-lead)。

### 2. 打开单窗响应式看板（Mac 单窗 & iPhone Rex 同步适用）

```bash
# 在当前终端直接进入完整单窗看板（自动适配 Mac 宽屏与 iPhone 48×44 窄屏）
rex-flow board --repo "$REPO"

# 只显示单个模块（用于自定义拆分 Rex Panel）
rex-flow board --repo "$REPO" --panel composer   # 任务录入
rex-flow board --repo "$REPO" --panel arch       # 8 站流程架构与实时事件
rex-flow board --repo "$REPO" --panel tasks      # 任务列表与详情

# 仅打印一次纯文本快照（适合手机快速瞄一眼或脚本查询）
rex-flow board --repo "$REPO" --once --plain
```

### 3. 在 Mac 或 iPhone 查看实时 Web 看板

[桌面截图](./rex-web-desktop.png) · [手机宽度截图](./rex-web-mobile.png)（隔离项目的浏览器实测）

在已注册的项目目录中，按用途选择一条命令。也可追加 `--repo /绝对路径` 指定项目。

```bash
rex-flow web              # 默认只读，打印本地链接
rex-flow web --leaf       # Mac 可选，在当前终端使用已安装的 Leaf 浏览器
rex-flow web --allow-add  # 仅人工，允许提交新任务及其附件
```

1. 在 Mac 浏览器打开终端里的完整链接，或在 iPhone 的 Rex 终端中点击该 localhost 链接。需要支持本地端口转发并保留链接中 `#` 后的授权信息。手机真机的端口转发和文件选择仍待验证。
2. 点工位或「需处理」筛选，再点任务查看冲突文件、预约路径和建议命令。前台每 3 秒检查一次，网络异常会保留最后一次快照并提示。任务移出筛选时，正在阅读的详情仍指向原编号。看板不消费事件，也不执行建议命令。
3. 开启录入后，点「新建任务」，填写标题、多行简报、每行一条预约路径和界面范围。未填路径时派发将独占仓库。通过网页选择器添加图片或文件，最多 12 个、共 64 MiB。提交时上传并按现有规则保存私有快照。网页不读取主机上手填的附件路径，Rex 原生输入框粘贴的路径仍走原有 TUI 录入。
4. 点击「加入任务队列」后核对返回的任务编号。若网络中断，先查看任务列表，同一服务内未修改的草稿可原样重试。关闭网页或重载会丢失未提交的草稿。已开启的 `watch-lead` 可以收到新建事件。网页没有派发、批准、验收或合入操作。

服务只绑定本机回环地址和随机端口。**完整链接等同于该看板的访问权限**，请勿转发、录屏展示或在共享窗格开启录入。人类与无任务令牌的 Lead 可启动只读模式，持有任务令牌的进程不能打开项目网页。终端按 Ctrl+C 停止，Leaf 模式退出浏览器时停止。服务重启后请使用新链接。仅关闭普通浏览器标签不会停服。

<a id="rex-actions"></a>

### 4. 可选：接入 Rex 原生命令面板（Mac + iOS 一键唤起）

按[安装 Rex 插件](../README.zh-CN.md#安装-rex-插件)加载模块。可在 `setup` 表中额外设置 `repo = "/path/to/your-repo"`，作为没有打开窗格时的默认项目。保留整个安装目录，入口文件会从同级目录加载 `lead.lua`，看板和任务命令需要 `bin/rex-flow` 及 Python 包。

在 Mac 的 Rex 中按 `⇧⌘P` 搜索 `rex-flow`，或用 `rex actions` 核对服务器已加载的动作。若未出现以下 7 项，请确认配置路径、插件绝对路径、命令执行权限和重载结果。重载配置会影响连接到同一服务器的客户端。

- `rexflow_lead`：管理 Lead，重连、交接、解除绑定或核对中断的投递
- `rexflow_workspace`：打开工作区 · 三窗格或只读（选择 `board3`、`lead3` 或「仅查看看板」）
- `rexflow_board`：打开或复用同一项目的 `board3`，Mac 和 iPhone 共用
- `rexflow_web`：打开或聚焦本项目只读 Web 服务标签，点击其中的链接查看
- `rexflow_add`：弹窗输入标题并加入任务队列
- `rexflow_status`：查看任务列表与详情
- `rexflow_confirm_merge`：预览固定候选并二次确认合入

**兼容性与限制**　默认插件使用 [Rex 自定义动作](https://www.superlogical.com/rex/docs/customize/actions)和[原生输入与选择器](https://www.superlogical.com/rex/docs/customize/custom-ui)。已用 Rex Server 1.0.1 在隔离配置中验证注册。默认关闭下方的实验性 Block，无需第三方插件管理器。动作只接受本机分组。选择器最多支持 2,000 项，任务选择已分页，分组和对话选择尚未分页。

如需停用，先在「管理 Lead」核对未决投递并按需解除绑定，再移除安装片段、检查并重载配置。移除入口不会清理任务、工作树或终止已运行的进程。

<a id="native-block"></a>

#### 可选试用只读 Lua Block

在浏览器打开仓库内的[五种真实渲染预览](rex-native-preview.html)，可切换桌面分栏、分屏列表、窄屏列表、窄屏详情和待确认筛选。画面从隔离服务导出，使用演示数据，48 列模拟窄窗。

Mac 客户端和 Server 分别编号。例如[官方 Mac Snapshot 1.0.3 构建 2528](https://blob.superlogical.com/public/rex-app/snapshot-arm64/appcast.xml) 内含 [Rex Server 1.1.0-preview.4](https://www.superlogical.com/rex/changelog?platform=server)。用 `rex --autostart=false server status --json` 查看运行中服务的 `rex_version`，用 `rex version` 查看当前 CLI 版本。在 [Settings → Server → Server Version](https://www.superlogical.com/rex/docs/reference/mac-settings) 切换服务前请先保存工作，重启服务可能中断正在运行的程序。

从仓库根目录运行以下命令，可同时验证只读 Block 和工作区恢复。测试使用独立配置、临时项目和私有套接字，只重启测试服务器。传入稳定版 1.0.1 时会检查是否忽略实验声明，并跳过服务器重启测试。

```bash
REX_BIN="/绝对路径/预览版/rex" .venv/bin/python -m unittest \
  tests/test_rex_block.py tests/test_rex_restore.py -v
```

如需在**可信的预览服务器**上启用，保留上面的 7 个动作，在其 `init.lua` 同级创建 `rex_flow_preview.lua`。填写绝对路径，选择一个已用 `rex-flow init` 注册的项目。模块加载时会校验项目。可访问这个 Block 的客户端能看到任务标题、状态、原因和简报摘要，请确认这些用户都能查看该项目。

```lua
local root = "/absolute/path/to/rex-flow"
dofile(root .. "/lua/rex_flow_block.lua").setup {
    bin = root .. "/bin/rex-flow", repo = "/absolute/path/to/project",
}
```

在该服务器的 `init.lua` 加入以下声明，Block 会在独立 Lua 模块中运行。

```lua
if rex.plugin then
    rex.plugin{name="io.github.real-jacket.rexflow", module="rex_flow_preview"}
end
```

运行 `rex --autostart=false config check`，通过后执行 `rex --autostart=false config reload`。确认 `rex block types` 已列出 `io.github.real-jacket.rexflow.board_<key>`。16 位后缀对应 `rex-flow --repo "$REPO" status --board-identity` 输出的 `key`，由主仓库、状态目录和目标分支共同决定。停用时关闭相关窗格，移除声明并重载。

在命令面板选择 **rex-flow · 打开工作区 · 三窗格或只读 → 仅查看看板**，再选择项目。也可使用第一节查到的完整分组 ID 执行以下命令。

```bash
rex-flow --repo "$REPO" lead view --session-id "$REX_SESSION_ID"
```

此入口打开或聚焦匹配的标签页，不绑定或唤醒 Lead。仅当运行中的服务已注册该项目的终端 Block 时才使用它。CLI 或服务版本不支持、模块未加载、项目不匹配时，使用常规的只读任务窗格。创建失败不会自动重试。

Block 每 5 秒通过 `rex-flow board --json` 刷新一次，最多展示最近更新的 100 条任务，筛选计数也限于这些任务。**↑↓** 或 **j/k** 选择，**←→** 筛选，**Enter** 看详情，**Esc** 返回，**r** 刷新。108 列起并排显示列表和详情，低于 64 列时每条任务占两行，最小支持 40 × 12。预览版支持键盘操作。触屏、录入、附件和 Lead 管理继续使用常规看板。

[原生界面评估与实测](REX-NATIVE-UI-REVIEW.md)比较了两种任务列表的按键响应、刷新开销和手机布局。

<a id="lead-setup"></a>

### 5. 第一次进入与交接 Lead

**打开任务看板** 优先按发起操作的本机窗格目录识别 Git 主工作树。没有窗格时可使用配置中的 `repo`，也可省略它并在向导中选项目。原生动作按本次选择操作，不会改写个人 Rex 配置。

1. **使用当前对话 / 选择已有对话**　只选专用、无未提交草稿的交互式 Agent。后者先选分组，再选具体窗格。核对对话所在项目的完整路径、目标分支和待处理数量。对话不在 Git 工作树内时，须手动指定项目。已有对话的启动环境保持原样。
2. **新建 Lead 对话**　选择项目或输入本机绝对路径，选 Codex、Claude Code 或 Antigravity CLI，再选已有 Rex 分组或新建分组。即使没有已打开的 Rex 窗口也能新建。未注册项目须输入目标分支，确认后才初始化。新建进程带 `REX_FLOW_ROLE=lead`，不会自动跳过权限提示。若首次启动需要登录或信任目录，完成后选择已有对话，避免重复新建。
3. **全局 Lead**　绑定时可额外选「绑定并设为全局候选」。其他项目须通过「使用全局 Lead」逐个确认后才会送出任务信息。更换或移除候选不改变已授权项目。全局 Lead 需按提醒中的仓库、状态目录和分组操作，不能用当前目录代替目标项目。
4. **仅查看看板**　打开已注册项目的任务列表与详情，不显示录入框，不新建或更改绑定，也不启动监听。
5. **交接与恢复**　点顶栏可查看管理入口。在 Rex 快捷操作中选「管理 Lead」重连、改选对话或解除绑定。交接不会关闭旧对话，已派发的任务继续运行。每个项目只允许一个监听，旧的手动监听须先停止。直接运行 `rex-flow lead status` 可查绑定和监听状态，`rex-flow lead open` 可重连已确认的对话并打开看板。

首次绑定或切换到另一个对话时，发送当前仍在排队、受阻、停滞或待合入的任务摘要，忽略旧事件。之后合并 3 秒内的触发，投递成功才确认。重连同一对话保留进度。看板已打开时可切到其他标签让专用对话在后台接收提醒。

| 顶栏 | 如何处理 |
| --- | --- |
| 在线 | 已确认接收条件，等待任务变化 |
| 忙碌 | 对话正在工作、处于焦点或上一条提示尚未得到新空闲报告。先完成当前交互并切回看板 |
| 待就绪 | 未收到与进程匹配的可靠空闲状态。可检查 Agent 的 Rex 状态集成，或手动拉取 `rex-flow status` |
| 离线 / 未绑定 | 用「管理 Lead」重连或选择新对话。已入队的任务仍在项目中 |
| 待核对 | 先查看目标输入区和历史。在「管理 Lead」确认已经收到，或确认未收到并清空草稿后允许重试 |

Rex 不能可靠判断后台 Agent 是否留有草稿。不要把专用 Lead 当作日常输入窗格。管理操作只向人工身份开放，Lead 只可提请合入。设计批准、界面验收和最终合入仍由人工完成。

**不修改 Rex 配置时**，可以在普通终端使用同一套绑定逻辑。以下示例仅适用于已注册、目标分支为 `main`、且首次绑定的项目。先核对状态输出，确认 `registered` 为真、`generation` 为 `none`，并核对 `pending` 数量。第二条命令会实际创建分组和对话，第三条启动监听并打开看板。

```bash
rex-flow --repo "$REPO" lead status
rex-flow --repo "$REPO" lead new --agent codex --group "工程组" --target-ref main --expect none
rex-flow --repo "$REPO" lead open
```

已有分组可将 `--group "工程组"` 换成 `--session-id "session:完整ID"`。已绑定的项目只需运行最后一条。若创建回执不明确，请先检查分组和 `lead status`，避免重复创建。

<a id="server-restore"></a>

#### Rex Server 重启后

仅重开 Mac 或 iPhone 客户端，原程序仍在服务器上运行。重启服务器时，Rex 先[恢复会话和窗格](https://www.superlogical.com/rex/docs/features/session-restore)，再根据各程序的恢复记录启动它们。以下行为已在 Rex Server 1.1.0-preview.4 验证。

1. 加载插件后，本版启动的**看板窗格**会把项目、面板名和状态目录写进启动参数。`rexflow-board` [恢复规则](https://www.superlogical.com/rex/docs/customize/resume-rules)只允许本安装目录的看板命令。升级前启动的窗格要重新启动一次才能匹配。主动关闭的标签、输入框草稿、筛选和滚动位置不会随程序恢复。
2. 原分组的「流程架构」窗格启动时检查**已绑定的 Lead**，离线期间每 15 秒重试。若 Agent 已由 Rex 恢复，rex-flow 会核对主机、分组、窗口、窗格、目录和程序。进程或服务器实例变化后，还要有前后相同的可信对话 ID。通过后仅恢复一个监听，沿用事件进度。单窗和只读列表不会启动监听。
3. 若原窗格只剩 Shell、没有可信对话 ID 或已换对话，使用**「管理 Lead」**核对并选择正确对话。若显示「待核对」，先确认上次提醒是否已送达。系统不会猜测当前焦点、启动另一个 Agent 或重发结果不明的提醒。

顶栏显示「在线」代表当前可以接收提醒。判断重启后能否自动重连，还要检查 Agent 窗格是否已有可信的对话恢复记录。

| 现象 | 处理方式 |
| --- | --- |
| 手动关闭了看板标签 | 选择「打开任务看板」沿用原绑定。只想浏览时选「仅查看看板」。 |
| 标签已恢复，窗格里只剩 Shell 提示符 | 检查服务是否加载恢复规则、安装路径是否仍有效。直接重开只会聚焦旧标签。确认旧 `board3` 的三个窗格都是空闲 Shell 后，关闭该看板标签再重新打开。保留独立的 Lead 对话。 |
| 看板恢复了，Lead 仍离线 | 在「管理 Lead」核对原对话。进程变化且没有可信对话 ID 时，重新选择正确对话。无需另起监听。 |

在服务器主机上运行 `rex --autostart=false config check` 检查规则，用 `rex-flow --repo "$REPO" lead status` 查看监听状态。需要诊断单个窗格时，用完整 ID 执行 `rex --autostart=false block call -s "$sid" -b "$bid" program_resume_records`，检查 `chosen`、`trusted` 和 `rule`。**完整输出可能含私密参数或环境变量，请勿公开。** 如需停用看板恢复规则，在插件的 `setup` 表中加入 `resume = false`，检查配置后重载。此选项不会解绑 Lead。

---

## 二、看板交互与快捷键

**在终端里新建任务**　单窗按 `i`，或点 `❯`、输入区空白处。`board3` 左上录入窗默认就能打字。第一行写标题，后续行自动成为简报。长句会自动折行，不会被拆成简报。普通粘贴只填入草稿，检查后按 `Enter` 或点「入队」。成功后输入框留在原位，可以接着写下一条。

独立「任务录入」窗格会随终端高度调整输入框。`48×44` 下默认可写 22 行，长文展开到 33 行后在框内滚动。`56×18` 下可见 7 行，留出操作栏、提交提示和最近三条回执。单窗总览仍从一行开始，随内容展开。Rex 原生 Compose 编辑框的高度由客户端控制。

**在 iPhone 上浏览时收起键盘**

在 Rex 的 [Settings → Keyboard](https://www.superlogical.com/rex/docs/reference/ios-settings) 保持 `Open Keyboard Manually` 关闭，其他标签页仍可点按唤起键盘。若希望返回终端时不自动弹出，可关闭 `Keep Keyboard Open`。这两项会影响这台设备上的所有 Rex 终端。看板不会替你修改设置。若保留默认点按行为，Rex 可能在看板收到点击前就弹出键盘。

若已允许 [Settings → General → Remote Control](https://www.superlogical.com/rex/docs/reference/ios-actions)，看板会在轻点「新建任务」的输入框、`❯`、命令或附件路径输入框时请求显示键盘。点任务、筛选、流程工位或回到浏览窗格时会请求收起。只有当前聚焦窗格由已连接的 iOS 客户端控制时才会向它发送请求。若未授权或正在其他设备上控制窗格，可以手动点 Rex 的键盘按钮或使用 Compose。

**用 iPhone 的 Rex 原生编辑框发送**

1. 选中可写的单窗看板，或切到 `board3` 的「任务录入」窗格。架构和列表窗格不支持录入。已有草稿时，发送的正文会插入光标处或替换选区，随原草稿一起提交。
2. 在 Rex 键栏上滑或点「Compose」，写标题和多行简报，可同时选图。点「发送」后，Rex 依次传入附件路径、正文和回车。单窗在架构页、任务页或详情中收到粘贴也会回到总览录入。
3. 看到「已加入 T-…」就完成了，无需再按一次回车。只有图片、缺少标题时请补写标题。其他文件或路径不明确时，先确认附件，再点「入队」。若打开了命令栏或附件清单，输入会交给当前编辑器，回车不会创建任务。

同一 Rex 窗格里的看板草稿可以在手机和电脑上接着编辑。Rex 原生编辑框内**尚未发送**的内容只在客户端可见。只想先填草稿时，用普通粘贴或「插入照片」，也可以直接点看板里的「换行」分行输入。

- 按 `Ctrl+J` 换行。支持区分组合键的终端也可以用 `Shift+Enter` 或 `Alt+Enter`。如果终端只发送普通回车，可以在行尾输入 `\` 再按回车，反斜杠会被换行替代。
- `Ctrl+A` / `Ctrl+E` 移到行首 / 行尾。`↑` / `↓` 优先在文字中移动，在首行向上翻看历史，在末行向下返回。回到最新位置会恢复未发草稿和光标。
- `Tab` / `Shift+Tab` 切换焦点。打开命令栏或附件清单后，焦点会在其中循环。用鼠标滚轮或客户端转发的滑动滚动列表和详情，单击或轻点任务行查看详情。
- 当前窗口只在内存中保留最近 50 条成功入队的主框文字。回看历史不会恢复附件、预约路径或界面范围。

| 按键 | 功能 |
| :--- | :--- |
| `i` | 进入任务输入框，继续编辑草稿 |
| `/` | 在列表或空输入框打开命令。已有草稿时点「/ 命令」或先按 `Esc` 再按 `/` |
| `j` / `k` 或 `↑` / `↓` | 切换选中任务 |
| `←` / `→` | 焦点在列表或状态页签时切换状态 |
| `Enter` | 任务输入框中入队。命令中确认设置并返回草稿。列表中打开详情，宽屏聚焦右栏 |
| 工位上的 `Enter` / `Space` | 按当前工位筛选。独立架构窗仅筛选本窗事件 |
| `0` | 显示全部任务 |
| `1` ~ `8` | 按第 1~8 站流水线工位筛选任务 |
| `r` | 手动立即刷新 |
| `Esc` | 从详情或输入框返回列表，保留未提交的文字 |
| `q` | 退出看板 |

**按需指定任务设置**　直接写任务即可。未填路径时，派发将独占仓库。若已[启动监听](#watch-lead)，指定的 Lead 会收到核对任务的提醒。未启动监听时，任务仍会入队，等待人工或 Lead 处理。

在命令栏点选命令或输入完整命令，按 `Enter` 确认，按 `Esc` 取消。两种操作都不会把草稿入队。设置只对当前草稿生效，入队成功后重置。

| 命令 | 用法 |
| :--- | :--- |
| `/paths src/a,src/b` | 预约仓库内的相对路径，支持中英文逗号。单输 `/paths` 可查看、编辑现有路径。`/paths -` 清空预约 |
| `/scope web` | 指定界面范围，可选 `ios`、`web`、`v8`、`design_spec`。`/scope none` 清除手动指定的范围，路径触发的验收仍然有效 |
| `/files` | 打开附件清单，查看、添加或移除文件。仅人工角色可用 |

**按状态找任务**　点击列表顶部带数量的页签，或用 `←→` 切换。「进行中」含排队、执行和已入队的合入。「需处理」收集阻塞、停滞、待验收和失败。「待确认」只显示还没提交合入的候选。「已合入」只显示合入成功的任务。按 `0` 回到「全部」，其中也包含已取消任务。切换页签只筛选本窗列表。

**看板阅读提示**　任务窗格为 [桌面 140×24](tui-board-shots/tasks-desktop.png) 或 [手机 48×44](tui-board-shots/tasks-mobile.png) 时，一屏可完整显示 20 条。分栏时单击一行即可在右侧预览，焦点留在列表，按 `↑↓` 或 `j/k` 接着选任务。按 `Enter` 聚焦详情，按 `Esc` 回到原行。`›` 标出键盘焦点，深蓝底保留当前选中项。要复制命令、文件名或事件内容，请在详情或动态区选取文字。

单窗总览达到 116 列、52 行时，每个工位会优先展示需要处理的任务，列表下方显示最近五条全局动态。点击工位可筛选任务，按 `0` 恢复全部。冲突文件列在建议命令下方，完整信息可在详情末尾的「原始诊断」查看。

`80×24` 短屏默认可见三张完整卡片。输入多行文字时，若列表不足 12 行，卡片会收起上下边框。`48×44` 手机单窗提供总览、架构、任务三页。默认总览用 15 行展示双列蛇形流程图，八站都有完整边框，下面可见四张完整任务卡。切换至「任务」可连续浏览更多内容。底栏随焦点变化，在输入框内先按 `Esc` 再按 `q` 退出。[查看看板布局截图（输入区改版前）](tui-board-shots/README.md)

卡片中的 `3/8`、`8/8` 表示工位。第八站仍需区分琥珀色 `! 待确认`、已入队、合入中和绿色 `✓ 已合入`。宽屏卡片空间足够时显示提交信息，只有基线时显示「基线 6c00138」。事件流保留冲突文件名与数量。详情用 8 列标签和 2 个空格对齐中英文字段，三类报告都为空时合为一行。刷新时详情锁定原任务，移出筛选会提示，删除或失权会清空。

### 拖入图片或粘贴截图

打开单窗「总览」或 `board3` 左上「任务录入」。在 Mac 上从 Finder 把图片拖进 Rex 终端，或复制截图后按 `⌘V`。在 iPhone 上可以使用「插入照片」。Rex 负责把图片送到终端所在主机，再把路径粘贴给看板。

拖入图片后，光标处会出现高亮的 `[图片 #1]`。接着写任务，按 `Enter` 一起入队。图片标记不占用标题或简报，也不进入输入历史。只有入队成功才会保留项目副本，提交失败时草稿和附件都还在。

- 用 `←` / `→` 跨过整张图片。在标记后按退格键，或在标记前按 `Delete`，即可移除该图。`Ctrl+Z` 可以撤销。手打或复制标记文字不会关联文件。
- 图文一起粘贴时，图片路径单独占一行，或把带引号的图片路径放在文字开头或末尾，即可直接回填。其他文件或需要核对的路径仍会打开[附件清单](tui-board-shots/files.png)。
- 要查看完整路径或手动管理文件，使用 `/files`。每行一个主机绝对路径，支持含空格的引号路径、转义路径和本地 `file://` 地址。点「确认附件」回填随附文字。若只想引用路径，选「作为文本」。清单内回车只换行，`Esc` 取消本次编辑。

如果当前客户端没有文件选择入口，可先把文件传到运行 Rex 的主机，再用 `/files` 填写主机绝对路径。手机本地路径无法直接读取。命令行也可重复使用 `--attach`。

```bash
rex-flow --repo "$REPO" add "修复列表布局" --attach "/tmp/参考 图.png" --attach /tmp/需求.pdf
```

仅人工身份可以添加本机附件，每个任务最多 12 个普通文件、合计 64 MiB。请先确认文件适合提供给任务执行者。提交时在项目状态目录的 `briefs/files-*/` 下创建只读副本，不修改原件。详情展示文件名和大小，`rex-flow show T-001` 可查副本路径和 SHA-256。更新简报保留附件，派发和启动时校验内容，Coder 从不可变简报读取附件位置。图片能否被模型直接查看取决于所用工具和权限。附件不授予代码修改范围，也不能替代界面验收证据。

---

## 三、完整 8 站工作流命令速查

所有子命令支持 `--repo <项目路径>`（在目标项目根目录执行时可省略），默认输出稳定 JSON。

<a id="verification-policy"></a>

### 1. 初始化与环境体检

```bash
# 首次接入一个新 Git 仓库
rex-flow init --repo "$REPO" --target-ref main  # 使用项目实际的本地分支名

# 检查 git / rex / agy / codex 与项目隔离配置
rex-flow doctor --repo "$REPO"
```

**配置验证命令**　`doctor` 检查工具和已配置的隔离条件。首次注册的项目默认 `verify_cmd` 为空，即使体检通过，尝试验证时仍会被阻止。

请由人工检查目标仓库的测试方式，并把预设保存为目标仓库、所有工作树和 Git 目录之外的独立 JSON 文件。下面的最小示例仅适用于能在新工作树中直接运行 Python unittest 的项目。

```json
{
  "verify_cmd": ["python3.14", "-m", "unittest", "discover", "-s", "tests", "-q"]
}
```

```bash
# 替换为已审核的本机文件路径
rex-flow apply-preset --repo "$REPO" /absolute/path/to/project-policy.json
rex-flow doctor --repo "$REPO"
```

- 预设按字段覆盖配置。核对 `shared_resources`、`resource_triggers`、`ui_watch_paths` 和 `design_spec_paths`，按实际工程补齐路径和锁规则。
- 验证在候选工作树中运行。请确认命令和将要执行的代码可信，且能输出测试数量。只构建或没有实际运行测试都不足以通过验证。
- 内置的 [iOS 项目预设](../presets/ai-finance-assistant.json) 依赖特定工程结构和测试宿主。它还需要专用模拟器的 UDID 与已审核测试脚本的 SHA-256，不能直接套用到其他项目。

### 2. 登记任务与派发独立 Worktree + Rex Tab

下例中的 `REX_SESSION_ID` 按第一节从 Rex 会话列表取得。用实际任务编号、已安装的模型和仓库内路径替换示例值。若涉及设计规范，先由人工核对具体版本并执行 `rex-flow approve-design T-001 --proposal-version "已批准的版本号"`。

```bash
# 登记新任务（支持多次传 --owned-path 预约可修改范围）
rex-flow add --repo "$REPO" "任务标题" \
  --brief "详细需求与验收标准" \
  --owned-path "Sources/Search" \
  --owned-path "Tests/SearchTests.swift" \
  --ui-scope ios   # 可选：none | ios | web | v8 | design_spec

# 在独立 Git worktree 中新开 Rex Tab 派发 Coder
rex-flow dispatch --repo "$REPO" T-001 \
  --session-id "$REX_SESSION_ID" \
  --cli codex

# 如需在当前终端前台运行而非新开 Tab，加 --launch-mode local
```

#### 派发前用 `rex-flow update` 补全快速录入的任务

仅 `lead` 或 `human` 可更新处于 `queued` 且没有活动尝试的任务。持有 `REX_FLOW_ATTEMPT_TOKEN` 的进程即使改成 Lead 身份也会被拒绝。先用 `show` 对照实际代码、依赖和验收要求，下面以已存在的 T-002 依赖 T-001 为例。

```bash
rex-flow --repo "$REPO" show T-002
rex-flow --repo "$REPO" update T-002 \
  --title "导出筛选结果" --brief "只导出当前筛选记录，补空结果测试" \
  --owned-path src/export.py --owned-path tests/test_export.py \
  --shared-resource export_schema --depends-on T-001 --ui-scope none
```

- 至少传一个修改参数。未传的字段保留原值，`--brief ""` 可清空简报。`--ui-scope` 可选 `none`、`ios`、`web`、`v8`、`design_spec`。路径触发的验收要求始终生效。
- 三个列表参数可重复，提供后整组替换。分别用 `--clear-owned-paths`、`--clear-shared-resources`、`--clear-depends-on` 清空，不能同时传对应的设置参数。**空路径会让任务派发时独占仓库**。清空手动资源后仍会按当前路径推导必需的共享锁。
- 更新会重算简报摘要与验收范围、递增版本并记录 `updated` 事件。摘要变化使原设计授权失效。缺失依赖、自依赖、环依赖会拒绝整次更新。上游已取消、失败或因依赖阻断时，本任务转为 `blocked`。

<a id="watch-lead"></a>
#### 方案 A · 用 `rex-flow watch-lead` 唤醒指定 Lead

先在目标项目打开专用的交互式 Lead，确认它能接收提示且输入区没有未提交草稿。**不要绑定普通 Shell、看板、Coder 或其他项目的窗格**。在另一个终端执行以下步骤，先核对完整 ID，再启动监听。命令使用同一项目的状态目录，若配置过 `REX_FLOW_STATE_DIR`，需与看板保持一致。

```bash
rex --autostart=false session list --short=false
sid='session:替换为完整会话ID'
rex --autostart=false api call -s "$sid" session.view '{}'
# 在 windows → layers → blocks 中核对目标 Lead 的 block_id
bid='block:替换为完整Lead窗格ID'
rex-flow --repo "$REPO" watch-lead --session-id "$sid" --lead-block "$bid" \
  --events created,ready_to_merge,blocked,stalled --debounce 3 --poll-timeout 5
```

现在从单窗、`board3` 或 iPhone 添加任务。监听器把同一窗口期内的任务合成一条中文提示，提交给指定 Lead。Lead 需核对代码、保留人工设置，用 `update` 补全缺少的预约路径、界面范围、简报和依赖，核对门禁后再 `dispatch`。待合入时复核并提请人工确认，遇到受阻或停滞先排查。监听器本身不会派发、批准或合入。

| 选项 | 行为 |
| --- | --- |
| `--events` | 默认如上。可用逗号列出 `created` 与任意任务状态，例如 `reviewing,verifying,merged`。新建任务仅在仍排队时通知，状态事件仅在当前状态仍匹配时通知 |
| `--debounce` / `--poll-timeout` | 首批命中后在固定窗口内按任务 ID 和触发类型去重，默认 3 秒，0 表示不等待合并。每轮等待新事件默认 5 秒，必须大于 0。两者均须有限 |
| `--consumer NAME` | 默认按会话和窗格生成独立游标。首次跳到当前项目事件末尾，以后从已确认位置续读。不同监听目标不要共用同名游标 |
| `--from-seq N` | 显式从序号 N 之后读，覆盖本次起点。**可能重放历史**，仅在有意补读时使用。正常重启请省略 |
| `--once` | 运行一轮并返回 JSON。其中 `sent` 表示已提交，`events` 是读取总数，`tasks` 是已通知的任务 ID，`last_seq` 是处理位置。命中时会真实发送 |

只有不带任务令牌的 `lead` 和 `human` 可以启动。每个项目只允许一个监听进程。已绑定托管 Lead 时不能另外启动手动监听。启动与投递时均检查窗格归属，绝不回退到焦点。外部文本会去掉 ANSI 和控制字符并限长，任务内容仍需按不可信数据核对。

无关或已过时的事件可以直接推进游标。有效通知通过标准输入发送，成功提交 Enter 后才确认该批。窗格消失或发送失败时监听停止，查看返回的 `stopped` 并先检查目标输入区和会话记录，再决定是否重启。若进程恰好在提交与写入游标之间中断，重启可能重复送达。按 `Ctrl+C` 或发送 `SIGTERM` 可停止监听并释放进程锁。

### 3. 准备候选、跨模型审查与串行验证

```bash
# 校验交付范围、基于目标分支变基，生成固定候选 CandidateKey
rex-flow prepare --repo "$REPO" T-001

# 跨模型只读审查（Codex 写的代码用 agy 审；agy 写的代码用 codex 审）
rex-flow review --repo "$REPO" T-001 --cli agy

# 串行验证下一项。启用了 iOS 隔离时，在同一条命令末尾追加 --simulator-udid "$ISOLATED_SIM_UDID"
rex-flow verify-next --repo "$REPO"

# 若任务 ui_scope != none，登记人工确认的界面验收证据清单
rex-flow accept-ui --repo "$REPO" T-001 --manifest /path/to/ui-manifest.json
```

### 4. 打回修复与中断补封存

```bash
# 将阻塞/待验证/待验收/待合入任务打回修复（保留原工作树）
rex-flow reopen --repo "$REPO" T-001 --reason "需要修复的审查意见或实测问题"

# 带补充说明派发新一轮修复 Tab
rex-flow dispatch --repo "$REPO" T-001 \
  --session-id "$REX_SESSION_ID" \
  --cli codex \
  --note "本轮具体修复点与隔离模拟器信息"

# 若 Coder 已在工作树干净提交但包装器中断落入 stalled(coding)，校验后补封存
rex-flow seal --repo "$REPO" T-001
```

### 5. 人工二次确认合入、外部合入对账与清理

```bash
# 1) 发起合入请求，获取操作号 op_id、CandidateKey 与审查/验证摘要（不会立即合并）
rex-flow request-merge --repo "$REPO" T-001

# 2) 人工核对无误后，将返回的操作号和完整候选键分别填入 OP_ID、CANDIDATE_KEY，确认本地快进合入目标分支
rex-flow merge --repo "$REPO" T-001 --op-id "$OP_ID" --confirm "$CANDIDATE_KEY"

# 如曾手动执行 git merge --ff-only，按本地 Git 真实历史对账归位至 merged
rex-flow reconcile --repo "$REPO" --adopt-merged

# 清理已合入或已取消任务的临时 worktree（默认保护忽略目录；加 --force-ignored 将允许移除全部忽略项，须先人工检查，仍严格拦截未提交源码）
rex-flow cleanup --repo "$REPO" T-001
```

### 6. 日常查询

```bash
rex-flow status --repo "$REPO"              # 列出所有任务状态
rex-flow show --repo "$REPO" T-001          # 查看单个任务详情
rex-flow events --repo "$REPO"              # 按序查看审计事件流
```

---

## 四、目录布局与安全红线

- **外部状态根目录**：`~/.local/state/rex-flow/<project_id>/`
  - `config.json`：项目配置、并发上限、验证命令与共享资源规则
  - `state.db`：任务状态机、操作记录与审计事件（禁止手改）
  - `lead.json` 保存托管绑定、事件进度和待核对的投递。通过「管理 Lead」处理，避免手改。
  - `worktrees/<TASK_ID>/`：各任务独立 Git 工作树
  - `artifacts/<ATTEMPT_ID>/`：不可变审查补丁、简报与 `review.json`
  - `runs/`：执行日志与变基临时目录
- **硬性安全边界**：
  - 严禁自动 `git push`，所有合入仅在本地 `ff-only` 完成且须人工确认固定 `CandidateKey`。
  - 实现与审查强制跨模型家族（`codex` ↔ `agy`），审查在只读快照中运行且禁调 MCP/写工具。
  - 每个任务仅允许修改预约的 `owned_paths`，越界变更会在封存与 `prepare` 阶段被阻断。
  - `cleanup` 永远不会删除 `flow/<TASK_ID>` 分支，也拒绝清理存在未提交源码改动的工作树。
