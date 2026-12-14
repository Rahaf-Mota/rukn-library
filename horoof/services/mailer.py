"""Outgoing mail, kept completely separate from the password-recovery logic.

No mail service ships with Horoof. HOROOF_MAIL_BACKEND selects what happens to a message:
  disabled (default)  nothing is sent, and password recovery reports itself as unavailable
  outbox              writes each message to a text file in HOROOF_MAIL_OUTBOX (development / manual relay ONLY:
                      the files contain live recovery links; this is NOT delivery to the user)
A real provider (e.g. SMTP) is added by registering a backend: `BACKENDS["smtp"] = send_function`.
A backend is `send(config, to, subject, body) -> None` and raises on failure.
"""
from __future__ import annotations

import os
import secrets
import time
from pathlib import Path

DISABLED = "disabled"


def _outbox(config, to: str, subject: str, body: str) -> None:
    folder = Path(config["MAIL_OUTBOX"])
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"mail_{time.time_ns()}_{secrets.token_hex(4)}.txt"      # sorts in sending order
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(f"To: {to}\nSubject: {subject}\n\n{body}\n")


BACKENDS = {"outbox": _outbox}


def backend_name(config) -> str:
    return (config.get("MAIL_BACKEND") or DISABLED).strip().lower()


def is_configured(config) -> bool:
    name = backend_name(config)
    if name not in BACKENDS:
        return False
    return name != "outbox" or bool(config.get("MAIL_OUTBOX"))


def send(config, to: str, subject: str, body: str) -> None:
    if not is_configured(config):
        raise RuntimeError("mail backend is not configured")
    BACKENDS[backend_name(config)](config, to, subject, body)
