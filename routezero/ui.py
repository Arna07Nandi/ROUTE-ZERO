"""Minimal, compiler-grade terminal output (like ruff/ripgrep) with opt-in tree and HTML map."""

import html as _html
import os
import sys
from typing import Dict, List


def use_color(no_color_flag: bool = False) -> bool:
    if no_color_flag or os.environ.get("NO_COLOR"):
        return False
    return sys.stdout.isatty() or bool(os.environ.get("FORCE_COLOR"))


class Theme:
    """Restrained terminal colors: bold, dim, red (errors), yellow (warnings), cyan (paths)."""

    def __init__(self, enabled: bool = True) -> None:
        self.enabled = enabled

    def _c(self, code: str, text: str) -> str:
        return f"\033[{code}m{text}\033[0m" if self.enabled else text

    def bold(self, text: str) -> str:
        return self._c("1", text)

    def dim(self, text: str) -> str:
        return self._c("90", text)

    def path(self, text: str) -> str:
        return self._c("36", text)

    def ok(self, text: str) -> str:
        return self._c("32", text)

    def err(self, text: str) -> str:
        return self._c("31;1", text)

    def warn(self, text: str) -> str:
        return self._c("33", text)


def _rel_path(path: str) -> str:
    try:
        rel = os.path.relpath(path)
        return rel if len(rel) < len(path) else path
    except ValueError:
        return path


def render_compact_audit(report: Dict[str, object], theme: Theme, elapsed_ms: float = 0.0, verbose: bool = False) -> str:
    """Ruff/tsc-style column-aligned, IDE-clickable `file:line  CAT  title  -> fix` output."""
    findings: List[Dict[str, object]] = sorted(
        report["findings"], key=lambda x: (str(x["file"]), int(x["line"]))
    )
    n_files = len(report["files"])
    score = int(report["health_score"])

    if not findings:
        return f"{theme.ok('ok')}  {n_files} files · 0 issues · {score}/100 ({elapsed_ms:.1f}ms)"

    locs = [f"{_rel_path(str(item['file']))}:{item['line']}" for item in findings]
    loc_w = min(44, max(len(l) for l in locs))

    lines: List[str] = []
    for loc, item in zip(locs, findings):
        cat = str(item["category"])
        sev = str(item["severity"])
        tag = theme.err(f"{cat:<6}") if sev == "HIGH" else theme.warn(f"{cat:<6}") if sev == "MED" else theme.dim(f"{cat:<6}")
        padded_loc = f"{loc:<{loc_w}}"
        lines.append(f"{theme.path(padded_loc)}  {tag}  {item['title']}  {theme.dim('-> ' + str(item['fix']))}")
        if verbose:
            chain = " -> ".join(item["impact_chain"][1:])
            lines.append(f"  {theme.dim('why:')}    {item['why_it_affects']}")
            lines.append(f"  {theme.dim('impact:')} {chain}")

    counts: Dict[str, int] = {}
    for f in findings:
        k = str(f["category"]).lower()
        counts[k] = counts.get(k, 0) + 1
    breakdown = ", ".join(f"{v} {k}" for k, v in counts.items())
    lines.append("")
    lines.append(f"{theme.bold(f'{len(findings)} issues')} ({breakdown}) · {n_files} files · {score}/100 ({elapsed_ms:.1f}ms)")
    return "\n".join(lines)


