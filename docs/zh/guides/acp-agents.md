# 接入 ACP Agent

支持 [Agent Client Protocol](https://agentclientprotocol.com)（ACP）的 Agent，按 ACP 接入就能当执行者用，不需要写命令模板。

**Agent 支持 ACP 时，一律按 ACP 接入，不要用「自定义命令模板」。** 让 Agent 帮你部署 BrainSwat 时，也把这一句告诉它。两种方式的区别：

| | ACP | 自定义命令模板 |
| --- | --- | --- |
| 返修 | 接着上一轮的会话，Agent 记得自己做过什么 | 每轮重新开始，整个任务重新发一遍 |
| 执行中的步骤 | Studio 里能看到 | 看不到，只有最后的输出 |
| 模型 | 能在卡片上选 | 写死在命令里 |
| 用量 | 有协议报告的 token 和费用 | 没有 |

## 已知的 ACP Agent

| Agent | 启动命令 | 状态 |
| --- | --- | --- |
| OpenCode | `opencode acp` | 已验证。`PATH` 里有 `opencode` 时自动列出，点一下即可启用 |
| DeepSeek Harness（dsh） | `dsh --profile acp` | 用 npm 装的 `@deepseek-ai/dsh` 在 `PATH` 里时自动列出，点一下即可启用。还没有完整跑过，启用后按下面第 4 步试一个小任务 |
| Cursor（Agent CLI） | `cursor-agent acp` | 用官方安装脚本装的 `cursor-agent` 在 `PATH` 里时自动列出。以前自动发现走的是命令模板，在 Windows 上用不了 |
| Grok Build（xAI） | `grok agent stdio` | 官方安装的 `grok` 在 `PATH` 里时自动列出。社区版 grok-cli 也叫 `grok`，不会被列出；官方的没被列出时，按下面的步骤手动添加 |
| WorkBuddy（CodeBuddy Code） | `codebuddy --acp` | 用 npm 装的 `@tencent-ai/codebuddy-code` 在 `PATH` 里时自动列出。WorkBuddy 桌面应用自带的精简版不支持 ACP |
| 其他 Agent | 见各自文档里的 ACP 启动命令 | 按下面的步骤手动添加 |

除 OpenCode 外，表里的 Agent 都还没在 BrainSwat 里完整跑过，启用后先按下面第 4 步试一个小任务。登录和计费都在各自的 CLI 里完成，BrainSwat 不需要也不保存它们的密钥：

- **DeepSeek Harness**：官方文档只给了在源码目录里运行的 `pnpm dsh --profile acp`；用 npm 全局安装了 `@deepseek-ai/dsh` 时，命令一般是 `dsh --profile acp`。用 DeepSeek 的 API 密钥按量计费。
- **Cursor**：先用 `cursor-agent login` 登录。
- **Grok Build**：先用 `grok login` 登录。BrainSwat 不加 `--always-approve`，它的权限请求由 BrainSwat 按任务范围应答。
- **WorkBuddy**：在运行 Worker 的环境里设 `CODEBUDDY_API_KEY`，国内版再设 `CODEBUDDY_INTERNET_ENVIRONMENT=internal`。它不提供模型选项，用它自己的默认模型；不要打开它的多任务模式。

## 添加步骤

自动列出的 Agent 在「节点中心 → Agent」里点「+ 启用」，再从第 3 步做起。没有列出的按下面全部步骤添加。

1. **先在终端试一次启动命令。** 在那台机器上，用运行 Worker 的同一个用户执行启动命令（例如 `dsh --profile acp`）。正常情况是什么都不打印，等着输入；按 Ctrl+C 退出。提示找不到命令时，换成完整路径。Studio 按空格拆分这条命令，引号不起作用，所以路径里不能有空格。
2. **在 Studio 里添加。** 打开「节点中心 → Agent」，选中这台机器，展开「添加其他 CLI（高级）」，填：
   - **Agent ID**：新起一个，例如 `local-dsh-1`；
   - **命令名**：例如 `dsh`；
   - **命令模板**：填启动命令，例如 `dsh --profile acp`，不用写 `{prompt_file}` 这类占位符；
   - 勾选「这条命令启动的是 ACP Agent」，点「添加到 …」。

   画布上会出现这个 Agent 的卡片。看不到勾选框时，先[升级](upgrade-and-backup.md)。
3. **连线。** 把卡片连到项目，再从 Brain 连到它（和其他执行者一样）。连线保存后就生效，不用再点什么。
4. **试一个小任务。** 派一个只改一两个文件的任务，确认它能做完、打回后接着原来的会话、卡片上的模型对。

## 从自定义命令模板换成 ACP

1. 按上面的步骤添加 ACP 执行者（DeepSeek Harness 自动列出时直接启用），**用一个新的 Agent ID**。不要在原来的 ID 上改类型：原来的卡片记的还是自定义 CLI，Studio 也会拦下并提示换一个 ID。
2. 在画布上给新卡片连上和旧卡片一样的线。
3. 新的试跑通过后，在「节点中心 → Agent」里点旧执行者的「移除」，再删掉画布上的旧卡片。也可以先留几天，两边对比。

## 要知道的限制

- **没有沙箱。** ACP Agent 用自己的工具直接读写磁盘，隔离程度取决于 Agent 自己的设置。Agent 请求权限时，BrainSwat 按任务的改动范围应答；验收时检查工作区里的改动有没有超出范围。这是护栏，不是隔离。
- **代码会发给 Agent 配置的模型服务**，所以自动发现的 ACP Agent 默认不启用，由你决定。
- 额度用完时自动转派不会把只读任务（审查、调研）转给 ACP 执行者；直接派给它的照常执行。
- 卡片上的推理强度对 ACP 执行者不起作用。
- 没有账号和额度数据。用量只有协议报告的部分，Agent 不报告时为空。
- 排查时在 Worker 上设置 `MA_ACP_RECORD=1`，每个会话的原始协议内容会写到 Worker 的本地目录下。执行者条目的字段见[命令和参数](../reference/cli.md#接入其他-acp-agent)。
