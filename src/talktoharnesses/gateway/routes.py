"""Request routing. A permitted hostname alone never grants credential access."""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from enum import Enum
from urllib.parse import unquote

from tth_types.enums import HarnessKind
from tth_types.sandbox import EgressRule, SandboxPolicy

GATEWAY_HOST = "tth-gateway.invalid"
GATEWAY_PORT = 8080
META_API_HOST = "api.meta.ai"
META_GATEWAY_BASE = f"http://{GATEWAY_HOST}:{GATEWAY_PORT}/v1"
# Credential-free MCP URLs handed to the agent. The gateway forwards them to
# the host relay through a loopback listener bridged to a Unix socket.
MCP_ROUTE_PREFIX = "/__tth/mcp/"
MCP_RELAY_PORT = 8081
MCP_RELAY_SOCKET = "/state/mcp.sock"
# Credential-free provider URLs handed to tth-harness. The gateway forwards
# them to the host provider relay through a loopback listener bridged to a
# Unix socket so neither API keys nor host URLs enter the sandbox.
PROVIDER_ROUTE_PREFIX = "/__tth/provider/"
PROVIDER_RELAY_PORT = 8082
PROVIDER_RELAY_SOCKET = "/state/provider.sock"
# A policy's local services: the gateway listens on its scope-network address
# at each service's port and pipes connections to the host relay's socket
# for the service, <state>/services/<name>.sock.
SERVICE_SOCKET_DIR = "services"


def service_socket(state: str, name: str) -> str:
    return f"{state}/{SERVICE_SOCKET_DIR}/{name}.sock"


class TokenExchange(Enum):
    REFRESH = "refresh"
    CURSOR_LOGIN = "cursor_login"


@dataclass(frozen=True)
class ProviderRoute:
    provider: str
    rule: EgressRule
    exchange: TokenExchange | None = None
    # The only harness kinds the route serves, of those that use its provider;
    # ``None`` is all of them.
    kinds: frozenset[HarnessKind] | None = None


def _routes(provider: str, host: str, paths: tuple[str, ...]) -> tuple[ProviderRoute, ...]:
    return tuple(
        ProviderRoute(provider, EgressRule(host=host, path=path, methods=("GET", "HEAD", "POST")))
        for path in paths
    )


