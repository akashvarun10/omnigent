"""Entities and validation for isolated engineering QA reports."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

QA_REPOSITORY_MAX_CHARS = 512
QA_CHECK_CONFIG_MAX_CHECKS = 10
QA_CHECK_COMMAND_MAX_ARGS = 64
QA_CHECK_COMMAND_ARG_MAX_CHARS = 2048
QA_CHECK_TIMEOUT_DEFAULT_SECONDS = 120
QA_CHECK_TIMEOUT_MAX_SECONDS = 600
QA_UI_VIEWPORTS_DEFAULT: tuple[tuple[str, int, int], ...] = (
    ("desktop", 1280, 800),
    ("mobile", 390, 844),
)
QA_UI_VIEWPORT_MAX = 6
QA_UI_PATHS_DEFAULT: tuple[str, ...] = (
    "web/**",
    "frontend/**",
    "ui/**",
    "**/*.css",
    "**/*.scss",
    "**/*.html",
)
QA_FINDINGS_MAX = 50
QA_FINDING_REPRODUCTION_MAX_CHARS = 4000
QA_FINDING_SUMMARY_MAX_CHARS = 2000
QA_SHA_PATTERN = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
_CHECK_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_VIEWPORT_NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
QA_SEVERITIES = frozenset({"critical", "high", "medium", "low"})
QA_STATUSES = frozenset({"queued", "running", "completed"})
QA_VERDICTS = frozenset({"passed", "failed", "infrastructure_error", "stale"})


class InvalidQaConfigError(ValueError):
    """A QA check configuration is missing a field or has an invalid value."""


class InvalidQaFindingError(ValueError):
    """A review finding is missing a required field or has an invalid value."""


def normalize_qa_sha(value: object, *, field: str = "sha") -> str:
    """Return a lowercase 40- or 64-character commit SHA, or raise."""
    if not isinstance(value, str):
        raise InvalidQaConfigError(f"{field} must be a commit SHA")
    normalized = value.strip().lower()
    if not QA_SHA_PATTERN.match(normalized):
        raise InvalidQaConfigError(f"{field} must be a 40- or 64-character commit SHA")
    return normalized


def normalize_qa_repository(value: object) -> str:
    """Return a trimmed GitHub-style ``owner/repo`` name, or raise."""
    if not isinstance(value, str):
        raise InvalidQaConfigError("repository must be a string")
    repository = value.strip()
    if (
        not repository
        or len(repository) > QA_REPOSITORY_MAX_CHARS
        or repository.startswith("/")
        or any(part in ("", ".", "..") for part in repository.split("/"))
        or len(repository.split("/")) != 2
    ):
        raise InvalidQaConfigError("repository must name an owner/repo pair")
    return repository


def normalize_qa_path(value: object, *, field: str) -> str:
    """Normalize one relative repository path or pattern."""
    if not isinstance(value, str):
        raise InvalidQaConfigError(f"{field} must be a string")
    path = value.strip().replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    if not path or len(path) > 512 or "\x00" in path or path.startswith("/"):
        raise InvalidQaConfigError(f"{field} must be a relative path or pattern")
    return path


def _compile_glob(pattern: str) -> re.Pattern[str]:
    parts: list[str] = ["^"]
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == "*":
            if index + 1 < len(pattern) and pattern[index + 1] == "*":
                index += 2
                if index < len(pattern) and pattern[index] == "/":
                    parts.append("(?:.*/)?")
                    index += 1
                else:
                    parts.append(".*")
                continue
            parts.append("[^/]*")
        elif char == "?":
            parts.append("[^/]")
        elif char in ".+()|^$\\[]{}":
            parts.append("\\" + char)
        else:
            parts.append(char)
        index += 1
    parts.append("$")
    return re.compile("".join(parts))


def qa_path_matches(pattern: str, path: str) -> bool:
    """Whether relative *path* matches a QA config glob *pattern*."""
    normalized = path.replace("\\", "/").lstrip("./")
    return _compile_glob(pattern).match(normalized) is not None


def qa_paths_match_any(patterns: Sequence[str], paths: Sequence[str]) -> bool:
    """Whether any *paths* entry matches any of *patterns*."""
    return any(qa_path_matches(pattern, path) for path in paths for pattern in patterns)


@dataclasses.dataclass(frozen=True)
class QaCheckConfig:
    """One project-defined check run in the isolated checkout."""

    id: str
    name: str
    command: tuple[str, ...]
    timeout_seconds: int = QA_CHECK_TIMEOUT_DEFAULT_SECONDS
    paths: tuple[str, ...] = ("**",)
    required: bool = True
    requires_trust: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Return the JSON-serializable stored form."""
        return {
            "id": self.id,
            "name": self.name,
            "command": list(self.command),
            "timeout_seconds": self.timeout_seconds,
            "paths": list(self.paths),
            "required": self.required,
            "requires_trust": self.requires_trust,
        }


