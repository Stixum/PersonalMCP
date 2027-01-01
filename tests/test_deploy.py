"""
Runs deploy.sh against fake aws/curl/pip/zip executables.

Safety: deploy.sh prepends Homebrew to PATH, which would put the real aws CLI ahead
of the fake one. The harness strips that line from a temp copy and runs with a PATH
that has no real aws or curl, and asserts both before executing anything.
"""
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent

FAKE_AWS = r"""#!/bin/bash
echo "aws $*" >> "$CALL_LOG"
if [ -n "$FAKE_FAIL" ] && [[ "$*" == *"$FAKE_FAIL"* ]]; then
  echo "AWS said no" >&2
  exit 254
fi
case "$*" in
  *"get-policy"*)
    echo "$FAKE_POLICY" ;;
  *"get-function-configuration"*"StateReason"*)
    echo "$FAKE_STATE_REASON" ;;
  *"get-function-configuration"*"State"*)
    # Walks FAKE_STATES one read at a time, then repeats the last entry.
    n=$(cat "$STATE_COUNTER" 2>/dev/null || echo 0)
    echo $((n + 1)) > "$STATE_COUNTER"
    IFS=',' read -ra states <<< "$FAKE_STATES"
    last=$(( ${#states[@]} - 1 ))
    [ "$n" -gt "$last" ] && n=$last
    echo "${states[$n]}" ;;
  *"publish-version"*) echo "7" ;;
  *"get-alias"*) echo "${FAKE_LIVE:-6}" ;;
  *"get-function-url-config"*) echo "https://fake.invalid/" ;;
  *"list-aliases"*) echo "${FAKE_ALIASES:-7}" ;;
  *"list-versions-by-function"*) echo "${FAKE_VERSIONS:-4 5 6 7}" | tr ' ' '\t' ;;
  *) echo "ok" ;;
esac
"""

GOOD_POLICY = (
    '{"Statement":[{"Sid":"FunctionURLAllowInvokeAction","Effect":"Allow","Principal":"*",'
    '"Action":"lambda:InvokeFunction","Resource":"x",'
    '"Condition":{"Bool":{"lambda:InvokedViaFunctionUrl":"true"}}}]}'
)
OPEN_POLICY = (
    '{"Statement":[{"Sid":"AllowPublicInvoke","Effect":"Allow","Principal":"*",'
    '"Action":"lambda:InvokeFunction","Resource":"x"}]}'
)
URL_ONLY_POLICY = (
    '{"Statement":[{"Sid":"FunctionURLAllowPublicAccess","Effect":"Allow","Principal":"*",'
    '"Action":"lambda:InvokeFunctionUrl","Resource":"x",'
    '"Condition":{"StringEquals":{"lambda:FunctionUrlAuthType":"NONE"}}}]}'
)

FAKE_CURL = r"""#!/bin/bash
echo "curl $*" >> "$CALL_LOG"
# Until the alias moves, the version that was live before the deploy answers.
if ! grep -q update-alias "$CALL_LOG"; then
  IFS=',' read -ra before <<< "${FAKE_HTTP_BEFORE:-401}"
  n=$(grep -c '^curl ' "$CALL_LOG")
  FAKE_HTTP="${before[$((n - 1))]:-${before[0]}}"
fi
if [ "$FAKE_HTTP" = "timeout" ]; then
  # Real curl prints the -w output and exits 28 when --max-time expires.
  printf '000'
  exit 28
fi
printf '%s' "$FAKE_HTTP"
"""

FAKE_PYTHON = '#!/bin/bash\necho "python $*" >> "$CALL_LOG"\nmkdir -p package\n[ -z "$EDIT_DURING_BUILD" ] || echo edited > "$EDIT_DURING_BUILD"\n'
FAKE_ZIP = '#!/bin/bash\necho "zip $(echo *)" >> "$CALL_LOG"\necho "code $(cat server.py)" >> "$CALL_LOG"\ntouch ../function.zip\n'
FAKE_SLEEP = '#!/bin/bash\necho "sleep $*" >> "$CALL_LOG"\n'


