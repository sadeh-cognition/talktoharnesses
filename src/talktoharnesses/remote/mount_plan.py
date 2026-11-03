"""Immutable workspace bind contract shared by resolution and Docker reconciliation."""

from dataclasses import dataclass

from tth_types.sandbox import SandboxPolicy


@dataclass(frozen=True)
class WorkspaceMount:
    destination: str
    read_only: bool


@dataclass(frozen=True)
class MountPlan:
    mounts: tuple[WorkspaceMount, ...]

    @classmethod
    def for_roots(cls, writable: tuple[str, ...], read_only: tuple[str, ...]) -> "MountPlan":
        if set(writable) & set(read_only):
            raise ValueError("A mount destination must have one access mode")
        return cls(
            tuple(
                sorted(
                    (
                        WorkspaceMount(path, mode)
                        for paths, mode in ((writable, False), (read_only, True))
                        for path in set(paths)
                    ),
                    key=lambda mount: mount.destination,
                )
            )
        )

    def scope_key(self, policy: SandboxPolicy) -> object:
        """Encode the entire contract, retaining the established revision-based key.

        The revision already fixes read-only destinations and their access mode.
        That exact contract can keep its old identity; any departure must encode
        all destinations and modes, rather than aliasing the established scope.
        """
        recorded_reads = set(policy.read_only_roots) | set(policy.companion_repositories)
        if set(self.read_only_roots) == recorded_reads:
            return self.writable_roots
        return {"mounts": [(m.destination, m.read_only) for m in self.mounts]}

    @property
    def writable_roots(self) -> tuple[str, ...]:
        return tuple(m.destination for m in self.mounts if not m.read_only)

    @property
    def read_only_roots(self) -> tuple[str, ...]:
        return tuple(m.destination for m in self.mounts if m.read_only)
