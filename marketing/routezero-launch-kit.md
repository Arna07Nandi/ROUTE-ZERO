# RouteZero Launch & First-Customer Playbook (Dec 2026)

Ready-to-post developer launch copy and B2B outreach templates anchored in late-2026 market data (Portkey acquired by Palo Alto Networks, OpenRouter reported Stripe deal + 5.5% fee, 25% of orgs spending $200–$500/dev/mo on coding-agent tokens) and your verified `benchmarks/results.json` numbers.

## 1. Show HN Post (Day 4 · Post 8:30–10:00 AM US Eastern)

**Title:**

> Show HN: RouteZero – Zero-dependency local LLM router + pre-commit code auditor (1M reqs in 88s)

**URL:**
`https://github.com/Arna07Nandi/ROUTE-ZERO`

**First Comment (post immediately after submitting):**

> Hey HN — with Portkey folded into Palo Alto's enterprise Prisma AIRS suite and OpenRouter taking ~5.5% on credits, independent teams that want self-hosted LLM routing mostly have heavy gateways or nothing at all. Meanwhile, recent industry pricing benchmarks (daily.dev) show ~25% of orgs are now burning $200–$500/dev/mo on coding-agent token overages alone.
>
> I built **RouteZero** (MIT, Python >= 3.9, 0 runtime deps, offline PEP 668-safe `./install.sh`) after hitting two failure modes in real testing:
>
> 1. **Naive routers hurt dev velocity.** Downgrading a 15-word debugging prompt ("Why is my React useEffect firing twice?") to Tier 1 saves $0.002 and costs 5 minutes of re-prompting.
> 2. **Semantic caches silently collide on templated or negated prompts.** `"Approve refund #101"` vs. `"order #102"`—or `"Do NOT approve refund #101"`—easily cross 0.88 cosine similarity.
>
> RouteZero runs four deterministic local stages in-process:
>
> * **Pre-cloud secret scrubber:** regex + Luhn + Shannon entropy + zero-width Unicode stripping (`\u200b` evasion blocked) before anything leaves localhost.
> * **Tenant-isolated, entity + negation-guarded semantic cache:** signed BLAKE2b feature hashing (no embedding API call, no external vector DB) requiring exact numeric/ID and polarity-word agreement.
> * **Quality-first complexity router:** hard Tier-2/3 floors for coding/debugging, sticky `+1` tier escalation (and cache bypass) on frustrated retries (`"still broken"`), plus opt-in `!max` / `!fast` overrides.
> * **Sub-100ms pre-commit auditor (`routezero audit`):** Python `ast.parse` + state-machine lexer flagging syntax errors, system-design flaws, legal/PII leaks, and hardcoded frontier models, with deterministic SARIF 2.1.0 for GitHub PRs and AST-verified `--fix`.
>
> **Reproducible numbers (`benchmarks/results.json` + `benchmarks/bench_1m.py`):**
>
> * **1,000,000 requests** on 2 CPU cores: **87.74s** (11,397 req/s, 0.076 ms p50 / 0.397 ms p99), **1,082,790** templated-ID cache collisions blocked.
> * **Zero-cache pure routing savings:** **56.6%** vs. direct `gpt-6.1-sol`.
> * **Live HTTP TCP (500 POSTs):** **0.87 ms p50 / 1.99 ms p99** at 930 RPS; **16/16** unit/concurrency tests + **9/9** chaos/fuzz tests passing.
> * **Honest caveats:** The 1M run uses local dry-run upstreams, and single-process Python will hit GIL ceilings past a few thousand concurrent sockets (Go/Rust hot path is next). For live traffic, `routezero start --shadow` leaves 100% of responses untouched and logs exact projected savings to SQLite.
>
> Live browser playground + paper are on GitHub Pages (`docs/`). Would love brutal critique on the routing heuristics and auditor rules.

## 2. X / Twitter Launch Thread (Day 3)

**Tweet 1 (Hook + Terminal Screenshot of `routezero audit` & `bench_1m.py`):**

> Portkey is Palo Alto enterprise security now. OpenRouter takes 5.5%. Meanwhile, 25% of teams are burning $200–$500/dev/mo on runaway coding-agent token loops.
>
> I built **RouteZero**—a zero-dependency, 100% local/VPC LLM router + pre-commit code auditor.
>
> Here's what broke when I stress-tested it on 1,000,000 requests and 9 chaos attacks: 🧵

**Tweet 2 (The Semantic Cache & Negation Trap):**

> Bug #1: Standard semantic caches silently corrupt templated and negated prompts.
>
> `"Approve refund #101"` vs `"order #102"` (or `"Do NOT approve #101"`) cross 0.88 cosine similarity because boilerplate drowns out the ID and negation.
>
> Fix: deterministic entity + polarity guards. On 1M requests, it blocked **1,082,790** false-positive collisions.

**Tweet 3 (Why Dev Efficiency Drops):**

> Bug #2: A friend tested my v1 CLI and told me straight up his work got slower.
>
> Why? Short coding prompts (`"Why is my React useEffect firing twice?"`) looked "simple" by length and got sent to Tier 1.
>
> Fix: hard Tier-2/3 dev floors + sticky escalation (say `"still broken"` → auto-bumps +1 tier & skips cache).

**Tweet 4 (The Numbers — Honest):**

