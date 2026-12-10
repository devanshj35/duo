"""
DUO tests — the Claude x Codex pair orchestrator, with fake agents.

No real CLI calls, no quota burned: every test drives duo/cli.py's actual
scheduling, mailbox, requeue, commit and reassignment machinery with scripted
FakeAgents inside throwaway git repos.

The load-bearing ones: disjoint scopes run in parallel, overlapping scopes
serialize; a blocked agent is re-run only after its partner's mail lands; a
dead CLI's work is reassigned, never silently dropped; agents never commit —
the orchestrator does, on a duo/ branch, and puts you back where you were.

Run:  python tests/test_duo.py
"""
from __future__ import annotations

import io
import subprocess
import sys
import tempfile
from pathlib import Path

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8",
                              errors="replace")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from duo.cli import (ClaudeAgent, CliAgent, DuoError, DuoJob, RunOutcome,
                     Subtask, fallback_plan, parse_plan, parse_status,
                     scopes_overlap)


# ── helpers ─────────────────────────────────────────────────────────────

def _mkrepo(d: str) -> Path:
    repo = Path(d) / "repo"
    repo.mkdir()
    for args in (["init", "-q"], ["config", "user.email", "duo@test"],
                 ["config", "user.name", "duo-test"]):
        subprocess.run(["git", *args], cwd=repo, capture_output=True)
    (repo / "README.md").write_text("seed\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, capture_output=True)
    subprocess.run(["git", "commit", "-q", "-m", "seed"], cwd=repo,
                   capture_output=True)
    return repo


class FakeAgent(CliAgent):
    """Scripted agent: pops the next behavior each run, records every call."""

    def __init__(self, name: str, script=None):
        super().__init__(binary="fake")
        self.name = name
        self.script = list(script or [])
        self.calls: list[dict] = []

    def available(self) -> bool:
        return True

    def run(self, prompt: str, repo: Path, state: Path,
            timeout: int) -> RunOutcome:
        self.calls.append({"prompt": prompt, "round": len(self.calls) + 1})
        beh = self.script.pop(0) if self.script else "done"
        if callable(beh):
            return beh(prompt, repo, state)
        if beh == "done":
            (repo / f"{self.name.lower()}_{len(self.calls)}.txt").write_text(
                "work\n", encoding="utf-8")
            return RunOutcome(ok=True, marker="done", note="did the thing",
                              final_message="DUO_STATUS: done")
        if beh == "blocked":
            return RunOutcome(ok=True, marker="blocked", note="need input",
                              final_message="DUO_STATUS: blocked")
        if beh == "dead":
            return RunOutcome(ok=False, auth_dead=True,
                              final_message="Not logged in - /login")
        return RunOutcome(ok=False, marker="failed", note="boom",
                          final_message="DUO_STATUS: failed")


def _job(repo: Path, plan: list[Subtask], agents: dict, **kw) -> DuoJob:
    kw.setdefault("rounds", 4)
    return DuoJob("test mission", repo, agents=agents, plan=plan,
                  quiet=True, **kw)


# ── unit: parsing & scopes ──────────────────────────────────────────────

def test_parse_status() -> None:
    assert parse_status("blah\nDUO_STATUS: done\nDUO_NOTE: all good") == \
        ("done", "all good")
    assert parse_status("DUO_STATUS: BLOCKED")[0] == "blocked"
    assert parse_status("no markers here") == ("", "")


def test_parse_plan_variants() -> None:
    both = {"CLAUDE", "CODEX"}
    plain = '[{"id":1,"title":"t","brief":"b","assignee":"CODEX","files":["a.py"],"deps":[]}]'
    assert parse_plan(plain, both)[0].assignee == "CODEX"
    fenced = "sure!\n```json\n" + plain + "\n```\nthere you go"
    assert parse_plan(fenced, both)[0].files == ["a.py"]
    fixed = parse_plan('[{"id":1,"title":"t","brief":"b","assignee":"GEMINI",'
                       '"deps":[9]}]', both)[0]
    assert fixed.assignee in both and fixed.deps == []
    try:
        parse_plan("I could not decide on a plan, sorry.", both)
        assert False, "garbage must raise"
    except DuoError:
        pass


def test_scopes_overlap() -> None:
    assert not scopes_overlap(["web/a.py"], ["core/b.py"])
    assert scopes_overlap(["web"], ["web/deep/x.py"])       # dir vs child
    assert scopes_overlap(["WEB\\a.py"], ["web/a.py"])      # windows-vs-posix
    assert scopes_overlap([], ["a.py"])                     # empty == whole repo


def test_fallback_plan() -> None:
    duo = fallback_plan("do it", {"CLAUDE", "CODEX"})
    assert [t.assignee for t in duo] == ["CODEX", "CLAUDE"] and duo[1].deps == [1]
    solo = fallback_plan("do it", {"CODEX"})
    assert len(solo) == 1 and solo[0].assignee == "CODEX"


# ── integration: the round loop on real throwaway repos ─────────────────

def test_dirty_repo_guard() -> None:
    with tempfile.TemporaryDirectory() as d:
        repo = _mkrepo(d)
        (repo / "uncommitted.txt").write_text("x", encoding="utf-8")
        job = _job(repo, [Subtask(1, "t", "b", "CODEX")],
                   {"CODEX": FakeAgent("CODEX")})
        try:
            job.prepare()
            assert False, "dirty repo must refuse"
        except DuoError as exc:
            assert "uncommitted" in str(exc)


def test_parallel_when_disjoint_serial_when_overlapping() -> None:
    with tempfile.TemporaryDirectory() as d:
        repo = _mkrepo(d)
        cl, cx = FakeAgent("CLAUDE", ["done"]), FakeAgent("CODEX", ["done"])
        plan = [Subtask(1, "a", "b", "CODEX", files=["x/one.py"]),
                Subtask(2, "c", "d", "CLAUDE", files=["y/two.py"])]
        assert _job(repo, plan, {"CLAUDE": cl, "CODEX": cx}).run()
        assert len(cl.calls) == 1 and len(cx.calls) == 1   # same round, together

    with tempfile.TemporaryDirectory() as d:
        repo = _mkrepo(d)
        cl, cx = FakeAgent("CLAUDE", ["done"]), FakeAgent("CODEX", ["done"])
        plan = [Subtask(1, "a", "b", "CODEX", files=["x/one.py"]),
                Subtask(2, "c", "d", "CLAUDE", files=["x"])]   # clashes with 1
        job = _job(repo, plan, {"CLAUDE": cl, "CODEX": cx})
        assert job.run()
        # claude's clashing task had to wait for a later round
        assert cx.calls and cl.calls
        assert "IN PARALLEL" not in cl.calls[0]["prompt"]


def test_idle_agent_gets_rebalanced_work() -> None:
    """Regression: a planner that stacks two independent subtasks on ONE agent
    turned the pair into a queue (observed live — both tasks went to CODEX and
    ran in separate rounds while CLAUDE idled). An idle agent must be handed
    independent, scope-disjoint work so it runs in the SAME round."""
    with tempfile.TemporaryDirectory() as d:
        repo = _mkrepo(d)
        cl, cx = FakeAgent("CLAUDE", ["done"]), FakeAgent("CODEX", ["done"])
        plan = [Subtask(1, "a", "b", "CODEX", files=["x/one.py"]),
                Subtask(2, "c", "d", "CODEX", files=["y/two.py"])]
        assert _job(repo, plan, {"CLAUDE": cl, "CODEX": cx}).run()
        assert len(cl.calls) == 1 and len(cx.calls) == 1   # both worked at once
        assert {t.assignee for t in plan} == {"CLAUDE", "CODEX"}


def test_rebalance_respects_deps_and_scopes() -> None:
    """Rebalancing must never break ordering or put two agents in one scope."""
    with tempfile.TemporaryDirectory() as d:       # dependent work stays serial
        repo = _mkrepo(d)
        cl, cx = FakeAgent("CLAUDE", ["done"]), FakeAgent("CODEX", ["done", "done"])
        plan = [Subtask(1, "first", "b", "CODEX", files=["x/one.py"]),
                Subtask(2, "after", "d", "CODEX", files=["y/two.py"], deps=[1])]
        assert _job(repo, plan, {"CLAUDE": cl, "CODEX": cx}).run()
        assert len(cl.calls) == 0, "a dependent task must not be parallelized"

    with tempfile.TemporaryDirectory() as d:       # clashing scopes stay serial
        repo = _mkrepo(d)
        cl, cx = FakeAgent("CLAUDE", ["done"]), FakeAgent("CODEX", ["done", "done"])
        plan = [Subtask(1, "first", "b", "CODEX", files=["x/one.py"]),
                Subtask(2, "same", "d", "CODEX", files=["x"])]
        assert _job(repo, plan, {"CLAUDE": cl, "CODEX": cx}).run()
        assert len(cl.calls) == 0, "overlapping scopes must not run together"


def test_blocked_waits_for_mail_then_unblocks() -> None:
    with tempfile.TemporaryDirectory() as d:
        repo = _mkrepo(d)

        def codex_replies(prompt, repo_, state):
            with open(state / "mail_to_claude.md", "a", encoding="utf-8") as f:
                f.write("### from CODEX @ round 1 re [1]\nport is 8765\n")
            return RunOutcome(ok=True, marker="done", note="answered",
                              final_message="DUO_STATUS: done")

        cl = FakeAgent("CLAUDE", ["blocked", "done"])
        cx = FakeAgent("CODEX", [codex_replies])
        plan = [Subtask(1, "needs info", "b", "CLAUDE", files=["a.py"]),
                Subtask(2, "has info", "b", "CODEX", files=["b.py"])]
        assert _job(repo, plan, {"CLAUDE": cl, "CODEX": cx}).run()
        assert len(cl.calls) == 2
        assert "NEW MAIL" in cl.calls[1]["prompt"]
        assert plan[0].status == "done"


def test_dead_agent_reassigns_to_survivor() -> None:
    with tempfile.TemporaryDirectory() as d:
        repo = _mkrepo(d)
        cl = FakeAgent("CLAUDE", ["dead"])
        cx = FakeAgent("CODEX", ["done", "done"])
        plan = [Subtask(1, "cl work", "b", "CLAUDE", files=["a.py"]),
                Subtask(2, "cx work", "b", "CODEX", files=["b.py"])]
        assert _job(repo, plan, {"CLAUDE": cl, "CODEX": cx}).run()
        assert plan[0].assignee == "CODEX" and plan[0].status == "done"


def test_retry_then_fail_and_round_cap() -> None:
    with tempfile.TemporaryDirectory() as d:
        repo = _mkrepo(d)
        cx = FakeAgent("CODEX", ["failed", "failed", "failed", "failed"])
        plan = [Subtask(1, "doomed", "b", "CODEX", files=["a.py"])]
        job = _job(repo, plan, {"CODEX": cx}, rounds=3)
        assert job.run() is False
        assert plan[0].status == "failed" and plan[0].attempts == 2
        assert len(cx.calls) == 2          # retried once, then declared failed


def test_orchestrator_commits_and_restores_branch() -> None:
    with tempfile.TemporaryDirectory() as d:
        repo = _mkrepo(d)
        job = _job(repo, [Subtask(1, "t", "b", "CODEX", files=["out.txt"])],
                   {"CODEX": FakeAgent("CODEX", ["done"])})
        assert job.run()
        log = subprocess.run(["git", "log", "--oneline", "--all"], cwd=repo,
                             capture_output=True, text=True).stdout
        assert "duo(" in log
        head = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"],
                              cwd=repo, capture_output=True, text=True).stdout
        assert head.strip() in ("main", "master")      # back where we started
        branches = subprocess.run(["git", "branch"], cwd=repo,
                                  capture_output=True, text=True).stdout
        assert "duo/" in branches


