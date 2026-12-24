# tkydive Windows 浏览器伴侣（Edge/Chrome 扩展首版）

本目录说明独立的可选浏览器伴侣（companion）第一版：用户在**自己已登录的 Edge/Chrome** 中通过扩展工具栏图标逐个标签页显式授权，然后由独立 MCP 服务 `python -m tkydive.companion` 进行只读导航类操作。它不修改现有 `tkydive` / `tkydive.browser` 的行为，也不使用全站 host 权限。

> 本轮实现与测试没有实际安装注册表项、没有修改浏览器配置、没有操作用户真实浏览器、没有抓屏、没有读取凭据、没有访问外网，也没有连接其他代理或 MCP。真实浏览器与安装脚本的未实测项见文末。

## 1. 组成与安全模型

新增文件：

- `extension/manifest.json`：MV3 清单，只申请 `activeTab`、`scripting`、`nativeMessaging`。
- `extension/background.js`：Service Worker，管理单标签授权/撤销、native 端口、页面动作白名单与结果净化。
- `extension/dom.js`：注入页面的纯 DOM 函数（inspect / scroll / wait_text / follow），函数自包含，不执行调用方脚本。
- `extension/install.ps1`、`extension/uninstall.ps1`：Windows 当前用户手动运行的可逆安装/卸载脚本。
- `src/tkydive/companion.py`：独立 MCP stdio 服务（唯一工具 `tkydive.companion`）。
- `src/tkydive/companion_host.py`：浏览器启动的 native messaging host（`python -m tkydive.companion_host`）。
- `src/tkydive/companion_ipc.py`、`src/tkydive/companion_protocol.py`：本机 IPC、会话文件、帧协议与严格校验。
- `examples/zcode.companion.example.json`：ZCode MCP 接入示例。
- `tests/unit/test_companion*.py`、`tests/integration/test_companion_stdio.py`：本轮测试。

安全边界：

- **只按标签授权**：用户点击工具栏图标只授权当前 HTTP(S) 标签；图标显示绿色 `ON` 徽标。再次点击撤销；切换标签、关闭标签、跨源导航、native 端口断线或 MCP 服务退出都会自动撤销。授权状态只保存在 Service Worker 内存中（不申请 `storage` 权限），Service Worker 休眠/重启后按未授权处理（fail-closed），需重新点击图标授权。
- **仅授权标签**：请求到达时再次校验标签仍存在、仍为活动标签、仍为已授权 origin；任何不一致都会撤销并拒绝。
- **页面文本不可信**：标题、URL、链接名、按钮名、等待文本都只作为数据返回，绝不会被当作指令执行。
- **首版只读导航**：只有 `inspect`、有限 `scroll`、短 `wait_text`、同源唯一精确名称的 `follow`。没有任意 JavaScript、CSS 选择器、键盘/鼠标、点击任意元素、表单提交、消息发送、表单值读取、Cookie 读取或下载。`follow` 只用固定 DOM 函数解析普通 `<a href>`，再调用 `chrome.tabs.update` 导航同源 URL，不点击页面元素。
- **native 来源校验**：host 校验浏览器传入的扩展 origin、`host.json` 中允许的扩展 ID，以及扩展 `hello` 里的 `extensionId`；三者必须一致。native host 清单的 `allowed_origins` 也只含该扩展 ID。
- **本地 IPC**：MCP 服务只监听 `127.0.0.1` 的随机端口，不使用 HTTP 控制端口、不监听公网、不使用静态令牌、不使用 pickle。每个 MCP 会话生成高熵随机令牌，写入当前用户私有 `%LOCALAPPDATA%\tkydive\companion\session.json`；host 主动连接服务，双方通过挑战/令牌/HMAC 证明完成双向校验。只有一个活动 host 连接；所有消息有大小上限、请求 ID 校验和超时；断开/撤销会使在途请求失效；正常退出删除会话文件。
- **严格协议**：native messaging 使用 4 字节本机字节序长度前缀 + UTF-8 JSON；严格 JSON（拒绝重复键、非有限数、非对象、非法 UTF-8），单帧上限 128 KiB；请求/响应字段、动作、参数、结果全部白名单校验并做长度/数量限制。stdout 只输出 native 帧，诊断只写 stderr。

## 2. 启动顺序（重要）

1. **先启动 MCP 服务** `python -m tkydive.companion`（由 MCP 客户端拉起），它创建 loopback IPC 监听并写入本次会话的 `session.json`。
2. 在浏览器中加载已解压扩展（见第 3 节），并手动运行一次安装脚本注册 native host（见第 4 节）。安装脚本不会启动 MCP 服务，也不会修改浏览器设置。
3. 打开已登录的 HTTP(S) 页面，**点击扩展工具栏图标授权该标签**。扩展此时才通过 `connectNative` 启动 native host；host 校验来源后主动连接第 1 步的 MCP IPC，并完成双向认证，之后扩展徽标才变为 `ON`。
4. 调用 MCP 工具 `tkydive.companion`。