PROVIDER_ROUTES = (
    *_routes("openai", "api.openai.com", ("/v1/responses", "/v1/chat/completions", "/v1/models")),
    *_routes(
        "openai",
        "chatgpt.com",
        (
            "/backend-api/codex/responses",
            "/backend-api/codex/models",
            "/backend-api/wham/usage",
            "/backend-api/wham/accounts/check",
        ),
    ),
    # Codex reads the user's settings at every turn start. Read-only: the
    # sandbox must not change them.
    ProviderRoute("openai", EgressRule(host="chatgpt.com", path="/backend-api/wham/settings/user")),
    ProviderRoute(
        "openai",
        EgressRule(host="auth.openai.com", path="/oauth/token", methods=("POST",)),
        TokenExchange.REFRESH,
    ),
    *_routes(
        "anthropic",
        "api.anthropic.com",
        ("/v1/messages", "/v1/models", "/api/oauth/profile", "/api/oauth/usage"),
    ),
    # Claude Code names the models no alias of its own resolves to
    # (claude-opus-5-5 on CLI 2.1.358) only from the model catalog its
    # organization is served, and reads that catalog only
    # when the account's feature flags say so. Denied either one, a sandboxed
    # CLI lists nothing but its built-in aliases. The flags also turn on
    # telemetry the sandbox goes on denying (Datadog, event logging). Both are
    # Claude Code's alone: the other harnesses that hold an Anthropic
    # credential (OpenCode, Prime Agent) reach inference and nothing of the
    # account.
    ProviderRoute(
        "anthropic",
        EgressRule(host="api.anthropic.com", path="/api/eval", methods=("POST",)),
        kinds=frozenset({HarnessKind.CLAUDE}),
    ),
    ProviderRoute(
        "anthropic",
        EgressRule(host="api.anthropic.com", path="/api/organizations/*/model_selector/cc"),
        kinds=frozenset({HarnessKind.CLAUDE}),
    ),
    *(
        ProviderRoute(
            "anthropic", EgressRule(host=host, path=path, methods=("POST",)), TokenExchange.REFRESH
        )
        for host, path in (
            ("console.anthropic.com", "/v1/oauth/token"),
            ("platform.claude.com", "/v1/oauth/token"),
            ("claude.ai", "/api/oauth/token"),
        )
    ),
    *_routes("xai", "api.x.ai", ("/v1/chat/completions", "/v1/responses", "/v1/models")),
    *_routes(
        "xai",
        "cli-chat-proxy.grok.com",
        (
            "/v1/chat/completions",
            "/v1/responses",
            "/v1/models",
            "/settings",
            # Not Grok 1.0.70's /v1/settings: the account settings it returns
            # turn on session sync and telemetry uploads (turn-deltas, storage,
            # traces, Mixpanel), which the sandbox then denies by the hundred.
            # Denied, Grok keeps its defaults and every step passes (2026-10-26).
        ),
    ),
    ProviderRoute(
        "xai",
        EgressRule(host="auth.x.ai", path="/oauth2/token", methods=("POST",)),
        TokenExchange.REFRESH,
    ),
    *_routes("xai", "auth.x.ai", ("/.well-known/openid-configuration",)),
    *(
        _route
        for host in ("api2.cursor.sh", "api2direct.cursor.sh")
        for _route in _routes(
            "cursor",
            host,
            (
                "/aiserver.v1.AiService/GetUsableModels",
                "/aiserver.v1.AiService/AvailableModels",
                "/aiserver.v1.AiService/GetDefaultModelForCli",
                "/aiserver.v1.AiService/StreamChat",
                "/aiserver.v1.AiService/StreamChatComposer",
                "/aiserver.v1.ServerConfigService/GetServerConfig",
                "/aiserver.v1.DashboardService/GetUserPrivacyMode",
                "/aiserver.v1.DashboardService/GetMe",
                "/aiserver.v1.DashboardService/GetManagedSkills",
                "/aiserver.v1.DashboardService/GetGlobalCommands",
                # Read-only team lookups; while they are denied the shell tool
                # stalls and the agent never asks for a command's approval.
                "/aiserver.v1.DashboardService/GetTeamAdminSettingsOrEmptyIfNotInTeam",
                "/aiserver.v1.DashboardService/GetTeamReposOrEmptyIfNotInTeam",
                # Names the chat from its first prompt. While it was denied every
                # reply in the sandbox ended "Connection stalled"; on a host, with
                # it answered, none did.
                "/aiserver.v1.AiService/NameAgent",
                "/aiserver.v1.AnalyticsService/BootstrapStatsig",
                "/agent.v1.AgentService/Run",
                "/agent.v1.AgentService/RunSSE",
                "/auth/full_stripe_profile",
            ),
        )
    ),
    ProviderRoute(
        "cursor",
        EgressRule(host="api2.cursor.sh", path="/auth/exchange_user_api_key", methods=("POST",)),
        TokenExchange.CURSOR_LOGIN,
    ),
    *_routes(
        "cursor",
        "agentn.global.api5.cursor.sh",
        ("/agent.v1.AgentService/Run", "/agent.v1.AgentService/RunSSE"),
    ),
    *_routes(
        "prime",
        "api.pinference.ai",
        tuple(
            prefix + path
            for prefix in ("/api/v1", "/v1")
            for path in ("/chat/completions", "/responses", "/models")
        ),
    ),
    *_routes(
        "opencode",
        "opencode.ai",
        tuple(
            # The live models.opencode.ai catalog names the base URL; since
            # 2026-10-12 it points free models at /inference/v1 instead of /zen/v1,
            # and since 2026-10-23 at /inference/openai/v1.
            prefix + path
            for prefix in ("/zen/v1", "/inference/v1", "/inference/openai/v1")
            for path in ("/chat/completions", "/responses", "/messages", "/models")
        ),
    ),
    ProviderRoute("opencode", EgressRule(host="models.opencode.ai", path="/api.json")),
    # OpenCode Go, a subscription with a key of its own, on the same host. The
    # live catalog names one base URL per API flavour; the catalog bundled in
    # the CLI (1.18.19), which lists the Go models, names /zen/go/v1.
    *_routes(
        "opencode-go",
        "opencode.ai",
        (
            "/zen/go/v1/chat/completions",
            "/zen/go/v1/responses",
            "/zen/go/v1/messages",
            "/zen/go/v1/models",
            "/inference/go/openai/v1/chat/completions",
            "/inference/go/openai/v1/responses",
            "/inference/go/openai/v1/models",
            "/inference/go/anthropic/v1/messages",
            "/inference/go/anthropic/v1/models",
            "/inference/go/google/v1beta/models",
        ),
    ),
    *_routes("meta", META_API_HOST, ("/v1/responses", "/v1/chat/completions", "/v1/models")),
    ProviderRoute("meta", EgressRule(host=META_API_HOST, path="/muse-code/models")),
    *_routes("meta", "api.llama.com", ("/v1/chat/completions", "/v1/models")),
    # Antigravity (agy) on a Google login: Gemini Code Assist's internal API. The
    # ACP server uses the daily endpoint, the interactive CLI the stable one.
    # Each method is its own path (``/v1internal:<method>``), so each is listed;
    # telemetry, remote-control and sharing methods stay denied.
    *(
        _route
        for host in ("cloudcode-pa.googleapis.com", "daily-cloudcode-pa.googleapis.com")
        for _route in _routes(
            "google",
            host,
            tuple(
                f"/v1internal:{method}"
                for method in (
                    "loadCodeAssist",
                    "onboardUser",
                    "fetchAvailableModels",
                    "fetchAdminControls",
                    "fetchUserInfo",
                    "listExperiments",
                    "retrieveUserQuota",
                    "retrieveUserQuotaSummary",
                    "streamGenerateContent",
                    "generateContent",
                    "countTokens",
                )
            ),
        )
    ),
    *_routes("google", "aicode.googleapis.com", ("/v1alpha:fetchConfig",)),
    # The signed-in account's email, which agy's silent sign-in reads.
    ProviderRoute("google", EgressRule(host="www.googleapis.com", path="/oauth2/v2/userinfo")),
    ProviderRoute(
        "google",
        EgressRule(host="oauth2.googleapis.com", path="/token", methods=("POST",)),
        TokenExchange.REFRESH,
    ),
    # Antigravity on a Gemini API key (GEMINI_API_KEY): the Gemini Developer API.
    *_routes("google", "generativelanguage.googleapis.com", ("/v1beta/models", "/v1/models")),
)

