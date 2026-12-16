# SPDX-FileCopyrightText: 2026 David Dalzell
# SPDX-License-Identifier: Elastic-2.0

from dataclasses import dataclass
from datetime import datetime, timezone

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from database import SessionLocal, _is_sqlite

# Paths that bypass tenant resolution entirely
_BYPASS_PATHS = {"/health", "/static", "/favicon.ico", "/signup", "/auth/confirm", "/redeem", "/admin", "/updates", "/trial", "/api/trial-signup", "/api/trial-confirm"}
_BYPASS_SLUGS = {"api", "waypoint-ops"}


@dataclass
class TenantContext:
    id: int
    slug: str
    name: str
    schema_name: str | None
    subscription_status: str
    subscription_expires_at: datetime | None
    gemini_api_key: str | None
    anthropic_api_key: str | None
    openai_api_key: str | None
    vision_provider: str | None


_LOCAL_TENANT = TenantContext(
    id=0,
    slug="local",
    name="Local Dev",
    schema_name=None,
    subscription_status="active",
    subscription_expires_at=None,
    gemini_api_key=None,
    anthropic_api_key=None,
    openai_api_key=None,
    vision_provider=None,
)

_cache: dict[str, TenantContext | None] = {}


def _lookup(slug: str) -> TenantContext | None:
    if slug in _cache:
        return _cache[slug]
    from models import Tenant
    db = SessionLocal()
    try:
        t = db.query(Tenant).filter(Tenant.slug == slug).first()
        if not t:
            _cache[slug] = None
            return None
        ctx = TenantContext(
            id=t.id,
            slug=t.slug,
            name=t.name,
            schema_name=t.schema_name,
            subscription_status=t.subscription_status,
            subscription_expires_at=t.subscription_expires_at,
            gemini_api_key=t.gemini_api_key,
            anthropic_api_key=t.anthropic_api_key,
            openai_api_key=t.openai_api_key,
            vision_provider=t.vision_provider,
        )
        _cache[slug] = ctx
        return ctx
    finally:
        db.close()


def invalidate_tenant_cache(slug: str | None = None):
    """Call after updating a tenant record."""
    if slug:
        _cache.pop(slug, None)
    else:
        _cache.clear()


class TenantMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        # Local SQLite dev: skip DB lookup, use synthetic tenant
        if _is_sqlite:
            request.state.tenant = _LOCAL_TENANT
            return await call_next(request)

        host = request.headers.get("host", "")
        slug = host.split(".")[0].split(":")[0]

        # www duplicated the apex domain's content verbatim with no canonical
        # signal between the two, which Google Search Console flags as
        # "Duplicate without user-selected canonical" — redirect instead of
        # serving the same page under both hosts. Checked before the
        # path-bypass list below so it applies to every path (e.g. /redeem),
        # not just the ones that would otherwise reach tenant resolution.
        if slug == "www":
            apex_host = host.split(".", 1)[1]
            target = f"https://{apex_host}{request.url.path}"
            if request.url.query:
                target += f"?{request.url.query}"
            return RedirectResponse(target, status_code=301)

        # Static files and health don't need a tenant
        path = request.url.path
        if any(path.startswith(p) for p in _BYPASS_PATHS):
            request.state.tenant = None
            return await call_next(request)

        if slug in _BYPASS_SLUGS:
            request.state.tenant = None
            return await call_next(request)

        tenant = _lookup(slug)
        if not tenant:
            # Fall back to the default tenant if one is configured.
            # Set DEFAULT_TENANT_SLUG to allow access via the Fly.io hostname
            # or any non-subdomain URL before custom DNS is wired up.
            import os
            default_slug = os.environ.get("DEFAULT_TENANT_SLUG")
            if default_slug:
                tenant = _lookup(default_slug)
            if not tenant:
                return Response(f"Unknown tenant: {slug!r}", status_code=404)

        if tenant.subscription_status == "deleted":
            return Response(f"Unknown tenant: {slug!r}", status_code=404)

        if tenant.subscription_status == "suspended":
            expires = tenant.subscription_expires_at
            if expires and expires.tzinfo is None:
                expires = expires.replace(tzinfo=timezone.utc)
            if not expires or expires < datetime.now(timezone.utc):
                return Response("Subscription expired", status_code=402)
            request.state.subscription_warning = True

        request.state.tenant = tenant
        response = await call_next(request)
        # Belt-and-suspenders alongside /robots.txt: tenant subdomains are
        # private operator apps (including the public demo), never meant to
        # be search results. This header covers API/JSON responses too, not
        # just HTML, in case a crawler already found a direct link.
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
        return response
