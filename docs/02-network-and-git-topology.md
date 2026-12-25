# 02. 网络组网与跨平台 Git 同步拓扑规范

> **这是早期的设计文档，留作背景。** 现在的结构见 [architecture.md](architecture.md)（英文）；与代码不一致的地方以代码为准。

> 本文档定义**跨互联网 Tailscale Split-Tunnel（公网零侵入）组网基线**、**应用层鉴权**，以及面向 **远端 Windows/macOS + 本机 Windows** 的跨平台 Git 同步与 Worktree 并发隔离规范。

> 下文与现在的实现不同的地方：
>
> - Git 网关与 Broker 同端口（`/git/<project_id>.git`），不使用 8444。
> - 网络模式有四种：`local`（默认）、`lan`、`tailscale`、`public_https`。两台都装了 BrainSwat 的电脑还可以经 Tailscale 配对，两边用 `local` 模式就够：派活的一方另开一个只在 Tailscale 地址上的入口，只放行列出的接口。
> - 登录：本机模式只接受回环地址，并拒绝别的网页发来的请求；其他网络模式下每个请求都要操作员令牌，回环地址也一样。浏览器经登录页换成 cookie。
> - 传输加密（§2 第 1 点）：服务端没有加载证书的选项，跨机器时靠 Tailscale 的加密；`public_https` 是给前面有 HTTPS 反向代理的部署用的；`bswat-doctor gen-tls` 能生成内网 CA 和节点证书，但服务端不会用到。Worker 请求的令牌加 HMAC 签名（§2 第 2 点）已实现。
> - 项目的代码来源（§3.1「外部上游同步解耦」）是每个项目一条记录：一个 git 地址、Broker 所在机器上的目录（git 仓库或普通文件夹）、某个节点上的目录，或者几个地方合成一个项目。拿新代码和交付都按这条记录做。
> - 推到 Broker 之外的仓库只经过一个函数：只推分支，不推默认分支和受保护分支，不强推，不删除，不推标签。凭据只在运行 git 的那一刻由一个只回答该主机的 helper 提供，不进地址、参数、配置、数据库、事件和日志。
> - `main`（§4.1）：自动化仍然不写。合入基线只发生在操作员点交付的那一次，由 Broker 在项目来源的仓库里做。
> - 分支命名（§4.1）另有三类：`agent/<项目>/_sync/<提交>`（同步基线时的合并）、`agent/<项目>/_verify/<检查>`（合并后验收）、`import/<分支>`（导入代码）。探索任务的分支在接受后保留，由操作员删除。
> - Worker 本地目录：Windows 为 `C:\ma\`，其他系统为 `~/.ma/`；内置 Worker 用 `<data-dir>/local_worker/`。
> - Worktree 保留（§4.2 第 6 步）：成功的尝试在提交报告后立即删除；失败的保留现场，超过保留期（`worktree_retention_sec`）后由过期清理回收。
> - `merge.conflictstyle`：git 2.35 及以上用 `zdiff3`，更早的版本用 `diff3`。

---

## 1. Tailscale 私有组网架构（Split-Tunnel 公网零侵入基线）

### 1.1 为什么 Split-Tunnel 不会干扰宿主机原有公网网络？

Tailscale 在分流模式下仅作为**点对点私有 Mesh 通道**工作：
- 它只在系统路由表中注入 CGNAT 私网段 `100.64.0.0/10` 的路由，用于两台 PC 之间建立端到端 WireGuard 加密直连。
- 所有公网地址的流量**完全不走 Tailscale 虚拟网卡**，继续沿用宿主机原本的本地默认网关与系统 DNS，对现有网络连接栈零侵入。

### 1.2 远端 PC 与本机 PC 强制配置清单

为确保两台机器的既定公网链路互不干扰，必须遵守以下分流配置基线：

| 配置项 | 远端 PC（Claude 所在机） | 本机 PC（Codex & AGY 所在机） | 原因说明 |
| --- | --- | --- | --- |
| **Exit Node** | **严格禁用**（既不充当也不使用） | **严格禁用** | 避免改写默认公网出口路由 `0.0.0.0/0` |
| **MagicDNS / 全局 DNS 接管** | `--accept-dns=false` | `--accept-dns=false` | 避免修改系统 DNS 解析器，保持宿主机原 DNS 行为 |
| **子网路由广播** | 不启用 `--accept-routes` | 不启用 `--accept-routes` | 仅暴露节点自身的 `100.x.y.z` 单机地址，最小化攻击面 |
| **私有网段直连规则** | 将 `100.64.0.0/10` 设为 `DIRECT` | 将 `100.64.0.0/10` 设为 `DIRECT` | 若宿主机配置了系统 HTTP/SOCKS 网关，确保私网段直接走点对点链路而不经转发 |
| **节点寻址方式** | 使用固定 Tailscale IPv4（如 `100.100.10.1`） | 使用固定 Tailscale IPv4（如 `100.100.10.2`） | 无需依赖 DNS 即可稳定寻址，彻底消除解析失败 |
| **监听网卡绑定** | Broker / Git 仅绑定 `100.100.10.1`（禁止 `0.0.0.0`） | 无对外监听端口（纯出站连接） | 即使局域网或公网防火墙误放行，服务也不在非 Tailscale 网卡暴露 |

#### 推荐启动命令参考

```text
# 远端 PC 与本机 PC 均采用无侵入分流参数
tailscale up --accept-dns=false --accept-routes=false --advertise-exit-node=false
```

### 1.3 Tailscale ACL 最小权限策略模板

在 Tailscale 管理台（Access Controls）使用设备 Tag 隔离，只放行**本机 Worker → 远端 Broker API 与内网 Git 端口**的单向流：

```json
{
  "tagOwners": {
    "tag:ma-remote-brain": ["autogroup:admin"],
    "tag:ma-local-worker": ["autogroup:admin"]
  },
  "acls": [
    {
      "action": "accept",
      "src": ["tag:ma-local-worker"],
      "dst": [
        "tag:ma-remote-brain:8443",
        "tag:ma-remote-brain:8444"
      ]
    }
  ]
}
```

- `8443`：Broker Worker 控制面端口（WSS / HTTPS API + 只读看板 API）。
- `8444`：内网 Git Smart HTTP 服务端口（若合并挂载在 Broker 同端口 `/git/{project_id}.git` 下，则只需开放单端口 `8443`）。
- 远端 MCP Server 仅监听 `127.0.0.1`（或纯 `stdio` 模式），**绝对不对 Tailscale 网卡暴露**。

---

## 2. 应用层纵深安全鉴权（Zero-Trust over Tailscale）

不把 Tailscale 网络隔离当作唯一防线，应用层叠加三道校验：

1. **传输加密**：虽然底层已有 WireGuard 加密，建议在 `8443` 端口启用自签内网 CA 的 TLS（或 mTLS），防止本机恶意进程旁路嗅探。
2. **双凭证认证**：
   - **Worker 控制面**：所有请求携带 `Authorization: Bearer <worker_token>`，关键写操作（领取任务、提交报告）附加请求签名头 `X-MA-Timestamp` + `X-MA-Signature: HMAC-SHA256(secret, method + path + timestamp + body_sha256)`，防重放窗口 ±60 秒。
   - **Git 同步面**：使用项目/Worker 专属只读或受限分支写入 Token（通过 Git Credential Helper 注入，不落明文到 `.git/config` URL 中）。
3. **服务端分支写保护（Git Pre-Receive Hook / HTTP 网关拦截）**：
   - 本机 Worker 的凭证**仅允许推送** `refs/heads/agent/<project_id>/*` 命名空间下的任务分支；
   - 对 `refs/heads/main`、`refs/heads/master` 及 `refs/heads/agent/integration` 的任何来自 Worker 凭证的推送请求，在服务端直接 `HTTP 403` / `pre-receive` 拒绝！只有远端控制面本地进程有权写入 `agent/integration`。

---

## 3. 跨 Windows / macOS 的内网 Git 同步架构

因为远端 PC 为 **Windows 或 macOS**、本机为 **Windows**，直接配置 OpenSSH Server 承载 Git 裸仓在 Windows 上常遇到路径转换（`C:\` vs `/c/`）、权限模型与服务托管的坑。

### 3.1 推荐方案：Broker 内置/伴生 Git Smart HTTP 网关

```mermaid
flowchart LR
    subgraph Remote["远端 PC (Windows / macOS)"]
        Bare["裸仓库目录\n<broker_data>/repos/<project_id>.git"]
        GitHTTP["Git Smart HTTP 端点\nhttps://100.x.y.1:8443/git/<project_id>.git\n(转发至 git http-backend + 分支鉴权)"]
        RClone["远端 Claude 工作克隆\n<remote_workspaces>/<project_id>"]
        RClone <--> |"本地文件协议 / localhost"| Bare
        GitHTTP <--> Bare
    end

    subgraph Local["本机 PC (Windows)"]
        LBase["本机基础镜像克隆\nC:/ma/repos/<project_id>"]
        WT1["C:/ma/wt/<proj>-t001"]
        WT2["C:/ma/wt/<proj>-t002"]
        LBase --> WT1
        LBase --> WT2
        LBase <--> |"HTTPS over Tailscale\n(仅允许 push agent/*)"| GitHTTP
    end
```

**核心优势**：
- **100% 跨平台一致**：Git 自带标准 `git http-backend`（Windows Git for Windows 与 macOS Git 均原生内置），无需在 Windows/macOS 上折腾 OpenSSH 服务端和 Shell 路径转义。
- **单端口统一鉴权**：复用 Broker 的 `8443` 端口和 Token 校验体系，并在 HTTP 代理层直接校验 `git-receive-pack` 目标 ref，天然拦截越权推 `main` 或 `agent/integration`。
  推送超过 `http.postBuffer`（默认 1 MiB）时，git 先发一个只有 flush 包（`0000`）的请求检查凭据，再分块发真正的命令；网关放行这个探测请求（它不改任何 ref），带命令的那次照常校验，其余不含命令的请求仍然拒绝（B128）。
  节点凭据平时只能写 `agent/<项目>/*` 下自己租约的分支；从节点上的目录导入项目时（F60），它还能写该项目的 `import/<分支>`，但只在它正执行操作员确认过的那次导入、且项目还没有代码时，一次推送只能改这一个引用。
- **外部上游同步解耦**：如果项目本身同时托管在 GitHub/GitLab，远端裸仓可配置 `upstream` remote；**日常多 Agent 协作全部在 Tailscale 内网低延迟闭环**，仅在人工确认后由用户或显式发布的同步策略将 `main` 推往外部公网仓库。

> **备选方案**：若远端为 macOS 且你已有稳定的自托管 Gitea/Forgejo 或 SSH 环境，也可直接将项目注册表的 `git_remote_url` 指向该内网 Git 地址，协议层完全透明无感。

---

## 4. 分支模型与 Git Worktree 并发隔离规范

### 4.1 强制分支命名规范

| 分支模式 | 所有者 | 写入权限 | 生命周期 |
| --- | --- | --- | --- |
| `main` / `master` | **仅限人类用户** | 所有 Agent 与自动化脚本**绝对只读** | 永久受保护 |
| `agent/integration` | **远端 Claude / Broker** | 仅远端控制面在验收通过后合并写入 | 随项目长期演进（可按里程碑打 Tag `milestone/<id>`） |
| `agent/<project_id>/<task_id>/<agent_id>-a<attempt>` | **本机 Worker（Codex / AGY）** | 仅对应任务租约持有者可写 | 合并验收后由 Broker 标记清理，保留提交历史 |
| `agent/<project_id>/conflict-<task_id>-a<attempt>` | **本机 Worker（冲突解决任务）** | 仅冲突修复任务可写 | 合并后清理 |

### 4.2 本机 Windows Worktree 目录布局与生命周期

Windows 对路径长度（MAX_PATH 260 字符）、文件句柄占用（杀毒软件/语言服务锁文件）及换行符高度敏感，因此必须遵守以下硬性约定：

1. **短根目录强制约定**：Worktree 必须建在极短路径根目录下，例如 `C:\ma\wt\`（而不是深层 `C:\Users\...\Desktop\...`），避免 `node_modules` 或构建产物触发路径超长错误。
2. **标准目录结构**：
   ```text
   C:\ma\
   ├── repos\
   │   └── <project_id>\          # 主本地仓库（仅用于 git fetch / worktree 管理，不在此直接执行任务）
   ├── wt\
   │   ├── p1-t001-a1\            # Task t001 第 1 次尝试的隔离 Worktree（Codex 独占）
   │   └── p1-t002-a1\            # Task t002 第 1 次尝试的隔离 Worktree（AGY 独占）
   └── artifacts\
       └── <project_id>\<task_id>\ # 日志、截图、测试报告归档（位于 Worktree 外，避免污染 git status）
   ```
3. **任务领取到回收的 6 步 Git 原子流程**：
   1. `git -C C:\ma\repos\<project_id> fetch origin --prune`
   2. 校验 `base_commit` 存在，创建隔离 Worktree 与新分支：
      `git -C C:\ma\repos\<project_id> worktree add -b agent/<project_id>/<task_id>/<worker>-a<n> C:\ma\wt\<short_key> <base_commit>`
   3. 注入 `.env.local` / 依赖缓存链接（如共享只读包缓存目录，避免每个 Worktree 重复从头下载大型依赖）。
   4. 将 `C:\ma\wt\<short_key>` 交给 Codex 或 AGY 执行任务；执行完毕后由 **Verification Harness** 在同一目录跑验收命令。
   5. Worker 检查变更卫生（拒绝提交超大二进制/未授权密钥文件/Worktree 外写痕迹），以规范 Commit Message 自动补交未提交改动（若有），推送任务分支至远端内网 Git。
   6. 推送成功并收到 Broker 确认后，**保留 Worktree 直至该任务状态变为 `ACCEPTED` 或被标记清理**（若任务失败待重试或触发熔断，保留现场供人工或下一次排查；清理时使用带重试退避的 `git worktree remove --force` + `git worktree prune`，容忍 Windows 短暂文件句柄占用）。

### 4.3 Windows / macOS 跨平台 Git 避坑基线

所有纳入协作的项目在初始化注册时，Broker 与 Worker 必须自动校验并设置以下仓库级配置：

- `core.longpaths = true`（解决 Windows 长路径截断）
- `core.autocrlf = false` + 仓库根目录强制维护 `.gitattributes`（`* text=auto eol=lf`，避免 Windows 执行器与 macOS 远端来回翻转 CRLF/LF 造成全量 Diff 污染）
- `core.ignorecase` 风险巡检：Worker 提交前检查新增/重命名文件是否存在仅大小写不同的路径冲突
- `fetch.prune = true` & `merge.conflictstyle = zdiff3`（让 Claude 和冲突解决任务在遇到合并冲突时能同时看到共同祖先基线，显著提升自动解决冲突的准确率）
