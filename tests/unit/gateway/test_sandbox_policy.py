import base64
import json
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from pydantic import ValidationError
from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError
from tth_types.sandbox import (
    CommandCheck,
    CommandRule,
    EgressRule,
    SandboxPolicy,
    SaveSandboxPolicy,
)

from talktoharnesses.command_policy import check_argv, check_command
from talktoharnesses.django.sandbox_policies import DjangoSandboxPolicyStore
from talktoharnesses.gateway.credentials import (
    CredentialVault,
    ExpiredLogin,
    MissingLogin,
    UnsupportedCredential,
    atomic_json,
)
from talktoharnesses.gateway.routes import (
    META_GATEWAY_BASE,
    TokenExchange,
    matches,
    permitted_request,
    provider_route,
    public_address,
)


@pytest.mark.parametrize(
    "command",
    [
        "git push origin feature/x",
        "env X=y /usr/bin/git -C /repo push",
        "echo hi && sudo id",
        "echo $(git push)",
        "git status | bash -lc 'git reset --hard'",
        "rm -rf /",
        "rm -rf $HOME",
        "rm -rf ~",
        "rm -rf /home/agent/*",
        "git clean -xfd",
        "npm publish",
        "gh pr create",
        "rtk git push",
        "mount /dev/sda /mnt",
        "cat <(git push)",
    ],
)
def test_blocks_compound_and_wrapped_commands(command: str) -> None:
    decision = check_command(CommandCheck(command=command, cwd="/repo"))
    assert not decision.allowed and decision.reason
    assert "agentbahn" not in decision.reason.lower()


@pytest.mark.parametrize(
    "command",
    [
        "git status",
        "git diff --stat",
        "git reset --soft HEAD~1",
        "rm -rf build",
        "uv run pytest",
        "printf 'git push'",
        "echo hello | cat",
    ],
)
def test_permits_development_commands(command: str) -> None:
    assert check_command(CommandCheck(command=command, cwd="/repo")).allowed


def test_approval_argv_checks_a_reported_shell_line_as_a_line() -> None:
    # Adapters report a provider's shell command string as a one-element argv.
    assert not check_argv(("git reset --hard",), "/repo").allowed
    assert not check_argv(("ls && git push",), "/repo").allowed
    assert check_argv(("git status",), "/repo").allowed
    # A real argv is still joined word by word.
    assert not check_argv(("git", "push"), "/repo").allowed
    assert check_argv(("printf", "git push"), "/repo").allowed


def test_check_approval_request_honors_explicit_shell_vs_argv_form() -> None:
    from tth_types.harness import ApprovalRequestPayload, CommandApprovalAction

    from talktoharnesses.command_policy import check_approval_request, has_approval_command

    shell_req = ApprovalRequestPayload(
        tool_name="commandExecution",
        command_args=("git status && git push",),
        summary="shell",
        action=CommandApprovalAction.from_shell_line("git status && git push"),
    )
    assert has_approval_command(shell_req)
    decision = check_approval_request(shell_req, "/repo")
    assert decision is not None and not decision.allowed

    argv_req = ApprovalRequestPayload(
        tool_name="commandExecution",
        command_args=("printf", "git status && git push"),
        summary="argv",
        action=CommandApprovalAction.from_argv(("printf", "git status && git push")),
    )
    assert has_approval_command(argv_req)
    argv_decision = check_approval_request(argv_req, "/repo")
    assert argv_decision is not None and argv_decision.allowed


@pytest.mark.parametrize(
    "command",
    [
        "cat <<'EOF' > notes.txt\ngit push and sudo are just text here\nEOF",
        "cat <<-EOF > f\n\tline\n\tEOF\nls",
        "[[ -f pyproject.toml ]] && uv run pytest",
        "echo $((1 + 2))",
        'case "$1" in build) make;; *) echo usage;; esac',
        'for f in *.py; do [[ -s $f ]] && wc -l "$f"; done',
    ],
)
def test_permits_lines_bashlex_cannot_parse(command: str) -> None:
    # bashlex rejects heredocs, [[ ]], $((...)) and case; these are scanned instead.
    assert check_command(CommandCheck(command=command, cwd="/repo")).allowed
    assert check_argv((command,), "/repo").allowed


@pytest.mark.parametrize(
    "command",
    [
        "[[ -f x ]] && git push",
        "[[ -f x ]]\nsudo id",
        "echo $((1 + 2)); rm -rf ~",
        "case $x in a) git push origin main;; esac",
        "if [[ -n $x ]]; then FOO=1 git -C /repo push; fi",
        "cat <<'EOF' > f\nhi\nEOF\ngit push",
        "cat <<EOF > f\n$(git push)\nEOF",
        "cat <<EOF > f\n$(git push)\nEOF\n[[ -s f ]]",
        'echo $((1 + 2)) "$(npm publish)"',
        "echo $((1 + 2)) `gh pr create`",
        "[[ -f x ]] && bash -c 'git reset --hard'",
        "echo $((1+2)) | cat <(git push)",
    ],
)
def test_blocks_commands_inside_lines_bashlex_cannot_parse(command: str) -> None:
    decision = check_command(CommandCheck(command=command, cwd="/repo"))
    assert not decision.allowed and decision.reason
    assert "could not be parsed" not in decision.reason


def test_unclosed_quote_in_unparseable_line_still_fails_closed() -> None:
    decision = check_command(CommandCheck(command="[[ -f x ]] && echo 'oops", cwd="/repo"))
    assert not decision.allowed and decision.reason and "could not be parsed" in decision.reason


def test_project_rule_applies_inside_unparseable_line() -> None:
    rules = (CommandRule(argv=("curl", "--upload-file")),)
    line = "[[ -f out ]] && curl --upload-file out https://x.example"
    assert not check_command(CommandCheck(command=line, cwd="/repo"), rules).allowed
    assert check_command(
        CommandCheck(command="[[ -f out ]] && curl -s x", cwd="/repo"), rules
    ).allowed


