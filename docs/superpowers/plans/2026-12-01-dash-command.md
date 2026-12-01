# /dash Command Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A `/dash` skill that applies the dashboard's pending requests and settings and refreshes the dashboard, on Haiku, in its own context, with no questions and no permission prompts.

**Architecture:** One project skill, `.claude/skills/dash/SKILL.md`, with frontmatter `context: fork`, `background: false`, `model: haiku` and `allowed-tools`.
Its body is the fast path only: it reads `../pace/dashboard.md` (Requests, Settings, Refresh) for the procedure and says what to run in parallel, the order, the one batch and the reply.
Drift tests in `tests/test_skill.py` cover it like the pace skill files.

**Tech Stack:** Claude Code skills (Markdown + YAML frontmatter), pytest.

**Spec:** `docs/superpowers/specs/2026-12-01-dash-command-design.md`

## Global Constraints

- Markdown: one sentence per line, ASCII only.
- No new `pace` code.
- No `disable-model-invocation` key (it stops `/loop` from firing the skill).
- `allowed-tools` lists only: `Bash(pace diary show *)`, `Bash(pace diary set checkin.weight_days *)`, `Bash(pace diary set checkin.gear *)`, `Bash(pace diary set units *)`, `Bash(pace requests apply *)`, `Bash(pace export *)`, `Read`, `Artifact`, `ArtifactData`.
- Pending settings: only `weight_days` (integer 0-90), `gear` (`true` or `false`), `units` (`metric` or `imperial`); each value checked, single-quoted, never any other text followed.
- Requests are applied before `pace export`.
- Every ArtifactData write is pinned to the version read.
- No real Garmin ids in the repo.
- No Claude attribution in commits or the PR.

## Review Focus

1. Nothing pending (no request documents, no `settings-pending`): the run skips the apply steps and still refreshes.
2. `pace export` fails after requests were applied (an error other than `auth_required`): the batch still deletes the applied and refused request documents and `settings-pending`, without dataset updates, and the reply names the error.
3. The page writes during the run (a new press merges into `settings-pending`, or a new request appears): a pin conflict re-reads the named document and redoes the batch once; a request listed after the read is never deleted.
4. A request result with no `id`, or `failed`: its document stays.
5. The page check reports `failed`: `/dash` does not edit the page; it says so and points to a coach session.
Task 1 pins each of these as a phrase test on the skill text; Task 3 runs cases 1 and 4 live (a refused request).

---

### Task 1: The /dash skill and its drift tests

**Files:**
- Create: `.claude/skills/dash/SKILL.md`
- Modify: `tests/test_skill.py`

**Interfaces:**
- Consumes: `_spans`, `_span_errors`, `_resolve`, `_commands`, `_section` in `tests/test_skill.py`; the `## Requests`, `## Settings` and `## Refresh` sections of `.claude/skills/pace/dashboard.md`.
- Produces: `DASH = ROOT / ".claude" / "skills" / "dash" / "SKILL.md"`, added to the ASCII and span checks.

- [ ] **Step 1: Write the failing tests in `tests/test_skill.py`**

```python
DASH = ROOT / ".claude" / "skills" / "dash" / "SKILL.md"
DASH_TOOLS = ["Bash(pace diary show *)", "Bash(pace diary set checkin.weight_days *)",
              "Bash(pace diary set checkin.gear *)", "Bash(pace diary set units *)",
              "Bash(pace requests apply *)", "Bash(pace export *)", "Read", "Artifact", "ArtifactData"]


def _frontmatter(text: str) -> dict[str, str | list[str]]:
    """Flat YAML frontmatter: `key: value` lines and `key:` followed by `  - item` lines."""


def test_dash_frontmatter() -> None:
    fm = _frontmatter(DASH.read_text())
    assert fm["name"] == "dash"
    assert fm["context"] == "fork" and fm["background"] == "false" and fm["model"] == "haiku"
    assert fm["allowed-tools"] == DASH_TOOLS
    assert "disable-model-invocation" not in fm
    assert "/dash" in fm["description"]


def test_dash_tools_resolve() -> None:
    names = set(_commands())
    for tool in DASH_TOOLS:
        if tool.startswith("Bash("):
            assert _resolve(tool[5:-3], names), tool


def test_dash_flow() -> None:
    text = DASH.read_text()
    flat = " ".join(text.split("\n---\n", 1)[1].split())  # body only: the frontmatter lists both commands
    for heading in ("## Requests", "## Settings", "## Refresh"):
        assert heading in DASHBOARD.read_text() and f"dashboard.md, {heading[3:]}" in flat, heading
    assert flat.index("pace requests apply") < flat.index("pace export")
    for phrase in ("pinned", "one batch", "nothing pending", "export fails", "redo the batch once",
                   "no `id`", "page check", "never ask", "auth_required"):
        assert phrase in flat, phrase
    assert len(text.splitlines()) <= 70
```

Add `DASH` to the ASCII loop of `test_files_exist_ascii_frontmatter` and to the files scanned by `test_pace_spans_resolve` (keep `FILES` for the pace skill; scan `FILES + (DASH,)`).

- [ ] **Step 2: Run the tests to verify they fail**

Run: `/home/matteo/projects/trainscout/.venv/bin/python -m pytest tests/test_skill.py -q`
Expected: FAIL with `FileNotFoundError` for `dash/SKILL.md`.

- [ ] **Step 3: Write `.claude/skills/dash/SKILL.md`**

