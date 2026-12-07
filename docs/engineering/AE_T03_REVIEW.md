# AE-T03 评审：Debate 上下文与 Token 账本

## 结论与版本

**建议进入独立代码评审，不建议合并或默认启用 C。** 本轮验证了计量分账、证据选择的可追溯性和受控故障下的行为；没有真实模型效果、API Token 节省或线上延迟结论。

- 教学基线：`48a17547c0e350b7f47e901a7e5210eb31f47686`。
- 开发前：`60dd984479f3d52ca189e5923945875f729f5eb6`（T02）。其祖先包含 T01 `6d18400` 和异常投影修复 `e1fefd2`。复跑 Native / Skill 专项 56 项通过；T02 验收口径是「可作为下一轮实验基线」，不是批准合并。
- 开发后（代码与实验脚本）：`6850efa6874fe43c52e61076ab80a1494d7f6e7a`。本报告用后续纯文档提交记录该 SHA，避免在 Git 对象中自引用。
- 分支：`ae/05-context-engineering`。原 B0–B4 配置、冻结题集、Oracle、RAG、金融算子、PIT 服务未改；默认仍为 A。

## 1. 源码审计证据

| 问题 | 修改前在 T02 提交看到的调用链 |
| --- | --- |
| `_downstream_context()` 真的发给模型吗？ | [graph.py](../../packages/agent_runtime/graph.py) 中它的返回值仅由 `_account()` 用于估算，随后伪造一个 model 为 `context` 的 Trace 项。该字符串没有传给 LLM。 |
| Context Isolation 改了哪些输入？ | 上游收集节点对共享历史的投影不同，`_downstream_context` 统计内容不同。Debate 独立序列化 question、claim views 和 `_catalog()`；Verifier Tier-2 独立序列化其批次内的 claim / evidence。这两个调用点不读取模拟 payload。不能由此推论整个项目所有节点的输入都相同；旧隔离实验的 API Token 结论需要成对复验。参见 [Debate](../../packages/agent_runtime/agents/debate.py)、[Verifier](../../packages/agent_runtime/agents/verifier.py)。 |
| 模拟与真实值哪里混算？ | `Tracer.llm` 把 `context` 与普通调用的 in/out 加到同一节点计数；`Tracer.totals`、`_used_tokens`、评测 `cost.tokens` 直接累加。全局 `llm_tokens` 排除了模拟项，但仍接纳成功请求的估算值。 |
| Usage 缺失和 T01 Native | 旧 chat 在缺字段时以内建估算补 in/out，且无来源字段；完整 usage 为 null 甚至可能触发异常。Native 知道 `provider/estimated`，但旧聚合没有按来源拆开，且部分 Usage 未进入显式字段。 |
| 证据丢在哪里？ | 旧 `_catalog(ctx, 40)` 先取字典前 40 项、再判断 PIT；Bear 的单独反证列表最多先扫描 80 项。之后才出现的重要证据无法进入提示。旧引用守门允许引用任何已存、PIT 安全的 ID，即使该调用没见过它。 |

## 2. 新 Token 统计口径

| 指标 | 定义 |
| --- | --- |
| `simulated_context_tokens` | 旧隔离实验构造的字符串估算。单列，不用于 API 用量或 CNY。 |
| `estimated_input_tokens` | 送往适配器前按 CJK/字符数和消息开销做的启发式估算，包含本地离线适配器及预检被拦的输入候选；不代表 API 发生。Native 估算包含工具 schema。 |
| `actual_input_tokens` / `actual_output_tokens` | 供应商分别明确报告的有效计数；无字段为 null，而不是零。部分计数进入已知小计。 |
| `cached_input_tokens` | 支持 `prompt_tokens_details.cached_tokens` / `prompt_cache_hit_tokens`；为输入的子集，不再加到输入总量。 |
| `provider_usage` | 有效非负整数计数，包括 provider total、reasoning 等嵌套字段。未上报则没有值。 |
| `api_attempts_without_full_usage` / `actual_total_tokens` | 缺整笔 Usage 的尝试次数（包括重试）；只在无缺失且输入输出已知时给累计真实总数。Cost 是已报告用量的估价下限，不是账单，未按缓存差异定价。 |

旧 `input_tokens/output_tokens`、`llm_tokens`、数据库 `total_tokens` 和评测 `cost.tokens` 继续提供历史口径，不重算历史结果。OpenTelemetry 的 `gen_ai.usage` 只记录观察到的供应商计数。A 故意保留旧任务预算判断；B/C 重规划使用已知 API 计数及缺报请求的输入估计，不把离线和模拟量当消费。B/C 的单次窗口预算与任务累计重规划预算不是一个指标。

按确切模型名可用 `LLM_CONTEXT_LIMITS` 设置 `capacity/output_reserve/safety_margin`；B/C Debate 再与请求级 `debate_context_capacity/debate_output_reserve/debate_safety_margin` 取保守值。可用输入为窗口减去输出预留及安全余量。网关在线调用前校验，配置时发送 `max_tokens`；A 的 Debate 不使用该窗口限制，以复现对照。此处不是精确 tokenizer，也不是保费或硬总量限额。