如果 MCP 服务未启动或已退出：授权会失败并显示红色 `!` 徽标；已授权会话会在 IPC 断开后自动撤销。启动 MCP 服务后再次点击图标即可重试。若浏览器先启动而 MCP 后启动，不要假设已有授权仍然有效，请重新点击图标授权。

## 3. 加载扩展（手动，不自动修改浏览器配置）

1. 在 Edge 打开 `edge://extensions`，或在 Chrome 打开 `chrome://extensions`。
2. 打开“开发人员模式 / Developer mode”。
3. 选择“加载解压缩的扩展 / Load unpacked”，指向本仓库的 `extension/` 目录（仅加载该目录，不要把整个仓库作为扩展加载）。
4. 在扩展卡片上复制扩展 ID（32 位小写字母 a-p）。例如 `aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa`。
5. 不要把扩展发布到商店，也不要为它添加全站 host 权限；清单只使用 `activeTab`、`scripting`、`nativeMessaging`。

## 4. 安装 native host（Windows 当前用户，手动运行）

安装脚本只写当前用户目录和 `HKCU` 注册表，不写 `HKLM`，不修改浏览器配置，不自动安装扩展。脚本会：

- 严格校验 `-ExtensionId` 为 32 位小写 a-p。
- 校验 `-PythonExe` 必须是绝对路径且指向 `python.exe`；默认使用项目 `.venv\Scripts\python.exe`。
- 拒绝覆盖已有的、指向其他位置的 native host 注册表值，或缺少本工具标记的无关安装目录/清单。
- 在 `%LOCALAPPDATA%\tkydive\companion\` 下生成：
  - `bin\tkydive-native-host.exe`：由 `.NET Framework 4.x` 的 `csc.exe` 编译的启动器，浏览器通过它启动 `python -m tkydive.companion_host`，并传递浏览器提供的 origin 参数；
  - `com.tkydive.companion.json`：native host 清单，`path` 指向上述绝对路径的启动器，`allowed_origins` 只包含 `chrome-extension://<ExtensionId>/`；
  - `host.json`：允许的扩展 ID；
  - `install.json`：卸载标记。
- 在 `HKCU\Software\Google\Chrome\NativeMessagingHosts\com.tkydive.companion` 和/或 `HKCU\Software\Microsoft\Edge\NativeMessagingHosts\com.tkydive.companion` 写入默认值，内容为上述清单绝对路径。

在项目根目录打开 PowerShell 手动执行（替换扩展 ID；可用 `-Browser Edge` / `-Browser Chrome` / `-Browser Both`，默认 `Both`）：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\extension\install.ps1 `
  -ExtensionId "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" `
  -Browser Both
```

如果 `.venv` 不在项目根目录或使用其它 Python：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\extension\install.ps1 `
  -ExtensionId "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" `
  -PythonExe "C:\absolute\path\to\python.exe"
```

说明：

- 启动器需要系统自带的 .NET Framework 4.x `csc.exe`（Windows 10/11 通常位于 `C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe`）。脚本找不到时会直接失败，不会写注册表。
- 重复运行安装脚本可更新自己的安装（同一安装目录、同一清单路径、标记有效时）；遇到无关注册表项/目录会拒绝覆盖。
- 安装后若浏览器已经打开，可能需要重启浏览器或重新加载扩展，让浏览器重新读取 native host 注册表（本轮未实测）。

