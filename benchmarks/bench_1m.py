"""Real 1,000,000-request multi-core benchmark for RouteZeroEngine."""

import json
import multiprocessing as mp
import os
import statistics
import sys
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from routezero import ComplexityRouter, RouteZeroEngine


WORKLOAD = [
    # 45% mechanical Tier-1 (cached + unique)
    ("Classify support ticket urgency as JSON: Cannot download monthly invoice PDF.", 150, False),
    ("Extract vendor and total as JSON from order #{i}: Acme Cloud billed $420.", 140, True),
    ("Translate to Spanish: Your order has shipped and arrives tomorrow.", 120, False),
    ("Summarize these 3 release notes into 2 bullet points.", 150, False),
    ("Extract customer status as JSON from logistics record #{i} for user U-{u}.", 150, True),
    # 25% Software Eng & DevOps (Tier 2/3 quality floor)
    ("Why is my React useEffect firing twice and causing a stale closure?", 400, False),
    ("Fix this TypeError in auth.py middleware when JWT header is missing.", 420, False),
    ("Refactor this async Python worker to avoid N+1 database queries:\n```python\nasync def run(ids):\n    return [await fetch(i) for i in ids]\n```", 500, False),
    # 15% Security / Architecture + Secret Scrubbing
    ("Debug auth leak for alice@acme.io using key sk-proj-9A8b7C6d5E4f3G2h1I0jK9L8m7N6o5P4.", 300, False),
    ("Prove linearizability for a multi-shard Raft consensus log under partitions and derive Z3 SMT invariants step by step.", 850, False),
]


def run_worker(args):
    worker_id, n_reqs = args
    eng = RouteZeroEngine(
        baseline_model="gpt-6.1-sol",
        router=ComplexityRouter(profile="balanced"),
    )
    clk = 1_000_000.0 + worker_id * 100_000.0
    sample_lats = []
    t0 = time.perf_counter()

    # 99% realistic mixed workload + 1% runaway retry storm
    storm_start = int(n_reqs * 0.99)
    for i in range(n_reqs):
        if i >= storm_start:
            clk += 1.0
            res = eng.handle_chat(
                [{"role": "user", "content": "Retry failed Stripe webhook tool call #88412"}],
                client_id=f"storm-{worker_id}",
                expected_output_tokens=200,
                now=clk,
            )
        else:
            tmpl, out_tok, vary = WORKLOAD[i % len(WORKLOAD)]
            if vary:
                # 500 unique IDs per worker to exercise entity guard without blowing cache cap
                idx = i % 500
                p = tmpl.format(i=1000 + idx, u=50000 + idx)
            else:
                p = tmpl
            clk += 15.0
            res = eng.handle_chat(
                [{"role": "user", "content": p}],
                client_id=f"org-{worker_id}-{i % 4}",
                expected_output_tokens=out_tok,
                now=clk,
            )
        if i % 50 == 0:
            sample_lats.append(res.overhead_ms)

    wall = time.perf_counter() - t0
    s = eng.summary_metrics()
    return {
        "worker": worker_id,
        "wall_s": wall,
        "requests": s["total_requests"],
        "cache_hits": s["cache_hits"],
        "breaker_blocks": s["breaker_blocks"],
        "secrets_redacted": s["secrets_redacted"],
        "guard_rejections": s["cache_stats"]["guard_rejections"],
        "baseline_usd": s["total_baseline_usd"],
        "actual_usd": s["total_actual_usd"],
        "saved_usd": s["total_saved_usd"],
        "tiers": s["tier_counts"],
        "sample_lats": sample_lats,
    }


def main():
    total_reqs = 1_000_000
    cpus = min(8, os.cpu_count() or 4)
    per_worker = total_reqs // cpus
    rem = total_reqs - (per_worker * cpus)
    tasks = [(w, per_worker + (rem if w == 0 else 0)) for w in range(cpus)]

    t_start = time.perf_counter()
    with mp.Pool(processes=cpus) as pool:
        parts = pool.map(run_worker, tasks)
    total_wall = time.perf_counter() - t_start

    all_lats = []
    agg = {
        "total_requests": 0,
        "cache_hits": 0,
        "breaker_blocks": 0,
        "secrets_redacted": 0,
        "guard_rejections": 0,
        "baseline_usd": 0.0,
        "actual_usd": 0.0,
        "saved_usd": 0.0,
        "tiers": {1: 0, 2: 0, 3: 0, 4: 0},
    }
    for p in parts:
        agg["total_requests"] += p["requests"]
        agg["cache_hits"] += p["cache_hits"]
        agg["breaker_blocks"] += p["breaker_blocks"]
        agg["secrets_redacted"] += p["secrets_redacted"]
        agg["guard_rejections"] += p["guard_rejections"]
        agg["baseline_usd"] += p["baseline_usd"]
        agg["actual_usd"] += p["actual_usd"]
        agg["saved_usd"] += p["saved_usd"]
        for k, v in p["tiers"].items():
            agg["tiers"][int(k)] += v
        all_lats.extend(p["sample_lats"])

    all_lats.sort()
    savings_pct = (agg["saved_usd"] / agg["baseline_usd"] * 100.0) if agg["baseline_usd"] > 0 else 0.0
    out = {
        "cpu_workers": cpus,
        "total_requests": agg["total_requests"],
        "wall_seconds": round(total_wall, 3),
        "aggregate_rps": round(agg["total_requests"] / total_wall, 1),
        "sampled_latency_ms": {
            "samples": len(all_lats),
            "p50": round(statistics.median(all_lats), 3),
            "p95": round(all_lats[int(0.95 * len(all_lats))], 3),
            "p99": round(all_lats[int(0.99 * len(all_lats))], 3),
        },
        "baseline_usd": round(agg["baseline_usd"], 2),
        "actual_usd": round(agg["actual_usd"], 2),
        "saved_usd": round(agg["saved_usd"], 2),
        "savings_pct": round(savings_pct, 2),
        "cache_hits": agg["cache_hits"],
        "cache_hit_rate_pct": round(agg["cache_hits"] / agg["total_requests"] * 100.0, 2),
        "entity_guard_rejections": agg["guard_rejections"],
        "breaker_blocks": agg["breaker_blocks"],
        "secrets_redacted": agg["secrets_redacted"],
        "uncached_tier_counts": agg["tiers"],
    }
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
