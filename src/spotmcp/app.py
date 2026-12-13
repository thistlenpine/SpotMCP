"""ASGI application factory."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator

import httpx
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from spotmcp import __version__
from spotmcp.auth import JWKSCache, JWTTokenVerifier
from spotmcp.bottlepos import BottlePOSClient
from spotmcp.bottlepos_tools import register_bottlepos_tools
from spotmcp.config import Settings
from spotmcp.logging_config import quiet_transport_loggers
from spotmcp.ratelimit import RateLimiter, RateLimitMiddleware
from spotmcp.tools import register_tools
from spotmcp.upstream import UpstreamClient

SAVED_QUERY_INSTRUCTIONS = (
    "Saved queries: use list_saved_queries to discover queries, get_saved_query to inspect parameters, and "
    "run_saved_query to execute one."
)
BOTTLEPOS_INSTRUCTIONS = (
    "BottlePOS (Spot Spirits point of sale): search_inventory and get_item look up items, prices, cost, "
    "margin and stock; get_sales_report totals item sales for a date range; list_discounts shows promotions."
)
BOTTLEPOS_WRITE_INSTRUCTIONS = (
    "create_discount, delete_discount, set_inventory_count and set_unit_price change live store data "
    "immediately; identify items by code (SKU/UPC) and check the returned before/after values."
)


def instructions(settings: Settings) -> str:
    parts = []
    if settings.bottlepos_url:
        parts.append(BOTTLEPOS_INSTRUCTIONS)
        if settings.bottlepos_write_tools:
            parts.append(BOTTLEPOS_WRITE_INSTRUCTIONS)
    if settings.upstream_base_url:
        parts.append(SAVED_QUERY_INSTRUCTIONS)
    return " ".join(parts)


def _check_middleware_order(app: Starlette) -> None:
    """Fail fast if an SDK/Starlette change would make the rate limiter run before authentication.

    Rate limiting is keyed on the authenticated client, so it must sit inside AuthenticationMiddleware, and
    the middleware stack must not have been built yet (Starlette builds it lazily on first request).
    """
    classes: list[object] = [m.cls for m in app.user_middleware]
    if (
        app.middleware_stack is not None
        or AuthenticationMiddleware not in classes
        or classes.index(AuthenticationMiddleware) > classes.index(RateLimitMiddleware)
    ):
        raise RuntimeError("unexpected middleware layout: rate limiting would not run after authentication")


def create_app(
    settings: Settings,
    *,
    upstream_http: httpx.AsyncClient | None = None,
    idp_http: httpx.AsyncClient | None = None,
    bottlepos_http: httpx.AsyncClient | None = None,
    limiter: RateLimiter | None = None,
) -> Starlette:
    quiet_transport_loggers()
    idp_client = idp_http or httpx.AsyncClient(timeout=httpx.Timeout(10.0), follow_redirects=False)
    jwks = JWKSCache(
        idp_client,
        issuer=settings.oauth_issuer,
        jwks_url=str(settings.oauth_jwks_url) if settings.oauth_jwks_url else None,
        cache_seconds=settings.oauth_jwks_cache_seconds,
        min_refresh_seconds=settings.oauth_jwks_min_refresh_seconds,
        allow_insecure_http=settings.allow_insecure_http,
    )
    verifier = JWTTokenVerifier(
        jwks,
        issuer=settings.oauth_issuer,
        audience=settings.oauth_audience,
        algorithms=settings.oauth_algorithms,
        client_id_claims=settings.oauth_client_id_claims,
        leeway_seconds=settings.oauth_leeway_seconds,
    )
    upstream = UpstreamClient(settings, http=upstream_http) if settings.upstream_base_url else None
    pos = BottlePOSClient(settings, http=bottlepos_http) if settings.bottlepos_url else None

    server: MCPServer = MCPServer(
        name=settings.server_name,
        title=settings.server_title,
        version=__version__,
        instructions=instructions(settings),
        token_verifier=verifier,
        auth=AuthSettings(
            issuer_url=settings.oauth_issuer,  # type: ignore[arg-type]
            resource_server_url=settings.resource_url,
            required_scopes=settings.oauth_required_scopes or None,
            # Audience is validated by the JWT verifier itself.
            validate_token_resource=False,
        ),
        log_level=settings.log_level.upper(),  # type: ignore[arg-type]
    )
    if upstream is not None:
        register_tools(server, settings, upstream)
    if pos is not None:
        register_bottlepos_tools(server, settings, pos)

    @server.custom_route("/healthz", methods=["GET"], include_in_schema=False)  # type: ignore[untyped-decorator]
    async def healthz(_: Request) -> Response:
        return JSONResponse({"status": "ok", "version": __version__})

    security = (
        TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=settings.allowed_hosts,
            allowed_origins=[],
        )
        if settings.allowed_hosts
        else TransportSecuritySettings(enable_dns_rebinding_protection=False)
    )
    app = server.streamable_http_app(
        streamable_http_path=settings.mcp_path,
        stateless_http=True,
        json_response=True,
        transport_security=security,
        host=settings.host,
        max_request_body_size=settings.max_request_body_bytes,
    )
    # Appended last => innermost, i.e. after the SDK's AuthenticationMiddleware has set scope["user"],
    # so requests are limited per authenticated OAuth client.
    app.user_middleware.append(
        Middleware(
            RateLimitMiddleware,
            limiter=limiter
            or RateLimiter(
                per_minute=settings.rate_limit_per_minute,
                burst=settings.rate_limit_burst,
                overrides=settings.rate_limit_overrides,
                max_keys=settings.rate_limit_max_clients,
            ),
            path=settings.mcp_path,
        )
    )

    _check_middleware_order(app)

    sdk_lifespan = app.router.lifespan_context

    @contextlib.asynccontextmanager
    async def lifespan(a: Starlette) -> AsyncIterator[None]:
        try:
            async with sdk_lifespan(a):
                yield
        finally:
            if upstream is not None:
                await upstream.aclose()
            if pos is not None:
                await pos.aclose()
            if idp_http is None:
                await idp_client.aclose()

    app.router.lifespan_context = lifespan
    return app
