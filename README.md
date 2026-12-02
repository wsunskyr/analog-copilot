# Analog Copilot

<p align="center">
  English &nbsp;|&nbsp; <a href="README.zh-CN.md">简体中文</a>
</p>

An open-source **analog IC Harness foundation (MCP)** for **Cadence Virtuoso** — handling deterministic EDA workflows, read-only PDK onboarding, safe human-AI coexistence, and resilient long-running jobs locally so AI can focus entirely on circuit design.

```bash
# Clone and install into a local virtual environment
git clone https://github.com/wsunskyr/analog-copilot.git
cd analog-copilot
python3 -m venv .venv && source .venv/bin/activate
pip install -e .

# Start the local loopback MCP server and attach your MCP client
analog-copilot serve
analog-copilot harness attach <client> --scope home --auth inline-loopback --token-file .runtime/api-token
```

> **Linux and Python >= 3.11 required.** On RHEL/Rocky or EDA servers where default `python3` on `PATH` is older, create an isolated environment with `python3.12 -m venv .venv` or [`uv`](https://docs.astral.sh/uv/) (`uv venv --python 3.12 --seed .venv`) and install inside `.venv`.
>
> **Cadence Virtuoso bridge backend:** Live Virtuoso / Maestro / VXL execution communicates with Cadence through the optional open-source [virtuoso-bridge](https://github.com/Arcadia-1/virtuoso-bridge-lite) backend (MIT License, not bundled in this repository). Install it alongside Analog Copilot via `pip install -e ".[virtuoso]"` (or `pip install "git+https://github.com/Arcadia-1/virtuoso-bridge-lite.git"`, or point `ANALOG_COPILOT_BRIDGE_SRC` to an existing checkout).

## Why Analog Copilot

- **Read-Only Environment & PDK Onboarding**: Automatically discovers your local or remote **Cadence Virtuoso** environment and foundry PDKs, organizing layermaps, corners, and verification rules read-only without mutating original libraries or sending assets off-machine.
- **Human-AI Coexistence in One Library**: Runs background batch workers alongside the designer's desktop Virtuoso GUI. On active edits or `.cdslck` file locks, background runs automatically isolate into safe sandbox copies — never overwriting manual work.
- **Resilient Long-Running Closure**: Decouples heavy verification and extraction runs from the chat process with persistent state cards and cryptographic physical sign-off receipts — surviving timeouts, disconnects, and context compaction without fabricated results.
- **Flexible Full-Flow Entry & Live Day/Night Mode Switching**: Covers schematic entry, simulation, optimization, layout, and physical verification from scratch or mid-flow. Switch live between interactive confirmation cards and unattended autonomous runs without restarting the server.
- **Open, Locally Extensible & Living Knowledge**: Attaches cleanly to any MCP-compatible AI coding harness without hijacking subscriptions or global rules. Customize private PDKs, domain skills, optimizers, and local knowledge bases under `~/.analog-copilot/` so reusable design know-how accumulates over time.

## Everyday Commands

```bash
analog-copilot status --offline      # inspect local environment state and loaded PDK profiles
analog-copilot serve                 # start the loopback MCP & durable job server (127.0.0.1:18440)
analog-copilot harness attach <client> --scope home --auth inline-loopback --token-file .runtime/api-token
analog-copilot harness doctor        # verify MCP registration and live server health
analog-copilot mode autonomous       # switch between autonomous and interactive modes live
analog-copilot mode interactive
analog-copilot bootstrap --scan-root /opt/eda --pdk-root /opt/pdk/my_process --out-dir /tmp/pdk-draft
analog-copilot kb import ~/docs/my_pdk_rules.pdf --pdk my_process
```

*(Connect your own process by running `analog-copilot bootstrap` read-only or copying `configs/pdk/foundry_example.json.example` into `~/.analog-copilot/pdk/`. For remote EDA hosts over SSH or enterprise loopback tunnels, copy `config.example.json` to untracked `config.local.json`. For offline tests and local development, run `pip install -e ".[test]" && pytest`.)*

## Documentation

- [Architecture Overview](docs/ARCHITECTURE.md)
- [Deployment & Local Customization Guide](docs/DEPLOYMENT.md)
- [Agent Startup Card](docs/AGENT_STARTUP_CARD.md)
- [Contributing](CONTRIBUTING.md) · [Security Policy](SECURITY.md)

## License & Acknowledgements

Apache-2.0 ([LICENSE](LICENSE)) — open-source analog IC engineering foundation with zero bundled foundry IP.

Live Cadence Virtuoso transport and PSF parsing build on the upstream open-source [Arcadia-1/virtuoso-bridge-lite](https://github.com/Arcadia-1/virtuoso-bridge-lite) project (MIT License).
