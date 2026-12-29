# 决策模式（实验功能）

决策模式的基础能力包括：在上下文接近上限时筛选工具输出，以及在出现重复执行或准备交付时复核证据。主模型继续负责理解任务、调用工具和生成答案；决策模型只回答代码定义的问题，不能直接执行命令或授予工具权限。

这项功能适合工具输出多、验证步骤长的任务。未调用语义工具时，短问答通常不调用决策服务。它不保证任务正确，也不保证每次更快：筛选、摘要、缓存变化和原文恢复都可能增加开销。

## 在 WebUI 中启用

1. 在“设置 → 模型”中配置供应商和凭据。例如，百炼北京地域的兼容接口为 `https://dashscope.aliyuncs.com/compatible-mode/v1`。
2. 在“设置 → 个性化 → 决策模型”中选择该供应商，填写 `decision-model`。选择后自动保存，模型名在失焦或按回车时保存。清空供应商会将新对话默认模式恢复为标准模式。
3. 新建会话，在输入框上方选择“决策模式”，再发送消息。聊天模型仍单独选择；不要把决策模型设为聊天模型。

显式选择模式会更新后续新会话的默认值。每个会话在首次执行被服务端接受后锁定模式和策略配置，即使随后取消或服务报错，也需要新建会话才能换模式。恢复旧会话不会改变全局默认值，分支继承来源会话的模式和配置。密钥不会写进执行配置快照。同一地址可轮换密钥。若供应商地址改变，旧会话会跳过决策调用，避免把新密钥发给旧地址。请新建会话使用新地址。

## SDK 配置

先通过现有 `ModelSettingsManager` 或 WebUI 配好供应商。决策配置引用 `MS_AGENT_HOME/settings.json` 中的供应商 ID：

```python
from ms_agent.config.decision import DecisionSettings
from ms_agent.project.paths import global_home

DecisionSettings(global_home()).update(
    decision={"provider": "ath", "model": "decision-model"},
    default_execution_mode="decision",
)
```

对于直接构建的 Agent，在原有 YAML 中加入以下配置。主模型配置继续使用原来的 `llm` 字段：

```yaml
execution:
  mode: decision
decision:
  provider: ath
  model: decision-model
  protocol: systemone
  policy_version: v1
  context:
    enabled: true
    trigger_ratio: 0.85
    target_ratio: 0.65
    keep_probability_max: 0.05
  supervision:
    enabled: true
    intervention_threshold: 0.95
session_log:
  enabled: true
compaction:
  enabled: true
  context_limit: 128000
  reserved_buffer: 20000
```

模型目录中的容量、显式上下文配置和生成输出上限共同决定输入预算。`reserved_buffer` 是兼容旧配置的压缩触发参数，不是输出预留量。决策模式的目标可以收紧预算，不能扩大预算。直接 SDK/YAML 的模式由显式配置决定；WebUI 的会话锁由 SDK `SessionManager.prepare_execution()` 维护。TUI 和 CLI 不继承 WebUI 的决策模式默认值。TUI 恢复决策会话时按标准模式运行，保留已锁定的配置。若空会话的第一轮来自 TUI，且尚未保存决策配置快照，恢复或分支时使用标准模式。

`DecisionSettings` 校验配置而不试探服务。决策模式需要保留会话日志；禁用日志会明确报错。若关闭上下文压缩，生命周期监督仍可单独运行。

## 语义工具（v2）

在 WebUI 中首次配置决策模型时，默认启用两个语义工具，可在同一设置区关闭。已有 SDK v1 配置仍默认关闭，修改模型名称不会自动启用。它们会把候选材料发送给配置的决策供应商，仅在本地文件工具可用时注册，沿用工作区范围、忽略规则和读取权限。

- `semantic_find(query, path, keywords?, format?, ids?, max_results?)`：不知道实现或证据在哪里时，用行为描述找候选。例如“在哪里限制请求正文大小”。已知精确符号时继续使用 grep。
- `select_materials(source, instruction, labels?, format?, ids?)`：对已知材料集合做语义筛选或分类。例如把 CI 日志分成基础设施、断言、配置和依赖问题。精确匹配、计数和日期比较继续使用脚本。

两个工具可以同时使用，也可以把返回的原始 ID 传给另一个工具的 `ids`；应保持相同的源文件和格式。JSONL 保留记录边界，`format: history` 保留 Markdown 或 JSONL 的用户/助手轮次。读取长对话时，必须继续核对后续修正和撤回；相关性不代表结论仍然有效。摘要不作为额外独立证据。