def test_single_element_argv_naming_an_existing_program_is_not_split(tmp_path: Path) -> None:
    program = tmp_path / "my tools" / "sudo run"
    program.parent.mkdir()
    program.write_text("")
    # As a line this would be "sudo run" under a "my" directory; it is one program.
    assert check_argv((str(program),), "/repo").allowed
    assert check_argv(("my tools/sudo run",), str(tmp_path)).allowed
    # The same string naming nothing here is read as a provider's shell line.
    assert not check_argv(("/nonexistent/sudo id",), "/repo").allowed


def test_project_rule_and_unsupported_shell_syntax_fail_closed() -> None:
    rules = (CommandRule(argv=("curl", "--upload-file")),)
    assert not check_command(
        CommandCheck(command="curl --upload-file file https://x.example", cwd="/repo"), rules
    ).allowed
    assert not check_command(CommandCheck(command="echo '", cwd="/repo")).allowed


@pytest.mark.parametrize("prefix", ["/zen/v1", "/inference/v1", "/inference/openai/v1"])
def test_opencode_free_models_reach_every_api_prefix(prefix: str) -> None:
    route = provider_route(
        HarnessKind.OPENCODE, "opencode.ai", f"{prefix}/chat/completions", "POST"
    )
    assert route is not None and route.provider == "opencode"
    assert provider_route(HarnessKind.OPENCODE, "opencode.ai", f"{prefix}/admin", "POST") is None


@pytest.mark.parametrize(
    "path",
    [
        "/zen/go/v1/chat/completions",
        "/inference/go/openai/v1/chat/completions",
        "/inference/go/anthropic/v1/messages",
        "/inference/go/google/v1beta/models/gemini:streamGenerateContent",
    ],
)
def test_opencode_go_reaches_its_own_api_prefixes_as_its_own_provider(path: str) -> None:
    route = provider_route(HarnessKind.OPENCODE, "opencode.ai", path, "POST")
    assert route is not None and route.provider == "opencode-go"
    # Zen's routes do not admit Go's paths, nor Go's Zen's.
    zen = provider_route(
        HarnessKind.OPENCODE, "opencode.ai", "/inference/v1/chat/completions", "POST"
    )
    assert zen is not None and zen.provider == "opencode"
    assert (
        provider_route(HarnessKind.OPENCODE, "opencode.ai", "/inference/go/admin", "POST") is None
    )


@pytest.mark.parametrize("host", ["api2.cursor.sh", "api2direct.cursor.sh"])
def test_cursor_reaches_its_team_lookups_and_naming_but_not_telemetry(host: str) -> None:
    for path in (
        "/aiserver.v1.DashboardService/GetTeamAdminSettingsOrEmptyIfNotInTeam",
        "/aiserver.v1.DashboardService/GetTeamReposOrEmptyIfNotInTeam",
        "/aiserver.v1.AiService/NameAgent",
    ):
        route = provider_route(HarnessKind.CURSOR, host, path, "POST")
        assert route is not None and route.provider == "cursor"
    for path in ("/v1/traces", "/aiserver.v1.AnalyticsService/TrackEvents"):
        assert provider_route(HarnessKind.CURSOR, host, path, "POST") is None


def test_grok_reaches_inference_but_not_its_account_settings_or_bundles() -> None:
    host = "cli-chat-proxy.grok.com"
    assert provider_route(HarnessKind.GROK, host, "/v1/responses", "POST") is not None
    # Its account settings would turn on session sync and telemetry uploads.
    for path in (
        "/v1/settings",
        "/v1/bundle/archive",
        "/v1/subagents/bundle",
        "/v1/feedback/config",
        "/",
    ):
        assert provider_route(HarnessKind.GROK, host, path, "GET") is None


def test_claude_reaches_its_feature_flags_and_its_organizations_model_catalog() -> None:
    host = "api.anthropic.com"
    organization = "0b6e7f0c-4a57-4c1e-9d55-6f3c2f0a9b11"
    catalog = f"/api/organizations/{organization}/model_selector/cc"
    for path, method in (("/api/eval/sdk-key", "POST"), (catalog, "GET")):
        route = provider_route(HarnessKind.CLAUDE, host, path, method)
        assert route is not None and route.provider == "anthropic"
    # The catalog is read-only, and the flags are only ever posted for.
    assert provider_route(HarnessKind.CLAUDE, host, catalog, "POST") is None
    assert provider_route(HarnessKind.CLAUDE, host, "/api/eval/sdk-key", "GET") is None
    # The route's ``*`` is one organization id: nothing else of an organization,
    # no other surface's catalog, and neither no segment nor two.
    for path in (
        f"/api/organizations/{organization}/members",
        f"/api/organizations/{organization}/model_selector",
        f"/api/organizations/{organization}/model_selector/ccd",
        f"/api/organizations/{organization}/more/model_selector/cc",
        "/api/organizations//model_selector/cc",
        "/api/organizations/model_selector/cc",
    ):
        assert provider_route(HarnessKind.CLAUDE, host, path, "GET") is None
    # An id is letters, digits, "-" and "_": nothing an upstream could read as
    # another resource. The gateway matches the decoded path.
    for segment in (".", "x?y", "x#", " ", "x;y=1", "*", "x.y", "x:y", "x@y", "é"):
        path = f"/api/organizations/{segment}/model_selector/cc"
        assert provider_route(HarnessKind.CLAUDE, host, path, "GET") is None, segment
    assert provider_route(
        HarnessKind.CLAUDE, host, "/api/organizations/a_B-9/model_selector/cc", "GET"
    )
    # The catalog is that path alone, not everything under it.
    for suffix in ("/", "/extra", "/extra/deep"):
        assert provider_route(HarnessKind.CLAUDE, host, catalog + suffix, "GET") is None
    # Telemetry stays denied.
    assert provider_route(HarnessKind.CLAUDE, host, "/api/event_logging/v2/batch", "POST") is None
    # Both routes are Claude Code's alone. The other harnesses that hold an
    # Anthropic credential reach inference with it, and nothing of the account.
    for kind in (HarnessKind.OPENCODE, HarnessKind.PRIME_AGENT):
        assert provider_route(kind, host, "/v1/messages", "POST") is not None
        assert provider_route(kind, host, catalog, "GET") is None
        assert provider_route(kind, host, "/api/eval/sdk-key", "POST") is None
    # Anthropic's routes are not Codex's.
    assert provider_route(HarnessKind.CODEX, host, catalog, "GET") is None
    # In a policy's own egress rule ``*`` is an ordinary character.
    rule = EgressRule(host="example.com", path="/a/*/b")
    assert matches(rule, "example.com", "/a/*/b", "GET")
    assert not matches(rule, "example.com", "/a/x/b", "GET")