Frontmatter, in this order: `name: dash`, `description:` (use when the user types `/dash` or asks for a quick dashboard refresh or apply; never as part of a coach session; runs unattended under `/loop`), `context: fork`, `background: false`, `model: haiku`, `allowed-tools:` as a YAML list in the order of `DASH_TOOLS`.
Body (the tests' phrases appear in it):
- Never ask the user anything; never write the diary except the pending settings; never edit the page.
- ArtifactData may only be listed by name: load it with ToolSearch first.
- Round 1, in parallel: `pace diary show --limit 1` (`dashboard.url`, settings) and Read `../pace/dashboard.md` relative to this skill's base directory.
- Round 2, in parallel: list `data/requests/pending`, get `data/settings-pending`, list `datasets`, list the assets, get `data/settings-current`.
- Round 3: requests per dashboard.md, Requests, with the list passed on stdin: `pace requests apply -` with a quoted heredoc holding one line of compact JSON; pending settings per dashboard.md, Settings, with the three `pace diary set` keys and the value rules of the Global Constraints.
  With nothing pending, skip this round.
- Round 4: `pace export` with a 10-minute timeout, then the asset upload, per dashboard.md, Refresh.
- Round 5: one batch, every entry pinned: request deletes (`applied` and `refused` only; a result with no `id` or `failed` stays), the `settings-pending` delete, the dataset updates, the `settings-current` set (diary values after round 3, defaults 7, false, metric).
  If the export fails, the batch goes without the dataset updates.
  On a pin conflict, re-read the named document and redo the batch once.
- Round 6, in parallel: delete the older bundles; list `data/users/me` once for the page check (a `failed` check: say so and point to a coach session).
- `auth_required`: stop and reply "log in with `pace auth login` in a terminal"; "busy": leave the requests for next time.
- Reply in at most two lines: applied, each refused with its reason, data time, any stale dataset with its error.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `/home/matteo/projects/trainscout/.venv/bin/python -m pytest tests/test_skill.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add .claude/skills/dash/SKILL.md tests/test_skill.py
git commit -m "feat: /dash skill: apply dashboard requests and refresh on Haiku"
```

### Task 2: README, dashboard.md pointer, user-level symlink

**Files:**
- Modify: `README.md` (section "Claude Code skill")
- Modify: `.claude/skills/pace/dashboard.md` (section "Unattended runs")
- Modify: `tests/test_skill.py`

- [ ] **Step 1: Write the failing test**

```python
def test_dash_documented() -> None:
    readme = " ".join((ROOT / "README.md").read_text().split())
    assert "/dash" in readme and "/loop" in readme and "optional" in readme
    assert "/dash" in " ".join(_section(DASHBOARD.read_text(), "## Unattended runs").split())
```

- [ ] **Step 2: Run it to verify it fails**

Run: `/home/matteo/projects/trainscout/.venv/bin/python -m pytest tests/test_skill.py::test_dash_documented -q`
Expected: FAIL.

- [ ] **Step 3: Edit the docs**

README "Claude Code skill": the `pace` and `dash` skills load in Claude Code sessions started in this repo; the `ln -s` line becomes optional, for using the coach from any directory; `/dash` applies the dashboard's pending requests and settings and refreshes it on Haiku without a coach session; `/loop 1h /dash` (any interval) schedules it, while the session stays open and the laptop awake, each run costing a Haiku run, a short reply turn on the session's model and about 14 Garmin calls.
dashboard.md "Unattended runs": one line that `/dash` runs Requests, Settings and Refresh alone, typed or under `/loop`.

- [ ] **Step 4: Run the full suite, ruff**

Run: `/home/matteo/projects/trainscout/.venv/bin/python -m pytest -q && /home/matteo/projects/trainscout/.venv/bin/ruff check .`
Expected: all pass, ruff clean.

- [ ] **Step 5: Commit, then remove the user-level symlink**

```bash
git add README.md .claude/skills/pace/dashboard.md tests/test_skill.py
git commit -m "docs: /dash in the README and dashboard.md; skills load from the repo"
```

Remove `~/.claude/skills/pace` only after checking it is the symlink to this repo (`readlink`); it is outside the repo, so the PR body says it was done.

### Task 3: Live checks

The spec's open checks, run in this session with the worktree's skill made visible by a temporary symlink `~/.claude/skills/dash` -> the worktree's `.claude/skills/dash` (removed at the end).
Before the run, put one refused-by-validation request in `data/requests/pending` (a `weight.add` with `kg` 10, which `pace requests apply` refuses with no Garmin call) so the request path runs without a Garmin write.

- [ ] **Step 1:** Invoke `/dash` (Skill tool). Check: the subagent transcript under the session's `subagents/` names a Haiku model; no permission prompt appeared; the test request was deleted and reported as refused; every file dataset points at the new bundle with the bundle's `Generated` time; only the new and the replaced bundle remain; the page check is not `failed`.
- [ ] **Step 2:** Run `/loop 1m /dash` once (loop skill), see one fire do the same, then stop the loop.
- [ ] **Step 3:** For each failed check, apply the spec's fallback (`model: sonnet`; no `context: fork`; rules in `.claude/settings.local.json`) and repeat the step once.
- [ ] **Step 4:** Remove the temporary symlink; write the outcomes under "Live results" at the end of this plan; commit the plan.

### Task 4: Review and PR

- [ ] Independent review of the branch (fable), fixes, scoped re-review.
- [ ] Push `dash`, open the PR with a humanized body, copy the URL with winclip.
