"""How this process opens a URL, and which proxy that would be.

``urllib.request.urlopen`` builds an opener on its first call and caches it in a module-level
global. The proxy configuration is read *then* and never again, so a long-lived process keeps
using the environment it started in. This worker is exactly that: one process answers every tool
call until it is killed. A proxy set or changed afterwards is invisible to the next call, and a
reachability probe that cannot see the current environment reports on an environment that no
longer exists.

``fresh_open`` builds an opener per call instead. urllib does not pool connections across
openers, so nothing is given up by doing so.

The helpers below describe a proxy without ever putting credentials into a report: a proxy URL may
carry ``user:password@``, and both the check output and the parameter snapshots are archived.
"""

from __future__ import annotations

import urllib.parse
import urllib.request


def fresh_open(request: object, timeout: float | None = None) -> object:
    """Open ``request`` through an opener built for this call.

    The signature matches ``urllib.request.urlopen``, so this can stand in for it anywhere the
    caller injects its own opener in tests.
    """

    return urllib.request.build_opener().open(request, timeout=timeout)


def _redact(proxy_url: object) -> str | None:
    """The proxy URL with any credentials removed, or None when there is no usable proxy."""

    if not proxy_url:
        return None
    try:
        parts = urllib.parse.urlsplit(str(proxy_url))
    except ValueError:
        return "***"
    host = parts.hostname
    if not host:
        return "***"
    port = f":{parts.port}" if parts.port else ""
    scheme = f"{parts.scheme}://" if parts.scheme else "//"
    return f"{scheme}{host}{port}"


def proxies_in_effect() -> dict[str, str]:
    """Every proxy this process would use right now, credentials removed.

    This is the value a report records, and the value compared before and after a request to show
    that the environment changed underneath it.
    """

    try:
        resolved = urllib.request.getproxies()
    except Exception:  # noqa: BLE001 - a broken proxy setting must not break a report
        return {}

    described: dict[str, str] = {}
    for scheme, value in resolved.items():
        # `getproxies()` reports the bypass list under the key "no"; it is a host list, not a
        # proxy, and redacting it as a URL would turn it into "***".
        if str(scheme).lower() == "no":
            continue
        redacted = _redact(value)
        if redacted is not None:
            described[str(scheme)] = redacted
    return described


def proxy_source() -> str:
    """Where the proxy settings came from: ``environment``, ``registry``, or ``none``.

    The distinction is worth reporting because only the environment half is visible to every HTTP
    client: a proxy that exists only in the Windows registry is seen by ``urllib`` but not by the
    client SDK's own transport.
    """

    try:
        if urllib.request.getproxies_environment():
            return "environment"
    except Exception:  # noqa: BLE001 - absent or broken on some platforms
        pass

    registry = getattr(urllib.request, "getproxies_registry", None)
    if callable(registry):
        try:
            if registry():
                return "registry"
        except Exception:  # noqa: BLE001
            pass
    return "none"


def proxy_for(url: str) -> str | None:
    """The proxy a request to ``url`` would go through, credentials removed, or None.

    ``no_proxy`` is honoured, so a bypassed host reads as None rather than as the proxy that would
    have been used for every other host.
    """

    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ""
    if host:
        try:
            if urllib.request.proxy_bypass(host):
                return None
        except Exception:  # noqa: BLE001 - a bypass list that cannot be parsed is not a bypass
            pass

    try:
        resolved = urllib.request.getproxies()
    except Exception:  # noqa: BLE001
        return None
    return _redact(resolved.get(parts.scheme) or resolved.get("all"))
