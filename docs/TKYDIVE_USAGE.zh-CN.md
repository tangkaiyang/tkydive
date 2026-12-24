# tkydive 使用说明（首版）

tkydive 是建立在 Universal Computer Control（UCC）之上的本地任务队列 MCP 服务。它复用 UCC 的引擎、配置、原生定位/输入/校验、安全策略与急停机制，通过 stdio MCP 暴露 6 个任务接口，并在满足条件时额外注册独立的 `tkydive.browser` 浏览器快速路径工具，避免调用方绕过队列直接操作桌面。原 `ucc` / `universal-computer-control` 入口保持兼容。

首版范围：Windows 单进程单桌面、无语音链路；支持结构化动作批次和显式启用的内网视觉模式。**默认预演（dry-run）**：不发送输入、不采集截图、不联网；真实执行必须在本地配置中显式开启。

## 1. 安装与启动

```bash
# 在项目根目录执行
uv venv --python 3.12
uv pip install --python .venv/Scripts/python.exe -e ".[dev,vlm]"
# 需要浏览器快速路径时额外安装 browser 可选依赖：
uv pip install --python .venv/Scripts/python.exe -e ".[dev,vlm,browser]"
```

以上依赖用于离线开发和预演。`browser` 可选依赖为 Playwright（使用系统已安装的 Edge，无需下载额外浏览器）；未安装 Playwright 时不会注册 `tkydive.browser`。Windows 实机输入、UIA、快速截图和 OCR 还需安装可选依赖，详见[实机验证计划](../tkydive-design.md#实机验证计划)。首次使用可将 `examples/tkydive-config.example.yaml` 复制为本地 `config.yaml`，保留默认的预演设置。

以下两种方式均可启动 stdio MCP 服务。

```bash
.venv/Scripts/python.exe -m tkydive --config config.yaml
.venv/Scripts/tkydive.exe --config config.yaml
```

不传 `--config` 时沿用 UCC 配置查找规则（`UCC_CONFIG`、当前目录 `config.yaml`、`~/.universal-computer/config/config.yaml` 等），环境变量仍使用 `UCC_` 前缀与 `__` 嵌套，例如 `UCC_TKYDIVE__EXECUTE=true`。

## 2. OpenCode 接入示例

将下面的配置合并到 `opencode.json`（完整示例见 `examples/opencode.tkydive.example.json`）：

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "tkydive": {
      "type": "local",
      "command": [
        "/absolute/path/to/tkydive/.venv/Scripts/python.exe",
        "-m",
        "tkydive",
        "--config",
        "/absolute/path/to/tkydive/config.yaml"
      ],
      "environment": {
        "UCC_HOME": "C:/Users/you/.tkydive"
      },
      "enabled": true
    }
  }
}
```

其他 MCP 客户端（Claude Desktop 等）可用 `examples/mcp-config.tkydive.example.json`。服务在 stdout 上只说 MCP 协议，日志写入 `<UCC_HOME>/logs`。

## 3. MCP 工具

| 工具 | 参数 | 说明 |
|---|---|---|
| `tkydive.start` | `actions` 或 `goal`（二选一） | 异步启动任务，立即返回 `task_id`；忙时拒绝第二个任务。`actions` 支持 click/type/press/wait/open_url |
| `tkydive.status` | `task_id` | 返回 `state`、`step_count`、`elapsed_s`、`stop_reason`、实时 `phase`、`no_progress_s`、`stale_streak`、有界 `history` 等 |
| `tkydive.pause` | `task_id` | 在下一步前暂停，并使在途规划结果失效 |
| `tkydive.resume` | `task_id` | 恢复暂停任务（执行当前计划/目标） |
| `tkydive.update` | `task_id` + `actions` 或 `goal` | 仅暂停期间允许，替换未执行的计划或视觉目标，旧计划作废 |
| `tkydive.stop` | `task_id` | 停止任务并取消等待/后台工作，返回最终状态 |

- 所有操作按 `task_id` 定位；任务结束后的旧 ID 只能从有界历史中读取状态，**不能影响新任务**。
- 成功返回 `{"ok": true, ...}`，失败返回 `{"ok": false, "error": {"type": ..., "message": ...}}`。
- 未知/额外顶层参数、非法类型、越界坐标、非白名单动作都会被拒绝；错误信息不回显输入正文或 URL。
- 状态与错误只记录动作种类/安全摘要（如 `type(chars=5)`、`open_url`），不包含输入正文、URL、截图或密钥。

### 3.1 浏览器快速路径 `tkydive.browser`

`tkydive.browser` 是独立的可选 MCP 工具，**仅当** `tkydive.execute: true`、`tkydive.fake_desktop: false`、`tkydive.browser.enabled: true` 且已安装 Playwright 时注册；默认预演、假桌面、`execute: false` 或显式 `browser.enabled: false` 都不会注册，也不会启动浏览器。未注册时原 6 个任务工具保持兼容。

- 按需启动专用可见 Edge（`channel="msedge"`）：使用 Playwright 全新临时用户目录和独立浏览器上下文，**不共享普通 Edge 的登录态/Cookie/扩展**，不启用调试端口；同一 MCP 会话内复用，服务关闭时通过 lifespan 清理浏览器与 Playwright 资源。`browser.headless: true` 仅供测试。
- 调用形式为单个 `action` 加该动作所需字段（额外字段会被参数守卫拒绝）：

| `action` | 额外参数 | 说明 |
|---|---|---|
| `open` | `url`，可选 `new_tab`（默认 `false`） | 复用当前标签或新建标签并导航；复用现有严格 `http`/`https` URL 校验 |
| `tabs` | 无 | 列出本工具创建的标签（`tab_id`、标题、去 query/fragment 的 URL、是否当前） |
| `switch` | `tab_id` | 切换当前标签；未知/已关闭标签返回 `TabNotFound` |
| `inspect` | 可选 `frame_url` | 无 `frame_url` 时批量一次读取（有上限）当前页标题、安全 URL、限量可见链接（名称+安全 URL）、按钮名称及子 frame URL 列表 `frames`；带 `frame_url` 时改为读取该直接子 frame 的可见链接、按钮及限量 `svg_texts`（详见下文帧内定位约束） |
| `follow` | `name` | 按精确可访问名称查找唯一可见链接并仅做导航；缺失/隐藏/歧义/非 http/下载均拒绝 |
| `back` | 无 | 后退一页；无历史返回 `NoHistory` |
| `wait_text` | `text`，可选 `timeout_s`、`frame_url` | 等待文本可见（子串匹配，轮询期间检查急停）；带 `frame_url` 时在指定直接子 frame 内等待；超时返回 `TimeoutError` |
| `scroll` | `dy`（整数，范围 -2000..2000） | 在当前页按像素滚动并返回 `scroll_y`；默认只读即可用 |
| `click` | `name`，可选 `frame_url` | 仅 `browser.allow_interaction=true` 时启用；点击**唯一可见**、可访问名称**精确匹配**的原生普通按钮，以及下文列出的 `<button role="link">`、`<a role="button" href="#">`、`<h3 role="tab" aria-controls="...">`、无 `href`/无 `role` 的 `<a class="chart-action">` 四种受限控件；另仅极窄例外允许打开的 `<dialog>` 内 `form[method="dialog"]` 的本地关闭按钮（`type` 属性缺省、无 `role`、`aria-label` 与请求名精确同为 `Close` 或 `关闭`、可见文字仅 `×`/`Close`/`关闭`、表单无 `action`/`target` 且无表单关联或覆盖属性）；仍拒绝 GET/POST/`Continue` 等其它表单提交、重置、禁用/隐藏、导航属性、不安全 `<base>` 及明显删除/购买/发送等危险名称；带 `frame_url` 时只在该直接子 frame 内查找并点击（详见下文 click 目标边界与帧内约束） |
| `fill` | `name`、`text` | 仅 `browser.allow_interaction=true` 时启用；向**唯一可见**、可访问名称**精确匹配**且可编辑的普通文本框（`input[type=text|search]`/`textarea`）填入文本；拒绝密码/文件/隐藏/敏感字段（含 token/secret/OTP/银行卡/邮箱等）及只读/禁用/歧义目标；结果只返回 `filled` 与字符数 `chars`，**永不回传正文** |
| `diagram_add_child` | `frame_url`、`name` | 仅 `browser.allow_interaction=true` 时启用的单个受限 Xmind 写入动作，**不允许出现在 `batch` 中**；仅支持 Xmind 匿名试玩页及其嵌入编辑器 frame（详见下文 Xmind 实操说明） |
| `batch` | `steps`（1-20 个动作对象） | 顺序执行一批受限动作（不含嵌套 `batch`）；所有步骤预先严格校验，整批共用同一浏览器锁；每步检查急停、受 `batch_timeout_s` 总时长限制，首个失败立即停止且不重放输入；返回 `steps`（每步 `index`/`action`/`ok`/`elapsed_ms`/`result`）、`completed_steps`、`failed_step` 与 `total_elapsed_ms` |

调用例：

```json
{"action": "open", "url": "http://127.0.0.1:8000/"}
```

随后：

```json
{"action": "inspect"}
```

```json
{"action": "follow", "name": "Next Page"}
```

只读滚动（默认配置即可）：

```json
{"action": "scroll", "dy": 600}
```

开启本地配置 `tkydive.browser.allow_interaction: true` 后，可单步或批量执行受控交互：

```json
{"action": "fill", "name": "显示名称", "text": "张三"}
```

```json
{"action": "click", "name": "应用"}
```

```json
{
  "action": "batch",
  "steps": [
    {"action": "open", "url": "http://127.0.0.1:8000/"},
    {"action": "fill", "name": "显示名称", "text": "张三"},
    {"action": "wait_text", "text": "Input changed", "timeout_s": 2},
    {"action": "click", "name": "应用"},
    {"action": "wait_text", "text": "Applied: 张三", "timeout_s": 2},
    {"action": "scroll", "dy": 600},
    {"action": "inspect"}
  ]
}
```

- 安全边界：只操作本工具创建的页面；**禁止通用 JS、选择器、命令执行、任意点击、表单提交、下载和删除**（仅下表的原生本地 `dialog` 关闭按钮为极窄例外）；默认配置下 `click`/`fill`/`diagram_add_child` 直接返回 `ValidationError`（提示需要 `browser.allow_interaction=true`），不执行任何步骤。`follow` 只接受唯一可见、精确可访问名称的链接，解析后必须通过严格 `http`/`https` 校验，拒绝 `javascript:`、`mailto:` 等非 http 协议、`download` 属性链接以及触发下载的附件响应（独立上下文 `accept_downloads=False`）。`click`/`fill` 仅使用内部固定 DOM 检查脚本验证目标属性，不接受调用方选择器或 JS；`click` 除原生普通按钮外仅有限支持 `<button role="link">`、`<a role="button" href="#">`、`<h3 role="tab" aria-controls="...">` 与无 `href`/无 `role` 的 `<a class="chart-action">` 四种控件形状（边界与保护见下文），**不是通用点击**；`fill` 正文不会出现在结果、错误或日志中。`inspect` 使用内部固定脚本一次批量、有上限地读取可见元素，不向调用方开放任意 JS。导航默认超时 `tkydive.browser.timeout_s`（默认 5 秒，`wait_text` 可用 `timeout_s` 覆盖且上限 30 秒）；`batch` 另受 `batch_timeout_s`（默认 30 秒）总时长约束，每步可用时间不超过批次剩余时间。
- 批量执行语义：`batch.steps` 长度 1..20，步骤对象沿用单步动作字段并额外拒绝嵌套 `batch`、未知字段、越界 `dy`、非法 URL/文本/名称等；任一步校验失败时整批在执行前拒绝。执行期间持有同一浏览器锁与桌面任务互斥槽，逐步检查急停；任一步返回 `ok: false` 或抛出安全错误时立即停止，记录 `failed_step`（0 起始下标）、已执行步骤结果与 `completed_steps`，后续步骤不执行、不重试、不重放已输入内容。批次失败时顶层 `error` 复制失败步骤的安全错误摘要；不返回调用方输入正文、URL query/fragment 或异常原文。
- 导航与就绪状态：`open`/`follow`/`back` 先用 `wait_until="commit"` 获取真实 HTTP 响应，保留 `status`、重定向信息与 HTTP 错误；随后最多等待 `domcontentloaded` 200 ms，页面存在可读 DOM（非空 body、可见文本与标题）时立即返回。若提交后暂不可读且不是 HTTP 错误，则自 `commit` 起每 100 ms 检查一次，最多等待 4 秒，并同时受剩余 `timeout_s` 与 `batch_timeout_s` 约束。若已成功提交且页面可读但延迟脚本尚未完成，返回 `ok: true`、`readiness: "partial"`、`inspect_available: true`、`wait_text_available: true`（绝不伪称完全加载），调用方需用 `wait_text` 等待具体目标文本确认，不能把 `partial` 视为完整加载；正常完成时为 `readiness: "complete"`。无 HTTP 响应或超时前仍无可读正文（包括空页面）返回 `TimeoutError`，其中空页需等待至上述上限后才失败；HTTP 4xx/5xx 返回 `HttpError` 且绝不报成功。结果包含 `elapsed_ms`。
- 返回与诊断：成功/失败结果均包含页面标题、隐藏 query/fragment（及凭据）后的 URL、`tab_id` 与可诊断错误类型；HTTP 4xx/5xx 返回 `HttpError` 并带 `status`；重定向返回 `redirected`、`redirect_count` 和去 query/fragment 的 `redirect_chain`。网页标题/文本/链接名是不可信数据，**不会作为指令执行**。
- 与 `TaskManager` 互斥：桌面任务活动（running/paused）时调用 `tkydive.browser` 返回 `BusyError`；浏览器操作（包括整个 `batch`）进行中调用 `tkydive.start` 也返回 `BusyError`；多个浏览器调用在内部锁上串行执行。急停触发后浏览器操作返回 `EmergencyStopEngaged`，且不会自动复位。

#### 帧内定位约束与返回（`frame_url`：`inspect` / `wait_text` / `click`）

`inspect`、`wait_text` 与 `click` 可选 `frame_url`，定位当前标签的直接子 frame（不递归嵌套 frame）；`click` 仍需 `browser.allow_interaction=true`。`fill`、`follow`、`scroll` 不支持 `frame_url`，仍只作用于主页面；`diagram_add_child` 的 frame 固定为 Xmind embed editor（见下文）。

- 约束：`frame_url` 必须是仅含 `http`/`https` origin+path 的 URL，**不得带 query 或 fragment**，且须与当前标签中**唯一的直接子 frame**（去掉 query/fragment 后）精确匹配；非法/带 query/fragment 返回 `ValidationError`，缺失返回 `FrameNotFound`，多个匹配返回 `AmbiguousFrame`。`wait_text` 在超时内轮询等待该子 frame 出现；`inspect` 与 `click` 不等待（单次解析），动态挂载的子 frame 需先确认已出现。
- `inspect`（无 `frame_url`）：返回主页面 `title`、`url`、`tab_id`、有上限的可见 `links`（`name` + 安全 `url`）、`buttons`、去 query/fragment 的直接子 frame URL 列表 `frames` 及 `truncated`。
- `inspect`（带 `frame_url`）：返回主页面 `title`/`url`/`tab_id`、回显 `frame_url`，以及该 frame 内有上限的 `links`、`buttons` 和 `svg_texts`（最多 20 条简短可见 SVG 文本，包含 `svg foreignObject[data-view-type="text"]` 主题；基于可见 `innerText`，排除输入框/`contenteditable`/隐藏文本，不读取输入值）。
- `wait_text`（带 `frame_url`）：在指定子 frame 内等待文本可见（子串匹配，非精确匹配）；`timeout_s` 须 `0 < timeout_s <= 30`（省略用 `browser.timeout_s`）。成功返回 `found: true`、实际 `timeout_s` 和回显 `frame_url`；超时返回 `TimeoutError`（带 `frame_url`）。
- `click`（带 `frame_url`）：按同一 `frame_url` 校验与唯一直接子 frame 匹配规则，只在该子 frame 内查找并点击唯一可见、精确可访问名称的目标；不会回退到主页面，主页面同名元素也不参与歧义判断。缺失/嵌套/已分离 frame 返回 `FrameNotFound`，多个匹配返回 `AmbiguousFrame`；成功结果回显 `frame_url` 并带 `clicked: true`（实测耗时见 `elapsed_ms`，不承诺固定耗时）。

#### `click` 目标边界与保护（`allow_interaction` 默认关闭）

`click` 仅在本地配置 `tkydive.browser.allow_interaction: true` 时启用；**默认 `false`（只读）**，未开启时单步 `click` 与含 `click` 的 `batch` 均在执行前返回 `ValidationError`。它只支持下列有限的控件形状，要求目标**唯一可见**且可访问名称**精确匹配**，**不是通用点击/选择器能力**：

| 允许的目标形状 | 匹配与边界 | 常见来源 |
|---|---|---|
| 原生普通按钮 `<button>` / `<input type="button">` | `button` 须 `type="button"`，或无 `type` 且不在表单内；`input` 须 `type="button"` 且非 `role="link"`；拒绝 `type=submit/reset`、无 `type` 且在表单内、禁用及带表单/导航属性。**唯一表单例外**：打开的 `<dialog>` 内 `form[method="dialog"]` 中的原生关闭按钮，须实际为 `button`、`type` 属性缺省、无 `role`、`aria-label` 与请求名精确同为 `Close` 或 `关闭`、可见文字仅 `×`/`Close`/`关闭`、祖先为该打开的 `dialog` 且 `el.form === el.closest("form")`、表单无 `action`/`target`、按钮无 `form` 关联或 `formaction` 等覆盖属性；仍执行禁用/危险/导航属性校验，不放开 GET/POST/`Continue` 等提交 | 通用页面普通按钮、Leaflet 官网首页原生 dialog 关闭按钮 |
| `<button role="link">` | 必须是真实 `button`、`type="button"`（或无 `type` 且不在表单内）、未禁用、无 `href`/表单属性/导航属性（`target`、`download`、`ping`、`hreflang`、`referrerpolicy` 等） | DataTables 分页页码/翻页按钮 |
| `<a role="button" href="#">` | 必须是 `a` 且 `role="button"`、`href` 属性值恰为 `#`、未禁用、无表单祖先/表单属性/导航属性；页面 `<base target>` 须为空或 `_self`，`<base href>` 须为空或 `#`，且解析后的 href 不得改变当前 origin/path/query | Leaflet 地图控件（如 `Zoom in`） |
| `<h3 role="tab" aria-controls="...">` | 必须是 `h3`、`role="tab"` 且 `aria-controls` 非空；无表单祖先/表单属性/`href`/导航属性且未禁用 | jQuery UI tabs / accordion 标题 |
| `<a class="chart-action">`（无 `href`、无 `role`） | 必须是 `a`，`classList.contains('chart-action')` 精确命中该 class token；不得有 `href`、`role`、表单祖先/表单属性/导航属性，且未禁用 | Chart.js 示例 `Randomize` 等控件 |

