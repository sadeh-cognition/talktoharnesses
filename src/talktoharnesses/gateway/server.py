"""HTTPS gateway process. Never run this process inside an agent container."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import ipaddress
import json
import logging
import socket
import struct
import sys
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from itertools import cycle, islice
from pathlib import Path
from typing import TYPE_CHECKING, Any, TextIO, cast
from urllib.parse import parse_qs, urlencode

from mitmproxy import http, options
from mitmproxy.proxy import server_hooks
from pydantic import BaseModel, Field, field_validator
from tth_types.enums import HarnessKind
from tth_types.sandbox import CommandCheck, SandboxPolicyRevision

from talktoharnesses.command_policy import check_command
from talktoharnesses.gateway.credentials import (
    CredentialVault,
    UnsupportedCredential,
)
from talktoharnesses.gateway.routes import (
    GATEWAY_HOST,
    GATEWAY_PORT,
    MCP_RELAY_PORT,
    MCP_RELAY_SOCKET,
    MCP_ROUTE_PREFIX,
    META_API_HOST,
    PROVIDER_RELAY_PORT,
    PROVIDER_RELAY_SOCKET,
    PROVIDER_ROUTE_PREFIX,
    ProviderRoute,
    TokenExchange,
    normalized_path,
    permitted_request,
    public_address,
    route_index,
    same_host,
    service_socket,
)
from talktoharnesses.gateway.streams import splice

if TYPE_CHECKING:
    from mitmproxy.tools.dump import DumpMaster

logger = logging.getLogger(__name__)
logger.addHandler(logging.StreamHandler())
logger.setLevel(logging.WARNING)
logger.propagate = False

CONNECTION_DENIED = "Sandbox policy denied this connection."
PRIVATE_ADDRESS_DENIED = "Sandbox policy denied this address."
# How much of a denied path log_denied_paths records.
RECORDED_PATH_LIMIT = 200
# A normal connect answers in well under a second; a lost SYN is resent at 1 s.
CONNECT_RETRY_DELAY = 1.0
CONNECT_ATTEMPTS = 4
# Standard RFC 6749 OAuth error codes safe to forward on a failed token
# exchange so native clients recognize expired/revoked refresh tokens instead
# of retrying blindly. Arbitrary upstream descriptions are never forwarded.
_OAUTH_ERROR_CODES = frozenset(
    {
        "invalid_grant",
        "invalid_client",
        "invalid_request",
        "invalid_token",
        "unauthorized_client",
        "access_denied",
        "expired_token",
    }
)


def _upstream_oauth_error(response: http.Response) -> str | None:
    try:
        document = json.loads(response.get_text() or "")
    except (ValueError, UnicodeError):
        return None
    if isinstance(document, dict):
        code = document.get("error")
        if isinstance(code, str) and code in _OAUTH_ERROR_CODES:
            return code
    return None


class GatewayConfig(BaseModel):
    revision: SandboxPolicyRevision
    kind: HarnessKind
    seed: str = Field(repr=False)
    control_token: str = Field(repr=False)
    split_token: str = Field(repr=False)
    split_address: str
    auth_file: str | None = None
    # Host bind identity used during reconciliation; the gateway opens auth_file.
    auth_source: str | None = None
    # The daemon sources of the gateway's binds, also only for reconciliation.
    mount_sources: dict[str, str] = Field(default_factory=dict)
    api_keys: dict[str, str] = Field(default_factory=dict, repr=False)
    cursor_login_file: str = "/state/cursor-login.json"
    # Also record each denial's method and path (never its query) in
    # denials_file, one JSON object a line, to name an endpoint a provider CLI
    # started calling. The log line keeps only the host.
    log_denied_paths: bool = False
    denials_file: str = "/state/denials.jsonl"

    @field_validator("split_address")
    @classmethod
    def split_ip_literal(cls, value: str) -> str:
        # The split route skips the public-address check only because
        # GatewayEventLoop never resolves an IP literal.
        if "%" in value:
            raise ValueError("The split address must be an IP address without a zone.")
        ipaddress.ip_address(value)
        return value


# Canonical credential-bearing request headers: shared across MCP stripping,
# provider handle substitution, and general egress denial so they never drift.
_AUTH_SUBSTITUTION_HEADERS = ("Authorization", "X-Api-Key", "Api-Key", "X-Goog-Api-Key")
CREDENTIAL_REQUEST_HEADERS = (*_AUTH_SUBSTITUTION_HEADERS, "Cookie")
_MCP_STRIPPED_HEADERS = (*CREDENTIAL_REQUEST_HEADERS, "Proxy-Authorization")

_ROUTE_METADATA_KEY = "tth_route"


class _StaticRoute(Enum):
    CONTROL = "control"
    COMMAND_CHECK = "command_check"
    DENIED = "denied"


@dataclass(frozen=True, slots=True)
class _ProviderApiRoute:
    route: ProviderRoute


@dataclass(slots=True)
class _TokenExchangeRoute:
    route: ProviderRoute
    exchange: TokenExchange
    lock_stream: TextIO | None = None

    def release_lock(self) -> None:
        stream, self.lock_stream = self.lock_stream, None
        if stream is not None:
            stream.close()


_FlowRoute = _StaticRoute | _ProviderApiRoute | _TokenExchangeRoute


class PolicyGateway:
    def __init__(self, config: GatewayConfig) -> None:
        self.config = config
        self._routes = route_index(config.kind)
        self.admitted_hosts = frozenset(
            {rule.host for rule in config.revision.policy.egress} | self._routes.hosts
        )
        self.vault = CredentialVault(
            kind=config.kind,
            seed=config.seed,
            auth_file=Path(config.auth_file) if config.auth_file else None,
            api_keys=config.api_keys,
            cursor_login_file=Path(config.cursor_login_file) if config.cursor_login_file else None,
        )
        # denials_file, opened on the first denial it records.
        self._denials: TextIO | None = None

    def _log_denial(self, reason: str, host: str, request: http.Request | None = None) -> None:
        # Log the host so denials can be diagnosed. Do not log paths, query
        # strings, bodies or headers. They can contain credentials or arbitrary
        # text even when a request was denied.
        logger.warning(
            "sandbox_policy_denied policy=%s revision=%s reason=%s host=%s",
            self.config.revision.ref.id,
            self.config.revision.ref.revision,
            reason,
            host,
        )
        if self.config.log_denied_paths:
            path = method = ""
            if request is not None and request.method != "CONNECT":
                method, path = request.method, request.path.partition("?")[0]
            # json.dumps escapes control characters and undecodable bytes, so a
            # path can neither break the record nor make it unwritable.
            self._record_denial(
                {
                    "reason": reason,
                    "host": host,
                    "method": method,
                    "path": path[:RECORDED_PATH_LIMIT],
                }
            )

    def _record_denial(self, record: dict[str, str]) -> None:
        # Diagnostics only: a failed write must not change the denial or its
        # reason. One line-buffered handle keeps each record to a single write.
        try:
            if self._denials is None:
                self._denials = Path(self.config.denials_file).open(  # noqa: SIM115 -- kept open
                    "a", encoding="utf-8", buffering=1
                )
            self._denials.write(json.dumps(record) + "\n")
        except OSError as error:
            logger.warning("denial_record_failed error=%s", type(error).__name__)

    @staticmethod
    def _flow_route(flow: http.HTTPFlow) -> _FlowRoute | None:
        return cast(_FlowRoute | None, flow.metadata.get(_ROUTE_METADATA_KEY))

    @staticmethod
    def _set_route(flow: http.HTTPFlow, route: _FlowRoute) -> None:
        previous = flow.metadata.get(_ROUTE_METADATA_KEY)
        if isinstance(previous, _TokenExchangeRoute) and previous is not route:
            previous.release_lock()
        flow.metadata[_ROUTE_METADATA_KEY] = route

    @staticmethod
    def _forward_to_relay(request: http.Request, port: int) -> None:
        for name in _MCP_STRIPPED_HEADERS:
            cast(Any, request.headers).pop(name, None)
        request.scheme = "http"
        request.host = "127.0.0.1"
        request.port = port
        cast(Any, request.headers)["Host"] = f"127.0.0.1:{port}"
        request.stream = True

    def _deny(self, flow: http.HTTPFlow, reason: str = "egress_denied") -> None:
        # Transition to _StaticRoute.DENIED (which also releases any refresh lock)
        # so _response() never overwrites the gateway's own denial body.
        self._set_route(flow, _StaticRoute.DENIED)
        # The response first: whatever recording the denial raises, it stays denied.
        flow.response = http.Response.make(
            403,
            json.dumps(
                {
                    "error": reason,
                    "policy": str(self.config.revision.ref.id),
                    "revision": self.config.revision.ref.revision,
                }
            ).encode(),
            {"Content-Type": "application/json"},
        )
        self._log_denial(reason, flow.request.host, flow.request)

    def _fail_closed(self, flow: http.HTTPFlow, hook: str, error: Exception) -> None:
        """Deny a flow whose hook raised: an unexpected error must never forward it.

        mitmproxy logs a hook's exception and carries on with the flow, so
        without this a raise anywhere before a denial would allow the request.
        """
        self._unlock(flow)
        # The error's text can quote request values; its type cannot.
        logger.warning("gateway_error hook=%s error=%s", hook, type(error).__name__)
        with contextlib.suppress(Exception):
            # _deny sets _StaticRoute.DENIED and the response before anything in it can raise.
            self._deny(flow, "gateway_error")

    def http_connect(self, flow: http.HTTPFlow) -> None:
        try:
            self._http_connect(flow)
        except Exception as error:
            self._fail_closed(flow, "http_connect", error)

    def _http_connect(self, flow: http.HTTPFlow) -> None:
        if flow.request.host.lower().rstrip(".") not in self.admitted_hosts:
            self._deny(flow)
        elif flow.request.port != 443:
            self._deny(flow, "port_denied")

    async def _acquire_refresh_lock(self, exchange: TokenExchange) -> TextIO:
        # Linux-only (runs inside the gateway container); deferred so Windows
        # can import GatewayConfig without fcntl.
        import fcntl

        stream = self.vault.exchange_file(exchange).with_suffix(".tth-refresh.lock").open("a")
        try:
            async with asyncio.timeout(30):
                while True:
                    try:
                        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        await asyncio.sleep(0.05)
            return stream
        except BaseException:
            stream.close()
            raise

    @classmethod
    def _unlock(cls, flow: http.HTTPFlow) -> None:
        route = cls._flow_route(flow)
        if isinstance(route, _TokenExchangeRoute):
            route.release_lock()

    async def requestheaders(self, flow: http.HTTPFlow) -> None:
        try:
            await self._requestheaders(flow)
        except Exception as error:
            self._fail_closed(flow, "requestheaders", error)

    async def _requestheaders(self, flow: http.HTTPFlow) -> None:
        request = flow.request
        path = normalized_path(request.path)
        if path is None:
            self._deny(flow)
            return
        if (
            self.config.kind is HarnessKind.MUSE
            and request.host == GATEWAY_HOST
            and request.port == GATEWAY_PORT
            and self._routes.match(META_API_HOST, path, request.method) is not None
        ):
            request.scheme = "https"
            request.host = META_API_HOST
            request.port = 443
            cast(Any, request.headers)["Host"] = META_API_HOST
        if path.startswith("/split/"):
            health = path == "/split/v1/health" and request.method == "GET"
            token = cast(Any, request.headers).pop("X-TTH-Split-Token", "")
            if not health and not hmac.compare_digest(token, self.config.control_token):
                self._deny(flow, "control_access_denied")
                return
            request.scheme = "http"
            request.host = self.config.split_address
            request.port = 8010
            request.path = request.path.removeprefix("/split")
            cast(Any, request.headers)["Host"] = f"{request.host}:8010"
            cast(Any, request.headers)["X-TTH-Split-Token"] = self.config.split_token
            self._set_route(flow, _StaticRoute.CONTROL)
            return
        if (
            request.host == GATEWAY_HOST
            and path == "/__tth/command-check"
            and request.method == "POST"
        ):
            self._set_route(flow, _StaticRoute.COMMAND_CHECK)
            return
        if (
            request.host == GATEWAY_HOST
            and request.port == GATEWAY_PORT
            and path.startswith(MCP_ROUTE_PREFIX)
        ):
            # The host relay adds the server's real headers; anything the
            # agent supplies is discarded rather than forwarded.
            self._forward_to_relay(request, MCP_RELAY_PORT)
            return
        if (
            self.config.kind is HarnessKind.HARNESS
            and request.host == GATEWAY_HOST
            and request.port == GATEWAY_PORT
            and path.startswith(PROVIDER_ROUTE_PREFIX)
        ):
            # Only tth-harness may reach the host provider relay; credentials
            # are injected on the host side after allowlist checks.
            self._forward_to_relay(request, PROVIDER_RELAY_PORT)
            return
        if request.scheme != "https" or request.port != 443:
            admitted = request.host.lower().rstrip(".") in self.admitted_hosts
            self._deny(flow, "port_denied" if admitted else "egress_denied")
            return
        # Inside a CONNECT tunnel request.host is the tunnel's address, but the
        # agent's Host headers and request-target authority (absolute-form or
        # HTTP/2 :authority) are forwarded unchanged. A CDN routing by those would
        # reach a tenant the policy never admitted (domain fronting).
        names: list[str] = cast(Any, request.headers).get_all("Host")
        if request.authority:
            names.append(request.authority)
        if not all(same_host(name, request.host) for name in names):
            self._deny(flow)
            return
        route = self._routes.match(request.host, path, request.method)
        if route is None and not permitted_request(
            self.config.revision.policy, request.host, request.path, request.method
        ):
            self._deny(flow)
            return
        try:
            if route is not None:
                if route.exchange is not None:
                    lock_stream = await self._acquire_refresh_lock(route.exchange)
                    self._set_route(
                        flow,
                        _TokenExchangeRoute(
                            route=route, exchange=route.exchange, lock_stream=lock_stream
                        ),
                    )
                else:
                    self._set_route(flow, _ProviderApiRoute(route=route))
                self.vault.snapshot()
                for name in _AUTH_SUBSTITUTION_HEADERS:
                    if name in cast(Any, request.headers):
                        cast(Any, request.headers)[name] = self.vault.authentication_header(
                            cast(Any, request.headers)[name], route.provider
                        )
                if "Cookie" in cast(Any, request.headers):
                    # Native cookie authentication is only admitted when the
                    # entire cookie field is represented by a credential handle.
                    cast(Any, request.headers)["Cookie"] = self.vault.substitute(
                        cast(Any, request.headers)["Cookie"], route.provider
                    )
                # Native RPC transports can send prompts and tool responses on
                # a bidirectional stream. Only token exchanges need buffering.
                request.stream = route.exchange is None
            else:
                for name in CREDENTIAL_REQUEST_HEADERS:
                    if name in cast(Any, request.headers):
                        self._deny(flow, "service_credentials_unsupported")
                        return
            cast(Any, request.headers).pop("Proxy-Authorization", None)
        except (OSError, ValueError, TimeoutError):
            self._deny(flow, "credential_or_gateway_unavailable")

    def request(self, flow: http.HTTPFlow) -> None:
        try:
            self._request(flow)
        except Exception as error:
            self._fail_closed(flow, "request", error)

    def _request(self, flow: http.HTTPFlow) -> None:
        if flow.response is not None:
            return
        request = flow.request
        match self._flow_route(flow):
            case _StaticRoute.COMMAND_CHECK:
                try:
                    check = CommandCheck.model_validate_json(request.raw_content or b"")
                    decision = check_command(check, self.config.revision.policy.command_rules)
                    flow.response = http.Response.make(
                        200, decision.model_dump_json(), {"Content-Type": "application/json"}
                    )
                except ValueError:
                    self._deny(flow, "invalid_command_check")
            case _TokenExchangeRoute(route=route):
                try:
                    if "application/x-www-form-urlencoded" in cast(Any, request.headers).get(
                        "Content-Type", ""
                    ):
                        document = {
                            key: values[0] for key, values in parse_qs(request.get_text()).items()
                        }
                        request.text = urlencode(
                            self.vault.refresh_request(document, route.provider)
                        )
                    else:
                        document = json.loads(request.get_text() or "")
                        request.text = json.dumps(
                            self.vault.refresh_request(document, route.provider)
                        )
                except (ValueError, UnicodeError):
                    self._deny(flow, "credential_proxy_unsupported")
            case _:
                return

    def server_connect(self, data: server_hooks.ServerConnectionHookData) -> None:
        try:
            self._server_connect(data)
        except Exception as error:
            data.server.error = CONNECTION_DENIED
            logger.warning("gateway_error hook=server_connect error=%s", type(error).__name__)

    def _server_connect(self, data: server_hooks.ServerConnectionHookData) -> None:
        address = data.server.address
        if address in (
            (self.config.split_address, 8010),
            ("127.0.0.1", MCP_RELAY_PORT),
        ) or (
            self.config.kind is HarnessKind.HARNESS
            and address == ("127.0.0.1", PROVIDER_RELAY_PORT)
        ):
            return
        if address is None or address[0].lower().rstrip(".") not in self.admitted_hosts:
            reason = "egress_denied"
        elif address[1] != 443:
            reason = "port_denied"
        elif data.server.transport_protocol != "tcp":
            # Only TCP connections resolve through GatewayEventLoop.
            reason = "egress_denied"
        elif not isinstance(asyncio.get_running_loop(), GatewayEventLoop):
            # Nothing would check the addresses this name resolves to.
            reason = "resolver_unavailable"
        else:
            # Keep the host name as the address. mitmproxy reuses an upstream
            # connection only while its address equals the next request's host
            # and port; a pinned IP here made every request open another
            # connection until mitmproxy's five-per-address limit stalled the
            # keep-alive tunnel. GatewayEventLoop resolves the name to public
            # addresses only.
            data.server.sni = address[0]
            return
        data.server.error = CONNECTION_DENIED
        self._log_denial(reason, address[0] if address else "")

    def server_connect_error(self, data: server_hooks.ServerConnectionHookData) -> None:
        # GatewayEventLoop refused the name's DNS answers; mitmproxy passes on
        # only the error text.
        address = data.server.address
        if address and (data.server.error or "").endswith(PRIVATE_ADDRESS_DENIED):
            self._log_denial("private_address", address[0])

    def responseheaders(self, flow: http.HTTPFlow) -> None:
        if flow.response is None:
            return
        flow_route = self._flow_route(flow)
        if flow_route is _StaticRoute.CONTROL:
            flow.response.stream = True
            return
        for name in ("Set-Cookie", "Authorization", "X-Api-Key"):
            cast(Any, flow.response.headers).pop(name, None)
        # Inference and package downloads stream; token exchanges are buffered
        # so no credential-bearing response byte reaches the sandbox unchecked.
        if flow.response.status_code < 400 and not isinstance(flow_route, _TokenExchangeRoute):
            flow.response.stream = True

    def response(self, flow: http.HTTPFlow) -> None:
        try:
            self._response(flow)
        except Exception as error:
            # A token exchange's buffered response carries the real tokens.
            self._fail_closed(flow, "response", error)

    def _response(self, flow: http.HTTPFlow) -> None:
        if flow.response is None:
            return
        flow_route = self._flow_route(flow)
        if flow_route is _StaticRoute.CONTROL:
            return
        try:
            match flow_route:
                case _ProviderApiRoute():
                    if flow.response.status_code >= 400:
                        flow.response.content = json.dumps(
                            {
                                "error": "provider_request_failed",
                                "status": flow.response.status_code,
                            }
                        ).encode()
                        cast(Any, flow.response.headers)["Content-Type"] = "application/json"
                case _TokenExchangeRoute(route=route, exchange=exchange):
                    if flow.response.status_code >= 400:
                        error_code = (
                            _upstream_oauth_error(flow.response)
                            if exchange is TokenExchange.REFRESH
                            else None
                        ) or "provider_request_failed"
                        logger.warning(
                            "credential_exchange_failed provider=%s status=%d error=%s",
                            route.provider,
                            flow.response.status_code,
                            error_code,
                        )
                        flow.response.content = json.dumps(
                            {"error": error_code, "status": flow.response.status_code}
                        ).encode()
                        cast(Any, flow.response.headers)["Content-Type"] = "application/json"
                    else:
                        document = json.loads(flow.response.get_text() or "")
                        flow.response.text = json.dumps(
                            self.vault.refreshed(document, route.provider, exchange=exchange)
                        )
                case _:
                    pass
        except (OSError, ValueError) as exc:
            if isinstance(flow_route, _TokenExchangeRoute):
                # Only UnsupportedCredential messages are safe to record; other
                # errors (e.g. validation) can quote response values.
                logger.warning(
                    "credential_exchange_rejected provider=%s detail=%s",
                    flow_route.route.provider,
                    exc if isinstance(exc, UnsupportedCredential) else type(exc).__name__,
                )
            self._deny(flow, "credential_proxy_unsupported")
        finally:
            self._unlock(flow)

    def error(self, flow: http.HTTPFlow) -> None:
        self._unlock(flow)


async def bridge_to_unix_socket(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    socket_path: str,
    *,
    peer: str | None = None,
) -> None:
    """Pipe one accepted connection to a host relay's Unix socket.

    With ``peer``, a connection from any other address is closed unanswered.
    """
    if peer is not None:
        address = writer.get_extra_info("peername")
        if not address or address[0] != peer:
            writer.close()
            return
    try:
        upstream = await asyncio.open_unix_connection(socket_path)
    except OSError:
        writer.close()
        return
    await splice((reader, writer), upstream)


_SIOCGIFADDR = 0x8915
_SIOCGIFNETMASK = 0x891B
SCOPE_ADDRESS_ATTEMPTS = 50
SCOPE_ADDRESS_DELAY = 0.1


def interface_networks() -> list[ipaddress.IPv4Interface]:
    """Blocking; each network interface's IPv4 address and prefix (Linux ioctls)."""
    import fcntl

    found: list[ipaddress.IPv4Interface] = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        for _index, name in socket.if_nameindex():
            request = struct.pack("256s", name.encode()[:15])
            try:
                address = fcntl.ioctl(probe.fileno(), _SIOCGIFADDR, request)[20:24]
                netmask = fcntl.ioctl(probe.fileno(), _SIOCGIFNETMASK, request)[20:24]
            except OSError:
                # An interface without an IPv4 address.
                continue
            found.append(
                ipaddress.IPv4Interface(f"{socket.inet_ntoa(address)}/{socket.inet_ntoa(netmask)}")
            )
    return found


