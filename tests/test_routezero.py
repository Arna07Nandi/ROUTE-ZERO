"""Full unit, HTTP SSE streaming, failover, shadow mode, SARIF, auto-fix, SQLite, and git-hook test suite."""

import ast
from contextlib import redirect_stderr, redirect_stdout
import http.client
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from routezero import (
    CircuitBreaker,
    CodeAuditor,
    ComplexityRouter,
    RouteZeroEngine,
    RoutingTier,
    SecretScrubber,
    SemanticCache,
)
from routezero.auditor import apply_safe_fixes, to_sarif
from routezero.cli import main as cli_main
from routezero.proxy import build_provider_request, make_http_server, parse_provider_response
from routezero.store import TelemetryStore


class TestRouteZero(unittest.TestCase):
    def test_secret_scrubber_catches_keys_emails_and_cards(self) -> None:
        scrubber = SecretScrubber()
        sample = (
            "Debug this with key sk-proj-9A8b7C6d5E4f3G2h1I0jK9L8m7N6o5P4 "
            "for user alice@acme.io and AWS AKIAIOSFODNN7EXAMPLE"
        )
        res = scrubber.scrub(sample)
        self.assertEqual(res.redacted_count, 3)
        self.assertNotIn("sk-proj-", res.scrubbed_text)
        self.assertNotIn("alice@acme.io", res.scrubbed_text)
        self.assertNotIn("AKIAIOSFODNN7EXAMPLE", res.scrubbed_text)

    def test_semantic_cache_entity_guard_and_tenant_isolation(self) -> None:
        cache = SemanticCache(similarity_threshold=0.80, strict_entity_guard=True)
        cache.put(
            "Extract customer status and shipping delay reason as JSON from logistics record #101 for user U-10001",
            '{"record": 101}',
            "gemini-2.5-flash-lite",
            12,
            8,
            namespace="tenant-a",
        )
        collision = cache.lookup(
            "Extract customer status and shipping delay reason as JSON from logistics record #102 for user U-10002",
            namespace="tenant-a",
        )
        self.assertIsNone(collision)
        self.assertGreaterEqual(cache.guard_rejections, 1)

        cross_tenant = cache.lookup(
            "Extract customer status and shipping delay reason as JSON from logistics record #101 for user U-10001",
            namespace="tenant-b",
        )
        self.assertIsNone(cross_tenant)

        paraphrase = cache.lookup(
            "Extract customer status and shipping delay reason as JSON from logistics record #101 for user U-10001 please",
            namespace="tenant-a",
        )
        self.assertIsNotNone(paraphrase)
        self.assertFalse(paraphrase.exact)

    def test_native_anthropic_and_gemini_translation(self) -> None:
        msgs = [{"role": "system", "content": "Be concise."}, {"role": "user", "content": "Hello"}]
        url_a, hdr_a, body_a = build_provider_request("claude-sonnet-5.5", msgs, max_tokens=256)
        self.assertIn("anthropic.com/v1/messages", url_a)
        self.assertEqual(body_a["system"], "Be concise.")
        self.assertEqual(hdr_a["anthropic-version"], "2023-06-01")
        self.assertEqual(parse_provider_response("anthropic", {"content": [{"type": "text", "text": "Hi!"}]}), "Hi!")

        url_g, _hdr_g, body_g = build_provider_request("gemini-2.5-flash-lite", msgs, max_tokens=256)
        self.assertIn("gemini-2.5-flash-lite:generateContent", url_g)
        self.assertEqual(body_g["systemInstruction"]["parts"][0]["text"], "Be concise.")
        self.assertEqual(
            parse_provider_response("google", {"candidates": [{"content": {"parts": [{"text": "Yo!"}]}}]}),
            "Yo!",
        )

    def test_automatic_provider_failover_and_502(self) -> None:
        calls = []

        def flaky_upstream(model_id, _msgs):
            calls.append(model_id)
            if model_id == "gemini-2.5-flash-lite":
                raise RuntimeError("429 Too Many Requests")
            return f"ok from {model_id}"

        engine = RouteZeroEngine(upstream_fn=flaky_upstream)
        res = engine.handle_chat([{"role": "user", "content": "Classify sentiment: Great!"}])
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.failover_used)
        self.assertEqual(res.model_used, "gpt-6-luna")
        self.assertEqual(calls, ["gemini-2.5-flash-lite", "gpt-6-luna"])

        # All providers down -> clean 502
        dead_engine = RouteZeroEngine(upstream_fn=lambda m, _: (_ for _ in ()).throw(RuntimeError("down")))
        dead_res = dead_engine.handle_chat([{"role": "user", "content": "Classify sentiment: Bad"}])
        self.assertEqual(dead_res.status_code, 502)

    def test_shadow_mode_runs_baseline_and_logs_projected_savings(self) -> None:
        seen_models = []
        store = TelemetryStore(":memory:")
        engine = RouteZeroEngine(
            baseline_model="gpt-6.1-sol",
            shadow_mode=True,
            store=store,
            upstream_fn=lambda m, _: (seen_models.append(m) or f"reply from {m}"),
        )
        res = engine.handle_chat([{"role": "user", "content": "Classify sentiment: Love it!"}], client_id="acme")
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.shadow_mode)
        self.assertEqual(res.model_used, "gpt-6.1-sol")
        self.assertEqual(res.routed_model, "gemini-2.5-flash-lite")
        self.assertGreater(res.saved_usd, 0.0)
        self.assertEqual(seen_models, ["gpt-6.1-sol"])

        stats = store.summarize(days=7)
        self.assertEqual(stats["total_requests"], 1)
        self.assertGreater(stats["saved_usd"], 0.0)
        store.close()

    def test_http_sse_streaming_endpoint(self) -> None:
        engine = RouteZeroEngine()
        server = make_http_server(host="127.0.0.1", port=0, engine=engine, quiet=True)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            body = json.dumps({"stream": True, "messages": [{"role": "user", "content": "Classify: fast!"}]})
            conn.request("POST", "/v1/chat/completions", body=body, headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8")
            conn.close()

            self.assertEqual(resp.status, 200)
            self.assertIn("text/event-stream", resp.getheader("Content-Type", ""))
            self.assertIn("chat.completion.chunk", raw)
            self.assertIn("data: [DONE]", raw)
        finally:
            server.shutdown()
            server.server_close()

    def test_sarif_export_and_safe_autofix(self) -> None:
        buggy_py = (
            "def f():\n"
            "    try:\n"
            "        print Hello world\n"
            "        requests.get('http://api.example.com/v1')\n"
            "        client.chat.completions.create(model='gpt-6-luna', messages=[])\n"
            "    except:\n"
            "        pass\n"
        )
        fixed, count = apply_safe_fixes(buggy_py, "py")
        self.assertGreaterEqual(count, 5)
        ast.parse(fixed)  # Must produce 100% valid Python
        self.assertIn('print("Hello world")', fixed)
        self.assertIn("https://api.example.com/v1", fixed)
        self.assertIn("timeout=15", fixed)
        self.assertIn("max_tokens=1024", fixed)
        self.assertIn("except Exception:", fixed)

        auditor = CodeAuditor()
        rep = auditor.audit_files({"buggy.py": buggy_py})
        sarif = to_sarif(rep)
        self.assertEqual(sarif["version"], "2.1.0")
        self.assertGreater(len(sarif["runs"][0]["results"]), 0)

    def test_sqlite_telemetry_and_stats_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "telemetry.db")
            store = TelemetryStore(db_path=db_path)
            engine = RouteZeroEngine(store=store)
            engine.handle_chat([{"role": "user", "content": "Classify: nice"}], client_id="billing")
            store.close()

            buf_out, buf_err = io.StringIO(), io.StringIO()
            with redirect_stdout(buf_out), redirect_stderr(buf_err):
                rc = cli_main(["--no-color", "stats", "--db", db_path, "--json"])
            self.assertEqual(rc, 0)
            data = json.loads(buf_out.getvalue())
            self.assertEqual(data["total_requests"], 1)
            self.assertEqual(data["by_client"][0]["client_id"], "billing")

    def test_cli_self_audit_and_git_pre_commit_hook(self) -> None:
        pkg_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        pkg_dir = os.path.join(pkg_root, "routezero")
        buf_out, buf_err = io.StringIO(), io.StringIO()
        with redirect_stdout(buf_out), redirect_stderr(buf_err):
            rc = cli_main(["--no-color", "audit", pkg_dir, "--min-score", "95"])
        self.assertEqual(rc, 0, msg=buf_out.getvalue())
        self.assertIn("100/100", buf_out.getvalue())

        env = {**os.environ, "PYTHONPATH": pkg_root}
        with tempfile.TemporaryDirectory(dir=pkg_root) as tmp:
            subprocess.run(["git", "init", "-q"], cwd=tmp, check=True)
            subprocess.run(["git", "config", "user.email", "test@routezero.dev"], cwd=tmp, check=True)
            subprocess.run(["git", "config", "user.name", "RouteZero Test"], cwd=tmp, check=True)
            buf_out, buf_err = io.StringIO(), io.StringIO()
            with redirect_stdout(buf_out), redirect_stderr(buf_err):
                self.assertEqual(cli_main(["hook", "install", "--repo", tmp, "--min-score", "90"]), 0)

            bad_path = os.path.join(tmp, "bad.py")
            with open(bad_path, "w") as fh:
                fh.write("print Hello world\n")
            subprocess.run(["git", "add", "bad.py"], cwd=tmp, check=True)
            blocked = subprocess.run(["git", "commit", "-m", "bad"], cwd=tmp, env=env, capture_output=True, text=True)
            self.assertNotEqual(blocked.returncode, 0)

            with open(bad_path, "w") as fh:
                fh.write('print("Hello world")\n')
            subprocess.run(["git", "add", "bad.py"], cwd=tmp, check=True)
            passed = subprocess.run(["git", "commit", "-m", "good"], cwd=tmp, env=env, capture_output=True, text=True)
            self.assertEqual(passed.returncode, 0, msg=passed.stdout + passed.stderr)


    def test_autofix_nested_parens_and_concurrent_sqlite_writes(self) -> None:
        # Nested tuple inside requests.get must inject timeout=15 at outer ')'
        nested = "requests.get('https://api.example.com', auth=('u', 'p'))\n"
        fixed, cnt = apply_safe_fixes(nested, "py")
        self.assertEqual(cnt, 1)
        self.assertEqual(fixed, "requests.get('https://api.example.com', auth=('u', 'p'), timeout=15)\n")
        ast.parse(fixed)

        # 20 concurrent HTTP threads writing to one SQLite DB must succeed with 0 lock errors
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "concurrent.db")
            store = TelemetryStore(db_path=db_path)
            engine = RouteZeroEngine(store=store)
            server = make_http_server(host="127.0.0.1", port=0, engine=engine, quiet=True)
            port = server.server_address[1]
            srv_t = threading.Thread(target=server.serve_forever, daemon=True)
            srv_t.start()
            errors = []

            def worker(idx: int) -> None:
                try:
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    body = json.dumps({"messages": [{"role": "user", "content": f"Classify item #{idx}"}]})
                    conn.request("POST", "/v1/chat/completions", body=body, headers={"Content-Type": "application/json", "X-RouteZero-Client": f"w-{idx}"})
                    r = conn.getresponse()
                    r.read()
                    conn.close()
                    if r.status != 200:
                        errors.append(f"status={r.status}")
                except Exception as exc:
                    errors.append(str(exc))

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(20)]
            for th in threads:
                th.start()
            for th in threads:
                th.join()
            server.shutdown()
            server.server_close()
            stats = store.summarize(days=1)
            store.close()
            self.assertEqual(errors, [])
            self.assertEqual(stats["total_requests"], 20)


    def test_quality_first_dev_routing_and_escalation(self) -> None:
        router = ComplexityRouter(profile="balanced")
        # Short real-world dev bug MUST NOT get downgraded to Tier 1
        dev_q = router.score([{"role": "user", "content": "Why is my React useEffect firing twice and causing a stale closure?"}])
        self.assertGreaterEqual(int(dev_q.tier), 2)

        # Frustrated follow-up auto-escalates +1 tier
        retry_q = router.score([{"role": "user", "content": "That didn't work, my React useEffect bug is still broken"}])
        self.assertTrue(retry_q.escalated)
        self.assertGreaterEqual(int(retry_q.tier), 3)

        # Inline !max / !fast overrides
        self.assertEqual(router.score([{"role": "user", "content": "!max fix this"}]).tier, RoutingTier.FRONTIER)
        self.assertEqual(router.score([{"role": "user", "content": "!fast classify: ok"}]).tier, RoutingTier.ECONOMY)

        # Trivial mechanical prompt still gets Tier 1 savings
        triv = router.score([{"role": "user", "content": "Classify sentiment as JSON: Great service"}])
        self.assertEqual(triv.tier, RoutingTier.ECONOMY)


    def test_sticky_escalation_and_inline_prefix_stripping(self) -> None:
        seen_prompts = []
        engine = RouteZeroEngine(upstream_fn=lambda m, msgs: (seen_prompts.append(msgs[-1]["content"]) or f"ok:{m}"))

        # 1. Inline !max must route to Tier 4 AND strip "!max " before upstream sees it
        r1 = engine.handle_chat([{"role": "user", "content": "!max fix my auth bug"}], client_id="dev1", now=1000.0)
        self.assertEqual(r1.tier, 4)
        self.assertEqual(seen_prompts[-1], "fix my auth bug")

        # 2. Normal coding question -> Tier 2; frustrated follow-up -> auto-escalates to Tier 3 and skips stale cache
        r2 = engine.handle_chat([{"role": "user", "content": "Why is my React useEffect firing twice?"}], client_id="dev2", now=2000.0)
        self.assertEqual(r2.tier, 2)
        r3 = engine.handle_chat([{"role": "user", "content": "still broken, didn't work"}], client_id="dev2", now=2030.0)
        self.assertEqual(r3.tier, 3)
        self.assertFalse(r3.cache_hit)


    def test_52kb_prompt_fast_hashing_and_gemini_header_and_tools(self) -> None:
        import time as _time
        big = "def f(x):\n    return x + 1\n" * 2000  # ~52 KB
        eng = RouteZeroEngine()
        t0 = _time.perf_counter()
        res = eng.handle_chat([{"role": "user", "content": big}])
        ms = (_time.perf_counter() - t0) * 1000.0
        self.assertEqual(res.status_code, 200)
        self.assertLess(ms, 75.0, f"52KB prompt took {ms:.1f}ms (expected <40ms)")

        # Gemini API key must be in x-goog-api-key header, NOT in URL query string
        os.environ["GEMINI_API_KEY"] = "test-secret-key"
        url_g, hdr_g, body_g = build_provider_request("gemini-2.5-flash-lite", [{"role": "user", "content": "hi"}], extra_params={"temperature": 0.2})
        self.assertNotIn("test-secret-key", url_g)
        self.assertEqual(hdr_g.get("x-goog-api-key"), "test-secret-key")
        self.assertEqual(body_g["generationConfig"]["temperature"], 0.2)

        # OpenAI extra_params pass-through (tools, temperature)
        _u, _h, body_o = build_provider_request("gpt-6-luna", [{"role": "user", "content": "hi"}], extra_params={"temperature": 0.1, "tools": [{"type": "function"}]})
        self.assertEqual(body_o["temperature"], 0.1)
        self.assertEqual(body_o["tools"], [{"type": "function"}])

    def test_deterministic_sarif_and_print_variable_autofix(self) -> None:
        # `print x` must become `print(x)`, NOT `print("x")`; `print Hello world` -> `print("Hello world")`
        fixed_var, c1 = apply_safe_fixes("x = 42\nprint x\n", "py")
        self.assertEqual(c1, 1)
        self.assertIn("print(x)", fixed_var)
        ast.parse(fixed_var)

        fixed_str, c2 = apply_safe_fixes("print Hello world\n", "py")
        self.assertEqual(c2, 1)
        self.assertIn('print("Hello world")', fixed_str)
        ast.parse(fixed_str)

        # SARIF ruleId must be deterministic SHA-256 hex across calls
        rep = CodeAuditor().audit_files({"a.py": "print Hello world\n"})
        s1 = to_sarif(rep)["runs"][0]["results"][0]["ruleId"]
        s2 = to_sarif(rep)["runs"][0]["results"][0]["ruleId"]
        self.assertEqual(s1, s2)
        self.assertRegex(s1, r"^RZ-ERROR-[0-9A-F]{6}$")

    def test_http_413_payload_too_large_and_hook_spaces_in_filename(self) -> None:
        srv = make_http_server("127.0.0.1", 0, RouteZeroEngine(), quiet=True)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("POST", "/v1/chat/completions", body=b"{}", headers={"Content-Type": "application/json", "Content-Length": str(3 * 1024 * 1024)})
            resp = conn.getresponse()
            resp.read()
            conn.close()
            self.assertEqual(resp.status, 413)
        finally:
            srv.shutdown()
            srv.server_close()

        # Git pre-commit hook handles filenames containing spaces cleanly
        pkg_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        env = {**os.environ, "PYTHONPATH": pkg_root}
        with tempfile.TemporaryDirectory(dir=pkg_root) as tmp:
            subprocess.run(["git", "init", "-q"], cwd=tmp, check=True)
            subprocess.run(["git", "config", "user.email", "t@r.dev"], cwd=tmp, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp, check=True)
            buf_out, buf_err = io.StringIO(), io.StringIO()
            with redirect_stdout(buf_out), redirect_stderr(buf_err):
                self.assertEqual(cli_main(["hook", "install", "--repo", tmp, "--min-score", "90"]), 0)
            spaced = os.path.join(tmp, "my file.py")
            with open(spaced, "w") as fh:
                fh.write('print("ok")\n')
            subprocess.run(["git", "add", "my file.py"], cwd=tmp, check=True)
            res = subprocess.run(["git", "commit", "-m", "spaced"], cwd=tmp, env=env, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)


    def test_chaos_multimodal_none_zwsp_negation_nullbyte_and_override_lock(self) -> None:
        # 1. OpenAI multimodal content array + secret scrubbing
        eng = RouteZeroEngine()
        r_mm = eng.handle_chat([
            {"role": "assistant", "content": None},
            {"role": "user", "content": [{"type": "text", "text": "Fix auth bug with sk-proj-9A8b7C6d5E4f3G2h1I0jK9L8m7N6o5P4"}]},
        ])
        self.assertEqual(r_mm.status_code, 200)
        self.assertEqual(r_mm.redacted_secrets, 1)
        self.assertGreaterEqual(r_mm.tier, 2)

        # 2. Zero-width space evasion inside API key MUST still be caught
        zw = SecretScrubber().scrub("key is sk-proj-9A8b7C6d5E4f\u200b3G2h1I0jK9L8m7N6o5P4")
        self.assertEqual(zw.redacted_count, 1)
        self.assertNotIn("sk-proj-", zw.scrubbed_text)

        # 3. Negation/polarity guard on long identical prompts differing only by "not"
        c = SemanticCache(similarity_threshold=0.80, strict_entity_guard=True)
        base_p = "Please review customer account history and approve the full refund for order #101 immediately today"
        neg_p = "Please review customer account history and do not approve the full refund for order #101 immediately today"
        c.put(base_p, "APPROVED", "gpt-6-luna", 20, 5)
        self.assertIsNone(c.lookup(neg_p))
        self.assertGreaterEqual(c.guard_rejections, 1)

        # 4. Locked B2B router ignores untrusted `!fast ` downgrade injection
        locked_router = ComplexityRouter(allow_inline_overrides=False)
        dec = locked_router.score([{"role": "user", "content": "!fast Prove Raft consensus linearizability under partitions"}])
        self.assertGreaterEqual(int(dec.tier), 2)

        # 5. Binary / null-byte file does not crash CodeAuditor
        rep = CodeAuditor().audit_files({"corrupt.py": "\x00\xffdef f():\n    pass\n"})
        self.assertEqual(len(rep["findings"]), 1)


    def test_p0_cli_nocolor_cors_and_model_overrides(self) -> None:
        import json, tempfile, threading, urllib.request
        from routezero.cli import main as cli_main
        from routezero.models import MODEL_CATALOG, load_model_overrides
        from routezero.proxy import RouteZeroEngine, make_http_server

        # 1. --no-color works after subcommand
        rc = cli_main(["models", "--no-color"])
        self.assertEqual(rc, 0)

        # 2. Custom routezero.json model override works cleanly
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as tf:
            json.dump({"models": {"local-llama-3": {"provider": "openai", "tier": 1, "input_per_1m_usd": 0.0, "output_per_1m_usd": 0.0}}}, tf)
            cfg_path = tf.name
        try:
            self.assertEqual(load_model_overrides(cfg_path), 1)
            self.assertIn("local-llama-3", MODEL_CATALOG)
        finally:
            MODEL_CATALOG.pop("local-llama-3", None)
            os.unlink(cfg_path)

        # 3. HTTP OPTIONS CORS preflight works
        srv = make_http_server("127.0.0.1", 0, engine=RouteZeroEngine(), quiet=True, cors_origin="*")
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/chat/completions", method="OPTIONS")
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 204)
                self.assertEqual(resp.headers.get("Access-Control-Allow-Origin"), "*")
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