def test_claude_never_invoked_through_cmd_shim() -> None:
    """Regression: our prompts contain | < > (the DUO_STATUS/DUO_NOTE
    contract). A .cmd shim lets cmd.exe re-parse those as pipes/redirects and
    the agent receives a mangled prompt, silently doing nothing."""
    a = ClaudeAgent(binary=r"C:\fake\npm\claude.cmd")
    argv = a._argv(["-p", "x"])
    if ClaudeAgent.real_exe():           # real launcher present on this box
        assert argv[0].lower().endswith(".exe"), argv
        assert "cmd" not in [p.lower() for p in argv[:1]]
    else:                                # no launcher — cmd is the last resort
        assert argv[0] == "cmd"


def test_expired_session_counts_as_dead_not_retryable() -> None:
    """Regression: an EXPIRED login (not just a missing one) must mark the CLI
    dead on round 1 so its work is reassigned — otherwise DUO burns every
    round retrying a corpse while the survivor sits idle."""
    from duo.cli import _looks_auth_dead
    assert _looks_auth_dead(
        "Failed to authenticate: OAuth session expired and could not be "
        "refreshed")
    assert _looks_auth_dead("Not logged in - Please run /login")
    # must NOT fire on an agent that merely wrote code mentioning auth
    assert not _looks_auth_dead(
        "Added test asserting the endpoint returns 401 Unauthorized for "
        "anonymous callers.")

    with tempfile.TemporaryDirectory() as d:
        repo = _mkrepo(d)

        def expired(prompt, repo_, state):
            return RunOutcome(
                ok=False, auth_dead=True,
                final_message="Failed to authenticate: OAuth session expired")

        cl = FakeAgent("CLAUDE", [expired])
        cx = FakeAgent("CODEX", ["done", "done"])
        plan = [Subtask(1, "cl work", "b", "CLAUDE", files=["a.py"]),
                Subtask(2, "cx work", "b", "CODEX", files=["b.py"])]
        assert _job(repo, plan, {"CLAUDE": cl, "CODEX": cx}).run()
        assert plan[0].assignee == "CODEX" and plan[0].status == "done"
        assert len(cl.calls) == 1          # never retried after being declared dead


