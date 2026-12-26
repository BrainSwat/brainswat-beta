<p align="center">
  <img src="docs/brand/brainswat-icon-dark.svg" width="88" height="88" alt="BrainSwat" />
</p>

<h1 align="center">BrainSwat</h1>

<p align="center"><strong>你的订阅，你的机器，一支队伍。</strong></p>

<p align="center">开源的智能体开发环境（ADE），让多个编程 Agent 协同完成开发任务。</p>

<p align="center">
  <a href="https://github.com/BrainSwat/brainswat-beta/actions/workflows/ci.yml"><img src="https://github.com/BrainSwat/brainswat-beta/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
  <a href="https://github.com/BrainSwat/brainswat-beta/releases"><img src="https://img.shields.io/github/v/release/BrainSwat/brainswat-beta?include_prereleases&label=release&labelColor=333333&color=FF6B00" alt="Latest release" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-666666?labelColor=333333" alt="Apache-2.0 license" /></a>
  <img src="https://img.shields.io/badge/runs%20on-Linux%20%7C%20WSL%20%7C%20Windows-666666?labelColor=333333" alt="Runs on Linux, WSL and Windows" />
</p>

<p align="center">
  <a href="docs/zh/quickstart.md"><strong>快速上手</strong></a> ·
  <a href="docs/zh/reference/features.md">功能</a> ·
  <a href="#文档">文档</a> ·
  <a href="CHANGELOG.md">更新记录</a> ·
  <a href="README.md">English</a>
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/quickstart/workbench-dark.png" />
    <img src="docs/assets/quickstart/workbench.png" width="100%" alt="BrainSwat 工作台：一个目标拆成四个任务，一个已合入，一个等你批准，一个在做，一个在等前面的任务" />
  </picture>
  <br /><sub>工作台：一个目标拆成了四个任务。图里的 Agent 是用脚本演示的。</sub>
</p>

BrainSwat 写给已经在用编程 Agent、想让几个 Agent 一起做一件事的开发者。它用你自己的账号，在你的一台或几台电脑上运行 Claude Code、Codex、Antigravity 等 Agent。你说要做什么，其中一个 Agent 当规划者，拆成任务、分派下去、审查结果。能不能通过，由你项目自己的验收命令决定；你交付之前，你的分支不会动。

> [!NOTE]
> 公开内测版。支持 Linux、WSL 和 Windows。直接在 Windows 上运行是新功能：Antigravity 和 OpenCode 这样完成过任务，Codex 和 Claude Code 还没有；Windows 11 没有测过。macOS 也没有测过。

## 安装

