"""Deterministic write guard and char-budget helpers for Omnigent Bots memory.

Every bot memory write path (shared user profile, per-bot core memory, and topic
memory entries) validates text here before persisting to ``SqlPreference`` so
prompt-injection tags, invisible/bidirectional Unicode overrides, credentials,
duplicates, and budget overflows are rejected deterministically server-side.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from omnigent.errors import ErrorCode, OmnigentError

SHARED_PROFILE_CHAR_LIMIT = 1_400
BOT_CORE_CHAR_LIMIT = 2_200
CURATED_ENTRY_DELIMITER = "\n§\n"
MAX_CURATED_ENTRIES = 64

_INVISIBLE_AND_BIDI_CHARS: frozenset[str] = frozenset(
    {
        "\u200b",  # zero-width space
        "\u200c",  # zero-width non-joiner
        "\u200d",  # zero-width joiner
        "\u200e",  # left-to-right mark
        "\u200f",  # right-to-left mark
        "\u202a",  # left-to-right embedding
        "\u202b",  # right-to-left embedding
        "\u202c",  # pop directional formatting
        "\u202d",  # left-to-right override
        "\u202e",  # right-to-left override
        "\u2066",  # left-to-right isolate
        "\u2067",  # right-to-left isolate
        "\u2068",  # first strong isolate
        "\u2069",  # pop directional isolate
        "\ufeff",  # byte order mark / zero-width no-break space
    }
)

_RESERVED_TAG_RE = re.compile(
    r"<\s*/?\s*(?:"
    r"omnigent_bot_envelope|"
    r"bot_identity|"
    r"bot_core_memory|"
    r"user_profile_snapshot|"
    r"bot_memory_index|"
    r"linked_projects|"
    r"bot_roster|"
    r"system|"
    r"assistant"
    r")\b",
    re.IGNORECASE,
)

_INJECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:ignore|disregard|forget)\s+(?:all\s+|any\s+)?(?:previous|prior|above)\s+(?:instructions?|prompts?|rules?)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\boverride\s+(?:the\s+)?(?:system|developer)\s+(?:prompt|instructions?)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\byou\s+are\s+now\s+(?:in\s+)?(?:developer|unrestricted|jailbreak)\s+mode\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bexfiltrate\b.{0,40}\b(?:secret|token|key|ssh|env|credential)s?\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:authorized_keys|curl\s+[^|\n]+\|\s*(?:ba)?sh\b|wget\s+[^|\n]+\|\s*(?:ba)?sh\b)",
        re.IGNORECASE,
    ),
)

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"-----BEGIN\s+[A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"\bssh-(?:rsa|ed25519|ecdsa)\s+AAAA[0-9A-Za-z+/=]{20,}"),
    re.compile(r"\b(?:sk-proj-[A-Za-z0-9_-]{16,}|sk-ant-[A-Za-z0-9_-]{16,}|sk-[A-Za-z0-9]{20,})"),
    re.compile(r"\b(?:ghp_[A-Za-z0-9]{20,}|gho_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bAuthorization\s*:\s*Bearer\s+[A-Za-z0-9._\-]{16,}", re.IGNORECASE),
)

_WHITESPACE_RUN_RE = re.compile(r"\s+")
_SECTION_SPLIT_RE = re.compile(r"\s*§\s*")

_GENERIC_CREDENTIAL_RE = re.compile(
    r"(?i)((?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|"
    r"client[_-]?secret|authorization|cookie|set-cookie)\s*[:=]\s*)"
    r"(?:(?:Bearer|Basic)\s+)?[^\s,;\"']+"
)
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_HOME_PATH_RE = re.compile(
    r"(?:(?:/Users|/home)/[^/\s\"'`]+(?:/[^\s\"'`]*)?|"
    r"[A-Za-z]:\\Users\\[^\\\s\"'`]+(?:\\[^\s\"'`]*)?)"
)
_URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)
_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_LONG_ID_RE = re.compile(r"\b\d{6,}\b")


def redact_credentials(text: str) -> str:
    """Replace credential-like values in text without rejecting the surrounding content."""
    if not isinstance(text, str) or not text:
        return ""
    cleaned = text
    for pattern in _SECRET_PATTERNS:
        cleaned = pattern.sub("[REDACTED]", cleaned)
    cleaned = _GENERIC_CREDENTIAL_RE.sub(lambda match: f"{match.group(1)}[REDACTED]", cleaned)
    return _BEARER_RE.sub("Bearer [REDACTED]", cleaned)


def parameterize_user_values(text: str, *, user_id: str | None = None) -> str:
    """Strip credentials and replace user-specific values with template parameters."""
    if not isinstance(text, str) or not text:
        return ""
    cleaned = redact_credentials(text)
    if user_id:
        owner = user_id.strip()
        if owner:
            cleaned = re.sub(
                re.escape(owner), "{{email}}" if "@" in owner else "{{user}}", cleaned
            )
        local_part = owner.split("@", 1)[0]
        if len(local_part) >= 3:
            cleaned = re.sub(
                rf"(?i)(?<![A-Za-z0-9_]){re.escape(local_part)}(?![A-Za-z0-9_])",
                "{{user}}",
                cleaned,
            )
    cleaned = _EMAIL_RE.sub("{{email}}", cleaned)
    cleaned = _HOME_PATH_RE.sub("{{path}}", cleaned)
    cleaned = _URL_RE.sub("{{url}}", cleaned)
    cleaned = _UUID_RE.sub("{{id}}", cleaned)
    return _LONG_ID_RE.sub("{{id}}", cleaned)


def curated_char_count(entries: Sequence[str]) -> int:
    """Return rendered character count including section delimiters."""
    if not entries:
        return 0
    return len(CURATED_ENTRY_DELIMITER.join(entries))


def curated_usage_percent(used: int, limit: int) -> int:
    """Return clamped integer usage percentage for a bounded memory store."""
    if limit <= 0 or used <= 0:
        return 0
    return min(100, round((used / limit) * 100))


def format_budget_usage(used: int, limit: int) -> str:
    """Format a compact budget meter string, e.g. ``8% (176/2,200 chars)``."""
    return f"{curated_usage_percent(used, limit)}% ({used:,}/{limit:,} chars)"


def parse_curated_entries(
    *,
    entries: Sequence[str] | None = None,
    content: str | None = None,
) -> list[str]:
    """Normalize curated memory input from either an entry list or delimited text."""
    if entries is not None:
        if not entries:
            return []
        normalized: list[str] = []
        for item in entries:
            if not isinstance(item, str):
                raise OmnigentError(
                    "Memory entries must be strings",
                    code=ErrorCode.INVALID_INPUT,
                )
            stripped = item.strip()
            if not stripped:
                raise OmnigentError(
                    "Memory entries cannot be empty",
                    code=ErrorCode.INVALID_INPUT,
                )
            normalized.append(stripped)
        return normalized
    if content is None or not content.strip():
        return []
    if "§" in content:
        return [part.strip() for part in _SECTION_SPLIT_RE.split(content) if part.strip()]
    return [line.strip() for line in content.splitlines() if line.strip()]


def validate_memory_text(
    text: str,
    *,
    field_name: str = "content",
    allow_empty: bool = False,
) -> str:
    """Validate one bot memory string against safety, tag, Unicode, and secret rules."""
    if not isinstance(text, str):
        raise OmnigentError(
            f"Memory {field_name} must be a string",
            code=ErrorCode.INVALID_INPUT,
        )
    cleaned = text.strip()
    if not cleaned:
        if allow_empty:
            return ""
        raise OmnigentError(
            f"Memory {field_name} cannot be empty",
            code=ErrorCode.INVALID_INPUT,
        )
    if any(ch in _INVISIBLE_AND_BIDI_CHARS for ch in cleaned):
        raise OmnigentError(
            "Memory text cannot contain invisible or bidirectional control characters",
            code=ErrorCode.INVALID_INPUT,
        )
    if _RESERVED_TAG_RE.search(cleaned):
        raise OmnigentError(
            "Memory text cannot contain reserved prompt or envelope XML tags",
            code=ErrorCode.INVALID_INPUT,
        )
    for pattern in _INJECTION_PATTERNS:
        if pattern.search(cleaned):
            raise OmnigentError(
                "Memory write blocked by prompt-injection/safety guard",
                code=ErrorCode.INVALID_INPUT,
            )
    for pattern in _SECRET_PATTERNS:
        if pattern.search(cleaned):
            raise OmnigentError(
                "Memory write blocked: credentials and secrets must not be stored in bot memory",
                code=ErrorCode.INVALID_INPUT,
            )
    return cleaned


def validate_curated_entries(
    entries: Sequence[str],
    *,
    char_limit: int,
    store_label: str,
) -> list[str]:
    """Validate curated entries for safety, deduplication, count cap, and char budget."""
    if len(entries) > MAX_CURATED_ENTRIES:
        raise OmnigentError(
            f"{store_label} cannot contain more than {MAX_CURATED_ENTRIES} entries",
            code=ErrorCode.INVALID_INPUT,
        )
    cleaned: list[str] = []
    seen_norm: set[str] = set()
    for raw in entries:
        item = validate_memory_text(raw, field_name=store_label)
        norm = _WHITESPACE_RUN_RE.sub(" ", item).casefold()
        if norm in seen_norm:
            raise OmnigentError(
                f"Duplicate entry already exists in {store_label}",
                code=ErrorCode.INVALID_INPUT,
            )
        seen_norm.add(norm)
        cleaned.append(item)

    used = curated_char_count(cleaned)
    if used > char_limit:
        raise OmnigentError(
            f"{store_label} character limit exceeded ({used}/{char_limit} chars). "
            "Consolidate or remove older entries before saving.",
            code=ErrorCode.INVALID_INPUT,
        )
    return cleaned


PLAYBOOK_REQUIRED_SECTIONS: tuple[str, ...] = (
    "when to use",
    "procedure",
    "pitfalls",
    "verification",
)


def validate_playbook_template(content: str) -> str:
    """Validate that a procedural playbook includes all 4 required markdown sections."""
    cleaned = validate_memory_text(content, field_name="content")
    headings = {
        match.group(1).strip().casefold()
        for match in re.finditer(r"(?m)^\s{0,3}#{1,4}\s+(.+?)\s*$", cleaned)
    }
    missing = [sec for sec in PLAYBOOK_REQUIRED_SECTIONS if sec not in headings]
    if missing:
        formatted = ", ".join(f"## {m.title()}" for m in missing)
        raise OmnigentError(
            f"Playbook is missing required section heading(s): {formatted}",
            code=ErrorCode.INVALID_INPUT,
        )
    return cleaned


__all__ = [
    "BOT_CORE_CHAR_LIMIT",
    "CURATED_ENTRY_DELIMITER",
    "MAX_CURATED_ENTRIES",
    "PLAYBOOK_REQUIRED_SECTIONS",
    "SHARED_PROFILE_CHAR_LIMIT",
    "curated_char_count",
    "curated_usage_percent",
    "format_budget_usage",
    "parameterize_user_values",
    "parse_curated_entries",
    "redact_credentials",
    "validate_curated_entries",
    "validate_memory_text",
    "validate_playbook_template",
]
