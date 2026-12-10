"""Zero-external-dependency semantic cache with numeric/entity collision guards and LRU/TTL."""

from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import math
import re
import threading
import time
from typing import Dict, List, Optional, Tuple

try:
    import numpy as np  # type: ignore
except ImportError:  # pragma: no cover - pure stdlib fallback
    np = None


_TOKEN_RE = re.compile(r"[a-z0-9_]+")
# Captures numbers, IDs (U-10042, #101, SKU-44B), currency, dates, and redacted placeholders
_ENTITY_RE = re.compile(
    r"(?:<REDACTED_[A-Z_]+_\d+>|#[A-Za-z0-9_-]+|\b[A-Z]{1,5}-\d+[A-Za-z0-9-]*\b|\b\d+(?:[.,:/-]\d+)*\b)"
)


_NEGATION_RE = re.compile(
    r"\b(not|no|never|none|nothing|neither|nor|cannot|can't|cant|don't|dont|doesn't|doesnt|"
    r"didn't|didnt|won't|wont|shouldn't|shouldnt|without|reject|deny|cancel|disable|false)\b",
    re.I,
)


def _negation_signature(text: str) -> Tuple[str, ...]:
    """Capture polarity/negation tokens so opposite-intent prompts never collide in semantic cache."""
    return tuple(m.lower() for m in _NEGATION_RE.findall(text[:4000]))


def _entity_signature(text: str) -> Tuple[str, ...]:
    """Extract normalized numeric/ID/entity tokens so templated prompts with different IDs never collide."""
    matches = _ENTITY_RE.findall(text)
    return tuple(m.lower() for m in matches)


def _embed_text(text: str, dim: int = 256):
    """Deterministic sub-millisecond dense vector via signed feature hashing (word + char 3-grams)."""
    normalized = " ".join(_TOKEN_RE.findall(text[:4000].lower()))
    if np is not None:
        vec = np.zeros(dim, dtype=np.float32)
    else:
        vec = [0.0] * dim

    if not normalized:
        return vec

    tokens = normalized.split()
    features: List[str] = list(tokens)
    for i in range(len(tokens) - 1):
        features.append(f"{tokens[i]}_{tokens[i + 1]}")
    compact = normalized.replace(" ", "_")
    for i in range(max(0, len(compact) - 2)):
        features.append("c:" + compact[i : i + 3])

    for feat in features:
        digest = hashlib.blake2b(feat.encode("utf-8"), digest_size=8).digest()
        h = int.from_bytes(digest, "little")
        idx = h % dim
        sign = 1.0 if ((h >> 63) & 1) == 0 else -1.0
        weight = 2.0 if not feat.startswith("c:") else 0.35
        vec[idx] += sign * weight

    if np is not None:
        norm = float(np.linalg.norm(vec))
        if norm > 0.0:
            vec /= norm
    else:
        norm = math.sqrt(sum(v * v for v in vec))
        if norm > 0.0:
            vec = [v / norm for v in vec]
    return vec


def _dot(a, b) -> float:
    if np is not None:
        return float(np.dot(a, b))
    return sum(x * y for x, y in zip(a, b))


def _is_nonzero(vec) -> bool:
    if np is not None:
        return bool(np.any(vec))
    return any(v != 0.0 for v in vec)


@dataclass
class CacheEntry:
    key: str
    namespace: str
    prompt: str
    response_text: str
    model_id: str
    vector: object
    entity_sig: Tuple[str, ...]
    neg_sig: Tuple[str, ...]
    created_at: float
    saved_tokens_in: int
    saved_tokens_out: int
    hits: int = 0


@dataclass
class CacheHit:
    response_text: str
    original_model_id: str
    similarity: float
    exact: bool
    cache_key: str