@dataclasses.dataclass(frozen=True)
class QaViewport:
    """A desktop or mobile evidence size."""

    name: str
    width: int
    height: int

    def to_dict(self) -> dict[str, Any]:
        """Return the JSON-serializable stored form."""
        return {"name": self.name, "width": self.width, "height": self.height}


@dataclasses.dataclass(frozen=True)
class QaUiConfig:
    """When a PR changes UI files, and which viewports evidence covers."""

    paths: tuple[str, ...] = QA_UI_PATHS_DEFAULT
    viewports: tuple[QaViewport, ...] = tuple(
        QaViewport(name, width, height) for name, width, height in QA_UI_VIEWPORTS_DEFAULT
    )

    def to_dict(self) -> dict[str, Any]:
        """Return the JSON-serializable stored form."""
        return {
            "paths": list(self.paths),
            "viewports": [viewport.to_dict() for viewport in self.viewports],
        }


@dataclasses.dataclass(frozen=True)
class QaConfig:
    """The stored project QA configuration."""

    checks: tuple[QaCheckConfig, ...]
    ui: QaUiConfig

    def to_dict(self) -> dict[str, Any]:
        """Return the JSON-serializable stored form."""
        return {
            "checks": [check.to_dict() for check in self.checks],
            "ui": self.ui.to_dict(),
        }


@dataclasses.dataclass(frozen=True)
class QaFindingInput:
    """A review finding before it is matched against earlier reports."""

    file: str
    line: int
    severity: str
    reproduction: str
    summary: str | None = None

    def fingerprint(self) -> tuple[str, int]:
        """Identify the location whose presence verifies an earlier finding."""
        return (self.file.lower(), self.line)


def _require_mapping(value: object, *, what: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise InvalidQaConfigError(f"{what} must be an object")
    return value


def _parse_checks(raw: object) -> tuple[QaCheckConfig, ...]:
    if not isinstance(raw, list):
        raise InvalidQaConfigError("checks must be a list")
    if len(raw) > QA_CHECK_CONFIG_MAX_CHECKS:
        raise InvalidQaConfigError(
            f"checks has {len(raw)} entries; the limit is {QA_CHECK_CONFIG_MAX_CHECKS}"
        )
    checks: list[QaCheckConfig] = []
    seen: set[str] = set()
    for index, entry in enumerate(raw):
        item = _require_mapping(entry, what=f"checks[{index}]")
        extra = set(item) - {
            "id",
            "name",
            "command",
            "timeout_seconds",
            "paths",
            "required",
            "requires_trust",
        }
        if extra:
            raise InvalidQaConfigError(f"checks[{index}] has unknown fields: {sorted(extra)}")
        check_id = item.get("id")
        if not isinstance(check_id, str) or not _CHECK_ID_PATTERN.match(check_id):
            raise InvalidQaConfigError(
                f"checks[{index}].id must be lowercase letters, digits, _ or -"
            )
        if check_id in seen:
            raise InvalidQaConfigError(f"duplicate check id {check_id!r}")
        seen.add(check_id)
        name = item.get("name", check_id)
        if not isinstance(name, str) or not name.strip() or len(name) > 200:
            raise InvalidQaConfigError(f"checks[{index}].name must be a short non-empty string")
        command = item.get("command")
        if not isinstance(command, list) or not (1 <= len(command) <= QA_CHECK_COMMAND_MAX_ARGS):
            raise InvalidQaConfigError(
                f"checks[{index}].command must be a non-empty list of at most "
                f"{QA_CHECK_COMMAND_MAX_ARGS} arguments"
            )
        argv: list[str] = []
        for arg in command:
            if not isinstance(arg, str) or not arg or len(arg) > QA_CHECK_COMMAND_ARG_MAX_CHARS:
                raise InvalidQaConfigError(
                    f"checks[{index}].command arguments must be non-empty strings"
                )
            argv.append(arg)
        timeout = item.get("timeout_seconds", QA_CHECK_TIMEOUT_DEFAULT_SECONDS)
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, int)
            or not 1 <= timeout <= QA_CHECK_TIMEOUT_MAX_SECONDS
        ):
            raise InvalidQaConfigError(
                f"checks[{index}].timeout_seconds must be 1 to {QA_CHECK_TIMEOUT_MAX_SECONDS}"
            )
        paths_raw = item.get("paths", ["**"])
        if not isinstance(paths_raw, list) or not 1 <= len(paths_raw) <= 50:
            raise InvalidQaConfigError(f"checks[{index}].paths must be a non-empty list")
        paths = tuple(
            normalize_qa_path(path, field=f"checks[{index}].paths") for path in paths_raw
        )
        required = item.get("required", True)
        requires_trust = item.get("requires_trust", False)
        if not isinstance(required, bool) or not isinstance(requires_trust, bool):
            raise InvalidQaConfigError(
                f"checks[{index}].required and requires_trust must be booleans"
            )
        checks.append(
            QaCheckConfig(
                id=check_id,
                name=name.strip(),
                command=tuple(argv),
                timeout_seconds=timeout,
                paths=paths,
                required=required,
                requires_trust=requires_trust,
            )
        )
    return tuple(checks)


