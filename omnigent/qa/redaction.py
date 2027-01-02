"""Redact secret and private text before storing QA logs or evidence."""

from __future__ import annotations

import re
import struct

from omnigent.process_logging import redact_log_text

_EMAIL_PATTERN = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_TEXT_MEDIA_PREFIXES = ("text/",)
_TEXT_MEDIA_TYPES = frozenset(
    {
        "application/json",
        "application/xml",
        "application/javascript",
        "image/svg+xml",
    }
)
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_PNG_METADATA_CHUNKS = frozenset({b"tEXt", b"zTXt", b"iTXt", b"eXIf", b"tIME"})


def redact_private_text(text: str) -> str:
    """Redact credentials, emails and secret-shaped values from *text*."""
    redacted = redact_log_text(text, include_whitespace_credentials=True)
    return _EMAIL_PATTERN.sub("[REDACTED_EMAIL]", redacted)


def _strip_png_metadata(data: bytes) -> tuple[bytes, bool]:
    """Drop PNG text/time/EXIF metadata chunks without touching image pixels."""
    if not data.startswith(_PNG_SIGNATURE):
        return data, False
    output = bytearray(_PNG_SIGNATURE)
    offset = len(_PNG_SIGNATURE)
    redacted = False
    while offset + 12 <= len(data):
        length = struct.unpack(">I", data[offset : offset + 4])[0]
        end = offset + 12 + length
        if end > len(data):
            break
        chunk_type = data[offset + 4 : offset + 8]
        if chunk_type in _PNG_METADATA_CHUNKS:
            redacted = True
        else:
            output.extend(data[offset:end])
        offset = end
        if chunk_type == b"IEND":
            break
    if offset < len(data):
        output.extend(data[offset:])
    return bytes(output), redacted


def sanitize_evidence_bytes(data: bytes, media_type: str) -> tuple[bytes, bool]:
    """Apply defense-in-depth scrubbing after a trusted masking step.

    Text-like evidence is scrubbed with the shared secret redactor; PNG and
    JPEG trailing metadata is removed. Image metadata stripping does not
    redact visible screenshot pixels; callers must require their own trusted
    masking step before storing evidence.
    """
    normalized_media_type = media_type.split(";", 1)[0].strip().lower()
    if normalized_media_type == "image/png":
        return _strip_png_metadata(data)
    if normalized_media_type in ("image/jpeg", "image/jpg"):
        return _strip_jpeg_metadata(data)
    if (
        normalized_media_type.startswith(_TEXT_MEDIA_PREFIXES)
        or normalized_media_type in _TEXT_MEDIA_TYPES
    ):
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return data, False
        sanitized = redact_private_text(text)
        if sanitized == text:
            return data, False
        return sanitized.encode("utf-8"), True
    return data, False


def _strip_jpeg_metadata(data: bytes) -> tuple[bytes, bool]:
    """Drop JPEG APPn/COM metadata segments before an image artifact is attached."""
    if len(data) < 4 or data[:2] != b"\xff\xd8":
        return data, False
    output = bytearray(data[:2])
    offset = 2
    redacted = False
    while offset + 4 <= len(data):
        if data[offset] != 0xFF:
            output.extend(data[offset:])
            return bytes(output), redacted
        marker = data[offset + 1]
        if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7 or marker == 0x01:
            output.extend(data[offset : offset + 2])
            offset += 2
            if marker == 0xD9:
                break
            continue
        length = int.from_bytes(data[offset + 2 : offset + 4], "big")
        end = offset + 2 + length
        if length < 2 or end > len(data):
            break
        if marker == 0xFE or 0xE0 <= marker <= 0xEF:
            if marker != 0xE0:  # Keep JFIF APP0; drop EXIF/comment/other APPn.
                redacted = True
            else:
                output.extend(data[offset:end])
        elif marker == 0xDA:  # Start of scan; image data runs to the end.
            output.extend(data[offset:])
            return bytes(output), redacted
        else:
            output.extend(data[offset:end])
        offset = end
    if offset < len(data):
        output.extend(data[offset:])
    return bytes(output), redacted