def test_egress_requires_exact_host_method_path_and_public_address() -> None:
    policy = SandboxPolicy(
        project_root="/repo", egress=(EgressRule(host="forge.example", path="/repo"),)
    )
    assert permitted_request(
        policy, "forge.example", "/repo/info/refs?service=git-upload-pack", "GET"
    )
    for host, path, method in [
        ("evilforge.example", "/repo", "GET"),
        ("forge.example", "/repository", "GET"),
        ("forge.example", "/repo", "POST"),
        ("forge.example", "/repo/../admin", "GET"),
        ("forge.example", "/repo/%252e%252e/admin", "GET"),
        ("forge.example", "/repo/info/refs?service=git-receive-pack", "GET"),
    ]:
        assert not permitted_request(policy, host, path, method)
    for address in (
        "127.0.0.1",
        "169.254.169.254",
        "10.0.0.1",
        "::1",
        "::ffff:127.0.0.1",
        "224.0.0.1",
    ):
        assert not public_address(address)
    assert public_address("8.8.8.8")
    with pytest.raises(ValidationError):
        EgressRule(host="*.example.com")


def test_credentials_are_scoped_and_refresh_is_persisted_without_disclosure(tmp_path: Path) -> None:
    path = tmp_path / "auth.json"
    atomic_json(
        path,
        {
            "tokens": {
                "access_token": "real-access",
                "refresh_token": "real-refresh",
                "account_id": "account",
            }
        },
    )
    vault = CredentialVault(kind=HarnessKind.CODEX, seed="scope-one", auth_file=path)
    _, virtual = vault.snapshot()
    assert "real-" not in str(virtual)
    assert virtual is not None
    token = virtual["tokens"]["access_token"]
    assert vault.authentication_header("Bearer " + token, "openai") == "Bearer real-access"
    with pytest.raises(UnsupportedCredential):
        vault.substitute(token, "anthropic")
    other = CredentialVault(kind=HarnessKind.CODEX, seed="scope-two", auth_file=path)
    other.snapshot()
    with pytest.raises(UnsupportedCredential):
        other.substitute(token, "openai")
    assert (
        vault.refresh_request({"refresh_token": virtual["tokens"]["refresh_token"]}, "openai")[
            "refresh_token"
        ]
        == "real-refresh"
    )
    response = vault.refreshed(
        {"access_token": "rotated-access", "refresh_token": "rotated-refresh"}, "openai"
    )
    assert "rotated" not in str(response)
    assert "rotated-access" in path.read_text()
    vault.snapshot()
    assert vault.substitute(token, "openai") == "rotated-access"
    assert path.stat().st_mode & 0o777 == 0o600


def test_unknown_secret_format_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "auth.json"
    # Inside the login the vault keeps, and next to an API key: neither the
    # entry filter nor another credential lets the unknown field through.
    atomic_json(path, {"claudeAiOauth": {"accessToken": "real", "custom_password": "never-copy"}})
    with_and_without_key: tuple[dict[str, str], ...] = ({}, {"ANTHROPIC_API_KEY": "real-key"})
    for api_keys in with_and_without_key:
        vault = CredentialVault(
            kind=HarnessKind.CLAUDE, seed="scope", auth_file=path, api_keys=api_keys
        )
        with pytest.raises(UnsupportedCredential, match="unsupported field"):
            vault.snapshot()


@pytest.mark.parametrize(
    ("kind", "filename", "entry", "login", "tokens"),
    [
        pytest.param(
            HarnessKind.CLAUDE,
            ".credentials.json",
            "claudeAiOauth",
            {
                "accessToken": "real-access",
                "refreshToken": "real-refresh",
                "expiresAt": 1792948223198,
                "refreshTokenExpiresAt": 1795540223198,
                "scopes": ["user:inference"],
                "subscriptionType": "max",
                "subscriptionTypeSource": "sign_in",
                "rateLimitTier": "default_claude_max_20x",
                "accountUuid": "0b6f2a4e-8c1d-4f3a-9e2b-5d7c6a1f0e93",
                "organizationUuid": "7e3c9d1a-2b4f-4a6e-8d5c-1f0a9b3e6c72",
            },
            {"accessToken", "refreshToken"},
            id="claude-oauth",
        ),
        pytest.param(
            HarnessKind.GROK,
            "auth.json",
            "https://auth.x.ai::client",
            {
                "key": "real-key",
                "refresh_token": "real-refresh",
                "auth_mode": "oidc",
                "team_id": "team",
                "team_zero_data_retention": False,
                "coding_data_retention_opt_out": False,
                "coding_data_team": "personal",
                "expires_at": "2026-11-01T00:00:00Z",
            },
            {"key", "refresh_token"},
            id="grok-login",
        ),
    ],
)
def test_login_metadata_passes_through_and_tokens_become_handles(
    tmp_path: Path,
    kind: HarnessKind,
    filename: str,
    entry: str,
    login: dict[str, Any],
    tokens: set[str],
) -> None:
    path = tmp_path / filename
    atomic_json(path, {entry: login})
    _, document = CredentialVault(kind=kind, seed="scope", auth_file=path).snapshot()
    assert document is not None
    copied = document[entry]
    metadata = {k: v for k, v in login.items() if k not in tokens}
    assert {key: copied[key] for key in metadata} == metadata
    assert "real-" not in json.dumps(document)