def _parse_ui(raw: object) -> QaUiConfig:
    if raw is None:
        return QaUiConfig()
    item = _require_mapping(raw, what="ui")
    extra = set(item) - {"paths", "viewports"}
    if extra:
        raise InvalidQaConfigError(f"ui has unknown fields: {sorted(extra)}")
    paths_raw = item.get("paths", list(QA_UI_PATHS_DEFAULT))
    if not isinstance(paths_raw, list) or not 1 <= len(paths_raw) <= 50:
        raise InvalidQaConfigError("ui.paths must be a non-empty list")
    paths = tuple(normalize_qa_path(path, field="ui.paths") for path in paths_raw)
    viewports_raw = item.get("viewports")
    if viewports_raw is None:
        viewports = QaUiConfig().viewports
    else:
        if not isinstance(viewports_raw, list) or not (
            2 <= len(viewports_raw) <= QA_UI_VIEWPORT_MAX
        ):
            raise InvalidQaConfigError(
                f"ui.viewports must list 2 to {QA_UI_VIEWPORT_MAX} viewports"
            )
        parsed: list[QaViewport] = []
        names: set[str] = set()
        for index, entry in enumerate(viewports_raw):
            viewport = _require_mapping(entry, what=f"ui.viewports[{index}]")
            extra_vp = set(viewport) - {"name", "width", "height"}
            if extra_vp:
                raise InvalidQaConfigError(
                    f"ui.viewports[{index}] has unknown fields: {sorted(extra_vp)}"
                )
            name = viewport.get("name")
            if not isinstance(name, str) or not _VIEWPORT_NAME_PATTERN.match(name):
                raise InvalidQaConfigError(f"ui.viewports[{index}].name is invalid")
            if name in names:
                raise InvalidQaConfigError(f"duplicate viewport name {name!r}")
            names.add(name)
            width, height = viewport.get("width"), viewport.get("height")
            if (
                isinstance(width, bool)
                or not isinstance(width, int)
                or isinstance(height, bool)
                or not isinstance(height, int)
                or not 100 <= width <= 10000
                or not 100 <= height <= 10000
            ):
                raise InvalidQaConfigError(
                    f"ui.viewports[{index}] width and height must be 100 to 10000"
                )
            parsed.append(QaViewport(name=name, width=width, height=height))
        viewports = tuple(parsed)
    return QaUiConfig(paths=paths, viewports=viewports)


def parse_qa_config(raw: object) -> QaConfig:
    """Validate a QA configuration object from a project file or request.

    :param raw: Parsed JSON object with ``checks`` and optional ``ui``.
    :returns: The validated :class:`QaConfig`.
    :raises InvalidQaConfigError: If a field is missing or invalid.
    """
    item = _require_mapping(raw, what="QA config")
    extra = set(item) - {"checks", "ui"}
    if extra:
        raise InvalidQaConfigError(f"QA config has unknown fields: {sorted(extra)}")
    checks = _parse_checks(item.get("checks", []))
    ui = _parse_ui(item.get("ui"))
    return QaConfig(checks=checks, ui=ui)


def qa_config_from_dict(raw: object) -> QaConfig:
    """Parse a stored QA configuration mapping."""
    return parse_qa_config(raw)


