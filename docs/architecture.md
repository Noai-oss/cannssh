# 架构与维护约定

cannssh 在 Windows 上用一个 Python 后台进程管理多个开发环境。每个环境由独立线程负责连接和恢复，所有线程共用一个 Node.js helper 转发 SSH 数据。

## 后台对象与控制流程

`Manager` 为每个启动的环境创建一个 `EnvironmentWorker`，通过 `Helper` 控制 Node.js 进程。

![cannssh 类关系图：CLI 经 Handler 调用 Manager，多个环境线程共用 Helper](assets/architecture.png)

[查看 SVG 矢量图](assets/architecture.svg)

首次启动时，CLI 用 `sys.executable` 启动后台进程，并通过 `CREATE_NO_WINDOW` 隐藏控制台窗口。后续命令通过本机 HTTP 控制后台。例如，`cannssh status` 发送 `GET /status`，`Handler` 调用 `Manager.status()` 并返回 JSON。

`serve_control()` 内的 `Handler` 继承 `BaseHTTPRequestHandler`，通过 `status` 和 `action` 回调访问管理器。SSH 客户端直接连接 helper 监听的固定端口。

## 模块边界

| 模块 | 负责 | 边界 |
|---|---|---|
| `cli.py` | 参数、交互、输出、CLI 退出码和后台启动 | 不实现平台 API 或恢复策略 |
| `manager.py` | 环境线程生命周期、恢复策略、后台资源管理 | 不解析 HTTP，不解释官方 helper 协议细节 |
| `control_server.py` | 本机控制 HTTP 的认证、路由、发现文件及 CLI 请求 | 通过回调调用管理器，不依赖 `Manager` 类，不执行连接策略 |
| `cloud.py` | 平台 API、响应校验、连接材料转换 | 返回用户名、私钥和 URL，不保存文件、不管理进程 |
| `helper.py` | 固定版本安装、helper 生命周期、转发接口、SSH 探测与冲突检查 | 不获取 PAT，不调用平台 API |
| `local_runtime.py` | Windows DPAPI、目录 ACL、进程存活查询 | 不依赖平台客户端或 helper |
| `config.py` | 环境数据模型、配置校验、路径和原子写入、SSH 配置生成 | 只依赖标准库及公共异常 |
| `local_http.py` | 回环 HTTP JSON 请求、两类本地接口错误的安全转换 | 不决定是否重连、不访问平台 |
| `errors.py` | 可展示的操作错误及可重试错误 | 不依赖其他项目模块 |

Python 源码位于 `src/cannssh/`，包内使用相对导入。配置解析只依赖标准库和项目内的异常类。Windows API 通过 pywin32 调用，平台请求使用 HTTPX。运行时唯一的 JavaScript 组件是由 Node.js 执行的官方 helper 修复版。

## 平台请求

平台请求复用同步 `httpx.Client`，支持 SOCKS 代理。客户端只允许 HTTPS，不跟随重定向。PAT 只放入 `access-token` 请求头，报错时不输出请求头或响应正文。客户端按流读取响应，解压后最多接受 4 MiB。

连接超时 8 秒，读取、写入及连接池等待各 20 秒。这些是阶段超时，持续收到数据的请求可能超过 20 秒。

## 数据与资源归属

- 环境绑定以 `config.json` 为准，加载后生成不可变的 `Environment` 对象。转发状态由管理进程实时提供，不另存状态文件。
- `Manager` 管理环境线程和共享 helper。`serve_control()` 创建本机 HTTP 服务，生成随机控制令牌，并在退出时清理 `control.json`。
- 配置命令按顺序使用。在线删除时，CLI 先请求后台只读确认转发已停止。离线删除时，CLI 持有 `manager.lock` 并检查私有 helper。检查失败不会触发清理。
- 删除时先清理生成的 SSH 配置和私钥，最后原子更新 `config.json`。中途失败时保留绑定，重试会跳过已删除的文件。`known_hosts` 按环境 ID 记录主机身份，不随别名删除。
- 在线删除成功后，CLI 查询一次状态。管理器在返回状态前对照当前绑定，丢弃不再匹配的已结束线程，保留所有仍在运行的线程。配置读失败时仍可查看和停止已有转发。
- 每个环境线程只清理自己的 hub。全局停止时，管理进程唤醒等待中的线程，等所有线程退出后关闭共享 helper。只有管理进程自己创建的 helper 才能在正常退出超时后被强制结束。

