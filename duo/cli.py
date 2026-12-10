"""
DUO — Claude x Codex pair orchestrator

Two coding agents — Claude Code and OpenAI Codex — hired onto one job, in any
git repo. DUO plans the work, assigns each subtask to whoever is best at it,
runs the two CLIs headless and IN PARALLEL on disjoint file scopes, and lets
them talk to each other through file mailboxes next to a shared blackboard.
Nobody interrupts anybody: an agent that needs something from its partner ends
with `DUO_STATUS: blocked`, and the orchestrator re-runs it once the partner
has had a chance to reply.

House rules:
  - agents NEVER commit — the orchestrator commits once per round on a
    dedicated  duo/<job>  branch, so every change is reviewable & revertable
  - refuses to start on a dirty repo (unless --allow-dirty)
  - default permissions: file edits auto-approved, shell locked down; the
    orchestrator runs your --test-cmd itself between rounds and feeds failures
    into the next round's prompts. --unattended unlocks the shell for both.
  - drop a file named STOP in the job's state dir to halt at the round boundary

Run (from anywhere, on any repo):
  duo doctor [--probe]
  duo run "add a /health endpoint with tests" --repo D:\\path\\to\\repo
  duo run "..." --plan-only                    (preview, no edits; repo = cwd)
  duo run "..." --single CODEX                 (one agent only)
  duo run "..." --test-cmd "python -m pytest -q"
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

# ═══════════════════════════════════════════════════════════════════════
#  Roster — who is best at what. Routing metadata, not gospel: edit freely.
# ═══════════════════════════════════════════════════════════════════════

STRENGTHS: dict[str, str] = {
    "CLAUDE": ("architecture & multi-file refactors, subtle debugging, "
               "writing tests & docs, careful reviews, long-context reasoning"),
    "CODEX": ("rapid scaffolding, self-contained algorithmic functions, "
              "boilerplate, small scripts, quick iterations"),
}

STATE_DIRNAME = ".duo"          # lives inside the target repo (git-excluded)

# DUO runs --test-cmd and the agents run tests too, which litters the worktree.
# `git add -A` would sweep that junk into the round commits and make every
# duo/ diff unreviewable, so exclude it locally (via .git/info/exclude, which
# is never committed and cannot untrack files the repo already tracks).
ARTIFACT_PATTERNS = ("__pycache__/", "*.pyc", ".pytest_cache/", ".mypy_cache/",
                     ".ruff_cache/", ".coverage", "node_modules/")
STATUS_RE = re.compile(r"^DUO_STATUS:\s*(done|blocked|failed)\s*$", re.I | re.M)
NOTE_RE = re.compile(r"^DUO_NOTE:\s*(.+)$", re.M)
# An unusable CLI must be spotted on the FIRST round so its work is reassigned
# to the surviving agent — otherwise DUO burns every round retrying a corpse.
# Expired/failed sessions matter as much as never having logged in.
AUTH_ERRORS = ("not logged in", "/login", "invalid api key",
               "authentication_error", "codex login", "please log in",
               "failed to authenticate", "oauth session expired",
               "session expired", "token expired", "refresh token")
# Deliberately NOT here: bare "401"/"unauthorized" — an agent writing auth
# tests prints those, and a false positive kills a healthy agent.


# How to bring each CLI back. setup-token issues a long-lived token meant for
# headless use — plain OAuth logins lapse after weeks without use.
REAUTH_HINT = {
    "CLAUDE": "claude setup-token  (long-lived; or `claude auth login`)",
    "CODEX": "codex login",
}


class DuoError(RuntimeError):
    pass


# ═══════════════════════════════════════════════════════════════════════
#  Plumbing — subprocess with a Windows-safe kill, git helpers.
# ═══════════════════════════════════════════════════════════════════════

def _spawn(cmd: list[str], cwd: str, timeout: int,
           env: Optional[dict] = None) -> tuple[int, str]:
    """Run a command, capture combined output as UTF-8, kill the whole
    process tree on timeout (Windows: taskkill /T)."""
    proc = subprocess.Popen(
        cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL, env=env)
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True)
        else:
            proc.kill()
        out, _ = proc.communicate()
        text = (out or b"").decode("utf-8", errors="replace")
        return 124, text + f"\n[duo] killed after {timeout}s timeout"
    return proc.returncode, (out or b"").decode("utf-8", errors="replace")


def _git(repo: Path, *args: str) -> tuple[int, str]:
    return _spawn(["git", *args], cwd=str(repo), timeout=120)


def _child_env() -> dict:
    """Env for spawned CLIs: drop markers of the session we might be nested in."""
    env = dict(os.environ)
    for k in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SSE_PORT"):
        env.pop(k, None)
    return env


# ═══════════════════════════════════════════════════════════════════════
#  Adapters — one per CLI. Both reduce to: prompt in, final message out.
# ═══════════════════════════════════════════════════════════════════════

@dataclass
class RunOutcome:
    ok: bool
    marker: str = ""          # done | blocked | failed | "" (none found)
    note: str = ""
    final_message: str = ""
    seconds: float = 0.0
    auth_dead: bool = False   # binary missing / not logged in — agent unusable
    made_changes: Optional[bool] = None   # filled in by the orchestrator


def parse_status(text: str) -> tuple[str, str]:
    m = STATUS_RE.search(text or "")
    n = NOTE_RE.search(text or "")
    return (m.group(1).lower() if m else "", n.group(1).strip() if n else "")


def _looks_auth_dead(text: str) -> bool:
    low = (text or "").lower()
    return any(s in low for s in AUTH_ERRORS)


class CliAgent:
    name = "AGENT"

    def __init__(self, binary: str = "", unattended: bool = False,
                 max_turns: int = 30):
        self.binary = binary or self.detect()
        self.unattended = unattended
        self.max_turns = max_turns

    @classmethod
    def detect(cls) -> str:
        return ""

    def available(self) -> bool:
        return bool(self.binary) and Path(self.binary).exists() or bool(
            self.binary and shutil.which(self.binary))

    def version(self) -> str:
        if not self.available():
            return "not installed"
        rc, out = _spawn(self._argv(["--version"]), cwd=str(Path.cwd()),
                         timeout=60, env=_child_env())
        return out.strip().splitlines()[-1] if rc == 0 and out.strip() else "unknown"

    def _argv(self, args: list[str]) -> list[str]:
        return [self.binary, *args]

    def run(self, prompt: str, repo: Path, state: Path,
            timeout: int) -> RunOutcome:  # pragma: no cover - overridden
        raise NotImplementedError


class ClaudeAgent(CliAgent):
    name = "CLAUDE"

    @classmethod
    def real_exe(cls) -> str:
        """The npm package ships a NATIVE launcher next to the .cmd shim.

        Load-bearing: our prompts contain `|`, `<` and `>` (the DUO_STATUS /
        DUO_NOTE contract). Routed through a .cmd shim, cmd.exe re-parses those
        as pipes/redirects and the agent receives a mangled prompt — it sees
        "just system context" and does nothing. Invoking the real .exe hands
        the argument over untouched.
        """
        for env_key in ("APPDATA", "ProgramFiles"):
            root = os.environ.get(env_key, "")
            if not root:
                continue
            exe = (Path(root) / "npm" / "node_modules" / "@anthropic-ai"
                   / "claude-code" / "bin" / "claude.exe")
            if exe.exists():
                return str(exe)
        return ""

    @classmethod
    def detect(cls) -> str:
        w = shutil.which("claude")
        if w and not w.lower().endswith((".cmd", ".bat", ".ps1")):
            return w                      # already a real executable
        return cls.real_exe() or w or ""

    def _argv(self, args: list[str]) -> list[str]:
        if self.binary.lower().endswith((".cmd", ".bat")):
            real = self.real_exe()        # never let cmd.exe touch the prompt
            if real:
                return [real, *args]
            return ["cmd", "/c", self.binary, *args]
        return [self.binary, *args]

    def run(self, prompt: str, repo: Path, state: Path,
            timeout: int) -> RunOutcome:
        args = ["-p", prompt, "--output-format", "json",
                "--max-turns", str(self.max_turns)]
        if self.unattended:
            args += ["--dangerously-skip-permissions"]
        else:
            args += ["--permission-mode", "acceptEdits"]
        t0 = time.time()
        rc, out = _spawn(self._argv(args), cwd=str(repo), timeout=timeout,
                         env=_child_env())
        final = self._extract_result(out)
        marker, note = parse_status(final)
        dead = rc != 0 and _looks_auth_dead(out)
        return RunOutcome(ok=(rc == 0), marker=marker, note=note,
                          final_message=final, seconds=time.time() - t0,
                          auth_dead=dead)

    @staticmethod
    def _extract_result(stdout: str) -> str:
        """-p --output-format json prints one JSON object; be defensive."""
        for chunk in (stdout, *reversed(stdout.strip().splitlines())):
            s = chunk.strip()
            if not s.startswith("{"):
                continue
            try:
                obj = json.loads(s)
                if isinstance(obj, dict) and "result" in obj:
                    return str(obj.get("result") or "")
            except (json.JSONDecodeError, ValueError):
                continue
        return stdout[-4000:]


class CodexAgent(CliAgent):
    name = "CODEX"

    @classmethod
    def detect(cls) -> str:
        w = shutil.which("codex")
        if w:
            return w
        cand = Path.home() / ".codex" / ".sandbox-bin" / "codex.exe"
        return str(cand) if cand.exists() else ""

    def run(self, prompt: str, repo: Path, state: Path,
            timeout: int) -> RunOutcome:
        lastmsg = state / f"codex_last_{uuid.uuid4().hex[:6]}.txt"
        sandbox = "danger-full-access" if self.unattended else "workspace-write"
        args = ["exec", prompt, "--sandbox", sandbox, "-C", str(repo),
                "-o", str(lastmsg), "--color", "never"]
        t0 = time.time()
        rc, out = _spawn(self._argv(args), cwd=str(repo), timeout=timeout,
                         env=_child_env())
        final = ""
        if lastmsg.exists():
            final = lastmsg.read_text(encoding="utf-8", errors="replace")
            lastmsg.unlink(missing_ok=True)
        if not final:
            final = out[-4000:]
        marker, note = parse_status(final)
        dead = rc != 0 and _looks_auth_dead(out)
        return RunOutcome(ok=(rc == 0), marker=marker, note=note,
                          final_message=final, seconds=time.time() - t0,
                          auth_dead=dead)

    def login_status(self) -> str:
        if not self.available():
            return "not installed"
        rc, out = _spawn(self._argv(["login", "status"]),
                         cwd=str(Path.cwd()), timeout=60, env=_child_env())
        return out.strip() or f"exit {rc}"


# ═══════════════════════════════════════════════════════════════════════
#  The plan — subtasks with an assignee, a file scope, and dependencies.
# ═══════════════════════════════════════════════════════════════════════

@dataclass
class Subtask:
    id: int
    title: str
    brief: str
    assignee: str                      # CLAUDE | CODEX
    files: list[str] = field(default_factory=list)   # [] == whole repo
    deps: list[int] = field(default_factory=list)
    status: str = "pending"            # pending | blocked | done | failed
    attempts: int = 0
    note: str = ""
    last_inbox_size: int = -1          # for blocked-task requeue detection


PLANNER_PROMPT = """You are the planner for a two-agent coding team working on the repository at your current directory.
Agents: CLAUDE (strengths: {claude_str}) and CODEX (strengths: {codex_str}).
{single_clause}
Split the MISSION below into 1-5 subtasks. Rules:
- assign each subtask to the agent whose strengths fit it best
- KEEP BOTH AGENTS BUSY. Whenever two or more subtasks have no "deps" between them and could run at the same time, spread them across DIFFERENT agents so they execute in parallel. Only stack two parallel-able subtasks on one agent if the other genuinely cannot do that work — two agents idling one at a time defeats the point.
- subtasks that could run at the same time MUST have non-overlapping "files" scopes (list the files/dirs each will touch, relative paths); overlapping work must be ordered via "deps"
- keep it as few subtasks as the mission honestly needs; a small mission is ONE subtask
Reply with ONLY a JSON array, no prose, no code fences:
[{{"id":1,"title":"...","brief":"what to do, concrete","assignee":"CLAUDE|CODEX","files":["path", "..."],"deps":[]}}]

