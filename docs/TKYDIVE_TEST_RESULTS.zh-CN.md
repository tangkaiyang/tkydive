# tkydive 测试结果（2026-12-23 修订）

## ZCode 浏览器端到端复测

DeepSeek V4.1 Flash 在三个独立 ZCode CLI 会话中依次打开 GitHub 仓库 Issues 页、新标签打开仓库首页、核对两个标签。每轮只调用一次 tkydive.browser，三个步骤均成功。页面均为 HTTP 200、partial，标题和地址可读，未验证完整列表加载。测试限制了文件、命令行和其他替代工具。

| 输入 | 首次模型请求 | 浏览器批次 | 完整 CLI 耗时 |
|---|---:|---:|---:|
| 自然语言第一次 | 26.655 s | 6.860 s | 41.219 s |
| 结构化 JSON | 1.628 s | 5.813 s | 14.909 s |
| 相同自然语言第二次 | 2.388 s | 8.016 s | 18.709 s |

完整时间包含 ZCode 启动、模型请求、MCP 操作和最终回答。三次样本不能证明结构化输入有固定加速比。另见[扩展实机测试范围](EXTENSION.zh-CN.md)。

## 环境

- Windows 10.0.26300 x64 / Git Bash
- Python 3.12.14，使用已有 `.venv/Scripts/python.exe`
- 依赖：`mcp 2.4.1`、`universal-computer-control 0.1.1`（editable）
- 最终回归使用假桌面、模拟视觉服务及内存帧源，未发送真实键鼠输入或调用外部视觉接口。
- 早期上游回归在初始化 Pillow 后端时可能尝试过桌面截图。该探测仅检查图像尺寸，没有保存或上传图像。最终回归已在引擎注册测试和 UCC stdio 测试子进程中用合成图像替代实际截图，并屏蔽可选的 MSS 和 PyAutoGUI 后端。
- 原始输出保存在本地 `pytest-full.log` 与 `tkydive-stdio-rehearsal.log`（`.gitignore` 已忽略 `*.log`，未提交）。

## 命令与结果

| 命令 | 结果 |
|---|---|
| `.venv/Scripts/python.exe -m pytest tests` | **263 passed**（161 上游/兼容回归 + 102 tkydive 用例），7.5s，退出码 0 |
| `tests/unit/test_tkydive_models.py` | 56 passed（严格单 JSON 对象、单代码围栏、多对象/数组/说明文字/重复键拒绝、错误不泄露不可信字段名与 tag） |
| `tests/unit/test_tkydive_scheduler.py` | 23 passed（并发 start、update await 后复核、旧动作晚返回、累计 max_steps、引擎配置隔离/接口匹配） |
| `tests/unit/test_tkydive_vision.py` | 20 passed（旧错误/超时丢弃、旧帧丢弃、帧尺寸变化安全失败、剩余时长超时上限） |
| `tests/integration/test_tkydive_stdio.py` | 3 passed（真实 MCP stdio 子进程 + 已安装控制台入口检查） |
| `.venv/Scripts/tkydive.exe --version` | `tkydive 0.1.0`，退出码 0 |
| `.venv/Scripts/python.exe scripts/tkydive_stdio_rehearsal.py` | 退出码 0；经已安装 `tkydive.exe` 启动真实 stdio；隔离本机 `UCC_*` 环境并显式 `UCC_TKYDIVE__EXECUTE=false`；6 个工具；dry-run `completed/dry_run`，`step_count=4` |
| 新增/修改代码 `ruff check` | All checks passed |

真实 stdio 预演输出摘要：

```json
{
  "entrypoint": "D:\\t30072652\\shengtaicangceshi\\tkydive\\.venv\\Scripts\\tkydive.exe",
  "tools": [
    "tkydive.start", "tkydive.status", "tkydive.pause",
    "tkydive.resume", "tkydive.stop", "tkydive.update"
  ],
  "started_ok": true,
  "task_id": "task-1",
  "state": "completed",
  "stop_reason": "dry_run",
  "step_count": 4,
  "dry_run": true,
  "history_actions": ["click", "type", "press", "wait"]
}
```

## 本轮修复对照