> Live VM numbers (all reproducible in `benchmarks/bench_1m.py`):
> • 1M requests in 87.7s on 2 CPU cores (11,397 req/s)
> • 0.87 ms p50 / 1.99 ms p99 live localhost HTTP TCP
> • 56.6% pure zero-cache routing savings
> • 16/16 unit tests + 9/9 chaos/fuzz tests passing (multimodal, zero-width secret evasion, 30-thread SQLite WAL)
> • 0 external runtime deps (offline, PEP 668-safe)

**Tweet 5 (Pre-Commit Auditor):**

> It also ships a `ruff`-style pre-commit auditor (`routezero hook install`) that flags:
> • Syntax/AST errors
> • Missing timeouts & blocking async I/O
> • Leaked API keys & copyleft refs
> • Hardcoded frontier models & missing `max_tokens`
>
> Deterministic SARIF 2.1.0 for native GitHub PR annotations—$0 vs. $24–$72/dev/mo PR bots.

**Tweet 6 (CTA):**

> Don't trust any router on live prod day 1. Run zero-risk shadow mode for 48 hours:
>
> `routezero start --shadow --port 8088`
>
> Leaves 100% of live responses untouched and prints your exact SQLite dollar receipt (`routezero stats`).
>
> Repo + browser playground: https://github.com/Arna07Nandi/ROUTE-ZERO

## 3. Reddit Post (`r/Python`, `r/LocalLLaMA`, `r/SaaS`)

**Title:**

> I built a zero-dependency Python LLM router & pre-commit auditor — here's what a 1M-request benchmark and chaos fuzzing broke

**Body:**

> With Portkey acquired by Palo Alto Networks and OpenRouter charging 5.5% on credits, I wanted a zero-dependency local/VPC proxy in front of OpenAI, Anthropic, and Gemini—no Redis, no vector DB, and no cloud lock-in.
>
> **Three real things that broke during stress & chaos testing:**
>
> 1. **Templated & negated cache collisions:** Cosine similarity alone matched `"order #101"` to `"order #102"`. Adding deterministic entity + negation guards blocked 1,082,790 false hits in a 1,000,000-request local benchmark.
> 2. **Developer velocity drop:** Short debugging questions got routed to Tier 1. I added hard Tier-2/3 dev floors and sticky escalation on frustrated retries.
> 3. **Chaos crashes:** OpenAI multimodal `content` arrays, `content: None` tool-call turns, null-byte binary files, and zero-width `\u200b` secret obfuscation all broke v1—now fixed and covered by 16 unit/concurrency tests + 9 chaos tests.
>
> **What's in the repo (MIT, Python >= 3.9, 0 runtime deps):**
>
> * OpenAI-compatible HTTP proxy (`routezero start`) with SSE streaming, automatic provider failover, pre-cloud secret scrubbing, and `--shadow` mode (leaves live traffic untouched while logging projected savings to SQLite).
> * Pre-commit static auditor (`routezero audit` / `routezero hook install`) with AST checks, deterministic SARIF 2.1.0 for GitHub Actions, and AST-verified `--fix`.
> * Reproducible 1M benchmark (`python3 benchmarks/bench_1m.py`) and checked-in `benchmarks/results.json`.
>
> Repo: `https://github.com/Arna07Nandi/ROUTE-ZERO`
> Happy to take brutal critique on the implementation or routing rules.

## 4. First-Customer Founder DM Sequence (B2B Shadow Audit)

Target: 20–30 founders/CTOs of 5–25 person AI startups & APAC/global dev agencies paying $500–$5,000/mo on OpenAI/Claude or ₹12k–₹24.9k/dev/mo on Cursor/Claude Code overages.

### Touch 1 — Initial DM (Day 1)

> Hey [Name] — saw your post about [OpenAI/Claude/Cursor] token bills. With Portkey going Palo Alto enterprise and OpenRouter taking 5.5%, I built a zero-dependency local/VPC proxy (RouteZero) with a `--shadow` mode that leaves your live responses 100% untouched and logs exact dollar savings, runaway agent loops, and leaked keys to a local SQLite file. Happy to run a free 48-hour shadow audit with you (or test a sample `.jsonl` log) and send the exact monthly savings receipt—no pitch if it doesn't save at least 30%. Open to trying it?

### Touch 2 — Value Follow-Up (Day 3, if no reply)

> Quick follow-up [Name] — if you don't want to touch your backend yet, you can drop any anonymized `.jsonl` prompt log into the browser-only console here (`https://arna07nandi.github.io/ROUTE-ZERO/`) — nothing leaves your browser, takes 10 seconds to see if 30–60% of your API bill is sitting in over-provisioned calls.

### Touch 3 — Shadow Receipt Close (After 48h `--shadow` run)

> Hey [Name] — here's your 48-hour `routezero stats` receipt:
>
> * **Projected monthly savings:** $[X]/mo ([Y]% off your current baseline)
> * **Safety catches:** [A] runaway agent retries halted / [B] PII & key redactions
>
> If you want to flip it live in your VPC with Docker, custom routing rules for your stack, Slack loop-breaker alerts, and direct support from me, I have 3 founding-customer spots:
>
> * **Option A:** $199/mo flat (or ₹15,000/mo for India teams)
> * **Option B:** 15% of verified monthly savings (capped at $500/mo — $0 if it doesn't save you money)
>
> Want me to send the Docker config + invoice link for Option A or B?