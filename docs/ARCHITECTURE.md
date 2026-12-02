# 架构与执行逻辑

> **Analog Copilot v1.0 概览**：**Analog Copilot v1.0** 是纯跨 Harness 的本地优先 MCP 控制面，公开 **24 个核心模拟/混合信号 MCP 工具**（`reference/agentstack-tools.json`）与 **28 个净室原创项目 Skills**（叠加 `.analog-copilot/` 与 `~/.analog-copilot/` 本地覆写，`skill_read` 默认单次返回全文，上限 32,000 字符）。快速安装与 Harness 接入见 [README](../README.md)，部署与运维见 [DEPLOYMENT](DEPLOYMENT.md)。

## 1. 三种状态不能合并

本系统区分 Agent 会话、执行作业和工程结论：

| 状态 | 示例 | 含义 |
|---|---|---|
| Agent 终态（DSH/Pi/Runtime） | `completed` | 这一轮对话结束，可能只是报告了失败 |
| Job `status` / Observation `execution_status` | `succeeded` | 工具完成并拿到可解释的结果 |
| Observation `verification_status` | `passed/failed/partial/not_evaluated` | 该结果是否满足声明的验收范围 |

Xcelium 可以退出 0，同时测试平台打印 `TEST_RESULT: FAIL`。此时执行成功而验证失败。Spectre 可以正常结束，但时间常数、摆幅等超标。物理流程完成但有 DRC/ERC findings，也不变成 clean。

## 2. Harness 负责推理，后端负责事实

DSH 使用 Cordis registry，Pi 使用 SDK customTools；两者经共享 client 和 Ajv 检查后调用 API。独立 AgentRuntime 依赖 Model/ToolExecutor 协议，自行维护预算、checkpoint、工具回执和子任务权限。Engine 再按完整 JSON Schema 校验，各入口复用同一 EDA 作业和工程判据。

EDA 后端拥有命令、作业身份、原始日志、波形、测量和验收。模型收到的是短 Observation；完整文件留在产物库。`artifact_read` 分段读取需要的内容。`design_save` 生成不可变 revision，数字工具接受 `source_ref`，因此无需每次把同一 RTL/TB 塞回模型上下文。

默认 EDA profile 不暴露通用 shell 和文件编辑工具。编写源文件通过 `design_save(kind=files)`，读取通过 `design_read/artifact_read`。这约束了默认工作路径；它不是对用户未来编写的恶意插件提供系统级隔离。

```mermaid
sequenceDiagram
  participant U as 用户
  participant H as 任意 Harness
  participant K as 知识库
  participant S as 设计版本库
  participant E as EDA执行器
  participant V as 原生工具
  U->>H: 接口、指标、工艺及证据要求
  H->>K: 按产品/版本/工艺检索
  K-->>H: 带引用的父块上下文
  H->>S: 保存规格、mental model、源码版本
  S-->>H: 内容SHA
  H->>E: source_ref + 约束 + 预期测试
  E->>V: 独立任务目录内执行
  V-->>E: 原始log / 波形 / 网表 / 报告
  E-->>H: execution + verification + metrics + artifacts
  alt 工程门槛未通过
    H->>S: 保存针对性修复的新版本
    H->>E: 仅重跑受影响阶段
  else 范围内通过
    H-->>U: 结论、job_id、证据层级和未运行项
  end
```

## 3. 状态与恢复

`state.sqlite3` 存储 runs/jobs/events；请求参数、输入哈希、起止时间、原始 Observation 和幂等键均持久化。后台计算线程与查询/控制线程分开，长物理任务不会占满取消/状态查询通道。

```mermaid
stateDiagram-v2
  [*] --> queued
  queued --> running
  queued --> cancel_requested
  running --> succeeded
  running --> failed
  running --> cancel_requested
  cancel_requested --> cancelled: 执行器确认停止
  cancel_requested --> succeeded: 已完成的竞争结果
  running --> interrupted: 失联或服务重启
  cancel_requested --> interrupted: 无法确认远端
  interrupted --> [*]: reconcile后显式新attempt
```

远端 supervisor 与 SSH 会话分离，记录 PID、进程启动标识、所属子进程和终止验证。取消只针对该任务所拥有的进程树；不能用“SSH 被关闭”代替“Spectre/Innovus 被停止”。本服务重启会把未完成作业标为 interrupted，保留远端目录；`job_reconcile` 查询原回执，可对原任务发送取消请求。

