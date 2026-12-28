"""Host credentials represented by scoped, externally useless handles in sandboxes."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple, cast

from pydantic import BaseModel, Field
from tth_types.enums import HarnessKind

from talktoharnesses.gateway.routes import (
    KIND_PROVIDERS,
    META_API_HOST,
    META_GATEWAY_BASE,
    TokenExchange,
)


class CursorLoginTokens(BaseModel):
    """Only these fields from Cursor's login response reach the native client."""

    accessToken: str = Field(min_length=1, repr=False)
    refreshToken: str = Field(min_length=1, repr=False)


_SECRET_KEYS = frozenset(
    {
        "token",
        "access",
        "refresh",
        "accesstoken",
        "refreshtoken",
        "idtoken",
        "apikey",
        "key",
        "openaiapikey",
        "anthropicapikey",
        "clientsecret",
        "secret",
        "cookie",
        "authorization",
    }
)
_METADATA_KEYS = frozenset(
    {
        "type",
        "authtype",
        "authmode",
        "tokentype",
        "scope",
        "scopes",
        "email",
        "name",
        "accountid",
        "userid",
        "organizationid",
        "orgid",
        "id",
        "provider",
        "providerid",
        "expiresat",
        "expires",
        "expiry",
        "expiration",
        "expiresin",
        "lastrefresh",
        "updatedat",
        "createdat",
        "endpoint",
        "baseurl",
        "apiurl",
        "url",
        "clientid",
        "audience",
        "region",
        "subscriptiontype",
        # Claude Code 2.1.310 records how the subscription was found ("sign_in").
        "subscriptiontypesource",
        # Claude Code 2.1.334 records the account's and organization's ids.
        "accountuuid",
        "organizationuuid",
        # Anthropic's OAuth refresh response metadata (platform.claude.com).
        "emailaddress",
        "tokenuuid",
        "uuid",
        # Claude Code records why an OAuth session ended (e.g. "time_limit").
        "loginended",
        "subscription",
        "ratelimittier",
        "billingtype",
        "plan",
        "version",
        "apibaseurl",
        "mechanism",
        "obtainedvia",
        "useremail",
        "userfullname",
        "createtime",
        "firstname",
        "profileimageassetid",
        "principaltype",
        "principalid",
        "teamid",
        # Prime Agent's login names the Prime team its key acts for (primeTeam).
        "role",
        "slug",
        # Grok's login records its coding-data sharing setting (seen 2026-10-31).
        "codingdatateam",
        "teamname",
        "teamrole",
        "oidcissuer",
        "oidcclientid",
        "frontendurl",
        "inferenceurl",
        "sshkeypath",
        "currentenvironment",
        # agy's Google login: how it signed in ("consumer") and as whom.
        "authmethod",
        "idtokenemail",
    }
)

_ACCESS_SECRET_KEYS = frozenset(
    {
        "token",
        "access",
        "accesstoken",
        "key",
        "apikey",
        "openaiapikey",
        "anthropicapikey",
    }
)
_REFRESH_SECRET_KEYS = frozenset({"refresh", "refreshtoken"})
_ACCESS_EXPIRY_KEYS = frozenset({"expiresat", "expires", "expiry", "expiration"})
_REFRESH_EXPIRY_KEYS = frozenset({"refreshtokenexpiresat", "refreshexpiresat", "refreshexpiry"})
# Native CLIs (e.g. Claude Code) refresh ~5 minutes before access-token expiry.
# Once the refresh token is already expired and the access token enters that
# refresh window, the next turn will fail to refresh.
_REFRESH_SKEW_SECONDS = 300.0

# An OAuth client secret a native client sends with its refresh: agy's own
# installed-app secret, public by design (Go's oauth2 sends it in the body).
# For Google alone it passes through when it is no handle; any other provider's
# refresh still carries only handles.
_CLIENT_SECRET = "clientsecret"
# Google's refresh response carries an id token that agy's login does not keep
# (it stores the access and refresh tokens only). For Google alone it is left
# out instead of failing the refresh; elsewhere an unmapped token is rejected.
_ID_TOKEN = "idtoken"
# The entry of ``~/.claude/.credentials.json`` that holds Claude Code's own
# Anthropic login.
_CLAUDE_LOGIN_ENTRY = "claudeAiOauth"
# How often a refresh takes the host's concurrent rewrite of the login file
# into account before it writes regardless: the rotated tokens must be kept.
_PERSIST_ATTEMPTS = 3