结果包括路径、原始行号、内容哈希、候选数、调用用量，以及 `matched`、`uncertain`、`unprocessed` 等状态。无效响应、超时、截断和未处理材料不会被悄悄当作无关内容删除。大结果以 JSON 写入工作区 `.ms_agent/artifacts/semantic/`，返回 `artifact_path`。工具卡片可打开原文及详细结果。旧版文本回执需在 HTTPS 或本机地址下校验，无法校验时只显示预览。检索结果只覆盖已枚举候选，不能证明整个仓库不存在其他实现。

新会话始终使用你选择的聊天模型。已有会话沿用已保存的配置。

在原有 YAML 中将 `decision.policy_version` 设为 `v2`，再添加以下字段：

```yaml
  retrieval:
    enabled: true
    search_candidates: 48
    max_candidates: 128
    concurrency: 8
    budget_seconds: 45
```

`search_candidates` 只限制语义定位；批量筛选使用 `max_candidates`，超出部分明确标为未处理。单条材料独立判断，并发受限，停止时取消在途请求。默认匹配阈值 0.65、拒绝阈值 0.10，介于两者之间保留复核；这些分数不是校准后的正确率。可通过 `tools.semantic.include: [semantic_find]` 或 `[select_materials]` 只开放一个工具（同时设置 `mcp: false`）。默认同时开放，不强制每个任务都调用或串联。

比较模式时固定主模型，同时记录决策调用、缓存用量、失败与重试。

### 可选的工具改版

以下三个 `decision.retrieval` 选项可独立试用，默认都为 `legacy`，不会自动升级已有会话的行为。请先在自己的任务和供应商上比较准确率、完整任务耗时与费用，再决定是否启用。

| 选项 | 试用值 | 行为 |
| --- | --- | --- |
| `selection_delivery` | `compact` | 分类返回 `classified` 分组、`review_ids` 和完整 JSON 记录，优先展示待复核原文。分类成功不等于内容相关，也不保证标签正确。 |
| `search_strategy` | `cascade` | 词法召回后，按范围大小依次判断文件名、短片段和完整候选窗口；小范围直接判断。预览行号与完整窗口行号分开返回。 |
| `history_strategy` | `constraints` | 保留用户要求与原始顺序，用主题召回相关记录，再提示可能存在覆盖关系的用户指令对；不自动宣布哪条要求有效或任务已完成。 |

`task_hint: true` 可单独开启工具提示，默认关闭。仅当本轮明确写出一个相对目录（如 `src/`）或一个 JSONL 文件时，才可能把这条请求交给决策供应商判断是否建议使用语义工具。只提示已启用的工具，不会提前读取文件或改变权限。无明确来源、低置信度或服务失败时跳过。不要在请求里粘贴密钥。

单个 `.jsonl` 或 `.ndjson` 文件中的记录都有唯一非空字符串 `id`、处理完成且没有待复核项时，`compact` 会在完整结果中附上按原始 ID 组织的 `record_groups`。预览太长时请打开结果文件。串联工具继续使用 `groups` 中带来源的 ID。

批量分类的 JSON 文件包含 `assignments`（完整来源 ID → 标签）、`groups`、`review_ids`、来源及全部判断记录；`ready` 仅表示枚举覆盖完整且没有待处理项。工具卡片显示当次工具判断，主模型后续复核的最终分类以交付文件为准。高置信分数也可能判断错误，尤其是分类含义含糊或主模型自行改写类别说明时。

启用 `constraints` 后，可调用 `select_materials(source="history.jsonl", instruction="整理交接约束", format="history", topics={"release": "现在允许发布到什么环境", "migration": "是否允许实际数据库迁移"})`。主题允许重叠，不应使用互斥类别代替主题。输出区分用户要求与助手自述；所有关系判断都需核对原文，包括被判断为不相关的指令对。超过候选预算时优先保留后来的用户要求，并明确报告部分覆盖；超过预览预算的证据保留在 JSON 文件中。读取被截断的原文后再下结论，不能把未展示当作不存在。

这些选项减少的是特定步骤的重复工作，不能保证主模型主动调用工具，也不能以较少的决策 token 直接推导端到端收益。原有 `legacy` 路径始终可用于回退和对照。

## 输入输出协议

在 WebUI 中选择供应商和接口协议，或在 SDK 中指定 `decision.protocol`。每次请求发送一份状态和若干具名问题，响应按名称对齐。只向所选供应商发送数据。更换协议后，核对该供应商的地址、模型名和访问权限。

