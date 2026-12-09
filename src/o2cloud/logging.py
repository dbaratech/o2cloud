"""Structured logging with a mandatory secret-redacting filter.

All logs go to **stderr** (the stream rule reserves stdout for command results /
JSON envelopes). The :class:`RedactingFilter` scrubs credentials, tokens,
``Authorization`` headers, cookies, and ``validationkey`` from every record —
including message args — so a secret can never leak through a log line.

``--verbose`` raises the level to DEBUG; ``--quiet`` lowers it to ERROR.
"""

from __future__ import annotations

import logging
import re
import sys
import traceback

LOGGER_NAME = "o2cloud"
_REDACTION = "***REDACTED***"

_SENSITIVE_KEY_NAMES = (
    r"authorization|cookie|set-cookie|token|access_token|refresh_token|"
    r"id_token|password|passwd|pwd|secret|validationkey|api[_-]?key|"
    r"jsessionid|x-o2cloud-token|ipc_token"
)

# 1. Double-quoted value for a sensitive key (JSON, TOML, Python, CLI args).
_QUOTED_DQ_RE = re.compile(
    rf'(?i)(["\']?)\b({_SENSITIVE_KEY_NAMES})\b\1(\s*[:=]\s*)"((?:\\.|[^"\\])*)"'
)

# 2. Single-quoted value for a sensitive key (Python dict repr, shell-quoted).
_QUOTED_SQ_RE = re.compile(
    rf"(?i)([\"']?)\b({_SENSITIVE_KEY_NAMES})\b\1(\s*[:=]\s*)'((?:\\.|[^'\\])*)'"
)

# 3. Full HTTP Cookie / Set-Cookie header lines (unquoted, up to CRLF/LF).
_COOKIE_HEADER_RE = re.compile(r"(?im)(?<![\"'])\b(set-cookie|cookie)(:\s*)([^\r\n\"']+)")

# 4. Full HTTP Authorization header lines (Basic / Bearer / OAuth / Digest).
_AUTH_HEADER_RE = re.compile(
    r"(?im)(?<![\"'])\b(authorization)(\s*[:=]\s*)(?:(basic|bearer|oauth|digest)\s+)?([^\r\n\"']+)"
)

# 5. Unquoted sensitive key=value or key:value pairs.
_SECRET_KEY_RE = re.compile(
    rf"(?i)\b({_SENSITIVE_KEY_NAMES})\b(\s*[:=]\s*)"
    r"(?:(bearer|basic|oauth|digest)\s+)?"
    r"([^\s,;\"'&<>)}\]]+)"
)

# 6. Signed download query parameter k=<signature> (URL query or standalone k=...).
_SIGNED_K_RE = re.compile(
    r"(?i)([?&]|(?<![A-Za-z0-9_]))(k=)(?:([\"'])([^\"'\r\n]+)\3|([^\s&\"'<>)}\],;]+))"
)

# 7. Bare Bearer / OAuth tokens that appear without an explicit key.
_BEARER_RE = re.compile(r"(?i)\b(bearer|oauth)\s+([A-Za-z0-9._\-+/=]+)")


def redact(text: str) -> str:
    """Return *text* with any recognised secret values replaced by a placeholder."""
    scrubbed = _QUOTED_DQ_RE.sub(
        lambda m: f'{m.group(1)}{m.group(2)}{m.group(1)}{m.group(3)}"{_REDACTION}"', text
    )
    scrubbed = _QUOTED_SQ_RE.sub(
        lambda m: f"{m.group(1)}{m.group(2)}{m.group(1)}{m.group(3)}'{_REDACTION}'", scrubbed
    )
    scrubbed = _COOKIE_HEADER_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{_REDACTION}", scrubbed)
    scrubbed = _AUTH_HEADER_RE.sub(
        lambda m: (
            f"{m.group(1)}{m.group(2)}{m.group(3)} {_REDACTION}"
            if m.group(3)
            else f"{m.group(1)}{m.group(2)}{_REDACTION}"
        ),
        scrubbed,
    )
    scrubbed = _SECRET_KEY_RE.sub(
        lambda m: (
            f"{m.group(1)}{m.group(2)}{m.group(3)} {_REDACTION}"
            if m.group(3)
            else f"{m.group(1)}{m.group(2)}{_REDACTION}"
        ),
        scrubbed,
    )
    scrubbed = _SIGNED_K_RE.sub(
        lambda m: (
            f"{m.group(1)}{m.group(2)}{m.group(3)}{_REDACTION}{m.group(3)}"
            if m.group(3)
            else f"{m.group(1)}{m.group(2)}{_REDACTION}"
        ),
        scrubbed,
    )
    scrubbed = _BEARER_RE.sub(lambda m: f"{m.group(1)} {_REDACTION}", scrubbed)
    return scrubbed


class RedactingFilter(logging.Filter):
    """Logging filter that redacts secrets from messages, args, and tracebacks."""

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: A003 - Filter API
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = str(record.msg)
        record.msg = redact(rendered)
        record.args = None
        if record.exc_info:
            exc_type, exc_val, exc_tb = record.exc_info
            if exc_type is not None:
                formatted = "".join(traceback.format_exception(exc_type, exc_val, exc_tb))
                record.exc_text = redact(formatted.rstrip("\n"))
        elif record.exc_text:
            record.exc_text = redact(record.exc_text)
        return True


def setup_logging(*, verbose: bool = False, quiet: bool = False) -> logging.Logger:
    """Configure and return the package logger (idempotent).

    Precedence: ``quiet`` wins over ``verbose`` if both are set.
    """
    if quiet:
        level = logging.ERROR
    elif verbose:
        level = logging.DEBUG
    else:
        level = logging.INFO

    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(level)
    logger.propagate = False

    # Reconfigure a single stderr handler each call so repeated setup is safe.
    for existing in list(logger.handlers):
        logger.removeHandler(existing)

    handler = logging.StreamHandler(stream=sys.stderr)
    handler.setLevel(level)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s"))
    handler.addFilter(RedactingFilter())
    logger.addHandler(handler)
    return logger


def get_logger() -> logging.Logger:
    """Return the package logger (configure via :func:`setup_logging` first)."""
    return logging.getLogger(LOGGER_NAME)


__all__ = ["RedactingFilter", "redact", "setup_logging", "get_logger", "LOGGER_NAME"]