class FileStamp(NamedTuple):
    """What tells one write of a file from the next: inode, mtime and size."""

    inode: int
    mtime_ns: int
    size: int


@dataclass(frozen=True, slots=True)
class CredentialHandle:
    """One virtual handle issued to a sandbox, paired with its real secret and path."""

    secret: str
    provider: str
    path: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ProviderRefreshSpec:
    """Per-provider OAuth refresh exemptions.

    All exemptions default to closed; each enabled flag is restricted to a
    provider whose native client protocol requires it (see ``PROVIDER_REFRESH_SPECS``).
    """

    allow_public_client_secret: bool = False
    drop_unkept_id_token: bool = False
    rfc3339_expiry_field: str | None = None


_DEFAULT_REFRESH_SPEC = ProviderRefreshSpec()
PROVIDER_REFRESH_SPECS: Mapping[str, ProviderRefreshSpec] = {
    # Google (agy) alone:
    # - sends an installed-app client_secret that is public by design (Go's oauth2);
    # - returns an id_token that agy's login does not store alongside access/refresh;
    # - stores an RFC 3339 ``expiry`` alongside its tokens that refresh moves forward.
    # Every other provider rejects non-handle secrets, rejects unmapped tokens, and
    # leaves string ``expiry`` fields untouched.
    "google": ProviderRefreshSpec(
        allow_public_client_secret=True,
        drop_unkept_id_token=True,
        rfc3339_expiry_field="expiry",
    ),
}


@dataclass(frozen=True, slots=True)
class SharedLoginFileSpec:
    """How a kind filters its own login out of a login file shared with other providers.

    Kinds whose login file also holds entries that are not the kind's own login
    keep their own entries alone (see ``CredentialVault._own_entries``).
    """

    label: str
    own_entry_key: str | None = None
    fallback_to_api_key_if_missing_entry: bool = False


@dataclass(frozen=True, slots=True)
class KindCredentialSpec:
    """Per-HarnessKind credential vault behavior consolidated in one exhaustive table."""

    fallback_provider: str | None = None
    shared_file: SharedLoginFileSpec | None = None
    muse_api_origin_rewrite: bool = False


KIND_CREDENTIAL_SPECS: Mapping[HarnessKind, KindCredentialSpec] = {
    HarnessKind.GROK: KindCredentialSpec(),
    HarnessKind.CURSOR: KindCredentialSpec(),
    HarnessKind.CODEX: KindCredentialSpec(),
    HarnessKind.CLAUDE: KindCredentialSpec(
        shared_file=SharedLoginFileSpec(
            label="Claude Code",
            own_entry_key=_CLAUDE_LOGIN_ENTRY,
            fallback_to_api_key_if_missing_entry=True,
        ),
    ),
    HarnessKind.OPENCODE: KindCredentialSpec(),
    HarnessKind.PRIME_AGENT: KindCredentialSpec(
        fallback_provider="prime",
        shared_file=SharedLoginFileSpec(label="Prime Agent"),
    ),
    HarnessKind.MUSE: KindCredentialSpec(muse_api_origin_rewrite=True),
    HarnessKind.ANTIGRAVITY: KindCredentialSpec(),
    HarnessKind.HARNESS: KindCredentialSpec(),
}
assert set(KIND_CREDENTIAL_SPECS) == set(HarnessKind), (
    f"KIND_CREDENTIAL_SPECS missing kinds: {set(HarnessKind) - set(KIND_CREDENTIAL_SPECS)}"
)


def key_name(value: str) -> str:
    return value.lower().replace("_", "").replace("-", "")


class UnsupportedCredential(ValueError):
    """The native credential format has not been admitted by the gateway."""


class MissingLogin(UnsupportedCredential):
    """The login file holds no login of the kind: its user has to sign in."""


