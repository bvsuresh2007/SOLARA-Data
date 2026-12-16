"""API-key authentication for external (server-to-server) access to /api.

Model
-----
- Programmatic consumers (team members, tools, the autonomous runner)
  authenticate with a key sent as ``X-API-Key: <key>`` or
  ``Authorization: Bearer <key>``, matched against the allowlist in
  ``DASHBOARD_API_KEYS``. Entries are per-person ``label:key`` so each call is
  attributable to an owner (logged) and a key can be revoked individually.
- The browser dashboard reaches /api through its own server-side proxy
  (Next.js ``/api/backend/*``), which holds a key — so in production it
  authenticates like any other programmatic consumer. While enforcement is off,
  a request carrying a trusted browser ``Origin`` is also allowed, so a UI that
  still calls /api directly keeps working during rollout.
- If no keys are configured (``DASHBOARD_API_KEYS`` empty), auth is disabled and
  /api is open — preserving local/dev behaviour unchanged.

Enforcement: an ``Origin`` header is browser-set and can be spoofed by a
non-browser client, so the origin allowance is not a hard guarantee. Setting
``REQUIRE_API_KEY=True`` drops the origin allowance entirely, so every /api call
must present a valid key. Roll out in that order: configure the proxy's key,
confirm the dashboard works through it, then flip ``REQUIRE_API_KEY`` on.
"""
import logging

from fastapi import HTTPException, Request, status

from .config import settings

logger = logging.getLogger(__name__)


def _provided_key(request: Request) -> str | None:
    k = request.headers.get("x-api-key")
    if k and k.strip():
        return k.strip()
    auth = request.headers.get("authorization", "")
    if auth[:7].lower() == "bearer ":
        token = auth[7:].strip()
        return token or None
    return None


async def require_api_key(request: Request) -> None:
    """FastAPI dependency: allow the request or raise 401.

    Preflight OPTIONS requests are never gated (CORS needs them to pass).
    """
    if request.method == "OPTIONS":
        return

    key_map = settings.api_key_map()
    if not key_map:
        return  # auth disabled (no keys configured)

    provided = _provided_key(request)
    if provided and provided in key_map:
        logger.info("API access by key owner '%s' — %s %s",
                    key_map[provided], request.method, request.url.path)
        return

    # Origin allowance: only honoured while enforcement is OFF. An Origin header
    # is browser-set and spoofable, so once REQUIRE_API_KEY=True this bypass is
    # removed and every /api call must present a valid key (the dashboard reaches
    # /api through its server-side proxy, which holds a key).
    if not settings.require_api_key:
        origin = request.headers.get("origin", "")
        if origin and origin in set(settings.allowed_origin_list()):
            return  # trusted browser dashboard (see module docstring caveat)

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Missing or invalid API key",
        headers={"WWW-Authenticate": "ApiKey"},
    )