| 项 | 修复要点 | 回归测试 |
|---|---|---|
| 1 | 视觉回复仅接受单个完整 JSON 对象或单个完整代码围栏；拒绝多对象、数组、说明文字、重复键；`sanitize_errors` 使用固定安全消息并过滤不可信字段名/tag；`VisionProtocolError.message` 与 `str()` 一致 | `test_tkydive_models.py::TestVisionDecisionParsing` |
| 2 | `start` 串行化，并发仅一个通过；`update` 在 await 后复核同一任务仍暂停且版本未变；旧动作晚返回计入累计步数但不推进新计划下标；更新与运行时均受累计 `max_steps` 约束 | `test_concurrent_start_only_one_wins`、`test_update_rechecks_task_state_and_version_after_await`、`test_update_while_old_action_in_flight_does_not_skip_new_plan`、`test_update_cannot_bypass_max_steps` |
| 3 | 暂停/更新清空帧；采集版本变化丢弃旧帧；迟到旧推理错误/超时丢弃；帧/屏幕尺寸变化安全失败 `frame_size_changed`；请求超时不超过任务剩余时间；PIL 编码与帧 data URL 放入工作线程 | `test_pause_and_update_invalidate_in_flight_result`、`test_late_inference_error_does_not_fail_new_plan`、`test_late_inference_timeout_does_not_fail_new_plan`、`test_pause_update_discards_in_flight_capture_frame`、`test_frame_size_change_fails_safely`、`test_frame_size_change_mid_run_blocks_next_action`、`test_rejects_coordinate_click_after_screen_size_change`、`test_total_duration_limit`、`test_engine_frame_source_encodes_pil_in_worker_thread` |
| 4 | 真实引擎路径使用独立配置副本，强制关闭截图/观察持久化与 UCC 独立 VLM 回退，原 UCC 配置默认值不变；离线段覆盖引擎构造、EngineDesktop/EngineFrameSource 接口与无落盘 | `test_real_engine_path_uses_sanitized_config_and_no_observer_files`、`test_engine_desktop_matches_ucc_interfaces` |
| 5 | 移除对第三方 `mcp_types.Tool` 的全局猴子补丁；测试兼容读取 `input_schema`/`inputSchema` 且保留原断言强度；README 顶部新增中文入口与使用说明链接 | `test_mcp_tools.py::test_schemas_are_objects`、`test_compat_does_not_patch_third_party_tool`、`test_tkydive_stdio.py::test_installed_console_entrypoint` |

## 10 项离线验收对照

| # | 验收项 | 覆盖测试 |
|---|---|---|
| 1 | 真实 MCP stdio 列举工具并执行无副作用预演 | `test_tkydive_stdio.py::test_list_tools_and_dry_run_preview`、`scripts/tkydive_stdio_rehearsal.py` |
| 2 | 批量动作顺序、结果检查、首错停止 | `test_tkydive_scheduler.py::TestBatchScheduler::test_order_and_result_checks`、`test_first_error_stops_and_redacts`、`test_engine_desktop_reuses_ucc_input_and_locating` |
| 3 | 忙时拒绝第二任务、并发启动互斥、旧 ID 无法操作新任务 | `test_busy_rejects_second_task_and_old_id_is_inert`、`test_concurrent_start_only_one_wins`；stdio 控制流测试 |
| 4 | 暂停后无新动作、替换计划恢复、旧动作不跳过新计划首步、累计 max_steps | `test_pause_blocks_actions_update_replaces_plan`、`test_update_while_old_action_in_flight_does_not_skip_new_plan`、`test_update_cannot_bypass_max_steps`；stdio 控制流测试 |
| 5 | 等待中停止、模拟 Esc、引擎急停阻止后续输入 | `test_stop_during_waits_blocks_later_input`、`test_esc_listener_triggers_emergency_stop`、`test_engine_emergency_stop_blocks_following_input` |
| 6 | 拒绝非法类型、额外参数、越界坐标、越权动作；视觉回复严格单对象 | `test_tkydive_models.py` 全量；`test_start_rejects_out_of_bounds_and_bad_plan`；stdio 非法调用测试；顶层额外参数由 MCP 参数守卫拒绝 |
| 7 | 默认不输入/不采集/不联网；错误无敏感或不可信回显；真实引擎不落盘截图/观察 | `test_dry_run_has_no_side_effects_and_hides_secret`、`test_defaults_are_safe_and_vision_disabled`、`test_default_build_does_not_probe_screenshot_backends`、`test_openai_client_requires_explicit_config`、`test_real_engine_path_uses_sanitized_config_and_no_observer_files` |
| 8 | 推理延迟与画面变化：过时结果/旧帧/迟到错误超时被丢弃、同帧去重、尺寸变化安全失败 | `test_same_frame_dedupe_and_done`、`test_stale_result_discarded_after_frame_change`、`test_pause_and_update_invalidate_in_flight_result`、`test_pause_update_discards_in_flight_capture_frame`、`test_late_inference_error_does_not_fail_new_plan`、`test_late_inference_timeout_does_not_fail_new_plan`、`test_frame_size_change_fails_safely` |
| 9 | 模型完成/异常/超时/步数耗尽/剩余时间上限/退出清理 | `test_model_exception`、`test_model_timeout`、`test_total_duration_limit`、`test_step_exhaustion`、`test_invalid_model_actions_are_rejected`、`test_stop_cancels_in_flight_inference`、`test_shutdown_cleans_background_work`、`test_esc_cancels_vision_and_latches_stop` |
| 10 | 上游回归 + 新增测试 + OpenCode 示例 + 可复现命令 + 安装入口 | `pytest tests` 263 passed；`tkydive.exe --version`；`examples/opencode.tkydive.example.json`；`docs/TKYDIVE_USAGE.zh-CN.md` |

