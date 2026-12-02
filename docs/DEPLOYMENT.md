# 部署与运维指南（Analog Copilot v1.0）

**Analog Copilot v1.0** 是纯跨 Harness、PDK 无关的本地优先 MCP 控制面（`analog-copilot serve` + `analog-copilot harness attach`），公开 **24 个核心模拟/混合信号 MCP 工具**、**28 个净室原创项目 Skills** 与 **44 个 PDK 中立的 Schema v2 电路拓扑骨架**，支持 `.analog-copilot/` 与 `~/.analog-copilot/` 分层本地覆写。

控制面 API、持久化作业引擎、本地知识库（KB/KG）与 MCP 网关完全独立运行，不内置任何具体工艺 PDK，也不依赖任何商业软件即可启动并验证。Cadence Virtuoso / Spectre / Maestro / VXL 与 Siemens Calibre 均为可选站点适配器，使用用户自有安装、许可证、SSH 配置与本地 PDK 声明。

---

## 1. 安装与启动服务

需要 Linux 与 Python >= 3.11。

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e .

# 检查离线控制面状态（0 内置 PDK 下可正常启动）
analog-copilot status --offline

# 启动本机回环 MCP 与持久化作业服务（默认 127.0.0.1:18440）
analog-copilot serve
```

- API Token 在首次启动时自动生成到 `.runtime/api-token`（权限 `0600`），数据目录权限 `0700`。
- 可通过 `ANALOG_COPILOT_PORT`、`ANALOG_COPILOT_DATA`、`ANALOG_COPILOT_CONFIG` 隔离多个独立实例；同一数据目录仅允许单个服务持有锁。
- 也可直接运行 `scripts/start-service.sh` 启动服务。

### 1.1 安装实机 Cadence Virtuoso 底层桥接（连真机必需）

本仓库不内嵌第三方桥接源码。如需驱动实机 Cadence Virtuoso / Maestro / VXL 并解析原生 PSF 波形，请在同一个虚拟环境中安装上游开源桥接库 [Arcadia-1/virtuoso-bridge-lite](https://github.com/Arcadia-1/virtuoso-bridge-lite)（MIT 协议）：

```bash
# 方式 A：通过可选 extra 一键安装
pip install -e ".[virtuoso]"

# 方式 B：直接从上游 GitHub 安装
pip install "git+https://github.com/Arcadia-1/virtuoso-bridge-lite.git"
```

如果工作站已有本地源码检出，也可以不走 `pip`，直接在环境变量 `ANALOG_COPILOT_BRIDGE_SRC` 或未追踪的 `config.local.json` 中配置 `"bridge_src"` 指向其 `src` 目录。未安装桥接库时，控制面 MCP、28 个原生 Skills、44 个电路拓扑骨架、本地知识库（KB/KG）与离线审计均照常运行；调用实机 `virtuoso_*` 工具时会返回明确的安装指引而非未捕获异常。

---

## 2. 接入 AI Harness（MCP）

`analog-copilot harness attach` 仅写入命名空间隔离的 MCP 配置项，默认不改写 `AGENTS.md`、`GEMINI.md` 或 `CLAUDE.md`。

```bash
# Antigravity / Codex / Claude Code / OpenCode
analog-copilot harness attach antigravity --scope home --auth inline-loopback --token-file .runtime/api-token
analog-copilot harness attach codex       --scope home --auth inline-loopback --token-file .runtime/api-token
analog-copilot harness attach claude      --scope home --auth inline-loopback --token-file .runtime/api-token
analog-copilot harness attach opencode    --scope home --auth inline-loopback --token-file .runtime/api-token

