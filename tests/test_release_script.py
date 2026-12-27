"""scripts/release.sh (#169): status / prepare / publish against a temp repo.

Each test builds a throwaway repo with a bare `origin` and puts a fake `gh` first
on PATH, so nothing reaches GitHub. The fake logs every call and answers the
check-runs query with $GH_CI.
"""
import os
import shlex
import shutil
import signal
import stat
import subprocess
import time
from pathlib import Path

import pytest

from conftest import ROOT

pytestmark = pytest.mark.skipif(os.name == "nt" or not shutil.which("bash"),
                                reason="release.sh is a maintainer bash tool")

SCRIPT = os.path.join(ROOT, "scripts", "release.sh")

FAKE_GH = r"""#!/usr/bin/env python3
import os, sys
args = sys.argv[1:]
with open(os.environ["GH_LOG"], "a") as f:
    f.write(" ".join(args) + "\n")
if args[:1] == ["api"] and "check-runs" in args[1]:
    print(os.environ.get("GH_CI", "success"))
elif args[:2] == ["release", "view"]:
    if "url" in " ".join(args):
        print("https://example.invalid/release")
    else:
        print(os.environ.get("GH_LATEST", ""))
elif args[:2] == ["pr", "create"]:
    if "--body-file" in args and os.environ.get("GH_PR_BODY"):
        idx = args.index("--body-file") + 1
        with open(args[idx]) as bf, open(os.environ["GH_PR_BODY"], "w") as out:
            out.write(bf.read())
    print("https://example.invalid/pull/1")
elif args[:2] == ["release", "create"] and os.environ.get("GH_FAIL_RELEASE"):
    sys.exit("HTTP 401: Bad credentials")
"""

FAKE_UNAME = r"""#!/usr/bin/env python3
import os, sys
if sys.argv[1:] == ["-s"] and os.environ.get("GATE_OS"):
    print(os.environ["GATE_OS"])
else:
    print(os.uname().sysname)
"""

