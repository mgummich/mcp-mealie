"""Environment configuration, validated at startup."""

from __future__ import annotations

import os
from dataclasses import dataclass
from urllib.parse import urlsplit

from dotenv import find_dotenv, load_dotenv

from .client import DEFAULT_CONCURRENCY

TRUTHY = {"1", "true", "yes", "on"}
FALSY = {"0", "false", "no", "off"}


class ConfigError(Exception):
    """Raised when the environment is missing or malformed."""


def _parse_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    value = raw.strip().lower()
    if value in TRUTHY:
        return True
    if value in FALSY:
        return False
    # Failing open on a safety flag is the wrong default, so an unrecognized
    # value is an error rather than a silent False.
    allowed = ", ".join(sorted(TRUTHY | FALSY))
    raise ConfigError(f"{name} must be one of: {allowed} (got {raw!r})")


def _parse_positive_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        raise ConfigError(f"{name} must be a positive integer (got {raw!r})") from None
    if value <= 0:
        raise ConfigError(f"{name} must be a positive integer (got {raw!r})")
    return value


@dataclass(frozen=True)
class Config:
    """Validated runtime configuration, normally built via from_env().

    Attributes:
        url: Base URL of the Mealie instance, no trailing slash.
        token: Long-lived Mealie API token.
        read_only: When True, write tools are not registered at all.
        verify_ssl: Verify TLS certificates; disable for self-signed certs.
        log_level: Python logging level name, e.g. "INFO" or "DEBUG".
        max_concurrency: How many Mealie requests this client runs at once,
            shared across every concurrent MCP tool call.
    """

    url: str
    token: str
    read_only: bool = False
    verify_ssl: bool = True
    log_level: str = "INFO"
    max_concurrency: int = DEFAULT_CONCURRENCY

    @classmethod
    def from_env(cls) -> Config:
        """Build a Config from MEALIE_* environment variables.

        A .env file in the working directory (or any parent) is loaded first,
        but never overrides variables already set in the real environment.

        Returns:
            A validated Config; MEALIE_URL is stripped of trailing slashes.

        Raises:
            ConfigError: If MEALIE_URL or MEALIE_API_TOKEN is missing or
                malformed, a boolean variable has an unrecognized value, or
                MEALIE_MAX_CONCURRENCY is not a positive integer.
        """
        # usecwd: without it dotenv searches upward from this module's directory
        # (inside site-packages for an installed copy), not the user's cwd.
        load_dotenv(find_dotenv(usecwd=True))

        url = (os.environ.get("MEALIE_URL") or "").strip().rstrip("/")
        if not url:
            raise ConfigError("MEALIE_URL is required (e.g. https://mealie.example.com)")
        if not url.startswith(("http://", "https://")):
            raise ConfigError(f"MEALIE_URL must start with http:// or https:// (got {url!r})")
        try:
            parsed = urlsplit(url)
        except ValueError:
            raise ConfigError("MEALIE_URL must be a valid http(s) URL") from None
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ConfigError("MEALIE_URL must be a valid http(s) URL with a hostname")
        if parsed.username is not None or parsed.password is not None:
            raise ConfigError("MEALIE_URL must not contain embedded credentials")
        if parsed.query or parsed.fragment:
            raise ConfigError("MEALIE_URL must not contain a query string or fragment")

        token = (os.environ.get("MEALIE_API_TOKEN") or "").strip()
        if not token:
            raise ConfigError(
                "MEALIE_API_TOKEN is required — create one in Mealie under Settings > API Tokens"
            )

        return cls(
            url=url,
            token=token,
            read_only=_parse_bool("MEALIE_READ_ONLY", False),
            verify_ssl=_parse_bool("MEALIE_VERIFY_SSL", True),
            log_level=(os.environ.get("MEALIE_LOG_LEVEL") or "INFO").strip().upper(),
            max_concurrency=_parse_positive_int("MEALIE_MAX_CONCURRENCY", DEFAULT_CONCURRENCY),
        )