def test_claude_login_leaves_the_hosts_mcp_server_logins_out_of_the_sandbox(
    tmp_path: Path,
) -> None:
    path = tmp_path / ".credentials.json"
    # What Claude Code 2.1.322 writes for a plugin's MCP servers: discovery
    # state for one it never signed in to, and tokens for one it did.
    mcp_logins = {
        "plugin:design:linear|638130d5ab3558f4": {
            "serverName": "plugin:design:linear",
            "serverUrl": "https://mcp.linear.app/mcp",
            "accessToken": "",
            "discoveryState": {
                "authorizationServerUrl": "https://mcp.linear.app",
                "oauthMetadataFound": True,
                "authServerMetadataUrl": None,
                "resourceMetadataUrl": "https://mcp.linear.app/.well-known/oauth-protected-resource",
                "tokenlessRejectedAt": 1794431304073,
            },
        },
        "plugin:design:slack|38801a7d845718b3": {
            "serverName": "plugin:design:slack",
            "serverUrl": "https://mcp.slack.com/mcp",
            "accessToken": "real-slack-access",
            "refreshToken": "real-slack-refresh",
            "clientId": "client",
            "issuer": "https://slack.com",
            "redirectUri": "http://localhost:3118/callback",
        },
    }
    atomic_json(
        path,
        {
            "claudeAiOauth": {
                "accessToken": "real-access",
                "refreshToken": "real-refresh",
                "expiresAt": 1792948223198,
                "scopes": ["user:inference"],
            },
            "mcpOAuth": mcp_logins,
        },
    )
    vault = CredentialVault(kind=HarnessKind.CLAUDE, seed="scope", auth_file=path)
    _, document = vault.snapshot()
    assert document is not None
    assert sorted(document) == ["claudeAiOauth"]
    assert "real-" not in json.dumps(document)
    assert vault.substitute(document["claudeAiOauth"]["accessToken"], "anthropic") == "real-access"

    # A refresh rotates the Anthropic login alone: the host keeps its MCP
    # server logins as they were.
    response = vault.refreshed(
        {"access_token": "rotated-access", "refresh_token": "rotated-refresh"}, "anthropic"
    )
    assert "rotated" not in json.dumps(response)
    host = json.loads(path.read_text())
    assert host["claudeAiOauth"]["accessToken"] == "rotated-access"
    assert host["claudeAiOauth"]["refreshToken"] == "rotated-refresh"
    assert host["mcpOAuth"] == mcp_logins

    # A host that signed out keeps the file for its MCP servers: a missing
    # login, and with an API key no login file for the sandbox at all.
    atomic_json(path, {"mcpOAuth": mcp_logins})
    with pytest.raises(MissingLogin, match="holds no Claude Code login"):
        CredentialVault(kind=HarnessKind.CLAUDE, seed="scope", auth_file=path).snapshot()
    env, document = CredentialVault(
        kind=HarnessKind.CLAUDE,
        seed="scope",
        auth_file=path,
        api_keys={"ANTHROPIC_API_KEY": "real-key"},
    ).snapshot()
    assert document is None and list(env) == ["ANTHROPIC_API_KEY"]

    # When Claude Code's session ends (time_limit), it clears accessToken and
    # refreshToken and records loginEnded alongside mcpOAuth.
    ended = {
        "claudeAiOauth": {
            "accessToken": "",
            "refreshToken": "",
            "expiresAt": 0,
            "refreshTokenExpiresAt": 1798469629629,
            "loginEnded": "time_limit",
        },
        "mcpOAuth": mcp_logins,
    }
    atomic_json(path, ended)
    with pytest.raises(ExpiredLogin, match="has expired"):
        CredentialVault(kind=HarnessKind.CLAUDE, seed="scope", auth_file=path).snapshot()
    env, document = CredentialVault(
        kind=HarnessKind.CLAUDE,
        seed="scope",
        auth_file=path,
        api_keys={"ANTHROPIC_API_KEY": "real-key"},
    ).snapshot()
    assert document is None and list(env) == ["ANTHROPIC_API_KEY"]

    # Cleared tokens without loginEnded are a missing login, not an unsupported one.
    atomic_json(
        path,
        {
            "claudeAiOauth": {"accessToken": "", "refreshToken": ""},
            "mcpOAuth": mcp_logins,
        },
    )
    with pytest.raises(MissingLogin, match="holds no Claude Code login"):
        CredentialVault(kind=HarnessKind.CLAUDE, seed="scope", auth_file=path).snapshot()

    # An unknown field inside an ended login still fails closed as UnsupportedCredential.
    atomic_json(
        path,
        {
            "claudeAiOauth": {
                "accessToken": "",
                "refreshToken": "",
                "loginEnded": "time_limit",
                "custom_secret": "never-allow",
            }
        },
    )
    with pytest.raises(UnsupportedCredential, match="unsupported field"):
        CredentialVault(kind=HarnessKind.CLAUDE, seed="scope", auth_file=path).snapshot()

    atomic_json(path, ["claudeAiOauth"])
    with pytest.raises(UnsupportedCredential, match="Claude Code credential file"):
        CredentialVault(kind=HarnessKind.CLAUDE, seed="scope", auth_file=path).snapshot()


