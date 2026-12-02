# Analog Copilot 启动卡

## Tier 0 — Hot Path

`workflow_stage` 顺序为 `schematic → pre_sim → layout → drc → lvs → pex → post_sim`。下方简式 `compose` 小于 200 B，固定端口为 `VINP`、`VINN`、`VOUT`、`IBIAS`、`VDD`、`VSS`。其他接口和下游续跑用 Tier 1 的完整 `compose`，会话状态与 `interaction_mode` 通过 `eda_state_card` 获取。

```json
{"op":"compose","stages":["schematic","pre_sim","layout","drc","lvs","pex","post_sim"],"lib":"WORK_LIB","cell":"opamp2","pdk":"<your_pdk>"}
```

只给当前阶段 `prepare` 传 `stage_options` 和最新 `expected_version`。按回执补字段，完整提交同名数组。`ready` 后用新版本 `advance`。恢复时读 `status`，遇到 `reconcile_required` 用 `reconcile` 查原任务回执。`plan_completed` 后取 `bundle`。

七阶段写操作由 `workflow_stage` 调度。表中标为独立的路径按实际注册的工具 schema 调用。

| 任务 | 结构化工具 | 常规会话拦截的 raw SKILL |
|---|---|---|
| 读状态、PDK、目录 | `eda_state_card` / `eda_kb_search` / `skill_search` | 任意 `eval` 或未知调用 |
| 原理图、symbol | `virtuoso_schematic_draw` | `dbCreate*`、`schCreate*`、`dbSave` |
| 仿真、优化、验证 | `virtuoso_maestro` / `analog_optimize` / `verification_*` | 原始 `mae*`、`axl*`、OCEAN 和 GUI 绘图 |
| 布局 | `virtuoso_vxl` | 原始 `lx*`、`_ani*` |
| DRC、LVS、PEX、后仿 | `virtuoso_pv` / `workflow_stage` | 任意 shell 或版图写入 |

- 一个 `<dut>_tb`。将 `VSS` 和电源回流接 `gnd!`，核对 Spectre 节点 `0`。反馈为 `VOUT → IPRB0 → VINN`，需要开环 AC 时加 `RFB` 和接地 `CFB`。
- 每个测试在 `tests[].vars` 成对设置 `RFB`/`CFB`。开环 AC 用 `1G`/`1`，闭环 DC、STB、Tran 用 `1`/`0`。逐测试读回有效值，避免全局同名变量遮蔽测试值。
- 前仿用 `abs(IDC("/<VSRC>/PLUS"))`，后仿用源名查 `<VSRC>:p` 或 `<VSRC>:1` 并取绝对值。冻结测量、条件和规格供前后仿 Gate 2 核验。
- Animate 无可用路由时跳过启动和轮询。受管布局用 VXL，检查保存修订的 `route_summary`。受管前仿需要原生 Maestro 回执。能力状态是入口选择依据，许可证、PDK、结果和签核另取回执。

Active Virtuoso: unprobed. Use the registered tool schema and verify the target before choosing an optional route.

## Tier 1 — Stage-On-Demand Pointers

只读当前阶段的原生技能。可先读 `analog-copilot://skills/catalog` 或按阶段调用 `skill_search(stage=...)`，再对命中条目用 `skill_read(name=...)` 一次读取全文（默认 `max_chars=32000`、`truncated=false`，无需分页循环；超大参考表才按需传 `offset`/`max_chars`）。设计/仿真/版图/PV 会话中严禁读取或 grep 服务端源码（`edastack/*.py`、`scripts/`、本地状态数据库 `state.sqlite3`），仅经 MCP schema、结构化诊断（`recommended_skills`）、`skill_read`、`eda_kb_search`/`eda_kb_read` 与 `analog-copilot://*` 资源排查，遇服务端缺陷直接回报 `job_id` 与报错。以实际工具 schema 和阶段回执为准。

