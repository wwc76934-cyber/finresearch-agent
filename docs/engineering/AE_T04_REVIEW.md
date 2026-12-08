# AE-T04 评审：Native Observation 的归档与受控回读

**结论：通过离线实验验收，建议独立评审，不建议合并或默认启用 C。** C 在已标注的长链压力场景中恢复了旧窗口丢掉的证据；短题无质量增益，尾部场景为了拿到信息多发了一轮模型请求。无真实供应商用量、真实长任务成功率和线上延迟数据。

## 1. 前置验收与版本

- 教学基线 `48a17547c0e350b7f47e901a7e5210eb31f47686`。
- 本地祖先链：T01 `6d18400` → T01 修复 `e1fefd2` → T02 `60dd984` → T03 实现 `6850efa` → T03 报告 `85eb62b`。
- **T03 验收通过：**原工作树干净，变更范围明确，独立复跑 T01–T03 专项 72 项通过；核对已有 150 条冻结回归记录，逐条与前代通过状态、业务评分和错误分类一致。T03 仍没有真实模型的收益证明，仅验收为后续实验基线。
- 严格从 `85eb62bf4a51d9f50d497146ebf2ea128d3ac036` 创建本地实验分支 `ae/06-context-compaction`；本报告和实现位于同一独立提交。核对差异用 `git diff 85eb62b..HEAD`。不改 B0–B4、PIT 服务、金融算子、冻结评测、Verifier，不推送或合并。

## 2. 现状审查：旧版两个运行时不能混为一谈

