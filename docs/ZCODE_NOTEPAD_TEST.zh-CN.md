# ZCode 记事本视觉实测

2026-12-23，Windows，ZCode CLI 0.18.4，模型为 `volcengine/deepseek-v4.1-flash`。本次只验证了一个专用记事本窗口内的两行输入。

## ZCode 直接调用 MCP

仅使用项目级配置时，ZCode 读到配置但没有连接 tkydive。临时将[预演配置](../examples/zcode.tkydive.dry-run.json)置于用户级 `~/.zcode/cli/config.json` 后，启动日志确认连接 6 个工具。模型调用了 `mcp__tkydive__tkydive_start` 和 `mcp__tkydive__tkydive_status`，输入、回车、输入共三步，结果为 `completed` 和 `dry_run=true`。测试结束后已移除临时配置。若另行接入，请按本机路径合并配置，避免覆盖已有服务。示例强制预演。

## 真实窗口测试

ZCode 运行了[专用脚本](../scripts/tkydive_notepad_vision_smoke.py)，通过进程内 MCP 的 `call_tool` 启动视觉任务并查询状态。使用 tkydive 调度器和真实模型，注入测试专用的记事本窗口采集与输入适配器。视觉模型接收的是编辑区裁剪图。测试只放行指定的下一步输入和完成动作，按窗口句柄定向发送字符和回车。控件回读结果如下。

```text
你好，这是桌面自动化测试
DeepSeek V4.1 Flash
```

| 观测项 | 成功轮次 |
|---|---|
| 任务状态 | completed，done，dry_run=false |
| 动作及推理 | 3 步，4 次推理，过期丢弃 0 次 |
| 视觉任务耗时 | 6.75 秒 |
| 总耗时 | 15.079 秒，含连通性检查、诊断和启动 |
| 窗口及文件 | 窗口可见，文本逐字匹配，临时文件仍为 0 字节 |

## 复现与限制

需要项目虚拟环境和 Windows 输入依赖。关闭记事本前请自行保留未保存的工作。脚本检测到已有记事本时会拒绝启动。仅向测试进程提供 `TKYDIVE_TEST_URL`（OpenAI 兼容基础地址，含 /v1）、`TKYDIVE_TEST_MODEL` 和 `TKYDIVE_VLM_API_KEY`。从项目根目录运行 `.venv\Scripts\python.exe scripts\tkydive_notepad_vision_smoke.py`。该操作会调用配置的服务并打开记事本。

默认客户端的 200 个输出 token 在部分请求中全部用于推理，导致动作正文为空。成功轮次使用了脚本内的 1200 token 回退值。记事本换行使用定向的 VK_RETURN 键消息。两项适配均限测试脚本。测试未验证默认整桌面后端、任意任务、并发或长期稳定性。