class ExpiredLogin(MissingLogin):
    """The login file records an expired or ended login: its user has to sign in again."""


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _parse_timestamp(value: object) -> float | None:
    if _is_number(value):
        numeric = float(cast(int | float, value))
        if numeric <= 0:
            return 0.0
        return numeric / 1000.0 if numeric > 1e12 else numeric
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return None
        return parsed.timestamp()
    return None


def _jwt_exp(value: str) -> float | None:
    parts = value.split(".")
    if len(parts) != 3:
        return None
    try:
        claims = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
    except (ValueError, UnicodeError):
        return None
    return _parse_timestamp(claims.get("exp")) if isinstance(claims, dict) else None


def _credential_entries(value: Any) -> list[Mapping[str, Any]]:
    """Collect leaf credential dicts (those carrying token or login-ended fields)."""
    if not isinstance(value, dict):
        return []
    mapping = cast(dict[str, Any], value)
    marker_keys = _ACCESS_SECRET_KEYS | _REFRESH_SECRET_KEYS | {"loginended"}
    if any(key_name(str(key)) in marker_keys for key in mapping):
        return [mapping]
    entries: list[Mapping[str, Any]] = []
    for child in mapping.values():
        if isinstance(child, dict):
            entries.extend(_credential_entries(child))
    return entries


def _has_login_ended(value: Any) -> bool:
    return any(
        isinstance(entry_value, str) and bool(entry_value)
        for entry in _credential_entries(value)
        for entry_key, entry_value in entry.items()
        if key_name(str(entry_key)) == "loginended"
    )


def _entry_is_expired(entry: Mapping[str, Any], now: float) -> bool:
    has_access = any(
        isinstance(value, str) and bool(value)
        for key, value in entry.items()
        if key_name(str(key)) in _ACCESS_SECRET_KEYS
    )
    has_refresh = any(
        isinstance(value, str) and bool(value)
        for key, value in entry.items()
        if key_name(str(key)) in _REFRESH_SECRET_KEYS
    )
    login_ended = any(
        isinstance(value, str) and bool(value)
        for key, value in entry.items()
        if key_name(str(key)) == "loginended"
    )
    if login_ended and not has_access and not has_refresh:
        return True
    access_exp = next(
        (
            ts
            for key, value in entry.items()
            if key_name(str(key)) in _ACCESS_EXPIRY_KEYS
            and (ts := _parse_timestamp(value)) is not None
        ),
        None,
    )
    if access_exp is None:
        access_exp = next(
            (
                ts
                for key, value in entry.items()
                if key_name(str(key)) in _ACCESS_SECRET_KEYS
                and isinstance(value, str)
                and (ts := _jwt_exp(value)) is not None
            ),
            None,
        )
    refresh_exp = next(
        (
            ts
            for key, value in entry.items()
            if key_name(str(key)) in _REFRESH_EXPIRY_KEYS
            and (ts := _parse_timestamp(value)) is not None
        ),
        None,
    )
    if not has_access and has_refresh and refresh_exp is not None and refresh_exp <= now:
        return True
    if (
        has_refresh
        and refresh_exp is not None
        and refresh_exp <= now
        and access_exp is not None
        and access_exp <= now + _REFRESH_SKEW_SECONDS
    ):
        return True
    return not has_refresh and access_exp is not None and access_exp <= now


def _document_is_expired(native: Any, now: float) -> bool:
    entries = _credential_entries(native)
    return bool(entries) and all(_entry_is_expired(entry, now) for entry in entries)


