"""RouteZero CLI — crisp, zero-fluff developer commands for routing, auditing, watching, and hooks."""

import argparse
import json
import os
import stat
import sys
import time
from typing import Dict, List, Optional

from . import __version__
from .auditor import AuditFinding, CodeAuditor, apply_safe_fixes, generate_cto_fix_prompt, to_sarif
from .models import MODEL_CATALOG
from .proxy import RouteZeroEngine, run_server
from .router import ComplexityRouter
from .store import TelemetryStore
from .ui import Theme, render_compact_audit, render_html_mindmap, render_styled_mindmap, use_color


_HOOK_MARKER = "# >>> routezero pre-commit hook >>>"


def _load_repo_config(cwd: str = ".") -> Dict[str, object]:
    """Load optional .routezero.json project defaults if present."""
    cfg_path = os.path.join(cwd, ".routezero.json")
    if not os.path.isfile(cfg_path):
        return {}
    try:
        with open(cfg_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _cmd_audit(args: argparse.Namespace) -> int:
    theme = Theme(use_color(args.no_color))
    auditor = CodeAuditor()
    targets = args.paths or ["."]
    paths, missing = auditor.collect_paths(targets)
    if missing:
        print(f"warning: not found: {', '.join(missing)}", file=sys.stderr)
    if not paths:
        print(f"error: no supported code files in {', '.join(targets)}", file=sys.stderr)
        return 1

    file_map: Dict[str, str] = {}
    total_fixes = 0
    for p in paths:
        try:
            with open(p, "r", encoding="utf-8", errors="ignore") as fh:
                content = fh.read()
        except OSError as exc:
            print(f"warning: unreadable {p}: {exc}", file=sys.stderr)
            continue

        if args.fix:
            ext = os.path.splitext(p.lower())[1].lstrip(".")
            updated, count = apply_safe_fixes(content, ext)
            if count > 0:
                with open(p, "w", encoding="utf-8") as fh:
                    fh.write(updated)
                content = updated
                total_fixes += count
        file_map[p] = content

    if args.fix and total_fixes:
        print(f"{theme.ok('fixed')} {total_fixes} issue(s)")

    t0 = time.perf_counter()
    report = auditor.audit_files(file_map)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    if args.map:
        with open(args.map, "w", encoding="utf-8") as fh:
            fh.write(render_html_mindmap(report))
        print(f"wrote {args.map}")

    if args.sarif:
        with open(args.sarif, "w", encoding="utf-8") as fh:
            json.dump(to_sarif(report), fh, indent=2)
        print(f"wrote {args.sarif}")

    if args.cto_prompt:
        findings = report.get("findings", [])
        if not findings:
            print(f"{theme.ok('ok')} 0 issues — no CTO fix prompts needed.")
        else:
            for idx, item in enumerate(findings, 1):
                f_obj = AuditFinding(
                    category=str(item.get("category", "BUG")),
                    severity=str(item.get("severity", "MEDIUM")),
                    file=str(item.get("file", "<unknown>")),
                    line=int(item.get("line", 1)),
                    title=str(item.get("title", "")),
                    snippet=str(item.get("snippet", "")),
                    why_it_affects=str(item.get("why_it_affects", "")),
                    impact_chain=list(item.get("impact_chain", [])),
                    fix=str(item.get("fix", "")),
                )
                pkg = generate_cto_fix_prompt(f_obj)
                print(
                    f"=== [{idx}/{len(findings)}] {f_obj.file}:{f_obj.line} "
                    f"(Tier {pkg['recommended_tier']} · {pkg['recommended_model']} · "
                    f"save ~{pkg['est_savings_vs_frontier_pct']}% vs frontier) ==="
                )
                print(pkg["cto_prompt"])
                print()
    elif args.json:
        out = json.dumps(report, indent=2)
        if args.json == "-":
            print(out)
        else:
            with open(args.json, "w", encoding="utf-8") as fh:
                fh.write(out)
            print(f"wrote {args.json}")
    elif args.tree:
        print(render_styled_mindmap(report, theme))
    else:
        print(render_compact_audit(report, theme, elapsed_ms=elapsed_ms, verbose=args.verbose))

    if args.min_score is not None and report["health_score"] < args.min_score:
        return 2
    return 0


def _cmd_stats(args: argparse.Namespace) -> int:
    theme = Theme(use_color(args.no_color))
    store = TelemetryStore(db_path=args.db)
    try:
        s = store.summarize(days=args.days)
    finally:
        store.close()

    if args.json:
        print(json.dumps(s, indent=2))
        return 0

    # Clean Python 3.11-safe formatting (no nested quotes in f-strings)
    saved_txt = f"${s['saved_usd']:.4f} ({s['savings_pct']}%)"
    print(
        f"last {s['days']}d  reqs={s['total_requests']}  "
        f"spent=${s['actual_usd']:.4f}  baseline=${s['baseline_usd']:.4f}  "
        f"saved={theme.ok(saved_txt)}  cache={s['cache_hits']}  "
        f"failovers={s['failovers']}  halted={s['breaker_blocks']}  "
        f"avg={s['avg_overhead_ms']:.2f}ms"
    )
    for row in s["by_client"]:
        print(f"  {row['client_id']:<18} {row['requests']:>5} reqs  saved=${row['saved_usd']:.4f}")
    return 0


def _cmd_watch(args: argparse.Namespace) -> int:
    theme = Theme(use_color(args.no_color))
    auditor = CodeAuditor()
    targets = args.paths or ["."]
    print(f"watching {', '.join(targets)} (Ctrl+C to stop)")
    mtimes: Dict[str, float] = {}
    running = True
    try:
        while running:
            paths, _ = auditor.collect_paths(targets)
            changed = []
            for p in paths:
                try:
                    mt = os.path.getmtime(p)
                except OSError:
                    continue
                if mtimes.get(p) != mt:
                    mtimes[p] = mt
                    changed.append(p)
            if changed:
                fmap = {}
                for p in changed:
                    try:
                        with open(p, "r", encoding="utf-8", errors="ignore") as fh:
                            fmap[p] = fh.read()
                    except OSError:
                        continue
                t0 = time.perf_counter()
                rep = auditor.audit_files(fmap)
                ms = (time.perf_counter() - t0) * 1000.0
                print(render_compact_audit(rep, theme, elapsed_ms=ms, verbose=args.verbose))
            if args.once:
                return 0
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    theme = Theme(use_color(args.no_color))
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    hook_path = os.path.abspath(os.path.join(args.repo, ".git", "hooks", "pre-commit"))
    hook_state = theme.ok("installed") if os.path.exists(hook_path) else theme.warn("not installed")
    print(f"python    {py_ver}")
    print(f"git-hook  {hook_state}")
    for env_var in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "ROUTEZERO_WEBHOOK_URL"):
        state_lbl = theme.ok("set") if os.environ.get(env_var) else theme.dim("unset")
        print(f"{env_var:<22} {state_lbl}")
    print("\nproxy setup:")
    print("  routezero start --shadow --profile quality &")
    print("  export OPENAI_BASE_URL=http://127.0.0.1:8088/v1")
    return 0


