"""Prime Agent executable probing."""

import sys
from pathlib import Path

import pytest
from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError
from tth_types.harness import HarnessConfiguration
from tth_types.public_messages import public_message

from tests.releases import compatible_release
from tth_prime_agent.harness import probe as probe_mod
from tth_prime_agent.harness.compatibility import load_prime_agent_compatibility
from tth_prime_agent.harness.probe import probe_prime_agent


@pytest.mark.parametrize(
    "output",
    (
        "",
        "provider model context max-out thinking images",
        "provider model context max-out thinking images\nprime model too-few",
    ),
)
def test_prime_agent_model_list_rejects_malformed_output(output: str) -> None:
    with pytest.raises(DomainError) as exc:
        probe_mod._parse_models(output)
    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="the stand-in CLI is a shell script")
@pytest.mark.parametrize("mode", [None, "", "default"])
async def test_probe_accepts_version_on_stderr_and_the_default_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str | None
) -> None:
    floor = load_prime_agent_compatibility().floor.version
    executable = tmp_path / "prime-agent"
    executable.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then\n'
        f"  echo {floor} >&2\n"
        "else\n"
        "  echo 'provider model context max-out thinking images'\n"
        "  echo 'prime-inference openai/gpt-5.6-sol 1.1M 128K yes yes'\n"
        "fi\n",
        encoding="utf-8",
    )
    executable.chmod(0o755)
    monkeypatch.setenv("TALKTOHARNESSES_PRIME_AGENT_EXECUTABLE", str(executable))
    capabilities, release = await probe_prime_agent(
        HarnessConfiguration(
            kind=HarnessKind.PRIME_AGENT,
            working_directory=str(tmp_path),
            mode=mode,
        )
    )
    assert release.id == compatible_release().id
    assert capabilities.version == floor
    assert capabilities.models[0].id == "prime-inference/openai/gpt-5.6-sol"


@pytest.mark.asyncio
async def test_an_unsupported_platform_is_named_before_a_missing_cli(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TALKTOHARNESSES_PRIME_AGENT_EXECUTABLE", raising=False)
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr("tth_prime_agent.shared.cli_command.sys.platform", "darwin")

    with pytest.raises(DomainError) as exc:
        await probe_prime_agent(
            HarnessConfiguration(kind=HarnessKind.PRIME_AGENT, working_directory="/tmp")
        )

    assert public_message(exc.value.code, details=exc.value.details) == (
        "Prime Agent is not supported on darwin; supported platforms: linux"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("script", "expected"),
    [
        (
            "echo secret-output >&2; exit 3",
            "the Prime Agent CLI failed when asked for its version; "
            "check that it runs where the harness runs",
        ),
        (
            "echo secret-output; echo more",
            "the installed Prime Agent version could not be read; "
            "install a release that TalkToHarnesses supports",
        ),
    ],
)
async def test_a_cli_without_a_usable_version_is_explained(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: str, expected: str
) -> None:
    cli = tmp_path / "cli"
    cli.write_text(f"#!/bin/sh\n{script}\n")
    cli.chmod(0o755)
    monkeypatch.setenv("TALKTOHARNESSES_PRIME_AGENT_EXECUTABLE", str(cli))

    with pytest.raises(DomainError) as exc:
        await probe_prime_agent(
            HarnessConfiguration(kind=HarnessKind.PRIME_AGENT, working_directory=str(tmp_path))
        )

    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE
    assert public_message(exc.value.code, details=exc.value.details) == expected