async def scope_address(split_address: str) -> str:
    """The gateway's own address on the scope network, where only the split is.

    The split's address is in the configuration and lies on the scope network
    by construction (the proxy reads it from that network's settings), so the
    gateway's interface whose subnet holds it is the scope network's. That
    needs neither DNS (a gateway created on the default bridge has no embedded
    resolver for its own alias) nor a configuration field older gateway images
    would refuse. Docker connects the scope network before it starts the
    gateway; the retries only cover an interface that is still coming up.
    """
    split = ipaddress.ip_address(split_address)
    if split.version != 4:
        # Scope networks are IPv4; interface_networks reads IPv4 only.
        raise RuntimeError(f"The split address {split_address} is not IPv4.")
    for _attempt in range(SCOPE_ADDRESS_ATTEMPTS):
        for interface in interface_networks():
            if split in interface.network and interface.ip != split:
                return str(interface.ip)
        await asyncio.sleep(SCOPE_ADDRESS_DELAY)
    raise RuntimeError(f"No interface of this gateway is on the network of {split_address}.")


async def serve_local_services(
    config: GatewayConfig, stack: contextlib.AsyncExitStack, *, state: str = "/state"
) -> list[asyncio.Server]:
    """Listen for the policy's local services on the scope-network address only.

    Not 0.0.0.0: the gateway is also on its egress network, where nothing may
    reach the services. Connections from anyone but the split are closed, so a
    neighbour routing to this address through the egress network gets nothing
    either. The servers close with ``stack``, without waiting for open
    connections: a database connection spliced through one never ends on its own.
    """
    services = config.revision.policy.local_services
    if not services:
        return []
    address = await scope_address(config.split_address)
    servers: list[asyncio.Server] = []
    for service in services:
        path = service_socket(state, service.name)

        async def bridge(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter, path: str = path
        ) -> None:
            await bridge_to_unix_socket(reader, writer, path, peer=config.split_address)

        server = await asyncio.start_server(bridge, address, service.port)
        stack.callback(server.close)
        servers.append(server)
    return servers


