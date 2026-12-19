# cannssh

[CANNLab](https://gitcode.com/org/cann/cannlab) 是 CANN 社区提供的云端开发平台，支持创建 CPU 和 NPU 开发环境。

cannssh 是 Windows 上的非官方 SSH 连接工具。你可以用固定的本地别名和端口连接 CANNLab 开发环境，无需启动 VS Code。

## 安装与首次连接

安装 uv、Python 3.10+、Node.js 和 Windows OpenSSH 客户端。启动 CANNLab 目标环境，准备好 GitCode 个人访问令牌。

在 PowerShell 中从 PyPI 安装 cannssh 并配置首次连接。

```powershell
uv tool install cannssh
cannssh install-helper
cannssh login
cannssh add
```

找不到 `cannssh` 时，运行 `uv tool update-shell` 并重新打开终端。

`cannssh install-helper` 首次运行时会下载固定版本的 CANNLab 官方扩展包，提取并校验 helper，生成本地转发所需的修复版。后续运行时会优先复用通过校验的缓存。

`login` 提示输入 PAT 时，粘贴个人访问令牌。输入不会回显。所有环境共用一个账号，更换令牌后重新登录即可。

`add` 会列出尚未绑定的环境。选择环境后，输入本地别名和固定端口，或按回车接受默认值。别名应避开已有的 SSH 主机名。

以下示例使用别名 `cpu`，两种连接方式任选其一。

### 使用 VS Code 或 MobaXterm

```powershell
cannssh start cpu
cannssh status
```

等 `cpu` 的状态变为 `ready` 后，按[客户端配置说明](#系统-ssh-与其他客户端)连接。

### 在终端直接登录

`cannssh ssh` 会自动启动转发，无需先运行 `start`。

```powershell
cannssh ssh cpu
```

退出 SSH 后，转发会继续运行。断线后后台会尝试恢复转发，已断开的 SSH 会话需要重新登录。

## 日常使用

| 命令 | 用途 |
|---|---|
| `cannssh list` | 查看平台环境及运行状态 |
| `cannssh show` | 离线查看本地绑定、环境 ID 和端口 |
| `cannssh start cpu` | 只启动转发，供其他客户端使用 |
| `cannssh status` | 查看后台状态和连接参数 |
| `cannssh stop cpu` | 只停止该环境的转发 |
| `cannssh --help` | 查看命令帮助 |

省略别名时，`cannssh start` 启动所有已配置环境的转发，`cannssh stop` 停止全部转发并退出后台。**停止转发不会关闭云端环境。** 如需释放算力，请在 CANNLab 中停止环境。

## 删除与重新配置

即使云端环境已删除，也可以用 `cannssh show` 查找旧别名，离线移除本地绑定。平台列表暂时缺少某个环境时，cannssh 会保留它的配置。

如果 `cpu` 仍在转发，先运行 `cannssh stop cpu`，等待停止后再删除绑定。

```powershell
cannssh remove cpu
```

`remove` 只删除该绑定、生成的 SSH 配置和对应私钥。若文件被占用，释放后重试同一条命令。请逐条执行配置命令。

云端重建后，可以复用原别名和端口。运行 `add` 时，核对列表中的环境 ID，选择新环境。

```powershell
cannssh add --name cpu --port 22222
cannssh start cpu
```

已知新环境 ID 时，可用 `--id` 指定。私钥路径和主机指纹记录按环境 ID 区分。即使复用原端口，也请核对新环境的主机指纹。

## 系统 SSH 与其他客户端

要让系统 SSH 或编辑器识别别名，在 `~/.ssh/config` 的第一个 `Host` 或 `Match` 前添加下面一行，只需设置一次。

```sshconfig
Include "~/.cannssh/runtime/ssh-*.conf"
```

转发进入 `ready` 后，执行 `ssh cpu` 或在编辑器里选择 `cpu`。首次连接和重连时，cannssh 会自动更新 SSH 配置。

在 MobaXterm 中，主机填 `127.0.0.1`，端口、用户名和私钥路径从 `cannssh status` 获取。

- SSH 协议版本选 **SSH2**。
- 文件浏览器的传输模式选 **SCP (enhanced speed)**。

## 常见问题

| 现象 | 处理 |
|---|---|
| 环境未运行或凭据失效 | 在平台启动环境或重新 `cannssh login`，再启动转发 |
| 端口被占用 | 释放端口，或停止转发后重新绑定其他端口 |
| 旧转发冲突或 `4401` | 在 VS Code 插件中断开同一环境的连接，等旧 helper 退出 |
| `recovering` / `retrying` | 后台正在恢复，稍后查看 `status`，必要时检查代理、VPN 或 TUN |
| `error` | 按提示处理后重新运行 `cannssh start cpu` |
| `stopping` 或删除检查超时 | 稍后用 `cannssh status` 查看进度。若仍无法确认旧转发已清理，运行 `cannssh stop cpu` 后重试删除 |
| 后台启动失败 | 查看 `~/.cannssh/runtime/startup.log`，运行日志在同目录的 `events.log` |

用户数据位于 `%USERPROFILE%\.cannssh`。`config.json` 保存本地绑定，`pat.dpapi` 保存当前 Windows 用户加密的凭据。手动编辑配置前先停止后台。

## 更新

更新前先结束 SSH 会话。`cannssh stop` 会停止所有本地转发。

```powershell
cannssh stop
uv tool upgrade cannssh
cannssh install-helper
cannssh start
```

## 开发

在源码根目录执行以下命令。

```powershell
uv sync
uv tool install pre-commit
pre-commit install

pre-commit run --all-files
uv run --locked python -m unittest discover -s tests -v
```

用 `uv run cannssh --help` 查看命令帮助。修改源码后，重启正在运行的后台进程。

pre-commit 会自动检查并格式化 Python 文件。提交前请检查并重新暂存自动修复的改动。

测试在隔离目录中运行，不连接 CANNLab。缺少 Node.js 或官方 helper 原文件时，会跳过依赖它们的回归测试。

要运行这些测试，请安装 Node.js，并在测试前运行 `uv run cannssh install-helper`。如果已有指定版本的原文件，也可以将环境变量 `CANNSSH_TEST_HELPER` 指向该文件。测试会校验文件的 SHA-256。

更多细节见[架构与维护约定](https://github.com/Noai-oss/cannssh/blob/main/docs/architecture.md)和[连接建立与 helper 接口交互](https://github.com/Noai-oss/cannssh/blob/main/docs/forwarding-protocol.md)。
