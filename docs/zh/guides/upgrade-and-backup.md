# 升级、备份和后台运行

[English](../../en/guides/upgrade-and-backup.md) · 中文

## 升级

1. 等进行中的任务结束。重启服务会打断它们。
2. 再运行一次安装命令，它会装上最新版本：

   ```bash
   curl -fsSL https://raw.githubusercontent.com/BrainSwat/brainswat-beta/main/install.sh | bash
   ```

3. 重启服务：`bswat service restart`。用 `bswat serve` 启动的，按 Ctrl-C 停掉再启动。

数据目录不用动。每版改了什么见 [CHANGELOG](../../../CHANGELOG.md)。

### 其他机器上的 Worker

把服务端正在用的安装包（`.whl`，在 [Releases](https://github.com/BrainSwat/brainswat-beta/releases) 页面下载）复制到数据目录的 `releases/` 下。Studio 的节点卡片会出现「升级到 <版本>」，Worker 空闲时点一下即可；新版本起不来时，它自动装回旧版本。

卡片提示版本太旧，或新版本的依赖有变化时，在那台机器上关掉 Worker，再运行一次安装命令。

## 备份

新版本第一次启动时，先把数据库和画布配置复制到数据目录的 `backups/`，保留最近三份。

**恢复到升级前：** 停掉服务，把数据目录里的 `broker.db-wal`、`broker.db-shm` 移走，再用备份里的 `broker.db` 和 `studio_state.json` 覆盖现有文件，然后装回旧版本并启动：

```bash
curl -fsSL https://raw.githubusercontent.com/BrainSwat/brainswat-beta/main/install.sh | BSWAT_VERSION=<旧版本> bash
```

**完整备份：** 停掉服务，复制整个数据目录。代码仓库在 `repos/` 里，自动备份不包括它们。目录里的 `secrets/` 有令牌，备份要放在只有你能读的地方。

## 后台运行

| 命令 | 作用 |
| --- | --- |
| `bswat service install` | 装成后台服务并启动，`bswat serve` 的参数都能用；改参数时再运行一次 |
| `bswat service status` | 看是否在运行 |
| `bswat service restart` | 重启 |
| `bswat service uninstall` | 停止并移除，数据目录不动 |

- 它是 systemd 用户服务，只支持 Linux 和 WSL，不需要 root。已有别的同名服务时不会覆盖，用 `--name` 换个名字。
- **WSL：** Windows 重启后要先打开一次 WSL，服务才会启动。
- 安装时会记下当前的 PATH，后台的 Agent 靠它找到各家 CLI。之后新装的 CLI 找不到时，重新运行一次 `bswat service install`，并带上原来的参数。
- 日志在数据目录的 `logs/serve.log`。