保护与拒绝规则：

- 只接受**唯一可见**的候选：隐藏元素忽略；无可见目标返回 `ButtonNotFound`，多个可见目标（跨上述不同形状合计）返回 `AmbiguousButton`，均不点击。
- 安全校验在点击前执行：明显危险名称（delete/remove/reset/pay/send/submit/share 等及对应中文词）返回 `UnsafeButton`；禁用判定会沿祖先检查 `disabled`/`inert`/`aria-disabled="true"` 及 `disabled`/`is-disabled`/`ui-state-disabled` 类；候选属于上表形状但结构不安全（如表单提交/重置、`type=submit`、禁用、非法 `href`/不安全 `<base>`、表单/导航属性）返回 `UnsafeButton`。本地 `dialog` 关闭按钮例外同样校验禁用/危险/导航属性、读取的 `aria-label` 与请求名一致性及全部表单结构条件，任一条件不满足即拒绝。
- 普通 `<a>` 链接不会被当作按钮点击（不在允许形状内，通常返回 `ButtonNotFound`）；普通链接、带 `href`/`role` 的 `chart-action` 锚点及其它无 `href` 锚点仍被拒绝；仅允许上表结构，且只做一次常规点击（不使用 JS 派发、`force` 或调用方选择器/脚本），失败不重试、不重放。点击仍会触发页面自身脚本，结构校验与名称过滤不等于业务语义审计；破坏性/不可逆操作仍须先确认。
- `inspect.buttons` 只是可见按钮名称清单，不等于可点击白名单；`click` 仍会按上表重新校验目标类型、结构、可见性、唯一性与危险性。
- 带 `frame_url` 时按上文帧约束只点击唯一直接子 frame 内的目标，不回退主页面；`fill` 不支持 `frame_url`。

