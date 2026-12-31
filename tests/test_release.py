
"""The release script of CI, against a local origin and a fake `gh`."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the release script runs on Linux")
SCRIPT = Path(__file__).resolve().parents[1] / ".github" / "scripts" / "release.sh"
FAKE_GH = """#!/bin/sh
[ -z "$GH_DOWN" ] || exit 1
case "$2" in
view) test -f "$GH_RELEASES/$3" ;;
create) cat >"$GH_RELEASES/$3" ;;
esac
"""


class Repo:
    def __init__(self, tmp: Path) -> None:
        self.work, self.origin, self.releases, self.output = tmp / "work", tmp / "origin.git", tmp / "releases", tmp / "output"
        gh = tmp / "bin" / "gh"
        for folder in (self.work / "src", self.releases, gh.parent):
            folder.mkdir(parents=True)
        gh.write_text(FAKE_GH)
        gh.chmod(0o755)
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_") and key != "VIRTUAL_ENV"} | {
            "PATH": f"{gh.parent}:{os.environ['PATH']}", "GH_RELEASES": str(self.releases), "GITHUB_OUTPUT": str(self.output),
            "GITHUB_ACTOR": "someone", "GITHUB_ACTOR_ID": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t"}
        self.git("init", "-q", "-b", "main")
        self.git("init", "-q", "--bare", str(self.origin))
        self.git("remote", "add", "origin", str(self.origin))
        (self.work / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "1.0.3"\nrequires-python = ">=3.15"\n')
        subprocess.run(["uv", "lock", "-q"], cwd=self.work, env=self.env, check=True)
        self.push("chore: release v1.0.3", "src/a.py")
        self.git("push", "-q", "origin", "HEAD:refs/tags/v1.0.3")

    def git(self, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=self.work, env=self.env, check=True, capture_output=True, text=True).stdout.strip()

    def push(self, message: str, *files: str) -> str:
        for name in files:
            with (self.work / name).open("a") as file:
                file.write(f"# {message.splitlines()[0]}\n")
        self.git("add", ".")
        self.git("commit", "-q", "-m", message)
        self.git("push", "-q", "origin", "HEAD:refs/heads/main")
        return self.git("rev-parse", "HEAD")

    def release(self, commit: str = "HEAD", ok: bool = True, **env: str) -> str:
        """Run the script on `commit`, as the CI run of that push does. Returns the tag that Homebrew gets."""
        self.output.write_text("")
        self.git("checkout", "-q", "-B", "main", commit)
        done = subprocess.run([SCRIPT], cwd=self.work, env=self.env | env, check=False, capture_output=True, text=True)
        assert (done.returncode == 0) is ok, done.stdout + done.stderr
        return self.output.read_text().strip().removeprefix("tag=")

    def tags(self) -> list[str]:
        return self.git("ls-remote", "--tags", "--refs", str(self.origin)).replace("refs/tags/", "").split()[1::2]


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path)


@pytest.mark.parametrize(("message", "tag"), [
    ("fix: a", "v1.0.4"), ("refactor: features", "v1.0.4"), ("feat: a", "v1.1.0"), ("feat(cli): a", "v1.1.0"),
    ("feat!: a", "v2.0.0"), ("fix(cli)!: a", "v2.0.0"), ("fix: a\n\nBREAKING CHANGE: b", "v2.0.0"),
])
def test_commit_type_sets_the_version(repo: Repo, message: str, tag: str) -> None:
    repo.push(message, "src/a.py")
    assert repo.release() == tag
    assert repo.git("rev-parse", f"{tag}^{{commit}}") == repo.git("ls-remote", str(repo.origin), "refs/heads/main").split()[0]
    assert f'version = "{tag[1:]}"' in repo.git("show", f"{tag}:pyproject.toml")
    assert f'version = "{tag[1:]}"' in repo.git("show", f"{tag}:uv.lock")
    assert message.splitlines()[0] in (repo.releases / tag).read_text()
    assert "chore: release" not in (repo.releases / tag).read_text()


def test_docs_and_ci_only_release_nothing_and_do_not_raise_the_next_version(repo: Repo) -> None:
    repo.push("feat: a new page", "README.md")
    assert repo.release() == ""
    assert repo.tags() == ["v1.0.3"]
    repo.push("fix: a", "src/a.py")
    assert repo.release() == "v1.0.4"


def test_version_set_by_hand_is_released_as_it_is(repo: Repo) -> None:
    subprocess.run(["uv", "version", "-q", "--no-sync", "1.5.0"], cwd=repo.work, env=repo.env, check=True)
    commit = repo.push("chore: release v1.5.0", "src/a.py")
    assert repo.release() == "v1.5.0"
    assert repo.git("rev-parse", "v1.5.0") == commit


def test_of_two_quick_pushes_only_the_newer_releases(repo: Repo) -> None:
    first, second = repo.push("feat: a", "src/a.py"), repo.push("fix: b", "src/a.py")
    assert repo.release(first) == ""
    assert repo.release(second) == "v1.1.0"
    assert repo.release(first) == ""
    assert repo.tags() == ["v1.0.3", "v1.1.0"]


@pytest.mark.parametrize("moved", [True, False])
def test_rejected_push_leaves_no_tag(repo: Repo, moved: bool) -> None:
    commit = repo.push("fix: a", "src/a.py")
    # The hook runs inside the push, after the script looked at the tip of main.
    newer = repo.git("commit-tree", "-p", commit, "-m", "fix: b", f"{commit}^{{tree}}")
    hook = repo.work / ".git" / "hooks" / "pre-push"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\n{f'git push -q --no-verify origin {newer}:refs/heads/main' if moved else 'exit 1'}\n")
    hook.chmod(0o755)
    assert repo.release(ok=moved) == ""
    assert repo.tags() == ["v1.0.3"]


def test_rerun_finishes_a_release_that_stopped_after_the_tag(repo: Repo) -> None:
    commit = repo.push("fix: a", "src/a.py")
    assert repo.release(ok=False, GH_DOWN="1") == ""
    assert repo.tags() == ["v1.0.3", "v1.0.4"]
    assert not list(repo.releases.iterdir())
    for _ in range(2):  # the second rerun finds the release and still gives Homebrew the tag
        assert repo.release(commit) == "v1.0.4"
    assert "fix: a" in (repo.releases / "v1.0.4").read_text()
    assert repo.tags() == ["v1.0.3", "v1.0.4"]