Workflow 在每个步骤执行前保存 receipt，在执行后保存门槛判断。`resume` 必须给同一个 run_id，且工作流定义和输入哈希必须一致。已通过步骤重用前重新校验产物哈希。unknown/interrupted 步骤先核对原远端状态，才允许显式新 attempt。模型输入有改动时创建新 run，避免把旧仿真当成新设计的证据。

Workflow JSON 可以是带回边的图（字段均可省略，省略时与原线性行为一致）：

| 步骤字段 | 含义 |
|---|---|
| `next` | 通过后的下一步；`"END"` 结束。省略时按文件顺序走到下一个非修复步骤 |
| `on_fail` | 门槛未通过时转到的修复步骤；省略则整个工作流停止。被 `on_fail` 指向的步骤只能经失败分支进入 |
| `max_visits` | 本步骤最多执行次数，默认 3；超过即以 `reason=attempt_cap` 停止 |
| `review` | 执行前需要人工批准；首次运行在此暂停（`awaiting_review`），用 `resume` 加 `approvals.<step>=true` 继续 |
| 参数 `$failure.*` | 修复步骤可引用上一次失败的 `step/summary/errors/verification_status/metrics` |

结构示意（工具名和参数是占位，实际要符合所选工具的 schema）：仿真失败 → 修复 → 回到仿真，最多 3 轮。

```json
{"steps": [
  {"id": "sim", "tool": "<simulate_tool>", "arguments": "$input.sim", "on_fail": "fix", "max_visits": 3},
  {"id": "report", "tool": "<save_tool>", "arguments": "$input.report", "review": "确认后保存"},
  {"id": "fix", "tool": "<repair_tool>", "arguments": {"reason": "$failure.summary"}, "next": "sim"}
]}
```

恢复时，已经触发过 `on_fail` 的失败访问作为证据回放，不会重跑；没有 `on_fail` 的失败步骤仍按原规则在恢复时重跑。语义参照 ChipStack 工作流 YAML 的条件边、回边和人工审阅节点，以及 ViraStack 每步最多 3 次尝试的上限；实现是独立代码。


SQLite 事务保证本实例的幂等提交，但它不是远端 EDA 的分布式 exactly-once 协议。失联仍可能有运行中的远端操作；本系统显式保留这个未知状态。

## 4. 替代 JedAI 的两条独立路径

**模型网关**实现 `/v1/models` 与 `/v1/chat/completions`，将 `eda-default` 映射到配置的具体模型。它透传工具调用和 SSE，单独记录 provider usage；调用前原子预留保守额度，结果未知时不虚构退款或成功。这个网关已经可以绕开原 JedAI 服务直接工作。

**知识路径**先按 project/product/version/process/category 过滤，再检索子块，合并父块并输出引用。默认 SQLite FTS5 BM25；请求方显式启用 FastEmbed 后才用本地 ONNX 生成向量，精确余弦检索与 BM25 通过 RRF 合并。父块保留可解释上下文，引用带 source、位置、内容哈希及索引代次。这个可选向量路径与 Wave 2 的默认 Skill 路由相互独立。

```mermaid
flowchart LR
  I[Markdown/HTML/CSV/text/PDF] --> IR[结构IR与来源]
  IR --> P[父块]
  P --> C[子块 + 重叠]
  C --> B[FTS5 BM25]
  C --> V[向量 + embedding identity]
  Q[问题 + 明确范围] --> F[先过滤适用集合]
  F --> B
  F --> V
  B --> R[RRF合并]
  V --> R
  R --> RR[可替换学习式 reranker]
  RR --> D[父块去重]
  D --> O[引用 + 上下文 + 索引代次]
```

向量 identity 包括 provider、model、维数和实际模型/分词器文件哈希。模型变化不会偷偷复用旧向量。更新/删除/reindex 有代次冲突检查；本地 ONNX cross-encoder 属于显式配置的知识检索增强。当前精确检索适合小知识库，生产 ANN、OCR/多模态图表和知识图谱未实现。

## 4.1 Skill 路由与阶段目录

