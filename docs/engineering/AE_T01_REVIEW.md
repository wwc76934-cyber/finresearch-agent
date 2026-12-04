# AE‑T01 代码评审记录

实验分支为 `ae/03-native-tool-runtime`，父提交为 `48a17547c0e350b7f47e901a7e5210eb31f47686`。本文件所在提交是实验交付提交。原工程副本位于本次会话的可写范围之外，因此从其 Git 对象建立了当前工作区内的独立副本。源副本的索引对 HEAD 无差异。对照 HEAD 的 517 个受跟踪文件后，发现源副本的 `reports/eval/latest.json` 和 `reports/eval/summary_latest.json` 有本地变化。实验以指定提交为起点，原目录和原标签保持完整。

## 改造前的源码证据

以下符号均可在父提交中用 `git show 48a1754:<path>` 复查。

| 源码位置 | 现象 | 影响 |
| --- | --- | --- |
| `llm.py` 的 `BaseLLM.chat`、`OpenAICompatLLM.chat` | 网关接收一对 system/user 文本，读取 `message.content`。HTTP 和解析失败可收敛到 `text=None` | 无接口承载原生调用列表、调用 ID 或供应商能力不足 |
| `react_agent.py` 的 `SYSTEM`、`react`、`_transcript` | 从提示词 JSON 提取单个 `action` 和 `args`，靠 O 编号配对。非字典参数落成空字典。异常作为字符串送回模型 | 工具名称、参数类型和错误类别缺少统一契约 |
| `react_agent.py` 的 `react` 和 `baselines.py` 的 `b2_react` | 耗尽轮次无 final 时仍返回 `True`。模型调用失败返回 `False` 后，调用方进入确定性工具脚本 | 调用方很难区分真正作答、跑完循环及触发回退 |
| `tools.py` 的 `_call`、`call_with_recovery` | 对显式 `ToolError` 最多尝试三次。组合工具可发起多个底层调用 | 外层重试会放大调用。预算必须注明统计的是模型可见动作还是底层尝试 |
| `context.py` 的 `RunContext` 和证据构建方法 | 研究时点和快照绑定到服务，卡片摘要及文档摘录有长度上限 | 模型可见文本、证据卡、源记录需要可追溯到同一次调用 |
| `graph.py` 的 `finalize` 与 `tracing.py` 的 `Tracer.llm` | 运行行固定为 `done`，LLM Trace 用 `text is not None` 判断成功 | `content=null` 的正常工具调用会误计为模型失败，异常停止缺少业务结果标识 |

## 参考实现

