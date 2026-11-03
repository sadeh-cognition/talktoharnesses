"""Resolve immutable policy bindings to isolated, reusable Docker instances."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from tth_types.enums import ErrorCode
from tth_types.errors import DomainError
from tth_types.harness import HarnessConfiguration
from tth_types.sandbox import SandboxStatus

from talktoharnesses.remote import custom_images, docker_ops
from talktoharnesses.remote.host_paths import UnbindablePath
from talktoharnesses.remote.isolated_sandbox import IsolatedSandbox
from talktoharnesses.remote.sandbox import SandboxConfig, SandboxStore, SplitEndpoint
from talktoharnesses.remote.sandbox_paths import git_directories, repository_directory
from talktoharnesses.remote.scope_layout import SCOPE_NAME, SCOPE_PREFIX, ScopeLayout
from talktoharnesses.sandbox_policies import SandboxPolicyStore


def _run_directory(path: Path, root: Path) -> bool:
    """Whether ``path`` can be a run's own directory beside the project.

    A client that runs a job apart from the project's repository gives it a
    fresh directory where a linked worktree would go: beside the project and
    named after it. It is admitted only when the policy enables run
    directories and no Git repository contains it.
    """
    return path.parent == root.parent and path.name.startswith(f"{root.name}-")


def _companion_repositories(
    checkouts: tuple[str, ...], recorded: dict[str, str]
) -> dict[str, Path]:
    """Blocking; each companion repository's common Git directory, to its checkout.

    The directory recorded when the policy was saved: a sandbox can write a
    companion's Git directory, and so could point a fresh lookup at another
    repository's. A revision saved before they were recorded looks each one up,
    admitting only a Git directory directly in the checkout, which the sandbox
    cannot create there. A companion that is no longer a directory admits nothing.
    """
    found: dict[str, Path] = {}
    for raw in checkouts:
        checkout = Path(raw)
        if not checkout.is_dir():
            continue
        common = recorded.get(raw)
        if common is None:
            common = repository_directory(checkout)
            if common is None or Path(common).parent != checkout:
                continue
        found[common] = checkout
    return found


class ScopedSandboxManager:
    def __init__(
        self,
        config: SandboxConfig,
        *,
        store: SandboxStore,
        policies: SandboxPolicyStore,
        state_root: Path | None = None,
        client_factory: Callable[[], Any] | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.policies = policies
        # Blocking; how reclaiming and the reaper reach Docker (docker_ops.docker_client,
        # looked up on use, by default).
        self.client_factory = client_factory or (lambda: docker_ops.docker_client())
        self.state_root = (
            state_root
            or Path(
                os.environ.get("TTH_SANDBOX_STATE_DIR", "~/.local/state/talktoharnesses/sandboxes")
            ).expanduser()
        ).resolve()
        self.instances: dict[str, IsolatedSandbox] = {}
        # One resolver for every scope: in a container it inspects it once.
        self.host_paths = config.host_paths(self.client_factory)
        self._retiring: dict[str, asyncio.Future[None]] = {}

    def _private_paths(self) -> list[Path]:
        """Blocking; the proxy's own state, as this process and the Docker daemon see it.

        In a container the two differ (``/var/lib/tth`` is a host directory
        mounted there), and only the daemon's view shows that a project root
        holds it. Besides the sandbox state root, the data paths an operator
        set: the database, secrets and log directories.
        """
        paths = [self.state_root]
        for name, directory in (
            ("TTH_DB_PATH", False),
            ("TTH_SECRETS_DIR", True),
            ("TTH_LOG_FILE", False),
        ):
            raw = os.environ.get(name, "").strip()
            if raw:
                path = Path(raw).expanduser().resolve()
                paths.append(path if directory else path.parent)
        return list(dict.fromkeys(view for path in paths for view in self._views(path)))

    def _views(self, path: Path) -> list[Path]:
        """Blocking; ``path`` as this process sees it and, when it can be bound,
        as the Docker daemon does."""
        try:
            return list(dict.fromkeys((path, Path(self.host_paths.translate(path)))))
        except UnbindablePath:
            return [path]

    def _credential_sources(self) -> list[Path]:
        """Blocking; every kind's current login file, resolved."""
        return [Path(source).resolve() for source in self.config.current_auth_files(os.environ)]

    async def for_configuration(self, configuration: HarnessConfiguration) -> IsolatedSandbox:
        ref = configuration.sandbox_policy
        if ref is None:
            raise DomainError(ErrorCode.SANDBOX_POLICY_REQUIRED, "Select a sandbox policy.")
        revision = await self.policies.resolve(ref.id, ref.revision)
        if configuration.kind not in revision.policy.providers:
            raise DomainError(ErrorCode.SANDBOX_POLICY_DENIED, "Provider is not permitted.")
        root = Path(revision.policy.project_root)
        try:
            paths = tuple(
                dict.fromkeys(
                    str(Path(path).resolve(strict=True))
                    for path in (configuration.working_directory, *configuration.workspace_roots)
                )
            )
        except OSError as exc:
            raise DomainError(
                ErrorCode.SANDBOX_PATH_NOT_MOUNTED, "A workspace path does not exist."
            ) from exc
        writable = {str(root)}
        repository = revision.repository_directory
        companions: dict[str, Path] = {}
        if revision.policy.companion_repositories:
            recorded = await self.policies.companion_directories(ref.id, ref.revision)
            companions = await asyncio.to_thread(
                _companion_repositories, revision.policy.companion_repositories, recorded
            )
        for raw in paths:
            path = Path(raw)
            if path.is_relative_to(root):
                continue
            if raw != paths[0] and any(
                path.is_relative_to(read) for read in revision.policy.read_only_roots
            ):
                continue
            found = await asyncio.to_thread(git_directories, path)
            git_dir, common = found if found is not None else (None, None)
            if common is None and revision.policy.run_directories and _run_directory(path, root):
                writable.add(str(path))
                continue
            if common is not None and common in companions and git_dir != common:
                # A linked worktree of a companion repository, beside its
                # checkout or within it: it and the repository's common Git
                # directory are writable; the checkout itself, whose Git
                # directory is the common one, is only mounted read-only (below).
                writable.update((str(path), common))
                continue
            if repository is None or common != repository:
                raise DomainError(
                    ErrorCode.SANDBOX_PATH_NOT_MOUNTED,
                    "Workspace is not in this project, a linked worktree of it or of a "
                    "companion repository, or a run directory the policy admits.",
                )
            writable.add(str(path))
        if repository and not Path(repository).is_relative_to(root):
            writable.add(repository)
        roots = tuple(sorted(writable))
        # A companion's own checkout is readable, so paths relative to the
        # project (such as a path dependency on it) resolve; its worktrees
        # and Git directory are what may be written.
        read_only = tuple(
            dict.fromkeys(
                (*revision.policy.read_only_roots, *(str(c) for c in companions.values()))
            )
        )
        if any(
            Path(read).is_relative_to(write) or Path(write).is_relative_to(read)
            for read in revision.policy.read_only_roots
            for write in roots
        ):
            raise DomainError(
                ErrorCode.SANDBOX_POLICY_DENIED,
                "Read-only dependencies must be outside the writable project roots.",
            )
        allowed = tuple(Path(path).resolve() for path in self.config.mount_roots)
        credentials = await asyncio.to_thread(self._credential_sources)
        private = await asyncio.to_thread(self._private_paths)
        for raw in (*roots, *read_only):
            path = Path(raw)
            if not any(path.is_relative_to(parent) for parent in allowed):
                raise DomainError(
                    ErrorCode.SANDBOX_PATH_NOT_MOUNTED,
                    "Mount is outside operator-approved host roots.",
                )
            views = await asyncio.to_thread(self._views, path)
            if any(
                state.is_relative_to(view) or view.is_relative_to(state)
                for state in private
                for view in views
            ):
                raise DomainError(
                    ErrorCode.SANDBOX_POLICY_DENIED, "Gateway state cannot be mounted."
                )
            if any(source.is_relative_to(path) for source in credentials):
                raise DomainError(
                    ErrorCode.SANDBOX_POLICY_DENIED, "Host credentials cannot be mounted."
                )
        parts: list[object] = [ref.model_dump(mode="json"), configuration.kind.value, roots]
        if self.config.scope_namespace:
            parts.append(self.config.scope_namespace)
        if configuration.isolation_key is not None:
            parts.append({"isolation_key": configuration.isolation_key})
        identity = json.dumps(parts, sort_keys=True)
        name = SCOPE_PREFIX + hashlib.sha256(identity.encode()).hexdigest()[:24]
        # A scope being reclaimed comes back as a fresh instance afterwards.
        while (retiring := self._retiring.get(name)) is not None:
            await asyncio.shield(retiring)
        if name not in self.instances:
            self.instances[name] = IsolatedSandbox(
                self.config,
                store=self.store,
                revision=revision,
                name=name,
                roots=roots,
                state_root=self.state_root,
                host_paths=self.host_paths,
                read_only_roots=read_only,
            )
        return self.instances[name]

    def owned_scopes(self) -> list[ScopeLayout]:
        """Blocking; the scopes whose state directory lives under this state root.

        The state directory proves ownership and holds the evidence of use, so
        scopes prepared under another state root are never reclaimed here.
        """
        if not self.state_root.is_dir():
            return []
        return [
            ScopeLayout(path.name, self.state_root)
            for path in sorted(self.state_root.iterdir())
            if SCOPE_NAME.fullmatch(path.name) and path.is_dir() and not path.is_symlink()
        ]

    async def collect_images(self, client: Any) -> tuple[str, ...]:
        """Remove derived and superseded harness images nothing uses or wants any more.

        Returns the removed images; see :func:`custom_images.collect_garbage`.
        """

        def collect() -> tuple[str, ...]:
            return custom_images.collect_garbage(
                client, scopes=self.owned_scopes(), state_root=self.state_root
            )

        return await asyncio.to_thread(collect)

    async def touch_in_use(self) -> None:
        """Record a use of every scope this process is using."""
        in_use = [instance.layout for instance in self.instances.values() if instance.in_use]
        for layout in in_use:
            await asyncio.to_thread(layout.touch)

    async def stop(self, configuration: HarnessConfiguration) -> bool:
        """Remove the configuration's scope containers and network now; its session state stays.

        The on-demand form of the reaper's stop: preparing the scope again
        recreates the containers against the kept volumes, so native sessions
        resume. Returns ``False`` while this process uses the scope; the reaper
        then stops it once it has been idle long enough. Use by another proxy
        process sharing this state root is not visible here, so its containers
        are removed too.
        """
        scope = await self.for_configuration(configuration)
        return await self.reclaim(scope.name, purge=False)

    async def reclaim(self, name: str, *, purge: bool) -> bool:
        """Remove a scope's containers, and with ``purge`` its session state and row.

        Returns ``False`` without removing anything while this process uses
        the scope. The check and the hand-off happen without yielding, and
        callers resolving the scope meanwhile wait until the removal, row
        included, has finished; they then get a fresh instance.
        """
        instance = self.instances.get(name)
        if (instance is not None and instance.in_use) or name in self._retiring:
            return False
        self.instances.pop(name, None)
        done = asyncio.get_running_loop().create_future()
        self._retiring[name] = done
        try:
            layout = ScopeLayout(name, self.state_root)
            await asyncio.to_thread(lambda: layout.remove(self.client_factory(), purge=purge))
            if purge:
                await self.store.delete(name)
        finally:
            del self._retiring[name]
            done.set_result(None)
        return True

    async def status(self, configuration: HarnessConfiguration) -> SandboxStatus:
        """The configuration's sandbox as this process sees it; ``failed`` when
        the configuration cannot have one."""
        try:
            instance = await self.for_configuration(configuration)
        except DomainError as exc:
            return SandboxStatus(state="failed", error=exc.message)
        return await instance.status(configuration.kind)

    async def prepare(self, configuration: HarnessConfiguration) -> SandboxStatus:
        """Begin preparing the configuration's sandbox, as its first use would,
        without waiting for it; its status afterwards."""
        try:
            instance = await self.for_configuration(configuration)
            await instance.start_preparing(
                configuration.kind,
                (configuration.working_directory, *configuration.workspace_roots),
            )
        except DomainError as exc:
            return SandboxStatus(state="failed", error=exc.message)
        return await instance.status(configuration.kind)

    async def running_endpoint(self, configuration: HarnessConfiguration) -> SplitEndpoint | None:
        # Resolve the same scope as foreground preparation, then return only
        # its persisted endpoint. Callers cannot enter preparation through it.
        instance = await self.for_configuration(configuration)
        return await instance.running_endpoint(configuration.kind)
