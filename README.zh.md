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
  <img src="https://img.shields.io/badge/runs%20on-Linux%20%7C%20WSL-666666?labelColor=333333" alt="Runs on Linux and WSL" />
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
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/readme/hero-zh-light.png" />
    <img src="docs/assets/readme/hero-zh-dark.png" width="100%" alt="示意图：你说出目标，Brain 拆给三台机器上的 Agent，由你的测试决定能否通过，验收后的改动合入集成分支，最后由你交付" />
  </picture>
</p>

BrainSwat 协调多台机器上的 Claude Code、Codex 和 Antigravity。其中一个 Agent 担任 Brain，负责规划、分派任务和审查代码。所有改动必须先通过你的测试才能合入。

> [!NOTE]
> 公开内测版。服务端支持 Linux 和 WSL，Windows 可作为执行机器接入，macOS 仅通过自动测试。

## 功能

- **规划与审查**：Brain 把目标拆成有依赖关系的任务，审查每次改动，不合格则退回。三个自主档位决定哪些步骤需要你批准。
- **测试验收**：由 BrainSwat 执行你的测试命令，退出码为 0 才算通过。
- **主分支保护**：改动先合入集成分支，再由你合并、开 PR 或导出文件。
- **多机协作**：Windows、WSL 和 Linux 上的 Agent 接入同一个服务端，每个任务使用独立的 git 工作区。
- **额度感知**：显示每个 Agent 的剩余额度，分派任务时一并考虑。
- **权限控制**：在画布上设定哪些 Agent 可以处理哪些项目，以及谁可以给谁派活。

完整列表见[功能全书](docs/zh/reference/features.md)。

## 安装

需要 git 2.25 或以上版本。

```bash
curl -fsSL https://raw.githubusercontent.com/BrainSwat/brainswat-beta/main/install.sh | bash
```

运行演示。使用模拟 Agent，无需账号：

```bash
bswat demo
```

启动服务端，然后打开 <http://127.0.0.1:8443>：

```bash
bswat service install --port 8443 --data-dir ~/ma-data
```

后续步骤见[快速上手](docs/zh/quickstart.md)。

## 任务审查

每个任务都提供执行过程、检查结果和完整改动。

<p align="center">
  <img src="docs/assets/readme/review-zh.png" width="520" alt="Studio：一个任务做完，等你验收" />
</p>

## 支持的 Agent

| Agent | Brain | 执行者 |
| --- | --- | --- |
| Claude Code | 支持 | 支持（Windows 未测试） |
| Codex | 支持 | 支持 |
| Antigravity（AGY） | 仅规划，代码由你审查 | 支持 |
| OpenCode 等 [ACP](https://agentclientprotocol.com) Agent | 不支持 | 支持（[接入方法](docs/zh/guides/acp-agents.md)） |

BrainSwat 使用你自己的账号调用各厂商的官方 CLI，不保存厂商的登录凭据，不收集遥测数据。

Agent 以你的用户权限运行，没有沙箱隔离。用于正式项目前，请阅读[安全说明](SECURITY.md)（英文）和[账号与厂商条款](docs/zh/guides/brain-and-autonomy.md#账号与厂商条款)。

## 文档

| 文档 | 内容 |
| --- | --- |
| [快速上手](docs/zh/quickstart.md) | 从安装到第一个任务合入 |
| [Brain 和自主档位](docs/zh/guides/brain-and-autonomy.md) | 激活、自主档位、厂商条款 |
| [验收](docs/zh/guides/verification.md) | 验收命令、项目依赖、交叉审查 |
| [接入另一台机器](docs/zh/guides/add-a-machine.md) | Linux、WSL 和 Windows |
| [接入 ACP Agent](docs/zh/guides/acp-agents.md) | OpenCode、Cursor、Grok Build、WorkBuddy、DeepSeek Harness 等；从自定义命令换成 ACP |
| [连接 GitHub](docs/zh/guides/connect-github.md) | 从仓库创建项目、提交 PR |
| [查看文件](docs/zh/guides/preview-files.md) | 在 Studio 里看图片、文档、网页和 Office 文件 |
| [定时规则](docs/zh/guides/scheduled-runs.md) | 到点自动开工，目标由你写好 |
| [探索任务](docs/zh/guides/explorations.md) | 同时试几种做法，只合入你选的那个 |
| [环境](docs/zh/guides/environments.md) | 服务器和容器：执行命令、传文件、独占运行 |
| [升级与备份](docs/zh/guides/upgrade-and-backup.md) | 升级、备份、后台运行 |
| [故障排查](docs/zh/guides/troubleshooting.md) | 常见问题、诊断包 |
| [功能全书](docs/zh/reference/features.md) · [命令和参数](docs/zh/reference/cli.md) | 全部功能与命令行参考 |
| [CHANGELOG](CHANGELOG.md) · [ROADMAP](docs/ROADMAP.md) | 更新记录与开发计划 |

## 参与开发

见 [CONTRIBUTING.md](CONTRIBUTING.md)（英文）。问题请提交到 [Issues](https://github.com/BrainSwat/brainswat-beta/issues/new/choose)。

## 许可证

[Apache-2.0](LICENSE)。Studio 内含 [Geist](https://github.com/vercel/geist-font) 字体 v1.9.2（SIL Open Font License 1.1，[全文](src/ma_studio/static/fonts/OFL.txt)）和 Kazuhiko Arase 的 [qrcode-generator](src/ma_studio/static/js/vendor-qrcode.js)（MIT）。
