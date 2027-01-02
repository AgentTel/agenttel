"""Platform configuration loaded from environment variables."""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Annotated
from urllib.parse import quote, urlsplit, urlunsplit

from pydantic import AliasChoices, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode

logger = logging.getLogger(__name__)

# The settings that can be given as an AWS Secrets Manager ARN.
SECRET_ARN_SETTINGS = ("database_url", "redis_url", "clickhouse_admin_password", "llm_api_key", "jwt_secret_key")

# Quotes a value can keep from where it was written: a compose environment list entry
# - KEY="..." keeps them. No ARN has one in it.
_QUOTES = "\"'"
# A Secrets Manager ARN in any partition: arn:PARTITION:secretsmanager:REGION:ACCOUNT:secret:NAME.
# One with a stray quote before it still counts, so it stops startup as a broken ARN rather than
# pass as text.
_SECRET_ARN = re.compile(r"[\s\"']*arn:aws(?:-[a-z]+)*:secretsmanager:")

# What the store's error codes mean here. Any other code is shown as it is, if it looks like one.
_ERROR_CODE = re.compile(r"[A-Za-z][A-Za-z0-9.]{0,63}")
_STORE_ERRORS = {
    "ResourceNotFoundException": "there's no such secret in that region",
    "AccessDeniedException": "access was denied",
}


class SecretUnreadableError(ValueError):
    """A setting names a secret by its ARN, and the secret can't be read."""


def resolve_aws_secret(value: str, setting: str = "a setting") -> str:
    """The secret an AWS Secrets Manager ARN names, fetched with boto3; any other value as it is.

    A secret that can't be read raises SecretUnreadableError, naming the setting and why, rather than
    leave the ARN's own text as the value: a JWT_SECRET_KEY like that would sign logins with a string
    that sits in the config. The message has the secret's name from the ARN, never the secret, the
    account in the ARN, or more of the store's answer than an error code. Whitespace and one pair of
    quotes round the ARN aren't part of it.
    """
    arn = _unquoted(value.strip()) if value else value
    if not arn or not _SECRET_ARN.match(arn):
        return value
    parts = arn.split(":")
    if (len(parts) != 7 or parts[5] != "secret" or not all(parts[3:5]) or not parts[6]
            or any(quote in arn for quote in _QUOTES)):
        raise SecretUnreadableError(
            f"{setting} starts like a Secrets Manager ARN but isn't a whole one "
            "(arn:aws:secretsmanager:REGION:ACCOUNT:secret:NAME)."
        )
    region, name = parts[3], parts[6]
    secret, reason = _fetch_secret(arn, region)
    if reason:
        raise SecretUnreadableError(f"Can't read the secret {setting} names ({name}): {reason}.")
    logger.info("Read %s from the secret its ARN names (%s)", setting, name)
    return secret


def _unquoted(text: str) -> str:
    """The text without one pair of matching quotes round it, and the whitespace inside them."""
    if len(text) >= 2 and text[0] == text[-1] and text[0] in _QUOTES:
        return text[1:-1].strip()
    return text


def _drop_record(record: logging.LogRecord) -> bool:
    return False


def _fetch_secret(arn: str, region: str) -> tuple[str, str]:
    """The secret's text and "", or "" and why it can't be had. Of the store's answer, the reason
    gives at most an error code."""
    try:
        import boto3
        from botocore.exceptions import ClientError, NoCredentialsError
    except ImportError:
        return "", "boto3 isn't installed (pip install boto3)"

    # The client library logs each response body at DEBUG, and this one is the secret.
    bodies = logging.getLogger("botocore.parsers")
    bodies.addFilter(_drop_record)
    try:
        response = boto3.client("secretsmanager", region_name=region).get_secret_value(SecretId=arn)
    except NoCredentialsError:
        return "", "no credentials were found to read it with"
    except ClientError as e:
        code = str(e.response.get("Error", {}).get("Code") or "")
        if not _ERROR_CODE.fullmatch(code):
            return "", "the store answered with an error"
        return "", _STORE_ERRORS.get(code) or f"the store answered {code}"
    except Exception as e:
        return "", f"the request failed ({type(e).__name__})"
    finally:
        bodies.removeFilter(_drop_record)

    secret = response.get("SecretString")
    if isinstance(secret, str) and secret.strip():
        return secret, ""
    if response.get("SecretBinary") is not None:
        return "", "it's a binary secret, and a setting takes text"
    return "", "it's empty"