MISSION: {task}"""


def parse_plan(text: str, allowed: set[str]) -> list[Subtask]:
    """Extract and validate the planner's JSON array. Raises DuoError if unusable."""
    s = (text or "").strip()
    m = re.search(r"```(?:json)?\s*(\[.*?\])\s*```", s, re.S)
    if m:
        s = m.group(1)
    else:
        i, j = s.find("["), s.rfind("]")
        if i >= 0 and j > i:
            s = s[i:j + 1]
    try:
        raw = json.loads(s)
        assert isinstance(raw, list) and raw
    except (json.JSONDecodeError, ValueError, AssertionError) as exc:
        raise DuoError(f"planner returned no usable JSON: {exc}")
    out: list[Subtask] = []
    ids: set[int] = set()
    for k, item in enumerate(raw[:6], start=1):
        if not isinstance(item, dict):
            continue
        who = str(item.get("assignee", "")).upper()
        if who not in allowed:
            who = next(iter(allowed))
        sid = int(item.get("id", k))
        if sid in ids:
            sid = max(ids) + 1
        ids.add(sid)
        out.append(Subtask(
            id=sid,
            title=str(item.get("title", f"subtask {sid}"))[:120],
            brief=str(item.get("brief", ""))[:2000],
            assignee=who,
            files=[str(f) for f in (item.get("files") or []) if str(f).strip()],
            deps=[int(d) for d in (item.get("deps") or [])
                  if isinstance(d, (int, float, str)) and str(d).isdigit()]))
    ids = {t.id for t in out}
    for t in out:                       # drop dangling deps and self-deps
        t.deps = [d for d in t.deps if d in ids and d != t.id]
    if not out:
        raise DuoError("planner JSON contained no valid subtasks")
    return out


