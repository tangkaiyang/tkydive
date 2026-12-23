# tkydive 使用说明（首版）

tkydive 是建立在 Universal Computer Control（UCC）之上的本地任务队列 MCP 服务。它复用 UCC 的引擎、配置、原生定位/输入/校验、安全策略与急停机制，但**只通过 stdio MCP 暴露 6 个任务接口**，避免调用方绕过队列直接操作桌面。原 `ucc` / `universal-computer-control` 入口保持兼容。

首版范围：Windows 单进程单桌面、无语音链路；支持结构化动作批次和显式启用的内网视觉模式。**默认预演（dry-run）**：不发送输入、不采集截图、不联网；真实执行必须在本地配置中显式开启。

## 1. 安装与启动

```bash
# 在项目根目录执行
uv venv --python 3.12
uv pip install --python .venv/Scripts/python.exe -e ".[dev,vlm]"
```

以上依赖用于离线开发和预演。Windows 实机输入、UIA、快速截图和 OCR 还需安装可选依赖，详见[实机验证计划](../tkydive-design.md#实机验证计划)。首次使用可将 `examples/tkydive-config.example.yaml` 复制为本地 `config.yaml`，保留默认的预演设置。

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
| `tkydive.start` | `actions` 或 `goal`（二选一） | 异步启动任务，立即返回 `task_id`；忙时拒绝第二个任务 |
| `tkydive.status` | `task_id` | 返回 `state`、`step_count`、`elapsed_s`、`stop_reason`、有界 `history` 等 |
| `tkydive.pause` | `task_id` | 在下一步前暂停，并使在途规划结果失效 |
| `tkydive.resume` | `task_id` | 恢复暂停任务（执行当前计划/目标） |
| `tkydive.update` | `task_id` + `actions` 或 `goal` | 仅暂停期间允许，替换未执行的计划或视觉目标，旧计划作废 |
| `tkydive.stop` | `task_id` | 停止任务并取消等待/后台工作，返回最终状态 |

- 所有操作按 `task_id` 定位；任务结束后的旧 ID 只能从有界历史中读取状态，**不能影响新任务**。
- 成功返回 `{"ok": true, ...}`，失败返回 `{"ok": false, "error": {"type": ..., "message": ...}}`。
- 未知/额外顶层参数、非法类型、越界坐标、非白名单动作都会被拒绝；错误信息不回显输入正文。

### 任务状态与停止原因

- `state`：`running` / `paused` / `completed` / `failed` / `stopped`
- `stop_reason` 示例：`completed`、`done`、`dry_run`、`user_stop`、`esc_stop`、`emergency_stop`、`step_failed`、`vision_timeout`、`vision_error`、`vision_invalid_action`、`frame_size_changed`、`max_steps`、`max_duration`、`frame_error`、`shutdown`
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
    {"action": "wait", "condition": {"kind": "change"}, "timeout_s": 5}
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
- 动作列表长度受 `tkydive.max_steps` 限制；顺序执行，每一步检查结果，首次失败立即停止（fail-stop）。
- 并发 `start` 只允许一个任务通过；暂停中替换计划时旧动作晚返回仍计入累计步数但不推进新计划下标，`update` 不能绕过累计 `max_steps`。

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
```

模式说明：

| 配置 | 行为 |
|---|---|
| 默认（`execute: false`, `fake_desktop: false`） | 纯预演：不构建真实输入/截图后端，不发送输入，不采集截图，不调用视觉接口；只做严格校验与顺序模拟 |
| `fake_desktop: true` | 离线假桌面：用于测试/预演，可配合 `execute: true` 验证队列控制流，但不触碰真实 OS |
| `execute: true`（且非假桌面） | 真实执行：构建 UCC 引擎，复用 UCC 定位、输入、策略、校验与急停；Windows 下启动 Esc 监听 |

安全约束：

- 真实执行必须本地显式配置 `tkydive.execute: true`；视觉模式还必须显式开启 `tkydive.vision.enabled: true` 并配置 `base_url`/`model`。
- 真实执行时 `tkydive` 使用独立配置副本构建 UCC 引擎，强制关闭 `persistence.save_screenshots` 与 `persistence.save_observations`，并禁用 UCC 自身的 `vision.vlm` 回退，只允许 `tkydive.vision` 显式配置的端点；原 UCC 配置与 `ucc` 默认行为不变。
- 暂停、更新、停止和 Esc 都会递增任务版本，使在途视觉结果失效；每步执行前与等待期间都会检查停止/急停/超时状态。
- 已发送给系统的输入无法撤销。Windows 真实执行期间通过 `GetAsyncKeyState` 轮询物理 Esc，触发后调用 UCC `engine.stop.trigger("Esc pressed")`（沿用 UCC 急停/停止文件机制），并取消当前任务。
- **禁止自动复位急停**：Esc 或引擎急停触发后，后续 `start` 返回 `EmergencyStopEngaged`；需人工通过 UCC 机制复位后才能继续。

## 6. 视觉模式

`start(goal="...")` 进入视觉模式（需上述显式配置）：

1. 独立异步采集循环周期性抓取最新一帧，只保存在内存（不写截图文件、不输出到状态/日志）；暂停/更新会清空旧帧并丢弃旧版本采集中途返回的帧，PIL 编码在工作线程执行。
2. 仅当画面内容（SHA-256 摘要）或尺寸变化、或任务版本变化时触发一次推理；同一帧重复采集不会重复请求。
3. 每个桌面/管理器同一时刻至多一条在途请求。
4. 推理返回后比较：任务版本、目标代数、任务状态、当前帧摘要与尺寸是否与请求时一致；任一不一致即丢弃过时结果（`stale_discarded` 计数增加），不执行动作；迟到的旧推理错误/超时同样丢弃，不结束新计划。
5. 模型必须返回恰好一个完整 JSON 对象（可兼容单个完整代码围栏）；多对象、数组、夹带说明文字、重复键、额外字段、越界坐标、非法键名一律判为 `vision_invalid_action`，错误信息不回显不可信字段名/tag。
6. 帧尺寸变化时旧坐标失效，任务安全失败为 `frame_size_changed`；批量坐标点击前也重新确认屏幕尺寸。
7. 限制：`max_steps`（执行步数）、`max_duration_s`（活动总时长）、`request_timeout_s`（单请求超时，且不超过任务剩余时间）。
8. 模型异常/超时/步数耗尽/帧采集异常都会停止任务并给出可诊断 `stop_reason`。

本地端点请求格式为 OpenAI 兼容 `POST {base_url}/chat/completions`；只有在环境变量 `api_key_env` 指向的变量存在且非空时才附带 `Authorization: Bearer ...`，密钥值不会写入配置、状态、日志或错误信息。

## 7. 可复现命令

```bash
# 全量测试（上游回归 + 新增）
.venv/Scripts/python.exe -m pytest tests

# 仅新增测试
.venv/Scripts/python.exe -m pytest \
  tests/unit/test_tkydive_models.py \
  tests/unit/test_tkydive_scheduler.py \
  tests/unit/test_tkydive_vision.py \
  tests/integration/test_tkydive_stdio.py

# 真实 stdio 预演（显式 UCC_TKYDIVE__EXECUTE=false、隔离本机 UCC_* 环境，优先使用已安装 tkydive 入口）
.venv/Scripts/python.exe scripts/tkydive_stdio_rehearsal.py

# 新增代码 ruff 检查
.venv/Scripts/python.exe -m ruff check src/tkydive \
  tests/unit/test_tkydive_models.py \
  tests/unit/test_tkydive_scheduler.py \
  tests/unit/test_tkydive_vision.py \
  tests/unit/test_mcp_tools.py \
  tests/integration/test_tkydive_stdio.py \
  tests/mocks/tkydive_mocks.py \
  scripts/tkydive_stdio_rehearsal.py \
  src/universal_computer/mcp/compat.py
```

## 8. 已知边界

- 首版仅支持 Windows 单进程单桌面；多用户共享桌面/视觉服务扩容、DXGI/UIA 事件优化需按实机测量决定。
- `fake_desktop` / 假视觉服务用于离线测试与预演，不替代真实验证。
- 真实视觉模式下，采集循环与 UCC 文本定位的截图/观察记录均不落盘；仍会按 UCC 日志配置写日志与动作历史。
- 实机验证（焦点、中文输入、DPI、人工接管、真实桌面引擎路径、910B 并发指标）尚未在本轮离线验收中执行，计划见 `tkydive-design.md`。