## 仍未验证项

- 真实桌面实机验证（焦点、中文输入、DPI、人工接管）未执行；真实引擎路径仅用模拟 UCC 后端离线覆盖，未触达真实操作系统输入/截图。
- 未连接真实视觉服务端点；仅覆盖请求构造、超时/错误路径与离线假视觉服务。
- 910B 单机最多八卡并发指标与性能验收未执行。


## 浏览器快速路径实测（2026-12-23 增补）

### 最终回归与 GitHub 实站验证

增加延迟脚本和部分加载处理后，全量 pytest 359 项通过，其中浏览器测试 51 项通过。`ruff check src tests` 通过。全仓检查中 `scripts/` 仍有 7 个既有问题。

ZCode 通过独立 Edge 直接打开仓库 Issues 页，HTTP 200，工具导航耗时 3250 毫秒，`tabs` 核对标题和地址一致。此时 `readiness=partial`，未验证列表全部加载。另一次先访问仓库首页再通过 `follow` 导航成功，复测时等待 10 秒仍未找到链接。目标地址明确时优先直接打开。已有登录态的默认 Edge 通过 `open_url` 打开设置页后，另行核对了仓库名称和网址。未修改设置或删除仓库。

### 首轮基线

- 环境：Windows 10.0.26300 x64 / Git Bash；`.venv/Scripts/python.exe`；Playwright 1.66.1 + 系统 Edge（`channel="msedge"`，测试用 `headless: true`）。
- 范围：仅访问本地临时 HTTP 测试页（127.0.0.1 随机端口）与 tkydive 启动的专用无头 Edge；子进程通过测试专用 `sitecustomize.py` 屏蔽 `mss`/`pyautogui` 并用合成图像替代 `ImageGrab`，未访问外部网络、未执行真实桌面输入或真实桌面截图。

| 命令/测试 | 结果 |
|---|---|
| `.venv/Scripts/python.exe -m pytest tests` | **355 passed**，29.44s，退出码 0 |
| `tests/unit/test_tkydive_browser.py` + `tests/integration/test_tkydive_browser.py` | **47 passed**，10.77s |
| `tests/integration/test_tkydive_stdio.py`（原 6 工具兼容/预演） | **4 passed**，7.01s |
| 修改/新增文件 `ruff check` | All checks passed |

集成覆盖：`tkydive.browser` 仅在 `execute=true`、非假桌面、`browser.enabled=true` 且安装 Playwright 时注册；默认预演/假桌面/显式关闭不注册且不启动浏览器。真实 MCP stdio 调用覆盖 `open`（复用当前标签/`new_tab` 新建）、`inspect`（限量可见链接/按钮、隐藏链接排除、query/fragment 隐藏）、`follow`（精确可访问名称唯一可见链接导航；拒绝歧义、隐藏/缺失、`javascript:`/`mailto:`、`download` 属性和附件下载）、`back`、`wait_text`（动态页面延迟文本成功与短超时）、`tabs`/`switch`、HTTP 404、302 重定向链（隐藏 token/fragment）、导航超时、非法参数（额外字段/非法 URL/非法 tab_id/非法 timeout）、与 `TaskManager` 互斥、急停阻止、服务关闭清理浏览器与页面。另以单元测试断言浏览器启动参数（专用 Edge、隔离临时上下文、无调试端口、`accept_downloads=False`），并用真实无头 Edge 验证启动与关闭清理。

本地无头 Edge 单次延迟实测（127.0.0.1 测试页，仅供参考）：首次启动并 `open` 约 **939 ms**；`inspect` 约 **36 ms**；`follow` 约 **37 ms**；`back` 约 **42 ms**；`wait_text` 超时 0.2s 约 **211 ms**。

