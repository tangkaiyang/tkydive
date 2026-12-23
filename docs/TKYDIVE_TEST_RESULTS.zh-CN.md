# tkydive 测试结果（2026-12-23 修订）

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