def _cmd_route(args: argparse.Namespace) -> int:
    theme = Theme(use_color(args.no_color))
    if args.baseline not in MODEL_CATALOG:
        valid = ", ".join(sorted(MODEL_CATALOG.keys()))
        print(f"error: unknown baseline '{args.baseline}'. valid: {valid}", file=sys.stderr)
        return 1
    prompt = " ".join(args.prompt).strip()
    if not prompt:
        print("error: prompt cannot be empty.", file=sys.stderr)
        return 1
    router = ComplexityRouter(profile=args.profile)
    engine = RouteZeroEngine(baseline_model=args.baseline, router=router)
    res = engine.handle_chat([{"role": "user", "content": prompt}], skip_cache=args.no_cache)
    saved_s = f"${res.saved_usd:.5f}"
    print(
        f"{theme.bold(res.model_used)}  T{res.tier}  score={res.complexity_score}  "
        f"cost=${res.actual_cost_usd:.5f}  saved={theme.ok(saved_s)}  "
        f"scrubbed={res.redacted_secrets}  {res.overhead_ms:.2f}ms"
    )
    return 0


def _cmd_models(args: argparse.Namespace) -> int:
    print(f"{'MODEL':<24} {'PROVIDER':<11} {'TIER':<6} {'IN $/1M':>9} {'OUT $/1M':>10}")
    for spec in sorted(MODEL_CATALOG.values(), key=lambda s: (int(s.tier), s.input_per_1m_usd)):
        print(f"{spec.model_id:<24} {spec.provider:<11} T{int(spec.tier):<5} ${spec.input_per_1m_usd:>8.2f} ${spec.output_per_1m_usd:>9.2f}")
    return 0