def _write_executable(path, content):
    path.write_text(content)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _git(cwd, *args):
    env = {
        "PATH": "/usr/bin:/bin", "HOME": str(cwd), "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t.invalid",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t.invalid",
    }
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def run_deploy(tmp_path):
    """
    Returns run(states, http) -> (CompletedProcess, list of logged calls).

    The script runs in a real git repo, run.work, whose origin is a folder next to it.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, content in {
        "aws": FAKE_AWS,
        "curl": FAKE_CURL,
        "python3.13": FAKE_PYTHON,
        "zip": FAKE_ZIP,
        "sleep": FAKE_SLEEP,
    }.items():
        _write_executable(bin_dir / name, content)

    work = tmp_path / "work"
    work.mkdir()
    (work / "server.py").write_text("from main")
    (work / "auth.py").write_text("")
    (work / "requirements.txt").write_text("")

    lines = (REPO / "deploy.sh").read_text().splitlines(keepends=True)
    kept = [line for line in lines if not line.startswith("export PATH=")]
    assert len(lines) - len(kept) == 1, "expected to strip exactly one PATH export"
    script = work / "deploy.sh"
    script.write_text("".join(kept))
    (work / ".gitignore").write_text("package/\nfunction.zip\n")
    _git(tmp_path, "init", "--quiet", "--bare", "--initial-branch=main", "origin.git")
    _git(work, "init", "--quiet", "--initial-branch=main")
    _git(work, "add", ".")
    _git(work, "commit", "--quiet", "-m", "first")
    _git(work, "remote", "add", "origin", str(tmp_path / "origin.git"))
    _git(work, "push", "--quiet", "-u", "origin", "main")

    path = f"{bin_dir}:/usr/bin:/bin"
    assert shutil.which("aws", path=path) == str(bin_dir / "aws")
    assert shutil.which("curl", path=path) == str(bin_dir / "curl")

    call_log = tmp_path / "calls.log"

    def run(states, http="401", reason="import failed: no module named x", policy=GOOD_POLICY,
            args=(), cwd=None, **more_env):
        env = {
            "PATH": path,
            "AWS_PROFILE": "fake-test-profile",
            "AWS_CONFIG_FILE": os.devnull,
            "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
            "CALL_LOG": str(call_log),
            "STATE_COUNTER": str(tmp_path / "state_counter"),
            "FAKE_STATES": ",".join(states),
            "FAKE_STATE_REASON": reason,
            "FAKE_HTTP": http,
            "FAKE_POLICY": policy,
            "HOME": str(tmp_path),
            **more_env,
        }
        result = subprocess.run(
            ["/bin/bash", str(script), *args],
            cwd=cwd or work,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        calls = call_log.read_text().splitlines() if call_log.exists() else []
        return result, calls

    run.work = work
    return run


def _index_of(calls, needle):
    return next(i for i, call in enumerate(calls) if needle in call)


def _last_index_of(calls, needle):
    return max(i for i, call in enumerate(calls) if needle in call)


def _called(calls, needle):
    return any(needle in call for call in calls)


def test_alias_moves_only_after_version_is_active(run_deploy):
    result, calls = run_deploy(["Pending", "Pending", "Active"])
    assert result.returncode == 0, result.stdout + result.stderr
    assert "✓ Deployed" in result.stdout
    state_reads = [c for c in calls if "get-function-configuration" in c and "State" in c]
    assert len(state_reads) == 3
    assert all("--qualifier 7" in c for c in state_reads)
    assert _last_index_of(calls, "get-function-configuration") < _index_of(calls, "update-alias")


def test_verified_deploy_prunes_all_but_new_and_rollback(run_deploy):
    _, calls = run_deploy(["Active"])
    deleted = [c.split("--qualifier ")[1] for c in calls if "delete-function" in c]
    assert deleted == ["4", "5"]


def test_failed_version_stops_before_alias_and_reports_reason(run_deploy):
    result, calls = run_deploy(["Pending", "Failed"], reason="No module named mcp.server.fastmcp")
    assert result.returncode != 0
    assert not _called(calls, "update-alias")
    assert not _called(calls, "delete-function")
    assert "No module named mcp.server.fastmcp" in result.stderr
    assert "✓ Deployed" not in result.stdout


def test_version_stuck_pending_stops_before_alias(run_deploy):
    result, calls = run_deploy(["Pending"])
    assert result.returncode != 0
    assert not _called(calls, "update-alias")
    assert "✓ Deployed" not in result.stdout
    assert "Pending" in result.stderr


@pytest.mark.parametrize("http", ["504", "timeout"])
def test_failed_url_check_exits_nonzero_and_gives_rollback(run_deploy, http):
    """A curl timeout must count as a failed attempt, not abort silently under set -e."""
    result, calls = run_deploy(["Active"], http=http)
    assert result.returncode != 0
    assert "✓ Deployed" not in result.stdout
    assert not _called(calls, "delete-function")
    assert len([c for c in calls if c.startswith("curl ")]) == 1 + 12
    assert "--function-version 6" in result.stderr


def test_published_version_state_is_read_with_expected_query(run_deploy):
    """Guards the fake against drift: the script must ask for State, not OptimizationStatus."""
    _, calls = run_deploy(["Active"])
    assert not _called(calls, "OptimizationStatus")


def test_unconditioned_public_invoke_grant_blocks_deploy(run_deploy):
    """Finding A1: Invoke for "*" without lambda:InvokedViaFunctionUrl bypasses the URL."""
    result, calls = run_deploy(["Active"], policy=OPEN_POLICY)
    assert result.returncode != 0
    assert "AllowPublicInvoke" in result.stderr
    assert not _called(calls, "update-function-code")
    assert not _called(calls, "add-permission")


def test_missing_invoke_grant_is_added_conditioned_on_function_and_alias(run_deploy):
    result, calls = run_deploy(["Active"], policy=URL_ONLY_POLICY)
    assert result.returncode == 0, result.stdout + result.stderr
    adds = [c for c in calls if "add-permission" in c]
    assert len(adds) == 2
    assert all("--invoked-via-function-url" in c and "--action lambda:InvokeFunction" in c for c in adds)
    assert sum("--qualifier live" in c for c in adds) == 1
    assert _last_index_of(calls, "add-permission") < _index_of(calls, "update-function-code")


def test_conditioned_invoke_grant_is_left_alone(run_deploy):
    result, calls = run_deploy(["Active"])
    assert result.returncode == 0, result.stdout + result.stderr
    assert sum("get-policy" in c for c in calls) == 2
    assert not _called(calls, "add-permission")


# --- what gets deployed ---------------------------------------------------------------

def _assert_refused(result, calls, message):
    assert result.returncode != 0
    assert message in result.stderr
    assert "Nothing was deployed" in result.stderr
    assert not any(c.startswith(("aws ", "python ", "zip ")) for c in calls)


@pytest.mark.parametrize("name", ["server.py", "new.py"])
def test_uncommitted_code_is_not_deployed(run_deploy, name):
    (run_deploy.work / name).write_text("changed")
    result, calls = run_deploy(["Active"])
    _assert_refused(result, calls, "uncommitted changes")
    assert name in result.stderr


def test_unpushed_code_is_not_deployed(run_deploy):
    (run_deploy.work / "server.py").write_text("changed")
    _git(run_deploy.work, "commit", "--quiet", "-am", "not pushed")
    _assert_refused(*run_deploy(["Active"]), "not the same commit as main on GitHub")


def test_out_of_date_code_is_not_deployed(run_deploy, tmp_path):
    """Someone else pushed, and this copy has not fetched since."""
    _git(tmp_path, "clone", "--quiet", "origin.git", "other")
    (tmp_path / "other" / "server.py").write_text("newer")
    _git(tmp_path / "other", "commit", "--quiet", "-am", "newer")
    _git(tmp_path / "other", "push", "--quiet", "origin", "HEAD:main")
    _assert_refused(*run_deploy(["Active"]), "not the same commit as main on GitHub")


def test_nothing_is_deployed_if_github_cannot_be_reached(run_deploy):
    _git(run_deploy.work, "remote", "set-url", "origin", str(run_deploy.work / "missing.git"))
    _assert_refused(*run_deploy(["Active"]), "Could not fetch main")


def test_nothing_is_deployed_from_a_folder_without_git(run_deploy):
    shutil.rmtree(run_deploy.work / ".git")
    _assert_refused(*run_deploy(["Active"]), "git status failed")


def test_it_deploys_its_own_folder_wherever_it_is_started(run_deploy, tmp_path):
    result, calls = run_deploy(["Active"], cwd=tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _called(calls, "code from main")
    assert _called(calls, "--zip-file fileb://function.zip")


def test_an_edit_during_the_build_is_not_deployed(run_deploy):
    result, calls = run_deploy(
        ["Active"], EDIT_DURING_BUILD=str(run_deploy.work / "server.py"))
    assert result.returncode == 0, result.stdout + result.stderr
    assert (run_deploy.work / "server.py").read_text() == "edited\n"
    assert _called(calls, "code from main")


def test_an_edit_hidden_from_git_status_is_not_deployed(run_deploy):
    _git(run_deploy.work, "update-index", "--assume-unchanged", "server.py")
    (run_deploy.work / "server.py").write_text("hidden")
    _, calls = run_deploy(["Active"])
    assert _called(calls, "code from main")


def test_a_tag_named_main_is_not_taken_for_the_branch(run_deploy):
    (run_deploy.work / "server.py").write_text("changed")
    _git(run_deploy.work, "commit", "--quiet", "-am", "only on a tag")
    _git(run_deploy.work, "tag", "main")
    _git(run_deploy.work, "push", "--quiet", "origin", "refs/tags/main")
    _assert_refused(*run_deploy(["Active"]), "not the same commit as main on GitHub")


def test_the_temporary_build_folder_is_removed(run_deploy, tmp_path):
    (tmp_path / "tmp").mkdir()
    for states in (["Active"], ["Failed"]):
        run_deploy(states, TMPDIR=str(tmp_path / "tmp"))
        assert list((tmp_path / "tmp").iterdir()) == []


def test_the_version_says_which_commit_it_is(run_deploy):
    _, calls = run_deploy(["Active"])
    commit = _git(run_deploy.work, "rev-parse", "--short", "HEAD")
    assert commit in next(c for c in calls if "publish-version" in c)


@pytest.mark.parametrize("args", [[], ["--build-only"]])
def test_the_package_is_built_fresh_for_lambda(run_deploy, args):
    (run_deploy.work / "package").mkdir()
    (run_deploy.work / "package" / "left-over.py").write_text("")
    _, calls = run_deploy(["Active"], args=args)
    assert next(c for c in calls if c.startswith("zip ")) == "zip auth.py server.py"
    pip = next(c for c in calls if c.startswith("python "))
    assert "-r requirements.txt" in pip and "--only-binary=:all:" in pip
    assert "--platform manylinux2014_aarch64" in pip


def test_build_only_needs_no_aws_and_no_clean_repo(run_deploy):
    """Used on GitHub to test the package that would ship."""
    (run_deploy.work / "new.py").write_text("")
    result, calls = run_deploy(["Active"], args=["--build-only"], AWS_PROFILE="")
    assert result.returncode == 0, result.stdout + result.stderr
    assert _called(calls, "zip auth.py server.py")
    assert not _called(calls, "aws ") and not _called(calls, "curl ")
    assert "Deployed" not in result.stdout


def test_an_unknown_option_does_not_deploy(run_deploy):
    result, calls = run_deploy(["Active"], args=["--dry-run"])
    _assert_refused(result, calls, "--dry-run")


# --- going live -------------------------------------------------------------------------

def test_the_new_version_goes_live_after_the_code_update_has_finished(run_deploy):
    _, calls = run_deploy(["Active"])
    order = ["update-function-code", "wait function-updated", "publish-version", "update-alias"]
    assert [_index_of(calls, c) for c in order] == sorted(_index_of(calls, c) for c in order)
    move = next(c for c in calls if "update-alias" in c)
    assert "--name live" in move and "--function-version 7" in move


def test_versions_behind_other_aliases_are_kept(run_deploy):
    _, calls = run_deploy(["Active"], FAKE_ALIASES="7 4")
    assert [c.split("--qualifier ")[1] for c in calls if "delete-function" in c] == ["5"]


def test_a_deploy_with_no_change_keeps_the_version_below(run_deploy):
    _, calls = run_deploy(["Active"], FAKE_LIVE="7")
    assert [c.split("--qualifier ")[1] for c in calls if "delete-function" in c] == ["4", "5"]


def test_it_ends_by_asking_for_a_signed_in_read(run_deploy):
    """A 401 can't show that the new version reaches S3."""
    result, _ = run_deploy(["Active"])
    assert "signed-in read" in result.stdout.splitlines()[-1]