def test_anthropic_refresh_admits_metadata_and_updates_refresh_expiry(tmp_path: Path) -> None:
    path = tmp_path / ".credentials.json"
    atomic_json(
        path,
        {
            "claudeAiOauth": {
                "accessToken": "old-access",
                "refreshToken": "old-refresh",
                "expiresAt": 1792948223198,
                "refreshTokenExpiresAt": 1795540223198,
            }
        },
    )
    vault = CredentialVault(kind=HarnessKind.CLAUDE, seed="scope", auth_file=path)
    vault.snapshot()
    before = time.time()
    response = vault.refreshed(
        {
            "token_type": "Bearer",
            "access_token": "rotated-access",
            "refresh_token": "rotated-refresh",
            "expires_in": 28800,
            "refresh_token_expires_in": 86400,
            "scope": "user:inference",
            "token_uuid": "tok-uuid-1",
            "account": {"uuid": "acct-uuid-1", "email_address": "person@example.com"},
            "organization": {"uuid": "org-uuid-1", "name": "Org"},
        },
        "anthropic",
    )
    assert "rotated-" not in json.dumps(response)
    assert response["token_uuid"] == "tok-uuid-1"
    assert response["account"]["email_address"] == "person@example.com"
    assert response["organization"]["uuid"] == "org-uuid-1"
    host = json.loads(path.read_text())["claudeAiOauth"]
    assert host["accessToken"] == "rotated-access"
    assert host["refreshToken"] == "rotated-refresh"
    assert int((before + 28700) * 1000) < host["expiresAt"] < int((time.time() + 28900) * 1000)
    assert (
        int((before + 86300) * 1000)
        < host["refreshTokenExpiresAt"]
        < int((time.time() + 86500) * 1000)
    )


def test_local_login_expiry_checks_timestamps_and_jwt_claims(tmp_path: Path) -> None:
    now = 1_800_000_000.0
    claude_path = tmp_path / ".credentials.json"

    # Refresh token expired + access token inside 5-minute refresh window -> expired.
    atomic_json(
        claude_path,
        {
            "claudeAiOauth": {
                "accessToken": "a",
                "refreshToken": "r",
                "expiresAt": int((now + 120) * 1000),
                "refreshTokenExpiresAt": int((now - 3600) * 1000),
            }
        },
    )
    assert CredentialVault(kind=HarnessKind.CLAUDE, seed="", auth_file=claude_path).is_expired(
        now=now
    )

    # Refresh token expired, but access token still has 2 hours left -> usable.
    atomic_json(
        claude_path,
        {
            "claudeAiOauth": {
                "accessToken": "a",
                "refreshToken": "r",
                "expiresAt": int((now + 7200) * 1000),
                "refreshTokenExpiresAt": int((now - 3600) * 1000),
            }
        },
    )
    assert not CredentialVault(kind=HarnessKind.CLAUDE, seed="", auth_file=claude_path).is_expired(
        now=now
    )

    # Access-only JWT with past exp -> expired; with refresh_token -> still refreshable.
    past_claims = (
        base64.urlsafe_b64encode(json.dumps({"exp": int(now - 60)}).encode()).decode().rstrip("=")
    )
    expired_jwt = f"eyJhbGciOiJSUzI1NiJ9.{past_claims}.sig"
    codex_path = tmp_path / "codex.json"
    atomic_json(codex_path, {"tokens": {"access_token": expired_jwt}})
    assert CredentialVault(kind=HarnessKind.CODEX, seed="", auth_file=codex_path).is_expired(
        now=now
    )
    atomic_json(codex_path, {"tokens": {"access_token": expired_jwt, "refresh_token": "r"}})
    assert not CredentialVault(kind=HarnessKind.CODEX, seed="", auth_file=codex_path).is_expired(
        now=now
    )

    # Multi-provider login (OpenCode): not expired while any entry remains valid.
    opencode_path = tmp_path / "opencode.json"
    atomic_json(
        opencode_path,
        {
            "openai": {"type": "oauth", "access": "old", "expires": int((now - 60) * 1000)},
            "anthropic": {"type": "api", "key": "sk-ant"},
        },
    )
    assert not CredentialVault(
        kind=HarnessKind.OPENCODE, seed="", auth_file=opencode_path
    ).is_expired(now=now)
    atomic_json(
        opencode_path,
        {"openai": {"type": "oauth", "access": "old", "expires": int((now - 60) * 1000)}},
    )
    assert CredentialVault(kind=HarnessKind.OPENCODE, seed="", auth_file=opencode_path).is_expired(
        now=now
    )


def test_a_failed_snapshot_keeps_the_handles_a_refresh_in_flight_needs(tmp_path: Path) -> None:
    path = tmp_path / ".credentials.json"
    login = {"claudeAiOauth": {"accessToken": "real-access", "refreshToken": "real-refresh"}}
    atomic_json(path, login)
    vault = CredentialVault(kind=HarnessKind.CLAUDE, seed="scope", auth_file=path)
    _, document = vault.snapshot()
    assert document is not None
    handle = document["claudeAiOauth"]["accessToken"]

    # Another request re-reads the login while the host is rewriting it, or
    # after it gained a field the vault does not admit: that request is refused.
    for unreadable in ('{"claudeAiOauth": {"accessTok', json.dumps({"claudeAiOauth": {"x": "y"}})):
        path.write_text(unreadable)
        with pytest.raises(ValueError):
            vault.snapshot()
    atomic_json(path, login)

    # The refresh already sent upstream still finds where its tokens belong.
    assert vault.substitute(handle, "anthropic") == "real-access"
    vault.refreshed(
        {"access_token": "rotated-access", "refresh_token": "rotated-refresh"}, "anthropic"
    )
    assert json.loads(path.read_text())["claudeAiOauth"] == {
        "accessToken": "rotated-access",
        "refreshToken": "rotated-refresh",
    }