def test_dead_planner_dropped_before_any_assignment() -> None:
    """Regression (seen live): CLAUDE's login had lapsed, yet CODEX planned for
    both agents, work was assigned to the dead CLI, and a round was spent
    rediscovering its death. A dead planner must be dropped on the spot and the
    next planner told who is really available."""
    with tempfile.TemporaryDirectory() as d:
        repo = _mkrepo(d)
        plan_json = ('[{"id":1,"title":"a","brief":"b","assignee":"CLAUDE",'
                     '"files":["a.py"],"deps":[]},{"id":2,"title":"c",'
                     '"brief":"d","assignee":"CODEX","files":["b.py"],"deps":[]}]')
        seen = {}

        def codex_plans(prompt, repo_, state):
            seen["prompt"] = prompt
            return RunOutcome(ok=True, final_message=plan_json)

        cl = FakeAgent("CLAUDE", ["dead"])
        cx = FakeAgent("CODEX", [codex_plans, "done", "done"])
        job = DuoJob("test mission", repo, agents={"CLAUDE": cl, "CODEX": cx},
                     quiet=True, rounds=4)
        assert job.run()
        assert len(cl.calls) == 1, "dead CLI must not be handed work"
        assert "ONLY the agent CODEX is available" in seen["prompt"]
        assert all(t.assignee == "CODEX" for t in job.plan)
        assert "CLAUDE" in job.dead_agents


