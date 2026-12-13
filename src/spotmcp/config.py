"""Runtime configuration, loaded from ``SPOTMCP_*`` environment variables."""

from __future__ import annotations

import math
from enum import StrEnum
from typing import Annotated, Self
from urllib.parse import urlparse

from pydantic import AnyHttpUrl, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


def is_https_or_local(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme == "https" or (parsed.scheme == "http" and parsed.hostname in LOCAL_HOSTS)


LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _split_csv(value: object) -> object:
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return value


class UpstreamAuthMode(StrEnum):
    NONE = "none"
    STATIC_BEARER = "static_bearer"
    API_KEY = "api_key"
    CLIENT_CREDENTIALS = "client_credentials"


CsvList = Annotated[list[str], NoDecode]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SPOTMCP_", env_file=".env", extra="ignore")

    # --- HTTP server -------------------------------------------------------
    host: str = "0.0.0.0"  # noqa: S104 - container default; bind address is configurable
    port: int = 8080
    mcp_path: str = "/mcp"
    # Public URL of this server (the OAuth protected resource identifier), e.g. https://spotmcp.example.com/mcp
    resource_url: AnyHttpUrl
    # Accepted Host headers (DNS-rebinding protection). Empty disables the check, e.g. behind a proxy.
    allowed_hosts: CsvList = Field(default_factory=list)
    log_level: str = "INFO"
    # Identity this server reports to MCP clients (serverInfo.name / serverInfo.title).
    server_name: str = Field(default="spotmcp", min_length=1, max_length=128)
    server_title: str = Field(default="SpotMCP", min_length=1, max_length=256)
    # Maximum size of an incoming MCP request body.
    max_request_body_bytes: int = Field(default=256 * 1024, ge=1024)
    # Permit plain-http IdP/upstream/resource URLs to non-local hosts. Development only.
    allow_insecure_http: bool = False

    # --- OAuth / IdP (incoming requests) ------------------------------------
    # Compared exactly against the token's `iss` claim (mind trailing slashes).
    oauth_issuer: str
    # Expected `aud` claim(s). At least one must match.
    oauth_audience: CsvList
    # If unset, discovered from {issuer}/.well-known/openid-configuration.
    oauth_jwks_url: AnyHttpUrl | None = None
    oauth_algorithms: CsvList = Field(default_factory=lambda: ["RS256", "RS384", "RS512", "ES256", "PS256"])
    oauth_required_scopes: CsvList = Field(default_factory=list)
    # Claims checked (in order) to identify the OAuth client. Falls back to `sub`.
    oauth_client_id_claims: CsvList = Field(default_factory=lambda: ["client_id", "azp", "cid", "appid"])
    oauth_leeway_seconds: int = Field(default=30, ge=0, le=300)
    oauth_jwks_cache_seconds: int = Field(default=3600, ge=60)
    # Minimum seconds between forced JWKS refreshes triggered by an unknown `kid`.
    oauth_jwks_min_refresh_seconds: int = Field(default=30, ge=1)

    # --- Rate limiting (per OAuth client) -----------------------------------
    rate_limit_per_minute: float = Field(default=60, gt=0)
    rate_limit_burst: int = Field(default=10, ge=1)
    # Per-client overrides, e.g. "svc-a=120,svc-b=10" (requests per minute).
    rate_limit_overrides: Annotated[dict[str, float], NoDecode] = Field(default_factory=dict)
    rate_limit_max_clients: int = Field(default=10_000, ge=1)

    # --- BottlePOS admin API (optional backend) ------------------------------
    # e.g. https://spotspirits.bottlepos.com. When set, the BottlePOS tools are registered.
    bottlepos_url: AnyHttpUrl | None = None
    bottlepos_username: str | None = None
    bottlepos_password: SecretStr | None = None
    # Stock location the Inventory screen edits ("Inventory" is location 1).
    bottlepos_location_id: str = "1"
    # Store time zone: sales report days are whole local days.
    bottlepos_timezone: str = "America/Chicago"
    bottlepos_timeout_seconds: float = Field(default=30, gt=0)
    bottlepos_report_timeout_seconds: float = Field(default=120, gt=0)
    # Register the tools that change BottlePOS (discounts, stock counts, prices).
    bottlepos_write_tools: bool = True

    # --- Upstream internal saved-query REST API (optional backend) ----------
    upstream_base_url: AnyHttpUrl | None = None
    upstream_list_path: str = "/saved-queries"
    upstream_get_path: str = "/saved-queries/{query_id}"
    upstream_run_path: str = "/saved-queries/{query_id}/execute"
    upstream_run_method: str = "POST"
    # Sent with every saved-query execution so the upstream refuses anything that would write.
    # Set by the server, never by MCP callers.
    upstream_read_only: bool = True
    upstream_read_only_field: str = Field(default="read_only", min_length=1)
    upstream_health_path: str = "/health"
    upstream_auth_mode: UpstreamAuthMode = UpstreamAuthMode.NONE
    upstream_bearer_token: SecretStr | None = None
    upstream_api_key: SecretStr | None = None
    upstream_api_key_header: str = "X-API-Key"
    upstream_token_url: AnyHttpUrl | None = None
    upstream_client_id: str | None = None
    upstream_client_secret: SecretStr | None = None
    upstream_scope: str | None = None
    upstream_audience: str | None = None
    upstream_verify_tls: bool = True
    upstream_ca_bundle: str | None = None

    # --- Saved query execution ----------------------------------------------
    query_default_timeout_seconds: float = Field(default=30, gt=0)
    query_max_timeout_seconds: float = Field(default=120, gt=0)
    # Timeout for metadata calls (list/describe/health).
    metadata_timeout_seconds: float = Field(default=10, gt=0)
    max_rows: int = Field(default=1000, ge=1)
    max_response_bytes: int = Field(default=5 * 1024 * 1024, ge=1024)
    # Key in the upstream run response holding the result rows (used for row truncation).
    rows_field: str = "rows"
    # Field identifying a query in the upstream listing (used to filter the listing by the allow-list).
    query_id_field: str = "id"
    # Allow-list of saved query IDs callers may describe/run. Only list queries that are read-only upstream.
    # Required unless allow_any_query is true.
    allowed_query_ids: CsvList = Field(default_factory=list)
    # Explicit opt-out of the allow-list: permit every query the upstream exposes.
    allow_any_query: bool = False
    # Concurrency caps on in-flight saved-query executions (server-wide and per OAuth client).
    max_concurrent_queries: int = Field(default=20, ge=1)
    max_concurrent_queries_per_client: int = Field(default=4, ge=1)

    @field_validator(
        "allowed_hosts",
        "oauth_audience",
        "oauth_algorithms",
        "oauth_required_scopes",
        "oauth_client_id_claims",
        "allowed_query_ids",
        mode="before",
    )
    @classmethod
    def _csv(cls, value: object) -> object:
        return _split_csv(value)

    @field_validator("rate_limit_overrides", mode="before")
    @classmethod
    def _overrides(cls, value: object) -> object:
        if isinstance(value, str):
            result: dict[str, float] = {}
            items: list[str] = _split_csv(value)  # type: ignore[assignment]
            for item in items:
                client, sep, rate = item.rpartition("=")
                if not sep or not client:
                    raise ValueError(f"invalid rate limit override {item!r}; expected client=rate")
                try:
                    result[client.strip()] = float(rate)
                except ValueError:
                    raise ValueError(f"invalid rate in override {item!r}") from None
            return result
        return value

    @field_validator("rate_limit_overrides", mode="after")
    @classmethod
    def _overrides_positive(cls, value: dict[str, float]) -> dict[str, float]:
        # nan would never drain the bucket (silent bypass); 0 / negative would lock the client out forever.
        for client, per_minute in value.items():
            if not math.isfinite(per_minute) or per_minute <= 0:
                raise ValueError(f"rate limit override for {client!r} must be a positive finite number")
        return value

    @field_validator("oauth_algorithms")
    @classmethod
    def _asymmetric_only(cls, value: list[str]) -> list[str]:
        allowed = {"RS256", "RS384", "RS512", "ES256", "ES384", "ES512", "PS256", "PS384", "PS512", "EdDSA"}
        bad = [alg for alg in value if alg not in allowed]
        if bad:
            raise ValueError(f"unsupported or symmetric JWT algorithms: {bad}")
        if not value:
            raise ValueError("at least one JWT algorithm is required")
        return value

    @field_validator("oauth_issuer")
    @classmethod
    def _issuer(cls, value: str) -> str:
        if not value.startswith(("https://", "http://")):
            raise ValueError("oauth_issuer must be an http(s) URL")
        return value

    @field_validator("oauth_audience")
    @classmethod
    def _audience_required(cls, value: list[str]) -> list[str]:
        if not value:
            raise ValueError("SPOTMCP_OAUTH_AUDIENCE is required")
        return value

    @field_validator("upstream_run_method")
    @classmethod
    def _run_method(cls, value: str) -> str:
        value = value.upper()
        if value not in {"GET", "POST"}:
            raise ValueError("upstream_run_method must be GET or POST")
        return value

    @field_validator("upstream_list_path", "upstream_get_path", "upstream_run_path", "upstream_health_path")
    @classmethod
    def _path(cls, value: str) -> str:
        if not value.startswith("/") or "://" in value:
            raise ValueError("upstream paths must be relative paths starting with '/'")
        return value

    @model_validator(mode="after")
    def _check(self) -> Self:
        if not self.upstream_base_url and not self.bottlepos_url:
            raise ValueError(
                "configure at least one backend: SPOTMCP_UPSTREAM_BASE_URL or SPOTMCP_BOTTLEPOS_URL"
            )
        if self.bottlepos_url and not (self.bottlepos_username and self.bottlepos_password):
            raise ValueError(
                "SPOTMCP_BOTTLEPOS_USERNAME and SPOTMCP_BOTTLEPOS_PASSWORD are required "
                "with SPOTMCP_BOTTLEPOS_URL"
            )
        if self.upstream_base_url and not self.allowed_query_ids and not self.allow_any_query:
            raise ValueError(
                "SPOTMCP_ALLOWED_QUERY_IDS is required (list the read-only saved queries callers may run); "
                "set SPOTMCP_ALLOW_ANY_QUERY=true to deliberately expose every upstream query"
            )
        if not self.allow_insecure_http:
            urls = {
                "resource_url": str(self.resource_url),
                "oauth_issuer": self.oauth_issuer,
                "oauth_jwks_url": str(self.oauth_jwks_url) if self.oauth_jwks_url else None,
                "upstream_base_url": str(self.upstream_base_url) if self.upstream_base_url else None,
                "bottlepos_url": str(self.bottlepos_url) if self.bottlepos_url else None,
                "upstream_token_url": str(self.upstream_token_url) if self.upstream_token_url else None,
            }
            for name, url in urls.items():
                if url and not is_https_or_local(url):
                    raise ValueError(
                        f"{name} must use https (set SPOTMCP_ALLOW_INSECURE_HTTP=true for local development)"
                    )
        if self.query_default_timeout_seconds > self.query_max_timeout_seconds:
            raise ValueError("query_default_timeout_seconds must not exceed query_max_timeout_seconds")
        mode = self.upstream_auth_mode
        if mode is UpstreamAuthMode.STATIC_BEARER and not self.upstream_bearer_token:
            raise ValueError("upstream_bearer_token is required for static_bearer auth")
        if mode is UpstreamAuthMode.API_KEY and not self.upstream_api_key:
            raise ValueError("upstream_api_key is required for api_key auth")
        if mode is UpstreamAuthMode.CLIENT_CREDENTIALS and not (
            self.upstream_token_url and self.upstream_client_id and self.upstream_client_secret
        ):
            raise ValueError(
                "upstream_token_url, upstream_client_id and upstream_client_secret are required "
                "for client_credentials auth"
            )
        return self