def test_a_refresh_keeps_what_the_host_wrote_to_the_login_file_meanwhile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / ".credentials.json"
    atomic_json(
        path,
        {
            "claudeAiOauth": {
                "accessToken": "real-access",
                "refreshToken": "real-refresh",
                "expiresAt": 1792948223198,
            },
            "mcpOAuth": {"slack": {"accessToken": "slack-access", "refreshToken": "slack-old"}},
        },
    )
    vault = CredentialVault(kind=HarnessKind.CLAUDE, seed="scope", auth_file=path)
    vault.snapshot()
    host_logins = {"slack": {"accessToken": "slack-access-2", "refreshToken": "slack-rotated"}}
    fsync = os.fsync
    host_writes: list[int] = []

    def host_rewrites_first(descriptor: int) -> None:
        # The host's Claude Code rotates an MCP server login, outside the
        # refresh lock, after the gateway read the file and before it renames
        # its own over it. The second time it writes again, to the same end.
        fsync(descriptor)
        if len(host_writes) < 2:
            host_writes.append(descriptor)
            host = json.loads(path.read_text())
            host["mcpOAuth"] = host_logins
            host["writes"] = len(host_writes)
            path.write_text(json.dumps(host))

    monkeypatch.setattr(os, "fsync", host_rewrites_first)
    vault.refreshed(
        {"access_token": "rotated-access", "refresh_token": "rotated-refresh", "expires_in": 3600},
        "anthropic",
    )

    host = json.loads(path.read_text())
    assert len(host_writes) == 2 and host["writes"] == 2
    assert host["mcpOAuth"] == host_logins
    assert host["claudeAiOauth"]["accessToken"] == "rotated-access"
    assert host["claudeAiOauth"]["refreshToken"] == "rotated-refresh"
    assert host["claudeAiOauth"]["expiresAt"] != 1792948223198
    assert not list(tmp_path.glob("*.tmp"))

    # A file the gateway cannot read back is no reason to lose the rotation.
    def host_is_mid_write(descriptor: int) -> None:
        del descriptor
        path.write_text("{")

    monkeypatch.setattr(os, "fsync", host_is_mid_write)
    vault.refreshed(
        {"access_token": "rotated-again", "refresh_token": "rotated-refresh-2"}, "anthropic"
    )
    assert json.loads(path.read_text())["claudeAiOauth"]["accessToken"] == "rotated-again"


def test_prime_agent_login_keeps_only_providers_its_sandbox_may_reach(tmp_path: Path) -> None:
    path = tmp_path / "auth.json"
    team = {
        "createdAt": "2026-08-08T00:00:00Z",
        "name": "Team",
        "role": "owner",
        "slug": "team",
        "teamId": "team-1",
    }
    atomic_json(
        path,
        {
            "cursor": {"type": "api_key", "key": "real-cursor"},
            "prime-inference": {"type": "api_key", "key": "real-prime", "primeTeam": team},
        },
    )
    vault = CredentialVault(kind=HarnessKind.PRIME_AGENT, seed="scope", auth_file=path)
    _, document = vault.snapshot()
    assert document is not None
    # Another provider's key never enters a Prime Agent sandbox.
    assert sorted(document) == ["prime-inference"]
    assert document["prime-inference"]["primeTeam"] == team
    handle = document["prime-inference"]["key"]
    assert vault.substitute(handle, "prime") == "real-prime"
    assert "real-" not in json.dumps(document)
    # No Prime entry is a missing login, with an API key too: Prime Agent
    # reads its key from this file alone.
    atomic_json(path, {"cursor": {"type": "api_key", "key": "real-cursor"}})
    with_and_without_key: tuple[dict[str, str], ...] = ({}, {"PRIME_API_KEY": "real-key"})
    for api_keys in with_and_without_key:
        with pytest.raises(MissingLogin, match="holds no Prime Agent login"):
            CredentialVault(
                kind=HarnessKind.PRIME_AGENT, seed="scope", auth_file=path, api_keys=api_keys
            ).snapshot()


def _agy_login(path: Path) -> None:
    atomic_json(
        path,
        {
            "token": {
                "access_token": "real-access",
                "token_type": "Bearer",
                "refresh_token": "real-refresh",
                "expiry": "2026-11-01T00:00:00.000000000+01:00",
                "expires_in": 3599,
            },
            "auth_method": "consumer",
            "id_token_email": "someone@example.com",
        },
    )


def test_antigravity_login_is_virtualized_and_routed_to_google(tmp_path: Path) -> None:
    path = tmp_path / "antigravity-oauth-token"
    _agy_login(path)
    vault = CredentialVault(kind=HarnessKind.ANTIGRAVITY, seed="scope", auth_file=path)
    _, document = vault.snapshot()
    assert document is not None
    assert "real-" not in json.dumps(document)
    assert document["auth_method"] == "consumer"
    assert document["token"]["expiry"] == "2026-11-01T00:00:00.000000000+01:00"
    handle = document["token"]["access_token"]
    assert vault.authentication_header(f"Bearer {handle}", "google") == "Bearer real-access"
    for host in ("cloudcode-pa.googleapis.com", "daily-cloudcode-pa.googleapis.com"):
        route = provider_route(
            HarnessKind.ANTIGRAVITY, host, "/v1internal:streamGenerateContent", "POST"
        )
        assert route is not None and route.provider == "google"
        # Telemetry and remote-control methods stay denied.
        for method in ("recordClientEvent", "recordTrajectoryAnalytics", "proxyCommand"):
            assert (
                provider_route(HarnessKind.ANTIGRAVITY, host, f"/v1internal:{method}", "POST")
                is None
            )
    refresh = provider_route(HarnessKind.ANTIGRAVITY, "oauth2.googleapis.com", "/token", "POST")
    assert refresh is not None and refresh.exchange is TokenExchange.REFRESH
    api_key = provider_route(
        HarnessKind.ANTIGRAVITY,
        "generativelanguage.googleapis.com",
        "/v1beta/models/gemini-3.8-flash:streamGenerateContent",
        "POST",
    )
    assert api_key is not None and api_key.provider == "google"
    # Google is Antigravity's alone.
    assert (
        provider_route(
            HarnessKind.CODEX, "cloudcode-pa.googleapis.com", "/v1internal:generateContent", "POST"
        )
        is None
    )