## 浏览器批量执行与受控交互实测（2026-12-23 增补）

### 实现范围

- 新增 `tkydive.browser` 动作：`scroll`（有界整数 `dy`，±2000）、`click`、`fill`、`batch`（1-20 步）。
- `click`/`fill` 仅在本地配置 `tkydive.browser.allow_interaction: true` 时启用，默认只读；未开启时由参数守卫/控制器在**执行前**返回 `ValidationError`。
- `click` 只允许唯一可见、精确可访问名称的原生普通按钮（`button` / `input[type=button]`），拒绝表单提交/重置按钮、带 `formaction` 等属性的按钮以及删除/购买/发送等危险名称；另仅极窄例外允许打开的 `<dialog>` 内 `form[method="dialog"]` 的本地关闭按钮（`type` 属性缺省、无 `role`、`aria-label` 与请求名精确同为 `Close`/`关闭`、可见文字仅 `×`/`Close`/`关闭`、`el.form === el.closest("form")`、表单无 `action`/`target` 且无表单关联或覆盖属性），仍拒绝 GET/POST/`Continue` 等其它提交。
- `fill` 只允许唯一可见、精确可访问名称且可编辑的普通文本框（`input[type=text|search]` / `textarea`），拒绝密码/文件/隐藏/敏感字段（token/secret/OTP/银行卡/邮箱等）及只读/禁用/歧义目标；结果只返回 `filled` 与字符数 `chars`，不回传正文。
- `batch` 所有步骤预先严格校验（拒绝嵌套 `batch`、未知字段、越界 `dy`、非法 URL/文本/名称），整批共用同一浏览器锁与桌面互斥槽；逐步检查急停、受 `batch_timeout_s` 总时长约束；首个失败立即停止且不重试/不重放；按步返回 `elapsed_ms`/`result`，顶层返回 `completed_steps`、`failed_step`、`total_elapsed_ms`；失败时不回显输入正文、URL query/fragment 或异常原文。
- MCP 参数守卫、工具描述、配置示例（`.env.example`、`config.example.yaml`、`examples/tkydive-config.example.yaml`）、中文使用说明与 `AGENTS.md` 已同步更新；本轮未改动浏览器扩展相关代码。

### 命令与结果

| 命令/测试 | 结果 |
|---|---|
| `.venv/Scripts/python.exe -m pytest tests -o addopts="" -q` | **493 passed**，89.98s，退出码 0（含当前仓库 companion/extension 阶段新增测试；本轮未改动这些文件） |
| `tests/unit/test_tkydive_browser.py` + `tests/integration/test_tkydive_browser.py` | **95 passed**，35.46s |
| 本轮修改/新增文件 `ruff check` | All checks passed（`browser.py`、`mcp_tools.py`、`server.py`、`config.py`、浏览器测试、`scripts/tkydive_browser_benchmark.py`） |
| `.venv/Scripts/python.exe scripts/tkydive_browser_benchmark.py --rounds 20` | 退出码 0；真实 MCP stdio + 无头 Edge；单步与 batch 均 20/20 成功 |

测试覆盖（真实无头 Edge + 本地 127.0.0.1 动态测试页 + 真实 MCP stdio 调用）：

- 批量只读导航：`open`/`follow`/`wait_text`/`back`/`tabs`/`open new_tab`/`switch`/`inspect` 顺序执行、逐步结果与总耗时、URL query/fragment 隐藏。
- 批量交互与单步动作：`fill` + `wait_text` + `click` + `wait_text` + `scroll` + `wait_text` + `inspect`；验证页面实际更新、`fill` 正文与 URL 敏感参数不回显、单步 `fill`/`click`/`scroll` 可用。
- 非法动作与只读门禁：默认配置下 `click`/`fill` 及含它们的 `batch` 在执行前返回 `ValidationError` 且页面不变；空/超 20 步/嵌套 `batch`/非对象步骤/额外字段/越界或非整数 `dy`/非法文本均被拒绝。
- 目标安全：`Password`、`API Token`、`Avatar File`、`Hidden Field`、`Count`、`Readonly Field`、`Disabled Field`、`Duplicate Field`、`Missing Field` 的 `fill` 被拒绝；`Delete`、`Send Message`、`Apply Form`、`Save Form`、`Duplicate Action`、`Hidden Action`、`Disabled Action`、`Missing Action` 的 `click` 被拒绝；正文/目标名不回显。
- 本地原生 dialog 关闭：打开的 `<dialog>` 内 `form[method="dialog"]` 中 `aria-label`/请求名同为 `Close` 或 `关闭`、文字为 `×`/`Close`/`关闭` 的原生关闭按钮可点击并实际关闭 dialog；GET/POST、`Continue`、`action`/`target`、`formaction`、`type=submit` 及 dialog 外 `form` 均返回 `UnsafeButton` 且未触发点击。
- 失败即停/不重放：批量中第 3 步失败后仅返回前 3 步结果，`failed_step=2`，后续 `Increment` 未执行，页面保持 `Count 1` 而非 `Count 2`。
- 批次总超时：`batch_timeout_s=0.4` 下 `wait_text` 被批次剩余时间截断，`failed_step=0`、`error.type=TimeoutError`，后续 `click` 未执行。
- 互斥/锁/急停（进程内真实浏览器 + FakeDesktop）：桌面任务活动时 `batch` 返回 `BusyError`；批次执行中启动桌面任务返回 `BusyError`；并发浏览器调用在同一浏览器锁上串行；`wait_text` 轮询期间触发急停返回 `failed_step=0`、`error.type=EmergencyStopEngaged`，后续调用继续被急停阻止。

