# RouteZero

**v0.3.0 · MIT License · Zero runtime dependencies (Python >= 3.9)**

RouteZero is a local-first LLM cost-routing proxy and pre-commit static code auditor. It runs 100% offline with Python's standard library—no external vector DB, no cloud proxy markup, and no build-time PyPI downloads required.

## Install (Offline & PEP 668-Safe)

```bash
git clone https://github.com/arnanandi/routezero.git
cd routezero
./install.sh
```

`install.sh` checks Python `>= 3.9`, writes a zero-dependency executable shim to `~/.local/bin/routezero` (works on Debian 12, Ubuntu 24.04, and Homebrew Python without hitting PEP 668 `externally-managed-environment` errors or fetching build backends from PyPI), and runs `routezero --version` to verify the install.

**Alternative install methods:**
- **Zero-install:** `python3 -m routezero --version` (from the repo directory)
- **Virtualenv / pipx:** `python3 -m venv .venv && .venv/bin/pip install --no-build-isolation --no-deps -e .` (or `pipx install .`)

## CLI Commands

| Command | What It Does |
| :--- | :--- |
| `routezero --version` | Print installed version (`routezero 0.3.0`) |
| `routezero route "<prompt>"` | Route a prompt locally (`--profile quality\|balanced\|eco`, `!max` / `!fast` overrides) |
| `routezero start --port 8088` | Start local OpenAI-compatible proxy (`http://127.0.0.1:8088/v1/chat/completions`, SSE streaming, failover) |
| `routezero start --shadow --port 8088` | Shadow mode: forward 100% of traffic to baseline untouched while logging projected savings to SQLite |
| `routezero stats --days 7` | Show persistent SQLite spend & savings receipts per client (`--json` supported) |
| `routezero audit [paths] [--fix]` | Compiler-style audit for Errors, System Design, Legal/PII & LLM Cost Leaks (`--sarif`, `--tree`, `--map`, `--min-score`) |
| `routezero watch [paths]` | Re-audit modified files automatically on save |
| `routezero hook install --min-score 80` | Install portable `#!/bin/sh` git pre-commit hook (`hook uninstall` to remove) |
| `routezero models` | Print built-in November 2026 model catalog and per-1M-token rates |
| `routezero doctor` | Check Python runtime, API keys, git hook status, and drop-in SDK export |

## Checked-In Benchmarks & Verification

All machine specs, test counts, false-positive rates, and measured latencies are checked directly into [`benchmarks/results.json`](benchmarks/results.json) (reproducible locally):

- **Automated test suite:** `python3 tests/test_routezero.py` (12 tests covering HTTP SSE streaming, 20-thread SQLite WAL concurrency, failover, shadow mode, entity cache guard, SARIF 2.1.0, `--fix`, sticky escalation, and git pre-commit hook).
- **Auditor false-positive check:** `routezero audit routezero/` scores **100/100 (0 false positives)** across all 12 package source files; `test_auditor_catches_real_bugs_without_false_positives` validates zero false positives on clean Python/JSON while catching real defects across all 4 pillars.
- **1,000,000-request local benchmark:** `python3 benchmarks/bench_1m.py` (measured **87.74 s** / **11,397.7 req/s** on 2 CPU cores, **0.076 ms p50 / 0.397 ms p99** in-process, **1,082,790** templated-ID collisions blocked). Note: live HTTP TCP adds ~0.87 ms p50 / 1.99 ms p99 (500-request VM benchmark).

## Optional Web Console & Paper (GitHub Pages)

Static files live in `docs/`:
- `docs/index.html` — Local browser console (Prompt Router + Code Audit)
- `docs/paper.html` — Systems research paper
- `docs/benchmark.html` — Multi-domain & edge-case visual benchmark

Enable via **Settings → Pages → Deploy from a branch → `main` / `/docs`**.