## 环境生命周期

![环境线程状态转移图：连接、自动恢复、停止和错误退出](assets/worker-states.png)

[查看 SVG 矢量图](assets/worker-states.svg)

线程用 `phase` 记录当前阶段。处于 `ready` 或 `recovering` 时，下一轮调用 `check()` 巡检。初次连接及退避结束后调用 `connect()`。

| 状态 | 含义 | 后续行为 |
|---|---|---|
| `starting` / `connecting` | 线程刚创建或正在建立连接 | 成功后进入 `ready`，失败按错误类型处理 |
| `ready` | 最近一次 SSH 版本探测通过 | 定期巡检 |
| `recovering` | SSH 探测失败，等待 helper 恢复 | 探测成功后回到 `ready`，持续失败则重连 |
| `retrying` | 暂时性失败，正在等待重试 | 按退避时间重新连接 |
| `stopping` | 已请求停止，或线程正在结束并清理转发 | 未确认清理时重试，确认后进入 `stopped` 或 `error` |
| `stopped` | 用户请求停止，清理完成 | 使用 `start` 创建新线程 |
| `error` | 需要用户处理的错误或程序错误，清理完成 | 处理原因后使用 `start` 创建新线程 |

线程每次更新状态都会替换整份快照。`stop_event` 记录停止请求，`is_alive()` 表示线程是否仍在运行。只要线程仍存活且已收到停止请求，`reported_state()` 就会显示 `stopping`。出错后的清理也会进入 `stopping`，即使用户没有执行 `stop`。

### 启动与停止

- `start <别名>` 复用运行中的线程。线程仍在清理时拒绝启动，退出后才允许创建新线程。
- `stop <别名>` 只停止指定环境。若接管的 helper 可能遗留该环境的 hub，管理器可启动一个只负责清理的线程。
- `stop` 省略别名时停止全部环境并退出后台。

`start` 收到后台确认后继续查询状态。所选环境中有 `error` 时，CLI 在初始状态确定后返回非零退出码。`retrying` 表示后台仍在重试，可用 `status` 跟踪进度。

## 线程停止与 CLI 等待

环境线程通过 `stop_event.wait(delay)` 等待下一轮巡检或重试。`request_stop()` 设置停止事件后，正在等待的线程会立即醒来。若线程尚未开始等待，下一次 `wait()` 会直接返回。

平台客户端会在发起请求前和读取响应块时检查停止事件。已阻塞的 HTTP 调用和 SSH 探测仍需等待返回或超时。管理进程通过 `CONTROL_POLL_INTERVAL` 设置等待本机控制请求的间隔，默认 0.5 秒。

`cli.py` 中的等待时间均以秒为单位。

| 常量 | 值 | 含义 |
|---|---:|---|
| `BACKGROUND_START_CHECK_DELAY` | 0.3 | 启动子进程后首次检查是否提前退出的延迟 |
| `START_WAIT_TIMEOUT` | 40 | 提交启动请求后，观察所选环境初始结果的时间预算 |
| `START_POLL_INTERVAL` | 0.4 | 启动状态查询之间的最大等待间隔 |
| `STOP_WAIT_TIMEOUT` | 50 | 提交停止请求后，等待环境或整个后台结束的时间预算 |
| `STOP_POLL_INTERVAL` | 0.25 | 停止状态查询之间的最大等待间隔 |

