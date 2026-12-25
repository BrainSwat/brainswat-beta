# 升级、备份和后台运行

[English](../../en/guides/upgrade-and-backup.md) · 中文

这一页讲用命令行安装的 BrainSwat。Windows 应用会自己更新，见[Windows 应用](windows-app.md#更新)。

## 从 0.5 到 0.6

升级方法和以前一样，升级后项目、对话、任务和 Agent 都在。数据目录不变（照快速上手装的话是 `~/ma-data`）。有这些不同：

- **打开的页面换了。** 原来的地址现在打开的是[工作台](workbench.md)。你熟悉的界面还在，显示的是同样的数据：左下角「设置」→「旧版界面」，或者在地址后面加 `/index.html`。有几件事只能在那里做，各篇指南里会写明。
- **叫法换了。** Brain 在工作台里叫**规划者**，旧版界面和命令行里还叫 Brain。
- **一个 Agent 做第一个任务前可能会问你。** 现在 Agent 有[四档权限](permissions.md)。在它的电脑上保证不了那一档时，会问你一次。Linux 和 WSL 上的 Claude Code 需要装 `bubblewrap` 和 `socat` 才能保证。
- **其他电脑**也要[升级](#其他机器上的-worker)。升级之前，那里的任务不受权限档位限制。
- **Windows 应用是另外一份 BrainSwat**，数据是空的。想接着用现有的数据，就照下面用命令行升级。

升级后可以[退回去](#退回上一个版本)，但升级之后做的事在 BrainSwat 里就没有了。介意的话，先做一次[完整备份](#备份)。

## 升级

1. 等进行中的任务结束。重启 BrainSwat 会打断它们。
2. 再运行一次安装命令，它会装上最新版本：

   ```bash
   curl -fsSL https://raw.githubusercontent.com/BrainSwat/brainswat-beta/main/install.sh | bash
   ```

   Windows 上在 PowerShell 里运行：

   ```powershell
   irm https://raw.githubusercontent.com/BrainSwat/brainswat-beta/main/install.ps1 | iex
   ```

3. 重启 BrainSwat：`bswat service restart`。Windows 上安装脚本已经重启过，不用再做。用 `bswat serve` 启动的，按 Ctrl+C 停掉再启动。

数据还在原来的地方。每版改了什么见 [CHANGELOG](../../../CHANGELOG.md)。

### 其他机器上的 Worker

别的电脑上运行的是 Worker，可以在工作台里升级：

1. 在[发布页](https://github.com/BrainSwat/brainswat-beta/releases)下载服务端正在用的那个版本的 `.whl`，放进服务端数据目录的 `releases/`。
2. 打开「电脑」，等那台电脑没有任务时，点它旁边的「升级到 <版本>」。新版本起不来时，它会自动换回旧版本。

提示那边的版本太旧，或者新版本的依赖有变化时，在那台电脑上关掉 Worker，再运行一次安装命令。

## 备份

**自动备份：** 新版本第一次启动时，先把数据库和画布复制到数据目录的 `backups/`，保留最近三份。里面没有项目的代码。

**完整备份：** 停掉 BrainSwat（`bswat service stop`；0.5 用 `systemctl --user stop bswat`），复制整个数据目录。其中的 `secrets/` 里有令牌，备份要放在只有你能读的地方。

### 退回上一个版本

1. 停掉 BrainSwat：`bswat service stop`；用 `bswat serve` 启动的，按 Ctrl+C。
2. 数据目录里有 `broker.db-wal` 和 `broker.db-shm` 的话，把它们移走。
3. 从 `backups/` 里最新的文件夹，把 `broker.db` 和 `studio_state.json` 复制到数据目录，盖掉原来的。文件夹名的末尾是它来自哪个版本。
4. 装回旧版本：

   ```bash
   curl -fsSL https://raw.githubusercontent.com/BrainSwat/brainswat-beta/main/install.sh | BSWAT_VERSION=<旧版本> bash
   ```

   Windows 上在 PowerShell 里运行：

   ```powershell
   $env:BSWAT_VERSION = '<旧版本>'
   irm https://raw.githubusercontent.com/BrainSwat/brainswat-beta/main/install.ps1 | iex
   ```

5. 启动：`bswat service restart`，或者用你原来的方式。

已经交付的内容都还在你的仓库和文件夹里。

## 后台运行

| 命令 | 作用 |
| --- | --- |
| `bswat service install` | 装成后台服务并启动，`bswat serve` 的参数都能用；改参数时再运行一次 |
| `bswat service status` | 看是否在运行 |
| `bswat service stop`、`start`、`restart` | 停止、启动、重启；停止后，下次登录电脑时仍会启动 |
| `bswat service uninstall` | 停止并移除，数据目录不动 |

- **Linux 和 WSL：** 它是 systemd 用户服务，不需要 root。已有别的同名服务时不会覆盖，用 `--name` 换个名字。
- **Windows：** 它是一个隐藏的后台进程，你登录 Windows 后才启动，不需要管理员权限；服务出错退出时会自动重启。不想自动启动时，在任务管理器的「启动应用」里关掉 `BrainSwat (bswat)`。
- **WSL：** Windows 重启后要先打开一次 WSL，服务才会启动。
- 在 Linux 和 WSL 上，安装时会记下当前的 PATH，后台的 Agent 靠它找到各家 CLI。之后新装的 CLI 找不到时，重新运行一次 `bswat service install`，并带上原来的参数。
- 日志在数据目录的 `logs/serve.log`。Windows 上旁边还有 `logs/service.log`，记录服务何时、为什么被重启。