# 诊断或卸载
analog-copilot harness doctor
analog-copilot harness detach <harness>
```

---

## 3. 本地站点与自带 PDK 配置（零 Git 冲突）

### 3.1 自带商业或自定义 PDK（`~/.analog-copilot/pdk/`）

1. 复制脱敏 Schema v2 模板到用户覆写目录：
   ```bash
   mkdir -p ~/.analog-copilot/pdk
   cp configs/pdk/foundry_example.json.example ~/.analog-copilot/pdk/my_process.json
   ```
2. 按站点实际路径填写 OA 库、layermap、pin/routing 层、Spectre 模型文件与 corner section、CDF 参数及 Calibre deck。
3. 验证加载状态：
   ```bash
   analog-copilot status --offline
   ```

### 3.2 使用 `bootstrap` 自动探测工作站与 PDK 草稿

`analog-copilot bootstrap`（或 `scripts/bootstrap-env`）可只读检查本机或指定 SSH 别名下的 EDA 工具与 PDK 路径，生成配置草稿而不执行 EDA 二进制或读取许可/加密文件：

```bash
analog-copilot bootstrap --scan-root /opt/eda --pdk-root /opt/pdk/my_process \
  --out-dir /tmp/bootstrap-local
analog-copilot bootstrap --ssh-alias eda-lab --scan-root /opt/eda \
  --pdk-root /opt/pdk/my_process --out-dir /tmp/bootstrap-remote
```

核对生成的 `config.bootstrap.json` 与 `pdk/<pdk_id>.json` 后，将站点配置放入未追踪的 `config.local.json`（或 `~/.analog-copilot/config.json`），将确认后的 PDK 放入 `~/.analog-copilot/pdk/`。

### 3.3 远端 SSH / 企业隧道与可选外部桥接

- **Mode A（`local`）**：直接部署在 Linux EDA 工作站本机，默认 `ssh_alias=""`。
- **Mode B（`ssh`）**：在本地 `config.local.json` 设置 `ssh_alias`、`remote_root`、`readonly_prefixes`、`default_pdk`，经本机 `/usr/bin/ssh` 调度远端 EDA 主机；如需挂载外部 Virtuoso 桥接源码，可配置 `bridge_src`（或环境变量 `ANALOG_COPILOT_BRIDGE_SRC`）。
- **Mode C（Tunnel）**：将 Analog Copilot 直接部署在企业内网 EDA 服务器（PDK 零出境），办公终端通过 `ssh -N -L 18440:127.0.0.1:18440 <eda-server>` 转发回环端口。

---

## 4. 可选本地 PDF / RAG 依赖

基础文本与 BM25 / 知识图谱检索（`analog-copilot kb`）无需任何向量模型。如需导入 PDF 手册或开启可选本地向量重排，安装 `rag` 扩展依赖：

```bash
pip install -e ".[rag]"
```

配置 `embedding_backend="fastembed"` / `reranker_backend="fastembed"` 时，首次拉取权重需允许下载；模型与索引代次绑定，切换模型后需重建索引。

---

## 5. 合规审计与离线自检

```bash
pip install -e ".[test]"
python scripts/ci_open_smoke.py --json
analog-copilot parity-check --check
analog-copilot compliance-check --check
python -m pytest -q
```

- `compliance-check --check` 扫描全部核心文件，阻断私密凭据、个人路径、站点指纹、商业模型与旧内部工程残留。
- 导出并冷启动验证干净发布树：
  ```bash
  analog-copilot compliance-check --json --export-clean-tree /tmp/analog-copilot-clean
  analog-copilot compliance-check --verify-stripped /tmp/analog-copilot-clean
  ```

---

## 6. 生命周期与隔离边界

- 停止服务前建议用 `analog-copilot status` 确认无活跃仿真/物理作业；若进程异常中断，重启后未完成作业自动保留为 `interrupted`，需经 `job_status` / `reconcile` 核实远端状态后再显式重跑。
- 备份 `.runtime/` 状态库时须保持 SQLite WAL 一致性（停机备份或使用 SQLite backup API）。
- 本服务定位为单用户回环控制面，不替代企业级多租户 IAM 或恶意代码 OS 沙箱。
