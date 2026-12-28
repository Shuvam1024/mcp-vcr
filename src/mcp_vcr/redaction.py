"""Secret redaction applied to cassettes before they are written.

Two rule families run over every value in a JSON structure:

* key rules replace the whole value of a sensitive key (``api_key``, ``password``...).
* value rules replace secret-looking substrings (bearer tokens, provider keys, JWTs...).

Redaction is deterministic and idempotent: redacting an already redacted structure is a
no-op, so matching between a redacted cassette and a redacted live request is stable.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

PLACEHOLDER = "[REDACTED:{name}]"

_SENSITIVE_KEY = re.compile(
    r"(?:^|_)(?:api_?key|apikey|access_?key|token|secret|client_secret|password|passwd|"
    r"authorization|cookie|set_cookie|private_key|session_?id|refresh_token|access_token)$"
)


@dataclass(frozen=True, slots=True)
class ValueRule:
    name: str
    pattern: re.Pattern[str]
    keep_prefix_group: bool = False

    def apply(self, text: str) -> tuple[str, int]:
        replacement = PLACEHOLDER.format(name=self.name)
        if self.keep_prefix_group:
            return self.pattern.subn(lambda m: m.group(1) + replacement, text)
        return self.pattern.subn(replacement, text)


BUILTIN_RULES: tuple[ValueRule, ...] = (
    ValueRule(
        "private_key",
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
    ),
    ValueRule("bearer", re.compile(r"(?i)(\bbearer\s+)[A-Za-z0-9\-._~+/]{8,}=*"), True),
    ValueRule("anthropic_key", re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{16,}")),
    ValueRule("openai_key", re.compile(r"\bsk-(?:proj-|svcacct-)?[A-Za-z0-9_\-]{20,}")),
    ValueRule(
        "github_token",
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"),
    ),
    ValueRule("aws_access_key_id", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ValueRule("slack_token", re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}")),
    ValueRule(
        "jwt",
        re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}"),
    ),
)


def _normalise_key(key: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", key.lower()).strip("_")


@dataclass
class Redactor:
    """Scrub secrets from JSON-like structures."""

    extra_keys: Iterable[str] = ()
    extra_patterns: Iterable[str | tuple[str, str]] = ()
    use_builtin_rules: bool = True
    use_builtin_keys: bool = True
    _keys: frozenset[str] = field(init=False, repr=False)
    _rules: tuple[ValueRule, ...] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._keys = frozenset(_normalise_key(k) for k in self.extra_keys)
        rules: list[ValueRule] = list(BUILTIN_RULES) if self.use_builtin_rules else []
        for i, item in enumerate(self.extra_patterns):
            name, pattern = item if isinstance(item, tuple) else (f"custom_{i}", item)
            rules.append(ValueRule(name, re.compile(pattern)))
        self._rules = tuple(rules)

    def is_sensitive_key(self, key: str) -> bool:
        norm = _normalise_key(key)
        if norm in self._keys:
            return True
        return self.use_builtin_keys and bool(_SENSITIVE_KEY.search(norm))

    def redact_text(self, text: str) -> tuple[str, int]:
        total = 0
        for rule in self._rules:
            text, n = rule.apply(text)
            total += n
        return text, total

    def redact(self, obj: Any) -> tuple[Any, int]:
        """Return a redacted deep copy of obj and the number of redactions made."""
        counter = [0]
        result = self._walk(obj, counter)
        return result, counter[0]

    def _walk(self, obj: Any, counter: list[int]) -> Any:
        if isinstance(obj, dict):
            out: dict[str, Any] = {}
            for key, value in obj.items():
                if isinstance(key, str) and self._should_mask(key, value):
                    out[key] = PLACEHOLDER.format(name=_normalise_key(key))
                    counter[0] += 1
                else:
                    out[key] = self._walk(value, counter)
            return out
        if isinstance(obj, list):
            return [self._walk(v, counter) for v in obj]
        if isinstance(obj, str):
            text, n = self.redact_text(obj)
            counter[0] += n
            return text
        return obj

    def _should_mask(self, key: str, value: Any) -> bool:
        if value is None or isinstance(value, bool) or value == "":
            return False
        if isinstance(value, str) and value.startswith("[REDACTED:"):
            return False
        return self.is_sensitive_key(key)


DEFAULT_REDACTOR = Redactor()