| 阶段 | 精确查找键 | 使用条件 |
|---|---|---|
| `architecture_sizing` | `skill_read(name="opamp-compensation-sizing")`、`skill_read(name="gmid-device-characterization")`、`skill_read(name="bandgap-ldo-bias-design")` | 先查下方 `topology_library` 的拓扑键与 `analog-copilot://pdk/<pdk>`，再以 `analog_optimize` 收敛尺寸。 |
| `schematic` | `skill_read(name="analog-copilot")`（`resource="workflows/analog-closure.md"`）、`skill_read(name="schematic-cdf-pitfalls")`、`skill_read(name="schematic-layout-craftsmanship")`、`skill_read(name="schematic-connectivity-audit")` | 超 12–15 管优先层次化拆分子单元；核对器件 CDF、体端、紧凑排布与 `local_label_nets`、保存的 OA、`schCheck=0/0` 和 `auCdl`。 |
| `pre_sim` | `skill_read(name="analog-testbench-stimulus")`、`skill_read(name="maestro-measurement-formulas")`（附 `references/measurements.md`）、`skill_read(name="dcop-headroom-audit")` | 单测试台、`RFB`/`CFB` 逐测试设置、原生 `test_plan` 及同一测试点的 `tb_snapshot` 和 `pre_baseline`。 |
| `simulation_debug` | `skill_read(name="maestro-error-triage")`、`skill_read(name="spectre-convergence-debug")`、`skill_read(name="leakage-power-debug")` | 对失败作业查 `job_status` 与精确日志，区分网表、模型、收敛与 `gainMargin` 无穿越 `nil`。 |
| `pvt_mc_verification` | `skill_search(stage="pvt_mc_verification")` + `skill_read(name="analog-copilot")`（`resource="workflows/sizing-and-pvt.md"`） | 使用 `verification_pvt`、`verification_mc`、`verification_dcop`，严禁遗漏未跑工艺角。 |
| `layout` | `skill_search(stage="layout_matching_vxl")` | VXL 从已发布原理图生成，核对匹配、护环、金属 pin figure、保存修订的网络路由与 GDS。 |
| `drc` / `lvs` / `pex` / `post_sim` | `skill_search(stage="pv_pex_postsim")` + `skill_read(name="analog-copilot")` | 同版 GDS、`auCdl`、`pin_contract` 与通过的 LVS 回执绑定 DSPF 抽取和 `pre_vs_post` 对比。 |

在包含拓扑库的实例中，通过 `topology_search` / `topology_resolve` 检索 44 个 PDK 中立的 Schema v2 拓扑骨架（`configs/topologies/*.json`），例如 `OPAMP_2STG_MILLER`、`OTA_FC`、`OTA_TEL`、`FD_OPAMP_CMFB`、`BGR_REF`、`LDO_REG`、`COMP_DTAIL`、`RING_VCO` 等，并在目标 PDK 配置就绪后按工艺解析尺寸与器件映射。

二级 Miller 的尺寸、补偿和偏置起点见 `skill_read(name="opamp-compensation-sizing")` 与 `skill_read(name="analog-copilot")`（`resource="workflows/analog-closure.md"`）。

## Tier 2 — Cold Reference / Local KB & Catalog

仅为 Tier 0/1 未覆盖的 PDK、项目规则、用户文档或知识图谱继续检索：

1. 动态技能目录：读取 MCP 资源 `analog-copilot://skills/catalog`，或用 `skill_search(query="", stage=...)` 浏览按阶段分组的全部已安装技能（含 `.analog-copilot/skills/` 与 `~/.analog-copilot/skills/` 覆写）。
2. 本地知识库与规则：使用 `eda_kb_search(query=..., scope="all|user|graph|rules|pdk|vendor")` 检索，再对命中 ID 或 URI 调用 `eda_kb_read(id=..., offset=0, max_chars=2000)` 分页核验原文与出处。
3. 能力探针契约：本卡矩阵来自同一会话的固定 `getVersion` / `fboundp` 结构化查询，基线 raw SKILL 白名单拒绝直接调用。Calibre 需由调用方确认可执行文件、许可和当前工艺 deck 后传 `calibre_ready=True`。
