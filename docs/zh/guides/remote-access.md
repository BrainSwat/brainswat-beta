# 从手机或外面访问

[English](../../en/guides/remote-access.md) · 中文

BrainSwat 默认只接受本机访问。改一次启动参数，就能在手机或别的电脑的浏览器里打开它。推荐用 Tailscale：手机在哪里都连得上，也不用向公网开放任何东西。

**用 Windows 安装包装的 BrainSwat 做不到。** 它只接受本机连接和[电脑之间的配对](add-a-machine.md#用-tailscale-配对)。要用手机打开，请[用命令行安装](../quickstart.md#1-安装)。

**能登录的人，就能在你的电脑上运行命令。** 登录链接、口令和二维码都不要发给别人，也不要出现在截图里。

## 在手机上能做什么

- **看进度：** 画布上的卡片排成两列，对话盖在下半部分。
- **处理等你的事：** 有事时，顶上会出现一个按钮，点它就到那里。可以看改动，批准或打回。
- **对话：** 和规划者说话，交代新的事。
- **其他：** 点项目名切换项目；「文件」「电脑」「连接」在右上角的 ⋯ 里。

在手机上不能移动卡片，也不能连线，这些在电脑上做。

二维码登录在真实手机上试过，其余步骤还没有在手机上逐项走完。

## 让手机连得上

按你的情况选一种，在运行 BrainSwat 的电脑上重新运行一次安装服务的命令。`--port` 和 `--data-dir` 要和原来的一样，不然打开的是一份空的 BrainSwat。

### 用 Tailscale（推荐）

[Tailscale](https://tailscale.com) 是把你自己的设备互相连上的免费软件，传输是加密的。

1. 在电脑和手机上都装好 Tailscale，登录同一个账号。BrainSwat 在 WSL 里时，要装在 WSL 里面。电脑上的 Tailscale 要[用这些参数启动](add-a-machine.md#1-让服务端能被访问)。
2. 在电脑上运行 `tailscale ip -4`，得到它的地址，填进这条命令：

   ```bash
   bswat service install --port 8443 --data-dir ~/ma-data --network-mode tailscale --host <电脑的 Tailscale 地址> --public-url http://<电脑的 Tailscale 地址>:8443
   ```

### 在同一个局域网

命令一样，把 `tailscale` 换成 `lan`，地址换成电脑在局域网里的地址。这时传输没有加密，只在你信得过的网络里用，不要在公共 Wi-Fi 上用。BrainSwat 在 WSL 里时，局域网里的手机一般连不到它，请用 Tailscale。

### 之后

- 在这台电脑上，也要用新的地址打开页面，并登录一次；`http://127.0.0.1:8443` 不再有回应。
- 没有用 `bswat service` 时，给 `bswat serve` 加上同样的参数。
- 要收回访问，去掉 `--network-mode`、`--host` 和 `--public-url`，再运行一次。

## 登录

**在电脑上：** 在运行 BrainSwat 的电脑上执行 `bswat login`，它给出一个链接和一个口令。打开链接，或者把口令贴在登录页上。

**在手机上：** 在已经登录的电脑上打开「连接」→「用手机打开」，点「显示二维码」，用手机相机扫。一个码 5 分钟内有效，只能用一次。

每个浏览器登录一次管 30 天。

## 退出登录

页面上没有退出按钮，也不能只撤销某一台设备。

- **只退出一台：** 在那台设备的浏览器里，清除这个网站的数据。
- **手机丢了，或者口令泄露了：** 换掉口令，所有设备都要重新登录。删除数据目录里的 `secrets/dashboard_token`，再运行：

  ```bash
  bswat service restart
  bswat login
  ```

  用加入命令连上的电脑不受影响。口令是你自己用 `MA_DASHBOARD_TOKEN` 或配置文件设的，就在那里改。

## 手机通知

有事等你时，可以发一条消息到飞书、钉钉、企业微信或 Telegram，见[需要你的时候](brain-and-autonomy.md#需要你的时候)。它不需要手机能打开 BrainSwat。

## 用 HTTPS 反向代理

只在不能用 Tailscale 时才这样做。这时登录页在公网上，谁都能打开，挡住别人的只有口令。**没有在真实的公网服务器上试过。**

BrainSwat 自己不提供 HTTPS，要在同一台电脑上放一个反向代理。你需要一个指向这台电脑的域名。

1. 让 BrainSwat 只听本机，由代理转给它：

   ```bash
   bswat service install --port 8443 --data-dir ~/ma-data --network-mode public_https --host 127.0.0.1 --public-url https://bswat.example.com
   ```

   **不要省略 `--host 127.0.0.1`**，不然 8443 端口会在所有网络上开放，而且没有加密。

2. 装好 [Caddy](https://caddyserver.com)，`Caddyfile` 里写上这些。证书由它自动申请，为此要能从外面访问它的 80 和 443 端口：

   ```
   bswat.example.com {
       reverse_proxy 127.0.0.1:8443
   }
   ```

3. 用 `bswat login` 给出的 `https://` 链接登录。

用别的代理时，它要保留原来的 `Host`，发送 `X-Forwarded-Proto: https`，不缓冲响应，也不要很快断开长时间的连接。

**不要把 8443 端口直接开放到公网**，在路由器上做端口转发也不行。

## 打不开时

| 现象 | 处理 |
| --- | --- |
| 手机完全打不开 | 看手机上的 Tailscale 是不是开着，两边是不是同一个账号；用局域网时，看是不是同一个 Wi-Fi，电脑的防火墙有没有拦住这个端口 |
| 「用手机打开」里说只有这台电脑能打开 | 按上面的办法改启动参数，要带 `--public-url`。页面上写的 `bswat serve` 是给在终端里启动的人用的；装成服务的，重新运行 `bswat service install` |
| 经过反向代理时，用链接能登录，但点什么都报「Cross-origin request rejected」；或者贴口令时说连不上服务端 | 代理没有发送 `X-Forwarded-Proto: https`，或者改了 `Host` |

口令、二维码和断线的问题，见[故障排查](troubleshooting.md#从别的设备打开页面)。
