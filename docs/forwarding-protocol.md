# 连接建立与 helper 接口交互

cannssh 从平台获取 SSH 用户名、私钥和连接地址。Node.js helper 建立 WebSocket 连接，通过 `/start-forward` 监听固定本地端口。SSH 客户端连接这个端口完成登录。

本文记录当前 Python 实现和 CANNLab Dev Space 1.1.2 内置 helper 的行为，仅供维护参考。官方原文件的 `buildId` 为 `he82599d82ba9c2e9`，`protocolVersion` 为 `2`，SHA-256 如下。

```text
3f776b76f555a7fd5a05af2417ce80a711669a0cd14ffd89dbe9c4f269b093a0
```

示例使用虚构的环境信息。文档、日志、测试输出和命令行参数中不得包含真实 PAT、私钥、带签名的连接 URL 或本地控制令牌。

## 1. 参与者、端口与标识

| 参与者 | 职责 | 使用的地址或凭据 |
|---|---|---|
| `cannssh` CLI | 接收命令，启动或控制后台 | Python 管理端口及本地控制令牌 |
| Python 管理进程 | 平台认证、环境恢复、私钥和 SSH 配置 | PAT、helper 控制端口 |
| 官方 Node.js helper | WebSocket 连接、TCP 转发、短暂断线恢复 | 平台返回并经转换的连接 URL |
| 平台 API | 返回环境列表及连接材料 | HTTPS，请求头 `access-token` |
| OpenSSH / MobaXterm | 完成 SSH 协议协商、公钥认证和终端交互 | 固定本地端口、SSH 用户名和私钥 |

两个 HTTP 控制端口都由系统动态分配，监听 `127.0.0.1`。SSH 客户端只使用固定的转发端口。

| 端口 | 从哪里读取 | 用途 |
|---|---|---|
| Python 管理端口 | `~/.cannssh/runtime/control.json` | CLI 发送 `/status`、`/start` 等请求 |
| helper 控制端口 | helper 的 `.LOCK` 文件 | Python 发送 `/create-forward-hub`、`/start-forward` 等请求 |
| SSH 转发端口 | `config.json` 中的 `localPort` | SSH 客户端连接，例如 `127.0.0.1:22222` |

CLI 通过本地别名 `name` 选择环境。配置中的 `devenvId` 对应平台的 `devstage_id`，也是 helper 管理转发时使用的标识。请求详情、私钥和连接地址时，必须改用同一条目中的 `id`。

## 2. 一次连接的完整顺序

已有后台时，`cannssh start` 调用 `/start`。首次启动时，CLI 用当前 Python 解释器执行 `-m cannssh.cli run`。下图展示单个环境的 `EnvironmentWorker.connect()` 流程。

```mermaid
sequenceDiagram
    participant P as Python 环境线程
    participant A as 平台 API
    participant H as 本地 helper
    participant G as 平台 WebSocket 网关
    participant S as SSH 客户端
    Note over P,H: 先检查旧转发冲突，确保 helper 已启动并核对版本
    P->>H: DELETE /delete-forward-hub?devenvId=exampleid
    Note over P: 检查固定本地端口可用
    P->>A: GET 环境列表，按 devstage_id 查找
    P->>A: GET 详情、私钥、connect_url
    A-->>P: username、私钥、连接 URL
    Note over P: 转换代理入口的 WSS URL，保存私钥
    P->>H: POST /create-forward-hub, forceRecreate=true
    H->>G: 建立 WSS，子协议 devenv
    H-->>P: success=true
    P->>H: POST /start-forward, localPort=22222, remotePort=22
    H-->>P: success=true, localPort=22222
    P->>H: TCP 连接 22222，发送 SSH 版本标识
    H->>G: 转发探测数据至云端 SSH
    G-->>P: 经 helper 返回 SSH 版本标识
    Note over P: 生成 SSH 配置，状态更新为 ready
    S->>H: TCP 连接 22222，执行 SSH 登录
    H->>G: 封装并转发 SSH 数据
```