def render_styled_mindmap(report: Dict[str, object], theme: Theme) -> str:
    """Opt-in ASCII impact tree (--tree) showing File -> Issue -> Impact Cascade."""
    score = int(report["health_score"])
    findings: List[Dict[str, object]] = report["findings"]
    relations: List[Dict[str, str]] = report["relations"]
    out = [f"RouteZero Impact Tree ({len(report['files'])} files, {len(findings)} issues, score {score}/100)"]

    if relations:
        out.append(theme.dim("├── ") + "Dependencies")
        for idx, rel in enumerate(relations):
            branch = "└── " if idx == len(relations) - 1 else "├── "
            out.append(theme.dim("│   " + branch) + f"{rel['from']} -> {rel['to']}")

    by_file: Dict[str, List[Dict[str, object]]] = {}
    for f in findings:
        by_file.setdefault(str(f["file"]), []).append(f)

    if not by_file:
        out.append(theme.dim("└── ") + theme.ok("0 issues"))
        return "\n".join(out)

    fnames = list(by_file.keys())
    for fi, fname in enumerate(fnames):
        f_branch = "└── " if fi == len(fnames) - 1 else "├── "
        f_pipe = "    " if fi == len(fnames) - 1 else "│   "
        out.append(theme.dim(f_branch) + theme.path(fname))
        items = by_file[fname]
        for ii, item in enumerate(items):
            i_branch = "└── " if ii == len(items) - 1 else "├── "
            i_pipe = "    " if ii == len(items) - 1 else "│   "
            sev = str(item["severity"])
            badge = theme.err(f"[{item['category']}]") if sev == "HIGH" else theme.warn(f"[{item['category']}]")
            chain = " -> ".join(item["impact_chain"][1:])
            out.append(f"{theme.dim(f_pipe + i_branch)}{badge} L{item['line']}: {item['title']}")
            out.append(f"{theme.dim(f_pipe + i_pipe + '├── why:')} {item['why_it_affects']}")
            out.append(f"{theme.dim(f_pipe + i_pipe + '├── impact:')} {chain}")
            out.append(f"{theme.dim(f_pipe + i_pipe + '└── fix:')} {item['fix']}")
    return "\n".join(out)


def render_html_mindmap(report: Dict[str, object]) -> str:
    """Export a standalone self-contained HTML Impact Mind Map from CLI audit results."""
    findings = report["findings"]
    score = report["health_score"]
    rows = []
    for item in findings:
        chain = " &rarr; ".join(_html.escape(c) for c in item["impact_chain"])
        rows.append(
            f"<div class='card'><div class='meta'><span class='badge {item['severity'].lower()}'>{_html.escape(item['category'])} · {_html.escape(item['severity'])}</span>"
            f"<code>{_html.escape(item['file'])}:{item['line']}</code></div>"
            f"<h3>{_html.escape(item['title'])}</h3>"
            f"<p><strong>Why:</strong> {_html.escape(item['why_it_affects'])}</p>"
            f"<p class='chain'>{chain}</p>"
            f"<p class='fix'><strong>Fix:</strong> {_html.escape(item['fix'])}</p></div>"
        )
    body = "\n".join(rows) if rows else "<p class='clean'>0 issues detected.</p>"
    return (
        "<!DOCTYPE html><html lang='en'><head><meta charset='UTF-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>RouteZero Impact Map ({score}/100)</title><style>"
        "body{font-family:Inter,system-ui,sans-serif;background:#EEF2F6;color:#16130B;max-width:860px;margin:40px auto;padding:0 20px}"
        "h1{font-size:24px;margin-bottom:4px}.sub{color:#475569;font-size:14px;margin-bottom:24px}"
        ".card{background:rgba(255,255,255,.88);border:1px solid #CBD5E1;border-radius:18px;padding:18px;margin-bottom:14px}"
        ".meta{display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:8px}"
        ".badge{font-family:monospace;font-size:11px;font-weight:700;padding:3px 10px;border-radius:99px}"
        ".high{background:#FCE7EC;color:#7A3F4D}.med{background:#FEF3C7;color:#92400E}.low{background:#E0F2FE;color:#1F4970}"
        "h3{margin:0 0 6px;font-size:15px}p{margin:4px 0;font-size:13px;line-height:1.5}"
        ".chain{font-family:monospace;color:#1F4970;background:#F1F5F9;padding:8px 10px;border-radius:10px}"
        ".clean{padding:28px;background:#fff;border-radius:18px;text-align:center;font-weight:600;color:#1F4970}"
        "</style></head><body>"
        f"<h1>RouteZero Impact Map — {score}/100</h1>"
        f"<p class='sub'>{len(report['files'])} files · {len(findings)} issues</p>{body}</body></html>"
    )