**Windows 10 或 11**：在[发布页](https://github.com/BrainSwat/brainswat-beta/releases)下载 `BrainSwat-<版本>-setup.exe`，双击安装。不需要终端、Python、Git 或管理员权限。安装包没有签名，Windows 可能会提醒你，[这时怎么做](docs/zh/guides/windows-app.md#安装)。

**Linux 或 WSL**，需要 git 2.25 以上：

```bash
curl -fsSL https://raw.githubusercontent.com/BrainSwat/brainswat-beta/main/install.sh | bash
```

装完终端找不到 `bswat` 时，照脚本最后几行说的做，再重开终端。然后启动：

```bash
bswat service install --port 8443 --data-dir ~/ma-data
```

在浏览器里打开 <http://127.0.0.1:8443>。macOS 上同一个脚本也许能用，但没有人测过。想在 Windows 上用命令行安装，见[快速上手](docs/zh/quickstart.md#1-安装)。

## 开始使用

1. **打开项目**：一个文件夹，或者一个 Git 地址。BrainSwat 找出你的 Agent；还没有的话，帮你安装和登录。
2. **说要做什么**，比如「加一个深色模式开关」。
3. **看等你决定的改动**，批准，或者打回重做。
4. **交付**：合入你的分支、开 PR，或者把文件写回去。

[快速上手](docs/zh/quickstart.md)一步一步带你走一遍。没有账号时，`bswat demo` 用模拟 Agent 演示一个任务从头到尾的过程（只有命令行版有）。

## 它做什么

- **规划和审查**：规划者能自己决定多少由你选：先问你、有风险才问、全程自己决定。
- **自己验收**：BrainSwat 自己运行你的验收命令，看退出码。Agent 说「测过了」不算数。
- **不动你的分支**：每个任务用自己的一份代码。通过的改动先合到单独的分支上，等你交付。
- **几台电脑一起用**：Windows、WSL 和 Linux 上的 Agent 可以做同一个项目。
- **看着额度**：每个 Agent 的卡片显示还剩多少，派活时会考虑进去。
- **限制每个 Agent**：能做到什么程度由你定，从只读到完全放开；哪一条保证不了，会告诉你。

完整列表见[功能全书](docs/zh/reference/features.md)。

## 支持的 Agent

| Agent | 能规划 | 能执行任务 |
| --- | --- | --- |
| Claude Code | 能 | 能 |
| Codex | 能 | 能 |
| Antigravity（AGY） | 能；它看得到改动，但不运行命令 | 能 |
| DeepSeek Harness | 能 | 能（[目前试过什么](docs/zh/guides/acp-agents.md#deepseek-harness)） |
| OpenCode、WorkBuddy 和[其他 Agent](docs/zh/guides/acp-agents.md) | 不能 | 能 |

BrainSwat 用你自己的账号运行各厂商的官方命令行，不保存它们的登录信息，不收集遥测数据。

Agent 和验收命令在你的电脑上用你的用户权限运行，四档权限不等于完整的沙箱。什么会发到哪里，见[隐私和数据](docs/zh/guides/privacy-and-data.md)。用在重要的项目之前，请先读[安全说明](SECURITY.md)（英文）和[账号与厂商条款](docs/zh/guides/brain-and-autonomy.md#账号与厂商条款)。

## 文档

| 文档 | 内容 |
| --- | --- |
| [快速上手](docs/zh/quickstart.md) | 从安装到第一次交付 |
| [用工作台干活](docs/zh/guides/workbench.md) | 画布、对话、标签、窗口、快捷键 |
| [规划者和自主程度](docs/zh/guides/brain-and-autonomy.md) | 由谁规划、三档自主程度、厂商条款 |
| [四档权限](docs/zh/guides/permissions.md) | Agent 能做什么、什么时候会问你、各个 Agent 保证得了什么 |
| [验收和审查](docs/zh/guides/verification.md) | 验收命令、项目依赖、让另一个 Agent 审查 |
| [Windows 应用](docs/zh/guides/windows-app.md) | 安装、右下角的图标、更新、数据、卸载 |
| [加一台电脑](docs/zh/guides/add-a-machine.md) | Linux、WSL 和 Windows |
| [从手机或外面访问](docs/zh/guides/remote-access.md) | 手机、局域网、Tailscale 和 HTTPS |
| [接入其他 Agent](docs/zh/guides/acp-agents.md) | OpenCode、WorkBuddy、DeepSeek Harness 等 |
| [一个项目，几个地方的代码](docs/zh/guides/several-places.md) | 几个仓库和文件夹合成一个项目，一起交付 |
| [GitHub 和其他 Git 网站](docs/zh/guides/connect-github.md) | 打开仓库、交付成 PR |
| [查看文件](docs/zh/guides/preview-files.md) | 图片、文档、网页和 Office 文件 |
| [技能](docs/zh/guides/skills.md) | 教 Agent 怎么做某一类事，选给谁用 |
| [定时开工](docs/zh/guides/scheduled-runs.md) | 到点自动开始一批任务 |
| [几种做法都试试](docs/zh/guides/explorations.md) | 几个 Agent 用不同做法做同一件事，只合入你选的那个 |
| [服务器和容器](docs/zh/guides/environments.md) | 让 Agent 在 SSH 主机、Docker 和 WSL 里运行命令 |
| [隐私和数据](docs/zh/guides/privacy-and-data.md) | 什么会发到哪里、数据存在哪、怎么删掉 |
| [升级与备份](docs/zh/guides/upgrade-and-backup.md) | 从 0.5 到 0.6、退回去、后台运行 |
| [故障排查](docs/zh/guides/troubleshooting.md) | 常见问题、诊断包 |
| [功能全书](docs/zh/reference/features.md) · [命令和参数](docs/zh/reference/cli.md) | 完整参考 |
| [CHANGELOG](CHANGELOG.md) · [ROADMAP](docs/ROADMAP.md) | 更新记录与开发计划 |

## 参与开发

见 [CONTRIBUTING.md](CONTRIBUTING.md) 和[架构说明](docs/architecture.md)（都是英文）。问题请提交到 [Issues](https://github.com/BrainSwat/brainswat-beta/issues/new/choose)。

## 许可证

[Apache-2.0](LICENSE)。Studio 内含 [Geist](https://github.com/vercel/geist-font) 字体 v1.9.2（SIL Open Font License 1.1，[全文](src/ma_studio/static/fonts/OFL.txt)）和 Kazuhiko Arase 的 [qrcode-generator](src/ma_studio/static/js/vendor-qrcode.js)（MIT）。工作台还内含 [Noto Sans SC](https://github.com/notofonts/noto-cjk) 字体（SIL Open Font License 1.1），其余用到的软件包和许可证列在构建产物的 `assets/licenses.txt` 里。