`skill_search` 先做 Unicode 归一化和双语别名展开，再用项目内 BM25 索引对 28 个净室原创项目 Skills（及 `.analog-copilot/skills/`、`~/.analog-copilot/skills/` 覆写）的名称、描述、示例和别名排序。默认路径不创建 embedding、不加载 ONNX，也不把完整 Skill catalog 注入模型上下文；动态目录通过 `analog-copilot://skills/catalog` 按需读取，`skill_read` 默认单次返回完整 Markdown 正文（上限 32,000 字符，`truncated=false`）。项目规则通过 `eda_kb_search(scope="rules")` 与 `analog-copilot://rules/*` 读取，不通过 `skill_read` 冒充 Skill。（历史 DSH 阶段卡片插件已在 v1.0 移除。）

## 5. Skill / Tool / Agent / Workflow / Plugin

| 概念 | 本项目边界 |
|---|---|
| Skill | 人可修改的领域指令与资源入口；告诉 Agent 如何判断和选择操作，不直接充当验收证明 |
| Tool | 带 schema 的可执行合同；返回结构化 Observation，副作用与证据可追踪 |
| Agent | 任一 Harness 中持有上下文、选择工具并接收结果的推理实例；角色不等于一个可执行工具 |
| Workflow | 确定性阶段图、输入引用、门槛和恢复点；JSON 图不包含另一个隐蔽 LLM loop |
| Plugin | 版本化执行扩展和生命周期；后端管理 Python/进程插件，Harness adapters 负责装配 |

独立 Runtime 已实跑父子 Agent 的检索、RC 调参和交接；子任务权限只能收窄，树内顺序调度且共享总预算。它不是分布式协作平台。DSH 原生子 Agent/PTC 与 Pi 高级扩展仍需按目标另外验证。若拆 RTL 作者与 TB 作者，应只向 TB 作者提供冻结规格，将两者输出保存为不同 revision，再由验证角色调用 EDA。

## 6. MCP 与本地 API

执行 MCP：`http://127.0.0.1:18440/mcp/`；知识 MCP：`http://127.0.0.1:18440/api/aai/mcp/`。均使用本机 bearer token。stdio 入口为 `.venv/bin/edastack mcp`，它代理到唯一 HTTP 服务，不创建第二个状态库 owner。

长 EDA 调用返回 pending receipt，随后用 `job_status` 查询。执行 MCP 的参数可带 `_execution: {run_id,idempotency_key}`；例如恢复 Workflow 时必须传原 run_id。知识 MCP 只暴露两个检索工具，等待检索结果；超时明确报错并给 REST 结果位置，不返回它自身无法调用的 MCP 轮询工具。

本项目接口借用了少量已观察工具名和路径，但 `project_id`、状态结构及部分参数有意显式化。因此是可改造的语义兼容基础，不是未经验证的 JedAI/ChipStack 客户端无缝替身。

## 7. 模拟规划、拓扑库与视图捕获

`TopologyLibrary` 从 `configs/topologies/` 载入 **44 个 PDK 中立的 Schema v2 拓扑骨架**，并通过 `topology_search` 和 `topology_resolve` 暴露 skeleton、匹配分组、归一化尺寸与验证合同，覆盖放大器/偏置、电源/参考、比较器/时钟/RF、信号调理、高级放大器、数据转换、RF/PMU/传感器与 mixed-IO 八大类电路（开源发行版不包含任何绑定具体工艺的 snapshot 与 receipt）。

`schematic_draw` 在没有显式坐标时从端子连接推断差分对、电流镜、补偿网络、供电轨和 trunk routing。阶段控制器生成 `design_matching_contract`，将原理图 revision、匹配组、比例、电容阵列和敏感网络绑定到后续布局。VXL 读取同一合同，校验 saved OA、route summary、GDS、DRC/LVS/PEX 回执，再允许阶段前进。

受管 Virtuoso 路径按 profile 维护隔离 workspace、启动代次、进程身份和 publish receipt。`virtuoso_view_capture` 只读取保存的 OA view，在短生命周期 Xvfb 中尝试生成 schematic、symbol、layout 三张 PNG；没有可信 PNG 时使用绑定 OA/GDS 几何渲染，并要求显示进程、socket 和 cgroup 都完成收尾。

## 8. 历史移除项与延后边界

历史 Wave 2 / v1.3 的 `/dashboard` 与 `/dashboard/onboarding` Web UI（原 `V13-T1`、`V13-T4`）及历史 DSH 插件已在 Analog Copilot v1.0 移除，由纯跨 Harness MCP 网关与 `analog-copilot://*` 资源取代。通用 VXL grid-router closure 暂停在 `w2-saved-vxl-closure`，当前实现只承诺受控的匹配、布线和证据合同。