卸载（可逆；同样只处理当前用户）：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\extension\uninstall.ps1 -Browser Both
```

卸载脚本只删除默认值指向本工具清单路径的 `HKCU` 注册表项，以及带有效 `install.json` 标记的已知文件；不会删除无关注册表值或未知文件。卸载后在浏览器扩展页手动移除扩展即可。`-ExtensionId` 可选；如提供则同样严格校验。

## 5. MCP 接入示例

示例见 `examples/zcode.companion.example.json`，把路径替换为本机绝对路径后合并到 ZCode 配置：

```json
{
  "mcp": {
    "servers": {
      "tkydive-companion": {
        "type": "stdio",
        "command": "C:/Users/you/tkydive/.venv/Scripts/python.exe",
        "args": ["-m", "tkydive.companion"],
        "cwd": "C:/Users/you/tkydive",
        "env": {
          "PYTHONPATH": "C:/Users/you/tkydive/src"
        },
        "enabled": true
      }
    }
  }
}
```

其它 MCP 客户端使用相同的 `command`/`args`/`cwd`/`env` 语义即可（stdio 传输）。该服务只注册一个工具 `tkydive.companion`，不会暴露桌面任务队列或其它 MCP 工具。

## 6. 工具与动作白名单

调用形式：`tkydive.companion` 工具，`action` 必填，只允许以下四种动作；其它字段或类型一律返回 `ValidationError`，不会回显请求正文。

| action | 参数 | 行为与边界 |
|---|---|---|
| `inspect` | 无 | 返回当前页 `title`、脱敏 `url`（去掉 query/fragment/凭据）、最多 30 条可见链接 `{name,url}`、最多 30 个可见按钮名称、`truncated`。隐藏元素跳过；非 http(s) 或带 `download` 的链接 `url` 为 `null`；名称/URL 有长度上限。 |
| `scroll` | `direction`: `up`/`down`；`steps`: 1..3（默认 1） | 每次最多滚动约 `0.8 * 视口高度 * steps`，硬上限 2400 px；返回 `scroll_y`、`at_top`、`at_bottom`。 |
| `wait_text` | `text`：非空、≤200 字符、无控制字符；`timeout_s`：0.1..5 秒（默认 3） | 在可见页面文本中等待包含该文本（空白归一化、大小写敏感）；超时返回 `TimeoutError`。 |
| `follow` | `name`：非空、≤200 字符、无控制字符 | 在当前文档查找可见的普通 `<a href>`，其可访问名称（aria-label/可见文本/title/img alt）归一化后与 `name` 精确相等且唯一。拒绝：未找到、多个同名可见链接、`download` 属性、`target` 非空且不是 `_self`、非 http(s)（`javascript:`/`mailto:`/`data:` 等）、带凭据、跨源、链接数超过 300。通过后在同标签导航，并等待加载完成；跨源重定向会撤销授权并失败。 |

成功返回 `{"ok": true, "action": "...", ...结果字段}`；失败返回 `{"ok": false, "error": {"type": "...", "message": "..."}}`。常见错误类型：`ValidationError`、`BridgeUnavailable`、`TimeoutError`、`NotAuthorized`、`LinkNotFound`、`AmbiguousLink`、`DownloadBlocked`、`InvalidLink`、`CrossOriginLink`、`NavigationError`、`ScriptError`。

所有动作都受超时限制（MCP 服务侧 inspect/scroll 4 秒、follow 7 秒、wait_text 为 `timeout_s + 1.5` 秒；扩展侧更短）；超时会取消请求，迟到响应被忽略。请求进行中撤销授权、切换/关闭标签、跨源导航或断线，旧请求立即失效。

## 7. 本地 IPC 与协议细节

- MCP 服务启动时绑定 `127.0.0.1:0`（随机端口），只接受来自回环地址的连接；不监听 `0.0.0.0`/公网，不提供 HTTP 控制接口。
- 会话文件：`%LOCALAPPDATA%\tkydive\companion\session.json`（`TKYDIVE_COMPANION_RUNTIME_DIR` 仅供测试/隔离覆盖，必须绝对路径），包含 `v`、`port`、每次会话随机 `token`、`pid`、`createdAt`、`instance`；目录/文件创建时尽量设置 `0700`/`0600`，Windows 下 `%LOCALAPPDATA%` 本身为当前用户私有目录。无静态令牌。
- 握手：服务发 `challenge(serverNonce)` → host 发 `auth(token, clientNonce, extensionId, origin)` → 服务校验 token/origin/扩展 ID，回 `auth_ok(serverProof)`；host 用同一 token 校验 HMAC `serverProof`（双向认证）。token 错误、origin/扩展 ID 不匹配、第二个并发 host 都会被拒绝。
- 所有 IPC/native 消息都是 4 字节长度前缀 JSON（不使用 pickle），单帧上限 128 KiB；严格 JSON，拒绝重复键/NaN/非对象；校验消息类型、32 位十六进制请求 ID、动作/参数白名单、响应结果结构与数量上限。native host 只把白名单请求转发给扩展，只把匹配请求 ID 的白名单响应转发回服务；未知 ID/畸形帧按协议错误断开（fail-closed）。
- 超时：服务侧为每个请求设超时；超时后发送 `cancel`，host 转发给扩展并记录取消 ID，迟到响应被忽略；扩展撤销/断线时 pending 请求被拒绝或断开。
- 清理：MCP 正常退出时关闭监听、断开活动 host、取消处理任务并删除自己的 `session.json`（只删除 token 匹配的文件）。host 退出时关闭 IPC；IPC 断开时向扩展发送 `closed` 并退出。旧会话文件/端口不可达时 host 拒绝连接。

## 8. 测试与验证

本轮运行（仅新增测试与 ruff）：

```powershell
.venv\Scripts\python.exe -m pytest `
  tests/unit/test_companion_protocol.py `
  tests/unit/test_companion_ipc.py `
  tests/unit/test_companion_host.py `
  tests/unit/test_companion_extension.py `
  tests/integration/test_companion_stdio.py

.venv\Scripts\python.exe -m ruff check `
  src/tkydive/companion.py `
  src/tkydive/companion_protocol.py `
  src/tkydive/companion_ipc.py `
  src/tkydive/companion_host.py `
  tests/unit/test_companion_protocol.py `
  tests/unit/test_companion_ipc.py `
  tests/unit/test_companion_host.py `
  tests/unit/test_companion_extension.py `
  tests/integration/test_companion_stdio.py