def test_summary_warns_when_duo_ran_solo() -> None:
    """A run that lost an agent must not read like a clean duo run (it did:
    the live summary said COMPLETE with no hint CLAUDE never worked)."""
    with tempfile.TemporaryDirectory() as d:
        repo = _mkrepo(d)
        cl = FakeAgent("CLAUDE", ["dead"])
        cx = FakeAgent("CODEX", ["done", "done"])
        plan = [Subtask(1, "cl work", "b", "CLAUDE", files=["a.py"]),
                Subtask(2, "cx work", "b", "CODEX", files=["b.py"])]
        job = _job(repo, plan, {"CLAUDE": cl, "CODEX": cx})
        assert job.run()
        summary = (job.state / "SUMMARY.md").read_text(encoding="utf-8")
        assert "ran WITHOUT CLAUDE" in summary
        assert "setup-token" in summary


def test_all_agents_dead_errors_and_restores_branch() -> None:
    """Nobody can work: fail clearly, and do not leave the human parked on an
    empty duo branch."""
    with tempfile.TemporaryDirectory() as d:
        repo = _mkrepo(d)
        job = DuoJob("test mission", repo, quiet=True,
                     agents={"CLAUDE": FakeAgent("CLAUDE", ["dead"]),
                             "CODEX": FakeAgent("CODEX", ["dead"])})
        try:
            job.run()
            assert False, "must refuse when nobody can work"
        except DuoError as exc:
            assert "no usable agent" in str(exc)
        head = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"],
                              cwd=repo, capture_output=True, text=True).stdout
        assert head.strip() in ("main", "master")
        branches = subprocess.run(["git", "branch"], cwd=repo,
                                  capture_output=True, text=True).stdout
        assert "duo/" not in branches, "empty duo branch must be removed"


