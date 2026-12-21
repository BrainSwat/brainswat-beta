# 命令和参数

[English](../../en/reference/cli.md) · 中文

每个命令加 `--help` 可以看全部参数。

| 命令 | 作用 |
| --- | --- |
| `bswat demo` | 用模拟执行器在临时目录里跑完整一轮，不用登录；`--keep` 保留目录 |
| `bswat serve` | 在当前终端启动服务端 |
| `bswat service install` | 在后台运行，参数和 `bswat serve` 相同；另有 `status`、`restart`、`uninstall`，见[后台运行](../guides/upgrade-and-backup.md#后台运行) |
| `bswat login` | 给出登录 Studio 的链接和令牌；自动找到用 `bswat service install` 装的服务，手动启动的服务端要加上它用的 `--data-dir` 和 `--port` |
| `bswat diagnostics --data-dir <目录>` | 生成诊断包 |
| `bswat-worker` | 在其他机器上启动 Worker；第一次用 Studio 给出的配对命令 |
| `bswat-doctor check` | 检查这台机器的 Tailscale 设置是否符合分流要求（不用出口节点、不接管 DNS、不接受子网路由）；`gen-acl` 生成 Tailscale 的访问规则 |
| `bswat-mcp` | Brain 用的 MCP 服务，由 Brain 的 CLI 启动；激活 Brain 时配置会自动写好，不用自己运行 |
| `bswat-broker` | 只启动 Broker，不带 Studio 和内置 Worker；一般用 `bswat serve` |

## `bswat serve` 的常用参数

| 参数 | 作用 |
| --- | --- |
| `--data-dir` | 数据库、裸仓库、工作区的位置 |
| `--port` | 端口，默认 8443 |
| `--no-mock` | 不加载内置模拟执行器 |
| `--network-mode` | `local`（默认）/ `lan` / `tailscale` / `public_https` |
| `--host`、`--public-url` | 绑定地址；其他节点配对时使用的对外地址 |
| `--no-local-worker` | 不启动内置 Worker（Broker 机器不执行任务时） |
| `--demo` | 没有项目时登记安装包自带的示例项目（画布仍为空白） |

## 接入其他 ACP Agent

ACP Agent 是类型为 `acp` 的执行者，配置的是它的启动命令。Worker 的 `PATH` 里有 `opencode` 时，Studio 的节点窗口会列出「OpenCode (ACP)」，点一下即可启用；DeepSeek Harness、Cursor、Grok Build、WorkBuddy 也会这样列出，见[接入 ACP Agent](../guides/acp-agents.md#已知的-acp-agent)。其他 Agent 在同一窗口展开「添加其他 CLI（高级）」，填启动命令并勾选 ACP，详细步骤见[接入 ACP Agent](../guides/acp-agents.md)。保存下来的执行者条目是这样的：

```json
{
  "agent_id": "local-opencode-1",
  "executor_type": "acp",
  "command": ["opencode", "acp"],
  "model_hint": "opencode/big-pickle"
}
```

`model_hint` 可以不填：Agent 的会话提供模型选项时按它设置，否则用 Agent 自己的默认模型。与内置执行者有两点不同。ACP Agent 用自己的工具直接读写磁盘，隔离程度取决于 Agent 自身的设置；Agent 发来权限请求时 BrainSwat 按任务的改动范围应答，验收仍然检查工作区里的改动是否在范围内。任务的代码会发给这个 Agent 所配置的模型服务（OpenCode 的免费模型由第三方提供），所以自动发现的 ACP Agent 默认不启用，由你决定是否打开。用量只有协议报告的部分（每轮的 token 和费用），没有账号和额度数据。在 Worker 上设置 `MA_ACP_RECORD=1` 会把每个会话的原始协议内容写到 Worker 的本地目录下，供排查使用。
