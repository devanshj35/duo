# DUO

One mission, two coding agents. DUO hires **Claude Code** and **OpenAI Codex**
onto the same job in any git repo: it plans the mission into subtasks, assigns
each to whichever agent is best at it, runs both CLIs headless **in parallel**
on disjoint file scopes, and lets them ask each other questions through file
mailboxes on a shared blackboard — without ever interrupting each other's runs.

```
you ──mission──▶ DUO planner ──▶ [1] scaffold API        ──▶ CODEX ─┐  parallel,
                                 [2] tests + review (dep) ──▶ CLAUDE ─┘  mailboxes
                                          │
                    orchestrator commits each round on duo/<job>,
                    runs your --test-cmd, you review & merge
```

## Why it's safe to point at real repos

- **Agents never commit.** The orchestrator commits once per round on a
  dedicated `duo/<job>` branch, then puts you back on your branch. You review
  with `git diff` and merge only when happy.
- Refuses to start on a dirty repo (unless `--allow-dirty`).
- Agents' shell access stays locked down by default; DUO itself runs your
  `--test-cmd` between rounds and feeds failures into the next round's
  prompts. `--unattended` unlocks the shell if you trust the job.
- Drop a file named `STOP` in `.duo/<job>/` to halt at the next round boundary.

## How they cooperate

Each agent gets a protocol block in its prompt: the shared blackboard, its own
inbox file, and its partner's inbox to append questions/handovers to. An agent
that needs something ends its run with `DUO_STATUS: blocked` — DUO re-runs it
as soon as the partner's reply lands in its inbox. Overlapping file scopes are
automatically serialized; a CLI that dies (logged out, missing) has its work
reassigned to the survivor.

## Install

```
pip install -e .
```

Needs both CLIs on the machine (`duo doctor` tells you what's missing):

- Claude Code: `npm install -g @anthropic-ai/claude-code`, then authenticate
  with `claude setup-token` (a long-lived token meant for headless use). A
  plain `claude auth login` works too, but it lapses after weeks without use —
  when that happens DUO drops Claude, hands its work to Codex, and the summary
  says `WARNING : ran WITHOUT CLAUDE` so a solo run never passes for a duo.
- Codex: the Codex app or `npm install -g @openai/codex`, logged in

Both burn their own plan/API quota — aim DUO at real work.

## Use

```
duo doctor --probe                          # check both CLIs + auth
duo run "add a /health endpoint with tests" --repo D:\path\to\repo
duo run "..." --plan-only                   # preview the split, no edits
duo run "..." --single CODEX                # one agent only
duo run "..." --test-cmd "python -m pytest -q"
duo run "..." --rounds 6 --timeout 1200 --unattended
```

Everything a job produces lives in `.duo/<job-id>/` inside the target repo
(git-excluded): `blackboard.md`, both mailboxes, per-run transcripts, and
`SUMMARY.md`.

## Tests

```
python tests/test_duo.py
```

Scripted fake agents drive the real scheduling/mailbox/commit machinery in
throwaway repos — no API calls, no quota.

Live smoke test (real agents, uses a little quota on both plans), from a
window where `duo doctor --probe` says ready:

```
& .\scripts\smoke.ps1      # from the repo root
```

A healthy pair shows `round 1/3: CLAUDE[..], CODEX[..]`: both agents working
in the same round.