class CredentialVault:
    def __init__(
        self,
        *,
        kind: HarnessKind,
        seed: str,
        auth_file: Path | None = None,
        api_keys: dict[str, str] | None = None,
        cursor_login_file: Path | None = None,
    ) -> None:
        self.kind = kind
        self._spec = KIND_CREDENTIAL_SPECS[kind]
        self.seed = seed.encode()
        self.auth_file = auth_file
        self.api_keys = api_keys or {}
        self.cursor_login_file = cursor_login_file if kind is HarnessKind.CURSOR else None
        self._handles: dict[str, CredentialHandle] = {}

    def _provider(self, path: tuple[str, ...]) -> str:
        providers = KIND_PROVIDERS[self.kind]
        if len(providers) == 1:
            return next(iter(providers))
        provider = self._known_provider(path)
        if provider is not None:
            return provider
        if self._spec.fallback_provider is not None:
            return self._spec.fallback_provider
        raise UnsupportedCredential(f"The {self.kind.value} credential provider is not supported.")

    def _signature(self, path: tuple[str, ...], jwt_prefix: str = "") -> str:
        payload = json.dumps([path, jwt_prefix]).encode()
        return "tth_" + hmac.new(self.seed, payload, hashlib.sha256).hexdigest()

    def _handle(self, value: str, path: tuple[str, ...]) -> str:
        identifier = self._signature(path)
        provider = self._provider(path)
        # Native clients can inspect JWT account/expiry claims without receiving
        # a provider-valid signature. Authorization is substituted at the gateway.
        parts = value.split(".")
        if len(parts) == 3:
            try:
                json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
                prefix = f"{parts[0]}.{parts[1]}"
                identifier = prefix + "." + self._signature(path, prefix)
            except (ValueError, UnicodeError):
                pass
        self._handles[identifier] = CredentialHandle(secret=value, provider=provider, path=path)
        return identifier

    def _virtualize(self, value: Any, path: tuple[str, ...] = ()) -> Any:
        if isinstance(value, dict):
            return {
                str(key): self._virtualize(child, (*path, str(key)))
                for key, child in cast(dict[str, Any], value).items()
            }
        if isinstance(value, list):
            return [
                self._virtualize(child, (*path, str(index)))
                for index, child in enumerate(cast(list[Any], value))
            ]
        if isinstance(value, str) and value:
            key = key_name(next((part for part in reversed(path) if not part.isdigit()), ""))
            if key in _SECRET_KEYS:
                return self._handle(value, path)
            if self._spec.muse_api_origin_rewrite and key == "apibaseurl":
                if value.rstrip("/") != f"https://{META_API_HOST}/v1":
                    raise UnsupportedCredential("The Muse API origin is not supported.")
                # Muse's inference transport uses bundled roots. Its native
                # base URL supports a fixed reverse proxy on the private network.
                return META_GATEWAY_BASE
            if key not in _METADATA_KEYS:
                raise UnsupportedCredential(
                    "The native credential file contains an unsupported field."
                )
        return value

    def _own_entry(self, name: str, shared: SharedLoginFileSpec) -> bool:
        if shared.own_entry_key is not None:
            return name == shared.own_entry_key
        return self._known_provider((name,)) is not None

    def _own_entries(self, document: Any) -> Any:
        """Keep the kind's own login from a login file it shares.

        ``~/.prime/agent/auth.json`` holds one entry per provider, and other
        providers' keys (Cursor's, for example) never enter the sandbox.
        ``~/.claude/.credentials.json`` also holds ``mcpOAuth``: the host's
        logins to its MCP servers and their OAuth discovery state (Claude Code
        2.1.322 writes it for every plugin server, signed in or not). Those are
        other providers' credentials, which the gateway cannot proxy, so they
        never enter the sandbox, and their tokens never become Anthropic handles
        a refresh could write an Anthropic token over.

        A file without the kind's login is a missing login, not an unsupported
        one. Claude Code alone runs on its API key then, with no login file in
        the sandbox: a host that signed out keeps the file for its MCP servers.
        """
        shared = self._spec.shared_file
        if shared is None:
            return document
        if not isinstance(document, dict):
            raise UnsupportedCredential(f"The {shared.label} credential file is not supported.")
        entries = {
            str(name): entry
            for name, entry in cast(dict[str, Any], document).items()
            if self._own_entry(str(name), shared)
        }
        if entries:
            return entries
        if shared.fallback_to_api_key_if_missing_entry and self.api_keys:
            return None
        raise MissingLogin(f"The {shared.label} credential file holds no {shared.label} login.")

    def _known_provider(self, path: tuple[str, ...]) -> str | None:
        for part in path:
            part = part.lower().removesuffix("_api_key")
            normalized = {
                "codex": "openai",
                "claude": "anthropic",
                "grok": "xai",
                "prime-inference": "prime",
            }.get(part, part)
            if normalized in KIND_PROVIDERS[self.kind]:
                return normalized
        return None

    def snapshot(self) -> tuple[dict[str, str], Any | None]:
        """Read the host credentials again and hand out their handles.

        The handles of the last good read stay in force when this one fails (a
        torn read, a field not admitted yet): a token refresh in flight still
        finds where to persist its rotated tokens. The caller is refused all
        the same, by the raise.
        """
        previous = self._handles
        self._handles = {}
        try:
            return self._snapshot()
        except BaseException:
            self._handles = previous
            raise

    def _snapshot(self) -> tuple[dict[str, str], Any | None]:
        env = {name: self._handle(value, (name,)) for name, value in self.api_keys.items()}
        document = None
        if self.auth_file is not None:
            native = self._own_entries(json.loads(self.auth_file.read_text()))
            if native is not None:
                handles_before = len(self._handles)
                document = self._virtualize(native)
                if len(self._handles) == handles_before:
                    shared = self._spec.shared_file
                    if (
                        shared is not None
                        and shared.fallback_to_api_key_if_missing_entry
                        and self.api_keys
                    ):
                        document = None
                    elif _has_login_ended(native):
                        raise ExpiredLogin(f"The {self.kind.value} login has expired.")
                    elif shared is not None:
                        raise MissingLogin(
                            f"The {shared.label} credential file holds no {shared.label} login."
                        )
        if self.cursor_login_file is not None and self.cursor_login_file.exists():
            login = CursorLoginTokens.model_validate_json(self.cursor_login_file.read_text())
            self._virtualize(login.model_dump(), ("cursor_login",))
        if self._spec.muse_api_origin_rewrite:
            if document is None and "META_API_KEY" in env:
                document = {
                    "schema_version": 1,
                    "providers": {
                        "meta": {
                            "mechanism": "api_key",
                            "api_key": env["META_API_KEY"],
                            "api_base_url": META_GATEWAY_BASE,
                        }
                    },
                }
            if document is not None:
                if not isinstance(document, dict):
                    raise UnsupportedCredential("The Muse credential file is not supported.")
                document = cast(dict[str, Any], document)
                providers = document.get("providers")
                meta = (
                    cast(dict[str, Any], providers).get("meta")
                    if isinstance(providers, dict)
                    else None
                )
                if not isinstance(meta, dict):
                    raise UnsupportedCredential("The Muse credential file is not supported.")
                cast(dict[str, Any], meta)["api_base_url"] = META_GATEWAY_BASE
        if not self._handles:
            raise UnsupportedCredential("No supported host credential was configured.")
        return env, document

    def is_expired(self, *, now: float | None = None) -> bool:
        """Whether the configured login file is locally known to be expired.

        Checks only local expiry timestamps and ended-login markers, never the
        provider. Returns False when no auth file is configured or when the
        login file holds no login entry of this kind.
        """
        if self.auth_file is None:
            return False
        native = self._own_entries(json.loads(self.auth_file.read_text()))
        if native is None:
            return False
        return _document_is_expired(native, time.time() if now is None else now)

    def substitute(self, value: str, provider: str) -> str:
        """Only call for an admitted authentication field, never a prompt body."""
        record = self._handles.get(value)
        if record is None and value.count(".") == 2:
            # A different scope may have rotated the host JWT. Authenticate
            # the previously issued claims, then use the current host token.
            prefix, signature = value.rsplit(".", 1)
            record = next(
                (
                    candidate
                    for candidate in self._handles.values()
                    if candidate.provider == provider
                    and hmac.compare_digest(signature, self._signature(candidate.path, prefix))
                ),
                None,
            )
        if record is None or record.provider != provider:
            raise UnsupportedCredential("The credential handle does not belong to this provider.")
        return record.secret

    def authentication_header(self, value: str, provider: str) -> str:
        if value.lower().startswith("bearer "):
            return "Bearer " + self.substitute(value[7:], provider)
        if value.lower().startswith("basic "):
            decoded = base64.b64decode(value[6:], validate=True).decode()
            username, separator, password = decoded.partition(":")
            if not separator:
                raise UnsupportedCredential("Invalid Basic authentication.")
            raw = username + ":" + self.substitute(password, provider)
            return "Basic " + base64.b64encode(raw.encode()).decode()
        return self.substitute(value, provider)

    def refresh_request(self, document: Any, provider: str) -> Any:
        if not isinstance(document, dict):
            raise UnsupportedCredential("Unsupported token exchange format.")
        result = dict(cast(dict[str, Any], document))
        refresh_spec = PROVIDER_REFRESH_SPECS.get(provider, _DEFAULT_REFRESH_SPEC)
        for key, value in result.items():
            if key_name(key) in _SECRET_KEYS and isinstance(value, str):
                if (
                    refresh_spec.allow_public_client_secret
                    and key_name(key) == _CLIENT_SECRET
                    and value not in self._handles
                ):
                    continue
                result[key] = self.substitute(value, provider)
        return result

    def exchange_file(self, exchange: TokenExchange) -> Path:
        path = self.cursor_login_file if exchange is TokenExchange.CURSOR_LOGIN else self.auth_file
        if path is None:
            raise UnsupportedCredential("Host credential storage is required for this exchange.")
        return path

    def refreshed(
        self, document: Any, provider: str, *, exchange: TokenExchange = TokenExchange.REFRESH
    ) -> Any:
        """Persist token rotation and return only handles to the native client.

        The caller holds the credential file's cross-process refresh lock across
        both the upstream request and this update. The upstream has already
        consumed the old refresh token, so recognized tokens are persisted before
        any unsupported field rejects the response; otherwise the host keeps only
        a spent refresh token and every later refresh fails.
        """
        if exchange is TokenExchange.CURSOR_LOGIN:
            login = CursorLoginTokens.model_validate(document)
            path = self.exchange_file(exchange)
            atomic_json(path, login.model_dump())
            return self._virtualize(login.model_dump(), ("cursor_login",))
        if not isinstance(document, dict) or self.auth_file is None:
            raise UnsupportedCredential("Unsupported token refresh response.")
        refresh_spec = PROVIDER_REFRESH_SPECS.get(provider, _DEFAULT_REFRESH_SPEC)
        text, stamp = _read_stamped(self.auth_file)
        native = json.loads(text)
        paths = {
            key_name(handle.path[-1]): handle.path
            for handle in self._handles.values()
            if handle.provider == provider and len(handle.path) > 0
        }
        rejected: set[str] = set()
        if refresh_spec.drop_unkept_id_token and _ID_TOKEN not in paths:
            document = {
                name: child
                for name, child in cast(dict[str, Any], document).items()
                if key_name(name) != _ID_TOKEN
            }

        def replace(value: Any, key: str = "") -> Any:
            if isinstance(value, dict):
                return {
                    name: replace(child, name)
                    for name, child in cast(dict[str, Any], value).items()
                }
            if isinstance(value, list):
                return [replace(child, key) for child in cast(list[Any], value)]
            normalized = key_name(key)
            if not isinstance(value, str) or not value:
                return value
            if normalized not in _SECRET_KEYS:
                if normalized not in _METADATA_KEYS:
                    rejected.add(key)
                    return None
                return value
            aliases = {"accesstoken": ("access", "key"), "refreshtoken": ("refresh",)}
            path = paths.get(normalized) or next(
                (paths[alias] for alias in aliases.get(normalized, ()) if alias in paths), None
            )
            if path is None:
                # An unmapped token has no native field to persist it in.
                rejected.add(key)
                return None
            parent = native
            for part in path[:-1]:
                parent = parent[part]
            parent[path[-1]] = value
            return self._handle(value, path)

        output = replace(document)
        doc_mapping = cast(dict[str, Any], document)
        lifetime = doc_mapping.get("expires_in")
        refresh_lifetime = doc_mapping.get("refresh_token_expires_in")
        refresh_expires_at = doc_mapping.get("refresh_token_expires_at")
        has_access_lifetime = _is_number(lifetime)
        has_refresh_lifetime = _is_number(refresh_lifetime)
        has_refresh_expires_at = _is_number(refresh_expires_at)
        if has_access_lifetime or has_refresh_lifetime or has_refresh_expires_at:
            now = time.time()
            for path in paths.values():
                parent = native
                for part in path[:-1]:
                    parent = parent[part]
                for field, value in tuple(parent.items()):
                    normalized_field = key_name(field)
                    if has_access_lifetime:
                        if normalized_field in {"expiresat", "expires"} and _is_number(value):
                            parent[field] = int(
                                (now + float(cast(int | float, lifetime)))
                                * (1000 if value > 1e12 else 1)
                            )
                        elif (
                            refresh_spec.rfc3339_expiry_field is not None
                            and normalized_field == refresh_spec.rfc3339_expiry_field
                            and isinstance(value, str)
                        ):
                            parent[field] = datetime.fromtimestamp(
                                now + float(cast(int | float, lifetime)), tz=UTC
                            ).isoformat()
                    if normalized_field in _REFRESH_EXPIRY_KEYS and _is_number(value):
                        if has_refresh_lifetime:
                            parent[field] = int(
                                (now + float(cast(int | float, refresh_lifetime)))
                                * (1000 if value > 1e12 else 1)
                            )
                        elif has_refresh_expires_at:
                            raw_refresh_exp = float(cast(int | float, refresh_expires_at))
                            parent[field] = int(
                                raw_refresh_exp
                                * (1000 if value > 1e12 and raw_refresh_exp <= 1e12 else 1)
                            )
        self._persist(native, json.loads(text), stamp)
        if rejected:
            # Field names only: values can be credentials.
            raise UnsupportedCredential(
                "Unsupported token exchange response fields: " + ", ".join(sorted(rejected)) + "."
            )
        return output

    def _persist(self, native: Any, read: Any, stamp: FileStamp) -> None:
        """Write the refreshed login ``native`` over the file ``read`` at ``stamp``.

        The refresh lock keeps other gateways out, not the host's own client,
        which rewrites the file whenever it likes (Claude Code rotates its MCP
        server logins there). When it did since ``stamp``, its file is taken as
        it now stands and only the top-level entries this refresh changed are
        written over it. What is left is the instant between the last check
        and the rename; the host's client offers no lock to close it with.
        """
        assert self.auth_file is not None
        for _ in range(_PERSIST_ATTEMPTS):
            if atomic_write_text(self.auth_file, json.dumps(native), unchanged_since=stamp):
                return
            try:
                text, stamp = _read_stamped(self.auth_file)
                latest = json.loads(text)
            except (OSError, ValueError):
                # Unreadable for now: the rotated tokens still have to be kept.
                break
            if not isinstance(latest, dict) or not isinstance(native, dict):
                continue
            ours, before = cast(dict[str, Any], native), cast(dict[str, Any], read)
            changed = {
                name: entry
                for name, entry in ours.items()
                if name not in before or before[name] != entry
            }
            native, read = {**cast(dict[str, Any], latest), **changed}, latest
        atomic_json(self.auth_file, native)