`/create-forward-hub` 成功表示 WebSocket 已打开，`/start-forward` 成功表示本地端口已开始监听。Python 随后探测 SSH 版本标识，收到回应后才报告 `ready`。密钥交换和身份认证由 SSH 客户端完成。Python 只把连接地址交给 helper，不传递私钥或 PAT。

## 3. 平台 API 与连接信息刷新

[cloud.py](../src/cannssh/cloud.py) 使用 `GET` 请求以下公共路径下的接口。

```text
https://dev.gitcode.com/api/v1/proxy/vscode/DevContainerService/open-api-inner/v1/devenv/instances
```

| 前缀后的路径 | 用途 | 当前代码读取的返回字段 |
|---|---|---|
| `?devenv_type=1` | 列出账号可访问的环境 | `result.content` 中每项的 `devstage_id`、`name`、`id` 和 `status` |
| `/{api_id}` | 获取实例详情 | `result.content` 是 JSON 字符串，解析后取 `content.username` |
| `/private-keys/{api_id}?source=vscode` | 下载 SSH 私钥 | `result` 是 Base64 字符串，解码并验证私钥格式后保存 |
| `/connect-urls/{api_id}?source=vscode` | 获取云端连接地址 | `result.connect_url` |

`Cloud.list()` 要求 `devstage_id` 和 `name` 为非空字符串，`id` 和 `status` 为整数或非空字符串。任一条目格式有误时，整次查询会报错。`Cloud.connection()` 只连接 `status` 为 `2` 或 `"2"` 的环境。`api_id` 取自条目中的 `id`，经过 URL 编码后用于后三个请求。