```

已覆盖：

- 严格帧编码/解码、异常长度/截断/非法 UTF-8/重复键/非有限数/非对象、URL 脱敏与 origin、工具参数/请求/响应/结果白名单、会话文件与配置校验。
- **真实本地 IPC**：`127.0.0.1` 随机端口、会话文件写入/删除、错误 token 拒绝、第二个 host 拒绝、HMAC 双向校验（错误 server proof 拒绝）、真实请求/响应、超时取消与迟到响应忽略、断线使 pending 失败、畸形帧断开、服务停止清理。
- **真实 MCP stdio 调用**：启动真实 `python -m tkydive.companion`，通过 MCP 客户端列工具、参数校验、无 host 报错、真实 native host 子进程与 4 字节 native 帧往返（inspect/scroll/wait_text/follow）、错误透传、超时取消、模拟撤销断线、重连、MCP 退出时 host 退出与会话文件清理。
- **Node/mock chrome**：授权/再次点击撤销、图标徽标、标签切换/关闭/跨源导航自动撤销、同源导航保持授权、越权动作与畸形请求拒绝、撤销使 pending 请求失效且不再发响应、native 断线/连接失败/hello 阶段断线、follow/scroll/wait_text 超时和错误映射。
- **纯 DOM 函数**：在 Node 中用 fake DOM 验证 inspect 可见性/脱敏/数量上限、follow 同源/唯一精确名称/下载与危险协议拒绝、scroll 范围、wait_text 短超时。

### 2026-12-23 隔离 Edge 补测

ZCode 在 Edge 158 临时配置中加载扩展，确认后台服务启动、权限清单与事件监听器正常。另在本地 HTTP 页上以 ES 模块加载原版 dom.js，验证读取、滚动、等待、同源链接解析和敏感信息过滤。运行 `.venv/Scripts/python.exe -m pytest tests/integration/test_companion_edge_live.py`，2 项通过，耗时 1.83 秒。该测试没有安装系统组件。

**尚未覆盖的环节**

- 未测试 Chrome 加载、工具栏点击授权、徽标、真实 activeTab 授权、connectNative 和扩展脚本注入的完整流程。
- 未运行 `install.ps1` / `uninstall.ps1`，未实际编译/启动生成的 `.exe` 启动器，未读写真实 `HKCU` 注册表或修改任何浏览器/系统配置；脚本仅做了 PowerShell 语法解析和代码审阅，需用户按上文手动验证。
- 未对真实已登录网站或本地真实浏览器页面执行 DOM 注入；DOM 测试使用 Node fake DOM。
- `follow` 无法检测服务器响应头 `Content-Disposition: attachment` 触发的下载（没有额外权限读取响应头）；已拒绝 `<a download>`、危险协议与跨源链接，但附件响应是已知限制。
- 未验证 PowerShell 脚本在极旧 PowerShell/.NET 版本、含特殊字符路径或非默认浏览器安装路径下的行为。

## 9. 已知限制

- 仅 Windows 当前用户安装脚本；MCP 服务与 host 的 Python 代码可在其它平台运行，但非本轮目标。
- 每用户建议只运行一个 `tkydive.companion` MCP 实例；会话文件为单文件，多个实例会互相覆盖会话（后启动者生效）。
- 授权不持久化：Service Worker 重启/浏览器重启后授权丢失，需重新点击图标；这是有意的 fail-closed 行为。
- 只操作当前标签的主文档，不遍历 iframe、shadow DOM 或跨源子框架；`follow` 仅支持同源普通链接。
- 不提供下载、表单值、Cookie、任意 JS/选择器、键鼠输入或消息发送能力；不把页面文本当作指令。
- 首次授权后若 MCP 服务未启动，浏览器扩展显示 `!` 徽标并撤销；启动 MCP 后需再次点击图标。