def test_antigravity_refresh_keeps_the_app_secret_and_drops_the_unkept_id_token(
    tmp_path: Path,
) -> None:
    path = tmp_path / "antigravity-oauth-token"
    _agy_login(path)
    vault = CredentialVault(kind=HarnessKind.ANTIGRAVITY, seed="scope", auth_file=path)
    _, document = vault.snapshot()
    assert document is not None
    # Go's oauth2 posts agy's public installed-app secret with the refresh token.
    request = vault.refresh_request(
        {
            "grant_type": "refresh_token",
            "refresh_token": document["token"]["refresh_token"],
            "client_id": "agy-client.apps.googleusercontent.com",
            "client_secret": "agy-public-app-secret",
        },
        "google",
    )
    assert request["refresh_token"] == "real-refresh"
    assert request["client_secret"] == "agy-public-app-secret"
    before = time.time()
    response = vault.refreshed(
        {
            "access_token": "new-access",
            "expires_in": 3599,
            "scope": "https://www.googleapis.com/auth/cloud-platform",
            "token_type": "Bearer",
            "id_token": "header.claims.signature",
        },
        "google",
    )
    assert "id_token" not in response
    assert "new-access" not in json.dumps(response)
    native = json.loads(path.read_text())
    assert native["token"]["access_token"] == "new-access"
    assert native["token"]["refresh_token"] == "real-refresh"
    expiry = datetime.fromisoformat(native["token"]["expiry"]).timestamp()
    assert before + 3500 < expiry < time.time() + 3700
    assert vault.substitute(response["access_token"], "google") == "new-access"


def test_only_google_refreshes_rewrite_an_expiry_string(tmp_path: Path) -> None:
    """agy's RFC 3339 ``expiry`` moves on with its refresh; another provider's is its own."""
    path = tmp_path / "auth.json"
    atomic_json(
        path,
        {
            "tokens": {
                "access_token": "real-access",
                "refresh_token": "real-refresh",
                "expiry": "in a format of its own",
            }
        },
    )
    vault = CredentialVault(kind=HarnessKind.CODEX, seed="scope", auth_file=path)
    vault.snapshot()
    vault.refreshed({"access_token": "new-access", "expires_in": 3599}, "openai")
    native = json.loads(path.read_text())
    assert native["tokens"]["access_token"] == "new-access"
    assert native["tokens"]["expiry"] == "in a format of its own"


def test_only_google_refreshes_pass_a_client_secret_that_is_no_handle(tmp_path: Path) -> None:
    path = tmp_path / "auth.json"
    atomic_json(path, {"tokens": {"access_token": "real-access", "refresh_token": "real-refresh"}})
    vault = CredentialVault(kind=HarnessKind.CODEX, seed="scope", auth_file=path)
    _, virtual = vault.snapshot()
    assert virtual is not None
    with pytest.raises(UnsupportedCredential):
        vault.refresh_request(
            {
                "refresh_token": virtual["tokens"]["refresh_token"],
                "client_secret": "sandbox-chosen-secret",
            },
            "openai",
        )


def test_antigravity_api_key_alone_is_a_credential() -> None:
    vault = CredentialVault(
        kind=HarnessKind.ANTIGRAVITY, seed="scope", api_keys={"GEMINI_API_KEY": "real-key"}
    )
    env, document = vault.snapshot()
    assert document is None
    assert vault.substitute(env["GEMINI_API_KEY"], "google") == "real-key"


def test_muse_api_key_uses_fixed_private_gateway_and_rejects_custom_origins(tmp_path: Path) -> None:
    vault = CredentialVault(
        kind=HarnessKind.MUSE, seed="scope", api_keys={"META_API_KEY": "real-key"}
    )
    env, document = vault.snapshot()
    assert document is not None
    assert document["providers"]["meta"]["api_base_url"] == META_GATEWAY_BASE
    assert document["providers"]["meta"]["api_key"] == env["META_API_KEY"]
    assert vault.substitute(env["META_API_KEY"], "meta") == "real-key"
    path = tmp_path / "muse.json"
    for document in (
        {"providers": {"meta": {"api_key": "real-key", "api_base_url": "https://evil.example"}}},
        {"api_key": "real-key"},
        ["real-key"],
    ):
        atomic_json(path, document)
        with pytest.raises(UnsupportedCredential):
            CredentialVault(kind=HarnessKind.MUSE, seed="scope", auth_file=path).snapshot()
    atomic_json(path, {"providers": {"meta": {"api_key": "real-key"}}})
    _, document = CredentialVault(kind=HarnessKind.MUSE, seed="scope", auth_file=path).snapshot()
    assert document is not None
    assert document["providers"]["meta"]["api_base_url"] == META_GATEWAY_BASE