def _file_stamp(status: os.stat_result) -> FileStamp:
    return FileStamp(status.st_ino, status.st_mtime_ns, status.st_size)


def _read_stamped(path: Path) -> tuple[str, FileStamp]:
    """The text of ``path`` and the stamp of the very file it was read from."""
    with path.open(encoding="utf-8") as stream:
        return stream.read(), _file_stamp(os.fstat(stream.fileno()))


def atomic_json(path: Path, value: Any) -> None:
    atomic_write_text(path, json.dumps(value))


def _replace(source: Path, target: Path) -> None:
    """``os.replace``, waiting while Windows refuses it because someone reads ``target``."""
    deadline = time.monotonic() + 5.0
    while True:
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if sys.platform != "win32" or time.monotonic() >= deadline:
                raise
        time.sleep(0.02)


def atomic_write_text(path: Path, text: str, *, unchanged_since: FileStamp | None = None) -> bool:
    """Replace ``path`` with ``text`` atomically; a new file is its owner's only (0600).

    With ``unchanged_since``, the stamp ``path`` had when its content was read,
    a file written since is left alone and the answer is False. The check comes
    after the new text is on disk, right before the rename.
    """
    temporary = path.with_name(path.name + "." + secrets.token_hex(8) + ".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        if unchanged_since is not None:
            try:
                current = _file_stamp(path.stat())
            except OSError:
                return False
            if current != unchanged_since:
                return False
        _replace(temporary, path)
        return True
    finally:
        temporary.unlink(missing_ok=True)