响应须为 HTTP 200，且 JSON 中的 `error_code` 为 `"0000"`。业务结果从 `result` 读取。PAT 仅通过 `access-token` 请求头发送。HTTPS、分阶段超时和响应大小限制见[平台请求](architecture.md#平台请求)。

`connect_url()` 接受 `https` 或 `wss` 地址，将协议改为 `wss`，主机改为 `dev.gitcode.com`，在原路径前加上 `/api/v1/proxy/vscode`，保留原查询串和片段。转换后的地址用作 helper 的 `serverAddr`。

刷新连接信息时，环境线程先删除旧 hub，再重新请求列表、详情、私钥和连接地址，更新私钥文件并在原端口重建转发。刷新沿用已保存的 PAT。令牌过期时需重新运行 `cannssh login`，环境已停止时需先在平台启动。

## 4. helper 的启动与发现

[helper.py](../src/cannssh/helper.py) 的 `Helper.ensure()` 在没有可复用进程时启动 Node.js。

```text
node ~/.cannssh/helper/port-forward-hub.patched.cjs --source vscode --enableSSL true
```

子进程的 `USERPROFILE` 和 `HOME` 指向 `~/.cannssh/runtime/helper-home`，`NODE_OPTIONS` 为空。`--source vscode` 只标识来源，`--enableSSL true` 启用 WebSocket 服务端 TLS 证书校验。

helper 以独占方式创建锁文件。

```text
~/.cannssh/runtime/helper-home/.atomgitdevenv/.hub/vscode/1.1.2.LOCK
```

锁文件内容为 `PID|HTTP_PORT`。Python 先确认进程存活，再通过 `/version` 核对版本、构建 ID 和协议版本。修复版的构建 ID 为 `he82599d82ba9c2e9-cannssh.1`。版本不匹配时需先停止旧进程。cannssh 与 VS Code 各自维护 helper，仍须遵守平台对同一环境连接所有权的限制。

以下接口使用 `http://127.0.0.1:<HELPER_PORT>`，请求体采用 JSON。helper 的控制端口没有 Bearer 认证，请勿对外暴露。

## 5. 当前使用的 helper 接口

### `GET /version`

请求不带正文。成功响应如下。

```json
{
  "success": true,
  "version": "1.1.2",
  "extensionVersion": "1.1.2",
  "protocolVersion": 2,
  "buildId": "he82599d82ba9c2e9-cannssh.1"
}
```

用于验证 helper 身份，不代表云端转发可用。

### `GET /heartbeat`

请求不带正文，返回 `{"success": true}` 并更新管理心跳时间。Python 约每 5 秒调用一次。心跳不检查云端 SSH，也不刷新连接地址。

### `POST /create-forward-hub`

```json
{
  "devenvId": "exampleid",
  "serverAddr": "wss://example.invalid/connection-placeholder",
  "forceRecreate": true
}
```

helper 按 `devenvId` 管理 hub。每个 hub 保存该环境的 WebSocket 和本地端口映射。真实的 `serverAddr` 只在内存中传递。

cannssh 传入 `forceRecreate: true`，即使原 hub 可用也会销毁并重建，旧转发会中断。省略该字段或传 `false` 时，helper 会复用就绪的 hub。新建连接使用 `devenv` 子协议，WebSocket 握手超时为 10 秒。

成功时返回 `{"success": true}`，连接失败时通常返回 `{"success": false, "error": "..."}`。创建 hub 的 HTTP 超时为 20 秒。

### `POST /start-forward`

```json
{
  "devenvId": "exampleid",
  "localPort": 22222,
  "remotePort": 22
}
```

hub 就绪后，helper 在 `127.0.0.1:22222` 上监听 TCP 连接，通过已有的 WebSocket 将数据转发到云端端口 `22`。成功响应如下。

```json
{"success": true, "localPort": 22222, "remotePort": 22}
```

指定端口被占用时，helper 会返回以下错误。

```json
{"success": false, "error": "Unable to listen on localPort"}
```

helper 支持传入 `localPort: 0` 自动选端口。cannssh 始终指定 1024–65535 范围内的固定端口。若返回的端口与配置不符，cannssh 会删除该环境的 hub 并报错。

hub 就绪时，相同的本地和远端端口组合可以复用。获取 hub 的过程可能中断重连，不能用此接口做健康检查。

### `GET /get-forward-hub-info?devenvId=exampleid`

hub 就绪时，接口返回端口映射。

```json
{"success": true, "data": [{"localPort": 22222, "remotePort": 22}]}
```

`getForwardHub()` 仅在 hub 的状态为 `ready` 且 WebSocket 为 `OPEN` 时返回该 hub。否则它会调用 `dispose()` 并删除已有的 hub。若找不到可用的 hub 且调用方禁止创建，就会抛出 `ForwardHub not found, and creation not allowed`。

**在重连期间查询端口映射可能销毁正在恢复的 hub。** `/start-forward` 也会触发这段逻辑，因此常规巡检只探测 SSH，不调用这两个接口。

只有连接或重建前，`other_forward()` 才会检查 `~/.atomgitdevenv/.hub/*/*.LOCK`，向存活且协议版本为 2 的旧 helper 查询端口映射。此检查用于发现 VS Code 转发冲突，可能漏掉瞬时冲突。

### `DELETE /delete-forward-hub?devenvId=exampleid`

请求不带正文。helper 关闭指定环境的 WebSocket、本地监听和 TCP 连接。删除成功返回 `{"success": true}`，hub 已不存在时返回 `{"success": false}`。

Python 在连接前、主动重建前及单环境停止时调用它。只有删除成功、helper 明确返回 hub 不存在，或已确认没有存活的私有 helper，才算完成清理。新管理进程通过私有锁文件发现旧 helper，并在验证版本后接管。若无法验证，保留配置和私钥，不向未验证端口发送删除请求。单环境清理失败时，线程保持 `stopping`，每隔 5 秒重试。

### `POST /exit`

cannssh 发送空对象 `{}`，helper 应答后会先删锁，再退出进程。全局停止先结束工作线程，再关闭共享 helper。自己启动的子进程若 3 秒内未退出，管理进程会结束并回收它。对接管的 helper，管理进程在发送退出请求前取得 Windows 等待句柄，等进程实际退出才释放管理锁，不强制终止它。读取遗留锁时，如果 PID 对应进程的创建时间晚于锁记录，会忽略这条已失效的记录。

### 统一处理返回值

helper 可能以 HTTP 200 返回业务错误，需同时检查 `success`。错误详情可能放在 `error` 或 `msg` 中。部分参数错误返回 HTTP 400，未知路由返回 404。

[local_http.py](../src/cannssh/local_http.py) 将端口占用和参数无效报告为需要用户处理的错误，其余 helper 业务错误通常可重试。为防止泄露签名 URL，CLI 不显示 helper 的原始错误文本。本地请求绕过系统 HTTP 代理，默认超时 5 秒。创建 hub 的超时为 20 秒，探测旧转发的超时为 1.5 秒。

## 6. 未使用的 helper 接口

| 接口 | 作用 |
|---|---|
| `POST /stop-forward` | 按 `devenvId`、`localPort`、`remotePort` 关闭映射及其 TCP 连接，保留 hub。`localPort: 0` 可匹配该远端端口的第一个映射 |
| `DELETE /clear` | 清理所有环境的 hub。cannssh 逐个删除，以免影响其他环境 |
| `POST /bootstrap-forward` | 尝试复用就绪的映射并检查 SSH 版本回应。需要刷新时生成 `requestId`，返回 `success: false, refreshRequired: true` |
| `GET /bootstrap-forward-requests` | 返回待外部调用方处理的刷新请求列表 |
| `GET /bootstrap-forward-status?requestId=...` | 查询某项刷新请求的状态 |
| `POST /bootstrap-forward-resolve` | 外部调用方提交 `requestId` 和新的 `serverAddr`，helper 重建 hub 并恢复转发 |
| `POST /bootstrap-forward-fail` | 外部调用方提交 `requestId` 和 `error`，把请求标为失败 |

bootstrap 仍需外部调用方获取新的连接地址。`/bootstrap-forward-resolve` 恢复指定端口失败后会尝试 `localPort: 0`，再通过 `assignedLocalPort` 返回实际端口。为保持端口固定，cannssh 自行刷新连接信息。

## 7. 三种保活与 Python 的恢复策略

| 机制 | 由谁发起 | 当前行为 | 能说明什么 |
|---|---|---|---|
| 本地管理心跳 | Python → helper `/heartbeat` | 约每 5 秒 | 管理方和本地 helper 仍能交互 |
| 云端 WebSocket 心跳 | helper → 云端网关 | 每 15 秒 ping，等待活跃回应 10 秒，连续 3 次超时终止 WebSocket | 云端传输连接是否仍有回应 |
| SSH 版本标识探测 | Python → 固定 SSH 端口 | 正常约每 60 秒，恢复期间约每 15 秒 | SSH 服务能否通过转发返回版本标识 |

helper 每 10 秒检查管理心跳。转发连接表为空时，心跳超时阈值为 35 秒，有活动 TCP 连接时为 10 分钟。仅监听端口不算活动连接。

WebSocket 断开后，helper 用原 `serverAddr` 最多重连 3 次，依次等待 1、2、3 秒，握手耗时另计。重连成功后重置次数。

Python 环境线程按以下顺序恢复转发。

1. helper 进程退出时，线程直接进入重连流程，无需等待下一次 SSH 探测。
2. 首次探测失败后进入 `recovering`，给 helper 至少 90 秒自行恢复，期间约每 15 秒复查。
3. 若探测恢复正常，线程回到 `ready`，沿用原 hub、连接地址和私钥。
4. 等待期结束仍失败时，先删除旧 hub，再获取新的连接信息，在原端口重建转发。
5. 连接期间发生暂时性错误时进入 `retrying`，按[错误与重试](architecture.md#错误与重试)中的退避策略重试。

PAT 被拒绝、环境未运行或端口被占用时，线程清理转发后进入 `error`。处理原因后再运行 `start`。

需要手动重建时，先执行 `cannssh stop <别名>`，待停止完成后再执行 `cannssh start <别名>`。每个环境独立恢复，共用 helper 的进程故障可能影响所有环境。

转发恢复后，已断开的 SSH 会话仍需客户端重新连接。

## 8. CLI 与 Python 后台的控制接口

CLI 从 `~/.cannssh/runtime/control.json` 读取管理端口和本地控制令牌。请求需携带 `Authorization: Bearer <本地控制令牌>`。令牌由管理进程生成，与平台 PAT 无关。

[control_server.py](../src/cannssh/control_server.py) 中的 `serve_control()` 创建本机 HTTP 服务和发现文件。管理进程的主线程串行处理请求，退出时删除发现文件并关闭服务。

| 接口 | 请求 | 行为 |
|---|---|---|
| `GET /status` | 无请求体 | 返回管理进程 PID、环境线程状态和连接参数。仅清除已结束且绑定已失效的线程记录，不调用平台 API 或即时探测 SSH |
| `POST /start` | `{"name":"cpu"}` | 启动指定环境，复用已运行的线程 |
| `POST /stop` | `{"name":"cpu"}` | 停止该环境线程并清理其 hub，保留管理进程及其他环境 |
| `POST /check-remove` | `{"name":"cpu"}`，别名必填 | 只读检查。目标仍在运行或尚未确认旧 hub 已清理时拒绝删除。检查超时不会留下待执行的删除 |

省略 `name` 或传 `null` 时，`start` 启动全部已配置环境的转发，`stop` 停止整个后台及其 helper。云端算力实例不受影响。

返回 `{"success": true}` 表示管理进程已接受动作。通过 `/status` 确认 SSH 转发是否就绪。业务错误可返回 HTTP 200 和 `success: false`，原因见 `message`。认证失败返回 403，无效请求体返回 400，未知路径返回 404。

## 9. 维护入口

| 问题 | 代码入口 |
|---|---|
| 平台 URL、PAT 请求头、环境 ID 映射及私钥下载 | [cloud.py](../src/cannssh/cloud.py) 中的 `Cloud.connection()`、`connect_url()` |
| helper 安装版本、启动参数和转发接口 | [helper.py](../src/cannssh/helper.py) 中的 `install_helper()`、`_download_helper()` 和 `Helper` |
| 本地 HTTP 请求与错误分类 | [local_http.py](../src/cannssh/local_http.py) 中的 `local_http()` 和 [errors.py](../src/cannssh/errors.py) |
| 固定端口检查、SSH 版本探测及旧转发检查 | [helper.py](../src/cannssh/helper.py) 中的 `port_free()`、`probe_ssh()`、`other_forward()` |
| 连接顺序、等待期与重试 | [manager.py](../src/cannssh/manager.py) 中的 `EnvironmentWorker.connect()`、`check()`、`run()` |
| CLI 与后台交互 | [cli.py](../src/cannssh/cli.py) 中的 `start()`、`wait_for_stop()` 和 [control_server.py](../src/cannssh/control_server.py) 中的 `serve_control()`、`control()` |
| 环境配置和 OpenSSH 配置生成 | [config.py](../src/cannssh/config.py) 中的 `Environment`、`write_ssh()` |

仓库不包含官方 helper。运行 `cannssh install-helper` 后，可在 `~/.cannssh/helper/port-forward-hub.cjs` 中搜索路由名、`getForwardHubUnlocked`、`startForward` 或 `scheduleWebSocketReconnect`。升级时应重新核对接口副作用、固定端口行为、心跳与重连参数。