### 本地 benchmark 摘要（真实 MCP stdio，20 轮）

脚本：`scripts/tkydive_browser_benchmark.py`（默认 20 轮，至少 20 轮；实际通过 `mcp.ClientSession` + stdio 子进程调用 `tkydive.browser`，非进程内；子进程注入测试专用 `sitecustomize.py` 屏蔽 `mss`/`pyautogui` 并替代 `ImageGrab`，避免真实桌面截图；仅访问本地 127.0.0.1 临时页面）。每轮相同 8 个动作：`open` → `fill` → `wait_text` → `click` → `wait_text` → `scroll` → `wait_text` → `inspect`。

| 模式 | MCP 调用/轮 | 实测总调用 | 成功率 | 冷启动（首次 `open`，含 Edge 启动） | 预热轮 | 暖态 P50 | 暖态 P95 | 暖态均值 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| 单步（每次一个 MCP 调用） | 8 | 160 | 20/20 = 100% | 917.820 ms | 179.044 ms | 175.225 ms | 203.009 ms | 172.278 ms |
| batch（一次 MCP 调用 8 步） | 1 | 20 | 20/20 = 100% | 955.174 ms | 207.548 ms | 161.851 ms | 173.394 ms | 157.645 ms |

- 对比：MCP 调用次数 **8 → 1**；暖态 P50 比值 `batch/single = 0.924`（batch 约 **1.08x** 更快）；batch 服务端自报 `total_elapsed_ms` P50 156.0 ms、P95 172.0 ms。
- 启动开销单列：MCP 会话初始化约 1.78–1.97 s；首次浏览器 `open`（含 Playwright/Edge 启动）约 0.92–0.96 s；以上均未计入暖态 P50/P95。脚本输出含每轮原始耗时与 Python/Playwright/MCP 版本。

## 浏览器导航就绪调整实测（2026-12-24 增补）

`open`/`follow`/`back` 初始最多等待 `domcontentloaded` 200 ms，页面可读立即返回；暂不可读且非 HTTP 错误时每 100 ms 检查一次，自 `commit` 起最多等待 4 秒，并受剩余 `timeout_s` 与 `batch_timeout_s` 约束。可读但延迟脚本未完成时返回 `readiness=partial`，需用 `wait_text` 等待具体目标文本；空页面或始终不可读页面等待至上限后返回 `TimeoutError`。

本地独立无头 Edge + 127.0.0.1 临时测试页，`timeout_s=2.5`，预热 3 轮后取中位数（修改前 → 修改后）：

| 场景 | 修改前 | 修改后 | 结果/说明 |
|---|---:|---:|---|
| 静态页面 | 27.5 ms | 23.4 ms | 可读返回 |
| 2 s `defer` 慢脚本 | 1510 ms | 217.4 ms | 均为 `partial` |
| 650 ms 后插入正文 | 17.3 ms（失败） | 681.7 ms（成功） | 轮询等待后成功 |
| 空正文页面 | 17.5 ms（失败） | 2506.1 ms（失败） | 均为 `TimeoutError`，新实现受 `timeout_s=2.5` 剩余超时约束 |

以上为本地合成页面数据：可读页面可提前返回、稍后出现正文的页面可等待成功；但空正文或始终不可读的页面现在需等到期限上限才失败，失败返回明显变慢，因此不能宣称所有网页都提速。

真实临时探针一次运行 DataTables、jQuery UI、Chart.js 三项均通过（PASS），三项初始 `open` 均为 `readiness=partial`。
