# 连接 GitHub

[English](../../en/guides/connect-github.md) · 中文

代码在 GitHub 上时，连接一次账号就行，不用手动克隆、也不用自己生成令牌。在搭建模式左侧点「集成」，再点「连接 GitHub」：Studio 显示一个验证码，你在 GitHub 的验证页面输入它并同意授权。BrainSwat 能访问哪些仓库由你在 GitHub 上选，之后随时可以在那边增减。登录只保存在 Broker 所在机器的一个文件里（`<数据目录>/secrets/github-app-login.json`，权限 0600），到期前自动续期，不进数据库、任务，也不发给任何 Agent。

然后从仓库建项目：新建项目对话框里选「新建项目：从 git 地址克隆」，点「从 GitHub 选择…」。选中一个仓库后，地址和默认分支自动填好，Broker 自己克隆。项目卡片上之后有「同步 ↓」（一步取回上游的新提交并带进集成分支）和「交付 ↑」；「推送结果分支」在卡片的「设置」里。批次完成后，点对话里它的卡片上的「交付」就开 PR：PR 开到项目的仓库，目标是它的上游分支，源分支叫 `bswat/<批次>`，不用再填别的。永远不推主线、不强推。你的账号只有读权限的仓库也能选，会标明结果推不回去。

地址始终可以手填，GitHub 和其他 git 托管平台都行；私有仓库这时需要为它的主机保存一个令牌，对话框里有填写的位置。PR 只能开在 GitHub 上。

「断开连接」只删除这台机器上保存的登录，不会在 GitHub 上撤销授权；要撤销，请到 GitHub 的 Settings → Applications → Authorized GitHub Apps（Studio 的 GitHub 窗口里有这个页面的链接）。在「集成」里关闭 GitHub，BrainSwat 就不再使用这个登录，但不删除它。

已在 github.com 的测试仓库上开出过真实 PR；日常使用的时间还不长。