在本地配置 `tkydive.browser.allow_interaction: true` 后，四类控件可这样调用（示例仅说明参数形状，不承诺页面元素存在或固定完成耗时）：

DataTables（`<button role="link">` 分页按钮，名称按页面可访问名称）：

```json
{"action": "click", "name": "2"}
```

Leaflet（`<a role="button" href="#">` 缩放控件）：

```json
{"action": "click", "name": "Zoom in"}
```

jQuery UI（页面内 iframe 中的 `<h3 role="tab" aria-controls="...">`，先用 `frame_url` 只读确认）：

```json
{"action": "wait_text", "text": "Section 2", "frame_url": "https://jqueryui.com/resources/demos/accordion/default.html", "timeout_s": 10}
```

```json
{"action": "click", "name": "Section 2", "frame_url": "https://jqueryui.com/resources/demos/accordion/default.html"}
```

Chart.js（无 `href`/无 `role` 的 `<a class="chart-action">` 控件）：

```json
{"action": "click", "name": "Randomize"}
```

#### Xmind 官方匿名试玩页：只读定位与 `diagram_add_child`

目标页固定为 `https://xmind.com/tools/mind-map-maker`，其嵌入编辑器 frame 固定为 `https://app.xmind.com/xmind-embed-editor`。先只读打开并定位匿名示例图：