def _parse_finding(entry: object, *, index: int) -> QaFindingInput:
    item = _require_mapping(entry, what=f"findings[{index}]")
    file_value = item.get("file")
    line_value = item.get("line")
    severity_value = item.get("severity")
    reproduction_value = item.get("reproduction")
    summary_value = item.get("summary")
    if not isinstance(file_value, str):
        raise InvalidQaFindingError(f"findings[{index}].file is required")
    file_path = file_value.strip().replace("\\", "/")
    while file_path.startswith("./"):
        file_path = file_path[2:]
    if not file_path or len(file_path) > 512 or file_path.startswith("/") or "\x00" in file_path:
        raise InvalidQaFindingError(f"findings[{index}].file must be a relative path")
    if isinstance(line_value, bool) or not isinstance(line_value, int) or line_value < 1:
        raise InvalidQaFindingError(f"findings[{index}].line must be a positive integer")
    if not isinstance(severity_value, str) or severity_value.strip().lower() not in QA_SEVERITIES:
        raise InvalidQaFindingError(
            f"findings[{index}].severity must be one of {sorted(QA_SEVERITIES)}"
        )
    if (
        not isinstance(reproduction_value, str)
        or not reproduction_value.strip()
        or len(reproduction_value) > QA_FINDING_REPRODUCTION_MAX_CHARS
    ):
        raise InvalidQaFindingError(f"findings[{index}].reproduction is required")
    if summary_value is not None and (
        not isinstance(summary_value, str) or len(summary_value) > QA_FINDING_SUMMARY_MAX_CHARS
    ):
        raise InvalidQaFindingError(f"findings[{index}].summary is invalid")
    return QaFindingInput(
        file=file_path,
        line=line_value,
        severity=severity_value.strip().lower(),
        reproduction=reproduction_value.strip(),
        summary=summary_value.strip()
        if isinstance(summary_value, str) and summary_value.strip()
        else None,
    )


def parse_qa_findings(raw: object) -> list[QaFindingInput]:
    """Validate review output, requiring file, line, severity and reproduction.

    :param raw: A list of findings, or an object with a ``findings`` list.
    :returns: Validated findings, deduplicated in order.
    :raises InvalidQaFindingError: If any finding is malformed.
    """
    if isinstance(raw, Mapping):
        if "findings" not in raw:
            raise InvalidQaFindingError("review output must include findings")
        raw = raw["findings"]
    if not isinstance(raw, list):
        raise InvalidQaFindingError("review findings must be a list")
    if len(raw) > QA_FINDINGS_MAX:
        raise InvalidQaFindingError(
            f"review returned {len(raw)} findings; the limit is {QA_FINDINGS_MAX}"
        )
    findings: list[QaFindingInput] = []
    seen: set[tuple[str, int, str, str]] = set()
    for index, entry in enumerate(raw):
        finding = _parse_finding(entry, index=index)
        key = (finding.file.lower(), finding.line, finding.severity, finding.reproduction)
        if key in seen:
            continue
        seen.add(key)
        findings.append(finding)
    return findings


def qa_config_digest(config: QaConfig) -> str:
    """Return a stable digest binding results to the trusted check configuration."""
    canonical = json.dumps(config.to_dict(), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def qa_dedupe_key(
    repository: str,
    pull_request_number: int | None,
    base_sha: str,
    head_sha: str,
    trusted: bool,
) -> str:
    """Return the stable key for one report per PR, base/head and trust state."""
    pr = pull_request_number if pull_request_number is not None else "-"
    canonical = (
        f"{repository.strip().lower()}#{pr}@{base_sha.lower()}..{head_sha.lower()}:{int(trusted)}"
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclasses.dataclass(frozen=True)
class QaRun:
    """One stored QA run and its published report, when complete."""

    id: str
    user_id: str
    repository: str
    pull_request_number: int | None
    base_sha: str
    head_sha: str
    trigger: str
    event_id: str | None
    dedupe_key: str
    trusted: bool
    fork_repository: str | None
    status: str
    verdict: str | None
    approved: bool
    stale: bool
    stale_reason: str | None
    previous_run_id: str | None
    check_config: dict[str, Any] | None
    report: dict[str, Any] | None
    created_at: int
    updated_at: int
    started_at: int | None = None
    completed_at: int | None = None
    pr_updated_at: int | None = None
    config_digest: str | None = None

    def approves(self, head_sha: str, base_sha: str | None = None) -> bool:
        """Whether this report may approve *head_sha* for this base."""
        return (
            self.approved
            and not self.stale
            and self.verdict == "passed"
            and self.head_sha.lower() == head_sha.lower()
            and (base_sha is None or self.base_sha.lower() == base_sha.lower())
        )

    def approved_head_sha(self) -> str | None:
        """The SHA this report approves, when it is still current."""
        return self.head_sha if self.approves(self.head_sha) else None

    def approved_base_sha(self) -> str | None:
        """The base SHA this report approves, when it is still current."""
        return self.base_sha if self.approves(self.head_sha) else None
