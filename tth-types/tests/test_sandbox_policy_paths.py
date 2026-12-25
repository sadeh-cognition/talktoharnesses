import pytest
from pydantic import ValidationError

from tth_types.sandbox import SandboxPolicy


@pytest.mark.parametrize("path", ["/repo", "/srv/a b/repo", r"C:\Users\me\repo"])
def test_a_project_root_is_a_directory_of_a_posix_or_a_windows_host(path: str) -> None:
    policy = SandboxPolicy(project_root=path, read_only_roots=(path,))

    assert policy.project_root == path
    assert policy.read_only_roots == (path,)


@pytest.mark.parametrize(
    "path", ["", "repo", "/", "/repo/../etc", "C:", "C:\\", r"C:repo", r"C:\repo\..\x", r"\repo"]
)
def test_a_relative_directory_or_a_whole_disk_is_refused(path: str) -> None:
    with pytest.raises(ValidationError, match="absolute directory below root"):
        SandboxPolicy(project_root=path)