def read_password_file(path: str) -> str:
    """A password kept in a file, as compose does (deploy/secrets/init.sh). Missing means stop."""
    try:
        return Path(path).read_text().strip("\n")
    except OSError as e:
        raise ValueError(f"Can't read the password file {path}: {e.strerror}") from None


def url_with_password(url: str, password: str) -> str:
    """The URL with this password in it, encoded so any character is safe there."""
    parts = urlsplit(url)
    host = parts.netloc.rpartition("@")[2]
    return urlunsplit(parts._replace(netloc=f"{parts.username or ''}:{quote(password, safe='')}@{host}"))


# Secrets that shipped as defaults or examples at some point. Configuring one is
# refused; an install that ran with one gets a generated secret instead.
PLACEHOLDER_SECRETS = frozenset({
    "change-me-in-production",
    "change-me-in-production-use-a-real-secret",
    "change-me-generate-with-openssl-rand-hex-32",
    "GENERATE_ME_WITH_OPENSSL_RAND_HEX_32",
})

# A JWT_SECRET_KEY set by the operator signs every login token (HS256) and derives the key that
# encrypts the saved LLM key, so a short one can be found offline from one token.
MIN_JWT_SECRET_BYTES = 32
# The first admin is always "admin", so its password is the first one guessed.
MIN_ADMIN_PASSWORD_LENGTH = 12
_BCRYPT_MAX_BYTES = 72  # auth/models.MAX_PASSWORD_BYTES: config can't import auth


def _jwt_secret_problem(secret: str) -> str | None:
    """Why an operator's JWT_SECRET_KEY is refused, or None. Empty is fine: one is generated."""
    if not secret:
        return None
    if secret in PLACEHOLDER_SECRETS:
        return (
            "JWT_SECRET_KEY is set to a published placeholder. Unset it to have "
            "AgentTel generate one, or set your own (e.g. `openssl rand -hex 32`)."
        )
    if not secret.strip() or len(secret.encode("utf-8")) < MIN_JWT_SECRET_BYTES:
        return (
            f"JWT_SECRET_KEY is too short: it needs at least {MIN_JWT_SECRET_BYTES} bytes, as it signs "
            "every login token. Unset it to have AgentTel generate one, or set a random one "
            "(e.g. `openssl rand -hex 32`)."
        )
    return None


def _admin_password_problem(password: str) -> str | None:
    """Why an operator's DEFAULT_ADMIN_PASSWORD is refused, or None. Empty is fine: one is generated."""
    if not password:
        return None
    if password == "admin":
        return (
            "DEFAULT_ADMIN_PASSWORD=admin is not allowed. Unset it to have AgentTel "
            "generate a password on first start, or choose a strong one."
        )
    weak = (
        len(password.strip()) < MIN_ADMIN_PASSWORD_LENGTH
        or len(set(password)) == 1
        or len(password.encode("utf-8")) > _BCRYPT_MAX_BYTES
    )
    if weak:
        return (
            f"DEFAULT_ADMIN_PASSWORD is too weak for the 'admin' account: use {MIN_ADMIN_PASSWORD_LENGTH} "
            f"or more characters (at most {_BCRYPT_MAX_BYTES} bytes), not one character repeated. "
            "Unset it to have AgentTel generate a password on first start."
        )
    return None


