"""Privacy redaction for default reports.

Credentials are never collected. ``--include-sensitive`` is an explicit opt-in
for host/network identifiers (interface names, PCI addresses, MAC/IP values,
connection names, hostname, usernames and paths) when needed for local
troubleshooting; the default report replaces them with stable tokens.
"""

from __future__ import annotations

import os
import re

from .detect import DoctorRoot

_MAC_RE = re.compile(r"(?i)\b(?:[0-9a-f]{2}:){5}[0-9a-f]{2}\b")
_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_IPV6_RE = re.compile(r"(?i)(?<![\w:])(?:[0-9a-f]{1,4}:){2,7}[0-9a-f]{1,4}(?![\w:])")
_EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b")
_HOME_RE = re.compile(r"/(?:home|Users)/[^/\s:\"']+")
_URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.I)
_CREDENTIAL_RE = re.compile(
    r"(?i)\b(password|passwd|secret|token|api[_-]?key)\s*([:=])\s*\S+"
)


class Redactor:
    def __init__(self, root: DoctorRoot, include_sensitive: bool = False):
        self.root = root
        self.include_sensitive = include_sensitive
        self.replacements: dict[str, str] = {}
        self._counters: dict[str, int] = {}
        self._register_identity_values()

    def _register_identity_values(self) -> None:
        hostname = self.root.read_text("proc", "sys", "kernel", "hostname")
        if hostname is None:
            hostname = self.root.read_text("etc", "hostname")
        if hostname is None:
            hostname = os.environ.get("HOSTNAME")
        if hostname:
            self._add_fixed(hostname.strip(), "<redacted-hostname>")
        username = os.environ.get("USER") or os.environ.get("LOGNAME")
        if username and not self.include_sensitive and len(username) >= 4:
            # Avoid replacing a very short username inside unrelated words.
            self._add_fixed(username, "<redacted-username>")
        home = os.environ.get("HOME")
        if home:
            self._add_fixed(home, "<redacted-home>")
            match = _HOME_RE.search(home)
            if match and match.group(0) != home:
                self._add_fixed(match.group(0), "<redacted-home>")

    def _add_fixed(self, raw: str, token: str) -> None:
        raw = raw.strip()
        if not raw:
            return
        if raw not in self.replacements:
            self.replacements[raw] = token

    def token(self, kind: str, raw: str | None) -> str | None:
        if raw is None:
            return None
        if self.include_sensitive:
            return raw
        if raw in self.replacements:
            return self.replacements[raw]
        index = self._counters.get(kind, 0) + 1
        self._counters[kind] = index
        token = f"<redacted-{kind}-{index}>"
        self._add_fixed(raw, token)
        return token

    def text(self, value: str) -> str:
        if self.include_sensitive:
            return value
        result = value
        for raw, token in sorted(
            self.replacements.items(), key=lambda item: len(item[0]), reverse=True
        ):
            result = result.replace(raw, token)
        result = _CREDENTIAL_RE.sub(r"\1\2<redacted-credential>", result)
        result = _MAC_RE.sub("<redacted-mac>", result)
        result = _IPV4_RE.sub("<redacted-ip>", result)
        result = _IPV6_RE.sub("<redacted-ipv6>", result)
        result = _EMAIL_RE.sub("<redacted-email>", result)
        result = _URL_RE.sub("<redacted-url>", result)
        result = _HOME_RE.sub("<redacted-home>", result)
        return result

    def structure(self, value):
        if isinstance(value, dict):
            return {self.text(str(key)): self.structure(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self.structure(item) for item in value]
        if isinstance(value, str):
            return self.text(value)
        return value