# --- deploying again after a failed check --------------------------------------------------

def test_the_live_version_is_checked_before_the_alias_moves(run_deploy):
    _, calls = run_deploy(["Active"])
    assert _index_of(calls, "curl ") < _index_of(calls, "update-alias")


@pytest.mark.parametrize("before", ["502", "timeout"])
def test_nothing_is_deleted_if_the_live_version_was_already_broken(run_deploy, before):
    """An earlier deploy went wrong, so the last good version is an older one."""
    result, calls = run_deploy(["Active"], FAKE_HTTP_BEFORE=before)
    assert result.returncode == 0, result.stdout + result.stderr
    assert not _called(calls, "delete-function")
    assert "v6 did not answer before this deploy" in result.stdout


def test_one_failed_request_does_not_count_as_broken(run_deploy):
    _, calls = run_deploy(["Active"], FAKE_HTTP_BEFORE="timeout,502,401")
    assert [c.split("--qualifier ")[1] for c in calls if "delete-function" in c] == ["4", "5"]
    tries = calls[_index_of(calls, "curl "):_index_of(calls, "update-alias")]
    assert [c.split()[0] for c in tries] == ["curl", "sleep", "curl", "sleep", "curl"]


def test_the_way_back_is_not_simply_a_version_that_did_not_answer(run_deploy):
    """It may be broken, or this machine may have been offline. The script can't tell."""
    result, _ = run_deploy(["Active"], http="502", FAKE_HTTP_BEFORE="504")
    assert result.returncode != 0
    assert "v6 did not answer before this deploy either (last try: HTTP 504)" in result.stderr
    assert "If that was this machine's network, roll back to v6." in result.stderr
    assert "--function-version 6" not in result.stderr
    assert "--function-version <version>" in result.stderr
    assert "an older one that worked: 4 5\n" in result.stderr