## 3. Context Builder 与边界

`node_debate → bull/bear/manager → debate_json → 生成最终负载 → 窗口预检 → LLM → tracer.llm → Context Manifest`。

- A 使用原目录与原 Context 策略。B 保持旧目录的顺序，只在统一输入预算下裁剪。C 使用同一预算，先按证券范围、`available_at`、查询快照标签、指标计算时点以及文档是否在 PIT 数据服务可见做检查，再根据问题、子任务和目标论断的内容选择。对于问题明确写出的 `YYYYQn`，剔除已知的不同报告期。
- 优先保留主证券明确要求的财务指标、目标论断的证据和定向反证；同一项相反数值都可以留在目录，风险段/Bear 来源用作额外保护信号。非必要证据按词与汉字二元组相关性排序，排除无重叠项和重复源；有用但超预算的条目记录原因。
- C 不重复发送反证正文，也不让证据不合规的 claim view 以文本形式绕过过滤。沿用单次预算，不做上下文压缩，不改写证据库。C 不带无逐条来源标记的历史 thesis 摘要。B/C 的新论断验收只允许当前目录中的 ID；A 保留旧行为。
- C 把 ID、证券、单位、报告期、来源、文档页码及可见时间随证据交给模型；缺失元数据为空，不用猜。全部已知关键证据装不下时，报告 `debate.context_gaps` 和 Trace 都标记缺失。固定非证据负载本身过大时，不发请求。
- Manifest 跟踪加载进适配器负载的 catalog ID；claim view 中的引用 ID 另记。API 是否真的尝试应看 `api_attempts` 和 Usage；Mock 写入的预估不冒充供应商计数。Manifest 不存提示、摘要或原始引文。

## 4. 文件与取舍

| 文件 | 改动 |
| --- | --- |
| `.env.example`、`state.py` | 模型窗口配置示例、实验选择及请求预算字段。 |
| `llm.py`、`graph.py` | 区分供应商计数与估算；普通及 Native 网关预算检查；新聚合与旧口径兼容。 |
| `context.py`、`debate_context.py`、`agents/debate.py` | 运行时证据来源记录、A/B/C 策略、Trace、调用接入和报告缺失提示。 |
| `evaluation_platform/tracing.py`、`evaluation_platform/evaluators.py` | 逐调用计数、新聚合字段，真实用量不再用传统估算补。 |
| `scripts/ae_t03_compare.py`、`tests/test_debate_context.py` | 冻结 DB 副本上的配对评测和用量、预算、证据故障断言。 |

