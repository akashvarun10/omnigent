"""Unit tests for QA configuration, finding validation, redaction and approval."""

from __future__ import annotations

import struct
import zlib

import pytest

from omnigent.entities.qa import (
    InvalidQaConfigError,
    InvalidQaFindingError,
    QaRun,
    parse_qa_config,
    parse_qa_findings,
    qa_path_matches,
)
from omnigent.qa.redaction import redact_private_text, sanitize_evidence_bytes


def test_qa_config_parses_defaults_and_rejects_malformed_values() -> None:
    config = parse_qa_config(
        {
            "checks": [
                {
                    "id": "unit",
                    "command": ["python3", "-c", "print('ok')"],
                    "paths": ["src/**"],
                }
            ]
        }
    )
    assert config.checks[0].timeout_seconds == 120
    assert config.checks[0].required is True
    assert config.checks[0].requires_trust is False
    assert [viewport.name for viewport in config.ui.viewports] == ["desktop", "mobile"]
    assert config.ui.viewports[0].width == 1280
    assert config.ui.viewports[1].width == 390
    assert qa_path_matches("src/**", "src/nested/app.py")
    assert not qa_path_matches("src/**", "docs/readme.md")

    with pytest.raises(InvalidQaConfigError, match="unknown fields"):
        parse_qa_config({"checks": [], "extra": True})
    with pytest.raises(InvalidQaConfigError, match="duplicate check id"):
        parse_qa_config(
            {
                "checks": [
                    {"id": "unit", "command": ["true"]},
                    {"id": "unit", "command": ["true"]},
                ]
            }
        )
    with pytest.raises(InvalidQaConfigError, match="command"):
        parse_qa_config({"checks": [{"id": "unit", "command": "true"}]})
    with pytest.raises(InvalidQaConfigError, match="viewports"):
        parse_qa_config(
            {
                "checks": [],
                "ui": {"viewports": [{"name": "desktop", "width": 1280, "height": 800}]},
            }
        )


def test_findings_require_file_line_reproduction_and_severity() -> None:
    findings = parse_qa_findings(
        {
            "findings": [
                {
                    "file": "./src/app.py",
                    "line": 12,
                    "severity": "high",
                    "reproduction": "Run the unit check.",
                }
            ]
        }
    )
    assert findings[0].file == "src/app.py"
    assert findings[0].fingerprint() == ("src/app.py", 12)
    for broken, message in (
        ({"line": 1, "severity": "high", "reproduction": "x"}, "file"),
        ({"file": "src/app.py", "line": 0, "severity": "high", "reproduction": "x"}, "line"),
        ({"file": "src/app.py", "line": 1, "severity": "huge", "reproduction": "x"}, "severity"),
        (
            {"file": "src/app.py", "line": 1, "severity": "high", "reproduction": ""},
            "reproduction",
        ),
    ):
        with pytest.raises(InvalidQaFindingError, match=message):
            parse_qa_findings([broken])


def test_redaction_scrubs_text_and_metadata_as_defense_in_depth() -> None:
    text = "token=ghp_" + "a" * 24 + " email=alice@example.test"
    redacted = redact_private_text(text)
    assert "ghp_" not in redacted
    assert "alice@example.test" not in redacted
    assert "[REDACTED_EMAIL]" in redacted

    def chunk(chunk_type: bytes, data: bytes) -> bytes:
        body = chunk_type + data
        return (
            struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)
        )

    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
        + chunk(b"tEXt", b"Comment\x00secret=value")
        + chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00"))
        + chunk(b"IEND", b"")
    )
    sanitized, changed = sanitize_evidence_bytes(png, "image/png")
    assert changed is True
    assert b"secret=value" not in sanitized
    assert sanitized.startswith(b"\x89PNG\r\n\x1a\n")


def test_only_a_current_approved_report_approves_its_head() -> None:
    base_row = {
        "id": "a" * 32,
        "user_id": "alice@example.test",
        "repository": "example/repo",
        "pull_request_number": 1,
        "base_sha": "0" * 40,
        "head_sha": "1" * 40,
        "trigger": "manual",
        "event_id": None,
        "dedupe_key": "key",
        "trusted": True,
        "fork_repository": None,
        "status": "completed",
        "verdict": "passed",
        "approved": True,
        "stale": False,
        "stale_reason": None,
        "previous_run_id": None,
        "check_config": None,
        "report": None,
        "created_at": 1,
        "updated_at": 1,
    }
    current = QaRun(**base_row)
    assert current.approves("1" * 40)
    assert current.approves("1" * 40, "0" * 40)
    assert current.approved_head_sha() == "1" * 40
    assert current.approved_base_sha() == "0" * 40
    assert not current.approves("2" * 40)
    assert not current.approves("1" * 40, "3" * 40)
    stale = QaRun(**{**base_row, "stale": True, "verdict": "stale", "approved": False})
    assert stale.approved_head_sha() is None
    untrusted = QaRun(**{**base_row, "trusted": False, "approved": False})
    assert untrusted.approved_head_sha() is None
    infra = QaRun(**{**base_row, "verdict": "infrastructure_error", "approved": True})
    assert infra.approved_head_sha() is None
