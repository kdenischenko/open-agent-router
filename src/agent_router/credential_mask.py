"""Signature-based masking for gateway diagnostics."""

import re

_CREDENTIAL = re.compile(
    r"-----BEGIN (?P<pem>[A-Z0-9 ]*PRIVATE KEY)-----[\s\S]*?-----END (?P=pem)-----"
    r'|(?P<header>\b(?i:authorization)["\x27]?[ \t]*:[ \t]*["\x27]?(?i:bearer)[ \t]+)'
    r"[A-Za-z0-9._~+/-]+=*"
    r"|(?<![\w-])eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"
    r"|(?<![\w-])(?:sk-|gsk_|hf_|gh[pousr]_|github_pat_)[A-Za-z0-9_-]{16,}"
    r"|(?<!\w)AIza[A-Za-z0-9_-]{35}(?![\w-])"
    r"|(?<!\w)(?:AKIA|ASIA)[A-Z0-9]{16}(?!\w)"
)


def mask_credentials(text: str) -> str:
    """Replace recognizable credentials in diagnostic text with a placeholder."""
    return _CREDENTIAL.sub(r"\g<header>[redacted]", text)