class Settings(BaseSettings):
    """Application settings — all values can be overridden via env vars."""

    # LLM
    llm_provider: str = "anthropic"  # "anthropic", "openai" or "gemini" (KNOWN_PROVIDERS in platform/llm/base.py)
    llm_api_key: str = ""
    llm_model: str = ""  # blank = use provider default
    # Where the API key goes instead of the provider's own server. Each is one provider's,
    # and a provider reads only its own. Blank = the provider's own.
    # An OpenAI-compatible server, e.g. Ollama at http://host.docker.internal:11434/v1.
    llm_base_url: str = ""
    # A gateway that speaks the Anthropic API.
    llm_anthropic_base_url: str = ""

    # LLM Resilience
    llm_retry_max_attempts: int = 3
    llm_retry_base_delay: float = 1.0
    llm_retry_max_delay: float = 10.0
    # Current Claude models always think before answering, so a single call
    # can take well over 30s. 120s leaves room for that without hanging agents.
    llm_timeout_seconds: float = 120.0
    llm_circuit_breaker_threshold: int = 5
    llm_circuit_breaker_reset_seconds: float = 60.0
    llm_fallback_provider: str = ""  # e.g. "openai" when primary is "anthropic"
    # Reasoning effort, passed to the provider. Blank = provider default.
    # Anthropic: "low" | "medium" | "high" | "xhigh" | "max" (blank → "medium").
    # OpenAI-compat: use "none" to disable thinking on Ollama models that have it
    # on by default (e.g. qwen3.6:27b); "low"/"medium"/"high" for OpenAI o-series.
    llm_reasoning_effort: str = ""

    # LLM scope controls — lets operators isolate which layers are allowed to
    # call the LLM. When False, background agents skip their LLM-backed
    # reason() path and fall back to heuristics. Interactive chat and
    # investigation are unaffected. Useful during testing to free up quota
    # for interactive work.
    # Toggled live via /api/settings/llm; default True preserves prod behaviour.
    llm_background_agents_enabled: bool = True

    # Notification channels don't send to private or internal addresses. Hosts
    # and CIDRs (comma-separated) this install allows anyway, for its own services.
    notify_allowed_private_destinations: str = ""

    # The install's mail server: email channels with no smtp_host of their own send
    # through it. Blank = none. SMTP_USE_TLS off is for a local relay that can't do STARTTLS.
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = Field("", repr=False)
    smtp_password: str = Field("", repr=False)
    smtp_use_tls: bool = True
    # Who mail through this server comes from. A channel can't pick it: the server is shared.
    smtp_from: str = ""

    # Database
    database_url: str = "postgresql://localhost:5432/agenttel"
    # A file holding the password for DATABASE_URL (likewise REDIS_PASSWORD_FILE and
    # CLICKHOUSE_ADMIN_PASSWORD_FILE). Compose generates them: SECURITY.md.
    database_password_file: str = ""
    storage_backend: str = "postgres"
    db_pool_min_size: int = 5
    db_pool_max_size: int = 20

    # Redis (optional — empty means in-memory fallbacks)
    redis_url: str = ""
    redis_password_file: str = ""

    # AgentTel MCP
    agenttel_mcp_url: str = "http://localhost:8081"

    # OTLP ingestion
    # Where users' apps send OTLP, shown in the first-run snippet (e.g.
    # https://otlp.example.com). Empty = worked out from the request: the proxy's
    # origin when it sends X-Forwarded-Proto and X-Forwarded-Host, else otlp_port
    # on the host the UI was opened on.
    public_otlp_endpoint: str = ""
    # The ingest service's port on this machine.
    otlp_port: int = 4318
    # The Docker network where containers of other Compose projects reach ingest as
    # http://agenttel:4318. docker-compose.yml names it; empty = there's none.
    otlp_network: str = ""

    # Auth
    auth_enabled: bool = True  # Turn off only for local development or tests
    # Empty = generate one on first start and keep it in the database
    # (platform/secrets_bootstrap.py). Known placeholders are refused.
    jwt_secret_key: str = ""
    jwt_expire_minutes: int = 60
    # First admin's password; empty = generate one and log it once at first start.
    default_admin_password: str = ""

    # Server
    host: str = "0.0.0.0"
    port: int = 8000
    log_level: str = "info"
    cors_allowed_origins: str = "http://localhost:5173,http://localhost:3000"
    # API requests a minute for each tenant's signed-in users together (token bucket,
    # middleware/rate_limit_tenant.py); a tenant's own tenants.rate_limit_rpm replaces it. 0 = no limit.
    tenant_rate_limit_rpm: int = Field(600, ge=0)
    # The proxies whose X-Forwarded-For the per-client limits believe (requests without a login, failed
    # sign-ins, sign-ups, failed ingest-key lookups), comma-separated: host names,
    # addresses and CIDRs (middleware/client_address.py). Empty = none: every caller is counted by
    # the address it connects from. "*", a /0 and an entry that can't be read are ignored, with a warning.
    trusted_proxies: str = ""

    # Telemetry store: where spans, logs, metric
    # points and the SLI series live. "postgres" (today's tables), "clickhouse",
    # or "memory" (tests).
    telemetry_store: str = "postgres"
    # ClickHouse (TELEMETRY_STORE=clickhouse). The admin user runs migrations
    # (worker role only) and creates the ingest and reader users, whose
    # passwords are generated into platform_secrets.
    clickhouse_url: str = "http://localhost:8123"
    clickhouse_database: str = "agenttel"
    clickhouse_admin_user: str = "agenttel_admin"
    clickhouse_admin_password: str = ""
    clickhouse_admin_password_file: str = ""
    # How long ClickHouse gathers async inserts before writing a part.
    clickhouse_async_insert_busy_timeout_ms: int = 200
    # Process roles: ingest, api, worker, or a
    # comma-separated list; "all" runs everything in one process.
    agenttel_role: str = "all"
    # Per service, at most this many distinct operation names are kept; new
    # names beyond it are stored as "__other__".
    max_operations_per_service: int = 1000
    # Ingest requests in flight per process; past it, 503 + Retry-After. 0 = no cap.
    # A 512-span request takes ~85 ms of CPU, so 8 keeps the queue under a second.
    ingest_max_inflight: int = 8
    # Chart drill-downs' raw-span reads (request lists, status codes) at once, per tenant and per
    # process (platform/drill.py). They cost far more than the charts' rollup reads, and the
    # built-in agents read the same store. Past either, a request waits up to 2 s, then gets 429.
    drill_raw_reads_per_tenant: int = Field(2, ge=1)
    drill_raw_reads_per_process: int = Field(4, ge=1)

    # Retention, in days. These also set how long the Postgres control-plane tables keep rows:
    # rollup for health scores, event for notification history, audit for the audit log,
    # and its own for the alert history.
    # 0 or less (or a value reaching back before 1970) keeps what a setting covers forever,
    # telemetry and those tables alike (models.telemetry_store.kept_from).
    retention_raw_days: int = 30  # raw spans and metric points
    retention_rollup_days: int = 90
    retention_event_days: int = 30
    retention_audit_days: int = 365
    retention_alert_history_days: int = 90
    retention_interval_hours: int = 24

    # Shutdown
    shutdown_drain_seconds: int = 5

    # Agent defaults
    agent_loop_interval_seconds: int = 30
    # require-approval, auto-approve, record-only or disabled (models/agent.py AgentPolicy)
    agent_default_policy: str = "require-approval"
    # An approved request whose run saved no outcome this long (minutes) after it was approved is marked "outcome
    # unknown", never run again (platform/approval.py mark_outcomes_unknown). Keep it well above the longest run: an
    # external MCP call is cut off after MCP_EXTERNAL_TIMEOUT_SECONDS.
    approval_outcome_unknown_minutes: float = Field(10.0, gt=0)
    # Caps on what an agent does or asks, per agent and tenant in a sliding hour (platform/policy.py):
    # comma-separated type=count, empty for none. Past one, the action is refused as rate-limited and
    # its row says denied. Counted per process. A plugin adds caps for its own types
    # (register_action_policy(caps=)): naming one here replaces it, `type=0` drops it, and empty sets none.
    # Pages (burn_rate_alert, custom_alert, alert_oncall) have none by default: a shared outage raises many
    # at once, and a cap would drop the ones past it.
    agent_action_caps: str = "enforce_deployment_freeze=10,slo_risk_warning=60,budget_warning=60"
    # The cycle breaker (agents/breaker.py): after this many failed cycles in a row for a tenant, the agent
    # pauses for that tenant, for each wait in turn (minutes, comma-separated; the last repeats), and a
    # person is told once. A cycle that works closes it.
    agent_breaker_failures: int = Field(5, ge=1)
    agent_breaker_backoff_minutes: str = "1,5,15,60"
    # The dead-man check (agents/deadman.py): an agent that runs for a tenant and has had no cycle work for this
    # many of its cycle intervals is said to a person once, in the app and on every channel that's on, as a pause
    # is. A tenant its breaker paused is told by that. 0: no notice, but the Prometheus gauges are still set.
    agent_deadman_intervals: int = Field(3, ge=0)

    # AgentTel's own traces (platform/self_telemetry.py): an OTLP/HTTP traces URL, such as
    # http://collector:4318/v1/traces, gets a span for each agent cycle, its phases, LLM calls and tool calls,
    # with no prompt or reply in them. The exporter reads OTEL_EXPORTER_OTLP_HEADERS for any headers. Empty: none,
    # at no cost. Never this server's own ingest: its agents would read their own cycles as a tenant's service.
    self_telemetry_otlp_endpoint: str = ""

    # Per-agent token budgets for background LLM calls, per clock hour and per UTC day, checked before
    # each call (usage_tracker.check_budget()): past either, the agent runs on its rules until the
    # period ends. Counted per process, across tenants. Nothing reads the alert threshold.
    llm_budget_per_agent_hourly: int = 50_000  # tokens/hour/agent (0 = no limit)
    llm_budget_per_agent_daily: int = 500_000  # tokens/day/agent (0 = no limit)
    llm_budget_alert_threshold: float = 0.8

    # Agents register their tools in the shared capability registry when they
    # start, so other agents (and MCP clients) can discover and call them.
    agent_tools_enabled: bool = True

    # Reactive event handling — events trigger immediate agent action
    reactive_events_enabled: bool = False  # Default False; enable per-environment when stable

    # SLO p99 streaming pipeline. When True, the ingest hot path
    # feeds spans into in-memory DDSketches; a background flush+aggregate pair
    # writes server-computed p50/p95/p99 to metrics so the SLO Agent reacts
    # to real latency rather than the SDK's stale baseline.
    slo_streaming_p99_enabled: bool = True
    # Server-side error rate: per-minute (total, errors) counters ride the same
    # pipeline and write computed_error_rate, so plain OpenTelemetry apps get an
    # error rate without the SDK's baseline attribute.
    slo_streaming_error_rate_enabled: bool = True

    # MCP protocol exposure
    mcp_enabled: bool = False  # Gates /mcp endpoint and external server management
    mcp_servers_config_path: str = ""  # Path to mcp_servers.json, empty = no external servers
    # Registered servers can't be private or internal addresses, except these: comma-separated
    # hosts and CIDRs (platform/destinations.py). Servers in the file above are the operator's own.
    mcp_allowed_private_destinations: str = ""
    mcp_external_timeout_seconds: float = 15.0  # Timeout for external MCP calls
    mcp_external_rate_limit: int = 100  # Max external MCP calls per minute per tenant
    # A call to an external tool waiting for a person's approval expires after this long (hours), its arguments gone
    mcp_external_approval_hours: float = 24.0

    # Plugins that must load at startup (comma-separated names, env
    # AGENTTEL_REQUIRED_PLUGINS). A deployment lists the plugins it relies on so a
    # broken install stops startup instead of silently running without an agent.
    required_plugins: Annotated[set[str], NoDecode] = Field(
        default_factory=set,
        validation_alias=AliasChoices("AGENTTEL_REQUIRED_PLUGINS", "required_plugins"),
    )

    @field_validator("required_plugins", mode="before")
    @classmethod
    def _parse_required_plugins(cls, v):
        if isinstance(v, str):
            return {name.strip() for name in v.split(",") if name.strip()}
        return v

    # Environment
    environment: str = "development"  # "development", "staging", "production"
    # /api/demo seeds, breaks and wipes demo data (admins only). Off unless asked for.
    demo_endpoints_enabled: bool = False
    # A public, read-only demo (middleware/read_only_demo.py): every change is refused
    # except signing in and telemetry ingest, visitors without a login are a viewer of
    # the install's own tenant, there's no sign-up, and the first-app ingest key is
    # never shown, even to admins. Needs AUTH_ENABLED.
    read_only_demo: bool = False
    # Where the read-only demo's "run it yourself" link points (GET /api/auth/status).
    # Blank = none.
    quickstart_url: str | None = None

    @field_validator("quickstart_url", mode="before")
    @classmethod
    def _blank_is_none(cls, v):
        if isinstance(v, str):
            return v.strip() or None
        return v

    # Public sign-up creates a new tenant per sign-up, for one server that separate teams share.
    # Off by default: admins add teammates in Settings → Team.
    signup_enabled: bool = False
    # Where to write an ingest key for the demo traffic generator (docker-compose.yml
    # sets /app/data/quickstart-ingest-key). Blank = no quickstart key.
    quickstart_ingest_key_file: str = ""
    frontend_url: str = ""  # For CORS in production, and the link in channel messages and PagerDuty alerts (e.g. "https://app.example.com")

    @model_validator(mode="after")
    def _resolve_aws_secrets(self) -> Settings:
        """Resolve AWS Secrets Manager ARNs for sensitive fields.

        DATABASE_URL, REDIS_URL, CLICKHOUSE_ADMIN_PASSWORD, LLM_API_KEY and JWT_SECRET_KEY can each
        be a Secrets Manager ARN, fetched via boto3. One that can't be read stops startup, every such
        setting named at once: the ARN's own text is never the value.
        """
        unreadable = []
        for name in SECRET_ARN_SETTINGS:
            try:
                setattr(self, name, resolve_aws_secret(getattr(self, name), name.upper()))
            except SecretUnreadableError as e:
                unreadable.append(str(e))
        if unreadable:
            raise ValueError("\n".join([*unreadable, "Startup stops rather than use an ARN as the value."]))
        return self

    @model_validator(mode="after")
    def _read_password_files(self) -> Settings:
        if self.database_password_file:
            self.database_url = url_with_password(self.database_url, read_password_file(self.database_password_file))
        if self.redis_password_file:
            self.redis_url = url_with_password(self.redis_url, read_password_file(self.redis_password_file))
        if self.clickhouse_admin_password_file:
            self.clickhouse_admin_password = read_password_file(self.clickhouse_admin_password_file)
        return self

    @model_validator(mode="after")
    def _reject_default_secrets(self) -> Settings:
        for problem in (_jwt_secret_problem(self.jwt_secret_key), _admin_password_problem(self.default_admin_password)):
            if problem:
                raise ValueError(problem)
        if self.read_only_demo and not self.auth_enabled:
            raise ValueError(
                "READ_ONLY_DEMO needs AUTH_ENABLED=true: with auth off every visitor is an admin."
            )
        # Production environment checks — hard fail on misconfigurations
        if self.environment == "production":
            errors: list[str] = []
            if self.storage_backend != "postgres":
                errors.append(
                    f"STORAGE_BACKEND must be 'postgres' in production (got '{self.storage_backend}')"
                )
            if not self.auth_enabled:
                errors.append(
                    "AUTH_ENABLED must be true in production"
                )
            if self.demo_endpoints_enabled:
                errors.append(
                    "DEMO_ENDPOINTS_ENABLED must be false in production"
                )
            if not self.redis_url:
                errors.append(
                    "REDIS_URL must be set in production"
                )
            if not self.frontend_url:
                errors.append(
                    "FRONTEND_URL must be set in production (for CORS)"
                )
            if errors:
                raise ValueError(
                    "Production configuration errors:\n  - " + "\n  - ".join(errors)
                )
            # No LLM key is a supported mode: the process that runs the agents says so once
            # at INFO (main.log_llm_mode), not every process at import.
        return self

    # Validation errors would otherwise print the input, secrets included.
    model_config = {"env_prefix": "", "env_file": ".env", "hide_input_in_errors": True}


settings = Settings()

# What the environment set, before a saved row or a save changes the settings. A base URL for a
# provider other than the saved one goes back to this: it is the operator's, and a restart reads it.
ENVIRONMENT_BASE_URLS = {
    "llm_anthropic_base_url": settings.llm_anthropic_base_url,
    "llm_base_url": settings.llm_base_url,
}
