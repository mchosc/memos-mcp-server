"""
Content sanitizer — detects and redacts sensitive data before storing in MemOS.

Ported from paperclip-plugin-agent-memory/src/worker/sanitizer.ts so the MCP
server's direct calls to MemOS (which bypass the plugin) still scrub credentials.

If new patterns are added to the TS sanitizer, add them here too — the README
documents which patterns are covered.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass
class Detection:
    type: str
    count: int


@dataclass
class ScanResult:
    has_sensitive_data: bool
    detections: list[Detection]
    redacted_content: str


# Patterns ordered by specificity. Tuple shape: (name, compiled_regex, replacement).
# These mirror SENSITIVE_PATTERNS in the TypeScript sanitizer.
_PATTERNS: list[tuple[str, re.Pattern[str], str]] = [
    # Credit card numbers (Visa, MC, Amex, Discover)
    (
        "credit_card",
        re.compile(
            r"\b(?:4[0-9]{3}|5[1-5][0-9]{2}|3[47][0-9]{2}|6(?:011|5[0-9]{2}))[- ]?[0-9]{4}[- ]?[0-9]{4}[- ]?[0-9]{1,4}\b"
        ),
        "[REDACTED:credit_card]",
    ),
    # IBAN (international bank account number)
    (
        "iban",
        re.compile(r"\b[A-Z]{2}\d{2}[- ]?[A-Z0-9]{4}[- ]?(?:\d{4}[- ]?){2,7}\d{1,4}\b"),
        "[REDACTED:iban]",
    ),
    # US SSN
    (
        "ssn",
        re.compile(r"\b\d{3}[- ]\d{2}[- ]\d{4}\b"),
        "[REDACTED:ssn]",
    ),
    # PEM private keys (multiline)
    (
        "private_key",
        re.compile(
            r"-----BEGIN (?:RSA |EC |DSA |OPENSSH )?PRIVATE KEY-----[\s\S]*?-----END (?:RSA |EC |DSA |OPENSSH )?PRIVATE KEY-----"
        ),
        "[REDACTED:private_key]",
    ),
    # AWS access key IDs
    (
        "aws_key",
        re.compile(r"\b(?:AKIA|ABIA|ACCA|ASIA)[A-Z0-9]{16}\b"),
        "[REDACTED:aws_key]",
    ),
    # AWS secret keys (lookbehind for env-var assignment)
    (
        "aws_secret",
        re.compile(
            r"(?<=aws_secret_access_key=)[A-Za-z0-9/+=]{40}|(?<=AWS_SECRET_ACCESS_KEY=)[A-Za-z0-9/+=]{40}"
        ),
        "[REDACTED:aws_secret]",
    ),
    # Generic API keys: sk-..., sk-or-v1-..., sk-ant-..., GitHub PATs, GitLab, Slack
    (
        "api_key",
        re.compile(
            r"\b(?:sk-(?:or-v1-|ant-)?[a-zA-Z0-9]{20,}|key-[a-zA-Z0-9]{20,}|ghp_[a-zA-Z0-9]{36}|gho_[a-zA-Z0-9]{36}|glpat-[a-zA-Z0-9\-]{20,}|xox[bps]-[a-zA-Z0-9\-]{10,})\b"
        ),
        "[REDACTED:api_key]",
    ),
    # Password / token assignments (key=value or key: value)
    (
        "password",
        re.compile(
            r"(?:password|passwd|pwd|secret|token|api_key|apikey|access_token|auth_token)\s*[:=]\s*[\"']?[^\s\"',;}{]{6,}[\"']?",
            re.IGNORECASE,
        ),
        "[REDACTED:password]",
    ),
    # Bearer tokens in HTTP headers
    (
        "bearer_token",
        re.compile(r"Bearer\s+[a-zA-Z0-9\-._~+/]+=*"),
        "[REDACTED:bearer_token]",
    ),
    # Connection strings with embedded credentials
    (
        "connection_string",
        re.compile(
            r"(?:postgres|mysql|mongodb|redis|amqp|smtp)://[^:]+:[^@]+@[^\s\"']+",
            re.IGNORECASE,
        ),
        "[REDACTED:connection_string]",
    ),
    # JWT tokens (3 base64url segments)
    (
        "jwt",
        re.compile(r"\beyJ[a-zA-Z0-9_-]{20,}\.eyJ[a-zA-Z0-9_-]{20,}\.[a-zA-Z0-9_-]{20,}\b"),
        "[REDACTED:jwt]",
    ),
]


def scan_and_redact(content: str) -> ScanResult:
    """Scan content for sensitive data and return a redacted version + detections."""
    detections: list[Detection] = []
    redacted = content

    for name, pattern, replacement in _PATTERNS:
        matches = pattern.findall(redacted)
        if matches:
            detections.append(Detection(type=name, count=len(matches)))
            redacted = pattern.sub(replacement, redacted)

    return ScanResult(
        has_sensitive_data=bool(detections),
        detections=detections,
        redacted_content=redacted,
    )


def format_detection_summary(detections: list[Detection]) -> str:
    """Format detection list for logging or tool responses."""
    if not detections:
        return "clean"
    return ", ".join(f"{d.count}x {d.type}" for d in detections)


__all__ = ["Detection", "ScanResult", "scan_and_redact", "format_detection_summary"]
