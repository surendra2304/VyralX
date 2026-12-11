"""Small timeout-bounded clients for optional FRIDAY Universe integrations.

Endpoint paths are explicit arguments because the peer APIs can evolve
independently. No agent API is called unless its base URL and key are configured.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

from app.config import get_settings


@dataclass(frozen=True)
class Peer:
    name: str
    base_url: str
    api_key: str


def configured_peers() -> dict[str, Peer]:
    settings = get_settings()
    candidates = {
        "friday": (settings.friday_url, settings.friday_api_key),
        "inference": (settings.inference_url, settings.inference_api_key),
        "intelx": (settings.intelx_url, settings.intelx_api_key),
        # TASK-MEM-005-R1: present VyralX's own Memora credential, never
        # MEMORA_API_KEY (Memora's own key).
        "memora": (settings.memora_url, settings.vyralx_memora_api_key or settings.vyralx_api_key),
        "stratex": (getattr(settings, "stratex_url", ""), getattr(settings, "stratex_api_key", "")),
        "forge": (getattr(settings, "forge_url", ""), getattr(settings, "forge_api_key", "")),
        "cortex": (getattr(settings, "cortex_url", ""), getattr(settings, "cortex_api_key", "")),
        "sentinel": (settings.sentinel_url, settings.sentinel_api_key),
        "futuris": (getattr(settings, "futuris_url", ""), getattr(settings, "futuris_api_key", "")),
        "echo": (getattr(settings, "echo_url", ""), getattr(settings, "echo_api_key", "")),
        "mediax": (getattr(settings, "mediax_url", ""), getattr(settings, "mediax_api_key", "")),
        "datax": (getattr(settings, "datax_url", ""), getattr(settings, "datax_api_key", "")),
        "gatekeeper": (getattr(settings, "gatekeeper_url", ""), getattr(settings, "gatekeeper_api_key", "")),
    }
    return {
        name: Peer(name=name, base_url=url.rstrip("/"), api_key=key)
        for name, (url, key) in candidates.items()
        if url.strip() and key.strip()
    }


def peer_health(name: str, *, timeout_seconds: float = 3.0) -> dict[str, Any]:
    peers = configured_peers()
    peer = peers.get(name)
    if peer is None:
        return {"name": name, "configured": False, "reachable": False, "status": "not_configured"}
    headers = {"Authorization": f"Bearer {peer.api_key}", "X-API-Key": peer.api_key, "X-Agent-Name": "vyralx"}
    try:
        response = httpx.get(f"{peer.base_url.rstrip('/')}/health", headers=headers, timeout=timeout_seconds)
        return {
            "name": name,
            "configured": True,
            "reachable": response.is_success,
            "http_status": response.status_code,
            "status": "ok" if response.is_success else "unhealthy",
        }
    except httpx.RequestError as exc:
        return {
            "name": name,
            "configured": True,
            "reachable": False,
            "status": "unreachable",
            "error_type": type(exc).__name__,
        }


def post_peer_json(
    name: str,
    path: str,
    payload: dict[str, Any],
    *,
    timeout_seconds: float = 8.0,
) -> dict[str, Any]:
    """Call an explicitly configured peer endpoint; do not follow arbitrary redirects."""
    if not path.startswith("/") or path.startswith("//"):
        raise ValueError("Peer endpoint path must be an absolute path")
    if "://" in path:
        raise ValueError("Peer endpoint is not a URL")
    if any(segment == ".." for segment in path.split("/")):
        raise ValueError("Peer endpoint path must not contain traversal segments")
    peer = configured_peers().get(name)
    if peer is None:
        raise RuntimeError(f"FRIDAY peer {name!r} is not configured")
    try:
        response = httpx.post(
            peer.base_url.rstrip("/") + path,
            headers={"Authorization": f"Bearer {peer.api_key}", "X-API-Key": peer.api_key, "X-Agent-Name": "vyralx", "Content-Type": "application/json"},
            json=payload,
            timeout=timeout_seconds,
            follow_redirects=False,
        )
        response.raise_for_status()
        if not response.content:
            return {}
        data = response.json()
        if not isinstance(data, dict):
            raise RuntimeError(f"FRIDAY peer {name!r} returned a non-object response")
        return data
    except httpx.HTTPStatusError as exc:
        raise RuntimeError(f"FRIDAY peer {name!r} returned HTTP {exc.response.status_code}") from None
    except httpx.RequestError as exc:
        raise RuntimeError(f"FRIDAY peer {name!r} request failed ({type(exc).__name__})") from None


def post_friday_task_completion(
    *, task_id: str, status: str, result: str = "", error: str = "",
) -> dict[str, Any]:
    """Report a terminal VyralX task using VyralX's own mesh identity key."""
    settings = get_settings()
    base_url = str(settings.friday_url or "").strip().rstrip("/")
    api_key = str(
        getattr(settings, "vyralx_api_key", "") or settings.api_key or ""
    ).strip()
    if not base_url or not api_key:
        raise RuntimeError("FRIDAY completion callback URL or VyralX API key is not configured")
    response = httpx.post(
        f"{base_url}/api/v1/dispatch/completions",
        headers={
            "X-Agent-Name": "VyralX",
            "X-API-Key": api_key,
            "Content-Type": "application/json",
        },
        # Older FRIDAY deployments expose this callback as query parameters;
        # the authenticated JSON endpoint ignores these extras. Sending both
        # keeps mixed-version fleets interoperable during rolling deployment.
        params={"task_id": task_id, "status": status, "result": result, "error": error},
        json={"task_id": task_id, "status": status, "result": result, "error": error},
        timeout=5.0,
        follow_redirects=False,
    )
    response.raise_for_status()
    data = response.json() if response.content else {}
    if not isinstance(data, dict):
        raise RuntimeError("FRIDAY completion callback returned a non-object response")
    return data

def get_peer_json(
    name: str,
    path: str,
    params: dict[str, Any] | None = None,
    *,
    timeout_seconds: float = 8.0,
) -> Any:
    """GET JSON from a configured peer using a fixed, validated path and bounded timeout."""
    if not path.startswith("/") or path.startswith("//") or "://" in path:
        raise ValueError("Peer endpoint path must be an absolute path, not a URL")
    if any(segment == ".." for segment in path.split("/")):
        raise ValueError("Peer endpoint path must not contain traversal segments")
    peer = configured_peers().get(name)
    if peer is None:
        raise RuntimeError(f"FRIDAY peer {name!r} is not configured")
    try:
        response = httpx.get(
            peer.base_url.rstrip("/") + path,
            headers={"Authorization": f"Bearer {peer.api_key}", "X-API-Key": peer.api_key, "X-Agent-Name": "vyralx"},
            params=params or {},
            timeout=timeout_seconds,
            follow_redirects=False,
        )
        response.raise_for_status()
        if not response.content:
            return []
        data = response.json()
        if not isinstance(data, (dict, list)):
            raise RuntimeError(f"FRIDAY peer {name!r} returned an unsupported JSON shape")
        return data
    except httpx.HTTPStatusError as exc:
        raise RuntimeError(f"FRIDAY peer {name!r} returned HTTP {exc.response.status_code}") from None
    except httpx.RequestError as exc:
        raise RuntimeError(f"FRIDAY peer {name!r} request failed ({type(exc).__name__})") from None
