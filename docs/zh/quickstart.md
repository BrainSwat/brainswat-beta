# 快速上手

[English](../en/quickstart.md) · 中文

从安装到第一个任务合入，全在一台机器上完成。先用内置的**模拟执行器**走一遍：不用登录，也不消耗额度；熟悉之后再换成真实的 Claude Code、Codex 或 AGY。

## 1. 安装

需要 Linux 或 WSL，以及 git 2.25 以上（macOS 没有测过）。运行：

```bash
curl -fsSL https://raw.githubusercontent.com/BrainSwat/brainswat-beta/main/install.sh | bash
```

脚本会装好 uv 和 Python 3.12，不用 sudo。装完提示找不到 `bswat` 时，按最后几行的提示更新 PATH，再重开终端。

## 2. 启动并打开 Studio

```bash
bswat service install --port 8443 --data-dir ~/ma-data
```

服务在后台运行，关掉终端也不停。提示没有 systemd 时，改用 `bswat serve --port 8443 --data-dir ~/ma-data`，并保持终端打开。

浏览器打开 <http://127.0.0.1:8443>。Studio 分两种模式，在顶栏切换：**搭建模式**摆卡片、连线、配置；**运行模式**和 Brain 对话、看进度、验收。第一次打开会进入搭建模式，画布中间的引导卡片列出接下来的三步：

![首次打开：空画布和中间的引导卡片](../assets/quickstart/01-first-open.png)

## 3. 添加 Agent

点引导卡片上的「打开节点中心 → Agent」。

- **先试流程：** 模拟执行器 `local-mock-1` 已经在列表里，把它放到画布上就行。
- **用真实 Agent：** 找到要用的 CLI，没装时点「安装」。显示「未登录」时，在这台机器的终端里运行卡片上的登录命令，用你自己的账号登录，再点「重新检查」，最后点「+ 启用」。

Claude Code 默认是 **Brain**（规划、派活、审查），其他 CLI 默认是**执行者**（改代码）。先启用 Brain，再启用执行者，画布会自动连好它们之间的线。

## 4. 添加项目

在左侧点「＋ 项目」，方式选「新建项目：从 Broker 所在机器上的一个目录导入」，填项目 ID 和目录的绝对路径，点「创建并导入」。git 仓库和普通文件夹都可以，你的目录不会被改动。**第一次请用测试仓库。**

![新建项目](../assets/quickstart/05-project-dialog.png)

创建后在右侧面板的「设置」里填**验收命令**，通常就是项目的测试命令，例如 `python -m pytest -q`。任务做完后，BrainSwat 自己运行它，退出码是 0 才算通过。项目有自己的依赖时，见[验收](guides/verification.md#项目有自己的依赖时)。

## 5. 连线

从执行者卡片右侧的圆点拖到项目卡片，它就能在隔离的工作区里改这个项目。连线就是权限：没有连线，就不能改，也不能派活。

![连线后的画布](../assets/quickstart/07-project-edges.png)

## 6. 派第一个任务

点右上角「＋ 派活」，写清楚要做什么，「交给谁」选「我指定一个 Agent」里的 `local-mock-1`，确认验收命令，点「派出去」。

![派活窗口](../assets/quickstart/14-dispatch-dialog.png)

界面会切到运行模式，显示它在排队、在写还是在跑验收。模拟执行器不会真按说明改代码，它固定写一个示例和测试，只用来走通流程。

## 7. 看改动，验收

任务变成「等你验收」后，点「看改动」，右侧会显示它做了什么、检查有没有通过，再点「查看改动」展开完整 diff；每条命令的退出码在「技术信息」里：

![等待验收的任务](../assets/quickstart/15-task-review.png)

- 没问题点「验收合入」，改动进入集成分支 `agent/integration`。
- 有问题点「打回」，写明意见，执行者接着原来的会话改（AGY 开新会话，代码和意见照样带上）。

你的 `main` 到这里一直没有动。

## 8. 交付

切回搭建模式，选中项目卡片，点「**交付 ↑**」。它做什么取决于代码从哪来，鼠标移上去会写明，点了还会再确认一次：

| 代码来源 | 交付做什么 |
| --- | --- |
| 这台机器上的 git 仓库 | 在临时分支上合并、跑验收，通过才更新 `main`；有 `origin` 时**还会推送上去** |
| GitHub 仓库 | 开一个 PR |
| 普通文件夹 | 把项目文件写回去 |

不想动 `main` 时，用「设置」里的「取回到本地」：它只更新你仓库里的 `agent/integration` 分支，由你自己合并。旁边的「**同步 ↓**」方向相反，把你仓库里的新提交带进集成分支。

## 9. 交给 Brain

有了 Claude Code、Codex 或 AGY，拆任务、派活和审查都可以交给 Brain。先按 [Brain 和自主档位](guides/brain-and-autonomy.md#激活-brain)激活它，然后在运行模式里点列表右上角的新对话图标（纸和笔）：

- **发送**（向上的箭头）：只聊天，讨论方案、问代码，不改任何东西。
- **开工**：把这句话当目标，Brain 拆成任务派下去。

第一次建议选「建议」档：任务图先给你批准，验收也由你来。

## 接下来

- [验收](guides/verification.md)：合并后再测一遍、交叉审查、项目自己的依赖
- [Brain 和自主档位](guides/brain-and-autonomy.md)
- [接入另一台机器](guides/add-a-machine.md)，包括 Windows
- [升级、备份和后台运行](guides/upgrade-and-backup.md)
- [故障排查](guides/troubleshooting.md)