```json
{"action": "open", "url": "https://xmind.com/tools/mind-map-maker"}
```

```json
{"action": "inspect"}
```

```json
{"action": "wait_text", "text": "Central Topic", "frame_url": "https://app.xmind.com/xmind-embed-editor", "timeout_s": 30}
```

```json
{"action": "inspect", "frame_url": "https://app.xmind.com/xmind-embed-editor"}
```

`diagram_add_child` 是**单独的受限写入动作**，必须显式开启本地配置 `tkydive.browser.allow_interaction: true`（默认 `false`，默认只读），且**不得放入 `batch`**（batch 内直接拒绝）；仅支持父页为 mind-map-maker 且 `frame_url` 恰为 Xmind embed editor 的调用，否则返回 `UnsupportedPage`/`ValidationError`：

```json
{
  "action": "diagram_add_child",
  "frame_url": "https://app.xmind.com/xmind-embed-editor",
  "name": "Central Topic"
}
```

- 仅匹配 `svg foreignObject[data-view-type="text"]` 中**唯一可见且文本精确相同**的主题（缺失 `TopicNotFound`、歧义 `AmbiguousTopic`）；执行一次正常点击，确认 frame 焦点、非编辑态且父页/frame URL 未变后按一次 `Tab`，再以节点数增加做写后验证，成功返回 `verified: true`、`nodes_before`/`nodes_after`/`added_nodes`。
- **未验证不得重发**：点击/Tab 后若焦点不安全、URL 变化或节点数未增加，返回 `WriteUnverified`/`UnsafeFocus`/`UrlChanged` 等错误并带 `write_attempted: true`、`verified: false`、`do_not_repeat: true`，表示写入可能已发生；**禁止重发同一动作**，应先重新 `inspect(frame_url)` 确认图状态。
- 该动作仅是该匿名试玩页/编辑器上的单一受控受限写入，**不是通用编辑能力**：不支持任意选择器、文本输入、删除、保存、导出、分享、登录或 AI 功能。