def _cmd_hook(args: argparse.Namespace) -> int:
    repo_root = os.path.abspath(args.repo)
    git_dir = os.path.join(repo_root, ".git")
    if not os.path.isdir(git_dir):
        print(f"error: no .git directory in {repo_root}", file=sys.stderr)
        return 1

    hooks_dir = os.path.join(git_dir, "hooks")
    os.makedirs(hooks_dir, exist_ok=True)
    hook_path = os.path.join(hooks_dir, "pre-commit")

    if args.action == "uninstall":
        if not os.path.exists(hook_path):
            return 0
        with open(hook_path, "r", encoding="utf-8", errors="ignore") as fh:
            if _HOOK_MARKER not in fh.read():
                print("error: existing pre-commit hook is not managed by routezero", file=sys.stderr)
                return 1
        os.remove(hook_path)
        print(f"removed {hook_path}")
        return 0

    script = (
        "#!/bin/sh\n"
        f"{_HOOK_MARKER}\n"
        "set -eu\n"
        'if command -v routezero >/dev/null 2>&1; then\n'
        '  RZ_CMD="routezero"\n'
        'elif [ -x "$HOME/.local/bin/routezero" ]; then\n'
        '  RZ_CMD="$HOME/.local/bin/routezero"\n'
        'else\n'
        '  RZ_CMD="python3 -m routezero"\n'
        'fi\n'
        'STAGED=$(git diff --cached --name-only --diff-filter=ACM)\n'
        'if [ -z "$STAGED" ]; then exit 0; fi\n'
        f'git diff --cached --name-only --diff-filter=ACM -z | xargs -0 $RZ_CMD audit --min-score {args.min_score}\n'
    )
    with open(hook_path, "w", encoding="utf-8") as fh:
        fh.write(script)
    mode = os.stat(hook_path).st_mode
    os.chmod(hook_path, mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    print(f"installed {hook_path} (min-score={args.min_score})")
    return 0


def _cmd_start(args: argparse.Namespace) -> int:
    if args.baseline not in MODEL_CATALOG:
        valid = ", ".join(sorted(MODEL_CATALOG.keys()))
        print(f"error: unknown baseline '{args.baseline}'. valid: {valid}", file=sys.stderr)
        return 1
    try:
        run_server(
            host=args.host,
            port=args.port,
            baseline_model=args.baseline,
            profile=args.profile,
            shadow_mode=args.shadow,
            db_path=args.db,
            webhook_url=args.webhook,
            cors_origin=getattr(args, 'cors', None),
        )
    except KeyboardInterrupt:
        pass
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="routezero",
        description="RouteZero: fast local LLM router and static code auditor.",
    )
    parser.add_argument("-V", "--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--no-color", action="store_true", help="Disable ANSI colors")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--no-color", action="store_true", default=argparse.SUPPRESS, help="Disable ANSI colors")
    sub = parser.add_subparsers(dest="command", required=True)

    p_audit = sub.add_parser("audit", parents=[common], help="Audit files/folders (compact ruff-style output by default).")
    p_audit.add_argument("paths", nargs="*", help="Files or directories (default: '.')")
    p_audit.add_argument("-v", "--verbose", action="store_true", help="Include why/impact details inline")
    p_audit.add_argument("--tree", action="store_true", help="Print ASCII impact tree")
    p_audit.add_argument("--json", metavar="FILE", help="Write JSON report (or '-' for stdout)")
    p_audit.add_argument("--map", metavar="HTML_FILE", help="Write standalone HTML impact map")
    p_audit.add_argument("--sarif", metavar="SARIF_FILE", help="Write SARIF 2.1.0 for GitHub PRs")
    p_audit.add_argument("--fix", action="store_true", help="Auto-patch safe issues in place")
    p_audit.add_argument("--cto-prompt", action="store_true", help="Emit zero-slop CTO fix prompts with cheapest model tier")
    p_audit.add_argument("--min-score", type=int, default=None, help="Exit 2 if health score < N")
    p_audit.set_defaults(func=_cmd_audit)

    p_stats = sub.add_parser("stats", parents=[common], help="Show persistent SQLite spend & savings stats.")
    p_stats.add_argument("--days", type=int, default=7)
    p_stats.add_argument("--db", default=None)
    p_stats.add_argument("--json", action="store_true")
    p_stats.set_defaults(func=_cmd_stats)

    p_watch = sub.add_parser("watch", parents=[common], help="Re-audit modified files on save.")
    p_watch.add_argument("paths", nargs="*")
    p_watch.add_argument("-v", "--verbose", action="store_true")
    p_watch.add_argument("--interval", type=float, default=0.8)
    p_watch.add_argument("--once", action="store_true")
    p_watch.set_defaults(func=_cmd_watch)

    p_doc = sub.add_parser("doctor", parents=[common], help="Check local env, keys, and hook status.")
    p_doc.add_argument("--repo", default=".")
    p_doc.set_defaults(func=_cmd_doctor)

    p_route = sub.add_parser("route", parents=[common], help="Route a prompt (supports !fast and !max prefixes).")
    p_route.add_argument("prompt", nargs="+")
    cfg = _load_repo_config()
    p_route.add_argument("--profile", choices=["quality", "balanced", "eco"], default=str(cfg.get("profile", "balanced")))
    p_route.add_argument("--baseline", default="gpt-6.1-sol")
    p_route.add_argument("--no-cache", action="store_true")
    p_route.set_defaults(func=_cmd_route)

    p_models = sub.add_parser("models", parents=[common], help="List models and per-1M-token rates.")
    p_models.set_defaults(func=_cmd_models)

    p_hook = sub.add_parser("hook", parents=[common], help="Install or uninstall git pre-commit hook.")
    p_hook.add_argument("action", choices=["install", "uninstall"])
    p_hook.add_argument("--repo", default=".")
    p_hook.add_argument("--min-score", type=int, default=80)
    p_hook.set_defaults(func=_cmd_hook)

    p_start = sub.add_parser("start", parents=[common], help="Start local OpenAI-compatible proxy.")
    p_start.add_argument("--host", default="127.0.0.1")
    p_start.add_argument("--port", type=int, default=8088)
    p_start.add_argument("--profile", choices=["quality", "balanced", "eco"], default=str(cfg.get("profile", "balanced")))
    p_start.add_argument("--baseline", default="gpt-6.1-sol")
    p_start.add_argument("--shadow", action="store_true")
    p_start.add_argument("--db", default=None)
    p_start.add_argument("--webhook", default=None)
    p_start.add_argument("--cors", default=None, help="Enable CORS Access-Control-Allow-Origin (e.g. '*')")
    p_start.set_defaults(func=_cmd_start)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