class SemanticCache:
    """Tenant-isolated exact + cosine semantic cache with numeric/entity collision guard."""

    def __init__(
        self,
        similarity_threshold: float = 0.88,
        max_entries: int = 2048,
        ttl_seconds: float = 3600.0,
        dim: int = 256,
        strict_entity_guard: bool = True,
    ) -> None:
        self.similarity_threshold = similarity_threshold
        self.max_entries = max_entries
        self.ttl_seconds = ttl_seconds
        self.dim = dim
        self.strict_entity_guard = strict_entity_guard
        self._lock = threading.RLock()
        self._entries: OrderedDict[str, CacheEntry] = OrderedDict()
        self.guard_rejections = 0

    def _evict_expired(self, now: float) -> None:
        expired = [k for k, v in self._entries.items() if (now - v.created_at) > self.ttl_seconds]
        for k in expired:
            del self._entries[k]

    @staticmethod
    def _exact_key(prompt: str, namespace: str = "default") -> str:
        canonical = " ".join(prompt.strip().lower().split())
        return hashlib.sha256(f"{namespace}::{canonical}".encode("utf-8")).hexdigest()[:24]

    def lookup(self, prompt: str, namespace: str = "default", now: Optional[float] = None) -> Optional[CacheHit]:
        with self._lock:
            return self._lookup_locked(prompt, namespace, now)

    def _lookup_locked(self, prompt: str, namespace: str = "default", now: Optional[float] = None) -> Optional[CacheHit]:
        ts = time.time() if now is None else now
        self._evict_expired(ts)

        exact_key = self._exact_key(prompt, namespace)
        if exact_key in self._entries:
            entry = self._entries[exact_key]
            entry.hits += 1
            self._entries.move_to_end(exact_key)
            return CacheHit(
                response_text=entry.response_text,
                original_model_id=entry.model_id,
                similarity=1.0,
                exact=True,
                cache_key=exact_key,
            )

        if not self._entries:
            return None

        query_vec = _embed_text(prompt, dim=self.dim)
        if not _is_nonzero(query_vec):
            return None
        query_sig = _entity_signature(prompt)
        query_neg = _negation_signature(prompt)

        best_entry: Optional[CacheEntry] = None
        best_sim = -1.0
        for entry in self._entries.values():
            # Enforce strict per-tenant isolation so Tenant A never reads Tenant B's cache
            if entry.namespace != namespace:
                continue
            sim = _dot(query_vec, entry.vector)
            if sim >= self.similarity_threshold:
                if self.strict_entity_guard and (entry.entity_sig != query_sig or entry.neg_sig != query_neg):
                    self.guard_rejections += 1
                    continue
                if sim > best_sim:
                    best_sim = sim
                    best_entry = entry

        if best_entry is not None:
            best_entry.hits += 1
            self._entries.move_to_end(best_entry.key)
            return CacheHit(
                response_text=best_entry.response_text,
                original_model_id=best_entry.model_id,
                similarity=round(best_sim, 4),
                exact=False,
                cache_key=best_entry.key,
            )
        return None

    def put(
        self,
        prompt: str,
        response_text: str,
        model_id: str,
        tokens_in: int,
        tokens_out: int,
        namespace: str = "default",
        now: Optional[float] = None,
    ) -> str:
        with self._lock:
            return self._put_locked(prompt, response_text, model_id, tokens_in, tokens_out, namespace, now)

    def _put_locked(
        self,
        prompt: str,
        response_text: str,
        model_id: str,
        tokens_in: int,
        tokens_out: int,
        namespace: str = "default",
        now: Optional[float] = None,
    ) -> str:
        ts = time.time() if now is None else now
        self._evict_expired(ts)
        key = self._exact_key(prompt, namespace)
        vec = _embed_text(prompt, dim=self.dim)
        sig = _entity_signature(prompt)
        neg = _negation_signature(prompt)
        self._entries[key] = CacheEntry(
            key=key,
            namespace=namespace,
            prompt=prompt,
            response_text=response_text,
            model_id=model_id,
            vector=vec,
            entity_sig=sig,
            neg_sig=neg,
            created_at=ts,
            saved_tokens_in=tokens_in,
            saved_tokens_out=tokens_out,
        )
        self._entries.move_to_end(key)
        while len(self._entries) > self.max_entries:
            self._entries.popitem(last=False)
        return key

    def stats(self) -> Dict[str, float]:
        with self._lock:
            return {
            "entries": len(self._entries),
            "max_entries": self.max_entries,
            "threshold": self.similarity_threshold,
            "guard_rejections": self.guard_rejections,
        }
