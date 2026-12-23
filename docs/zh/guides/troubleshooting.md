# 故障排查

[English](../../en/guides/troubleshooting.md) · 中文

## 反馈问题

点 Studio 顶栏的对话气泡「反馈问题」，先点「下载诊断包」，再点「到 GitHub 填写」。打不开 Studio 时，在终端里生成诊断包：

```bash
bswat diagnostics --data-dir ~/ma-data
```

诊断包里是版本、各机器 Agent 的状态、最近失败的任务编号和退出码，以及服务日志的末尾；没有代码、任务内容和令牌。它不会自动发送。日志里可能有文件路径和机器名，GitHub 上的反馈又是公开的，**附上之前请先看一遍**。

## 安装和启动

| 现象 | 处理 |
| --- | --- |
| 找不到 `bswat` | 运行 `uv tool update-shell`，再重开终端 |
| `bswat service` 说 systemd 没有运行（WSL） | 在 `/etc/wsl.conf` 里写上 `[boot]` 和 `systemd=true` 两行，在 Windows 里运行 `wsl --shutdown`，再打开 WSL |
| 端口已被占用 | 停掉原来的服务，或用 `--port` 换一个端口 |
| 浏览器打不开 Studio | 运行 `bswat service status`，再看数据目录里的 `logs/serve.log` |
| Windows 重启后打不开 | 先打开一次 WSL |

## Agent 和任务

| 现象 | 处理 |
| --- | --- |
| Agent 显示「未登录」 | 在运行它的机器上，用运行 Worker 的那个用户执行卡片上的登录命令，再点「重新检查」 |
| 装好了 CLI，Studio 却找不到 | 后台服务记的是安装时的 PATH：重新运行一次 `bswat service install`，带上原来的参数 |
| 验收命令找不到 pytest 等工具 | 项目有自己的依赖，要填「准备环境命令」，见[验收](verification.md#项目有自己的依赖时) |
| AGY 执行任务时装不了软件或打不开浏览器 | AGY 的命令只在沙箱里运行：只能按域名用 HTTP 或 HTTPS 访问外部（SSH 和其他端口不行），只能写任务的工作区和临时目录。装到别处的步骤写进「准备环境命令」，由 Worker 执行；浏览器测试放进验收命令 |
| 报告写着 `FAILED_EXECUTOR` | 是 Agent 的 CLI 自己出错。在那台机器上直接运行它，确认能登录、能联网 |
| 机器断线后任务卡住 | 不用处理：一段时间后任务会自动收回，重新排队 |
| 批次暂停，显示熔断 | 连续失败或次数用完。先看失败的任务，修好原因再恢复 |
| Claude 卡片不显示额度 | Claude 跑过一个任务，或作为托管 Brain 跑过一轮后才有 |
| AGY 任务失败并提示 `auto-denied` | AGY 拒绝了一个这次运行不允许的操作，最常见的是读取工作区外的文件。读取类请把文件放进工作区或把内容写进任务说明；写文件类请只写工作区里的文件（只读任务不能写文件）；其余操作请改任务使其不需要该操作。不要用 `--dangerously-skip-permissions` 或放宽放行规则来跳过权限检查 |

## Brain

| 现象 | 处理 |
| --- | --- |
| 批次一直「待规划 · Brain 未连接」 | 打开托管，或在 Brain 工作目录启动 Claude Code |
| 托管时报告工作目录未受信任 | 在那个目录运行一次 `claude`，接受信任，再重新开启托管 |
| 会话里没有 `ma-broker` 工具 | 重启 Claude Code，并允许 `.mcp.json` 里的 `ma-broker` |
| 改了画布，Brain 好像不知道 | 托管的 Brain 下一回合就会拿到。自己开着的会话，让它重新读一次 Brain 说明 |
| 显示「托管已熔断」 | 连续失败了三次。修好原因后点「重新开启托管」 |
