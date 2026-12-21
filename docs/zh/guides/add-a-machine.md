# 接入另一台机器

[English](../../en/guides/add-a-machine.md) · 中文

另一台机器运行一个 **Worker**，连到你的服务端，它上面的 Agent 就能一起干活。代码由服务端分发，不用在那台机器上手动克隆。

## 1. 让服务端能被访问

服务端默认只接受本机访问。按你的情况选一种：

| 那台机器 | 服务端怎么启动 |
| --- | --- |
| 就是这台电脑的 Windows 侧，服务端在 WSL 里 | 不用改，地址用 `http://127.0.0.1:8443` |
| 在别处，两边都装了 Tailscale（推荐） | `--network-mode tailscale` |
| 在同一个局域网 | `--network-mode lan` |

后两种要重新运行一次安装服务的命令，写上服务端自己的地址：

```bash
bswat service install --port 8443 --data-dir ~/ma-data \
  --network-mode tailscale --host <服务端 IP> --public-url http://<服务端 IP>:8443
```

从这时起，打开 Studio 需要登录。在服务端那台电脑上执行 `bswat login`，它给出登录链接和操作员令牌：点开链接，或者在登录页填令牌，这个浏览器 30 天内不用再填。手机可以在已登录的电脑上点「用手机登录」扫码。**有这个令牌就能在你的机器上运行命令，不要发给别人。**

**用 Tailscale 时：**

- 服务端在 WSL 里的，要在 WSL 里面装 Tailscale；装在 Windows 上，别的机器连不到 WSL。
- 两边都不要使用 Exit Node，用下面的参数启动。Worker 启动时会检查，不符合就拒绝启动：

  ```bash
  tailscale up --accept-dns=false --accept-routes=false --advertise-exit-node=false
  ```

不要把端口直接开放到公网。

## 2. 在那台机器上安装

**Linux 或 WSL：**

```bash
curl -fsSL https://raw.githubusercontent.com/BrainSwat/brainswat-beta/main/install.sh | bash
```

**Windows：** 先装 [Git for Windows](https://git-scm.com/download/win)，再在 PowerShell 里运行，不需要管理员权限：

```powershell
git config --global core.longpaths true
irm https://raw.githubusercontent.com/BrainSwat/brainswat-beta/main/install.ps1 | iex
```

然后重开 PowerShell。它把 BrainSwat 和自带的 Python 装到 `C:\bswat`，而不是你的用户目录，因为 Codex 在 Windows 上用单独的沙箱账户运行命令，读不到用户目录。

> Windows 的安装脚本还没有在全新的机器上试过。遇到问题请[反馈](troubleshooting.md#反馈问题)。

## 3. 配对

1. 在 Studio 搭建模式左侧点「＋ 接入一台机器」。「外部访问 Broker URL」填第 1 步的地址，点「生成一次性配对命令」。
2. 把命令复制到那台机器上运行。配对码 10 分钟内有效，只能用一次，**截图或分享屏幕时别露出来**。
3. 保持那个窗口打开：关掉后 Worker 就停了。以后启动只要运行 `bswat-worker`。

机器上已装好的 CLI 会自动启用。没装的，在「节点中心 → Agent」选中这台机器来装；登录要在那台机器上用你自己的账号完成。其他支持 ACP 的 Agent（如 DeepSeek Harness）按[接入 ACP Agent](acp-agents.md) 添加，不要用自定义命令模板。

派第一个任务前，打开「节点中心 → 诊断」，选中这台机器，运行「连通检查」或「环境探测」。其中 `worktree_rewrite` 一项会在放任务工作区的目录里改写并替换一个已有的文件：有些共享或挂载的路径能新建文件，却改不了已有的文件，这一项不通过时把 Worker 的工作目录换到本机磁盘上。用自定义命令模板接入的 CLI，只要找到程序就显示就绪，凭据是否有效查不出来，添加后请先在那台机器的终端里用它跑一次。

## 4. 给它派活

在画布上放好新 Agent 的卡片，连到项目，再从 Brain 连到它。派活时选它就行。

Windows 上的验收命令由 `cmd.exe` 环境运行，项目的测试也要能在 Windows 上跑；`python` 会自动指向正确的解释器，不要写死路径。

## 从那台机器导入项目

代码就在那台机器上时，新建项目选「新建项目：从某个节点上的目录导入」，填完整路径，先点「预览」看会导入什么，再点「创建并导入」。

- git 仓库导入当前检出的提交，没提交的改动不带。普通文件夹做成一次快照，按其中的 `.gitignore` 排除。原目录都不会被改动。
- 做完后点项目卡片上的「交付 ↑」写回去。git 仓库只更新 `agent/integration` 分支。**普通文件夹会覆盖属于项目的文件**，并先请你确认；不属于项目的文件不动。
- 默认只能导入用户主目录下的目录，最多 20000 个文件、256 MB。要放宽，在那台机器的 Worker 目录（Windows 是 `C:\ma\`，其他是 `~/.ma/`）里建 `import.json`，不用重启。`roots` 会替换默认值，还要用主目录的话也写进去：

  ```json
  {"roots": ["C:\\me", "D:\\work"], "max_files": 50000, "max_bytes": 536870912}
  ```

## 连不上时

| 现象 | 处理 |
| --- | --- |
| 配对码无效 | 已过期或用过了，重新生成 |
| Worker 说 Split-Tunnel check 没通过 | 按第 1 步的参数重新运行 `tailscale up` |
| Worker 连不上服务端 | 两边运行 `tailscale status`，确认都在线 |
| 公司网络里打开 Studio 得到 502 | 系统代理拦住了 Tailscale 地址。在 Windows「设置 → 网络和 Internet → 代理」的例外里加 `100.*` |
| Windows 报路径过长 | 运行过第 2 步的 `git config` 那一行吗 |
| 提示和别的节点重名 | 在节点中心点「改名」。同名的 Agent 会抢同一批任务 |