CLI 在提交操作后用单调时钟计算截止时间。状态查询耗时计入等待预算，配置检查、创建后台和提交操作的时间另计。到期后不再发起查询，已发出的请求仍可能等到自身超时。控制请求的超时为 3 秒。

- `start` 到期时显示最近一次查询结果。最后一次查询没有取得状态时，CLI 返回错误。
- `stop <别名>` 等待目标环境进入 `stopped` 或 `error`。若状态不可用或后台 PID 已变，须确认原管理进程和私有 helper 均已退出。`stop` 省略别名时直接检查这两个进程。
- `stop` 到期仍无法确认完成时返回非零退出码。CLI 等待超时不会取消后台操作。

## 错误与重试

环境线程按异常类型决定是否重试。`ConnectError` 的消息可直接显示给用户，子类 `RetryableError` 表示可自动重试的暂时性失败。

| 错误 | 处理 |
|---|---|
| 平台网络异常或 HTTP 408、429、500、502、503、504 | 自动重试 |
| helper 无响应、退出、暂时无法建立 WebSocket，或 SSH 持续无回应 | 自动重试 |
| 发现 VS Code 旧转发占用该环境 | 等待旧转发释放后重试 |
| PAT 格式错误或 HTTP 401、403 | 清理后进入 `error`，重新 `login` 后再 `start` |
| 环境不存在或未运行 | 清理后进入 `error`，检查配置或在平台启动后再 `start` |
| 固定端口占用 | 清理后进入 `error`，释放端口或修改配置后再 `start` |
| 配置或平台响应格式无效、接管的 helper 版本不匹配 | 按提示处理后重试 |
| 本地文件权限或其他未分类的 OS 错误 | 清理并进入 `error`，显示不含路径/凭据的提示 |
| 意外程序异常 | 清理并进入 `error`，仅显示异常类型 |

暂时性失败按 2、4、8、16、32、60 秒退避，随后上限为 60 秒。成功连接或巡检会重置失败次数。停止请求可以提前结束退避等待。

SSH 探测的 90 秒恢复宽限期、固定端口及官方 helper 的具体交互，见 [连接建立与 helper 接口交互](forwarding-protocol.md)。

## helper 数据转发修复

`install-helper` 优先复用通过校验的本地缓存。缓存无效时，`_download_helper()` 从 Visual Studio Marketplace 下载 CANNLab Dev Space 1.1.2 的 VSIX，核对发布者、扩展名和版本，再提取并校验 helper。下载或校验失败会保留已有文件。

Node.js 的 `socket.write()` 返回 `false` 时，当前数据已被接收，后续写入应等待 `drain`。官方 helper 1.1.2 会把这段数据再次入队，或在发送队列时保留已写入的队首，导致 SSH 字节流重复。

`patched_helper()` 在首次写入受阻时只暂停后续数据，处理队列时先出队再写入。安装时保留官方原文件，另生成修复版，两个文件分别校验固定的 SHA-256。

[helper 回归测试](../tests/test_helper_backpressure.py)从实际 helper 文件提取转发方法，用 Node.js Writable 和并行 TCP 连接检查字节一致性及慢连接隔离。同一场景下，官方原版应复现重复写入，修复版应通过。测试未覆盖终端空闲黑屏问题。

## 验证重点

测试使用隔离目录，不连接真实云端。修改行为时，优先为能复现问题的命令序列或失败场景补充测试。

- [平台与本地连接](../tests/test_connector.py)覆盖响应校验、Windows 凭据和权限、固定端口与 helper 安装。
- [配置管理](../tests/test_cli_config.py)覆盖离线删除、文件占用后重试、重用别名与端口。
- [环境生命周期](../tests/test_lifecycle.py)覆盖重复启动、清理期间拒绝重启、退避与恢复，以及不同阶段的停止请求。
- [控制接口](../tests/test_control_server.py)覆盖认证、路由、错误响应和删除检查。
- [CLI 等待](../tests/test_cli_waits.py)覆盖查询耗时、超时和提前结束等待。