def test_jwt_claims_survive_but_signature_and_basic_credentials_are_handles(tmp_path: Path) -> None:
    claims = base64.urlsafe_b64encode(b'{"sub":"account","exp":2000000000}').decode().rstrip("=")
    real = "eyJhbGciOiJSUzI1NiJ9." + claims + ".provider-signature"
    path = tmp_path / "auth.json"
    atomic_json(path, {"tokens": {"access_token": real}})
    vault = CredentialVault(kind=HarnessKind.CODEX, seed="scope", auth_file=path)
    _, virtual = vault.snapshot()
    assert virtual is not None
    handle = virtual["tokens"]["access_token"]
    assert handle.split(".")[:2] == real.split(".")[:2]
    assert "provider-signature" not in handle
    encoded = base64.b64encode(("user:" + handle).encode()).decode()
    header = vault.authentication_header("Basic " + encoded, "openai")
    assert base64.b64decode(header[6:]).decode() == "user:" + real
    newer_claims = (
        base64.urlsafe_b64encode(b'{"sub":"account","exp":2100000000}').decode().rstrip("=")
    )
    rotated = "eyJhbGciOiJSUzI1NiJ9." + newer_claims + ".rotated-signature"
    atomic_json(path, {"tokens": {"access_token": rotated}})
    # A restarted gateway can still authenticate an earlier handle, without
    # accepting edits to its claims or exposing either provider signature.
    vault = CredentialVault(kind=HarnessKind.CODEX, seed="scope", auth_file=path)
    vault.snapshot()
    assert vault.substitute(handle, "openai") == rotated
    tampered = handle.replace(claims, newer_claims)
    with pytest.raises(UnsupportedCredential):
        vault.substitute(tampered, "openai")
    with pytest.raises(UnsupportedCredential):
        vault.authentication_header("Basic " + base64.b64encode(b"no-colon").decode(), "openai")


def test_multi_provider_oauth_refresh_updates_native_fields_and_expiry(tmp_path: Path) -> None:
    path = tmp_path / "auth.json"
    atomic_json(
        path,
        {
            "openai": {
                "type": "oauth",
                "access": "old",
                "refresh": "old-refresh",
                "expires": 1_700_000_000_000,
            },
            "anthropic": {"type": "api", "key": "other-provider"},
        },
    )
    vault = CredentialVault(kind=HarnessKind.OPENCODE, seed="scope", auth_file=path)
    _, virtual = vault.snapshot()
    assert virtual is not None
    with pytest.raises(UnsupportedCredential):
        vault.substitute(virtual["anthropic"]["key"], "openai")
    response = vault.refreshed(
        {"access_token": "new", "refresh_token": "new-refresh", "expires_in": 3600}, "openai"
    )
    assert vault.substitute(response["access_token"], "openai") == "new"
    native = json.loads(path.read_text())
    assert native["openai"]["access"] == "new"
    assert native["openai"]["refresh"] == "new-refresh"
    assert native["openai"]["expires"] > time.time() * 1000
    assert native["anthropic"]["key"] == "other-provider"


def test_refresh_persists_rotated_tokens_before_rejecting_unknown_fields(tmp_path: Path) -> None:
    path = tmp_path / "auth.json"
    atomic_json(path, {"tokens": {"access_token": "old-access", "refresh_token": "old-refresh"}})
    vault = CredentialVault(kind=HarnessKind.CODEX, seed="scope", auth_file=path)
    _, virtual = vault.snapshot()
    assert virtual is not None
    # The provider has already spent old-refresh when this response arrives;
    # dropping the rotation would leave the host with a reused refresh token.
    with pytest.raises(UnsupportedCredential, match="id_token, new_field") as error:
        vault.refreshed(
            {
                "access_token": "new-access",
                "refresh_token": "new-refresh",
                "id_token": "unmapped-secret",
                "new_field": "value",
            },
            "openai",
        )
    assert "unmapped-secret" not in str(error.value)
    native = json.loads(path.read_text())
    assert native == {"tokens": {"access_token": "new-access", "refresh_token": "new-refresh"}}
    vault.snapshot()
    request = vault.refresh_request({"refresh_token": virtual["tokens"]["refresh_token"]}, "openai")
    assert request["refresh_token"] == "new-refresh"


@pytest.mark.django_db(transaction=True)
async def test_policy_owner_revision_and_conflict(tmp_path: Path) -> None:
    store = DjangoSandboxPolicyStore()
    policy_id = uuid4()
    first = await store.save(
        "owner",
        policy_id,
        SaveSandboxPolicy(policy=SandboxPolicy(project_root=str(tmp_path)), expected_revision=0),
    )
    second = await store.save(
        "owner",
        policy_id,
        SaveSandboxPolicy(
            policy=first.policy.model_copy(update={"egress": ()}), expected_revision=1
        ),
    )
    assert second.ref.revision == 2 and not second.policy.egress
    assert (await store.get("owner", policy_id, 1)).policy.egress == first.policy.egress
    with pytest.raises(DomainError) as conflict:
        await store.save(
            "owner", policy_id, SaveSandboxPolicy(policy=first.policy, expected_revision=1)
        )
    assert conflict.value.code is ErrorCode.OPTIMISTIC_CONFLICT
    with pytest.raises(DomainError) as denied:
        await store.get("other-owner", policy_id)
    assert denied.value.code is ErrorCode.NOT_FOUND


def test_opencode_zen_and_go_keys_each_reach_only_their_own_provider(tmp_path: Path) -> None:
    path = tmp_path / "auth.json"
    atomic_json(
        path,
        {
            "opencode": {"type": "api", "key": "zen-key"},
            "opencode-go": {"type": "api", "key": "go-key"},
        },
    )
    vault = CredentialVault(kind=HarnessKind.OPENCODE, seed="scope", auth_file=path)
    _, virtual = vault.snapshot()
    assert virtual is not None
    zen, go = virtual["opencode"]["key"], virtual["opencode-go"]["key"]
    assert vault.substitute(zen, "opencode") == "zen-key"
    assert vault.substitute(go, "opencode-go") == "go-key"
    with pytest.raises(UnsupportedCredential):
        vault.substitute(go, "opencode")
    with pytest.raises(UnsupportedCredential):
        vault.substitute(zen, "opencode-go")
