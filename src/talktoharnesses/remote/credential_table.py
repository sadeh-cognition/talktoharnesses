"""Where each harness kind finds its host credentials, for installers.

    python -m talktoharnesses.remote.credential_table

prints one line per kind, sorted by kind::

    kind|auth file variable|login file under $HOME|API key variables

``kind`` is the image slug (``prime-agent``) and the API key variables are
comma-separated, possibly none. The values are the defaults, before any
``TTH_SANDBOX_ENV_<KIND>`` override. A downstream Compose installer runs it in
the proxy image to find and mount the logins on the host, so it never keeps a
copy of this table. It needs no Django settings.
"""

from __future__ import annotations

from talktoharnesses.remote.docker_ops import kind_slug
from talktoharnesses.remote.sandbox import DEFAULT_ENV_PASSTHROUGH
from talktoharnesses.remote.sandbox_auth import AUTH_FILE_DEFAULTS


def credential_table() -> list[str]:
    return sorted(
        "|".join(
            (
                kind_slug(kind),
                spec.environment_variable,
                spec.default_relative_path.as_posix(),
                ",".join(DEFAULT_ENV_PASSTHROUGH.get(kind, ())),
            )
        )
        for kind, spec in AUTH_FILE_DEFAULTS.items()
    )


if __name__ == "__main__":
    print("\n".join(credential_table()))