| 核查点 | 原始 B2 ReAct | T03 后的 B2-Native |
| --- | --- | --- |
| 原 Observation 文本 | [`react_agent.py` 的 Observation 和 `_transcript`](https://github.com/wwc76934-cyber/finresearch-agent/blob/48a17547c0e350b7f47e901a7e5210eb31f47686/packages/agent_runtime/react_agent.py#L52) 保存一次工具渲染出的完整字符串及证据引用，注意它不是数据库全部原件。 | 工具中间件已有结构化 artifact（指标、命中块、公告及 evidence），但工具渲染出的完整 `output.text` 在返回 `ToolResult` 时没有单独保留。 |
| `OBS_CHARS` 的作用 | 每次把观察正文放入文本 transcript 时取前 1,800 字符；历史过大再把最旧观察换成提示。 | `ToolRegistry.execute()` 先截 `output.text`，再附证据标签及精确数值；这不是单次模型请求的总预算。Native 循环一直保留合法的 assistant tool calls 和对应 tool results。 |
| 恢复与预算 | 没有注册回读工具；8,000 是 transcript 的启发式估算，不是完整模型窗口或强制停止。 | 无 `read_observation`；T03 网关仅在配置了模型窗口时，估算包含 messages、tools 和 tool choice 的请求，超限返回错误，不整理历史。 |
| 证据生命周期 | 保存 Observation → EvidenceCard 引用，能从相关观察生成结论，不提供本轮 Manifest。 | `_apply_final()` 使用工具收集的 PIT 合规证据进行 Native grounding，没有逐轮区分只出现 ID、给到模型细节、实际引用。Native 不经过 B4 Verifier；不能把 grounding 叫 verified。 |

本地 T03 原代码复查：`git show 85eb62b:packages/agent_runtime/native_runtime.py`（`run_native`、`_record_result`、`_apply_final`）、`tool_registry.py`（`ToolResult.message`、`ToolRegistry.execute`、`_financial_tool`）、`llm.py`（`chat_with_tools`）。

## 3. 实现、协议和权限

入口仍是 B2-Native（`run_research(request, "B2-Native")`），默认 `native_context_policy="A"`。B/C 使用请求级 `native_context_capacity` / `native_output_reserve` / `native_safety_margin`，同时尊重 T03 的模型级 `LLM_CONTEXT_LIMITS`，取更保守的组合。

| 策略 | 模型实际收到什么 |
| --- | --- |
| A | 原生历史和原工具目录；未配置模型窗口时不加 B/C 请求级控制。 |
| B | 完整请求过大才把最老且已发过的 tool result 正文换成无回读引用的窗口占位。保留最新一批结果，不删 assistant/tool 消息。 |
| C | 原文和已有结构化 artifact 保留在本次运行内。大结果先显示短预览与证据索引；预算压力再处理旧结果，重复结果可换成紧凑回执。正常的短结果也可携带限定回读引用，便于回取其底层原件。优先保留最近结果；新到的大结果预览仍带可回读引用。 |

执行链：**已存在的 Native Loop → Registry 执行 → ToolResult / Evidence Store → 复制消息并投影 tool.content → 按完整请求估算及预检 → 模型 → 回读或结束 → Manifest**。

- **原件与取值：**新增 `ToolResult.original_content` 保存截断前的工具渲染字符串；复用已留存的指标记录、文档块、公告和 EvidenceCard，不造新的财务值。归档回执有 run-local 随机 Observation ID、工具名、状态、简述、evidence IDs、回读引用与原因。不保存到长期 Memory；不承诺重启恢复。
- **读取边界：**`read_observation` 只接受 Observation ID、可选 evidence ID、offset、limit_chars（80–800）。凭同一 `RunContext`、Run ID、已发出的 ID、同一快照、证券范围和 as_of 重验来源；指标还验计算时点、可辨识的报告期，文档还验当前 PIT 服务可见性。指标值、单位、期间、证券、来源 ID 一起原样返回；文档按字符分页并保留出处。读取不接受文件路径；无证明的来源、非法字段、错证据引用均返回结构化错误。指定单条证据不会据此打开同一 Observation 的其他证券。
- **协议边界：**仅替换 `role=tool` 的 `content`；原 `assistant.tool_calls`、`tool_call_id`、同一批的所有结果及顺序不动。完整请求估算包括系统指令、用户目标、工具 schema、消息/参数/结果和输出配置。手段耗尽时在调用前返回 `CONTEXT_BUDGET_UNSATISFIABLE`；计为零网络尝试。不把启发式估算当精确 tokenizer 或硬计费。
- **可见与引用：**Manifest 分 collected、当前详细可见、仅回执、已隐藏、最终 cited；C 的 Native grounding 只允许引用曾发给模型的证据详情（不是仅有回执 ID），主问题数值仅接受主证券匹配的 MetricRecord。Native 的 `verified_evidence_ids=null`，不声称通过既有 Verifier。
- **留痕：**每轮记录压缩前后估算、窗口余量、归档原因、恢复结果和本地耗时。沿用 T03 实际 Usage 字段；B/C 的 Native dispatch trace 不记录整段原文或原始参数。原有研究报告的 tool artifacts 结构保留，不把它当模型可访问的读取接口。

## 4. 工业思路与改动范围

- [Learn Claude Code s08（锁定源码）](https://github.com/shareAI-lab/learn-claude-code/blob/448c75bb596917ad196cc1fb7558f459c5c50fdd/s08_context_compact/code.py) 与 [s15](https://github.com/shareAI-lab/learn-claude-code/blob/448c75bb596917ad196cc1fb7558f459c5c50fdd/s15_integrated_harness/README.md)：借鉴从低成本旧结果处理开始、在请求边界组装视图；不引入文件路径或生成式摘要。
- [DeerFlow Summarization/Durable Context（锁定）](https://github.com/bytedance/deer-flow/blob/95bc9a402fbfef0218ce6f47cfc612864c31f8ea/backend/docs/summarization.md)：借鉴压缩前保留可追踪的引用、保持工具消息组合法；没有移植它的 durable state、checkpoint 或摘要注入。
- [Anthropic 上下文工程](https://www.anthropic.com/research/effective-context-engineering-for-ai-agents)、[长任务 Harness](https://www.anthropic.com/research/effective-harnesses-for-long-running-agents)：借鉴分离可读工作状态和原件；本轮只做同一运行内恢复，不实现跨进程交接。
- [JetBrains Research：The Complexity Trap](https://kairos.jetbrains.com/research/publications/complexity-trap)：将廉价的 Observation Masking 作为对照；其编码任务结果不能直接外推到投研。[OpenAI Responses Compaction](https://developers.openai.com/api/docs/guides/compaction) 仅作参考；项目使用 Chat Completions 兼容网关，不用 Responses 特有的压缩对象。

| 文件 | 责任 |
| --- | --- |
| [observation_context.py](../../packages/agent_runtime/observation_context.py) | 原件引用、权限校验、分页、压缩投影与 Manifest。 |
| [native_runtime.py](../../packages/agent_runtime/native_runtime.py) | 原循环内接入预检、工具响应守恒、结构化停止和 C 出口 grounding。 |
| [tool_registry.py](../../packages/agent_runtime/tool_registry.py) / [state.py](../../packages/agent_runtime/state.py) | 复用契约和 Registry；保存原始工具渲染，声明可选运行策略及预算。 |
| [llm.py](../../packages/agent_runtime/llm.py) | 共用完整请求构造及 T03 网关的输出预留和用量分账。 |
| [ae_t04_compare.py](../../scripts/ae_t04_compare.py) / [test_observation_context.py](../../tests/test_observation_context.py) | 配对 Mock、真实工具短任务、归档/权限/故障测试。 |

## 5. 一次完整 Trace：大输出关键事实在尾部

| 轮次 | 模型输入估算（投影前 → 后） | 结果 |
| --- | ---: | --- |
| 1 | 743 → 743 | 调用 get_statements，获得原件及 E001；此时尚未发给模型。 |
| 2 | 1317 → 965 | 大型结果用回执替代，E001 只作为引用；同轮请求两个 read_observation（原文偏移 2550，及精确 E001 指标）。 |
| 3 | 1877 → 1525 | 两条工具响应跟各自 call ID 返回；E001 现在详细可见，最终引用 E001。 |

以下为同一运行的完整三轮 Context Manifest（仅有 ID 与元数据，不包含正文）：

```json
[
  {
    "run_id": "run_20261208164403_e04aa8",
    "snapshot_id": "snap_202511031500_2e97b484",
    "policy": "native-C-v1",
    "round": 1,
    "before_estimated_input_tokens": 743,
    "after_estimated_input_tokens": 743,
    "budget_input_limit": 2216,
    "output_reserve": 256,
    "safety_margin": 128,
    "stop_reason": null,
    "offloaded": {},
    "collected_evidence_ids": [],
    "visible_evidence_ids": [],
    "removed_detail_evidence_ids": [],
    "reference_only_evidence_ids": [],
    "restoration_events": [],
    "compaction_latency_ms": 0.326,
    "compaction_model_calls": 0,
    "summary_failure": null,
    "provider_usage": null,
    "api_attempts": 0,
    "cited_evidence_ids": [],
    "verified_evidence_ids": null
  },
  {
    "run_id": "run_20261208164403_e04aa8",
    "snapshot_id": "snap_202511031500_2e97b484",
    "policy": "native-C-v1",
    "round": 2,
    "before_estimated_input_tokens": 1317,
    "after_estimated_input_tokens": 965,
    "budget_input_limit": 2216,
    "output_reserve": 256,
    "safety_margin": 128,
    "stop_reason": null,
    "offloaded": {
      "obs_574aa4159dcf491d87d6c1d17e7bf45c": "large_result"
    },
    "collected_evidence_ids": [
      "E001"
    ],
    "visible_evidence_ids": [],
    "removed_detail_evidence_ids": [
      "E001"
    ],
    "reference_only_evidence_ids": [
      "E001"
    ],
    "restoration_events": [],
    "compaction_latency_ms": 0.589,
    "compaction_model_calls": 0,
    "summary_failure": null,
    "provider_usage": null,
    "api_attempts": 0,
    "cited_evidence_ids": [],
    "verified_evidence_ids": null,
    "requested_restorations": [
      {
        "status": "success",
        "latency_ms": 0.113,
        "evidence_ids": []
      },
      {
        "status": "success",
        "latency_ms": 0.074,
        "evidence_ids": [
          "E001"
        ]
      }
    ]
  },
  {
    "run_id": "run_20261208164403_e04aa8",
    "snapshot_id": "snap_202511031500_2e97b484",
    "policy": "native-C-v1",
    "round": 3,
    "before_estimated_input_tokens": 1877,
    "after_estimated_input_tokens": 1525,
    "budget_input_limit": 2216,
    "output_reserve": 256,
    "safety_margin": 128,
    "stop_reason": null,
    "offloaded": {
      "obs_574aa4159dcf491d87d6c1d17e7bf45c": "large_result"
    },
    "collected_evidence_ids": [
      "E001"
    ],
    "visible_evidence_ids": [
      "E001"
    ],
    "removed_detail_evidence_ids": [],
    "reference_only_evidence_ids": [],
    "restoration_events": [
      {
        "observation_id": "obs_574aa4159dcf491d87d6c1d17e7bf45c",
        "evidence_id": null,
        "offset": 2550,
        "status": "success",
        "chars": 623,
        "latency_ms": 0.04
      },
      {
        "observation_id": "obs_574aa4159dcf491d87d6c1d17e7bf45c",
        "evidence_id": "E001",
        "offset": 0,
        "status": "success",
        "chars": 351,
        "latency_ms": 0.028
      }
    ],
    "compaction_latency_ms": 0.731,
    "compaction_model_calls": 0,
    "summary_failure": null,
    "provider_usage": null,
    "api_attempts": 0,
    "cited_evidence_ids": [
      "E001"
    ],
    "verified_evidence_ids": null,
    "ever_visible_evidence_ids": [
      "E001"
    ]
  }
]
```

失败代表例：

- B 在早期证据窗口测试中能合法继续请求，但必要的详细证据已不可见且无法回读，正确给出无答案；不能把它误判为成功。
- 无法容纳的用户目标、受保护的最近工具批次：B/C 不删强约束、不删协议组，结构化停机。其他已通过的保守保护包括不允许只凭回执 ID 最终引用、当前批结果不因历史窗口被移除。
- 回读不存在或其他运行签发的 ID → `OBSERVATION_NOT_FOUND`；快照错、未来数据或证券超范围 → `OBSERVATION_SCOPE_DENIED`（缺证据原始归属时 `OBSERVATION_UNRECOVERABLE`）；偏移无效 → `OBSERVATION_RANGE_INVALID`。测试真实时间过滤与模拟变更快照，并验证原消息不变。
- 生成式摘要未启用，无摘要失败可测（`summary_failure=null`），不把“没启用”写成“摘要测试通过”。B/C 不增加摘要模型调用。

## 6. 真实运行记录

- **专项 89 项通过**：T01–T03 的 72 项及 T04 新增 17 项。
- **冻结回归 150/150 与 T03 一致**：重新运行同一冻结 golden 的 B0–B4 各 30 题，业务结果通过数仍为 0 / 0 / 16 / 16 / 28。同键逐条比较通过状态、错误分类和业务分数；排除 cost、trajectory、rubric。只写隔离数据库副本。
- **配对 Mock 72 局**：每个 A/B/C×情景各 6 次，先热身，轮换执行顺序；每个情景同一任务和快照，金融工具相同，C 的恢复入口是处理变量。“短”走原 B2-Native 业务入口及真实冻结数据工具；其余为合成压力，不算真实业务样本。RAG/PIT/金融算子不改。所有 API Usage 为空，观察的 Tokens 为估算。
- 模拟协议错误 **0/72**；观察到引用证据的 PIT 违规 **0/72**（含未产生引用的任务，不能替代独立 PIT 压力集）。C 恢复 18/18，其中 12 次带指标的恢复均保持原始数值、单位、期间、证券；其余 6 次为原文分页。三组均没有重复业务工具调用（Mock 没有脚本化重查，不证明生产会减少）。B/C 的两类上下文上限均记录，无线上 Token、费用、尾延迟结论。

| 情景 | A 通过 / 峰值 | B 通过 / 峰值 | C 通过 / 峰值 | A / B / C 端到端 P50、P95（ms） |
| --- | ---: | ---: | ---: | --- |
| 短任务 | 6/6 · 1401 | 6/6 · 1401 | 6/6 · 1699 | 38.5/39.9 · 39.6/40.4 · 41.2/133.0 |
| 早期证据需重读 | 6/6 · 3314 | 0/6 · 2345 | 6/6 · 2053 | 46.8/53.2 · 51.5/54.2 · 51.6/55.1 |
| 尾部证据 | 0/6 · 1057 | 0/6 · 1057 | 6/6 · 1521 | 34.7/35.3 · 36.1/36.6 · 37.7/39.8 |
| 预算安全停止 | 0/6 · 8187 | 6/6 · 未发请求 | 6/6 · 未发请求 | 43.4/45.7 · 40.5/41.0 · 41.2/131.0 |

峰值为传给脚本模型的请求估算；Manifest 预检还计入输出配置字段，因此可能略大。P95 只有 6 次本机重复，非生产尾延迟。 B/C 预算情景预检的最大估算分别为 7975 / 8229，两组均未调用模型；A 的现有未配置网关策略没有此约束。 C 的策略计算 P50 在 0.53–2.83 ms。C 在早期/尾部的回读执行 P50 分别为 0.105/0.087 ms，只是本机调用开销，未包括模型额外往返。

## 7. 取舍、已知局限与验收建议

1. 对短任务，C 多了一份 schema 和回读说明，不改变完成质量；对真正需要找回细节的长链，C 以额外往返换来可恢复性。尾部压力用例中 C 的峰值估计**比 A/B 高**，因为 A/B 实际上没有恢复信息。
2. 保留的是同进程、同次运行的原件，内存占用并没有被缩小；窗口只影响请求视图。回执也占预算，完全放不下就停。没有精确 tokenizer；不同供应商的 Chat Completions 协议、`max_tokens` 兼容性、推理内容处理与随机搜索策略尚需实测。
3. Mock 有固定可恢复线索，不证明真实模型主动选择合适的 Observation、ID 或原文偏移。未实现自动任务摘要、跨进程恢复和长期记忆。保留原有 Native 对语义未核验的可信边界。
4. 不建议默认替换 A。下一步先用独立标注的真实长投研任务、同一模型与快照评测证据漏召回 / 预算停止 / 累计 API Usage，再按场景启用 C。短任务先用 A，若只需要限流且不需要回读，再比较 B 的折衷。

复现（`isolated.sqlite` 必须是独立冻结副本）：

```powershell
$env:LLM_OFFLINE = '1'
$env:FINRESEARCH_DATA_MODE = 'offline_golden'
python -m pytest -q tests/test_observation_context.py tests/test_native_tool_runtime.py tests/test_domain_skills.py tests/test_debate_context.py
python scripts/ae_t04_compare.py --db-copy isolated.sqlite --out outputs/ae_t04_mock --repeats 6
git diff 85eb62b..HEAD --check
```