| 参考 | 锁定源码与实际采用的设计 |
| --- | --- |
| Learn Claude Code s02 | 在 `448c75b` 的 `agents/s02_tool_use.py` 核对 `TOOL_HANDLERS` 和 `agent_loop`。采用固定注册表按名称分派，以及一次助手响应对应多个带 ID 的工具结果。 [锁定源码](https://github.com/shareAI-lab/learn-claude-code/blob/448c75bb596917ad196cc1fb7558f459c5c50fdd/agents/s02_tool_use.py) |
| OpenAI Agents SDK | 在 `2c98a7a` 核对 `FunctionTool`、`FuncSchema` 与 `Runner`。工具描述、Pydantic 模型、JSON Schema 和 handler 组成工具定义。可信上下文由服务端传给 handler。轮次限制和最终答复采用独立结果语义。 [FunctionTool](https://github.com/openai/openai-agents-python/blob/2c98a7a756b555cda601c986c1f00905b140f053/src/agents/tool.py) · [FuncSchema](https://github.com/openai/openai-agents-python/blob/2c98a7a756b555cda601c986c1f00905b140f053/src/agents/function_schema.py) · [Runner](https://github.com/openai/openai-agents-python/blob/2c98a7a756b555cda601c986c1f00905b140f053/src/agents/run.py) |
| ByteDance DeerFlow | 在 `95bc9a4` 核对异常反馈、调用配对和循环检测中间件。采用按调用 ID 记录结构化错误，以及请求与结果指纹。本阶段只记录重复，保留模型继续决策的机会。 [异常反馈](https://github.com/bytedance/deer-flow/blob/95bc9a402fbfef0218ce6f47cfc612864c31f8ea/backend/packages/harness/deerflow/agents/middlewares/tool_error_handling_middleware.py) · [调用配对](https://github.com/bytedance/deer-flow/blob/95bc9a402fbfef0218ce6f47cfc612864c31f8ea/backend/packages/harness/deerflow/agents/middlewares/dangling_tool_call_middleware.py) · [循环检测](https://github.com/bytedance/deer-flow/blob/95bc9a402fbfef0218ce6f47cfc612864c31f8ea/backend/packages/harness/deerflow/agents/middlewares/loop_detection_middleware.py) |
| Anthropic | 为六个工具写任务导向的描述，展示关键字段、证据编号和可纠正的错误。完整源记录保存在报告制品中。 [工具设计指南](https://www.anthropic.com/research/writing-tools-for-agents) |

## 执行链路

```mermaid
flowchart TD
    Entry["run_research · B2-Native"] --> Context["可信 RunContext 与快照"]
    Context --> Model["Chat Completions · messages 与 tools"]
    Model --> Decision{"助手响应"}
    Decision -->|调用批次| Budget{"剩余预算足够"}
    Decision -->|文本或模型异常| Final["校验最终答复或记录模型异常"]
    Budget -->|足够| Registry["注册表校验并分派"]
    Budget -->|不足| Skipped["按 ID 记录跳过结果"]
    Registry --> Service["现有六个 B2 工具和 PIT 服务"]
    Service --> Result["ToolResult 与源记录"]
    Result -->|逐 ID 加回对话| Model
    Result -->|终止错误或轮次上限| Outcome["RunOutcome"]
    Skipped --> Outcome
    Final --> Outcome
    Outcome --> Report["报告、Trace 和评测"]
```

1. `prepare` 按请求和数据模式生成快照，注入 ticker、时点与数据库服务。模型接口只收到六个业务工具及参数 schema。模型传入 ticker、`as_of` 或 `snapshot_id` 会触发多余字段校验。
2. Adapter 发送完整对话，解析文本与 `assistant.tool_calls`，保留 ID，按供应商 usage 或估算值记录 Token。供应商主动返回 legacy `function_call` 或明确拒绝工具请求时报告能力不足。模型和 provider/schema 相关错误留在 Trace。
3. 一轮内可接收多个调用。先校验整批是否超预算，再顺序处理。每个合法调用 ID 对应一个 `role=tool` 消息。拒绝整个批次时也生成逐 ID 的跳过结果。缺失 ID、重复 ID 等无效协议包直接报告模型协议错误。
4. 注册表校验 JSON、名称及参数。工具包装器只读取可信时点能看到的报告期和证据。原始指标、血缘输入 ID、公告元数据以及未裁剪的检索 chunk/parent 进入 `tool_artifacts`。可见文本沿用现有观测摘要，并补充证据编号和指标原值。证据卡的现有摘录规则保持有效。
5. 最终输出经 schema 检查并映射为报告。数值答案要能定位到同指标、期间、口径及数值相符的实际指标记录，模型产出的原始 final 仍可单独复查。工具来源可以通过 E 编号 → MetricRecord/文档片段 → 原始输入 ID 追溯。
6. 评测仍调用现有 `evaluate` 和 `task_passed`。Native 的运行失败额外受 `has_final_output` 门控。显式拒答是否完成业务任务由原有 Oracle 决定。

## 文件与职责

| 文件 | 关键对象 |
| --- | --- |
| `packages/agent_runtime/llm.py` | `NativeToolCall` 建立调用消息。 `NativeLLMResult` 保存文本、调用、错误和 usage 来源。 `chat_with_tools` 发送原生请求，`_native_calls` 校验协议包。原有 `chat` 保持原入口。 |
| `packages/agent_runtime/tool_registry.py` | `ToolArgs`、`PeriodArgs`、`SearchArgs` 生成 schema 并严格校验。 `ToolDefinition` 保存名称、handler 和可重试异常。 `ToolRegistry.validate/execute` 负责分派及错误分类。 `ToolResult` 序列化模型消息和结果指纹。 `_financial_tool` 接入现有业务和源记录。 |
| `packages/agent_runtime/react_agent.py` | `run_tool` 增加可选的源记录采集回调。 `react` 为专项对照提供观察事件，原有分支、返回值和确定性回退保留。 |
| `packages/agent_runtime/native_runtime.py` | `RunLimits` 定义轮次和调用预算。 `run_native` 管理消息、批次与停止原因。 `RunOutcome` 表示终止状态。 `_record_result` 写入配对、错误与重复观测。 `_final_output/_apply_final` 处理最终输出及报告映射。 |
| `packages/agent_runtime/baselines.py`、`graph.py` | `b2_native` 组装同一研究上下文、结果制品和报告，通过 `run_research` 显式选择。 `finalize` 持久化 Native 的失败状态。 |
| `packages/agent_runtime/agents/report.py` | `build_report` 增加显式摘要开关。Native 的模型轮次全部来自工具循环，避免额外摘要调用。 |
| `packages/evaluation_platform/tracing.py`、`runner.py` | Native Trace 支持显式模型调用状态和结构化细节。 `run_task` 据 Native 的终止契约判断可否进入完成态。 |
| `tests/test_native_tool_runtime.py` | HTTPX Mock、注册表输入验证、底层故障注入、原生入口、PIT 和持久化评测回归。 |
| `scripts/ae_t01_compare.py` | 冻结任务对子、能力探测、方法一致的计数、报告评分和 JSON 明细。Mock 与在线由独立模式输出。 |

## 故障与停止

| 触发场景 | 本次实现 |
| --- | --- |
| 未注册工具、非法 JSON、参数缺失、类型或章节非法、额外字段 | 当前请求计入模型工具预算，handler 跳过，逐 ID 返回可解释的校验错误 |
| 报告尚未披露、检索无证据 | `no_data`，模型可以提问其他工具或给出显式证据不足的拒答 |
| 报告期晚于可信时点，或下游返回未来证据 | 前者在分派前返回 `PIT_PERIOD_AFTER_AS_OF`。后者在模型和工具制品之前返回 `PIT_EVIDENCE_BLOCKED` 并以 `tool_error` 终止 |
| 临时性工具故障 | 底层 `ToolError` 保留原有最多三次尝试。耗尽后反馈 `transient_error`。模型自行发出的再次调用占用预算。单元测试注入三次异常，由下一轮新调用恢复 |
| 不可恢复的工具故障 | 结果为 `permanent_error`。整批永久失败直接终止。部分成功时可根据已经得到的证据继续 |
| 批次放不进预算 | `tool_budget`，该批的 handler 均跳过，已完成的旧批次结果可复查 |
| 调满轮次、缺少 final、模型服务异常 | 分别记为 `model_round_limit`、`no_final_output`、`model_error`。业务评测均无法通过 |
| 格式正确的回答或明确拒答 | 分别为 `completed`、`unanswerable`。 `has_final_output` 表示有完整答复，业务成功仍取决于评测 |

用户可见工具调用上限为 8，模型轮次上限为 9。校验失败的调用也消耗配额。批次被整体拒绝时，`tool_requests` 计入每个请求，`tool_calls` 只包含预算内已接纳的请求。预算已经用完时，最后仍允许发出一次或多次受轮次上限约束的 `tool_choice=none` 请求，每次模型响应均可终止运行。HTTP 使用现有客户端超时。工具是同步调用，执行时间取决于底层实现，运行时未实现硬取消或额外自动重试。

## 验证与专项实验

运行环境为 Python 3.11.16、pytest 9.2.0、SQLite 和冻结数据。新增专项测试 **34 通过**，覆盖 HTTPX 请求、批次 ID 配对、异常分型、六个真实工具 handler、预算边界、PIT 拦截、原始证据、恢复与存储状态。对本次涉及的五个模块执行 mypy，无类型错误。

全量 pytest 已分别在基线和实验副本运行。两者进入首个 FastAPI `TestClient` 用例时都在 Windows `asyncio` 的本地 socketpair 初始化阻塞。用只含一个 GET 路由的 FastAPI 应用独立复现，IPv4 与 IPv6 回环 TCP 均得到 `PermissionError 13`。中止这两次阻塞运行后，单独执行其余可运行的现有测试。13 个 API 路径用例留待可用回环套接字的环境运行。

| pytest 验证 | 基线 | 实验 |
| --- | ---: | ---: |
| 通过 | 157 | 191 |
| 项目既有跳过条件生效 | 6 | 6 |
| OTLP 回环网络失败 | 1 | 1 |
| 因 TestClient 回环阻塞而移出复跑集 | 13 | 13 |

失败用例均为 `test_spans_reach_an_otlp_http_endpoint`，两次均记录 `WinError 10013`。6 个跳过用例分别需要 PostgreSQL 配置和真实数据端点。

离线回归覆盖 7 个冻结集、每种架构 165 个任务、共 825 个前后配对。保留首次并发结果，以及使用同一份 SQLite 数据复制到独立库后的 8 个差异对子串行复跑。

| 架构 | 基线并发首跑 | 实验并发首跑 | 对差异对子串行复跑后的基线 / 实验 |
| --- | ---: | ---: | ---: |
| B0 | 12/165 | 12/165 | 12/165 / 12/165 |
| B1 | 1/165 | 1/165 | 1/165 / 1/165 |
| B2 | 82/165 | 82/165 | 82/165 / 82/165 |
| B3 | 115/165 | 114/165 | 115/165 / 115/165 |
| B4 | 161/165 | 159/165 | 161/165 / 161/165 |

B0 的 G007/G008 首跑遇到既有快照唯一约束冲突。B3 的 G002/K008 记录到 SQLite 锁冲突和共享字典遍历异常。B4 的 K019/K020 首跑缺少先前论点，同库并行 pytest 的论点清理可能干扰该场景。S003/S009 则只发生 Trap 命中的运行期 claim ID 变化。隔离复跑的 8 个对子结果一致。比较时剔除了运行时延及成本计量、轨迹计数、堆栈路径和动态 claim ID，825 对任务通过状态、错误分类和业务评分一致。原有 B0 在 X022–X026 两侧均出现 `StopIteration`，留在 Backlog。

专项实验的六个任务预先从冻结集选定。双方逐任务使用同一 strong 模型、同一数据快照、相同金融服务及最多 8 个模型可见工具动作和 9 轮工具循环。B2 保留其单轮单动作、上下文裁剪、传统计划/摘要调用及确定性回退。比较同时记录工具循环轮次、全运行模型调用、原有报告评分与要求实际 final 的评分。统计参数失败时用 Native schema 对 B2 的原动作作旁路校验。工具选择使用脚本中的任务可接受集合和调用级分母。有效空结果属于已成功执行的 handler。重复按规范化参数计数。常规 Trace 仍包含物理调用，专项实验以模型可见调用为单位。

### 原生调用 Trace 实测

冻结任务 `X012`，研究时点 `2025-12-31T15:00:00`，快照 `snap_202512311500_8b669f0b`。模型 transport 为 `mock-scripted`，金融工具使用真实冻结库。

| 顺序 | Trace 中的实际记录 |
| --- | --- |
| 模型第 1 轮，`tool_choice=auto` | 助手返回两个函数调用，`mock-statements → get_statements` 和 `mock-ratios → get_ratios`。两者参数均为 `{"period":"2025Q3"}`。 |
| 结果 `role=tool` | `tool_call_id=mock-statements`，`status=success`，证据 `E001…E013`。 `E003` 对应 `m_990001_net_profit_2025Q3`，源指标与输入 ID 在 `tool_artifacts.mock-statements`。 |
| 结果 `role=tool` | `tool_call_id=mock-ratios`，`status=success`，证据 `E014…E028`。原始比率和增长指标在 `tool_artifacts.mock-ratios`。 |
| 模型第 2 轮 | 完整消息包含第 1 轮助手批次与上述两条 tool 消息。final 返回 `can_answer=true`， `A1=49716291415.68` 元，引用 `E003`。 |
| 终止 | `completed`，2 模型轮、2 已接纳工具调用、`has_final_output=true`。冻结 Oracle 数值与引用评分均为 1，PIT 违规为 0。 |

| Mock X012 | B2 | B2-Native |
| --- | ---: | ---: |
| 工具选择准确率 | 50% | 50% |
| 参数校验失败、无效调用、重复调用 | 0% | 0% |
| 工具执行成功率 | 100% | 100% |
| 最终任务通过、引用有效、数值正确 | 100% | 100% |
| PIT 违规 | 0% | 0% |
| 模型轮次 / 工具请求 | 3 / 2 | 2 / 2 |
| Mock usage Token | 360 | 240 |
| 单样本端到端 P50/P95 | 145.89 ms | 85.08 ms |

脚本为两边固定调用报表和比率工具，第二项超出 X012 的最小工具需求。Token 来自每次固定返回的 Mock usage。单次本地计时和固定动作仅验证采集链路，真实模型成功率、成本和延迟分布仍无数据。

### 在线实验状态

在线模式执行到凭证预检并退出，记录 `status=not_run`。当前环境缺少可用的 OpenAI-compatible 凭证，配置的主机名解析也失败。实际发出的在线模型请求为 0，六个任务对子未运行。Prompt JSON + 严格参数校验的中间组仍待独立评审。架构入口暂在 Python 运行时和评测脚本，网站架构列表维持原状。

### 执行命令与产物

以下从对应基线或实验工作树执行，`python` 使用工程已有 Python 3.11.16 环境，离线回归设置 `LLM_OFFLINE=1` 和 `FINRESEARCH_DATA_MODE=offline_golden`。空数据库可按现有 `python scripts/bootstrap.py` 加载冻结快照。

```powershell
python -u -m pytest -v -ra -o faulthandler_timeout=60
python -u -m pytest -v -ra --ignore=tests/test_api_factor.py --ignore=tests/test_stream_api.py -k 'not test_theses_are_listed_by_the_api'
python -u -m pytest -q -ra tests/test_native_tool_runtime.py
python -m mypy packages/agent_runtime/llm.py packages/agent_runtime/native_runtime.py packages/agent_runtime/tool_registry.py packages/agent_runtime/agents/report.py packages/evaluation_platform/runner.py
python -u scripts/quick_offline.py B0,B1,B2,B3,B4 golden,chaos,lab,quant,multidoc,semantic,complex
python -u ../outputs/AE-T01/replay_offline.py
python -u scripts/ae_t01_compare.py --mode mock --out ../outputs/AE-T01/mock
python scripts/ae_t01_compare.py --mode online --env-file D:/AgentEngineering/finresearch-agent-engineering/.env --out ../outputs/AE-T01/online
```

- 单元与回归日志在 `../outputs/AE-T01/`，包含 `native-pytest.txt`、`mypy.txt`、前后两份 `*-pytest-nonapi.txt`、完整套件阻塞日志 `*-pytest-verbose.txt` 和 `testclient-diagnosis.txt`。
- 离线原始结果由命令写入 `reports/eval/quick_offline.json`，实测结果已归档到 `../outputs/AE-T01/baseline-offline.json` 与 `branch-offline.json`。同目录下有 `*-eval-direct.txt`、`*-serial-replay.json` 及 `offline-parity.json`。
- Mock 比较表和完整 Trace 在 `../outputs/AE-T01/mock/comparison.json`、`X012-B2.json`、`X012-B2-Native.json`。在线预检结果在 `../outputs/AE-T01/online/comparison.json`。

## 局限与评审决策

- 两条路径共享工具业务，但存在任务提示、结果封装、精确数值可见性、计数方式、最终数值映射和计划/摘要开销差异。小规模在线实验只能评价整套改动。建议下一阶段加 Prompt JSON + 同注册表/同结果输出的对照，再固定并行能力和冲洗缓存顺序。
- 全量工具对话随轮次增长。当前只治理轮次、调用数和单段摘要。评审可决定供应商专用上下文上限和裁剪策略。任何裁剪都要保留完整的 assistant/tool ID 配对。
- 自动应用 `strict`、统一模型传输重试、幂等缓存策略和同步硬取消均超出本轮范围。供应商可能接受 `tools` 并返回普通文本，在线能力探针要求观察到实际原生调用。
- 全量工具制品随文档命中增长。后续可根据保留期限、访问权限与报表 JSON 大小决定是否独立存储。模型输出的引用关系和工具边界校验可复核。Native 与 B2 一样不接入 Verifier。
- B2 的六个工具未显式覆盖因子回测、母公司报表和部分单季计算。在线对照应报告场景覆盖差距。已有 `faults.inject` 的后置证据注入仍能用于评估报告评分，与工具边界的 PIT 防护是两个不同实验环节。
- **Backlog** 原有 `RunContext.evidence_from_metric` 对 `kind="fact"` 生成新证据 ID。Native 的结果指纹剔除这个运行时编号，保留底层来源与内容。在独立变更中评估全局卡片去重对 B0–B4 的影响。
- **Backlog** 检查评测并发下的快照竞争写入、共享字典迭代、论点库隔离，以及 B0 对无候选证据的故障注入。保持冻结任务、Oracle 和通过标准，使用独立数据库补测。