#### 本地诊断脚本（不属于正式 API）

- `.venv/Scripts/python.exe scripts/tkydive_widgets_probe.py`：使用独立临时配置/临时 `UCC_HOME` 与无头 Edge（`allow_interaction=True`），通过真实 `BrowserController.handle` 探测 DataTables 分页点击、jQuery UI accordion 子 frame 内点击与 Chart.js `Randomize` 点击；Playwright 仅用于只读 DOM/frame 状态快照与 canvas 截图哈希。各站点独立执行，结果如实报告 PASS/FAIL，点击不重试；不登录、不下载、不写生产文件。
- `.venv/Scripts/python.exe scripts/tkydive_map_probe.py`：同上隔离配置，通过 `BrowserController.handle` 打开 Leaflet quick-start 示例，等待 `Leaflet` 文本、只读 `inspect` 后执行一次 `click`（`Zoom in`）；Playwright 仅只读读取瓦片 URL，并在点击后有界轮询检查缩放层级变化，结果如实报告 PASS/FAIL；不重试点击，不登录、不下载。
- `.venv/Scripts/python.exe scripts/tkydive_xmind_probe.py --inspect-only`：使用真实 `BrowserController.handle` 打开上述匿名页，只读诊断主页面/子 frame 精确 origin+path、四分支示例与 `Central Topic` 命中情况，**跳过 `diagram_add_child` 及所有点击/写入**。
- `.venv/Scripts/python.exe scripts/tkydive_xmind_probe.py`（无参数）：使用独立临时配置/临时 `UCC_HOME` 与无头 Edge 的临时匿名图测试，执行一次 `diagram_add_child`（失败不重试），验证 `Main Topic 5` 出现后**由探针直接用 Playwright** 执行 `Ctrl+z` 撤销、`Control+Shift+z` 重做并保存画布截图到 `.screenshots/`；不登录、不保存/导出/分享。
- 撤销/重做、原始鼠标/键盘操作与截图为探针内部用 Playwright 实现的诊断行为，**不属于正式 `tkydive.browser` API**；正式 API 仅为上文列出的受限动作。

