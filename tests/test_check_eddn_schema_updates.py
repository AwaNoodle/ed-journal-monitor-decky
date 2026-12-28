"""Covers scripts/check-eddn-schema-updates.sh using local git remotes.

The tests exercise real clone, ancestry, and diff behaviour without network
access. A fake `gh` records issue operations so publishing stays deterministic.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "check-eddn-schema-updates.sh"
GIT = shutil.which("git")
BASH = shutil.which("bash")

GIT_ENV = {
    "GIT_AUTHOR_NAME": "Test Author",
    "GIT_AUTHOR_EMAIL": "author@example.com",
    "GIT_COMMITTER_NAME": "Test Committer",
    "GIT_COMMITTER_EMAIL": "committer@example.com",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}


def run_process(args, *, cwd, env=None):
    return subprocess.run(  # noqa: S603
        [str(arg) for arg in args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def git(*args, cwd):
    result = run_process([GIT, *args], cwd=cwd, env={**os.environ, **GIT_ENV})
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def write_file(root, relative, content):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def commit_file(work, relative, content, message):
    write_file(work, relative, content)
    git("add", relative, cwd=work)
    git("commit", "-m", message, cwd=work)
    git("push", "origin", "live", cwd=work)
    return git("rev-parse", "HEAD", cwd=work)


@pytest.fixture
def upstream(tmp_path):
    remote = tmp_path / "remote.git"
    work = tmp_path / "work"
    work.mkdir()
    git("init", "--bare", str(remote), cwd=tmp_path)
    git("init", cwd=work)
    git("checkout", "-b", "live", cwd=work)
    write_file(work, "schemas/commodity-v3.0.json", '{"message": {"type": "object"}}\n')
    write_file(work, "schemas/commodity-README.md", "Baseline README\n")
    write_file(work, "docs/Developers.md", "Baseline guide\n")
    write_file(work, "docs/other.md", "Unrelated guide\n")
    git("add", ".", cwd=work)
    git("commit", "-m", "Baseline schemas", cwd=work)
    baseline = git("rev-parse", "HEAD", cwd=work)
    git("remote", "add", "origin", str(remote), cwd=work)
    git("push", "-u", "origin", "live", cwd=work)
    return {"remote": remote, "work": work, "baseline": baseline}


@pytest.fixture
def fake_gh(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "gh.log"
    executable = bin_dir / "gh"
    executable.write_text(
        "#!/usr/bin/env bash\n"
        "printf '%s\\n' \"$*\" >> \"$GH_LOG\"\n"
        "if [ \"${1:-} ${2:-}\" = \"issue list\" ]; then\n"
        "  printf '%s' \"${GH_LIST_OUTPUT:-}\"\n"
        "fi\n",
        encoding="utf-8",
    )
    executable.chmod(0o755)
    return {"bin": bin_dir, "log": log}


def run_audit(tmp_path, upstream, *, baseline=None, publish=False, env_extra=None):
    schema_versions = tmp_path / "schema-versions.md"
    recorded = upstream["baseline"] if baseline is None else baseline
    schema_versions.write_text(
        "# Schema Versions\n\n"
        f"- **Last audited commit**: `{recorded[:7]}` (\"Baseline\")\n",
        encoding="utf-8",
    )
    report = tmp_path / "report.md"
    marker = tmp_path / "changes.txt"
    env = os.environ.copy()
    env.pop("GITHUB_STEP_SUMMARY", None)
    env.update(
        {
            "EDDN_REPOSITORY": upstream["remote"].as_uri(),
            "EDDN_BRANCH": "live",
            **(env_extra or {}),
        },
    )
    args = [BASH, str(SCRIPT)]
    if publish:
        args.append("--publish")
    args.extend([str(schema_versions), str(report), str(marker)])
    result = run_process(args, cwd=tmp_path, env=env)
    return result, report, marker


def publishing_env(fake_gh, *, existing=""):
    return {
        "PATH": f"{fake_gh['bin']}{os.pathsep}{os.environ['PATH']}",
        "GH_LOG": str(fake_gh["log"]),
        "GH_LIST_OUTPUT": existing,
        "GH_TOKEN": "test-token",
        "GITHUB_REPOSITORY": "owner/repo",
    }


def test_no_changes_at_baseline(tmp_path, upstream):
    result, report, marker = run_audit(tmp_path, upstream)

    assert result.returncode == 0, result.stderr
    assert "No relevant changes" in report.read_text(encoding="utf-8")
    assert not marker.exists()


def test_unrelated_changes_do_not_create_an_issue(tmp_path, upstream, fake_gh):
    commit_file(upstream["work"], "docs/other.md", "Updated unrelated guide\n", "Update other docs")

    result, report, marker = run_audit(
        tmp_path,
        upstream,
        publish=True,
        env_extra=publishing_env(fake_gh),
    )

    assert result.returncode == 0, result.stderr
    assert "No relevant changes" in report.read_text(encoding="utf-8")
    assert not marker.exists()
    assert not fake_gh["log"].exists()


@pytest.mark.parametrize(
    "path",
    [
        "schemas/commodity-v3.0.json",
        "schemas/commodity-README.md",
        "docs/Developers.md",
    ],
)
def test_relevant_changes_produce_a_diff_report(tmp_path, upstream, path):
    message = f"Update {path}"
    commit_file(upstream["work"], path, f"Updated {path}\n", message)

    result, report, marker = run_audit(tmp_path, upstream)

    assert result.returncode == 0, result.stderr
    assert marker.exists()
    content = report.read_text(encoding="utf-8")
    assert message in content
    assert f"### `{path}`" in content
    assert f"+Updated {path}" in content


def test_shallow_clone_fetches_the_recorded_baseline(tmp_path, upstream):
    commit_file(upstream["work"], "schemas/commodity-v3.0.json", "Updated schema\n", "Update schema")

    result, report, marker = run_audit(tmp_path, upstream, env_extra={"EDDN_CLONE_DEPTH": "1"})

    assert result.returncode == 0, result.stderr
    assert marker.exists()
    assert "Update schema" in report.read_text(encoding="utf-8")


def test_unrelated_baseline_fails(tmp_path, upstream):
    other = tmp_path / "other"
    other.mkdir()
    git("init", cwd=other)
    write_file(other, "README.md", "Other repository\n")
    git("add", ".", cwd=other)
    git("commit", "-m", "Unrelated baseline", cwd=other)
    other_baseline = git("rev-parse", "HEAD", cwd=other)

    result, _, _ = run_audit(tmp_path, upstream, baseline=other_baseline)

    assert result.returncode == 1
    assert "is not an ancestor" in result.stderr


@pytest.mark.parametrize("baseline", ["", "not-a-sha"])
def test_invalid_baseline_fails_before_cloning(tmp_path, upstream, baseline):
    result, _, _ = run_audit(tmp_path, upstream, baseline=baseline)

    assert result.returncode == 2
    assert "no valid last audited commit" in result.stderr


def test_publish_creates_a_tracking_issue(tmp_path, upstream, fake_gh):
    commit_file(upstream["work"], "schemas/commodity-v3.0.json", "Updated schema\n", "Update schema")

    result, _, marker = run_audit(
        tmp_path,
        upstream,
        publish=True,
        env_extra=publishing_env(fake_gh),
    )

    assert result.returncode == 0, result.stderr
    assert marker.exists()
    calls = fake_gh["log"].read_text(encoding="utf-8")
    assert "issue create" in calls
    assert "--title EDDN schema updates detected" in calls


def test_publish_updates_the_existing_tracking_issue(tmp_path, upstream, fake_gh):
    commit_file(upstream["work"], "schemas/commodity-v3.0.json", "Updated schema\n", "Update schema")

    result, _, _ = run_audit(
        tmp_path,
        upstream,
        publish=True,
        env_extra=publishing_env(fake_gh, existing="42\n"),
    )

    assert result.returncode == 0, result.stderr
    calls = fake_gh["log"].read_text(encoding="utf-8")
    assert "issue edit 42" in calls
    assert "issue create" not in calls