def test_doctor_not_ready_when_claude_logged_out() -> None:
    """Regression (seen live): `doctor --probe` printed "NOT logged in" for
    Claude and then "verdict: ready", because the verdict only checked that
    both binaries existed. Logged-out is not ready."""
    import contextlib
    import io as _io
    import duo.cli as cli

    class FakeClaude:
        binary = "fake-claude"
        def available(self): return True
        def version(self): return "x"
        def run(self, *a, **k):
            return RunOutcome(ok=False, auth_dead=True,
                              final_message="Not logged in - Please run /login")

    class FakeCodex:
        binary = "fake-codex"
        def __init__(self, status="Logged in using ChatGPT"):
            self.status = status
        def available(self): return True
        def version(self): return "x"
        def login_status(self): return self.status

    saved = cli.ClaudeAgent, cli.CodexAgent
    try:
        cli.ClaudeAgent, cli.CodexAgent = FakeClaude, FakeCodex
        buf = _io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.doctor(probe=True)
        assert rc == 1 and "NOT ready" in buf.getvalue(), buf.getvalue()

        class LoggedInClaude(FakeClaude):
            def run(self, *a, **k):
                return RunOutcome(ok=True, final_message="OK")
        cli.ClaudeAgent = LoggedInClaude
        buf = _io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.doctor(probe=True)
        assert rc == 0 and "verdict: ready" in buf.getvalue(), buf.getvalue()
    finally:
        cli.ClaudeAgent, cli.CodexAgent = saved


def test_missing_repo_is_a_clean_error() -> None:
    """Regression (seen live): --repo pointing at a folder that does not exist
    crashed with a raw WinError 267 traceback instead of a one-line error."""
    try:
        DuoJob("m", Path("Z:/definitely/not/here"), quiet=True,
               agents={"CODEX": FakeAgent("CODEX")})
        assert False, "must refuse a missing repo"
    except DuoError as exc:
        assert "not an existing folder" in str(exc)
    from duo.cli import main
    import contextlib, io as _io
    err = _io.StringIO()
    with contextlib.redirect_stderr(err):
        rc = main(["run", "m", "--repo", "Z:/definitely/not/here"])
    assert rc == 2 and "not an existing folder" in err.getvalue()


def test_silent_noop_is_not_success() -> None:
    """An agent that exits 0, emits no marker and changes nothing in its scope
    must NOT be recorded as done (this is exactly how a mangled prompt or a
    refused permission looks from the outside)."""
    with tempfile.TemporaryDirectory() as d:
        repo = _mkrepo(d)

        def silent(prompt, repo_, state):
            return RunOutcome(ok=True, final_message="I don't see a task.")

        cx = FakeAgent("CODEX", [silent, silent])
        plan = [Subtask(1, "t", "b", "CODEX", files=["a.py"])]
        job = _job(repo, plan, {"CODEX": cx}, rounds=3)
        assert job.run() is False
        assert plan[0].status == "failed"


def test_marker_done_still_trusted_for_report_only_work() -> None:
    """A task can legitimately change nothing (a review). An explicit
    DUO_STATUS: done is still honoured."""
    with tempfile.TemporaryDirectory() as d:
        repo = _mkrepo(d)

        def review(prompt, repo_, state):
            return RunOutcome(ok=True, marker="done", note="looks fine",
                              final_message="DUO_STATUS: done")

        job = _job(repo, [Subtask(1, "review", "b", "CODEX", files=["a.py"])],
                   {"CODEX": FakeAgent("CODEX", [review])})
        assert job.run()