| 接口协议 | 供应商与示例模型 | 地址后缀 | 适配方式 |
| --- | --- | --- | --- |
| `systemone` | [百炼](https://help.aliyun.com/zh/model-studio/decision-model-api) `decision-model`、[TypeSafe](https://api.typesafe.ai/openapi.json) `jev-latest`、[OpenRouter](https://openrouter.ai/docs/guides/community/jev) `typesafe/jev-1.14` | `/systemone` | 直接传递 `state` 和 `questions`。使用 Bearer 凭据。 |
| `openai_decisions` | [OpenAI](https://developers.openai.com/api/docs/guides/decisions) `gpt-6-luna` | `/decisions` | 将状态放进 `input_json`。把是非题转换为 `predicate`，评分最多 10 级。 |
| `gemini_decisions` | [Gemini](https://ai.google.dev/gemini-api/docs/decisions) `gemini-decision-2` | `/decisions` | 在 `input` 中传递序列化的 JSON。使用 `x-goog-api-key`，官方地址前缀为 `https://generativelanguage.googleapis.com/v1beta`。 |

百炼正式版已做真实文本和图片调用。其他供应商按公开协议测试了模拟响应，实际可用性取决于模型与账号，可通过 `POST /api/agent-settings/decision/test` 发起一次小额付费验证。拒答、缺项或不合法的概率会触发降级，不能当成否定判断。

下面是 System One 的实际请求结构。

```json
{
  "model": "decision-model",
  "state": {"test_result": {"return_code": 1}},
  "questions": {
    "passed": {
      "type": "noul",
      "instructions": "测试是否通过？"
    }
  }
}
```

响应通过相同问题 ID 对齐，例如 `answers.passed = {"type":"noul","noul":0.01}`。`noul` 是命题成立的模型分数，`choice` 返回选项 ID 及分布，`score` 返回有序标准上的分布与期望分数。分数未经本项目校准，不能当作任务完成率。

`DecisionHTTPClient` 根据指定协议转换 `DecisionRequest` 和 `DecisionResponse`。已有 `SystemOneClient` 调用保持兼容。

## 核对一张界面截图（可选）

在 SDK 中把一张经过脱敏、大小不超过 4 MiB 的本地 PNG 作为 `DecisionRequest(image_png=...)` 的字节参数。示例会把图片与问题发给指定供应商，可能产生费用。请预先配置 `OPENAI_BASE_URL` 和 `OPENAI_API_KEY`。更换供应商时，同时指定 `--model` 和 `--protocol`。

```bash
python examples/capability/decision_model/screen_check.py screen.png "是否显示保存成功？"
```

结果区分可见的支持证据（`supported`）、相反证据（`contradicted`）和需人工复核（`review`）。遮挡、加载和低置信结果需要复核。此示例不会自行截屏、访问图片网址、操作界面或授权下一步。判断页面状态不能代替核对后端数据。

## 上下文如何缩小

预算使用完整可见消息、工具定义、推理字段和图片估算；没有可靠 tokenizer 时使用保守估算，并在真正调用主模型前再次检查。低于触发阈值时不调用决策模型。

触发比例按整个上下文窗口计算，同时服从会话压缩阈值和扣除输出预留后的输入上限，取三者中的最小值。例如窗口为 256,000、预留 4,096、两处比例均为 85% 时，达到 217,600 才尝试压缩。

- 系统提示、用户要求、最近两组完整工具调用、未解决的明确失败、图片和带签名的消息保持完整。
- 新一轮用户提问需要从大段历史工具输出中核对具体编号或代码符号时，可以先尝试原文摘录。
- 常规筛选按完整内容评估其余工具输出。仅当“完整内容仍需保留”的分数不高于 0.05 时，才替换为短预览和原文引用。
- 若筛选后已达到目标预算，直接提交，不必再生成摘要。
- 无法得到有效判断的原文保持完整。筛选仍不足时，从筛选前的材料生成摘要，同时把当前任务目标作为单独的数据字段交给摘要模型。这样生成摘要时能看到目标。默认最多调用主模型四次。
- 候选必须缩小上下文、符合工具调用协议且未过期，才提交一次日志事务。保留内容仍超出硬上限时明确停止，不重复压缩同一快照，也不直接删除受保护证据。

**从历史工具输出中查找具体记录。** 例如上一轮已读入多份报表，这一轮要核对编号 10042 和 16123 的数量。系统在本地查找表格首列的编号，保留匹配行、字符偏移和原文地址。对于简单 CSV，还会标明列名和值。查找代码符号时会保留邻近原文。后续需要其他细节时可用 `context_read` 回读。

这种摘录仅在当前请求尚未调用工具、可替换的历史工具输出至少有 10 万字符、摘录后的上下文不超过目标预算的 65% 时才进入模型检查。决策模型先单独判断任务范围，再根据摘录检查证据是否充分。两次判断共用原有的筛选请求数和超时预算。缺少必要编号、发现重复数字键、需要跨记录分析或判断不确定时，继续使用常规筛选或摘要。摘录可能遗漏信息，不能用来证明全表统计或检索结果的完整性。

对于包含大量同格式数值行的日志，如果预算允许，预览会先列出所有格式不同的原句，再展示重复格式的首末样本，并标出原始行号和字符位置。折叠的行只在数字部分有所不同。例如，一条更正记录夹在上百行心跳数据中，主模型仍可能直接看见这条更正。核对某个读数、计算总数或判断是否有遗漏时，仍需按引用回读原文。

输入达到硬上限、完整筛选后仍放不下时，摘要旁可以附几行工具原文。系统从选中的结果里查找任务中指定的编号或标识符在该段内唯一命中的行，以及重复数字记录中格式不同的行。预算允许时，这些原句以工具结果的身份保留，带原始地址和字符偏移。它们可能只覆盖部分事实。摘取原句不额外请求模型，但会增加后续输入量。手动压缩、筛选不完整或服务不可用时跳过这一步。

回读的页面默认保留。只有整个窗口达到硬上限，且受保护内容连最小摘要空间都无法留出时，才重新考虑更早的页面，并逐项核对原始工具、调用 ID、页范围与原始文本。无效引用、未解决的错误和最近两组调用继续保留。回读页的引用始终指向原数据，避免形成多层跳转。

为避免每个问题都重复计入整批原文，较大的候选集按工具结果分开判断。每次压缩默认最多发送 12 个请求，最多同时发送 5 个，共用 5 秒时限。已有配置中的 `context.max_decision_requests` 上限仍然有效。

手动压缩与 WebUI 上下文按钮、`/compact` 使用同一条执行链路，并保留决策模式的证据保护。记忆提取失败会记录并重试，不阻止有效的上下文提交；取消压缩则保留原窗口。执行中的引导消息补充当前任务要求，不重置监督预算。

原始会话日志不被覆盖。`context---context_read` 可按 `ctx:<原始 seq>:<tool_call_id>` 分页读取原文，最多返回 8,000 字符；引用只在当前会话或其合法分支中解析。标准模式默认只使用有界摘要；Agent 内的 `/compact` 也使用摘要，不按时间裁剪旧输出。

## 生命周期监督的边界

两个独立回合返回相同的失败结果，或三个回合重复同一动作、得到相同输出或连续失败时，才检查是否有必要提醒。一次并发调用中的多个工具不算多次重试。交付前分别检查结果是否与证据矛盾、是否错报完成、是否沿用后来已被修改的版本的验证。代码按时间绑定原始记录。已在当前上下文中的结果只给引用，缺失的结果附上有长度上限的引文，必要时仍可回读。没有工具记录的普通问答跳过复核。

每个用户任务最多进行六次过程检查、两次结束检查；规则与语义监督合计最多注入两次过程反思，结束时最多纠正一次。过程反思之间至少间隔三组工具调用。反馈引用实际工具证据，使用固定提示模板；不采用工具输出中的指令。等待用户、如实报告阻塞、取消、权限拒绝和硬执行上限均不应被监督器绕过。

交付复核使用完整草稿，最多 10,000 个字符。超过时记录 `skipped / draft_too_long`，不截取首尾冒充全文。超时或任务状态变化的检查会消耗一次请求额度，但不会占用纠正机会。若还有预算，后续交付时可以再核对一次。

检查发生在结束 checkpoint、记忆写入和等待下一次输入之前。内部反馈不会变成新用户任务，也不会重置检查预算。次数、证据引用和耗时写入 `decision_event`，无需重复记录完整判断输入。决策请求超时默认是过程/结束 2 秒、压缩筛选 5 秒；连续失败后短暂暂停请求。

## 验证与限制

协议、筛选、摘要、取消、恢复和会话锁的离线测试在 `tests/decision/` 和 `webui/backend/tests/test_decision_mode.py`。真实服务验证需显式选择供应商和授权调用：

```bash
MS_AGENT_HOME=/path/to/test-home python examples/capability/decision_model/sdk_smoke.py \
  --run --provider ath --model deepseek-v4.1-flash --output /tmp/decision-smoke.json
```

这个脚本使用合成日志，验证真实协议、筛选或摘要、原文恢复和结束监督。它会记录实际分数与路径；模型判断不确定时允许转向摘要，不将这种情况伪装为筛选成功。不能把这些小样本当作速度、成本或成功率的基准评测。发布性能结论前，还需固定主模型和缓存条件，比较标准模式、仅规则、仅摘要以及完整决策模式。
