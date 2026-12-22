"""Inference-provider detection from the prefix of an API key.

A miner passes a single ``--api-key``; the provider is derived from its prefix, so there is no separate
provider option. The prefix table below was written from memory of each provider's key format and MUST be
verified against the provider documentation before it is relied on. A prefix is only a format hint: a
credential preflight against the detected provider is still required.
"""

from __future__ import annotations

# (prefix, provider). Matching is longest-prefix-first, because several formats share the "sk-" start.
KEY_PREFIXES: tuple[tuple[str, str], ...] = (
    ("sk-or-v1-", "openrouter"),
    ("sk-ant-", "anthropic"),
    ("sk-proj-", "openai"),
    ("sk-svcacct-", "openai"),
    ("cpk_", "chutes"),
    ("sk-", "openai"),
)

DEFAULT_ALLOWED_PROVIDERS: tuple[str, ...] = ("openrouter", "chutes")


class ProviderKeyError(ValueError):
    """The key's provider could not be determined or is not allowed. ``reason`` is machine readable."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


def detect_provider(api_key: str) -> str | None:
    """Return the provider a key belongs to, or None when the prefix is not recognised."""
    key = (api_key or "").strip()
    for prefix, provider in sorted(KEY_PREFIXES, key=lambda item: -len(item[0])):
        if key.startswith(prefix):
            return provider
    return None


def require_allowed_provider(api_key: str, allowed: tuple[str, ...] | list[str] = DEFAULT_ALLOWED_PROVIDERS) -> str:
    """Return the provider of ``api_key`` or raise ProviderKeyError (unknown prefix / provider not allowed).

    An unrecognised prefix is rejected, never defaulted to a provider: several vendors use the "sk-" start.
    """
    provider = detect_provider(api_key)
    if provider is None:
        raise ProviderKeyError(
            "unknown_key_prefix", "The API key prefix is not recognised, so the provider could not be determined."
        )
    if provider not in allowed:
        raise ProviderKeyError(
            "provider_not_allowed",
            f"The key belongs to provider '{provider}', which is not allowed. Allowed providers: {', '.join(allowed)}.",
        )
    return provider


def fingerprint(api_key: str) -> str:
    """A short, non-reversible label for logs. Never log the key itself."""
    import hashlib

    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:8]