KIND_PROVIDERS: dict[HarnessKind, frozenset[str]] = {
    HarnessKind.CODEX: frozenset({"openai"}),
    HarnessKind.CLAUDE: frozenset({"anthropic"}),
    HarnessKind.CURSOR: frozenset({"cursor"}),
    HarnessKind.GROK: frozenset({"xai"}),
    HarnessKind.MUSE: frozenset({"meta"}),
    HarnessKind.OPENCODE: frozenset(
        {"opencode", "opencode-go", "openai", "anthropic", "xai", "prime", "meta"}
    ),
    HarnessKind.PRIME_AGENT: frozenset({"openai", "anthropic", "xai", "prime"}),
    HarnessKind.ANTIGRAVITY: frozenset({"google"}),
    HarnessKind.HARNESS: frozenset(),
}


def public_address(address: str) -> bool:
    value = ipaddress.ip_address(address)
    if isinstance(value, ipaddress.IPv6Address) and value.ipv4_mapped is not None:
        value = value.ipv4_mapped
    return value.is_global and not value.is_multicast


def normalized_path(raw: str) -> str | None:
    # Not urlsplit: it raises on "//[x/..." and reads "//x/v1/messages" as the
    # path "/v1/messages", while upstream gets the raw target.
    path = raw.partition("?")[0]
    decoded = unquote(path)
    if "%" in decoded or "\\" in decoded or ".." in decoded.split("/") or "\0" in decoded:
        return None
    if not decoded.startswith("/") or decoded.startswith("//"):
        return None
    return decoded


