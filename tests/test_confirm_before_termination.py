"""Tests for scripts/rules/confirm-before-termination.rule.py.

Loads the hyphenated rule module by path (the dispatcher does the same) and
exercises the PreToolUse veto + the break-glass override.
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

RULE_PATH = (
    Path(__file__).resolve().parent.parent
    / "scripts" / "rules" / "confirm-before-termination.rule.py"
)


def _load():
    spec = importlib.util.spec_from_file_location("confirm_before_termination_rule", RULE_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


rule = _load()


@pytest.fixture(autouse=True)
def _no_override(monkeypatch):
    monkeypatch.delenv(rule.OVERRIDE_ENV, raising=False)


@pytest.fixture(autouse=True)
def _no_docker(monkeypatch):
    """No test reaches a real daemon: unless a test says otherwise, docker is absent."""
    def missing(argv, **kwargs):
        raise FileNotFoundError(argv[0])

    monkeypatch.setattr(rule.subprocess, "run", missing)


# --- blocks -----------------------------------------------------------------

@pytest.mark.parametrize("cmd", [
    "kill 1234",
    "kill -9 4321",
    "pkill -f gtm",
    "docker stop web",
    "docker-compose down",
    # Compose v2 spelling — the hyphenated pattern above never matched it.
    "docker compose down",
    "docker compose down -v",
    "docker compose -p proj -f a.yml stop",
    "kubectl delete pod netprobe -n tenant",
    "kubectl delete -f manifest.yaml",
    "systemctl stop nginx",
    "pm2 delete all",
    # The `container` spelling and a verb behind global flags were never matched.
    "docker container stop web",
    "docker container rm -f web",
    "docker --context prod stop web",
    "docker -H tcp://10.0.0.5:2376 rm -f web",
    # ...and so was `compose` behind them.
    "docker --context prod compose down",
    "docker -H tcp://10.0.0.5:2376 compose -p proj stop",
])
def test_blocks_bash_termination_verbs(cmd: str) -> None:
    v = rule.pretooluse({"tool_name": "Bash", "tool_input": {"command": cmd}})
    assert v.blocked, f"expected block on: {cmd!r}"


@pytest.mark.parametrize("tool", ["TaskStop", "KillShell", "BashOutputKill"])
def test_blocks_harness_stop_tools(tool: str) -> None:
    v = rule.pretooluse({"tool_name": tool, "tool_input": {}})
    assert v.blocked, f"expected block on tool: {tool}"


# --- allows -----------------------------------------------------------------

@pytest.mark.parametrize("cmd", [
    "ls -la && git status",
    "python scripts/run.py",
    "git commit -m 'add feature'",
])
def test_allows_non_termination_bash(cmd: str) -> None:
    v = rule.pretooluse({"tool_name": "Bash", "tool_input": {"command": cmd}})
    assert not v.blocked, f"unexpected block on: {cmd!r}"


def test_allows_edit_event() -> None:
    v = rule.pretooluse({"tool_name": "Edit", "tool_input": {"file_path": "x", "new_string": "y"}})
    assert not v.blocked


# --- break-glass override ---------------------------------------------------

def test_override_allows_bash_kill(monkeypatch) -> None:
    monkeypatch.setenv(rule.OVERRIDE_ENV, "user said yes: stop the stuck run")
    v = rule.pretooluse({"tool_name": "Bash", "tool_input": {"command": "kill 1234"}})
    assert not v.blocked


def test_override_allows_taskstop(monkeypatch) -> None:
    monkeypatch.setenv(rule.OVERRIDE_ENV, "user said yes")
    v = rule.pretooluse({"tool_name": "TaskStop", "tool_input": {}})
    assert not v.blocked


# --- the remedy must be performable from the gated tool ---------------------
#
# Measured 2026-08-17: an agent holding the user's explicit yes wrote
# `export OVERRIDE=...; Stop-Process ...` and was blocked AGAIN -- the hook
# evaluates before the shell runs, so an inline export can never reach the
# hook's os.environ. That is the impossible-remedy shape of #166, inside the
# very rule built to demand confirmation.


def test_inline_override_allows_the_exact_command_that_was_blocked(monkeypatch) -> None:
    """The real command from the incident, with the reason inline."""
    monkeypatch.delenv(rule.OVERRIDE_ENV, raising=False)
    cmd = (
        f'{rule.OVERRIDE_ENV}=user-confirmed-kill-of-orphaned-pytest '
        'powershell -NoProfile -Command "Stop-Process -Id 77560 -Force"'
    )
    v = rule.pretooluse({"tool_name": "Bash", "tool_input": {"command": cmd}})
    assert not v.blocked


def test_inline_override_with_empty_reason_still_blocks(monkeypatch) -> None:
    """NEGATIVE CONTROL: the assignment alone is not a reason."""
    monkeypatch.delenv(rule.OVERRIDE_ENV, raising=False)
    cmd = f'{rule.OVERRIDE_ENV}= kill 1234'
    v = rule.pretooluse({"tool_name": "Bash", "tool_input": {"command": cmd}})
    assert v.blocked


def test_a_kill_without_any_override_still_blocks_and_names_the_inline_remedy(monkeypatch) -> None:
    """The refusal must teach the remedy that actually works."""
    monkeypatch.delenv(rule.OVERRIDE_ENV, raising=False)
    v = rule.pretooluse({"tool_name": "Bash", "tool_input": {"command": "pkill -f pytest"}})
    assert v.blocked
    assert "INLINE" in v.message
    assert "export" in v.message  # ...and says why export cannot work


def test_receipt_allows_exactly_one_stop(monkeypatch, tmp_path) -> None:
    """One confirmation, one stop -- the receipt is consumed on use."""
    monkeypatch.delenv(rule.OVERRIDE_ENV, raising=False)
    receipt = tmp_path / "receipt"
    monkeypatch.setattr(rule, "_receipt_path", lambda: receipt)

    receipt.write_text("user said yes: stop the stuck waiter", encoding="utf-8")
    first = rule.pretooluse({"tool_name": "TaskStop", "tool_input": {}})
    second = rule.pretooluse({"tool_name": "TaskStop", "tool_input": {}})
    assert not first.blocked
    assert second.blocked, "the receipt authorised more than one stop"
    assert not receipt.exists()


def test_a_blank_receipt_does_not_authorise(monkeypatch, tmp_path) -> None:
    """NEGATIVE CONTROL: whitespace is not a reason."""
    monkeypatch.delenv(rule.OVERRIDE_ENV, raising=False)
    receipt = tmp_path / "receipt"
    monkeypatch.setattr(rule, "_receipt_path", lambda: receipt)
    receipt.write_text("   \n", encoding="utf-8")
    v = rule.pretooluse({"tool_name": "TaskStop", "tool_input": {}})
    assert v.blocked


def test_an_undecodable_receipt_blocks_and_is_consumed(monkeypatch, tmp_path) -> None:
    """An undecodable receipt used to raise UnicodeDecodeError: the dispatcher
    failed open AND the file survived as a standing override."""
    monkeypatch.delenv(rule.OVERRIDE_ENV, raising=False)
    receipt = tmp_path / "receipt"
    monkeypatch.setattr(rule, "_receipt_path", lambda: receipt)
    receipt.write_bytes(b"\xff\xfeu\x00s\x00e")  # UTF-16 BOM, truncated (odd length)
    v = rule.pretooluse({"tool_name": "TaskStop", "tool_input": {}})
    assert v.blocked
    assert not receipt.exists(), "an unreadable receipt must still be single-use"


@pytest.mark.parametrize("raw", [
    "el usuario dijo sí \r\n".encode("cp850"),  # cmd `echo ... > <path>` (OEM code page)
    "el usuario dijo sí\r\n".encode("cp1252"),  # PS 5.1 `Set-Content` without -Encoding
    b"\x80\x81user said yes",
])
def test_a_legacy_code_page_receipt_authorises_exactly_one_stop(monkeypatch, tmp_path, raw) -> None:
    """Only blankness is judged: a non-ASCII reason written in the console's code
    page used to be refused again and again, with nothing saying why."""
    monkeypatch.delenv(rule.OVERRIDE_ENV, raising=False)
    receipt = tmp_path / "receipt"
    monkeypatch.setattr(rule, "_receipt_path", lambda: receipt)
    receipt.write_bytes(raw)
    assert not rule.pretooluse({"tool_name": "TaskStop", "tool_input": {}}).blocked
    assert not receipt.exists()
    assert rule.pretooluse({"tool_name": "TaskStop", "tool_input": {}}).blocked


@pytest.mark.parametrize("raw", [
    b"\xff\xfe" + "user said yes\r\n".encode("utf-16-le"),  # PowerShell 5.1 `>`
    b"\xfe\xff" + "user said yes\r\n".encode("utf-16-be"),
    b"\xef\xbb\xbf" + b"user said yes\r\n",                  # Set-Content -Encoding utf8
])
def test_a_bom_marked_receipt_authorises_exactly_one_stop(monkeypatch, tmp_path, raw) -> None:
    """The documented `echo <reason> > <path>` must work from the shell the agent
    has. In Windows PowerShell 5.1 that writes UTF-16LE with a BOM."""
    monkeypatch.delenv(rule.OVERRIDE_ENV, raising=False)
    receipt = tmp_path / "receipt"
    monkeypatch.setattr(rule, "_receipt_path", lambda: receipt)
    receipt.write_bytes(raw)
    assert not rule.pretooluse({"tool_name": "TaskStop", "tool_input": {}}).blocked
    assert not receipt.exists()
    assert rule.pretooluse({"tool_name": "TaskStop", "tool_input": {}}).blocked


@pytest.mark.parametrize("raw", [
    b"\xef\xbb\xbf",                                # UTF-8 BOM alone
    b"\xff\xfe" + " \r\n".encode("utf-16-le"),      # UTF-16 BOM + whitespace
    b"\xff\xfe\x00\x00",                            # UTF-32 BOM alone
])
def test_a_bom_with_no_reason_does_not_authorise(monkeypatch, tmp_path, raw) -> None:
    """NEGATIVE CONTROL: a BOM is not a reason."""
    monkeypatch.delenv(rule.OVERRIDE_ENV, raising=False)
    receipt = tmp_path / "receipt"
    monkeypatch.setattr(rule, "_receipt_path", lambda: receipt)
    receipt.write_bytes(raw)
    assert rule.pretooluse({"tool_name": "TaskStop", "tool_input": {}}).blocked
    assert not receipt.exists()


def test_a_blank_receipt_is_consumed_too(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv(rule.OVERRIDE_ENV, raising=False)
    receipt = tmp_path / "receipt"
    monkeypatch.setattr(rule, "_receipt_path", lambda: receipt)
    receipt.write_text("   \n", encoding="utf-8")
    assert rule.pretooluse({"tool_name": "TaskStop", "tool_input": {}}).blocked
    assert not receipt.exists()


def test_the_stop_refusal_names_the_receipt_path(monkeypatch, tmp_path) -> None:
    """Quoted, with forward slashes: an unquoted `C:\\Users\\...` loses every
    backslash in Git Bash, so the receipt would land in a junk file in the cwd."""
    monkeypatch.delenv(rule.OVERRIDE_ENV, raising=False)
    receipt = tmp_path / "receipt"
    monkeypatch.setattr(rule, "_receipt_path", lambda: receipt)
    v = rule.pretooluse({"tool_name": "KillShell", "tool_input": {}})
    assert v.blocked
    assert f'> "{receipt.as_posix()}"' in v.message
    assert "\\" not in v.message


# --- a verb is a word of its own --------------------------------------------
#
# Observed: a read-only log search, `ssh root@host 'journalctl -k | grep
# oom-kill:'`, was refused. `\bkill\b` matched inside `oom-kill`, because '-'
# is a regex word boundary.


def _blocked(cmd: str) -> bool:
    return rule.pretooluse({"tool_name": "Bash", "tool_input": {"command": cmd}}).blocked


@pytest.mark.parametrize("cmd", [
    "journalctl -k | grep oom-kill:",
    "ssh root@host 'journalctl -k | grep oom-kill:'",  # the observed command, verbatim
    # ssh runs its argument, so this one passes on the word boundary alone.
    "ssh root@h 'journalctl -k | grep -c oom-kill'",
    "echo kill-switch",
    "timeout --kill-after=5 10 make test",
    "ls ~/skill",
])
def test_a_verb_glued_to_another_word_is_not_a_verb(cmd: str) -> None:
    assert not _blocked(cmd), f"unexpected block on: {cmd!r}"


@pytest.mark.parametrize("cmd", [
    "kill 123",
    "sudo kill -9 1",
    "/bin/kill 1",
    "xargs kill",
    "echo $(kill 1)",
    'python3 -c "import os; os.kill(1, 9)"',
    "pgrep x && kill;",
    "(kill)",
    "pkill -f x",
    "killall x",
    "taskkill /F /PID 4242",
    "scancel 99",
])
def test_a_verb_of_its_own_still_blocks(cmd: str) -> None:
    assert _blocked(cmd), f"expected block on: {cmd!r}"


# --- a verb that is only data -----------------------------------------------
#
# The hook searched the whole command string, so a verb that was only text
# blocked: commit messages, PR bodies and runbook heredocs naming
# `kubectl delete` or `docker stop`, and searches for the word "kill".


@pytest.mark.parametrize("cmd", [
    'grep -rn "kill" docs/',
    'git commit -m "docs: explain kubectl delete"',
    'gh pr create --title t --body "never docker stop prod"',
    "cat > f.md <<'EOF'\nkubectl delete pod x\nEOF",
    # A quoted delimiter keeps markdown code spans and $(...) literal.
    "cat > runbook.md <<'EOF'\nRun `kubectl delete pod x`, never $(docker stop db).\nEOF",
    # The forms the refusal points at for prose, and everyday neighbours.
    "git commit -F - <<'EOF'\ndocs: when to kubectl delete a pod\nEOF",
    "gh pr create --title t --body-file - <<'EOF'\n... docker stop ...\nEOF",
    "git add -A && git commit -am 'fix: kill the zombie reaper' && git push",
    "git tag -a v1 -m 'docs: docker stop is gated'",
    "gh issue comment 7 -b 'please do not kill 1'",
    "journalctl -u app -g kill --since today | tail -20",
    "git log --grep='kubectl delete' --oneline | head",
    "git grep -n -e 'kill' -- scripts/",
    "rg -n 'docker stop' docs | wc -l",
    "kubectl logs pod-1 | grep -i 'kill'",
])
def test_a_verb_that_is_only_data_does_not_block(cmd: str) -> None:
    assert not _blocked(cmd), f"unexpected block on: {cmd!r}"


@pytest.mark.parametrize("cmd", [
    # Remote shells and interpreters run their argument.
    "ssh h 'kill 1'",
    'ssh h "kubectl delete pod x"',
    'sh -c "docker stop x"',
    "bash -c 'kill 1'",
    "kubectl exec p -- sh -c 'kill 1'",
    'python3 -c "import os; os.kill(1,9)"',
    # Real terminations, not data at all.
    "kubectl delete pods --field-selector=status.phase=Failed",
    "docker compose down -v",
    "systemctl stop x",
    "docker stop $(docker ps -q)",
    # A heredoc into something that runs it.
    "bash <<'EOF'\nkill 1\nEOF",
    "cat <<'EOF' | sh\nkill 1\nEOF",
    "cat > x.sh <<'EOF'\nkill 1\nEOF\nbash x.sh",
    "cat <<EOF\n$(kill 1)\nEOF",  # an unquoted delimiter expands the body
    "cat <<EOF\nx\nEO\\\nF\nkill 1\nEOF",  # the continuation ends the body early: `kill 1` runs
    "cat <<'EOF'\nkill 1\n",  # no closing delimiter
    # Data next to a real verb, or "data" the shell executes after all.
    'git commit -m "x" && kill 1',
    'git commit -m "$(kill 1)"',
    'git commit -m "`kill 1`"',
    'git commit -m "unbalanced kill',
    "grep -h 'kill 1' notes | sh",
    "grep -rn kill . | xargs kill",
    "eval \"git commit -m 'kill 1'\"",
    "GIT_PAGER=sh git log --grep='kill 1'",
    "git -c core.pager=sh log --grep='kill 1'",
    "rg --pre=sh 'kill 1' .",
    "git grep -O 'kill 1'",
])
def test_a_verb_the_line_can_execute_still_blocks(cmd: str) -> None:
    assert _blocked(cmd), f"expected block on: {cmd!r}"


def test_a_parser_failure_blocks_it_never_allows(monkeypatch) -> None:
    """The dispatcher fails OPEN on an exception, so the parser must catch its own."""
    def broken(cmd: str):
        raise RuntimeError("parser bug")

    monkeypatch.setattr(rule, "_parse", broken)
    assert _blocked('git commit -m "docs: explain kubectl delete"')


# --- an inline override may quote its reason ---------------------------------
#
# Observed: with the user's yes, `OVERRIDE="user said yes" docker stop x` was
# refused -- the reason pattern excluded whitespace even inside quotes.


@pytest.mark.parametrize("cmd", [
    f'{rule.OVERRIDE_ENV}="user said yes" docker stop x',
    f"{rule.OVERRIDE_ENV}='user said yes' kill 1234",
    f"{rule.OVERRIDE_ENV}=user-said-yes pkill -f pytest",
])
def test_an_inline_override_accepts_a_quoted_reason(cmd: str) -> None:
    assert not _blocked(cmd), f"unexpected block on: {cmd!r}"


@pytest.mark.parametrize("cmd", [
    f'{rule.OVERRIDE_ENV}="" kill 1',
    f"{rule.OVERRIDE_ENV}='   ' kill 1",
    f'{rule.OVERRIDE_ENV}=" \t" docker stop x',
])
def test_a_blank_inline_override_authorises_nothing(cmd: str) -> None:
    assert _blocked(cmd), f"expected block on: {cmd!r}"


def test_the_refusal_shows_the_quoted_override() -> None:
    v = rule.pretooluse({"tool_name": "Bash", "tool_input": {"command": "kill 1"}})
    assert f'{rule.OVERRIDE_ENV}="' in v.message


# --- throwaway containers the agent labelled at creation --------------------
#
# Observed: agents could not clean up the containers they had started for their
# own task (`docker run --rm -d --name sghf-pg ... postgres:18-alpine`), so they
# ran on for hours until the user came back to approve `docker stop sghf-pg`.

EPHEMERAL = {rule.EPHEMERAL_LABEL: "true", "maintainer": "x"}


def _docker(monkeypatch, containers: dict, *, returncode: int = 0, error: Exception | None = None) -> list:
    """Stand in for `docker inspect --format '{{json .Config.Labels}}' <targets>`:
    one JSON line per known target; an unknown target fails the call, as it does."""
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        if error is not None:
            raise error
        targets = argv[argv.index("--format") + 2:]
        out = "".join(json.dumps(containers[t]) + "\n" for t in targets if t in containers)
        rc = returncode if all(t in containers for t in targets) else 1
        return subprocess.CompletedProcess(argv, rc, stdout=out, stderr="")

    monkeypatch.setattr(rule.subprocess, "run", run)
    return calls


def test_labelled_throwaway_containers_can_be_stopped(monkeypatch) -> None:
    calls = _docker(monkeypatch, {"labeled1": EPHEMERAL, "labeled2": EPHEMERAL})
    assert not _blocked("docker stop labeled1 labeled2")
    [(argv, kwargs)] = calls
    assert argv[:4] == ["docker", "inspect", "--type", "container"]
    assert argv[-2:] == ["labeled1", "labeled2"]
    assert 0 < kwargs["timeout"] <= 5


@pytest.mark.parametrize("cmd", [
    "docker container stop sghf-pg",
    "docker rm -f sghf-pg",
    "docker container rm -fv sghf-pg",
    "docker kill sghf-pg",
    "docker stop -t 2 sghf-pg >/dev/null 2>&1 || true",
    "docker stop sghf-pg && docker rm sghf-pg",
])
def test_the_cleanup_forms_of_a_labelled_container_pass(monkeypatch, cmd: str) -> None:
    _docker(monkeypatch, {"sghf-pg": EPHEMERAL})
    assert not _blocked(cmd), f"unexpected block on: {cmd!r}"


@pytest.mark.parametrize("containers", [
    {"unlabeled": {"maintainer": "x"}},
    {"unlabeled": {rule.EPHEMERAL_LABEL: "false"}},
    {"unlabeled": None},  # a container with no labels at all
    {},  # no such container
])
def test_a_container_without_the_label_still_blocks(monkeypatch, containers: dict) -> None:
    _docker(monkeypatch, containers)
    assert _blocked("docker stop unlabeled")


def test_one_unlabelled_target_blocks_the_whole_command(monkeypatch) -> None:
    _docker(monkeypatch, {"labeled1": EPHEMERAL, "unlabeled": {}})
    assert _blocked("docker stop labeled1 unlabeled")


@pytest.mark.parametrize("error", [
    subprocess.TimeoutExpired(cmd="docker", timeout=3),
    FileNotFoundError("docker"),
    PermissionError("docker.sock"),
])
def test_an_inspect_that_errors_or_times_out_blocks(monkeypatch, error: Exception) -> None:
    _docker(monkeypatch, {"x": EPHEMERAL}, error=error)
    assert _blocked("docker stop x")


def test_an_inspect_that_exits_non_zero_blocks(monkeypatch) -> None:
    _docker(monkeypatch, {"x": EPHEMERAL}, returncode=1)
    assert _blocked("docker stop x")


@pytest.mark.parametrize("cmd", [
    "docker stop $(docker ps -q)",
    'docker stop "$NAME"',
    "docker stop labeled1 && kill 1",
    "DOCKER_HOST=ssh://prod docker stop labeled1",  # could reach another daemon than the one inspected
    "docker --context prod stop labeled1",
    "docker rename prod-db labeled1; docker stop labeled1",
    "docker run -d --name labeled1 alpine && docker stop labeled1",
    "ssh h docker stop labeled1",
    "sh -c 'docker stop labeled1'",
    "docker stop labeled*",
])
def test_a_container_stop_that_is_not_plain_blocks_without_asking_docker(monkeypatch, cmd: str) -> None:
    calls = _docker(monkeypatch, {"labeled1": EPHEMERAL})
    assert _blocked(cmd), f"expected block on: {cmd!r}"
    assert calls == [], "docker inspect ran for a command it cannot vouch for"


def test_the_refusal_names_the_ephemeral_label() -> None:
    v = rule.pretooluse({"tool_name": "Bash", "tool_input": {"command": "docker stop x"}})
    assert v.blocked
    assert f"--label {rule.EPHEMERAL_LABEL}=true" in v.message


# --- a compose project whose every container is throwaway ----------------------
#
# Observed 2026-12-13: five labelled containers of one compose project could not
# be cleaned up by `docker compose down` (blocked), and a one-line cleanup that
# followed `docker rm c1..c5` with `docker volume ls | grep` was blocked as a
# whole: `docker volume ls` and `docker network ls` were not on the read-only
# list, so the line could not be proven and the labelled `docker rm` in it
# blocked with it.

LAB = {rule.EPHEMERAL_LABEL: "true"}
PLAIN = {"maintainer": "x"}


def _cid(n: int) -> str:
    return f"{n:012x}"


class _Daemon:
    """A fake `docker` for the compose checks: `ps -a -q --filter label=...project=P`,
    `inspect --type container`, `volume ls -q --filter ...`, `volume inspect`.
    `projects` maps a project to {"containers": {id: labels}, "volumes": {name: labels}};
    `named` maps a container name to its labels."""

    def __init__(self, monkeypatch, projects=None, named=None, error=None):
        self.projects, self.named, self.error, self.calls = projects or {}, named or {}, error, []
        self.timeouts: list = []
        monkeypatch.setattr(rule.subprocess, "run", self.run)

    def _project(self, argv):
        return argv[argv.index("--filter") + 1].split("=", 2)[2]

    def run(self, argv, **kwargs):
        self.calls.append(argv)
        self.timeouts.append(kwargs.get("timeout"))
        if self.error is not None:
            raise self.error
        verb = argv[1:3] if argv[1] == "volume" else argv[1:2]
        out, rc = "", 0
        if verb == ["ps"]:
            out = "".join(i + "\n" for i in self.projects.get(self._project(argv), {}).get("containers", {}))
        elif verb == ["volume", "ls"]:
            out = "".join(n + "\n" for n in self.projects.get(self._project(argv), {}).get("volumes", {}))
        else:
            known = dict(self.named)
            for proj in self.projects.values():
                known.update(proj.get("containers", {}))
                known.update(proj.get("volumes", {}))
            targets = argv[argv.index("--format") + 2:]
            rc = 0 if all(t in known for t in targets) else 1
            out = "".join(json.dumps(known[t]) + "\n" for t in targets if t in known)
        return subprocess.CompletedProcess(argv, rc, stdout=out, stderr="")

    def inspected(self) -> bool:
        return bool(self.calls)


def _project(n: int = 3, labels=LAB, volumes=None, first: int = 1) -> dict:
    return {"containers": {_cid(i): labels for i in range(first, first + n)}, "volumes": volumes or {}}


@pytest.mark.parametrize("cmd", [
    "docker compose -p gplopr2 down",
    "docker compose -p gplopr2 stop",
    "docker compose -p gplopr2 kill",
    "docker compose -p gplopr2 kill -s SIGTERM",
    "docker compose -p gplopr2 rm -f",
    "docker compose -p gplopr2 rm -sf",
    "docker compose --project-name gplopr2 down",
    "docker compose --project-name=gplopr2 down",
    "docker compose -f a.yml -f b.yml -p gplopr2 down --remove-orphans -t 2",
    "docker compose -p gplopr2 stop -t 5 web db",
    "docker compose -p gplopr2 down >/dev/null 2>&1 || true",
    "docker-compose -p gplopr2 down",
    "COMPOSE_PROJECT_NAME=gplopr2 docker compose down",
    "docker compose -p gplopr2 down 2>&1 | tail -5",
])
def test_a_compose_project_of_labelled_containers_can_be_taken_down(monkeypatch, cmd: str) -> None:
    daemon = _Daemon(monkeypatch, {"gplopr2": _project()})
    assert not _blocked(cmd), f"unexpected block on: {cmd!r}"
    assert daemon.inspected(), "the project was not checked"


def test_the_compose_check_asks_docker_for_every_container_of_the_project(monkeypatch) -> None:
    daemon = _Daemon(monkeypatch, {"gplopr2": _project(2), "other": _project(1, PLAIN, first=50)})
    assert not _blocked("docker compose -p gplopr2 down")
    ps, inspect = daemon.calls
    assert ps[:5] == ["docker", "ps", "-a", "-q", "--no-trunc"]
    assert "label=com.docker.compose.project=gplopr2" in ps
    assert inspect[:4] == ["docker", "inspect", "--type", "container"]
    assert inspect[-2:] == [_cid(1), _cid(2)]  # the project's containers, not the other project's
    assert daemon.timeouts and all(0 < t <= 5 for t in daemon.timeouts)


@pytest.mark.parametrize("volumes", [{}, {"gplopr2_data": LAB, "gplopr2_cache": LAB}])
def test_down_with_volumes_passes_when_every_volume_is_labelled(monkeypatch, volumes) -> None:
    _Daemon(monkeypatch, {"gplopr2": _project(volumes=volumes)})
    for cmd in ("docker compose -p gplopr2 down -v", "docker compose -p gplopr2 down --volumes",
                "docker compose -p gplopr2 rm -fv"):
        assert not _blocked(cmd), f"unexpected block on: {cmd!r}"


def test_down_without_volumes_does_not_look_at_volumes(monkeypatch) -> None:
    daemon = _Daemon(monkeypatch, {"gplopr2": _project(volumes={"gplopr2_data": PLAIN})})
    assert not _blocked("docker compose -p gplopr2 down")
    assert not any(c[1:3] == ["volume", "ls"] for c in daemon.calls)


# The observed cleanup line, and its neighbours: a labelled `docker rm` next to commands that
# only list or print.

_OBSERVED = (
    "docker rm c1 c2 c3 c4 c5 2>&1 | tail -5; docker volume ls --format '{{.Name}}' | grep -i gplopr2; "
    "docker network ls --format '{{.Name}}' | grep -i gplopr2; echo '--- procs'; "
    "ps -axo pid,etime,command | grep -iE 'playwright (install|cli)|npx playwright|gplopr2|local-pr2' "
    "| grep -v grep | cut -c1-200"
)


def test_the_observed_cleanup_line_passes(monkeypatch) -> None:
    daemon = _Daemon(monkeypatch, named={f"c{i}": LAB for i in range(1, 6)})
    assert not _blocked(_OBSERVED)
    assert len(daemon.calls) == 1  # one inspect of the five names; nothing else asked of docker


@pytest.mark.parametrize("tail", [
    "docker volume ls -q",
    "docker network ls",
    "docker network inspect bridge",
    "docker volume inspect v1",
    "docker container ls -a",
    "docker image ls",
    "docker ps -a --filter name=gplopr2",
    "docker inspect c9",
    "docker images",
    "docker compose -p gplopr2 ps",
    "docker compose ls",
    "docker compose -p gplopr2 logs --tail 5",
])
def test_a_labelled_removal_beside_a_read_only_docker_command_passes(monkeypatch, tail) -> None:
    _Daemon(monkeypatch, named={"c1": LAB, "c9": PLAIN})
    assert not _blocked(f"docker rm c1; {tail}"), tail
    assert not _blocked(f"{tail} | grep x && docker rm c1"), tail


def test_a_compose_takedown_beside_read_only_commands_passes(monkeypatch) -> None:
    _Daemon(monkeypatch, {"gplopr2": _project()})
    assert not _blocked(
        "docker compose -p gplopr2 down 2>&1 | tail -3; docker volume ls | grep gplopr2; docker network ls | wc -l"
    )


@pytest.mark.parametrize("cmd", [
    "docker volume ls --format '{{.Name}}'",
    "docker network ls | grep x",
    "docker compose -p gplopr2 ps",
    "docker inspect c9",
])
def test_read_only_docker_commands_alone_were_never_gated(monkeypatch, cmd: str) -> None:
    daemon = _Daemon(monkeypatch)
    assert not _blocked(cmd)
    assert not daemon.inspected()


# Negative controls: each stays blocked.


@pytest.mark.parametrize("project", [
    _project(3, PLAIN),                                  # nothing labelled
    {"containers": {_cid(1): LAB, _cid(2): PLAIN}},      # mixed labels: one unlabelled
    {"containers": {_cid(1): LAB, _cid(2): {rule.EPHEMERAL_LABEL: "false"}}},
    {"containers": {_cid(1): LAB, _cid(2): None}},       # a container with no labels at all
    {"containers": {}},                                  # no container: a mistyped name, or nothing to prove
])
@pytest.mark.parametrize("verb", ["down", "stop", "kill", "rm -f", "down -v"])
def test_a_compose_project_that_is_not_all_labelled_still_blocks(monkeypatch, project, verb) -> None:
    _Daemon(monkeypatch, {"gplopr2": project})
    assert _blocked(f"docker compose -p gplopr2 {verb}")


def test_an_unknown_compose_project_blocks(monkeypatch) -> None:
    _Daemon(monkeypatch, {"gplopr2": _project()})
    assert _blocked("docker compose -p someotherproject down")


@pytest.mark.parametrize("cmd", [
    "docker compose -p gplopr2 down -v",
    "docker compose -p gplopr2 down --volumes",
    "docker compose -p gplopr2 rm -fv",
])
def test_down_with_volumes_blocks_when_a_volume_is_not_labelled(monkeypatch, cmd: str) -> None:
    _Daemon(monkeypatch, {"gplopr2": _project(volumes={"gplopr2_data": LAB, "gplopr2_db": PLAIN})})
    assert _blocked(cmd), f"expected block on: {cmd!r}"


def test_down_with_volumes_blocks_when_a_volume_has_no_labels_at_all(monkeypatch) -> None:
    _Daemon(monkeypatch, {"gplopr2": _project(volumes={"gplopr2_data": None})})
    assert _blocked("docker compose -p gplopr2 down -v")


def test_the_same_project_is_fine_without_volumes_but_blocks_with_them(monkeypatch) -> None:
    _Daemon(monkeypatch, {"gplopr2": _project(volumes={"gplopr2_db": PLAIN})})
    assert not _blocked("docker compose -p gplopr2 down")
    assert _blocked("docker compose -p gplopr2 down -v")


@pytest.mark.parametrize("cmd", [
    "docker compose down",                               # the project is not named: the hook cannot know it
    "docker compose -f a.yml down",
    "docker compose -p GPLOPR2 down",                    # not a name compose accepts
    "docker compose -p '' down",
    'docker compose -p "$P" down',
    "docker compose -p gplo* down",
    "docker compose -p gplopr2 down $(echo -v)",
    "docker compose -p gplopr2 down --rmi all",          # removes images: not modelled
    "docker compose -p gplopr2 down --env-file x",
    "docker compose --env-file x -p gplopr2 down",
    "docker compose --project-directory /srv -p gplopr2 down",
    "docker compose -p gplopr2 down svc*",
    "docker compose -p gplopr2 rm --all",
    "docker compose --context prod -p gplopr2 down",
    "docker --context prod compose -p gplopr2 down",
    "DOCKER_HOST=ssh://prod docker compose -p gplopr2 down",
    "COMPOSE_FILE=x.yml docker compose -p gplopr2 down",
    "COMPOSE_PROJECT_NAME=$P docker compose down",
    "COMPOSE_PROJECT_NAME= docker compose down",
    "docker compose -p gplopr2 down <<'EOF'\nx\nEOF",
    "sh -c 'docker compose -p gplopr2 down'",
    "ssh h docker compose -p gplopr2 down",
])
def test_a_compose_command_the_hook_cannot_vouch_for_blocks_without_asking_docker(monkeypatch, cmd) -> None:
    daemon = _Daemon(monkeypatch, {"gplopr2": _project()})
    assert _blocked(cmd), f"expected block on: {cmd!r}"
    assert not daemon.inspected(), "docker was asked about a command the hook cannot vouch for"


@pytest.mark.parametrize("error", [
    subprocess.TimeoutExpired(cmd="docker", timeout=3),
    FileNotFoundError("docker"),
    PermissionError("docker.sock"),
])
def test_a_compose_check_that_errors_or_times_out_blocks(monkeypatch, error) -> None:
    _Daemon(monkeypatch, {"gplopr2": _project()}, error=error)
    assert _blocked("docker compose -p gplopr2 down")
    assert _blocked("docker compose -p gplopr2 down -v")


def test_an_inspect_that_answers_for_fewer_containers_than_asked_blocks(monkeypatch) -> None:
    """A zero exit with a missing answer is not a proof for the container it skipped."""
    daemon = _Daemon(monkeypatch, {"gplopr2": _project(2)})
    real = daemon.run

    def short(argv, **kwargs):
        done = real(argv, **kwargs)
        if argv[1] == "inspect":
            done.stdout = done.stdout.splitlines()[0] + "\n"
        return done

    monkeypatch.setattr(rule.subprocess, "run", short)
    assert _blocked("docker compose -p gplopr2 down")


@pytest.mark.parametrize("cmd", [
    "docker compose -p gplopr2 down && docker compose -p gplopr2 up -d",
    "docker compose -p gplopr2 down; docker run -d --name x alpine",
    "docker compose -p gplopr2 down; docker network rm gplopr2_default",
    "docker compose -p gplopr2 down; docker volume rm gplopr2_data",
    "docker compose -p gplopr2 down; docker volume prune -f",
    "docker compose -p gplopr2 down; docker exec c1 sh",
    "docker compose -p gplopr2 down; docker compose -p gplopr2 exec web sh",
    "docker compose -p gplopr2 down; docker rename prod-db x",
    "docker compose -p gplopr2 down; docker system prune -af",
    "docker compose -p gplopr2 down && kill 1",
    "docker compose -p gplopr2 down && docker stop web2",
    "docker compose -p gplopr2 down && docker compose -p prod down",
    "docker compose -p gplopr2 down && systemctl stop nginx",
    "docker compose -p gplopr2 down && kubectl delete pod x",
])
def test_a_compose_takedown_next_to_anything_that_acts_blocks(monkeypatch, cmd: str) -> None:
    _Daemon(monkeypatch, {"gplopr2": _project(), "prod": _project(1, PLAIN, first=60)}, named={"web2": PLAIN})
    assert _blocked(cmd), f"expected block on: {cmd!r}"


@pytest.mark.parametrize("cmd", [
    # A labelled removal next to something that can run its input or its arguments.
    "docker rm c1; docker volume ls | xargs docker volume rm",
    "docker rm c1; docker network ls | sh",
    "docker rm c1; docker volume ls | bash",
    "docker rm c1; docker volume ls -q | python3 -c 'import sys'",
    "docker rm c1; ssh h 'docker volume ls'",
    "docker rm c1; sh -c 'docker network ls'",
    "docker rm c1; eval 'docker network ls'",
    "docker rm c1; kubectl exec p -- sh",
    "docker rm c1; docker exec c2 sh",
    "docker rm c1; docker run --rm alpine sh",
    "docker rm c1; docker network rm n1",
    "docker rm c1; docker volume rm v1",
    "docker rm c1; docker network create n2",
    "docker rm c1; docker volume prune -f",
    "docker rm c1; docker image rm img",
    "docker rm c1; docker container prune -f",
    "docker rm c1; docker ps -q | xargs docker rm -f",
    "docker rm c1; docker ps --format '{{.Names}}' | xargs -n1 echo",
    "docker rm c1; docker --context prod ps",
    "DOCKER_HOST=ssh://prod docker volume ls; docker rm c1",
    "docker rm c1; docker volume ls $(echo --help)",
    "docker rm c1; docker volume",
    "docker rm c1; docker",
    "docker rm c1; docker system df",
    "docker rm c1; docker plugin ls",
    "docker rm c1; docker context ls",
    "docker rm c1; docker events",
    "docker rm c1; docker cp c2:/x .",
])
def test_a_labelled_removal_beside_anything_that_can_execute_or_change_state_blocks(monkeypatch, cmd) -> None:
    _Daemon(monkeypatch, named={"c1": LAB, "c2": LAB})
    assert _blocked(cmd), f"expected block on: {cmd!r}"


@pytest.mark.parametrize("cmd", [
    "docker rm c1 c2; docker volume ls | grep x",     # c2 is not labelled
    "docker volume ls; docker rm c2",
    "docker rm -f $(docker ps -aq)",
    "docker rm -f $(docker ps -aq --filter label=aiplaybook.ephemeral=true)",
    "docker rm -f `docker ps -aq`",
    "docker rm -f c*",
    "docker rm c1 -- $X",
    "docker volume ls; docker rm \"$C\"",
])
def test_the_labelled_container_rules_still_hold_in_a_mixed_line(monkeypatch, cmd: str) -> None:
    _Daemon(monkeypatch, named={"c1": LAB, "c2": PLAIN})
    assert _blocked(cmd), f"expected block on: {cmd!r}"


# --- CLI validate is a no-op ------------------------------------------------

def test_validate_is_noop() -> None:
    assert rule.validate() == 0