def fallback_plan(task: str, allowed: set[str]) -> list[Subtask]:
    """No planner available — an honest default: build, then review."""
    if allowed == {"CODEX"} or allowed == {"CLAUDE"}:
        who = next(iter(allowed))
        return [Subtask(id=1, title="do the mission", brief=task, assignee=who)]
    return [
        Subtask(id=1, title="implement the mission", brief=task,
                assignee="CODEX"),
        Subtask(id=2, title="review, harden and test the implementation",
                brief=(f"Review everything your partner just changed for: {task}. "
                       "Fix real problems you find and add/extend tests."),
                assignee="CLAUDE", deps=[1]),
    ]


def _norm(p: str) -> str:
    return p.replace("\\", "/").strip("/").lower()


def scopes_overlap(a: list[str], b: list[str]) -> bool:
    """Empty scope means 'whole repo' and conflicts with everything."""
    if not a or not b:
        return True
    for x in map(_norm, a):
        for y in map(_norm, b):
            if x == y or x.startswith(y + "/") or y.startswith(x + "/"):
                return True
    return False


# ═══════════════════════════════════════════════════════════════════════
#  The job — state dir, blackboard, mailboxes, the round loop.
# ═══════════════════════════════════════════════════════════════════════

class DuoJob:
    def __init__(self, task: str, repo: Path, *,
                 agents: Optional[dict[str, CliAgent]] = None,
                 plan: Optional[list[Subtask]] = None,
                 rounds: int = 4, run_timeout: int = 900,
                 test_cmd: str = "", allow_dirty: bool = False,
                 single: str = "", unattended: bool = False,
                 max_turns: int = 30, quiet: bool = False):
        self.task = task.strip()
        self.repo = Path(repo).resolve()
        if not self.repo.is_dir():
            # Caught here, not in prepare(): --plan-only skips prepare() and
            # would otherwise die with a raw WinError 267 traceback.
            raise DuoError(f"--repo {self.repo} is not an existing folder "
                           f"(cd into your repo and drop --repo to use it)")
        self.rounds = max(1, rounds)
        self.run_timeout = run_timeout
        self.test_cmd = test_cmd.strip()
        self.allow_dirty = allow_dirty
        self.quiet = quiet
        self.job_id = time.strftime("%m%d-%H%M") + "-" + uuid.uuid4().hex[:4]
        self.agents = agents or {
            "CLAUDE": ClaudeAgent(unattended=unattended, max_turns=max_turns),
            "CODEX": CodexAgent(unattended=unattended, max_turns=max_turns),
        }
        if single:
            single = single.upper()
            if single not in self.agents:
                raise DuoError(f"--single must be one of {list(self.agents)}")
            self.agents = {single: self.agents[single]}
        self.plan: list[Subtask] = plan or []
        self.state = self.repo / STATE_DIRNAME / self.job_id
        self.branch = ""
        self.orig_branch = ""
        self.base_rev = ""
        self.test_summary = ""
        self.events: list[str] = []
        self.dead_agents: dict[str, str] = {}   # name -> why it died

    # ── logging ─────────────────────────────────────────────────────────
    def log(self, agent: str, kind: str, detail: str) -> None:
        line = f"[{time.strftime('%H:%M:%S')}] [{agent:<6}] {kind:<9} {detail}"
        self.events.append(line)
        if not self.quiet:
            print("  " + line, flush=True)
        try:
            with open(self.state / "blackboard.md", "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass

    # ── mailboxes ───────────────────────────────────────────────────────
    def inbox(self, agent: str) -> Path:
        return self.state / f"mail_to_{agent.lower()}.md"

    def inbox_size(self, agent: str) -> int:
        p = self.inbox(agent)
        return p.stat().st_size if p.exists() else 0

    # ── setup ───────────────────────────────────────────────────────────
    def prepare(self) -> None:
        alive = {n: a for n, a in self.agents.items() if a.available()}
        if not alive:
            raise DuoError("no agent CLI available — run `duo doctor`")
        self.agents = alive
        rc, _ = _git(self.repo, "rev-parse", "--git-dir")
        if rc != 0:
            raise DuoError(f"{self.repo} is not a git repository")
        rc, out = _git(self.repo, "status", "--porcelain")
        if out.strip() and not self.allow_dirty:
            raise DuoError(
                "repo has uncommitted changes — commit/stash them or pass "
                "--allow-dirty (the duo branch would sweep them in)")
        _, self.orig_branch = _git(self.repo, "rev-parse", "--abbrev-ref", "HEAD")
        self.orig_branch = self.orig_branch.strip()
        _, self.base_rev = _git(self.repo, "rev-parse", "HEAD")
        self.base_rev = self.base_rev.strip()
        slug = re.sub(r"[^a-z0-9]+", "-", self.task.lower())[:24].strip("-")
        self.branch = f"duo/{slug}-{self.job_id[-4:]}"
        rc, out = _git(self.repo, "checkout", "-b", self.branch)
        if rc != 0:
            raise DuoError(f"could not create branch {self.branch}: {out.strip()}")
        self.state.mkdir(parents=True, exist_ok=True)
        exclude = self.repo / ".git" / "info" / "exclude"
        try:
            txt = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
            have = set(txt.splitlines())
            missing = [p for p in (STATE_DIRNAME + "/", *ARTIFACT_PATTERNS)
                       if p not in have]
            if missing:
                exclude.parent.mkdir(parents=True, exist_ok=True)
                exclude.write_text(
                    txt.rstrip("\n") + "\n# added by DUO\n"
                    + "\n".join(missing) + "\n", encoding="utf-8")
        except OSError:
            pass
        (self.state / "blackboard.md").write_text(
            f"# DUO job {self.job_id}\n\nMISSION: {self.task}\n"
            f"BRANCH: {self.branch}\nAGENTS: {', '.join(self.agents)}\n\n",
            encoding="utf-8")
        for a in self.agents:
            self.inbox(a).write_text(
                f"<!-- messages for {a} from its partner; newest at bottom -->\n",
                encoding="utf-8")
        self.log("DUO", "mission", self.task)

    # ── planning ────────────────────────────────────────────────────────
    def make_plan(self) -> list[Subtask]:
        if self.plan:
            return self.plan
        for name in ("CLAUDE", "CODEX"):
            agent = self.agents.get(name)
            if not agent:
                continue
            # Rebuilt per planner: if CLAUDE turned out dead, CODEX must plan
            # for the agents that really exist, not hand work to a corpse.
            allowed = set(self.agents)
            single_clause = (
                f"ONLY the agent {next(iter(allowed))} is available; assign "
                f"everything to it." if len(allowed) == 1 else "")
            prompt = PLANNER_PROMPT.format(
                claude_str=STRENGTHS["CLAUDE"], codex_str=STRENGTHS["CODEX"],
                single_clause=single_clause, task=self.task)
            self.log("DUO", "planning", f"asking {name} to draft the plan")
            out = agent.run(prompt, self.repo, self.state,
                            timeout=min(self.run_timeout, 300))
            if out.auth_dead:
                self._kill_agent(name, "not logged in — dropped before planning")
                continue
            try:
                self.plan = parse_plan(out.final_message, allowed)
                self.log("DUO", "plan", f"{len(self.plan)} subtask(s) via {name}")
                return self.plan
            except DuoError as exc:
                self.log(name, "plan-fail", str(exc)[:100])
        allowed = set(self.agents)
        if not allowed:
            raise DuoError("no usable agent — every CLI failed to authenticate; "
                           "run `duo doctor --probe`")
        self.plan = fallback_plan(self.task, allowed)
        self.log("DUO", "plan", f"fallback plan ({len(self.plan)} subtask(s))")
        return self.plan

    # ── scheduling ──────────────────────────────────────────────────────
    def _runnable(self) -> dict[str, Subtask]:
        """Pick at most one subtask per agent this round; defer scope clashes."""
        done = {t.id for t in self.plan if t.status == "done"}
        picked: dict[str, Subtask] = {}
        for t in self.plan:
            if t.status != "pending" or t.assignee not in self.agents:
                continue
            if any(d not in done for d in t.deps):
                continue
            if t.assignee in picked:
                continue
            if any(scopes_overlap(t.files, o.files) for o in picked.values()):
                continue
            picked[t.assignee] = t

        # Safety net: if an agent would sit idle while its partner holds another
        # independent, scope-disjoint subtask, hand that work over. A planner
        # that stacks every parallel-able subtask on one agent turns a pair into
        # a queue — the whole point of DUO is both working at once.
        for agent in [a for a in self.agents if a not in picked]:
            if not picked:
                break                      # nothing running: nothing to balance
            for t in self.plan:
                if t.status != "pending" or any(t is p for p in picked.values()):
                    continue
                if any(d not in done for d in t.deps):
                    continue
                if any(scopes_overlap(t.files, o.files) for o in picked.values()):
                    continue
                self.log("DUO", "rebalance",
                         f"[{t.id}] {t.assignee} -> {agent} (partner idle; "
                         f"runs in parallel instead of next round)")
                t.assignee = agent
                picked[agent] = t
                break
        return picked

    def _requeue_blocked(self) -> None:
        for t in self.plan:
            if t.status == "blocked" and \
                    self.inbox_size(t.assignee) > t.last_inbox_size:
                t.status = "pending"
                self.log("DUO", "requeue",
                         f"[{t.id}] {t.assignee} has new mail — unblocked")

    # ── prompts ─────────────────────────────────────────────────────────
    def _prompt_for(self, t: Subtask, rnd: int,
                    parallel: Optional[Subtask]) -> str:
        partner = next((n for n in ("CLAUDE", "CODEX") if n != t.assignee),
                       "partner")
        new_mail = self.inbox_size(t.assignee) > t.last_inbox_size >= 0
        scope = ", ".join(t.files) if t.files else \
            "whatever the subtask honestly needs (stay minimal)"
        par = (f"{parallel.assignee} is working [{parallel.id}] "
               f"'{parallel.title}' IN PARALLEL right now — do not touch its "
               f"scope: {', '.join(parallel.files) or 'unknown'}"
               if parallel else "no one else is editing right now")
        fail_note = f"\nPREVIOUS ATTEMPT FAILED: {t.note}" if t.note and \
            t.attempts > 0 else ""
        tests = f"\nORCHESTRATOR TEST RESULTS (fix failures first):\n" \
                f"{self.test_summary}" if self.test_summary else ""
        return f"""You are {t.assignee}, one of two coding agents (CLAUDE = Claude Code, CODEX = OpenAI Codex) on one job, orchestrated by DUO. Your strengths: {STRENGTHS.get(t.assignee, 'general')}. Round {rnd}/{self.rounds}.

MISSION: {self.task}
YOUR SUBTASK [{t.id}] {t.title}:
{t.brief}
FILE SCOPE (stay inside it): {scope}
PARALLEL WORK: {par}{fail_note}{tests}

TEAM PROTOCOL — read before working:
- Shared blackboard (context + event log): {self.state / 'blackboard.md'}
- YOUR INBOX (partner may have answered/asked you): {self.inbox(t.assignee)}{'  << NEW MAIL — read it first' if new_mail else ''}
- To ask {partner} something or hand over info, APPEND (never overwrite) to: {self.inbox(partner)}
  Format:  ### from {t.assignee} @ round {rnd} re [{t.id}]  then your message.
- NEVER run git commit/push/checkout — the orchestrator commits for you.
- Do not touch files under {STATE_DIRNAME}/ except the mailbox/blackboard files named above.

End your FINAL message with exactly these two lines:
DUO_STATUS: done|blocked|failed
DUO_NOTE: <one line — what you did, or (if blocked) what you need from {partner}, which you have ALSO written to their inbox>"""

    # ── round mechanics ─────────────────────────────────────────────────
    def _status_paths(self) -> set[str]:
        """Worktree paths git currently sees as dirty/untracked."""
        _, out = _git(self.repo, "status", "--porcelain")
        paths: set[str] = set()
        for line in out.splitlines():
            p = line[3:].strip().strip('"')
            if "->" in p:                       # renames: take the destination
                p = p.split("->")[-1].strip()
            if p:
                paths.add(_norm(p))
        return paths

    def _touched_scope(self, t: Subtask, before: set[str],
                       after: set[str]) -> bool:
        """Did this agent actually change anything it was asked to?

        Each round starts from a committed (clean) tree and parallel subtasks
        are scope-disjoint, so new dirty paths attribute cleanly.
        """
        new = after - before
        if not t.files:
            return bool(new)
        return any(scopes_overlap([p], t.files) for p in new)

    def _run_one(self, t: Subtask, rnd: int,
                 parallel: Optional[Subtask]) -> tuple[Subtask, RunOutcome]:
        agent = self.agents[t.assignee]
        prompt = self._prompt_for(t, rnd, parallel)
        pre_inbox = self.inbox_size(t.assignee)
        before = self._status_paths()
        out = agent.run(prompt, self.repo, self.state, timeout=self.run_timeout)
        out.made_changes = self._touched_scope(t, before, self._status_paths())
        t.last_inbox_size = pre_inbox
        tr = self.state / "transcripts"
        tr.mkdir(exist_ok=True)
        (tr / f"r{rnd}_{t.assignee.lower()}_{t.id}.md").write_text(
            f"# [{t.id}] {t.title} — {t.assignee}, round {rnd}\n\n"
            f"## prompt\n{prompt}\n\n## final message ({out.seconds:.0f}s)\n"
            f"{out.final_message}\n", encoding="utf-8")
        return t, out

    def _apply_outcome(self, t: Subtask, out: RunOutcome) -> None:
        if out.auth_dead:
            self._kill_agent(t.assignee, "CLI unusable (not logged in?)")
            return
        marker = out.marker
        if not marker:
            # No contract marker. Trust an exit-0 run ONLY if it actually
            # changed something in its scope — a silent no-op (mangled prompt,
            # refused permission, agent gave up) is a failure, not success.
            marker = "done" if (out.ok and out.made_changes is not False) \
                else "failed"
            if marker == "failed" and out.ok:
                self.log(t.assignee, "no-op",
                         f"[{t.id}] finished without a marker and changed "
                         f"nothing in scope — treating as failed")
        note = out.note or out.final_message[-200:].replace("\n", " ")
        if marker == "done":
            t.status, t.note = "done", note
        elif marker == "blocked":
            t.status, t.note = "blocked", note
        else:
            t.attempts += 1
            if t.attempts >= 2:
                t.status, t.note = "failed", note
            else:
                t.status, t.note = "pending", f"retry after: {note[:300]}"
        self.log(t.assignee, "result",
                 f"[{t.id}] {marker} ({out.seconds:.0f}s) :: {note[:90]}")

    def _kill_agent(self, name: str, why: str) -> None:
        self.log(name, "dead", why)
        self.dead_agents[name] = why
        self.agents.pop(name, None)
        survivor = next(iter(self.agents), "")
        for t in self.plan:
            if t.assignee == name and t.status in ("pending", "blocked"):
                if survivor:
                    t.assignee, t.status = survivor, "pending"
                    self.log("DUO", "reassign", f"[{t.id}] -> {survivor}")
                else:
                    t.status, t.note = "failed", why

    def _commit_round(self, rnd: int) -> None:
        _git(self.repo, "add", "-A")
        rc, out = _git(self.repo, "status", "--porcelain")
        if not out.strip():
            return
        titles = "; ".join(f"[{t.id}] {t.title}" for t in self.plan
                           if t.status == "done")[:150]
        rc, out = _git(self.repo, "commit", "-m",
                       f"duo({self.job_id}) round {rnd}: {titles or 'progress'}")
        self.log("DUO", "commit", f"round {rnd} "
                 f"({'ok' if rc == 0 else 'FAILED: ' + out.strip()[:80]})")

    def _run_tests(self) -> None:
        if not self.test_cmd:
            return
        self.log("DUO", "testing", self.test_cmd)
        rc, out = _spawn(["cmd", "/c", self.test_cmd] if os.name == "nt"
                         else ["sh", "-c", self.test_cmd],
                         cwd=str(self.repo), timeout=600)
        tail = out.strip()[-1500:]
        self.test_summary = f"$ {self.test_cmd}\nexit {rc}\n{tail}"
        self.log("DUO", "tests", "PASS" if rc == 0 else f"FAIL (exit {rc})")

    # ── the loop ────────────────────────────────────────────────────────
    def _abandon(self) -> None:
        """Planning failed before any work happened: put the human back on
        their branch and remove the duo branch — only if it is still empty."""
        if self.orig_branch and self.orig_branch != "HEAD":
            _git(self.repo, "checkout", self.orig_branch)
            _, ahead = _git(self.repo, "rev-list", "--count",
                            f"{self.base_rev}..{self.branch}")
            if ahead.strip() == "0":
                _git(self.repo, "branch", "-D", self.branch)

    def run(self) -> bool:
        self.prepare()
        try:
            self.make_plan()
        except DuoError:
            self._abandon()
            raise
        for t in self.plan:
            self.log("DUO", "assign",
                     f"[{t.id}] {t.title} -> {t.assignee} "
                     f"(deps {t.deps or '—'}; scope {', '.join(t.files) or '*'})")
        rnd = 0
        while rnd < self.rounds:
            rnd += 1
            if (self.state / "STOP").exists():
                self.log("DUO", "stop", "STOP file found — halting")
                break
            self._requeue_blocked()
            batch = self._runnable()
            if not batch:
                if any(t.status == "blocked" for t in self.plan):
                    self.log("DUO", "deadlock",
                             "blocked tasks with no new mail — forcing requeue")
                    for t in self.plan:
                        if t.status == "blocked":
                            t.status, t.last_inbox_size = "pending", -1
                    continue
                break
            self.log("DUO", "round", f"{rnd}/{self.rounds}: " + ", ".join(
                f"{t.assignee}[{t.id}]" for t in batch.values()))
            items = list(batch.values())
            with ThreadPoolExecutor(max_workers=len(items)) as pool:
                futs = [pool.submit(self._run_one, t, rnd,
                                    next((o for o in items if o is not t), None))
                        for t in items]
                results = [f.result() for f in futs]
            for t, out in results:
                self._apply_outcome(t, out)
            self._commit_round(rnd)
            if all(t.status in ("done", "failed") for t in self.plan):
                break
            self._run_tests()
        if self.test_cmd and any(t.status == "done" for t in self.plan):
            self._run_tests()          # final verdict on the finished state
        return self._finalize()

    # ── wrap-up ─────────────────────────────────────────────────────────
    def _finalize(self) -> bool:
        ok = all(t.status == "done" for t in self.plan) and \
            (not self.test_cmd or self.test_summary.startswith(
                f"$ {self.test_cmd}\nexit 0"))
        _, log = _git(self.repo, "log", "--oneline", f"{self.base_rev}..HEAD")
        _, stat = _git(self.repo, "diff", "--stat", self.base_rev, "HEAD")
        lines = [
            "", "=" * 66,
            f" DUO job {self.job_id} — {'COMPLETE' if ok else 'PARTIAL/FAILED'}",
            "=" * 66,
            f" mission : {self.task}",
            *[f" WARNING : ran WITHOUT {n} ({why}) — its work went to the "
              f"other agent. Re-auth: {REAUTH_HINT.get(n, 'log in again')}"
              for n, why in self.dead_agents.items()],
            f" branch  : {self.branch}   (base {self.base_rev[:8]})",
            " subtasks:"]
        for t in self.plan:
            lines.append(f"   [{t.id}] {t.status.upper():<8} {t.assignee:<6} "
                         f"{t.title} :: {t.note[:70]}")
        if self.test_cmd:
            first = self.test_summary.splitlines()[1] if self.test_summary else "?"
            lines.append(f" tests   : {first}")
        if log.strip():
            lines.append(" commits :")
            lines += [f"   {sha_line}" for sha_line in log.strip().splitlines()]
        if stat.strip():
            lines.append(" diffstat: " + stat.strip().splitlines()[-1].strip())
        # Restore the branch the human started on. Untracked files (the
        # __pycache__/.pytest_cache our own --test-cmd just created) do NOT
        # block a checkout, so only real uncommitted TRACKED edits stop us —
        # and when something does, say so instead of silently parking them on
        # the duo branch.
        _, out = _git(self.repo, "status", "--porcelain")
        tracked_dirt = [ln for ln in out.splitlines()
                        if ln.strip() and not ln.startswith("??")]
        restored = False
        if not tracked_dirt and self.orig_branch and self.orig_branch != "HEAD":
            rc, msg = _git(self.repo, "checkout", self.orig_branch)
            restored = rc == 0
            if not restored:
                lines.append(f" NOTE: still on '{self.branch}' — could not "
                             f"switch back: {msg.strip().splitlines()[-1][:70]}")
        elif tracked_dirt:
            lines.append(f" NOTE: still on '{self.branch}' — "
                         f"{len(tracked_dirt)} uncommitted change(s) in the "
                         f"tree. Commit or stash, then: "
                         f"git checkout {self.orig_branch}")
        if restored:
            lines.append(f" you are back on '{self.orig_branch}'. Review with:")
            lines.append(f"   git diff {self.orig_branch}...{self.branch}")
            lines.append(f"   git merge {self.branch}        (when happy)")
        else:
            lines.append(f" review with: git diff {self.orig_branch}..."
                         f"{self.branch}")
        summary = "\n".join(lines)
        (self.state / "SUMMARY.md").write_text(summary, encoding="utf-8")
        print(summary)
        return ok


# ═══════════════════════════════════════════════════════════════════════
#  doctor + CLI
# ═══════════════════════════════════════════════════════════════════════

def doctor(probe: bool = False) -> int:
    print("DUO doctor — the two contractors\n")
    cl, cx = ClaudeAgent(), CodexAgent()
    cl_auth: Optional[bool] = None          # None == not checked (no --probe)
    cx_auth: Optional[bool] = None
    print(f"  CLAUDE binary : {cl.binary or 'NOT FOUND'}")
    if cl.available():
        print(f"         version: {cl.version()}")
        if probe:
            out = cl.run("Reply with exactly: OK", Path.cwd(),
                         Path.cwd(), timeout=120)
            cl_auth = out.ok and not out.auth_dead
            print(f"         auth   : {'logged in' if cl_auth else 'NOT logged in — run: claude setup-token (long-lived) or claude auth login'}")
            if not cl_auth:
                why = (out.final_message or "").strip().splitlines()
                print(f"         reason : {why[0][:110] if why else 'no output'}")
        else:
            print("         auth   : unknown — `duo doctor --probe` "
                  "checks it (uses one tiny request)")
    else:
        print("         install: npm install -g @anthropic-ai/claude-code")
    print(f"  CODEX  binary : {cx.binary or 'NOT FOUND'}")
    if cx.available():
        print(f"         version: {cx.version()}")
        status = cx.login_status()
        low = status.lower()
        cx_auth = "logged in" in low and "not logged in" not in low
        print(f"         auth   : {status}")
    else:
        print("         install: npm install -g @openai/codex  (or the Codex app)")
    # "ready" must mean BOTH agents can actually work. Installed-but-logged-out
    # is not ready: DUO would silently degrade to a solo run.
    if not (cl.available() and cx.available()):
        verdict, ok = "NOT ready — install the missing CLI(s) above", False
    elif cl_auth is False or cx_auth is False:
        verdict, ok = ("NOT ready — log in the CLI(s) marked above "
                       "(otherwise DUO runs with one agent)"), False
    elif cl_auth is None:
        verdict, ok = ("both installed; Claude's login unchecked — run "
                       "`duo doctor --probe`"), True
    else:
        verdict, ok = ("ready — both agents installed and logged in "
                       "(each burns its own plan/API quota)"), True
    print(f"\n  verdict: {verdict}")
    return 0 if ok else 1


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="duo", description=__doc__.split("\n")[1])
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("doctor", help="check both CLIs + auth")
    d.add_argument("--probe", action="store_true",
                   help="verify Claude login with one tiny request")
    r = sub.add_parser("run", help="run a duo job")
    r.add_argument("task")
    r.add_argument("--repo", default=".", help="target git repo (default: cwd)")
    r.add_argument("--rounds", type=int, default=4)
    r.add_argument("--timeout", type=int, default=900,
                   help="seconds per agent run (default 900)")
    r.add_argument("--test-cmd", default="",
                   help='verification command, e.g. "python -m pytest -q"')
    r.add_argument("--single", default="", choices=["", "CLAUDE", "CODEX"],
                   help="use only one agent")
    r.add_argument("--allow-dirty", action="store_true")
    r.add_argument("--unattended", action="store_true",
                   help="unlock full shell for agents (sandboxes off — trust it)")
    r.add_argument("--plan-only", action="store_true",
                   help="print the plan and exit without editing anything")
    r.add_argument("--max-turns", type=int, default=30)
    args = ap.parse_args(argv)

    if args.cmd == "doctor":
        return doctor(probe=args.probe)

    try:
        job = DuoJob(args.task, Path(args.repo), rounds=args.rounds,
                     run_timeout=args.timeout, test_cmd=args.test_cmd,
                     allow_dirty=args.allow_dirty, single=args.single,
                     unattended=args.unattended, max_turns=args.max_turns)
        if args.plan_only:
            job.state = Path(os.environ.get("TEMP", ".")) / "duo_plan"
            job.state.mkdir(parents=True, exist_ok=True)
            job.agents = {n: a for n, a in job.agents.items() if a.available()}
            if not job.agents:
                raise DuoError("no agent CLI available — see doctor")
            for t in job.make_plan():
                print(f"  [{t.id}] {t.assignee:<6} {t.title}"
                      f"  (deps {t.deps or '—'}; scope "
                      f"{', '.join(t.files) or '*'})\n        {t.brief[:160]}")
            return 0
        return 0 if job.run() else 1
    except DuoError as exc:
        print(f"duo: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