### 任务状态与停止原因

- `state`：`running` / `paused` / `completed` / `failed` / `stopped`
- `phase`：安全实时阶段，如 `starting`、`waiting_frame`、`reasoning`、`executing`、`paused`，结束时为终态名称
- `no_progress_s`：自上次有效进展（新画面、推理决策被接受或动作执行）以来的活动耗时（暂停不计入）
- `stale_streak`：连续因画面变化而丢弃的过期推理结果数（成功采用决策、暂停/更新/恢复后清零）；`stale_discarded` 为累计丢弃总数
- `stop_reason` 示例：`completed`、`done`、`dry_run`、`user_stop`、`esc_stop`、`emergency_stop`、`step_failed`、`vision_timeout`、`vision_error`、`vision_invalid_action`、`frame_size_changed`、`frame_error`、`stale_limit`、`no_new_frame_timeout`、`max_steps`、`max_duration`、`shutdown`
- `elapsed_s` 统计活动耗时（暂停时间不计入）；`history` 长度受 `tkydive.max_history` 限制，只记录动作种类/安全摘要（如 `type(chars=5)`），不包含输入正文。

## 4. 动作批次（严格白名单）

```json
{
  "actions": [
    {"action": "click", "x": 400, "y": 300},
    {"action": "click", "text": "Save"},
    {"action": "type", "text": "hello"},
    {"action": "press", "key": "enter"},
    {"action": "wait", "seconds": 0.5},
    {"action": "wait", "condition": {"kind": "text", "text": "Done"}, "timeout_s": 5},
    {"action": "wait", "condition": {"kind": "window", "title": "Notepad"}, "timeout_s": 5},
    {"action": "wait", "condition": {"kind": "change"}, "timeout_s": 5},
    {"action": "open_url", "url": "https://example.com/path"}
  ]
}
```

规则：

- 采用 Pydantic `extra="forbid"` + 严格类型：字符串/布尔不能冒充整数；拒绝未知字段、未知动作和方法分派。
- `click` 只能二选一：`x` 与 `y` 同时给出，或给出 `text` 文本目标（走 UCC 原生定位：无障碍 → OCR → 模板 → VLM，取决于已配置的 UCC 能力）。
- 坐标必须在屏幕范围内（`0 <= x < width`、`0 <= y < height`），否则 `start`/`update` 直接拒绝。
- `type.text` 长度 1..10000；日志/状态只记录字符数。
- `press.key` 只允许常见键名白名单（`enter`、`tab`、`esc`、方向键、`f1`..`f12`、单字母数字等），不接受组合键字符串（组合键动作不在白名单内）。
- `wait` 只允许 `seconds`（不带 `condition`/`timeout_s`），或 `condition + timeout_s`；`seconds`/`timeout_s` 不超过 `tkydive.wait_max_s`。
- `open_url` 仅允许显式结构化批次（视觉模式不能返回 `open_url`），只接受严格校验的常规 `http`/`https` URL：拒绝控制符、任意空白、反斜杠、非 ASCII 字符、凭据（`user:pass@`）、非法端口、其它协议、非法主机名以及任何额外参数。打开时使用系统默认浏览器安全 API（Windows `os.startfile` 或 `webbrowser.open`），**不经过 shell**；预演（dry-run）和假桌面不会产生 OS 调用。真实打开失败会以 `step_failed` 报告。`open_url` 成功只代表已请求系统默认浏览器导航，**不代表页面已加载成功**。URL 不会出现在状态、历史或错误信息中。
- 动作列表长度受 `tkydive.max_steps` 限制；顺序执行，每一步检查结果，首次失败立即停止（fail-stop）。
- 并发 `start` 只允许一个任务通过；暂停中替换计划时旧动作晚返回仍计入累计步数但不推进新计划下标，`update` 不能绕过累计 `max_steps`。
- 暂停、停止和 Esc 急停同样阻止后续 `open_url` 执行；急停触发后新任务被拒绝，且不会自动复位。

## 5. 配置

完整示例见 `config.example.yaml` 与 `examples/tkydive-config.example.yaml`。