FAKE_GATE_TEST = r"""import os, signal, subprocess, sys, time
if os.environ.get("GATE_SIGINT_FILE"):
    with open(os.environ["GATE_SIGINT_FILE"], "w") as f:
        f.write("ignored" if signal.getsignal(signal.SIGINT) == signal.SIG_IGN else "default")
if os.environ.get("GATE_LOG"):
    with open(os.environ["GATE_LOG"], "w") as f:
        f.write(f"slice={os.environ.get('OKFMEM_TEST_SLICE', '')}\n")
        f.write(f"tmpdir={os.environ.get('TMPDIR', '')}\n")
        f.write(f"cwd={os.getcwd()}\n")
if os.environ.get("GATE_CHILD_PID_FILE"):
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    with open(os.environ["GATE_CHILD_PID_FILE"], "w") as f:
        f.write(str(child.pid))
if os.environ.get("GATE_SLEEP"):
    time.sleep(float(os.environ["GATE_SLEEP"]))
sys.exit(int(os.environ.get("GATE_EXIT", "0")))
"""


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                          text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    for k, v in {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                 "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
                 "GIT_CONFIG_NOSYSTEM": "1", "OKFMEM_RELEASE_REPO": "o/r"}.items():
        monkeypatch.setenv(k, v)
    bare = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    work = tmp_path / "work"
    _git(tmp_path, "init", "-q", "-b", "main", str(work))
    _git(work, "remote", "add", "origin", str(bare))
    (work / "scripts").mkdir()
    shutil.copy(os.path.join(ROOT, "scripts", "check-leaks.py"), work / "scripts")
    (work / "scripts" / "gate_test.py").write_text(FAKE_GATE_TEST)
    (work / "VERSION").write_text("0.2.4\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "chore(release): v0.2.4 — base")
    _git(work, "tag", "-a", "v0.2.4", "-m", "v0.2.4")
    (work / "a.txt").write_text("a\n")
    _git(work, "add", "a.txt")
    _git(work, "commit", "-q", "-m", "feat(x): add a (#1)")
    (work / "b.txt").write_text("b\n")
    _git(work, "add", "b.txt")
    _git(work, "commit", "-q", "-m", "fix(y): fix b (#2)")
    _git(work, "push", "-q", "-u", "origin", "main", "--tags")
    (work / ".git" / "release-mac-gate").write_text(_git(work, "rev-parse", "HEAD") + "\n")

    bindir = tmp_path / "bin"
    bindir.mkdir()
    gh = bindir / "gh"
    gh.write_text(FAKE_GH)
    gh.chmod(gh.stat().st_mode | stat.S_IEXEC)
    uname = bindir / "uname"
    uname.write_text(FAKE_UNAME)
    uname.chmod(uname.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    log = tmp_path / "gh.log"
    log.write_text("")
    monkeypatch.setenv("GH_LOG", str(log))
    notes = tmp_path / "notes.md"
    notes.write_text("- added a (#1)\n- fixed b (#2)\n")
    return {"work": work, "bare": bare, "log": log, "notes": notes, "tmp": tmp_path}


def _ignore_sigint():
    signal.signal(signal.SIGINT, signal.SIG_IGN)


def rel(r, *args, env=None, sigint_ignored=False):
    e = dict(os.environ, **(env or {}))
    return subprocess.run([os.environ.get("RELEASE_TEST_BASH", "bash"), SCRIPT, *args], cwd=r["work"], capture_output=True,
                          text=True, stdin=subprocess.DEVNULL, env=e,
                          preexec_fn=_ignore_sigint if sigint_ignored else None)


def remote_has(r, ref):
    return subprocess.run(["git", "rev-parse", "-q", "--verify", ref], cwd=r["bare"],
                          capture_output=True).returncode == 0


# ---------------------------------------------------------------- status

def test_status_groups_commits_and_suggests_minor(repo):
    head = _git(repo["work"], "rev-parse", "HEAD")
    p = rel(repo, "status")
    assert p.returncode == 0, p.stderr
    assert "VERSION      0.2.4" in p.stdout
    assert "commits      2 since v0.2.4" in p.stdout
    assert "feat:" in p.stdout and "fix:" in p.stdout
    assert "suggested    minor -> 0.3.0" in p.stdout
    assert _git(repo["work"], "rev-parse", "HEAD") == head


def test_status_suggests_major_on_breaking_marker(repo):
    (repo["work"] / "c.txt").write_text("c\n")
    _git(repo["work"], "add", "c.txt")
    _git(repo["work"], "commit", "-q", "-m", "feat(z)!: drop old flag")
    assert "suggested    major -> 1.0.0" in rel(repo, "status").stdout


def test_status_suggests_major_on_breaking_footer_only(repo):
    (repo["work"] / "c.txt").write_text("c\n")
    _git(repo["work"], "add", "c.txt")
    _git(repo["work"], "commit", "-q", "-m", "feat(z): drop --foo",
         "-m", "BREAKING CHANGE: --foo is removed")
    assert "suggested    major -> 1.0.0" in rel(repo, "status").stdout


# ---------------------------------------------------------------- prepare refusals

@pytest.mark.parametrize("setup,needle", [
    ("dirty", "uncommitted changes"),
    ("ahead", "not even with origin/main"),
    ("branch", "not on main"),
    ("red", "is 'failure', not success"),
    ("old", "is not newer than VERSION"),
    ("tag", "tag v0.3.0 already exists"),
    ("empty", "notes file is empty"),
])
def test_prepare_refuses(repo, setup, needle):
    w, env, version = repo["work"], {}, "minor"
    if setup == "dirty":
        (w / "a.txt").write_text("changed\n")
    elif setup == "ahead":
        (w / "d.txt").write_text("d\n")
        _git(w, "add", "d.txt")
        _git(w, "commit", "-q", "-m", "chore: local only")
    elif setup == "branch":
        _git(w, "switch", "-q", "-c", "other")
    elif setup == "red":
        env["GH_CI"] = "failure"
    elif setup == "old":
        version = "0.2.4"
    elif setup == "tag":
        _git(w, "tag", "-a", "v0.3.0", "-m", "x")
    elif setup == "empty":
        repo["notes"].write_text("  \n")
    head = _git(w, "rev-parse", "HEAD")
    p = rel(repo, "prepare", version, "--notes", str(repo["notes"]), "--yes", env=env)
    assert p.returncode == 1
    assert needle in p.stderr, p.stderr
    assert _git(w, "rev-parse", "HEAD") == head
    assert not remote_has(repo, "refs/heads/release/v0.3.0")


# ---------------------------------------------------------------- prepare

def test_prepare_yes_pushes_branch_and_opens_pr(repo):
    p = rel(repo, "prepare", "minor", "--notes", str(repo["notes"]), "--title", "a and b",
            "--yes")
    assert p.returncode == 0, p.stderr
    w = repo["work"]
    assert (w / "VERSION").read_text() == "0.3.0\n"
    assert _git(w, "rev-parse", "--abbrev-ref", "HEAD") == "release/v0.3.0"
    msg = _git(w, "log", "-1", "--format=%B")
    assert msg == "chore(release): v0.3.0 — a and b"
    assert "Co-Authored-By" not in msg
    assert remote_has(repo, "refs/heads/release/v0.3.0")
    log = repo["log"].read_text()
    assert "pr create --repo o/r --base main --head release/v0.3.0" in log
    assert f"--body-file {repo['notes']}" in log


def test_prepare_without_terminal_or_yes_does_not_push(repo):
    p = rel(repo, "prepare", "0.3.0", "--notes", str(repo["notes"]))
    assert p.returncode == 0, p.stderr
    assert "not pushed" in p.stdout and "git push -u origin release/v0.3.0" in p.stdout
    assert not remote_has(repo, "refs/heads/release/v0.3.0")
    assert "pr create" not in repo["log"].read_text()


def test_prepare_dry_run_writes_nothing(repo):
    head = _git(repo["work"], "rev-parse", "HEAD")
    p = rel(repo, "prepare", "minor", "--notes", str(repo["notes"]), "--dry-run")
    assert p.returncode == 0, p.stderr
    assert "+ git switch -c release/v0.3.0" in p.stdout
    assert "+ git push" in p.stdout and "+ gh pr create" in p.stdout
    assert _git(repo["work"], "rev-parse", "HEAD") == head
    assert (repo["work"] / "VERSION").read_text() == "0.2.4\n"
    assert not remote_has(repo, "refs/heads/release/v0.3.0")
    assert "pr create" not in repo["log"].read_text()


# ---------------------------------------------------------------- publish

def _merge_release(repo, version="0.3.0", title="a and b", after=True):
    """Simulate the merged release PR on origin/main, plus a later commit."""
    w = repo["work"]
    (w / "VERSION").write_text(version + "\n")
    _git(w, "commit", "-q", "-am", f"chore(release): v{version} — {title} (#9)")
    vsha = _git(w, "rev-parse", "HEAD")
    if after:
        (w / "e.txt").write_text("e\n")
        _git(w, "add", "e.txt")
        _git(w, "commit", "-q", "-m", "docs: later commit")
    _git(w, "push", "-q", "origin", "main")
    return vsha


def test_publish_tags_the_version_commit_and_creates_release(repo):
    vsha = _merge_release(repo)
    p = rel(repo, "publish", "0.3.0", "--notes", str(repo["notes"]), "--yes",
            env={"GH_LATEST": "v0.3.0"})
    assert p.returncode == 0, p.stderr
    tagged = subprocess.run(["git", "rev-parse", "v0.3.0^{commit}"], cwd=repo["bare"],
                            capture_output=True, text=True).stdout.strip()
    assert tagged == vsha
    log = repo["log"].read_text()
    assert "release create v0.3.0 --repo o/r --verify-tag --title v0.3.0 — a and b --notes-file" in log


def test_publish_failed_release_prints_only_the_owed_command(repo):
    _merge_release(repo)
    p = rel(repo, "publish", "0.3.0", "--notes", str(repo["notes"]), "--yes",
            env={"GH_FAIL_RELEASE": "1"})
    assert p.returncode == 1
    assert "stopped at step 3 of 3" in p.stderr
    assert "gh release create v0.3.0 --repo o/r --verify-tag" in p.stderr
    assert "git tag -a" not in p.stderr and "git push" not in p.stderr
    assert remote_has(repo, "refs/tags/v0.3.0")


def test_publish_without_terminal_or_yes_prints_every_step(repo):
    _merge_release(repo)
    p = rel(repo, "publish", "0.3.0", "--notes", str(repo["notes"]))
    assert p.returncode == 0, p.stderr
    assert "not published" in p.stdout
    assert "git tag -a v0.3.0" in p.stdout and "git push origin v0.3.0" in p.stdout
    assert "gh release create v0.3.0" in p.stdout
    assert not remote_has(repo, "refs/tags/v0.3.0")
    assert "release create" not in repo["log"].read_text()


def test_publish_refuses_before_merge(repo):
    p = rel(repo, "publish", "0.3.0", "--notes", str(repo["notes"]), "--yes")
    assert p.returncode == 1
    assert "VERSION is 0.2.4, not 0.3.0" in p.stderr


def test_publish_refuses_existing_tag(repo):
    _merge_release(repo)
    _git(repo["work"], "tag", "-a", "v0.3.0", "-m", "x")
    p = rel(repo, "publish", "0.3.0", "--notes", str(repo["notes"]), "--yes")
    assert p.returncode == 1 and "already exists" in p.stderr


def test_publish_refuses_red_ci(repo):
    _merge_release(repo)
    p = rel(repo, "publish", "0.3.0", "--notes", str(repo["notes"]), "--yes",
            env={"GH_CI": "missing"})
    assert p.returncode == 1 and "is 'missing', not success" in p.stderr
    assert not remote_has(repo, "refs/tags/v0.3.0")


def test_publish_dry_run_writes_nothing(repo):
    _merge_release(repo)
    p = rel(repo, "publish", "0.3.0", "--notes", str(repo["notes"]), "--dry-run")
    assert p.returncode == 0, p.stderr
    assert "+ git tag -a v0.3.0" in p.stdout and "+ gh release create v0.3.0" in p.stdout
    assert subprocess.run(["git", "rev-parse", "-q", "--verify", "refs/tags/v0.3.0"],
                          cwd=repo["work"]).returncode != 0
    assert not remote_has(repo, "refs/tags/v0.3.0")
    assert "release create" not in repo["log"].read_text()


# ---------------------------------------------------------------- gate & mac gate enforcement

def _gate_record(work):
    return work / _git(work, "rev-parse", "--git-path", "release-mac-gate")


def test_gate_refuses_non_macos(repo):
    p = rel(repo, "gate", env={"GATE_OS": "Linux"})
    assert p.returncode == 1
    assert "macOS" in p.stderr


def test_gate_pass_records_commit_and_keeps_status_clean(repo):
    record = _gate_record(repo["work"])
    record.unlink()
    gate_log = repo["tmp"] / "gate.log"
    p = rel(repo, "gate", env={"GATE_OS": "Darwin", "GATE_LOG": str(gate_log)})
    assert p.returncode == 0, p.stderr
    head = _git(repo["work"], "rev-parse", "origin/main")
    assert record.read_text().strip() == head
    assert _git(repo["work"], "status", "--porcelain") == ""
    assert len(_git(repo["work"], "worktree", "list", "--porcelain").split("worktree ")) == 2
    logged = dict(line.split("=", 1) for line in gate_log.read_text().strip().splitlines())
    assert logged["slice"] == "full"
    assert " " in logged["tmpdir"]
    assert " " in logged["cwd"]


def test_gate_failure_exits_nonzero_and_leaves_no_record(repo):
    record = _gate_record(repo["work"])
    assert record.exists()
    p = rel(repo, "gate", env={"GATE_OS": "Darwin", "GATE_EXIT": "2"})
    assert p.returncode == 2
    assert not record.exists()
    assert len(_git(repo["work"], "worktree", "list", "--porcelain").split("worktree ")) == 2


@pytest.mark.parametrize("sigint_ignored", [False, True])
def test_gate_suite_does_not_inherit_ignored_sigint(repo, sigint_ignored):
    sigint_file = repo["tmp"] / "sigint.txt"
    p = rel(repo, "gate", env={"GATE_OS": "Darwin", "GATE_SIGINT_FILE": str(sigint_file)}, sigint_ignored=sigint_ignored)
    assert p.returncode == 0, p.stderr
    assert sigint_file.read_text() == "default"


def test_gate_interrupt_removes_worktree_and_preserves_others(repo):
    record = _gate_record(repo["work"])
    record.unlink()
    other_wt = repo["tmp"] / "other-wt"
    _git(repo["work"], "worktree", "add", "-q", str(other_wt), "-b", "other-branch")
    gate_log = repo["tmp"] / "gate.log"
    child_pid_file = repo["tmp"] / "gate-child.pid"
    e = dict(os.environ, GATE_OS="Darwin", GATE_SLEEP="30", GATE_LOG=str(gate_log),
             GATE_CHILD_PID_FILE=str(child_pid_file))
    proc = subprocess.Popen(
        [os.environ.get("RELEASE_TEST_BASH", "bash"), SCRIPT, "gate"],
        cwd=repo["work"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL, text=True, env=e,
    )
    grandchild_pid = None
    try:
        for _ in range(100):
            if gate_log.exists() and "cwd=" in gate_log.read_text() and child_pid_file.exists() and child_pid_file.read_text().strip():
                grandchild_pid = int(child_pid_file.read_text().strip())
                break
            time.sleep(0.05)
        else:
            pytest.fail("gate_test.py did not start in time")
        proc.send_signal(signal.SIGINT)
        proc.wait(timeout=10)
        for _ in range(40):
            try:
                os.kill(grandchild_pid, 0)
                time.sleep(0.05)
            except ProcessLookupError:
                break
        else:
            os.kill(grandchild_pid, signal.SIGKILL)
            pytest.fail("grandchild process survived gate interrupt")
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        if grandchild_pid is not None:
            try:
                os.kill(grandchild_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    assert proc.returncode != 0
    assert not record.exists()
    wt_list = _git(repo["work"], "worktree", "list")
    assert str(other_wt) in wt_list
    assert other_wt.exists()
    assert len(_git(repo["work"], "worktree", "list", "--porcelain").split("worktree ")) == 3


@pytest.mark.parametrize("mode", ["missing", "stale"])
def test_prepare_refuses_missing_or_stale_mac_gate(repo, mode):
    record = _gate_record(repo["work"])
    if mode == "missing":
        record.unlink()
    else:
        record.write_text("0" * 40 + "\n")
    for flag in ("--yes", "--dry-run"):
        p = rel(repo, "prepare", "minor", "--notes", str(repo["notes"]), flag)
        assert p.returncode == 1
        assert "scripts/release.sh gate" in p.stderr


def test_prepare_skip_mac_gate(repo):
    record = _gate_record(repo["work"])
    record.unlink()
    pr_body = repo["tmp"] / "pr-body.md"
    p = rel(repo, "prepare", "minor", "--notes", str(repo["notes"]),
            "--skip-mac-gate", "hotfix for linux", "--yes",
            env={"GH_PR_BODY": str(pr_body), "TMPDIR": str(repo["tmp"])})
    assert p.returncode == 0, p.stderr
    assert "hotfix for linux" in p.stdout
    assert "hotfix for linux" in pr_body.read_text()


def test_gate_dry_run_prints_steps_and_preserves_record(repo):
    record = _gate_record(repo["work"])
    original_record = record.read_text()
    gate_log = repo["tmp"] / "gate.log"
    p = rel(repo, "gate", "--dry-run",
            env={"GATE_OS": "Darwin", "GATE_LOG": str(gate_log)})
    assert p.returncode == 0, p.stderr
    assert "git fetch" in p.stdout
    assert "git worktree add" in p.stdout
    assert "scripts/gate_test.py" in p.stdout
    assert not gate_log.exists()
    assert record.read_text() == original_record


def _extract_body_file(stdout: str) -> Path:
    for line in stdout.splitlines():
        if "--body-file" in line:
            words = shlex.split(line.lstrip().removeprefix("+").lstrip())
            return Path(words[words.index("--body-file") + 1])
    raise AssertionError(f"--body-file not found in:\n{stdout}")


@pytest.mark.parametrize("tmp_subdir", ["plain", "with space"])
def test_prepare_skip_mac_gate_dry_run_and_hand_finish_use_combined_body(repo, tmp_subdir):
    record = _gate_record(repo["work"])
    record.unlink()
    tmpdir = repo["tmp"] / tmp_subdir
    tmpdir.mkdir()
    dry = rel(repo, "prepare", "minor", "--notes", str(repo["notes"]),
              "--skip-mac-gate", "hotfix for linux", "--dry-run",
              env={"TMPDIR": str(tmpdir)})
    assert dry.returncode == 0, dry.stderr
    dry_body = _extract_body_file(dry.stdout)
    assert dry_body.parent == tmpdir
    assert dry_body.name.startswith("okfmem-pr-body-v0.3.0.")
    assert not dry_body.exists()

    hand = rel(repo, "prepare", "minor", "--notes", str(repo["notes"]),
               "--skip-mac-gate", "hotfix for linux",
               env={"TMPDIR": str(tmpdir)})
    assert hand.returncode == 0, hand.stderr
    hand_body = _extract_body_file(hand.stdout)
    assert hand_body.parent == tmpdir
    assert hand_body.name.startswith("okfmem-pr-body-v0.3.0.")
    assert hand_body != dry_body
    assert "hotfix for linux" in hand_body.read_text()


@pytest.mark.parametrize("reason", ["", "   "])
def test_prepare_skip_mac_gate_empty_refused(repo, reason):
    _gate_record(repo["work"]).unlink()
    p = rel(repo, "prepare", "minor", "--notes", str(repo["notes"]),
            "--skip-mac-gate", reason, "--yes")
    assert p.returncode == 1
    assert "non-empty reason" in p.stderr