def _ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


class GatewayEventLoop(asyncio.SelectorEventLoop):
    """Event loop whose outbound name resolution only yields public addresses.

    mitmproxy opens every TCP upstream connection through this loop's
    ``getaddrinfo`` and tries only the addresses it returns, so the addresses
    checked here are the ones connected to; ``server_connect`` refuses other
    transports. IP literals are not resolved, and ``server_connect`` admits
    none besides the split and MCP relay addresses. Passive lookups only bind
    the gateway's own listening sockets and are left alone.

    A small share of new TCP connections out of Docker Desktop get no SYN-ACK
    and hang 20 to 70 s on SYN retries, while a fresh socket to the same
    address connects at once. Clients that open a tunnel per request (Cursor)
    met that on nearly every cold start, so an upstream connect starts another
    attempt on a fresh socket, cycling the addresses, whenever the last one
    has no answer after ``CONNECT_RETRY_DELAY`` or fails; the first to connect
    wins.
    """

    async def getaddrinfo(
        self,
        host: bytes | str | None,
        port: bytes | str | int | None,
        *,
        family: int = 0,
        type: int = 0,
        proto: int = 0,
        flags: int = 0,
    ) -> list[
        tuple[
            socket.AddressFamily,
            socket.SocketKind,
            int,
            str,
            tuple[str, int] | tuple[str, int, int, int] | tuple[int, bytes],
        ]
    ]:
        addresses = await super().getaddrinfo(
            host, port, family=family, type=type, proto=proto, flags=flags
        )
        if flags & socket.AI_PASSIVE:
            return addresses
        try:
            public = bool(addresses) and all(public_address(str(item[4][0])) for item in addresses)
        except ValueError:
            public = False
        if not public:
            raise socket.gaierror(socket.EAI_NONAME, PRIVATE_ADDRESS_DENIED)
        return addresses

    async def create_connection(  # pyrefly: ignore[bad-override]
        self,
        protocol_factory: Callable[[], asyncio.BaseProtocol],
        host: str | None = None,
        port: int | None = None,
        *,
        local_addr: tuple[str, int] | None = None,
        **kwargs: Any,
    ) -> tuple[asyncio.Transport, asyncio.BaseProtocol]:
        # mitmproxy passes only a host, a port and an empty local address. IP
        # literals (the split, the MCP relay) are connected as given, unresolved.
        if host is None or local_addr is not None or kwargs or _ip_literal(host):
            return await cast(Any, super()).create_connection(
                protocol_factory, host, port, local_addr=local_addr, **kwargs
            )
        addresses = await self.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        connected = await self._connect_first(addresses)
        return await super().create_connection(protocol_factory, sock=connected)

    async def _connect_first(
        self,
        addresses: list[tuple[socket.AddressFamily, socket.SocketKind, int, str, Any]],
    ) -> socket.socket:
        # Not asyncio.staggered: mitmproxy runs eager tasks, and before
        # Python 3.12.7 (gh-124309) a staggered race never starts under them.
        running: set[asyncio.Task[socket.socket]] = set()
        errors: list[BaseException] = []

        async def first_connected(timeout: float | None) -> socket.socket | None:
            done, _pending = await asyncio.wait(
                running, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
            )
            running.difference_update(done)
            winner = None
            for task in done:
                if task.exception() is not None:
                    errors.append(cast(BaseException, task.exception()))
                elif winner is None:
                    winner = task.result()
                else:
                    task.result().close()
            return winner

        try:
            # Every address gets an attempt, as the stdlib connect gives it.
            attempts = max(CONNECT_ATTEMPTS, len(addresses))
            for address in islice(cycle(addresses), attempts):
                running.add(self.create_task(self._connect_socket(address)))
                # A failure starts the next attempt at once, silence after the delay.
                if winner := await first_connected(CONNECT_RETRY_DELAY):
                    return winner
            while running:
                if winner := await first_connected(None):
                    return winner
        finally:
            for task in running:
                task.cancel()
            await asyncio.gather(*running, return_exceptions=True)
            for task in running:
                # An attempt can connect after the winner was chosen.
                if not task.cancelled() and task.exception() is None:
                    task.result().close()
        if len({type(error) for error in errors}) == 1:
            raise errors[0]
        raise OSError(f"Multiple exceptions: {', '.join(map(str, errors))}")

    async def _connect_socket(
        self,
        address: tuple[socket.AddressFamily, socket.SocketKind, int, str, Any],
    ) -> socket.socket:
        family, kind, proto, _name, sockaddr = address
        connection = socket.socket(family, kind, proto)
        try:
            connection.setblocking(False)
            await self.sock_connect(connection, sockaddr)
        except BaseException:
            # Losing attempts are cancelled; their sockets must not leak.
            connection.close()
            raise
        return connection