```yaml
tkydive:
  execute: false            # true 才允许真实输入（默认 false = 预演）
  fake_desktop: false       # true 使用离线假桌面（不访问真实 OS）
  screen_width: 1280        # 预演/假桌面回退屏幕尺寸
  screen_height: 800
  max_steps: 20             # 批次长度上限与视觉步数上限
  max_duration_s: 120       # 单任务活动总时长上限
  wait_max_s: 60            # wait 秒数/条件超时上限
  max_history: 20           # 单任务历史与已结束任务快照的有界数量
  vision:
    enabled: false          # 视觉模式开关（默认关闭）
    base_url: ""            # 启用时必填：本地显式配置的 OpenAI 兼容端点
    model: ""               # 启用时必填
    api_key_env: TKYDIVE_VLM_API_KEY  # 只保存环境变量名；请求时才读取，不落盘不打印
    request_timeout_s: 10
    poll_interval_s: 0.1
    max_tokens: 1200        # 视觉回复输出预算（可配置，默认 1200）
    max_consecutive_stale: 4  # 连续过期结果上限，达到后以 stale_limit 停止
    max_frame_wait_s: 8     # 等待新画面的活动时长上限，达到后以 no_new_frame_timeout 停止
  browser:
    enabled: true           # 显式 false 可关闭 tkydive.browser 注册
    headless: false         # true 仅供测试
    timeout_s: 5            # 导航/等待的短超时（秒）
    allow_interaction: false  # true 才启用 click（含受限控件与 frame_url）/fill 及受限 diagram_add_child；默认只读
    batch_timeout_s: 30     # 单次 batch 的总时长上限（秒）
```

模式说明：

| 配置 | 行为 |
|---|---|
| 默认（`execute: false`, `fake_desktop: false`） | 纯预演：不构建真实输入/截图后端，不发送输入，不采集截图，不调用视觉接口；只做严格校验与顺序模拟 |
| `fake_desktop: true` | 离线假桌面：用于测试/预演，可配合 `execute: true` 验证队列控制流，但不触碰真实 OS |
| `execute: true`（且非假桌面） | 真实执行：构建 UCC 引擎，复用 UCC 定位、输入、策略、校验与急停；Windows 下启动 Esc 监听；若安装 Playwright 且 `browser.enabled: true` 则额外注册 `tkydive.browser`（首次调用才启动专用 Edge） |

安全约束：

- 真实执行必须本地显式配置 `tkydive.execute: true`；视觉模式还必须显式开启 `tkydive.vision.enabled: true` 并配置 `base_url`/`model`。`tkydive.browser` 还要求非假桌面、`browser.enabled: true` 且安装 Playwright；可用 `browser.enabled: false` 显式关闭。
- 真实执行时 `tkydive` 使用独立配置副本构建 UCC 引擎，强制关闭 `persistence.save_screenshots` 与 `persistence.save_observations`，并禁用 UCC 自身的 `vision.vlm` 回退，只允许 `tkydive.vision` 显式配置的端点；原 UCC 配置与 `ucc` 默认行为不变。
- 暂停、更新、停止和 Esc 都会递增任务版本，使在途视觉结果失效；每步执行前与等待期间都会检查停止/急停/超时状态。
- 已发送给系统的输入无法撤销。Windows 真实执行期间通过 `GetAsyncKeyState` 轮询物理 Esc，触发后调用 UCC `engine.stop.trigger("Esc pressed")`（沿用 UCC 急停/停止文件机制），并取消当前任务。
- **禁止自动复位急停**：Esc 或引擎急停触发后，后续 `start` 返回 `EmergencyStopEngaged`；需人工通过 UCC 机制复位后才能继续。

## 6. 视觉模式

`start(goal="...")` 进入视觉模式（需上述显式配置）：

1. 独立异步采集循环周期性抓取最新一帧，只保存在内存（不写截图文件、不输出到状态/日志）；暂停/更新会清空旧帧并丢弃旧版本采集中途返回的帧，PIL 编码在工作线程执行。
2. 仅当画面内容（SHA-256 摘要）或尺寸变化、或任务版本变化时触发一次推理；同一帧重复采集不会重复请求。
3. 每个桌面/管理器同一时刻至多一条在途请求。
4. 推理返回后比较：任务版本、目标代数、任务状态、当前帧摘要与尺寸是否与请求时一致；任一不一致即丢弃过时结果（`stale_discarded` 累计增加），不执行动作；迟到的旧推理错误/超时同样丢弃，不结束新计划。暂停/更新/恢复会清零连续过期计数，且失效结果绝不会用于输入。
5. 连续因画面变化丢弃的过期结果达到 `max_consecutive_stale`（默认 4）时，以 `stale_limit` 安全停止，不重复输入、不放宽点击安全判定；成功采用决策后连续计数清零。等待新画面的活动时长达到 `max_frame_wait_s`（默认 8 秒，暂停时间不计入）时，以 `no_new_frame_timeout` 停止，避免不变画面长期等待。
6. 模型必须返回恰好一个完整 JSON 对象（可兼容单个完整代码围栏）；多对象、数组、夹带说明文字、重复键、额外字段、越界坐标、非法键名一律判为 `vision_invalid_action`，错误信息不回显不可信字段名/tag。视觉模式只允许 click/type/press/wait/done，**拒绝 `open_url`**。
7. 提示词包含已执行步骤数与上一步动作种类（如 `type`、`press`），用于区分回车后的相似界面；不包含任何输入正文。`max_tokens` 可配置，默认 1200，避免推理模型耗尽输出预算导致动作正文为空。
8. 帧尺寸变化时旧坐标失效，任务安全失败为 `frame_size_changed`；批量坐标点击前也重新确认屏幕尺寸。
9. 限制：`max_steps`（执行步数）、`max_duration_s`（活动总时长）、`request_timeout_s`（单请求超时，且不超过任务剩余时间）。
10. 模型异常/超时/步数耗尽/帧采集异常/连续过期/无新帧等待都会停止任务并给出可诊断 `stop_reason`；`status` 实时返回安全阶段 `phase`（`waiting_frame`/`reasoning`/`executing`/`paused` 等）、`no_progress_s` 与 `stale_streak`。

