"""Resolve immutable policy bindings to isolated, reusable Docker instances."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from tth_types.credentials import CredentialStatus
from tth_types.enums import ErrorCode
from tth_types.errors import DomainError
from tth_types.harness import HarnessConfiguration
from tth_types.sandbox import SandboxStatus

from talktoharnesses.remote import custom_images, docker_ops
from talktoharnesses.remote.credential_status import credential_statuses
from talktoharnesses.remote.host_paths import UnbindablePath
from talktoharnesses.remote.isolated_sandbox import IsolatedSandbox
from talktoharnesses.remote.mount_plan import MountRules, resolve_workspace_paths
from talktoharnesses.remote.sandbox import SandboxConfig, SandboxStore, SplitEndpoint
from talktoharnesses.remote.sandbox_paths import git_directories, main_checkout_git_directory
from talktoharnesses.remote.scope_layout import SCOPE_NAME, SCOPE_PREFIX, ScopeLayout
from talktoharnesses.sandbox_policies import SandboxPolicyStore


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
        holds it. Besides the sandbox state root and the logins made through
        the API, the data paths an operator set: the database, secrets and log
        directories.
        """
        paths = [self.state_root]
        if self.config.login_dir is not None:
            paths.append(Path(self.config.login_dir).expanduser().resolve())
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
        policy = revision.policy
        if configuration.kind not in policy.providers:
            raise DomainError(ErrorCode.SANDBOX_POLICY_DENIED, "Provider is not permitted.")
        paths = await asyncio.to_thread(
            resolve_workspace_paths,
            (configuration.working_directory, *configuration.workspace_roots),
        )
        rules = MountRules(
            project_root=Path(policy.project_root),
            read_only_roots=policy.read_only_roots,
            run_directories=policy.run_directories,
            repository=revision.repository_directory,
            # Derived from the immutable revision, never discovered: a sandbox
            # can write a companion's Git directory, so Git's answer for its
            # checkout could name another repository.
            companions={
                checkout: main_checkout_git_directory(checkout)
                for checkout in policy.companion_repositories
            },
        )
        plan = await asyncio.to_thread(rules.plan, paths, git_directories)
        allowed = tuple(Path(path).resolve() for path in self.config.mount_roots)
        credentials = await asyncio.to_thread(self._credential_sources)
        private = await asyncio.to_thread(self._private_paths)
        for mount in plan.mounts:
            path = Path(mount.destination)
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
        # Read-only dependencies and companion checkouts are fixed by the
        # revision in ``ref``; what is protected in a companion's Git
        # directory depends on what exists there, so it is named too.
        parts: list[object] = [
            ref.model_dump(mode="json"),
            configuration.kind.value,
            plan.writable_roots,
        ]
        fixed = {*rules.read_only_roots, *rules.companions}
        if protected := [root for root in plan.read_only_roots if root not in fixed]:
            parts.append({"protected": protected})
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
                mount_plan=plan,
                state_root=self.state_root,
                host_paths=self.host_paths,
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

    async def credentials(self) -> tuple[CredentialStatus, ...]:
        """Every kind's provider credential as a preparation would find it now."""
        return await asyncio.to_thread(credential_statuses, self.config, os.environ)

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

    async def running_endpoint(
        self, configuration: HarnessConfiguration, *, require_ready: bool = True
    ) -> SplitEndpoint | None:
        # Resolve the same scope as foreground preparation, then return only
        # its persisted endpoint. Callers cannot enter preparation through it.
        instance = await self.for_configuration(configuration)
        return await instance.running_endpoint(configuration.kind, require_ready=require_ready)
