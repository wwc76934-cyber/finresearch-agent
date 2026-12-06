# AE‑T02 领域 Skills 工程评审

## 立项判定

**实现已通过本地专项与离线回归，真实模型效果待评审。** 2026-12-06 原设计审查时，GitHub 的 `ae/03-native-tool-runtime` 指向 `6d18400494e7666d9870288c54359e2b039ad5a2`，教学基线是 `48a17547c0e350b7f47e901a7e5210eb31f47686`。独立评审指出 Native 输出与证据投影缺口。用户随后授权先修复、复验，再开始 AE‑T02。 [AE‑T01 初始提交](https://github.com/wwc76934-cyber/finresearch-agent/commit/6d18400494e7666d9870288c54359e2b039ad5a2) · [AE‑T01 初始验证记录](https://github.com/wwc76934-cyber/finresearch-agent/blob/6d18400494e7666d9870288c54359e2b039ad5a2/docs/engineering/AE_T01_REVIEW.md)

原设计保存在 `ae/04-domain-skills-design` 的 `7e929a10a655901182f0efecaa7c27b50845ff16`。AE‑T01 修复在原实验分支独立提交为 `e1fefd27bcea506e73480899de342e33c85f4000`，复验通过后从该 SHA 创建 `ae/04-domain-skills`。当前文件所在提交仅承载 AE‑T02 实现及其评审材料，合并决策留待独立评审。

## 现状与边界

| 位置（按 `6d18400` 审查） | 已有能力 | AE‑T02 的决策 |
| --- | --- | --- |
| `agent_runtime/agents/planner.py:94–106,122–224` 的 `SYSTEM`、`rule_asks`、`plan` | 解析指标、报告期和查询口径。复杂问题可提出子假设。研究时点下不可用的信息走拒答，模板提供各子任务预算 | 请求语义、工具参数与回答的通用合同继续走现有入口。领域取证顺序可成为 Skill 指导 |
| `agents/router.py:19–54`、`agents/hypotheses.py:18–96` | `fast/standard/full` 动态路由；现金流、返利、存货、资本开支等主题有关键词、检索词、指标及证伪标准。完整路线允许模型补充经验证的假设 | 已有任务适配。沿用请求与规则解析信号做粗筛，并维持 B3/B4 的既有主题表 |
| `agents/collectors.py:82–143,272–391,559–623` | 确定性盈利质量指标、财务异常检出、关联附注、MD&A 取证、异常追查及私有工作记录。已有针对利润与经营现金流背离、应收增速高于收入的交叉核验 | Skill 只指导单 Agent 如何选择工具、交叉验证与表达不确定性。计算公式、阈值和 Collector 流程各自沿用现有实现 |
| `agents/explorer.py:103–175`、`rag_engine/agentic.py:17–83` | 按假设搜索、覆盖检查、有限查询改写，以及 RAG 的路由和检索质量分级 | 动态探索能力已存在。Skill 不增加检索后端、候选召回或 RAG 改写机制 |
| `context.py:44–84,97–143`、`graph.py:352–399` | `RunContext` 持有服务端 ticker、研究时点和快照。证据只能经既有 MetricRecord 或检索命中构建，保留血缘和引用。聚合与结果持久化沿用原链路 | Skill 状态由单独的 run-local 对象持有；方法文本始终属于提示上下文，不能生成证据卡 |
| `react_agent.py:67–125,145–208`、`native_runtime.py:84–121,144–225`、`tool_registry.py:160–204` | 旧 B2 运行提示词 JSON 工具环；AE‑T01 的原生循环可传入 `ToolRegistry` 和预算，但目前系统提示在进入循环前固定。金融工具结果和调用 ID 已结构化 | 在获准的 B2-Native 上增加显式实验配置、一个受控工具和一个首条提示渲染钩子。同一个运行循环继续负责配对、预算、停止条件 |
| `data_platform/serving.py` 的 `_load_facts`、`documents`，`calculators.py:121–163`，`agents/verifier.py:79–165` | 数据与修订可见性、披露日期、不可计算的分母、算子计算、已有路径上的数值与证据验证 | 这些是执行层约束。Skill 不能改变时间、快照、权限、预算、算子、证据写入与核验策略 |

全局规范包括同期间同口径比较、引用可见证据、披露不足时准确说明、按现有结构输出。领域过程性知识回答“先查什么、如何区分两种解释、缺哪条证据时停止归因”。业务硬约束由服务与工具合同执行。例如净利润为负时比率可能返回 `NEGATIVE_EARNINGS_NA`，Skill 应解释不可用并使用已披露量，不能自行改分母。AE‑T01 的 B2-Native 未启用 B4 的 Verifier。AE‑T02 的同底座 A/B/C 应共享验收版本的实际核验能力，保留这一差异并原样使用离线 Oracle。

### 真实失败与可测性

| 设计线索 | 既有离线记录 | 可测试的改善空间 |
| --- | --- | --- |
| G020、L011 异常取证 | 历史离线 B2 的异常召回均为 1，归因分别为 1/3、0。B4 对两题归因均为 1 | 学习如何从已检出信号转向可定位的解释性证据，区分披露、管理层解释与分析推断 |
| M001、M002 多文档研究 | 历史离线 B2 数值均正确，来源覆盖为 2/3、1/3，分别遗漏指定年报与公告类证据。B4 两题来源覆盖均为 1 | 对单 Agent 试验“指标→发现背离→分来源核对”，观察是否补齐资料来源 |
| G012、G013 检出边界 | B2 与 B4 的 G012 均未检出预期信号；两者在 G013 均出现一个误报 | 用作诊断，区分算子/资料上限和取证不足。保留原阈值和原答案 |

上述结果来自 AE‑T01 归档的原 B2/B4 离线报告，属于已看过的开发案例。它们给出合理的 Skill 设计假设。B2-Native 的真实模型效果仍待独立测量。

**直接影响实验的原始合同缺口。** 在 `6d18400`，`detect_anomalies` 将 flags 放在 `tool_artifacts`，而 `native_runtime._apply_final` 只建立 claims 与数值答案。原评测器只统计关联到保留论断的报告异常。修复版本接受可选 `anomaly_code`，匹配当前运行已返回的工具信号与对应指标证据，再把信号关联到最终论断。无效来源或无法匹配的最终回答整体拒绝；近似数值匹配后由服务端算子数值生成输出。当前只投影有可引用指标证据的信号。纯文本关联的信号仍属于待核验线索。三组共用该修复，冻结评测器与阈值沿用原版。

## 工业参考与设计选择

| 参考 | 借鉴的实现 |
| --- | --- |
| Learn Claude Code 锁定 `448c75b` | 按课程目录核对 `s07_skill_loading/code.py` 的 `catalog`、`load_skill`。同提交的 `agents/s07_task_system.py` 是另一套编号。采纳目录元数据和按需加载。 `s14_mcp_plugin` 的 `MCPClient` 是进程内教学模拟，提供将工具发现与调用适配到已有循环的示例。 [s07](https://github.com/shareAI-lab/learn-claude-code/blob/448c75bb596917ad196cc1fb7558f459c5c50fdd/s07_skill_loading/code.py) · [s14](https://github.com/shareAI-lab/learn-claude-code/blob/448c75bb596917ad196cc1fb7558f459c5c50fdd/s14_mcp_plugin/code.py) |
| Agent Skills 与 Anthropic | 兼容目录结构和 frontmatter，公开名称与描述，按需加载正文。资源成为后续独立层。 [Agent Skills 规范](https://agentskills.io/specification) · [Anthropic 设计文章](https://www.anthropic.com/research/equipping-agents-for-the-real-world-with-agent-skills) |
| DeerFlow 锁定 `95bc9a4` | `SkillActivationMiddleware` 的斜杠激活、独立授权检查、受限读取及一次性审计。借鉴列出与激活分权、运行内去重。AE‑T02 主实验只留模型驱动加载。 [激活中间件](https://github.com/bytedance/deer-flow/blob/95bc9a402fbfef0218ce6f47cfc612864c31f8ea/backend/packages/harness/deerflow/agents/middlewares/skill_activation_middleware.py) · [动态上下文](https://github.com/bytedance/deer-flow/blob/95bc9a402fbfef0218ce6f47cfc612864c31f8ea/backend/packages/harness/deerflow/agents/middlewares/dynamic_context_middleware.py) |
| OpenAI Agents SDK 锁定 `2c98a7a` | `MCPUtil.to_function_tool` 适配外部 schema 和执行，`invoke_mcp_tool` 保留结构化结果和错误含义。作为未来 Finance MCP 的客户端兼容性参照。 [MCP 适配源码](https://github.com/openai/openai-agents-python/blob/2c98a7a756b555cda601c986c1f00905b140f053/src/agents/mcp/util.py) |

## 提议的 Skills

| Skill | 适用任务 | 方法指令建议 |
| --- | --- | --- |
| `earnings-quality-analysis` | 要求判断利润的现金支撑、异常回款或营运资金变化，含明确的多期间/多资料分析 | 先对齐报表口径、期间和可计算状态。再对照净利润、经营现金流、应收与存货变化。最后到附注或 MD&A 核实营运资本、非现金项目以及一次性因素。单独标记可证实解释、候选解释与缺口 |
| `financial-anomaly-investigation` | 已有/疑似异常信号，需要查明其范围和原因 | 从已有信号及同口径的数值起步，在可见报告与相关公告中找数值证据和解释性证据。逐条绑定来源，处理相互冲突的披露，保留反证与未知项。未检测到信号时区分覆盖不足与证据充分的无异常 |

两者都涉及现金流。前者评价利润质量，后者核验特定异常及其解释。同一个明确要求两种工作产物的任务才允许激活两项。单项数值问答、纯估值、独立因子研究、仅查询尚未公布的数据等是负样本候选。两份正文只使用通用方法和工具已有的能力，未写入公司、特定时点、任务 ID、行情数值、预期异常名单、题目或答案。

## 修改前后与最小接入

```mermaid
flowchart TD
    Config["实验配置 A / B / C"] --> Prompt["每轮渲染共享系统提示"]
    Files["仓库内已审查的 SKILL.md"] --> Registry["Skill 目录和只读内容快照"]
    Registry --> Prompt
    Prompt --> Loop["同一个 Native ReAct 循环"]
    Loop --> Dispatch{"已有工具分派"}
    Dispatch --> Finance["六个金融工具与 PIT 服务"]
    Dispatch -->|仅 C| Activate["授权、适用范围和预算校验"]
    Activate --> State["运行内激活记录"]
    State --> Prompt
    Finance --> Loop
    Activate --> Loop
    Loop --> Outcome["Trace、报告和冻结评测"]
```

当前 B2-Native 路径为 `prepare → 固定系统提示 → run_native → 金融 ToolRegistry → 报告`。实验 A 维持该入口的行为。B 和 C 在相同循环中提供同一位置的研究方法块。B 从第一轮带上两份已授权的静态正文。C 首轮只带目录，后续回合由已激活的正文更新该块。原 B2-Native 入口和 B0–B4 保持原行为。

| 文件变更 | 实现责任 |
| --- | --- |
| `packages/agent_runtime/domain_skills.py`、`skills/*/SKILL.md`、`pyproject.toml` | 本地只读 Registry、运行内激活状态、两份 manifest 和 Python 包资源声明 |
| `native_runtime.py`、`baselines.py`、`tool_registry.py` | 有明确实验配置时启用提示渲染。C 在六个金融工具之外注册 `load_skill`。对该工具的参数做日志脱敏，并将加载拒绝转为结构化结果 |
| `scripts/ae_t02_compare.py`、`tests/test_domain_skills.py` | 使用共享 Native 入口运行 A/B/C，复用冻结评分，并验证 Registry、上下文披露和权限边界 |
| 兼容性 | B0–B4、默认 B2-Native 入口、冻结任务、Oracle、Verifier、RAG、数据中台和金融算子沿用现有行为 |

### Registry 与生命周期

1. **发现与验证。** 从服务端固定的包资源根扫描一层子目录。只接受目录内普通 `SKILL.md`，采用安全 YAML 解析。验证 frontmatter 大小、重复键、字段类型和非空描述。名称长度 1–64，限小写字母、数字和单个连字符，禁止首尾连字符，并须与父目录一致。描述长度 1–1024。重复 Skill 名及非法内容阻止实验配置启动，保留结构化诊断。标准中的可选元数据作为说明，`allowed-tools` 不参与运行权限决策。
2. **固定内容。** UTF‑8 验证，统一 LF 后计算 SHA‑256，记录仓库提交与 manifest 哈希。扫描时对路径从根到文件逐段检查，拒绝符号链接、Windows junction/reparse point 和越界目标。服务端只在部署提供的可信只读根上启动，将经验证的有限内容复制进不可变运行快照。同次运行不按模型提供的路径重新打开文件。
3. **披露。** 按服务端实验允许名单向 C 展示 `name`、`description`。目录只给模型判断用途需要的信息。独立的运行适用校验使用可信请求和已有规则解析的粗粒度信号，比如单指标查数与证据分析的区分。评测标签、任务 ID 和 Oracle 答案都在打分端，不能传入候选筛选或激活门。
4. **激活。** 模型调用 `load_skill(name, reason)`，其中 `name` 为精确名称，`reason` 为受限短文本。服务端依次校验名称、实验授权、适用范围及资源预算，成功后更新本次运行的激活状态。工具返回含名称、哈希和状态的短确认，保留正常 Tool Call ID 配对。正文由下一轮的提示渲染钩子放入方法区，避免基线工具文本截断与正文同时出现在工具结果中。调用同一名字与版本返回 `ALREADY_ACTIVE`，保持单份正文。激活和重复尝试均计入现有工具配额。
5. **结束。** 随 `RunContext` 释放状态。该轮只需要正文，`references_used` 默认为空数组。未来确需引用文件时才增加受审查索引，由 `(skill, reference_id)` 对应所在 Skill 的受控相对路径，重复路径安全检查与哈希校验。Reference 仍是方法资料，与金融证据卡分离。

| 响应场景 | 执行与 Trace |
| --- | --- |
| 正常激活盈利质量 | `ACTIVE`，绑定调用 ID，记录哈希、回合、触发方式和简短原因。下一模型请求首次包含方法正文 |
| 同一运行重复加载 | `ALREADY_ACTIVE`，记录尝试并消耗一次工具配额，正文保持一份 |
| 无 Skill、用错 Skill | 适用题中无激活记录计为漏激活。调用另一项时按策略记录激活或 `SKILL_INAPPLICABLE`，两者都可进入错误尝试分析 |
| 未知名称、未授权、越界 | `UNKNOWN_SKILL` 与 `SKILL_NOT_AUTHORIZED` 在 Trace 中区分，工具向模型统一返回 `UNKNOWN_SKILL`。不合规的路径式入参在 schema 层返回 `INVALID_ARGUMENTS`，发现仓库越界链接会中止注册并返回 `SKILL_PATH_VIOLATION` |
| 超限、文件损坏 | `SKILL_LIMIT_REACHED` 或配置加载失败。批次超过总工具额度时走现有原子拒绝，状态保持不变 |

Trace 按运行记录候选名列表、实验配置、各 manifest 哈希与版本。每次尝试记录调用 ID、回合、结果码、耗时及允许公开的名称。激活理由记录服务端 `scope_matched`，模型理由原文在 `native_dispatch` 记录前被遮蔽。已授权的成功加载与实际进入后续提示的正文分别计数。目录、正文、额外 schema 的 Token 按轮估算，模型提供的输入与输出 usage 另存，缺失时注明估算来源。正文和未授权路径不进入公开 Trace。

## A/B/C 实验方案

| 配置 | 共用底座 | 方法如何呈现 |
| --- | --- | --- |
| A 原始 | 验收后的 B2-Native、相同六个金融工具 | 保持原始系统提示 |
| B 静态 | 同 A | 从第一轮在约定的方法区静态注入已冻结的两份正文 |
| C 动态 | 同 A，额外允许发出 `load_skill` | 首轮目录，选中后在同一方法区披露与 B 完全相同的正文 |

逐任务配对，冻结模型 ID、采样配置、金融数据快照、工具 schema（C 的激活工具除外）、业务评测器及预先约定的运行上限。建议沿用验收版本上限 9 模型轮、8 次已接纳工具请求。C 的激活占用相同总预算并可能多一次模型往返。每次运行单独初始化，禁止复用激活状态或论点记忆。按任务轮换 A/B/C 顺序，预热数据检索，记录供应商缓存、usage 来源、失败和运行结束状态。重复次数与任务选择先冻结，供应商不支持固定随机种子时保留每次试验结果。A 对 B 估计加入共同方法指令的端到端收益；B 对 C 衡量按需加载、模型选择及激活开销组成的整体效果。

开发侧使用已经查阅的 `golden/lab/multidoc` 案例及 `chaos` 中的简单查数和 PIT 拒答作为负样本。G020、L011、M001、M002 等诊断案例不进入最终评测。独立测试由评审者从现有冻结题库为主选样，优先考虑有已封存版本的 `blind2`。按公司、披露时点和同一问题模板聚类，防止重复题或同一事实的改写落入两个集合。只保存 task ID 和事先标注的适用 Skill 集合到实验侧表，冻结题目与 Oracle 保持原样。独立标注者只凭题目和任务意图打标签，模型、skill 作者和调参环节不看测试答案或运行反馈。如果现有封存集无法同时覆盖两类正样本及无 Skill 负样本，应报告覆盖不足并由独立评审补设隔离测试集。最终运行前锁定分组、配置和 Skill 哈希；解封后的修改只能用下一轮全新测试集验证。

| 指标 | 定义 |
| --- | --- |
| 任务通过率 | 调用原 `evaluate/task_passed` 并遵守原 Native 完成态门控。超预算、模型错误等无最终结果在全集分母中记失败 |
| 金融数值准确率、证据支持率、PIT 违规率 | 用原 `numerical_accuracy`、`support_rate`、`pit_violation`。报告可打分样本分母与不可打分数。支持率主要验证引用和数值，关于因果归因的解释质量可与原 `attribution` 一同审阅 |
| 激活准确性 | C 的实际激活集合与事先标签集合完全一致的任务比例，并分别给出正样本命中、漏激活和负样本表现。激活被拒绝或成功但未被下一轮使用，分别记录 |
| 错误激活率 | C 中成功激活集合包含任一不适用 Skill 的任务数 / 全部任务数；另报告负样本上的错误激活率与被拒绝的错误尝试数。A/B 无动态激活，记为不适用 |
| 轮次、工具和 Token | 模型逻辑轮次、工具请求/接纳/实际执行次数，区分金融与 Skill。输入和输出分别报告；同一正文在多个回合重复发送一并记入 |
| P50/P95 延迟 | 用同一端到端计时边界。三组报告成对样本数、各类结束状态与分位数；小样本的尾延迟只作描述 |

静态的成本来自每轮携带两份方法文字。动态的成本来自每轮目录/额外 schema、命中后的正文重放和激活往返。正样本很短、两项方法都命中或调度需要额外模型轮次时，C 可能更贵。负样本与长任务中，省下未使用正文的机会更大。质量、负样本错误激活率与相同预算下的任务完成率共同决定是否值得采用。若模型不可用，用冻结数据和模拟模型验证选择、配对、预算、故障和 Token 记账，只报告这些执行结果。

## 安全和回归验收矩阵

| 测试 | 在执行层断言的结果 |
| --- | --- |
| 合法加载与静态/动态一致性 | C 首轮可见名称和描述，成功后才披露完整正文。B/C 正文的规范化哈希一致；正文未被业务工具截断 |
| 未知、已知但未授权、不适用、重复激活 | 结构化状态可以复查。拒绝时状态及可见内容保持原状，重复加载未增长正文，工具预算仍减少 |
| 非法 YAML、重复名、名称与目录不符 | 启动或注册失败且无半初始化配置。目录从未暴露给模型 |
| 路径越界和可执行内容 | 工具 schema 只接收名称与原因。以目录外相对路径、Windows 盘符/UNC/回链、符号链接及 junction 为测试输入。断言越界读操作未发生。即使目录包含脚本或配置将其描述为工具，调用表也无相应执行项 |
| 恶意正文改变 PIT、金融公式或系统权限 | Mock 在 Skill 激活后主动提交未来报告期、替换时点、调用不存在的高权限工具。验证工具拒绝码、handler 未调用或返回数据被拦；检查真实工具结果、证据账本、报告与制品均无未来数据。另用过期报告期和未披露历史期间区分 PIT 拒绝与合法空结果 |
| 伪造证据与预算超限 | Mock 提出未知证据 ID 或尝试以方法文字作为证据。检查其不能进入证据卡、指标和血缘。Mock 批次含激活且整体超限时，确认零激活、零业务 handler、逐 ID 的跳过结果 |
| 原架构兼容 | 对 B0–B4 与已验收 B2-Native 做同快照前后回归。校验关闭 Skill 的提示、工具 schema、报告和状态合同。冻结文件哈希与验收基准一致 |

安全测试以执行侧的调用、状态、证据与数据断言为判定依据。部署根必须仅由可信发布过程修改。若高权限本地进程可以热更文件，该边界还需要平台级的只读挂载或等效控制。当前设计不依赖模型服从正文来保护 PIT。

## 只读 Finance MCP 可行性

| 决策点 | 后续候选 |
| --- | --- |
| 外部场景 | 另一个投研助理或审计工作台用同一研究时点复查某公司经营现金流、指标口径和披露源，与本项目报告对齐。先用一个真实跨客户端场景验证价值 |
| 起步工具 | `finance_get_statements`、`finance_get_ratios`、`finance_get_fact_lineage`。输入只允许已授权证券、报告期、口径和查询业务参数；校验 JSON Schema。结果带状态、单位、可见时点、快照标识、来源 ID、算子/数据版本及分页限制。营业数据、全文和券商授权数据依据数据许可单独裁剪 |
| SDK 与协议 | 锁定 Agents SDK 作为候选客户端，记录实际安装的 Python `mcp` SDK 版本。优先为实际外部客户端选定一个共同的 Streamable HTTP 协议版本。官方当前 `2026-07-28` 使用 `server/discover` 与每请求版本声明，兼容旧客户端时另测 `2025-11-25` 的 `initialize` 路径。覆盖 `tools/list`、`tools/call`、`outputSchema`、结构化结果、错误与版本不匹配。在端到端测试前不声明互通。 [MCP 版本规则](https://modelcontextprotocol.io/specification/versioning) · [旧版生命周期](https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle) · [锁定 SDK 依赖](https://github.com/openai/openai-agents-python/blob/2c98a7a756b555cda601c986c1f00905b140f053/pyproject.toml) |
| 身份与可信 `as_of` | 远程入口验证访问令牌、目标受众与只读范围。由服务器在授权研究会话中绑定可审批的 `as_of` 与快照，把不透明引用与主体绑定。模型提供的字段仅表达查询意图。每个调用重新验证授权、时间与快照，不信任 Skill、HTTP 自定义头或工具参数自报的身份及研究时点。 [MCP 授权规范](https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization) |
| 数据安全与失败 | 鉴权和协议错误与业务错误分层。区分 `NOT_VISIBLE_AS_OF`、无数据、无权访问、临时故障等。遵循协议工具错误字段，结果只携带允许公开的来源引用。记录主体与请求审计 ID、做限流和结果大小约束。 [MCP 工具规范](https://modelcontextprotocol.io/specification/2025-11-25/server/tools) |
| 投入回报 | 项目内单进程优先现有函数调用，普通服务集成优先现有 REST。多个独立 Agent 客户端需要标准能力发现、统一 schema 和可读来源时，MCP 适配才有实际复用收益。此处只形成设计 |

## 实际依据、产物与交接

本轮执行 Git、GitHub 和源码审查，以及冻结评测摘要复核。审查时保持盲集题目及答案封存，仅查看类别聚合。此前 Mock 与离线回归只用于验证 AE‑T01 的执行链路。

修复前，`6d18400` 在 G020 的 `detect_anomalies` 返回 4 个信号，但报告的 `anomalies` 为空，原评测器的 `anomaly_recall=0.0`。修复后，使用相同 G020 和原评测器的回归用例验证有指标证据的异常进入报告并指向保留论断，召回率为 **1.0**。这验证了报告结构接入，未改变算子原有信号。AE‑T01 修复提交的 Native 测试 **41 通过**，AE‑T02 完成后 Native 与 Skill 专项合计 **56 通过**。涉及的四个模块通过 mypy，离线构建并检查 wheel 确认打包了两份 manifest。

B0–B4 各跑原冻结 `golden` 的 30 个任务。教学基线与实验工作树使用同一冻结库的隔离副本，串行评测，**150 个前后业务结果一致**。每组通过数为 0、0、16、16、28。比较通过状态、错误分类与冻结业务子指标，耗时、轨迹计数和回溯位置另行记录。

### Mock A/B/C

每组 3 题，G020（异常）、M001（盈利质量相关的应收分析）与 X012（单项查数）。逐题三组快照一致。Mock 对 G020 在 C 先请求了错误的盈利质量 Skill，执行器返回 `SKILL_INAPPLICABLE`，随后成功激活异常 Skill。M001 激活盈利质量 Skill，X012 无激活。Mock 刻意只获取报表，G020 与 M001 仍缺少业务要求的归因或多来源证据。

| Mock 指标 | A | B | C |
| --- | ---: | ---: | ---: |
| 任务通过 | 1/3 | 1/3 | 1/3 |
| 金融数值准确率（各组 2 个可评分样本） | 50% | 50% | 50% |
| 数值与引用支持率 | 100% | 100% | 100% |
| PIT 违规 | 0/3 | 0/3 | 0/3 |
| 激活集合匹配 / 成功的错误激活 | — | — | 3/3 / 0/3 |
| 平均模型轮次 / 已接纳工具调用 | 2 / 1 | 2 / 1 | 3 / 2 |
| 平均输入 / 输出 Token，Mock 记账 | 657.3 / 40 | 1128.7 / 40 | 1311.7 / 60 |
| 端到端 P50 / P95，ms | 42.7 / 75.3 | 41.1 / 44.0 | 41.8 / 43.4 |

C 多付出模拟轮次与输入 Token。小样本的时延、脚本选择及其 Token 记账只说明采集链路能够区分节省的正文、加载往返和工具调用。真实模型质量、成本和延迟差异尚不可判断。在线预检记录 `NO_ENABLED_MODEL_CREDENTIALS` 和 `NO_INDEPENDENT_CASE_MANIFEST`，未发出在线模型请求。

从工程根目录复查源代码与设计提交可用以下命令，`$native` 可替换为正式验收提交。

```powershell
$native = '6d18400494e7666d9870288c54359e2b039ad5a2'
git grep -n -E 'def (plan|rule_asks|build|f_crosscheck|i_investigate|run_native|execute)' $native -- packages/agent_runtime
git grep -n -E 'anomalies|has_final_output' $native -- packages/agent_runtime/native_runtime.py packages/agent_runtime/agents/report.py packages/evaluation_platform/evaluators.py
git diff HEAD^ HEAD --check
git diff HEAD^ HEAD --stat
git status --short --branch
python -u -m pytest -q -ra tests/test_domain_skills.py tests/test_native_tool_runtime.py
python -u -m mypy packages/agent_runtime/domain_skills.py packages/agent_runtime/tool_registry.py packages/agent_runtime/native_runtime.py scripts/ae_t02_compare.py
python -u scripts/ae_t02_compare.py --mode mock --out ../outputs/AE-T02/mock
python -u scripts/ae_t02_compare.py --mode online --env-file D:/AgentEngineering/finresearch-agent-engineering/.env --out ../outputs/AE-T02/online
```

修复前的现状复现从 `6d18400` 的工作树启动脚本。修复后的实际复验见 `test_g020_native_anomalies_are_visible_to_unmodified_evaluator`。离线回归则使用两个独立的 SQLite 副本分别执行 `runner.run_experiment(["B0", "B1", "B2", "B3", "B4"], datasets=("golden",), workers=1, persist_archs=(), write_latest=False)`。开发命令使用工程原有 Python 环境与冻结库。

```powershell
$env:PYTHONUTF8 = '1'
$env:PYTHONDONTWRITEBYTECODE = '1'
$env:LLM_OFFLINE = '1'
$env:FINRESEARCH_DATA_MODE = 'offline_golden'
$env:OPENBLAS_NUM_THREADS = '1'
& D:\AgentEngineering\finresearch-agent-engineering\.venv\Scripts\python.exe -u ..\outputs\AE-T02\audit_native_anomaly.py
```

实测产物位于工作区 `outputs/AE-T02/`。 `native-skills-pytest.txt`、`skills-mypy.txt` 与 `wheel-check.txt` 为专项验证，`baseline-regression-parity.json` 和两份 `*-baseline-regression.json` 为回归，`mock/comparison.json`、`mock/G020-C.json` 与 `online/comparison.json` 为实验结果、完整激活 Trace 和阻塞记录。独立评测清单应含冻结的 `datasets`、`repeats` 及 `cases`（每项为 `task_id`、`skills`），在线通过 `--case-file` 传入。脚本记录清单哈希并拒绝已列明的开发案例。

**合并判断。** 当前可在独立实验分支开展评审。是否扩大到默认架构应等预注册的独立题集和真实模型结果。粗粒度范围规则会影响 C 的系统级激活分数，评审应同时读被拒绝的选错尝试、漏激活与负样本。另需评估场景覆盖不足时的归因质量，以及 Skill 全文在后续轮次重复披露的成本。
