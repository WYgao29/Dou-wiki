# 本机 MCP 升级流程

适用于 macOS 上运行 Web、Worker 和 MCP 的独立 Python 环境。启用后，客户端保持同一条标准输入输出连接。安装包发生变化时，管理程序在本机启动新的抖库进程，核对版本和接口，验证通过后才切换。直连客户端升级后需自行重连。服务说明中的“退出旧 STDIO 进程并重建连接”在托管模式下由管理程序完成，客户端保留 `serve` 连接。

## 首次配置

1. 核对现有客户端使用的解释器、仓库外工作目录、配置文件和浏览器目录。备份该客户端配置。沿用已有的独立运行环境和已经验证过的 wheel。此模式要求安装包带有干净的 Git 构建清单，使用本机 Web、Worker 和第 17 版状态库。
2. 从仓库根目录将 [local_mcp.py](../scripts/local_mcp.py) 复制到仓库和安装包以外的固定路径。以下示例假定解释器在 `$runtime/.venv/bin/python`，实际路径以本机启动项为准。

```sh
runtime="$HOME/Library/Application Support/douyin-wiki/runtime"
python_bin="$runtime/.venv/bin/python"
manager="$runtime/mcp/local_mcp.py"
mkdir -p "$runtime/mcp"
install -m 600 scripts/local_mcp.py "$manager"
```

3. 仅调整此 MCP 服务的参数和启动超时。保留原有 `command`、`cwd`、`DOUYIN_WIKI_CONFIG`、`DOUYIN_WIKI_BROWSER_PROFILE` 和 `PYTHONDONTWRITEBYTECODE=1`。客户端配置使用真实绝对路径。参数示例如下。

```toml
args = ["-IB", "/absolute/path/runtime/mcp/local_mcp.py", "serve"]
startup_timeout_sec = 45
```

4. 重载该 MCP 服务一次，从客户端调用 `doctor`。确认客户端启动管理程序，管理程序使用相同解释器启动 `-IB -m douyin_wiki.mcp_server`。客户端可能首次调用时才启动服务。安装后的管理程序独立于 wheel，常规升级不覆盖它。

## 常规更新

先读取当前会话的 `doctor`、Web 的 `/api/system/health` 和目标 wheel 的 `douyin_wiki/_build.json`。检查当前作业、依赖、备份和回退包。用同一个独立解释器执行下列命令。变量 `wheel` 指向已验收的 wheel，`revision` 是打包时的完整 Git 提交号。只有从该提交安装时才用 `git rev-parse HEAD` 取值。

```sh
"$python_bin" -IB "$manager" upgrade --wheel "$wheel" --commit "$revision" -- \
  "$deployment_command" "$wheel"
```

`--` 后面是本次实际的部署命令及其参数。它应完成正常的停服、安装、重新启动 Web 与 Worker 和失败回退。不要传入旧的按固定进程号结束 MCP 的部署脚本。管理程序本身不安装依赖、不迁移数据库、不操作真实账号，也不重启客户端。

- 升级程序先核对目标 wheel 和提交。存在在途请求时，它会在执行部署命令前退出。等当前请求结束再执行。升级期间拒绝新业务请求，调用方可在升级完成后再发起。
- 部署命令成功退出后，程序对照安装清单并通知所有已连接的管理进程。每条连接都重新读取协议、工具定义和服务说明。服务通过 `doctor` 返回的提交、完整包摘要、构建编号和文件改动标记必须与安装清单、Web、最近有效的 Worker 心跳一致。
- 程序只读选取一个已完成且独立采集的任务编号，用 `get_job` 协议 2 和 `get_entry` 检查资料归属。验收结果中的 `sample` 为 `verified` 表示已核对。没有合适的任务时为 `empty`，不创建测试任务。每条连接都返回新进程编号和工具数量后，命令才报告成功。
- 在当前对话再调用一次 `doctor` 对照目标构建。客户端已经连上的情况下，兼容升级不需要手动重启。如果没有活动连接，先从目标客户端调用 `doctor`。独立的临时探针不能替代当前会话的验证。

日常运行还会每秒及在处理新请求前查看安装清单是否已替换。即使通过其他方式更换 wheel，也会尝试自动重连。只有上面的 `upgrade` 命令能在安装前阻止并发写入。安装已经完成、需要重新验收或模拟替换服务进程时，可直接运行下列命令。它会让原连接重新检查当前安装，保持客户端连接。

```sh
"$python_bin" -IB "$manager" verify --commit "$revision"
```

## 中断和回退

- 新进程验证失败时阻止切换，不向旧版发送新业务调用。Web 或 Worker 还未就绪时程序会自动重试。子进程意外退出后会重新启动，中断的请求不自动重放。先查询任务状态再决定是否重新提交。
- 部署命令中断或目标提交不一致时，管理程序保留升级未完成标记。确认安装状态，完成原部署或恢复已验证的旧包并重启 Web 和 Worker，然后对实际恢复的提交执行 `verify`。这一步也会核对所有原连接。不要手工清除标记。
- 工具、协议、服务说明、解释器、配置目标或管理程序本身发生变化时，先检查兼容性，再重载客户端中的该服务。更换知识库仍按[切换目标步骤](agents/self-setup.md#6-记录结果和切换目标)办理。要退出此模式，只需恢复原 MCP 参数和启动超时，再重载该项。
- 连接状态位于解释器所属环境下的 `var/douyin-wiki-mcp/`。只记录进程、构建、验证状态与时间，不记录调用内容。CLI 用文件锁识别活动进程，过期记录不能作为成功依据。