def gateway_master(config: GatewayConfig, opts: options.Options) -> DumpMaster:
    """The policy proxy, honoring ``opts`` except for the options set here.

    Callers choose where it listens, its CA directory and the CAs it trusts
    upstream; TLS verification and the connection options below always apply.
    It must run on a ``GatewayEventLoop``, or it refuses every upstream host.
    """
    # Imported here: it loads every mitmproxy addon, which only the running
    # gateway needs, not the modules that import this one for its policy.
    from mitmproxy.tools.dump import DumpMaster

    master = DumpMaster(opts, with_termlog=False, with_dumper=False)
    cast(Any, master.options).update(
        ssl_insecure=False,
        connection_strategy="lazy",
        upstream_cert=False,
        block_global=False,
        block_private=False,
        rawtcp=False,
        anticomp=True,
    )
    cast(Any, master.addons).add(PolicyGateway(config))
    return master


async def _serve(config: GatewayConfig) -> None:
    async with contextlib.AsyncExitStack() as stack:
        # Loopback only: the agent reaches this solely through the MCP route above.
        bridge = await asyncio.start_server(
            lambda reader, writer: bridge_to_unix_socket(reader, writer, MCP_RELAY_SOCKET),
            "127.0.0.1",
            MCP_RELAY_PORT,
        )
        # Not the server's context: its exit waits for every open connection.
        stack.callback(bridge.close)
        provider_bridge = await asyncio.start_server(
            lambda reader, writer: bridge_to_unix_socket(reader, writer, PROVIDER_RELAY_SOCKET),
            "127.0.0.1",
            PROVIDER_RELAY_PORT,
        )
        stack.callback(provider_bridge.close)
        try:
            await serve_local_services(config, stack)
        except (OSError, RuntimeError) as error:
            # Provider egress and the split's control route stay up without them.
            logger.warning("local_services_unavailable error=%s", error)
        opts = options.Options(listen_host="0.0.0.0", listen_port=GATEWAY_PORT, confdir="/state/ca")
        master = gateway_master(config, opts)
        await master.run()


def serve(config_path: Path) -> None:
    config = GatewayConfig.model_validate_json(config_path.read_text())
    with asyncio.Runner(loop_factory=GatewayEventLoop) as runner:
        runner.run(_serve(config))


if __name__ == "__main__":
    serve(Path(sys.argv[1]))
