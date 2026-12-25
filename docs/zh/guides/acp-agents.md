# 接入其他 Agent

[English](../../en/guides/acp-agents.md) · 中文

除了 Claude Code、Codex 和 AGY，BrainSwat 还会自动找到下面这些 Agent，用来执行任务。这一页里的 Agent 只有 [DeepSeek Harness](#deepseek-harness) 还能当规划者。

点画布左上角的「添加」。装好的 Agent 点一下就能加入，有些没装的旁边有「安装」。

## 已知的 ACP Agent

这些 Agent 支持 [Agent Client Protocol](https://agentclientprotocol.com)（ACP），所以 BrainSwat 能显示它们的步骤、接着用它们的会话、选择模型。

| Agent | 命令 | 状态 |
| --- | --- | --- |
| OpenCode | `opencode acp` | 从头到尾试过。`PATH` 里有 `opencode` 时列出 |
| Cursor（Agent CLI） | `cursor-agent acp` | 用官方安装脚本装的 `cursor-agent` 在 `PATH` 里时列出。先用 `cursor-agent login` 登录 |
| Grok Build（xAI） | `grok agent stdio` | 官方的 `grok` 在 `PATH` 里时列出。先用 `grok login` 登录。社区版 grok-cli 也叫 `grok`，不会被列出 |
| WorkBuddy（CodeBuddy Code） | `codebuddy --acp` | 会列出，没装时可以一键安装，见 [WorkBuddy](#workbuddy) |

除 OpenCode 外，都还没有在 BrainSwat 里用真实账号做完过一个任务，请先试一个小的。登录和计费都在各自的程序里，BrainSwat 不需要它们的密钥。

## 添加别的 ACP Agent

没有列出的 ACP Agent 要在旧版界面里添加。

1. **先在终端试一次它的命令**，用运行 BrainSwat 的那个用户，例如 `my-agent acp`。正常时什么都不打印，等着输入；按 Ctrl+C 退出。提示找不到时换成完整路径。路径里不能有空格。
2. 打开左下角「设置」→「旧版界面」→「节点中心」→「Agent」，选中这台电脑，展开「添加其他 CLI（高级）」，填：
   - **Agent ID**：新起一个，例如 `local-my-agent-1`；
   - **命令名**：例如 `my-agent`；
   - **命令模板**：填这条命令，例如 `my-agent acp`，不用写 `{prompt_file}` 这类占位符；
   - 勾选「这条命令启动的是 ACP Agent」，点「添加到 …」。
3. 回到工作台，在画布上点「添加」，把它加进你的项目。
4. **试一个小任务**，只改一两个文件。看它能不能做完，「打回重做」后是不是接着原来的做。

## 添加不支持 ACP 的 Agent

能接一个任务、自己做完再退出的命令行 Agent 也能用：「添加」→「别的命令行 Agent」。填运行一次任务的命令，`{prompt_file}` 会换成写着任务要求的文件。

Agent 支持 ACP 时，就按 ACP 接入。**让 Agent 帮你设置 BrainSwat 时，也把这一句告诉它。** 两种方式的区别：

| | ACP | 命令 |
| --- | --- | --- |
| 打回以后 | 接着原来的会话，记得自己做过什么 | 从头开始，整个任务重新发一遍 |
| 执行中的步骤 | 能看到 | 只有最后的输出 |
| 模型 | 在卡片上选 | 写死在命令里 |
| 用量 | 协议报告多少显示多少 | 没有 |

要从命令换成 ACP，就用新的 ID 另外添加一个，再把旧的从画布拿掉。

## WorkBuddy

腾讯的 WorkBuddy 有一个命令行，叫 CodeBuddy Code（`codebuddy`），BrainSwat 用它执行任务。它现在不能当规划者。目前只在 Linux 上用 2.191.6 版试过，对面是模拟的模型服务，还没有用真实账户跑过，Windows 和 macOS 也没有试过，请先试一个小任务。

- **安装。** 在画布上点「添加」，在 WorkBuddy 那一行点「安装」。执行的是 `npm install -g @tencent-ai/codebuddy-code`，大约 420 MB。它需要 Node.js 18.20.8 以上，电脑上没有的话 [BrainSwat 会自己带一份](#nodejs)。用官方安装脚本装的那种也能用，不需要 Node.js，更新要用原来的方式。
- **只有桌面应用不够。** 它自带的命令行接不了任务。BrainSwat 找到桌面应用时会说明，并让你再装一个命令行。
- **登录。** 在它的卡片上点「登录」，会打开一个终端窗口。第一次它会问是否信任当前文件夹，那是 BrainSwat 新建的空文件夹；再选站点（国内、国际或企业域名），在打开的网页里登录，卡片会自己更新。它在别的电脑上时，到那台电脑的一个空文件夹里执行 `codebuddy`。用 API Key 时不用登录：把 `CODEBUDDY_API_KEY` 写进 `~/.codebuddy/settings.json` 的 `env`，国内版再加 `CODEBUDDY_INTERNET_ENVIRONMENT`，值是 `internal`。
- **费用。** 任务用你 WorkBuddy 账户的 credits，不同模型的消耗不一样。它不报告还剩多少，卡片上只有任务用掉的 token；credits 用完时任务会停下来等你。
- **模型和推理强度。** 卡片上列出它提供的模型，以及所选模型支持的强度。
- **权限。** 它每次写文件、执行命令和联网之前都会先问，由 BrainSwat 按任务的权限和改动范围应答。「只读」时它只有查看和搜索的工具，你自己给它配的 MCP 服务也不加载；这一档只在 Linux 上测过，在别的系统上第一次用到时会先问你。其余几档里，它执行的命令没有沙箱，可能写到项目外，也能联网，所以第一次让它改代码时会先问你。
- **哪些内容会离开这台电脑。** 任务和它读到的代码会发给所选模型的服务。
- **做不到的。** 会话只能在原来的目录里接着用，所以重试时它会重新开始，并收到整个任务。它在任务里自己启动的子 Agent 也用 credits，但不在显示的用量里。

## Node.js

WorkBuddy 和 DeepSeek Harness 要靠 Node.js 运行。电脑上已经有合适的，就用你的，也装在你的 npm 目录里，和你自己执行 `npm install -g` 一样。

没有，或者版本太旧，点「安装」时 BrainSwat 会给它们配一份自己用的：

- **从哪来。** 从 nodejs.org 下载（大约 35 MB），核对官网公布的 SHA-256 校验值，对不上就不用。用的是 Node.js 24 的最新长期支持版，以后点「安装」或「更新」时会顺便换成更新的版本。
- **放在哪。** 都在运行 Agent 的那台电脑上，BrainSwat 自己的文件夹里：Windows 安装包装的在 `%LOCALAPPDATA%\BrainSwat\app\data\local_worker\tools\node`，用命令行装的在数据目录的 `local_worker/tools/node`，另外加入的电脑在 Worker 目录的 `tools/node`。用它装的 Agent 也在这里。
- **影响谁。** 只有这些 Agent 看得见它。不需要管理员权限，不改电脑的 PATH，也不动你自己的 Node.js 和 npm 目录。所以在你自己的终端里，`codebuddy` 和 `dsh` 这两个命令不能直接用；BrainSwat 要你在终端里登录时，会给出完整的命令。
- **Agent 执行的命令。** 项目里的命令先用电脑上的 Node.js，没有才用这一份。验收命令只用电脑上的：项目的测试需要 Node.js 时，还是要自己安装。
- **拿不到时。** 连不上 nodejs.org，或者官网没有适合这个系统的版本（比如 Alpine Linux），BrainSwat 会说明原因。这时自己安装 Node.js，再重启 BrainSwat。它会用 Windows 或 macOS 里设的代理，也认 `HTTPS_PROXY`。
- **删掉。** 卸载 Windows 安装包装的 BrainSwat 时，它和用它装的 Agent 一起删掉，不管数据留不留。用命令行装的，停下 BrainSwat 后删掉上面那个文件夹就行。

## DeepSeek Harness

DeepSeek Harness（`dsh`）不用 ACP：BrainSwat 直接运行它，和 Codex 一样。它能执行任务，也能当规划者。目前只在 Linux 上用 0.3.0-rc.4 版、在真实账号上跑过几个小任务，请先试一个小任务。

- **安装。** 在 BrainSwat 里点「安装」，或者自己执行 `npm install -g @deepseek-ai/dsh`。它需要 Node.js 24.22.3 或更新的 24，或者 26.13.1 以上，电脑上没有的话 [BrainSwat 会自己带一份](#nodejs)。
- **登录。** 在它的卡片上点「登录」，在打开的网页里登录 DeepSeek，或者添加一个 API Key。它在别的电脑上时，到那台电脑上执行 `dsh web`。在 BrainSwat 的运行环境里设 `DEEPSEEK_API_KEY` 也行。每次使用都从你的 DeepSeek 账户扣费。
- **余额。** 别的 Agent 在卡片上显示额度环，它显示账户余额；点开卡片能看到每种货币的金额和读取时间，也能重新读。低于 10 元（或 1.5 美元）时变色提醒，大约还够做几个任务，这个数是估的。余额用完后不再给它派新任务；充值后几分钟内读到新余额，它自己接着做，没有的话点「继续」。读取由它自己向 DeepSeek 查询，不调用模型，不花钱；登录和 Key 都留在它那里。你给它设了别的服务地址（`DEEPSEEK_BASE_URL`）时，BrainSwat 不查余额，也不显示。金额只在界面上显示，规划者只知道够用、不多还是用完了，问题报告里也没有。Claude Code 直接接 DeepSeek 官方地址时，同样显示余额：BrainSwat 用它设置里的 Key 只向 `api.deepseek.com` 查询。
- **模型和推理强度。** 卡片上有 `deepseek-flash` 和 `deepseek-v4-pro`，也可以自己填别的名字。强度有 off、low、high、max 四档。
- **沙箱。** 它限制命令能写哪里，不限制联网。在 Linux 电脑上，如果 BrainSwat 提示它没有可用的沙箱，请安装 `bubblewrap`。
- **哪些内容会离开这台电脑。** 任务和它读到的代码会发给 DeepSeek。这个工具还能上传整段会话记录；BrainSwat 启动它时每次都关掉这一项，你自己的设置不变。
- **做不到的。** 会话不能在终端里接着用。它在任务里自己启动的子 Agent 也花钱，但不在显示的用量里。

以前按 `dsh --profile acp` 添加的 Agent 照常能用。想换过来，就添加新的，再把旧的从画布拿掉。

## 要知道的限制

- **没有沙箱。** ACP Agent 用自己的工具直接读写磁盘，隔离程度取决于 Agent 自己的设置。它请求权限时，BrainSwat 按任务的改动范围应答；改了范围以外的文件时会告诉你。这是护栏，不是隔离。
- **代码会发给 Agent 配置的模型服务**，所以找到的 ACP Agent 要你添加以后才会接活。
- 额度用完时，审查这类只读任务不会自动转给 ACP Agent。你可以自己派给它。
- **推理强度看模型。** 卡片只列出所选模型支持的档位，换模型后会重新读取；没有档位的模型不显示这个选项。选「默认」时由 Agent 自己的配置决定，例如 OpenCode 配置里写在模型 `options` 下的 `reasoningEffort`。执行时发现档位不可用，任务会用默认强度继续，并在执行过程里说明。
- 没有额度数据。用量只有协议报告的部分，Agent 不报告时为空。
- 排查时在 Worker 上设置 `MA_ACP_RECORD=1`，每个会话的原始协议内容会写到 Worker 的本地目录下。设置文件里一个条目的字段见[命令和参数](../reference/cli.md#接入其他-acp-agent)。
