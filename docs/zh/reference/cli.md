# 命令和参数

[English](../../en/reference/cli.md) · 中文

用命令行安装时才有这些命令，Windows 程序用不到它们。每个命令加 `--help` 可以看全部参数。

| 命令 | 作用 |
| --- | --- |
| `bswat demo` | 用内置的模拟 Agent 在临时目录里从头到尾做一个任务，不用登录。`--keep` 保留目录，`--no-browser` 不打开网页，`--exit-when-done` 做完就停 |
| `bswat serve` | 在当前终端启动服务端 |
| `bswat service install` | 在后台运行，参数和 `bswat serve` 相同；另有 `status`、`start`、`stop`、`restart`、`uninstall`，见[后台运行](../guides/upgrade-and-backup.md#后台运行) |
| `bswat login` | 给出登录浏览器用的链接和口令；自动找到用 `bswat service install` 装的服务，手动启动的服务端要加上它用的 `--data-dir` 和 `--port` |
| `bswat diagnostics --data-dir <目录>` | 在当前目录生成[诊断文件](../guides/troubleshooting.md#反馈问题)，`--out` 指定别的文件 |
| `bswat-worker` | 在另一台电脑上启动 Worker；第一次用[工作台给出的命令](../guides/add-a-machine.md#3-加入) |
| `bswat-doctor check` | 检查这台电脑的 Tailscale 设置是否符合分流要求（不用出口节点、不接管 DNS、不接受子网路由）；`gen-acl` 生成 Tailscale 的访问规则，`gen-tls` 生成自己的证书机构和证书 |
| `bswat-mcp` | Brain 用的 MCP 服务，由 Brain 的 CLI 启动；Agent 当上规划者时配置会自动写好，不用自己运行 |
| `bswat-broker` | 只启动 Broker，不带网页和内置 Worker；一般用 `bswat serve` |

## `bswat serve` 的常用参数

| 参数 | 作用 |
| --- | --- |
| `--data-dir` | 数据库、裸仓库、工作区的位置 |
| `--port` | 端口，默认 8443 |
| `--no-mock` | 不带内置的模拟 Agent |
| `--network-mode` | `local`（默认）/ `lan` / `tailscale` / `public_https` |
| `--host`、`--public-url` | 绑定地址；别的电脑加入时用的地址 |
| `--no-local-worker` | 不启动内置 Worker（服务端不执行任务时） |
| `--demo` | 没有项目时登记安装包自带的示例项目 |
| `--config` | 设置文件（`.toml` 或 `.json`） |
| `--version` | 显示版本 |

## 接入其他 ACP Agent

怎么添加见[接入其他 Agent](../guides/acp-agents.md#添加别的-acp-agent)。它在 Worker 设置里的条目类型是 `acp`，写着启动它的命令：

```json
{
  "agent_id": "local-opencode-1",
  "executor_type": "acp",
  "command": ["opencode", "acp"],
  "model_hint": "opencode/big-pickle"
}
```

`model_hint` 可以不填：Agent 的会话提供模型选项时按它设置，否则用 Agent 自己的默认模型。ACP Agent 做不到什么，见[要知道的限制](../guides/acp-agents.md#要知道的限制)。

在 Worker 上设置 `MA_ACP_RECORD=1` 会把每个会话的原始协议内容写到 Worker 的本地目录下，供排查使用。
