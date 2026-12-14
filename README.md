# DeepSeek Delegate

让 Codex 负责需求、权限和验收，把可独立完成的工作通过 OpenCode 交给 DeepSeek Flash。适用于批量修改、补测试、分析已脱敏的日志和整理技术文档。简单改动交给 Codex 直接处理。

**工作方式**　Codex 选取任务需要的文件，脚本将副本放入临时目录。Flash 可以在获准的副本上提出修改。脚本返回差异、候选文件和用量，由 Codex 审查后决定是否应用，并在真实项目中验证。

## 安装

需要 Python 3.10 或更新版本、Git、Codex 和 [OpenCode](https://opencode.ai/docs/) 2.5 系列或更新的 2.x 版本。运行脚本只依赖 Python 标准库。已在 Windows 和 OpenCode 2.5.1 上验证只读会话续接。

1. 在 OpenCode 中配置你自己的 DeepSeek 凭据。默认模型应能通过 `deepseek/deepseek-flash` 访问。预检要求显式配置 DeepSeek 官方地址 `https://api.deepseek.com` 或其 `/v1` 路径。请在本机使用安全的凭据管理方式，勿将密钥写入本仓库。
2. 在 PowerShell 7 中执行以下命令。默认技能目录为 `~/.codex/skills`，自定义安装请使用自己的 `CODEX_HOME`。
3. 重新载入 Codex 技能列表，或在新会话中输入 `$deepseek-delegate`。

```powershell
$codexHome = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $HOME '.codex' }
$skill = Join-Path $codexHome 'skills/deepseek-delegate'
git clone https://github.com/fei98/deepseek-delegate.git $skill
python -X utf8 -B "$skill/scripts/test_delegate.py" -v
```

如果已有同名技能，请先核对原目录及本地修改。Windows 下脚本按 npm 的默认全局安装位置查找 `@opencode/cli`，其他系统从 PATH 查找 `opencode`。非默认安装位置见 [binary()](scripts/delegate.py)。

## 第一次使用

在项目目录中，先做一次本地检查。这一步会检查 CLI、权限和模型可用性，不提交推理请求。

```powershell
$runner = Join-Path $skill 'scripts/delegate.py'
'检查本地协作环境。' | python -X utf8 -B $runner --check
```

在 Codex 中可以这样提出需求。

> $deepseek-delegate 请检查购物车的空订单结算逻辑，允许将已脱敏的结算函数和测试发送给 DeepSeek Flash。保持价格规则不变，补齐回归测试，由你审查改动并运行测试。

也可以手动调用脚本。下面的例子只发送一条合成请求。移除 `--check` 后会产生 API 用量。

```powershell
'请给出空购物车的三个边界用例。' | python -X utf8 -B $runner --topic cart --check
python -X utf8 -B $runner --status
```

| 参数 | 作用 |
| --- | --- |
| `--read 文件` | 给 Flash 读取指定 UTF-8 文本的权限 |
| `--write 文件` | 允许修改副本或新增指定文件，已有文件也会被读取 |
| `--topic 名称` | 在当前项目中续接同一任务。省略时单次独立运行 |
| `--fresh` | 与主题合用，忽略旧会话 |
| `--remember 名称` / `--memory 名称` | 分别用于本地保存摘要、选择本轮允许发送的摘要 |
| `--budget 数量` | 调用前的上下文估算上限，默认 262144 Token |
| `--status` | 在本机查看项目用量、会话和摘要名称 |

文件参数可以重复使用。不要同时把同一文件列为只读和可写。完整规则见 [技能说明](SKILL.md) 和 [上下文与用量](references/context.md)。

## 隐私与安全

- 真实委派会把任务说明、选中的记忆以及模型读取的文件内容发送给 DeepSeek。请在发送前人工检查并脱敏。脚本的规则检查和临时目录无法提供系统级沙箱隔离。
- 不要提供个人信息、真实用户数据、登录凭据、私钥、签名、生产配置或未获外发授权的代码。仅在可信的本地 OpenCode 环境中使用。
- 运行记录和本地摘要保存在项目目录之外。OpenCode 也可能保留会话。临时审查目录内可能有源码、报告和差异，请妥善管理。
- 默认限制模型使用命令行、网络工具和嵌套代理。脚本不自动回写、提交或推送项目。应用补丁前检查源文件是否发生变化。
- 用量依据 OpenCode 返回的事件统计。未报告的用量和调用中的费用可能超出预估，请以服务商账单为准。

## 许可

[MIT](LICENSE) · 独立社区项目，与 OpenAI、OpenCode 和 DeepSeek 没有官方隶属关系。
