# Analog Copilot

<p align="center">
  <a href="README.md">English</a> &nbsp;|&nbsp; 简体中文
</p>

面向 **Cadence Virtuoso** 的开源 **模拟芯片 AI Harness 底座（MCP）** —— 用确定性的本地工程底座兜住 EDA 流程衔接、私有 PDK 只读归档、人机撞锁防护与长任务持久化，让 AI 把全部精力聚焦在电路架构、物理直觉与指标折中上。

```bash
# 克隆仓库并在本地虚拟环境中安装
git clone https://github.com/wsunskyr/analog-copilot.git
cd analog-copilot
python3 -m venv .venv && source .venv/bin/activate
pip install -e .

# 启动本地回环 MCP 服务并挂接 AI 宿主
analog-copilot serve
analog-copilot harness attach <client> --scope home --auth inline-loopback --token-file .runtime/api-token
```

> **需要 Linux 与 Python >= 3.11。** 在 RHEL/Rocky 等 EDA 服务器上，如果 `PATH` 默认的 `python3` 版本较旧，建议使用 `python3.12 -m venv .venv` 或 [`uv`](https://docs.astral.sh/uv/)（`uv venv --python 3.12 --seed .venv`）创建独立虚拟环境后再安装。
>
> **Cadence Virtuoso 底层桥接依赖：** 实机驱动 Virtuoso / Maestro / VXL 需要外部开源桥接库 [virtuoso-bridge](https://github.com/Arcadia-1/virtuoso-bridge-lite)（MIT 协议，本仓库不内嵌其源码）。可通过 `pip install -e ".[virtuoso]"`（或 `pip install "git+https://github.com/Arcadia-1/virtuoso-bridge-lite.git"`，或在环境变量 `ANALOG_COPILOT_BRIDGE_SRC` 中指向已有源码目录）进行安装。

## 核心优势

- **零入侵环境与 PDK 自动归档**：自动探测本机或远程 **Cadence Virtuoso** 环境与私有工艺库，将层映射、模型角和验证规则只读梳理归档，不污染原库，也不向云端上传任何代工厂资产。
- **人机同库安全共存**：桌面有头界面与后台无头批处理池并行共存；检测到工程师正在前台改图或撞上 `.cdslck` 文件锁时，后台作业自动分流至安全沙箱副本执行，绝不覆盖手工修改。
- **长任务抗超时、抗断连、抗失忆**：将耗时仿真统计与物理验证脱离对话进程异步执行，状态与加密物理回执实时落盘持久化，断连重连或上下文压缩后均可原地续接，从机制上杜绝编造结果。
- **全流程柔性切入与昼夜模式热切**：打通原理图、前仿优化、版图与物理签核闭环，既可从零起跑也可中途接管；白天在关键决策处弹出确认卡由人拍板，夜间无需重启服务即可一条命令热切为自治模式连夜跑完。
- **开放跨端、本地可定制、经验可沉淀**：一条命令接入任意支持 MCP 的 AI 编程宿主，不劫持订阅也不篡改全局规则；支持在 `~/.analog-copilot/` 下按个人或企业规范自由扩展私有 PDK、领域技能、优化器与本地知识库，持续沉淀可复用设计经验，让黑盒试错走向白盒调优。

## 常用命令

```bash
analog-copilot status --offline      # 检查本地底座状态与已加载的 PDK 配置
analog-copilot serve                 # 启动本地回环 MCP 与持久化作业服务（127.0.0.1:18440）
analog-copilot harness attach <client> --scope home --auth inline-loopback --token-file .runtime/api-token
analog-copilot harness doctor        # 核验宿主 MCP 挂接状态与服务健康度
analog-copilot mode autonomous       # 实时热切自治模式 / 交互模式
analog-copilot mode interactive
analog-copilot bootstrap --scan-root /opt/eda --pdk-root /opt/pdk/my_process --out-dir /tmp/pdk-draft
analog-copilot kb import ~/docs/my_pdk_rules.pdf --pdk my_process
```

*（接入自家工艺时，可使用 `analog-copilot bootstrap` 只读生成草案，或将 `configs/pdk/foundry_example.json.example` 复制到 `~/.analog-copilot/pdk/` 填写配置；远程 SSH 服务器或企业内网隧道部署可参考 `config.example.json` 创建未追踪的 `config.local.json`。本地开发与离线单测可执行 `pip install -e ".[test]" && pytest`。）*

## 参考文档

- [系统架构说明](docs/ARCHITECTURE.md)
- [部署与本地定制指南](docs/DEPLOYMENT.md)
- [Agent 启动说明卡](docs/AGENT_STARTUP_CARD.md)
- [参与贡献](CONTRIBUTING.md) · [安全策略](SECURITY.md)

## 开源协议与致谢

Apache-2.0（[LICENSE](LICENSE)）—— 不捆绑任何代工厂专有资产的开源模拟芯片工程底座。

实机 Cadence Virtuoso 底层通信与 PSF 解析基于上游开源项目 [Arcadia-1/virtuoso-bridge-lite](https://github.com/Arcadia-1/virtuoso-bridge-lite)（MIT 协议），特此致谢。