研究参考：[Anthropic 上下文工程](https://www.anthropic.com/research/effective-context-engineering-for-ai-agents)、[Lost in the Middle](https://aclanthology.org/2024.tacl-1.9/)、[OpenAI Prompt Caching](https://developers.openai.com/api/docs/guides/prompt-caching)、[锁定的 Learn Claude Code s15](https://github.com/shareAI-lab/learn-claude-code/blob/448c75bb596917ad196cc1fb7558f459c5c50fdd/s15_integrated_harness/README.md)、[锁定的 DeerFlow 源码](https://github.com/bytedance/deer-flow/tree/95bc9a402fbfef0218ce6f47cfc612864c31f8ea)。借鉴的是在模型调用边界按需组装及记录本次负载；未引入持久压缩中间件，也未声称本改动提升缓存命中。

## 5. 实测 Manifest 与故障

下例来自 `test_paired_selection_and_manifest[C]` 的实际负载，候选 51 条。为控制篇幅只省略候选、过滤长列表中的重复项。

```json
{
  "run_id": "paired",
  "node": "bear",
  "stage": "bear_response",
  "policy_version": "debate-C-v1",
  "snapshot_id": "s1",
  "candidate_evidence_ids_sample": ["future", "foreign", "wrong_period", "wrong_snapshot", "noise00", "critical", "counter"],
  "loaded_evidence_ids": ["counter", "critical", "noise00"],
  "filtered_sample": {"future": "future_disclosure", "foreign": "out_of_scope_security", "wrong_period": "out_of_scope_period", "wrong_snapshot": "snapshot_mismatch", "noise01": "duplicate_source", "noise44": "no_task_overlap"},
  "budget": {"capacity": 1500, "output_reserve": 150, "safety_margin": 50},
  "estimated_input_tokens": 226,
  "module_token_estimates": {"system": 6, "evidence": 144, "new_counter_evidence": 55},
  "budget_triggered": false,
  "missing_required_evidence_ids": [],
  "missing_required_metrics": [],
  "provider_usage": null,
  "api_attempts": 0
}
```

- 固定外部标注 `critical/counter`：A 与 B 均加载 0/2，C 加载 2/2（关键证据覆盖 100%，反证 1/1）。A/B/C 启发式输入估算为 1974 / 1288 / 226。前 45 条重复/低价值项把两条相反财务证据挤出了旧目录。未来项三组均没加载；C 另排除跨证券、跨期、快照不符项。A/B 的旧目录不承诺后一类范围隔离。
- 失败用例：放大 `critical` 使它单独也装不进窗口，C 不会截断财务正文后假装完整。清单给出 `critical: input_budget`，`missing_required_evidence_ids=["critical"]`；预算小到连固定指令都放不下时，无适配器调用。Mock 网关分别覆盖 Usage 缺失、空对象、半缺失、完整和缓存/推理计数。

## 6. 评测实跑

- 专项：**72 通过**，其中 T01/T02 56 项、T03 16 项。
- B0–B4 与已有 T02 结果逐题比较：**150/150** 的通过状态、错误分类、业务评测子项一致。通过数仍为 **0、0、16、16、28**；比较排除 cost、trajectory、rubric 等非业务口径。冻结库只使用隔离副本。
- 三道开发题 G020、M001、G013，以同一冻结 DB 和每题同一快照轮换 A/B/C 的执行顺序，使用现有 `B4-no_router` 变体确保 Debate 不被默认路由跳过；未改变原架构。模型、工具、预算配置和题目固定。Offline 为模板路径；Mock 真的执行完整 Agent 图和 Debate 负载组装，但模型输出由脚本控制。支持率沿用原评测器，是**数值支持率**，不是语义蕴含判断。
- 在线预检：`NO_ENABLED_MODEL_CREDENTIALS`、`NO_INDEPENDENT_CASE_MANIFEST`。已知配置中 Key 为空且 Offline 开启。未发在线请求，真实输入、输出、累计 Tokens 均为 **null**。

| 指标 | A | B | C |
| --- | ---: | ---: | ---: |
| Mock 任务通过 | 2/3 | 2/3 | 2/3 |
| Offline 任务通过 | 2/3 | 2/3 | 2/3 |
| Mock 数值准确率（可评分任务） | 100% | 100% | 100% |
| Mock 引用数值支持率 | 100% | 100% | 100% |
| Mock PIT 违规率 | 0% | 0% | 0% |
| Mock 估算 Debate 输入 tokens / 任务 | 6575 | 6575 | 6934 |
| Mock 必要证据代理覆盖率 | 100.0% | 100.0% | 95.8% |
| Mock 定向反证保留率 | 100% | 100% | 100% |
| Mock 预算触发次数 / 3 题 | 0 | 0 | 2 |
| Mock 窗口拦截 | 0 | 0 | 0 |
| Mock P50 / P95 延迟（ms） | 718 / 2358 | 693 / 761 | 792 / 852 |
| Offline P50 / P95 延迟（ms） | 552 / 1822 | 530 / 653 | 597 / 710 |

在更接近真实调用链的 Mock 中，C 组没有提高任务通过率，反而平均多用约 359 个**估算**输入 Token；来源字段及目录形状有额外负担。M001 的 C 组一处论断引用证据未装入合规目录；G013 三组均未通过。合成故障中找回关键证据的收益不能外推到所有题。

注：预算触发计的是候选删除或调用被阻断。图级「必要证据代理」由各策略的当轮候选规则定义，不是固定 Oracle，不能直接比较；固定同一分母的覆盖率见上面的故障用例。延迟统计仅是本地 3 题描述值，有冷启动影响，不能推断线上延迟。

## 7. 局限与合并判断

1. 无独立集、真实模型、真实 Usage 或缓存命中率；不能宣称提质、节省实际 API Token 或降低成本。先约定独立任务与反证标注，用相同模型、投研数据快照和足够的重复次数比较 A/B/C。
2. 证据定向由词面、目标论断引用和可解释的风险信号驱动，并不识别任意语义冲突。报告期识别并非通用财务自然语言解析；公告报告期未知时保留未知。快照绑定验证使用当前 PIT 服务及证据的运行归属，不替代历史表可重放性的审计。
3. 当前设计只做整条证据裁剪、不做上下文摘要。某些场景缺少出处可证的历史 Thesis、或者候选本身未找到必要证据；不足应保留在报告里，不能靠模型补造。
4. A 与 B 对比主要用于预算，B 与 C 对比包含 C 所需的新增来源字段、过滤和证据序列化策略；它不是纯 reranker 消融。生产前要分开评估证据数量、字段开销和风险取舍。不同供应商的 `max_tokens` 兼容、精确 tokenizer 和独立长文本负载尚未验证。
5. **保留在独立分支，不推广到默认架构。** 先做独立样本真实 API、逐调用 Usage 和延迟尾部评测，再据此审查 C 是否值得启用。

复现命令（其中 `isolated.sqlite` 必须是隔离副本）：

```powershell
$env:LLM_OFFLINE = '1'
python -m pytest -q tests/test_debate_context.py tests/test_domain_skills.py tests/test_native_tool_runtime.py
python scripts/ae_t03_compare.py --mode mock --db-copy isolated.sqlite --out outputs/mock
python scripts/ae_t03_compare.py --mode offline --db-copy isolated.sqlite --out outputs/offline
python scripts/ae_t03_compare.py --mode online --db-copy isolated.sqlite --out outputs/online
git diff 60dd984..HEAD --check
```