@pytest.mark.parametrize("more_env, shown", [
    ({"FAKE_VERSIONS": "6 7"}, "none"),
    ({"FAKE_FAIL": "list-versions-by-function"}, "unknown"),
])
def test_the_way_back_says_when_there_is_no_older_version_to_name(run_deploy, more_env, shown):
    result, _ = run_deploy(["Active"], http="502", FAKE_HTTP_BEFORE="502", **more_env)
    assert f"an older one that worked: {shown}\n" in result.stderr
    assert "--function-version <version>" in result.stderr


def test_the_way_back_is_never_the_version_just_deployed(run_deploy):
    """Deploying the same code again gives the same version number."""
    result, _ = run_deploy(["Active"], http="502", FAKE_HTTP_BEFORE="502", FAKE_LIVE="7")
    assert "roll back to v7" not in result.stderr
    assert "an older one that worked: 4 5 6\n" in result.stderr


@pytest.mark.parametrize("call", ["get-alias", "get-function-url-config"])
def test_a_failed_look_up_says_that_nothing_went_live(run_deploy, call):
    result, calls = run_deploy(["Active"], FAKE_FAIL=call)
    assert result.returncode != 0
    assert "AWS said no" in result.stderr
    assert "Alias 'live' was not moved" in result.stderr
    assert not _called(calls, "update-alias") and not _called(calls, "delete-function")
