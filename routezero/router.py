"""Quality-first deterministic complexity router with dev-intent floors, escalation, and inline overrides."""

from dataclasses import dataclass, field
import math
import re
from typing import Dict, List, Optional

from .models import DEFAULT_TIER_FALLBACKS, DEFAULT_TIER_PRIMARY, RoutingTier, estimate_tokens


# Genuine Tier-1 mechanical tasks where small models match frontier quality
_TRIVIAL_MECHANICAL = re.compile(
    r"\b(classify|sentiment|extract|parse json|to json|translate|tldr|bullet points|"
    r"fix grammar|spellcheck|capitalize|yes or no|label this|categorize|format csv)\b",
    re.I,
)

# Real developer work that MUST NOT be downgraded to Tier 1 even when short
_DEV_WORK_FLOOR_T2 = re.compile(
    r"\b(debug|fix|bug|error|exception|traceback|stack\s*trace|crash|failing|broken|"
    r"refactor|optimize|sql|query|regex|docker|kubernetes|k8s|react|useeffect|nextjs|"
    r"typescript|python|golang|rust|api|webhook|middleware|auth|jwt|oauth|cors|async|await|"
    r"unit test|pytest|jest|git|merge conflict|schema|migration|index|closure|memory leak)\b",
    re.I,
)

# Hard engineering / architecture / formal reasoning -> Tier 3/4
_HARD_REASONING = re.compile(
    r"\b(prove|proof|theorem|derive|invariant|asymptotic|big-o|formal|verify|z3|smt|"
    r"deadlock|race condition|distributed|consensus|raft|paxos|linearizability|"
    r"system design|architecture|trade-?off|root cause|security audit|zero-?day|exploit|"
    r"concurrency|lock-?free|sharding|replication|backpressure)\b",
    re.I,
)

_CODE_MARKERS = re.compile(
    r"(```|\bdef\s+\w+\(|\bclass\s+\w+|\bfunction\s+\w+|\bSELECT\b.+\bFROM\b|"
    r"\basync\s+def\b|\bimport\s+\w+|#include|->|=>|::|TypeError|ValueError|KeyError|SyntaxError)",
    re.I | re.S,
)

_CONSTRAINT_MARKERS = re.compile(
    r"\b(must|strictly|constraint|at least|at most|edge case|step by step|"
    r"without using|in o\(|time complexity|space complexity|production|zero downtime)\b",
    re.I,
)

_FRUSTRATION_ESCALATE = re.compile(
    r"\b(still broken|didn'?t work|does not work|doesn'?t work|wrong|try again|"
    r"not working|still failing|that'?s incorrect|no,\s*i meant)\b",
    re.I,
)


@dataclass
class RoutingDecision:
    tier: RoutingTier
    model_id: str
    fallback_models: List[str]
    complexity_score: float
    signals: Dict[str, float] = field(default_factory=dict)
    reason: str = ""
    escalated: bool = False


