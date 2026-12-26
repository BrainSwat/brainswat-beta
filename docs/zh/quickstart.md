# 快速上手

[English](../en/quickstart.md) · 中文

装好 BrainSwat，打开一个项目，说出要做什么，批准结果，交付。全在一台电脑上完成。

你至少要有一个 Agent 的账号：Claude Code、Codex、AGY（Antigravity）或 [DeepSeek Harness](guides/acp-agents.md#deepseek-harness)。还没安装、没登录都没关系，第 3 步会处理。干活用的是这个账号的额度。

没有账号也想先看看效果：用命令行安装，再运行 [`bswat demo`](#没有账号时)。

## 1. 安装

**Windows 10 或 11（64 位）：** 在[发布页](https://github.com/BrainSwat/brainswat-beta/releases)下载 `BrainSwat-<版本>-setup.exe`，双击安装。不用装 Python 或 Git，也不需要管理员权限。安装包没有签名，Windows 可能提醒你它不认识这个程序，[这时怎么做](guides/windows-app.md#安装)。这种方式是新的，[不是每个 Agent 都试过](guides/windows-app.md)。

装完 BrainSwat 会打开，直接看[第 3 步](#3-打开项目)。

**Linux 或 WSL**（需要 git 2.25 以上；macOS 没有测过）：

```bash
curl -fsSL https://raw.githubusercontent.com/BrainSwat/brainswat-beta/main/install.sh | bash
```

脚本不需要 sudo，自带 Python。装完终端找不到 `bswat` 时，照脚本最后几行说的做，再重开终端。

**在 Windows 上用命令行装：** 要在别的电脑的浏览器里打开，或者让别的电脑用命令加入时，用这种方式代替安装包。先装 [Git for Windows](https://git-scm.com/download/win)，再在 PowerShell 里运行：

```powershell
irm https://raw.githubusercontent.com/BrainSwat/brainswat-beta/main/install.ps1 | iex
```

## 2. 启动

只有用命令行安装的才需要这一步：

```bash
bswat service install --port 8443 --data-dir ~/ma-data
```

BrainSwat 会在后台运行，关掉终端也不停。如果提示 systemd 没有运行，改用 `bswat serve --port 8443 --data-dir ~/ma-data`，并让那个终端一直开着。

在浏览器里打开 <http://127.0.0.1:8443>。

## 3. 打开项目

点「选择文件夹…」选中你的项目，或者填路径、Git 地址，再点「打开项目」。Git 仓库从它当前所在的分支打开，普通文件夹也可以。BrainSwat 用的是一份副本，交付之前不会动你的文件。

- **还没提交的改动**不会带进来，页面会写有几处。提交后点项目卡片，再点「拿最新代码」。
- **主目录或整个磁盘**不能打开。选放代码的那个文件夹。
- **普通文件夹里的密钥和登录信息**（例如 `.ssh`、`.pem` 文件）会列出来，不带进项目：点「不带它们，打开项目」。
- **文件夹里有几个仓库时**，可以合成一个项目，也可以只选一个，见[一个项目，几个地方的代码](guides/several-places.md)。

接着 BrainSwat 组建团队：找出这台电脑上的 Agent，选一个当**规划者**，由它拆任务、派活、审查。还差一步的 Agent 会列出来，旁边有按钮：

- **没有安装：** 点它旁边的下载按钮。运行之前会先给你看命令。
- **没有登录：** 点「登录」，在打开的页面里登录。页面没有打开时，点「再打开登录页」或「在终端里登录」。

之后团队会自己接着组建。用 API Key 或 CC Switch 的不用点「登录」，半分钟内会自动认出来。自己装的 Agent 没有认出来时，看[故障排查](guides/troubleshooting.md#agent-和任务)。

## 4. 说要做什么

在画布上的框里写，比如「加一个深色模式开关」，然后发送。规划者把目标拆成任务，几个 Agent 同时做。只是问问题的话，它只回答，不改任何东西。

框的下面选规划者能自己决定多少：

| 选项 | 会怎样 |
| --- | --- |
| 「先问我」 | 先给你看计划，你点「同意开始」才动手；每个结果都由你批准 |
| 「半自动」（默认） | 自己开始、自己审查，有风险的改动才来问你 |
| 「全自动」 | 全程自己决定，适合你不在的时候；撤不回的事仍会先问你 |

![工作台：一个目标拆成四个任务，一个已合入，一个等你批准，一个在做，一个在等前面的任务](../assets/quickstart/workbench.png)

中间是画布：每个 Agent 一张卡片，写着它手上的任务和做到哪一步。右边是对话，列着同样的任务。**橙色圆里一个小人，表示在等你。**（图里的 Agent 是用脚本演示的。）

**第一个任务可能会问「要你同意才能开始」。** 不是每个 Agent 在每台电脑上都能被限制在项目以内，例如 Windows 上的 Claude Code。那里会写明哪一条保证不了；点一次「允许」，以后这个 Agent 就不再问。见[四档权限](guides/permissions.md)。

## 5. 看改动，批准

Agent 做完后，BrainSwat 自己运行项目的验收命令，比如测试，通过了才进入审查。命令从项目里自动识别；要改就点项目卡片，再点「设置」。

规划者不能自己批准的，会等你来定，它自己做的改动也在内。点「看改动」：

![一个任务的改动，开在标签里：左边是文件，右边是新增的行，上面有「打回重做」和「批准」](../assets/quickstart/changes.png)

- **「批准」**：合入 BrainSwat 自己的分支，不是你的分支。
- **「打回重做」**：写上哪里要改，Agent 再做一次。

规划者有事要问时，会在对话里问，在那里回答就行。

## 6. 交付

全部合入后，对话里会写「可以交付了」。旁边的按钮先打开全部改动给你再看一遍，点了那个标签右上角的按钮才真的送出去。它做什么，取决于代码从哪里来：

| 你的项目 | 按钮 | 做什么 |
| --- | --- | --- |
| 这台电脑上的 Git 仓库 | 「交付到 main」，再点「合入 main」（或你的分支名） | 在合并后的结果上跑验收，通过才更新你的分支。仓库有 `origin` 时**还会推送** |
| GitHub 仓库 | 「开 Pull Request」 | 开一个 PR。还没有连接 GitHub 时，先带你去连接 |
| 其他 Git 地址，例如 GitLab、Gitea | 「交付…」，再点「推到新分支」 | 把结果推到那边的新分支 `bswat/agent-integration`，原来的分支不动。需要令牌时当场让你填 |
| 普通文件夹 | 「交付」 | 把改过的文件写回去，覆盖旧文件 |
| 几个地方 | 「交付到 2 个地方」，再点「交付…」 | 先给你看每个地方会得到什么，全部检查一遍，再分别开 PR、放到新分支或写回文件 |

**这台电脑上的 Git 仓库没有验收命令时**，按钮是「交付…」。在弹出的窗口里填一条命令，或者点「不检查，放到新分支」：你的分支不动，新分支由你自己看。普通文件夹不经检查就写回去。几个地方合成的项目要先有验收命令，在项目卡片的「设置」里填。

到这里就走完了一遍。下一个目标可以写在同一个对话里，也可以开一个新对话。

## 没有账号时

```bash
bswat demo
```

一个模拟 Agent 在示例项目里做一个小任务：第一次没通过检查，第二次通过并合入。它不用任何额度，也不碰你的项目。最后打开的是旧版界面。按 Ctrl+C 停止。Windows 应用里没有这个命令。

## 接下来

- [用工作台干活](guides/workbench.md)：画布、标签、分屏、几个项目一起看、快捷键
- [规划者和自主程度](guides/brain-and-autonomy.md)
- [验收和审查](guides/verification.md)：验收命令、项目依赖、让另一个 Agent 审查
- [加一台电脑](guides/add-a-machine.md)
- [Windows 应用](guides/windows-app.md)：右下角的图标、更新、卸载
- [升级、备份和后台运行](guides/upgrade-and-backup.md)
- [故障排查](guides/troubleshooting.md)，或者「设置」→「反馈问题」
