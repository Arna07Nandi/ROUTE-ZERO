"""Rigorous CI stress, concurrency, adversarial fuzzing, and CTO prompt invariant tests."""

import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from routezero.auditor import AuditFinding, generate_cto_fix_prompt
from routezero.breaker import CircuitBreaker
from routezero.cache import SemanticCache
from routezero.proxy import RouteZeroEngine, make_http_server
from routezero.scrubber import SecretScrubber
from routezero.store import TelemetryStore


class TestRigorousCI(unittest.TestCase):
    def test_50_thread_concurrent_cache_breaker_and_sqlite_stress(self) -> None:
        cache = SemanticCache(max_entries=512)
        breaker = CircuitBreaker(max_identical_repeats=1000, max_spend_per_min_usd=500.0)
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tf:
            db_path = tf.name
        store = TelemetryStore(db_path=db_path)
        errors = []

        def worker(tid: int) -> None:
            try:
                for i in range(15):
                    p = f"Summarize quarterly report for tenant {tid} order #{tid * 100 + i}"
                    cache.put(p, f"resp-{tid}-{i}", "gemini-2.5-flash-lite", 20, 10, namespace=f"t{tid % 5}")
                    hit = cache.lookup(p, namespace=f"t{tid % 5}")
                    assert hit is not None
                    st = breaker.check_and_record(f"client-{tid % 5}", p, 0.001)
                    assert st.allowed
                    store.record(
                        client_id=f"client-{tid % 5}",
                        mode="active",
                        model_used="gemini-2.5-flash-lite",
                        routed_model="gemini-2.5-flash-lite",
                        baseline_model="gpt-6.1-sol",
                        tier=1,
                        cache_hit=False,
                        breaker_tripped=False,
                        failover_used=False,
                        redacted_secrets=0,
                        actual_usd=0.0001,
                        baseline_usd=0.001,
                        saved_usd=0.0009,
                        overhead_ms=0.5,
                    )
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(50)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        try:
            self.assertEqual(errors, [], f"Concurrency errors: {errors}")
            stats = store.summarize(days=1)
            self.assertEqual(stats["total_requests"], 750)
        finally:
            store.close()
            if os.path.exists(db_path):
                os.unlink(db_path)

    def test_adversarial_cache_collision_matrix(self) -> None:
        cache = SemanticCache(similarity_threshold=0.85)
        pairs = [
            ("Approve refund for invoice #1042 immediately", "Approve refund for invoice #1043 immediately"),
            ("Approve refund for invoice #1042 immediately", "Do NOT approve refund for invoice #1042 immediately"),
            ("Set tolerance to 0.05 mg for batch B-12", "Set tolerance to 0.5 mg for batch B-12"),
            ("Enable production deploy for cluster 7", "Disable production deploy for cluster 7"),
            ("Cancel subscription SKU-991 now", "Renew subscription SKU-991 now"),
        ]
        for idx, (a, b) in enumerate(pairs):
            ns = f"ns-{idx}"
            cache.put(a, "ANS_A", "gpt-6-luna", 10, 10, namespace=ns)
            self.assertIsNone(cache.lookup(b, namespace=ns), f"Collision leaked on pair {idx}: {a} vs {b}")

    def test_scrubber_adversarial_fuzzing(self) -> None:
        sc = SecretScrubber()
        # Zero-width obfuscated key
        zw = "key = sk-\u200bproj-\u200c9aB2cD3eF4gH5iJ6kL7mN8oP9qR0"
        self.assertGreaterEqual(sc.scrub(zw).redacted_count, 1)
        # Valid Luhn card redacted, invalid 16-digit ID preserved
        self.assertEqual(sc.scrub("card 4532-0151-1283-0366").redacted_count, 1)
        self.assertEqual(sc.scrub("order 4532-0151-1283-0367").redacted_count, 0)
        # Huge 80KB payload completes fast without crashing
        big = "normal text " * 6500 + " email ops@company.io"
        self.assertEqual(sc.scrub(big).redacted_count, 1)

    def test_cto_prompt_zero_slop_and_cost_routing(self) -> None:
        f = AuditFinding(
            category="COST",
            severity="HIGH",
            file="agent.py",
            line=14,
            title="Unbounded while True LLM loop",
            snippet="while True: call_llm()",
            why_it_affects="Infinite retries burn budget overnight.",
            impact_chain=["agent.py:14", "API bill spike"],
            fix="Bound loop to MAX_STEPS = 5 with typed exception.",
        )
        out = generate_cto_fix_prompt(f)
        prompt = str(out["cto_prompt"])
        for slop in ("Act as a", "As an AI", "Sure!", "I'd be happy to"):
            self.assertNotIn(slop.lower(), prompt.lower())
        self.assertIn("TARGET: agent.py:14", prompt)
        self.assertIn("REQUIRED_INVARIANT:", prompt)
        self.assertIn("minimal unified diff", prompt)
        self.assertIn(out["recommended_tier"], (2, 3))
        self.assertGreaterEqual(int(out["est_savings_vs_frontier_pct"]), 50)

    def test_http_proxy_30_concurrent_requests_and_malformed_inputs(self) -> None:
        srv = make_http_server("127.0.0.1", 0, engine=RouteZeroEngine(), quiet=True, cors_origin="*")
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        errs = []
        try:
            # Malformed JSON -> 400
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/v1/chat/completions",
                data=b"{not-valid-json",
                headers={"Content-Type": "application/json"},
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=5)
            self.assertEqual(ctx.exception.code, 400)

            # 30 concurrent valid POSTs
            def hit(i: int) -> None:
                try:
                    r = urllib.request.Request(
                        f"http://127.0.0.1:{port}/v1/chat/completions",
                        data=json.dumps({"messages": [{"role": "user", "content": f"Classify item {i}"}]}).encode(),
                        headers={"Content-Type": "application/json", "X-RouteZero-Client": f"c{i}"},
                    )
                    with urllib.request.urlopen(r, timeout=5) as resp:
                        assert resp.status == 200
                except Exception as exc:
                    errs.append(exc)

            ts = [threading.Thread(target=hit, args=(i,)) for i in range(30)]
            for th in ts:
                th.start()
            for th in ts:
                th.join()
            self.assertEqual(errs, [])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_cli_all_subcommands_and_cto_prompt(self) -> None:
        import subprocess
        import sys

        cmds = [
            [sys.executable, "-m", "routezero", "--version"],
            [sys.executable, "-m", "routezero", "models", "--no-color"],
            [sys.executable, "-m", "routezero", "doctor", "--no-color"],
            [sys.executable, "-m", "routezero", "route", "Classify invoice #42", "--no-color"],
            [sys.executable, "-m", "routezero", "audit", "routezero/", "--min-score", "95", "--no-color"],
        ]
        for cmd in cmds:
            res = subprocess.run(cmd, capture_output=True, text=True, check=True)
            self.assertEqual(res.returncode, 0, f"CLI command failed: {cmd} -> {res.stderr}")

        with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as tf:
            tf.write('API_KEY = "sk-proj-1234567890abcdef1234567890abcdef"\nwhile True:\n    eval("1+1")\n')
            bad_file = tf.name
        try:
            r = subprocess.run(
                [sys.executable, "-m", "routezero", "audit", bad_file, "--cto-prompt", "--no-color"],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("TARGET:", r.stdout)
            self.assertIn("REQUIRED_INVARIANT:", r.stdout)
        finally:
            if os.path.exists(bad_file):
                os.unlink(bad_file)


if __name__ == "__main__":
    unittest.main()
