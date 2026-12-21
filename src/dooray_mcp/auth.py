"""Locate the Dooray API token (environment variable first, then the macOS Keychain)."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Mapping

DEFAULT_KEYCHAIN_SERVICE = "dooray-api-token"
_SECURITY = "/usr/bin/security"


def keychain_service(env: Mapping[str, str]) -> str:
    name = (env.get("DOORAY_API_TOKEN_KEYCHAIN") or "").strip()
    return name or DEFAULT_KEYCHAIN_SERVICE


def _from_keychain(service: str) -> str | None:
    if sys.platform != "darwin" or not os.path.exists(_SECURITY):
        return None
    try:
        proc = subprocess.run(
            [_SECURITY, "find-generic-password", "-s", service, "-w"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    found = proc.stdout.strip()
    return found or None


def resolve_token(env: Mapping[str, str]) -> str | None:
    """Return the API token, or None when neither the environment nor the Keychain has one."""
    direct = (env.get("DOORAY_API_TOKEN") or "").strip()
    if direct:
        return direct
    return _from_keychain(keychain_service(env))


def missing_token_message(env: Mapping[str, str] | None = None) -> str:
    text = "Dooray API token not found. Set the DOORAY_API_TOKEN environment variable"
    if sys.platform != "darwin":
        return text + "."
    service = keychain_service(env if env is not None else os.environ)
    # The sentence deliberately ends with the command: a trailing period would be read as the -w value.
    return (
        text
        + ", or store it in the macOS Keychain with the command below (it prompts for the token): "
        + f'security add-generic-password -U -s {service} -a "$USER" -w'
    )