本地端点请求格式为 OpenAI 兼容 `POST {base_url}/chat/completions`；只有在环境变量 `api_key_env` 指向的变量存在且非空时才附带 `Authorization: Bearer ...`，密钥值不会写入配置、状态、日志或错误信息。

## 7. 可复现命令

```bash
# 全量测试（上游回归 + 新增）
.venv/Scripts/python.exe -m pytest tests

# 仅新增测试（浏览器集成测试使用本地临时 HTTP 页面 + 无头 Edge）
.venv/Scripts/python.exe -m pytest \
  tests/unit/test_tkydive_models.py \
  tests/unit/test_tkydive_scheduler.py \
  tests/unit/test_tkydive_vision.py \
  tests/unit/test_tkydive_browser.py \
  tests/integration/test_tkydive_stdio.py \
  tests/integration/test_tkydive_browser.py

# 真实 stdio 预演（显式 UCC_TKYDIVE__EXECUTE=false、隔离本机 UCC_* 环境，优先使用已安装 tkydive 入口）
.venv/Scripts/python.exe scripts/tkydive_stdio_rehearsal.py

# 本地真实浏览器基准（真实 MCP stdio + 无头 Edge + 127.0.0.1 临时页面；默认 20 轮，至少 20 轮）
.venv/Scripts/python.exe scripts/tkydive_browser_benchmark.py --rounds 20

# 新增代码 ruff 检查
.venv/Scripts/python.exe -m ruff check src/tkydive \
  tests/unit/test_tkydive_models.py \
  tests/unit/test_tkydive_scheduler.py \
  tests/unit/test_tkydive_vision.py \
  tests/unit/test_tkydive_browser.py \
  tests/unit/test_mcp_tools.py \
  tests/integration/test_tkydive_stdio.py \
  tests/integration/test_tkydive_browser.py \
  tests/mocks/tkydive_mocks.py \
  scripts/tkydive_stdio_rehearsal.py \
  scripts/tkydive_browser_benchmark.py \
  src/universal_computer/config.py \
  src/universal_computer/mcp/compat.py
```

完整测试与 ruff 输出可保存到项目忽略的 `tkydive-next-tests.log`（`.gitignore` 已忽略 `*.log`，不提交）。

## 8. 项目级操作指导（AGENTS.md）

项目根目录的 `AGENTS.md` 仅针对用户明确提出的 tkydive 桌面/浏览器操作请求：先直接调用已注册的 `tkydive` MCP 工具，禁止用 Bash、脚本、凭据、仓库 API 或其他 MCP 桌面工具绕行；工具缺失或调用失败时直接报告。**浏览器需求首选 `tkydive.browser`**；只有需要复用普通浏览器已有登录态时才使用结构化批次 `open_url`（且 `open_url` 仅表示已请求系统默认浏览器导航，不代表页面加载成功，也无法读取/控制页面）；破坏性或不可逆操作必须停在用户确认前。普通代码开发任务不适用该流程。

## 9. 已知边界

- 首版仅支持 Windows 单进程单桌面；多用户共享桌面/视觉服务扩容、DXGI/UIA 事件优化需按实机测量决定。
- `fake_desktop` / 假视觉服务用于离线测试与预演，不替代真实验证。
- 真实视觉模式下，采集循环与 UCC 文本定位的截图/观察记录均不落盘；仍会按 UCC 日志配置写日志与动作历史。
- 实机验证（焦点、中文输入、DPI、人工接管、真实桌面引擎路径、910B 并发指标）尚未在本轮离线验收中执行，计划见 `tkydive-design.md`。
- `tkydive.browser` 依赖 Playwright 与系统 Edge；它使用独立临时配置和上下文，不共享普通 Edge 登录态，也不提供通用 JS/选择器/表单提交/下载能力。默认只读；`click`/`fill`/`diagram_add_child` 需显式配置 `browser.allow_interaction: true`，其中 `click` 仅限唯一可见、精确可访问名称的原生普通按钮及 `<button role="link">`、`<a role="button" href="#">`、`<h3 role="tab" aria-controls="...">`、无 `href`/无 `role` 的 `<a class="chart-action">` 四种受限控件（另有打开的 `<dialog>` 内 `form[method="dialog"]` 的原生本地关闭按钮极窄例外，仍校验名称/文字/结构及禁用/危险/导航属性），可带 `frame_url` 仅作用于唯一直接子 frame，仍拒绝危险名称、GET/POST/`Continue` 等表单提交、导航/不安全 `<base>`、禁用/隐藏/歧义目标，**不是通用点击**；`fill` 仅限唯一可见的普通文本框（禁止密码/文件/隐藏/敏感字段），`fill` 不回传正文；`diagram_add_child` 仅为 Xmind 匿名试玩页的单一受限写入且不可用于 `batch`。浏览器集成测试仅访问本地临时 HTTP 页面并使用无头 Edge；基准脚本通过测试专用 `sitecustomize` 替身屏蔽桌面截图/输入库，避免真实桌面截图。
