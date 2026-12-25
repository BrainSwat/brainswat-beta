# Windows 应用

[English](../../en/guides/windows-app.md) · 中文

Windows 应用自带 BrainSwat 需要的全部东西，给一台电脑用。它有自己的窗口，关掉窗口后仍在后台干活。

要和你的另一台电脑一起干活，在「连接」里[用 Tailscale 配对](add-a-machine.md#用-tailscale-配对)。手机或别的浏览器打不开它：需要时请改[用命令行安装](../quickstart.md#1-安装)。

**它是新做的。** BrainSwat 直接在 Windows 上运行时，Antigravity 和 OpenCode 完成过任务，Codex 和 Claude Code 还没有。应用在 Windows 10 上试过，没有在 Windows 11 上试过。

## 安装

需要 64 位的 Windows 10 或 11。不用装 Python 或 Git，也不需要管理员权限。你已经装了 Git 2.25 以上时，它用你的。

1. 在[发布页](https://github.com/BrainSwat/brainswat-beta/releases)下载 `BrainSwat-<版本>-setup.exe`。
2. 双击它，文件夹不用改，一路到最后。最后一页已经勾好「打开 BrainSwat」。

**Windows 提醒你时：** 程序没有签名，浏览器或 Windows 可能会说不认识它，或者先拦下来。这不表示在里面查出了问题。先确认文件是从发布页下载的，再展开提醒里的详细信息（「更多信息」之类），选择仍然运行。想核对文件，就把下面这条命令的结果和同一页 `SHA256SUMS` 里的那一行比一比：

```powershell
Get-FileHash .\BrainSwat-<版本>-setup.exe
```

**缺少 WebView2 时：** BrainSwat 的窗口靠 Microsoft Edge WebView2 显示，大多数电脑已经有了。没有的话，安装程序会说明，并可以打开微软的下载页。在那里选「常青版引导程序（Evergreen Bootstrapper）」装好，再运行一次安装包。

第一次启动可能要半分钟。

## 打开项目

除了「选择文件夹…」，还有两种方式：

- 把文件夹拖进窗口。
- 在资源管理器里右键文件夹，选「用 BrainSwat 打开」。Windows 11 上它在「显示更多选项」里。

BrainSwat 先告诉你找到了什么，点「打开项目」才会打开。一次拖进几个文件夹，会合成[一个项目](several-places.md)。

接着看[快速上手第 3 步](../quickstart.md#3-打开项目)。

## 窗口和图标

每个项目可以有[自己的窗口](workbench.md#一个项目一个窗口)。关掉最后一个后，BrainSwat 还在运行：任务栏最右边有它的图标，可能收在那个小箭头里。点图标，窗口就回来。右键图标有这几项：

| 选项 | 作用 |
| --- | --- |
| 「打开 BrainSwat」 | 显示窗口 |
| 「登录 Windows 时启动」 | 一开始是打开的：BrainSwat 在后台启动，只有图标。不想要就去掉勾 |
| 「检查更新」 | 见[下面](#更新) |
| 「退出」 | 停掉 BrainSwat |

退出时如果还有活在干，你可以选：

- **「等做完再退出」**：做完手头的任务就退出，不再开始新的。在这之前，菜单里有「不退出了」。
- **「现在停止」**：马上停下。这些任务下次打开时重新跑，并用掉一次重试。

## 通知

有事等你（要你审查、批准、决定，或者有任务失败、停住），或者一批任务做完时，Windows 会弹出一条通知。只在 BrainSwat 的窗口都不在最前面时才弹，比如关到了图标里、最小化了，或者被别的窗口挡住。每件事只说一次，同时来了好几件会合成一条。

通知里只有项目、批次、任务和 Agent 的名字，没有代码、文件内容或报错。在它还显示着的时候点它，会打开那个项目的窗口。

不想要的话，点左下角的「设置」，关掉「Windows 通知」。再打开时，从那时起的新事情才会提醒。

**开着却没有通知时：** 可能是 Windows 自己关掉了通知，这个开关下面会写明。到 Windows 设置的「系统 → 通知」（Windows 10 里叫「通知和操作」）里，打开总开关，再看下面的列表里 BrainSwat 是不是开着。Windows 的「专注助手」或「请勿打扰」开着时，通知也可能不弹出来。

## 更新

BrainSwat 每天看一次有没有新版本。有的话，图标的菜单里会写「有新版本」和版本号，不会弹窗。点它，再点「更新并重开」：BrainSwat 下载安装包，和公布的校验值核对，备份数据，装好后重新打开。有任务在跑时会先告诉你。

你的项目都在，登录时要不要启动也照你原来选的。

## 数据在哪里

| 内容 | 位置 |
| --- | --- |
| 程序 | `%LOCALAPPDATA%\Programs\BrainSwat`，除非你选了别的文件夹 |
| 项目、任务、设置 | `%LOCALAPPDATA%\BrainSwat\app\data` |
| 自动备份 | 上面那个文件夹里的 `backups\`；要退回去，先退出 BrainSwat，做[第 2、3 步](upgrade-and-backup.md#退回上一个版本)，再运行旧版的安装包 |
| 日志 | 同一个文件夹里的 `logs\` |

**它和命令行装的 BrainSwat 不共用数据。** 两个可以装在同一台电脑上，项目、数据和地址各是各的。以前用命令行的话，Windows 应用打开是空的：重新打开你的项目，或者继续用命令行那份。目前没有导入功能。

## 卸载

在 Windows 的「设置 → 应用」里卸载。它会问要不要连数据一起删，默认保留。删掉的话，所有任务、对话和还没交付的成果都找不回来；你自己的项目文件夹不受影响。BrainSwat 自己下载的 [Node.js](acp-agents.md#nodejs) 和用它装的 Agent 总会一起删掉，你用别的方式装的 Agent 不受影响。

不用先退出 BrainSwat。

## 启动不了时

提示里会写原因，可以点「再试一次」。一直这样的话，看 `%LOCALAPPDATA%\BrainSwat\app\data\logs` 里 `service.log` 的最后几行，并[告诉我们](troubleshooting.md#反馈问题)。