def _extract_msg_text(content: object) -> str:
    """Safely extract text from string, OpenAI multimodal content list, or None."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(parts)
    return ""


class ComplexityRouter:
    """Quality-first deterministic router that protects developer efficiency while cutting waste."""

    def __init__(
        self,
        profile: str = "balanced",  # "quality" | "balanced" | "eco"
        tier_primary: Optional[Dict[RoutingTier, str]] = None,
        allow_inline_overrides: bool = True,
    ) -> None:
        self.allow_inline_overrides = allow_inline_overrides
        self.profile = profile if profile in ("quality", "balanced", "eco") else "balanced"
        if self.profile == "quality":
            self.t2_threshold, self.t3_threshold, self.t4_threshold = 0.18, 0.42, 0.68
        elif self.profile == "eco":
            self.t2_threshold, self.t3_threshold, self.t4_threshold = 0.32, 0.60, 0.82
        else:  # balanced (default)
            self.t2_threshold, self.t3_threshold, self.t4_threshold = 0.24, 0.50, 0.74

        self.tier_primary = dict(DEFAULT_TIER_PRIMARY)
        if tier_primary:
            self.tier_primary.update(tier_primary)

    @staticmethod
    def _bracket_depth(text: str) -> int:
        depth = 0
        max_depth = 0
        for ch in text:
            if ch in "{[(":
                depth += 1
                if depth > max_depth:
                    max_depth = depth
            elif ch in "}])":
                depth = max(0, depth - 1)
        return max_depth

    def score(self, messages: List[Dict[str, str]]) -> RoutingDecision:
        combined = "\n".join(_extract_msg_text(m.get("content")) for m in messages if isinstance(m, dict))
        last_msg = _extract_msg_text(messages[-1].get("content")) if messages and isinstance(messages[-1], dict) else ""
        stripped = last_msg.strip()

        # 0. Inline overrides (`!fast ...`, `!pro ...`, `!max ...`) when enabled
        if self.allow_inline_overrides and stripped.startswith("!fast "):
            tier = RoutingTier.ECONOMY
            return RoutingDecision(tier, self.tier_primary[tier], list(DEFAULT_TIER_FALLBACKS[tier]), 0.10, {}, "override:!fast")
        if self.allow_inline_overrides and stripped.startswith(("!max ", "!pro ")):
            tier = RoutingTier.FRONTIER
            return RoutingDecision(tier, self.tier_primary[tier], list(DEFAULT_TIER_FALLBACKS[tier]), 0.95, {}, "override:!max")

        tokens = estimate_tokens(combined)
        turns = len(messages)

        length_signal = min(1.0, math.log1p(tokens) / math.log1p(3500)) * 0.20
        turn_signal = min(1.0, max(0, turns - 1) / 6.0) * 0.14

        depth = self._bracket_depth(combined)
        code_hits = len(_CODE_MARKERS.findall(combined))
        code_signal = min(1.0, (code_hits / 3.0) * 0.7 + (min(depth, 6) / 6.0) * 0.3) * 0.28

        dev_hits = len(_DEV_WORK_FLOOR_T2.findall(combined))
        dev_signal = min(1.0, dev_hits / 2.0) * 0.26

        hard_hits = len(_HARD_REASONING.findall(combined))
        hard_signal = min(1.0, hard_hits / 2.0) * 0.36

        constraint_hits = len(_CONSTRAINT_MARKERS.findall(combined))
        constraint_signal = min(1.0, constraint_hits / 2.0) * 0.16

        # Only apply simple-intent discount when there are ZERO dev/code/hard signals
        simple_hits = len(_TRIVIAL_MECHANICAL.findall(combined))
        simple_discount = -min(0.18, simple_hits * 0.09) if (hard_hits == 0 and dev_hits == 0 and code_hits == 0) else 0.0

        raw_score = (
            length_signal
            + turn_signal
            + code_signal
            + dev_signal
            + hard_signal
            + constraint_signal
            + simple_discount
        )
        complexity = round(max(0.0, min(1.0, raw_score)), 4)

        if complexity >= self.t4_threshold:
            tier = RoutingTier.FRONTIER
            reason = "frontier/architecture"
        elif complexity >= self.t3_threshold:
            tier = RoutingTier.STRONG
            reason = "coding/deep-debug"
        elif complexity >= self.t2_threshold:
            tier = RoutingTier.BALANCED
            reason = "coding/analysis"
        else:
            tier = RoutingTier.ECONOMY
            reason = "mechanical/simple"

        # Quality-first floor: real dev debugging/coding NEVER gets downgraded to Tier 1
        if (dev_hits >= 1 or code_hits >= 1) and tier < RoutingTier.BALANCED:
            tier = RoutingTier.BALANCED
            reason = "coding/floor-t2"
        if (dev_hits >= 2 and code_hits >= 1) and tier < RoutingTier.STRONG:
            tier = RoutingTier.STRONG
            reason = "coding/floor-t3"

        # Auto-escalation on frustrated follow-up ("still broken", "didn't work", etc.)
        escalated = False
        if _FRUSTRATION_ESCALATE.search(last_msg) and tier < RoutingTier.FRONTIER:
            tier = RoutingTier(int(tier) + 1)
            escalated = True
            reason = f"{reason}+escalated"

        return RoutingDecision(
            tier=tier,
            model_id=self.tier_primary[tier],
            fallback_models=list(DEFAULT_TIER_FALLBACKS[tier]),
            complexity_score=complexity,
            signals={
                "length": round(length_signal, 4),
                "turns": round(turn_signal, 4),
                "code": round(code_signal, 4),
                "dev_intent": round(dev_signal, 4),
                "reasoning": round(hard_signal, 4),
                "constraints": round(constraint_signal, 4),
            },
            reason=reason,
            escalated=escalated,
        )
