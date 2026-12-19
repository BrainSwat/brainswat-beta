<p align="left">
  <img src="docs/brand/brainswat-icon-dark.svg" alt="BrainSwat" width="96" />
</p>

# BrainSwat

[English](README.md) · 中文

**你的订阅，你的机器，一支队伍。** 一个 Brain 带着 Claude Code、Codex 和 AGY 干活：它拆任务、派活、审代码，你只看结果。**只有真正跑过测试的改动，才能合入。**

> 这是 **beta 版**，请先用测试仓库试。支持 Linux 和 WSL；Windows 可以作为干活的机器接入；macOS 没有测过。

## 安装

需要 git 2.25 以上，其余的一条命令装好：

```bash
curl -fsSL https://raw.githubusercontent.com/BrainSwat/brainswat-beta/main/install.sh | bash
```

先看它跑一遍，免费，不用登录，也不留东西：

```bash
bswat demo
```

正式用起来，然后在浏览器打开 <http://127.0.0.1:8443>：

```bash
bswat service install --port 8443 --data-dir ~/ma-data
```

接下来照[快速上手](docs/zh/quickstart.md)，走到第一个任务合入。

![一个任务做完，等你验收](docs/assets/quickstart/15-task-review.png)

## 它有什么不一样

| | 一般的 Agent 工具 | **BrainSwat** |
| --- | --- | --- |
| 谁在指挥 | 你，盯着好几个窗口 | **Brain**：拆任务、派活、审代码、打回返工 |
| 谁说了算「做完了」 | Agent 自己说 | **你的测试**：只认真实退出码 |
| 你的 `main` | 你得自己小心 | **自动化写不了它**，服务端强制 |
| 能用的机器 | 你面前这一台 | **多台机器**一起干活 |
| 你不在的时候 | 停着等你 | **继续干**，次数和时间都有上限 |

- **先聊，再开工。** 在对话里说目标，Brain 读代码，拆成有先后顺序的任务。你决定放手多少：建议、半自动、全自动。
- **额度用在刀刃上。** 派活前先看每个 Agent 还剩多少额度，用完了就转给合适的另一个。
- **连线就是权限。** 在画布上把 Agent 和项目连起来，没连的就碰不到。
- **结果交到你手里。** 改动先进集成分支，你点「交付」，再合入 `main`、开 GitHub PR 或写回文件夹。

全部功能见[功能全书](docs/zh/reference/features.md)。

## 它是怎么工作的

```
   你 ── Studio（浏览器）── 服务端 ◄── Brain：规划、审查、验收
                              │
                   ┌──────────┴──────────┐
               Worker（本机）        Worker（其他机器）
               Agent 在隔离的工作区里改代码
               → Worker 自己跑测试，看退出码
               → 通过并验收后，合入 agent/integration
```

## 用之前要知道

- **它不是沙箱。** Agent 和项目的测试都用你的权限在你的机器上运行。请先读 [SECURITY.md](SECURITY.md)（英文）。
- **用的是你自己的账号和额度。** BrainSwat 只调用各家官方的命令行，不读取、不转存登录凭据，不轮换账号，也不绕过额度。
- **各家条款请自己核对。** 截至 2026 年 12 月，[Antigravity](https://antigravity.google/terms) 明确允许别的工具调用它的 CLI；[Codex](https://learn.chatgpt.com/docs/non-interactive-mode) 允许用 ChatGPT 登录，但建议自动化用 API 密钥；Anthropic 没有说明由别的工具驱动的无人值守运行算不算普通个人使用（[帮助文章](https://support.claude.com/en/articles/15036540)、[条款说明](https://code.claude.com/docs/en/legal-and-compliance)）。长时间无人值守时，API 密钥更稳妥。我们无法对你的账号作任何保证。
- **验收只和你的测试一样可靠。** 测试太弱，错的改动也能通过。
- **不收集任何数据。** 没有遥测，也没有我们的云服务。各家 Agent 仍会照常联系自己的服务商。

## 文档

| | |
| --- | --- |
| [快速上手](docs/zh/quickstart.md) | 从安装到第一个任务合入 |
| [Brain 和自主档位](docs/zh/guides/brain-and-autonomy.md) | 激活 Brain，决定放手多少 |
| [验收](docs/zh/guides/verification.md) | 验收命令、项目依赖、交叉审查 |
| [接入另一台机器](docs/zh/guides/add-a-machine.md) | Linux、WSL 和 Windows |
| [连接 GitHub](docs/zh/guides/connect-github.md) | 从仓库建项目，结果开成 PR |
| [升级、备份和后台运行](docs/zh/guides/upgrade-and-backup.md) | |
| [故障排查](docs/zh/guides/troubleshooting.md) | 常见问题、诊断包 |
| [功能全书](docs/zh/reference/features.md) · [命令和参数](docs/zh/reference/cli.md) | 参考 |
| [CHANGELOG](CHANGELOG.md) · [ROADMAP](docs/ROADMAP.md) | 改了什么，接下来做什么 |

想参与开发，请读 [CONTRIBUTING.md](CONTRIBUTING.md)（英文）。遇到问题，点 Studio 顶栏的「反馈问题」，或[在 GitHub 上提](https://github.com/BrainSwat/brainswat-beta/issues/new/choose)。

## 许可证

[Apache-2.0](LICENSE)。Studio 内含 [Geist](https://github.com/vercel/geist-font) 字体 v1.9.2（SIL Open Font License 1.1，[全文](src/ma_studio/static/fonts/OFL.txt)）和 Kazuhiko Arase 的 [qrcode-generator](src/ma_studio/static/js/vendor-qrcode.js)（MIT）。