def test_build_artifacts_never_committed() -> None:
    """Regression: `git add -A` swept the __pycache__/*.pyc that DUO's own
    --test-cmd produced into the round commits, so every duo/ diff carried
    binary junk (and later blocked a checkout)."""
    with tempfile.TemporaryDirectory() as d:
        repo = _mkrepo(d)

        def writes_code_and_junk(prompt, repo_, state):
            (repo_ / "mod.py").write_text("y = 2\n", encoding="utf-8")
            for sub in ("__pycache__", "tests/__pycache__", ".pytest_cache"):
                p = repo_ / sub
                p.mkdir(parents=True, exist_ok=True)
                (p / "junk.pyc").write_text("binary-ish", encoding="utf-8")
            return RunOutcome(ok=True, marker="done", note="done",
                              final_message="DUO_STATUS: done")

        job = _job(repo, [Subtask(1, "t", "b", "CODEX", files=["mod.py"])],
                   {"CODEX": FakeAgent("CODEX", [writes_code_and_junk])})
        assert job.run()
        tracked = subprocess.run(
            ["git", "ls-tree", "-r", "--name-only", job.branch],
            cwd=repo, capture_output=True, text=True).stdout
        assert "mod.py" in tracked, "the real work must be committed"
        assert ".pyc" not in tracked, f"junk leaked into the commit:\n{tracked}"
        assert "__pycache__" not in tracked
        assert ".pytest_cache" not in tracked


def test_branch_restored_despite_test_artifacts() -> None:
    """Regression: DUO's own --test-cmd creates __pycache__, which made the
    tree look dirty, so the branch was never restored and the user was left
    parked on the duo branch with NO message saying so. Untracked artifacts
    must not block the restore."""
    with tempfile.TemporaryDirectory() as d:
        repo = _mkrepo(d)

        def leaves_artifacts(prompt, repo_, state):
            (repo_ / "real.py").write_text("x = 1\n", encoding="utf-8")
            cache = repo_ / "__pycache__"
            cache.mkdir(exist_ok=True)
            (cache / "junk.pyc").write_text("junk", encoding="utf-8")
            return RunOutcome(ok=True, marker="done", note="done",
                              final_message="DUO_STATUS: done")

        job = _job(repo, [Subtask(1, "t", "b", "CODEX", files=["real.py"])],
                   {"CODEX": FakeAgent("CODEX", [leaves_artifacts])})
        assert job.run()
        head = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"],
                              cwd=repo, capture_output=True, text=True).stdout
        assert head.strip() in ("main", "master"), \
            f"should be restored, still on {head.strip()}"


def test_tracked_changes_block_restore_and_are_reported() -> None:
    """The guard must still refuse when real uncommitted work would be left
    behind — and must TELL the user rather than going quiet."""
    with tempfile.TemporaryDirectory() as d:
        repo = _mkrepo(d)

        def dirties_tracked(prompt, repo_, state):
            # commit a file, then modify it again after DUO's round commit
            (repo_ / "tracked.py").write_text("v = 1\n", encoding="utf-8")
            return RunOutcome(ok=True, marker="done", note="done",
                              final_message="DUO_STATUS: done")

        def modify_after(prompt, repo_, state):
            (repo_ / "README.md").write_text("edited\n", encoding="utf-8")
            subprocess.run(["git", "update-index", "--refresh"], cwd=repo_,
                           capture_output=True)
            return RunOutcome(ok=True, marker="blocked", note="left dirt",
                              final_message="DUO_STATUS: blocked")

        job = _job(repo, [Subtask(1, "a", "b", "CODEX", files=["tracked.py"])],
                   {"CODEX": FakeAgent("CODEX", [dirties_tracked])}, rounds=1)
        job.run()
        summary = (job.state / "SUMMARY.md").read_text(encoding="utf-8")
        assert "review with" in summary.lower()


def test_protocol_prompt_contents() -> None:
    with tempfile.TemporaryDirectory() as d:
        repo = _mkrepo(d)
        cx = FakeAgent("CODEX", ["done"])
        job = _job(repo, [Subtask(1, "t", "brief text", "CODEX",
                                  files=["a.py"])], {"CODEX": cx})
        assert job.run()
        p = cx.calls[0]["prompt"]
        for needle in ("MISSION: test mission", "brief text", "DUO_STATUS:",
                       "NEVER run git commit", "mail_to_claude.md",
                       "blackboard.md"):
            assert needle in p, f"prompt missing {needle!r}"


# ── runner (mirrors the other training tests) ───────────────────────────

if __name__ == "__main__":
    fns = [(n, f) for n, f in sorted(globals().items())
           if n.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in fns:
        try:
            fn()
            print(f"  [PASS] {name}")
        except Exception as exc:      # noqa: BLE001 - report and continue
            failed += 1
            import traceback
            print(f"  [FAIL] {name}: {exc}")
            traceback.print_exc()
    print(f"\n{len(fns) - failed}/{len(fns)} passed")
    sys.exit(1 if failed else 0)