def same_host(authority: str, host: str) -> bool:
    """Whether a Host header or request-target authority names this HTTPS host.

    Only ASCII case, a trailing dot and the default port may differ. CDNs route by
    this name rather than by the connected address or SNI.
    """
    # str.lower() folds some non-ASCII letters (KELVIN SIGN) into ASCII ones.
    return authority.isascii() and (
        authority.lower().removesuffix(":443").rstrip(".") == host.lower().rstrip(".")
    )


def matches(rule: EgressRule, host: str, path: str, method: str) -> bool:
    prefix = rule.path.rstrip("/")
    return (
        host.lower().rstrip(".") == rule.host
        and method in rule.methods
        and (path == prefix or path.startswith(prefix + "/"))
    )


# What a ``*`` segment of a provider route's path stands for: one identifier.
# Nothing an upstream could read as another resource than the one matched
# (".", an encoded "?" or "#", ";parameters", a space).
_ID_SEGMENT = re.compile(r"[A-Za-z0-9_-]+")


def _route_matches(rule: EgressRule, host: str, path: str, method: str) -> bool:
    """``matches``, where a ``*`` segment of a provider route's path stands for
    one identifier (an organization's id, say). Such a route is the path
    itself, not a prefix: nothing may follow its last segment.

    Only provider routes read ``*`` this way: in a policy's own egress rule it
    is an ordinary character."""
    pattern = rule.path.rstrip("/").split("/")
    if "*" not in pattern:
        return matches(rule, host, path, method)
    segments = path.split("/")
    return (
        host.lower().rstrip(".") == rule.host
        and method in rule.methods
        and len(segments) == len(pattern)
        and all(
            _ID_SEGMENT.fullmatch(got) is not None if want == "*" else got == want
            for want, got in zip(pattern, segments, strict=True)
        )
    )


class RouteIndex:
    """Host-indexed lookup over a harness kind's provider routes."""

    def __init__(self, routes: tuple[ProviderRoute, ...]) -> None:
        by_host: dict[str, list[ProviderRoute]] = {}
        for route in routes:
            by_host.setdefault(route.rule.host, []).append(route)
        self._by_host: dict[str, tuple[ProviderRoute, ...]] = {
            host: tuple(entries) for host, entries in by_host.items()
        }
        self.routes = routes
        self.hosts: frozenset[str] = frozenset(self._by_host)

    def match(self, host: str, path: str, method: str) -> ProviderRoute | None:
        normalized_host = host.lower().rstrip(".")
        candidates = self._by_host.get(normalized_host)
        if not candidates:
            return None
        return next(
            (route for route in candidates if _route_matches(route.rule, host, path, method)),
            None,
        )


def kind_routes(kind: HarnessKind) -> tuple[ProviderRoute, ...]:
    """The provider routes a harness kind's sandbox may use."""
    return _KIND_ROUTE_INDEX[kind].routes


_KIND_ROUTE_INDEX: dict[HarnessKind, RouteIndex] = {
    kind: RouteIndex(
        tuple(
            route
            for route in PROVIDER_ROUTES
            if route.provider in KIND_PROVIDERS[kind]
            and (route.kinds is None or kind in route.kinds)
        )
    )
    for kind in HarnessKind
}


def route_index(kind: HarnessKind) -> RouteIndex:
    """Return the pre-built host-indexed provider routes for ``kind``."""
    return _KIND_ROUTE_INDEX[kind]


def provider_route(kind: HarnessKind, host: str, path: str, method: str) -> ProviderRoute | None:
    return _KIND_ROUTE_INDEX[kind].match(host, path, method)


def permitted_request(policy: SandboxPolicy, host: str, raw_path: str, method: str) -> bool:
    path = normalized_path(raw_path)
    if path is None:
        return False
    # Git writes remain forbidden even when a project permits reads from a forge.
    if "git-receive-pack" in unquote(raw_path).lower():
        return False
    return any(matches(rule, host, path, method) for rule in policy.egress)
