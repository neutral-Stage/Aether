"""LLM provider factory — resolves router.yaml roles to concrete clients."""
from __future__ import annotations

import logging
import os
from typing import Any

from .llm import (
    DEFAULT_ANTHROPIC_MODEL,
    GoogleGeminiClient,
    LLM,
    LLMBackend,
    LocalHTTPClient,
    OpenAICompatibleClient,
)

log = logging.getLogger(__name__)

DEFAULT_LOCAL_ENDPOINT = "http://localhost:11434/api/chat"

# Env var names used by provider entries in configs/router.yaml
KNOWN_API_KEY_ENVS = (
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "OPENROUTER_API_KEY",
    "GROQ_API_KEY",
    "FIREWORKS_API_KEY",
    "KILO_API_KEY",
    "KIE_API_KEY",
    "ZAI_API_KEY",
    "GOOGLE_API_KEY",
    "GEMINI_API_KEY",
)


def collect_api_keys() -> dict[str, str | None]:
    """Load provider API keys from the environment."""
    keys: dict[str, str | None] = {}
    for env_name in KNOWN_API_KEY_ENVS:
        keys[env_name] = os.getenv(env_name)
    # Allow GEMINI_API_KEY as alias for GOOGLE_API_KEY
    if not keys.get("GOOGLE_API_KEY") and keys.get("GEMINI_API_KEY"):
        keys["GOOGLE_API_KEY"] = keys["GEMINI_API_KEY"]
    return keys


def is_loopback_url(url: str) -> bool:
    """http(s)://localhost, 127.x or [::1]: a server on this Mac.

    The host must be ``localhost`` or parse as a loopback IP address, so a
    name like ``127.0.0.1.example.com`` (which resolves anywhere) doesn't count.
    """
    import ipaddress
    from urllib.parse import urlparse

    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def resolve_api_key(role_cfg: dict[str, Any], api_keys: dict[str, str | None]) -> str | None:
    env_name = str(role_cfg.get("api_key_env") or "").strip()
    if not env_name:
        return None
    return api_keys.get(env_name) or os.getenv(env_name)


def provider_override(role: str) -> str | None:
    """Provider chosen for ``role`` by environment, e.g. ``AETHER_VISION_PROVIDER``.

    Lets one Mac switch a role to another template in router.yaml (say, a local
    model) from ``.env`` without editing the shared router config.
    """
    value = os.getenv(f"AETHER_{role.upper()}_PROVIDER", "").strip()
    return value or None


def merge_role_config(router_raw: dict[str, Any], role: str) -> dict[str, Any]:
    """Merge a role block with its referenced provider template."""
    roles = router_raw.get("roles") or {}
    role_cfg = dict(roles.get(role) or {})
    provider_name = role_cfg.pop("provider", None)
    override = provider_override(role)
    if override:
        if override in (router_raw.get("providers") or {}):
            provider_name = override
        else:
            log.warning("AETHER_%s_PROVIDER=%r is not a provider in router.yaml; using %r",
                        role.upper(), override, provider_name)
    if provider_name:
        providers = router_raw.get("providers") or {}
        base = dict(providers.get(provider_name) or {})
        if not base:
            log.warning("Role %s references unknown provider %r", role, provider_name)
        base.update(role_cfg)
        role_cfg = base
    return role_cfg


def create_client(
    role_cfg: dict[str, Any],
    *,
    api_keys: dict[str, str | None] | None = None,
    role_name: str = "unknown",
) -> LLMBackend | None:
    """Instantiate an LLM backend from a merged role/provider config."""
    keys = api_keys or collect_api_keys()
    backend = str(role_cfg.get("backend", "anthropic")).lower()
    model = str(role_cfg.get("model", ""))
    max_tokens = int(role_cfg.get("max_tokens", 1024))
    temperature = float(role_cfg.get("temperature", 0))

    if backend == "http":
        return LocalHTTPClient(
            endpoint=str(role_cfg.get("endpoint", DEFAULT_LOCAL_ENDPOINT)),
            model=model or "llama3.2:3b",
            max_tokens=max_tokens,
            temperature=temperature,
            timeout=float(role_cfg.get("timeout_seconds", 30)),
        )

    api_key = resolve_api_key(role_cfg, keys)
    if backend == "anthropic":
        if not api_key:
            log.warning("Skipping role %s: %s not set", role_name, role_cfg.get("api_key_env"))
            return None
        return LLM(
            api_key=api_key,
            model=model or DEFAULT_ANTHROPIC_MODEL,
            max_tokens=max_tokens,
            temperature=temperature,
        )

    if backend in {"openai", "openai_compatible"}:
        base_url = str(role_cfg.get("base_url") or "https://api.openai.com/v1")
        if not api_key and is_loopback_url(base_url):
            api_key = "local"          # local servers (LM Studio, mlx-vlm) need no key
        if not api_key:
            log.warning("Skipping role %s: %s not set", role_name, role_cfg.get("api_key_env"))
            return None
        extra_headers = dict(role_cfg.get("extra_headers") or {})
        provider_label = str(role_cfg.get("provider_label") or role_name)
        return OpenAICompatibleClient(
            api_key=api_key,
            model=model or "gpt-4o-mini",
            base_url=base_url,
            max_tokens=max_tokens,
            temperature=temperature,
            backend_name=provider_label,
            extra_headers=extra_headers or None,
            images=bool(role_cfg.get("images", True)),
        )

    if backend == "google":
        if not api_key:
            log.warning("Skipping role %s: %s not set", role_name, role_cfg.get("api_key_env"))
            return None
        return GoogleGeminiClient(
            api_key=api_key,
            model=model or "gemini-2.0-flash",
            max_tokens=max_tokens,
            temperature=temperature,
        )

    log.warning("Unknown backend %r for role %s", backend, role_name)
    return None


def endpoint_url(role_cfg: dict[str, Any]) -> str:
    """Where the client ``create_client`` builds for this config sends to; "" for a
    provider whose client has its address built in (always a cloud one)."""
    backend = str(role_cfg.get("backend", "anthropic")).lower()
    if backend == "http":
        return str(role_cfg.get("endpoint") or DEFAULT_LOCAL_ENDPOINT)
    if backend in {"openai", "openai_compatible"}:
        return str(role_cfg.get("base_url") or "")
    return ""


def is_usable(role_cfg: dict[str, Any], api_keys: dict[str, str | None]) -> bool:
    """Would ``create_client`` build a client for this config: it has a key, or needs none."""
    backend = str(role_cfg.get("backend", "anthropic")).lower()
    return bool(backend == "http" or resolve_api_key(role_cfg, api_keys)
                or is_loopback_url(endpoint_url(role_cfg)))


def has_cloud_backend(router_raw: dict[str, Any], api_keys: dict[str, str | None] | None = None) -> bool:
    """True if the frontier or vision role has a usable backend.

    That means an API key, or an OpenAI-compatible server on this Mac (Ollama,
    LM Studio, mlx), which needs none — the same rule ``create_client`` applies.
    """
    keys = api_keys or collect_api_keys()
    for role in ("cloud_frontier", "vision"):
        cfg = merge_role_config(router_raw, role)
        backend = str(cfg.get("backend", "anthropic")).lower()
        if backend == "http":
            continue
        if backend == "ocr_only":
            continue
        if is_usable(cfg, keys):
            return True
    return False
