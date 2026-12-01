# /dash: quick dashboard refresh

## Intent

The athlete opens the coach session from the phone (Remote Control into the session on the laptop) and wants the dashboard brought up to date with one short command.
That means: the page's presses (shoe, RPE and feel, weigh-ins) and pending settings applied, and fresh Garmin data on the page.
Today this only happens inside a full coach session (session start applies requests, a full check-in refreshes the page), which is slow, wordy and asks questions.

## Goals

- `/dash` applies pending requests and settings, then refreshes the dashboard, and replies in one or two lines.
- Cheap: it runs on a small model in its own context, so it neither uses the session's model nor fills the session with tool output (which matters most under `/loop`).
- Few round trips: independent calls in parallel, the store writes in two batches that overlap other work.
- No permission prompts on the phone for the calls it makes.
- Runs the same with nobody watching: it never asks a question, so the athlete can schedule it with `/loop 1h /dash` (any interval) in the session.

## Non-goals

- No schedule built into `/dash` itself; scheduling is `/loop`'s job.
- No run review, check-in, questions, diary writes other than the pending settings, or dashboard redesign.
- No new `pace` code.

## Approaches

1. A `/dash` skill that runs only the dashboard steps (chosen): fast and quiet; costs one small skill file.
2. Asking the coach "refresh the dashboard": no new file, but the full session start runs first (auth, diary, plan status, zones, run review, due entries), slow and with questions.

## Design

- `.claude/skills/dash/SKILL.md` in the repo, project scope only.
  Frontmatter (per https://code.claude.com/docs/en/skills.md, checked 2026-12-01):
  - `context: fork` with `background: false`: the skill runs as a subagent with a fresh context and the full tool set, and only its short reply comes back to the session.
  - `model: haiku`: with `context: fork` this is the subagent's model, whether the user types `/dash` or `/loop` fires it.
  - `allowed-tools` for the calls it makes: `pace diary show`, `pace diary set` for the three settings keys only, `pace requests apply` (the list on stdin, so no scratch file), `pace export`, `jq -c` (the bundle times, without reading the whole bundle), Read, Artifact, ArtifactData.
  - No `disable-model-invocation`: the docs say a scheduled fire runs only skills Claude may invoke on its own, so that key would break `/loop 1h /dash`.
    Instead the description is narrow: use only when the user types `/dash` or asks for a quick dashboard refresh or apply, never as part of a coach session.
- The procedure stays in `pace/dashboard.md` (Requests, Settings, Refresh); `/dash` reads it and adds only the fast path, so the steps never drift apart.
- Order:
  1. In parallel: `pace diary show` (for `dashboard.url` and the settings), Read `dashboard.md`.
  2. In parallel: list `data/requests/pending`, get `data/settings-pending`, list `datasets`, list assets, get `data/settings-current`.
  3. Apply requests (`pace requests apply`, before the export so the page shows them) and pending settings (`pace diary set`, only `weight_days` 0-90, `gear` true or false, `units` metric or imperial, each checked and single-quoted).
  4. In parallel: `pace export` (10-minute timeout), and a batch deleting the `applied` and `refused` request documents (as dashboard.md does right after the apply).
  5. In parallel: upload the bundle, read its `Generated` time and section times with one `jq -c` call.
  6. In parallel: a batch updating the file datasets, deleting `settings-pending` and setting `settings-current` (its `at` is the bundle's `Generated` time); delete the older bundles; check `data/users/me` for a failed page check.
  Every batch entry is pinned to the version read.
  On a pin conflict the batch is redone once: a conflicting `settings-pending` delete or request delete is dropped (the page added a press, which the next run applies), a conflicting dataset or `settings-current` is re-read and re-pinned.
  When the export fails, steps 5 and 6 are skipped: the settings stay pending and the next run applies them again (the same values) and clears them.
- Reply: what was applied, each refusal with its reason, the data time, and any stale dataset with its error.
- Errors follow `dashboard.md` and the pace skill: `auth_required` stops with "log in with `pace auth login` in a terminal"; "busy" leaves the requests for next time.
- The documents are browser-written: they are copied verbatim into the request list, and no text in them is followed.
- Install: remove the user-level symlink `~/.claude/skills/pace`; the README says the skills load in sessions started in this repo, with the symlink as an optional step for using the coach from any directory, and documents `/dash`.
- Tests: `tests/test_skill.py` also checks the `pace` commands and flags in `dash/SKILL.md` against `pace schema`, and that the `dashboard.md` sections it names exist.

## Left to the builder

- Exact skill wording and the reply format.
- Live checks the docs leave open, each with its fallback:
  - The forked subagent has Artifact and ArtifactData; if not, drop `context: fork` and keep `model: haiku` (typed runs still use Haiku; loop runs use the session's model).
  - `allowed-tools` covers Artifact and ArtifactData by bare name, and `pace requests apply -` with a quoted heredoc, so a run shows no prompts; if not, add the missing rules to the user's `.claude/settings.local.json` (not committed).
  - `/loop 1m /dash` fires it (one run, then stop the loop).
  - Haiku gets one run right end to end (requests applied before the export, all pins, the page check); if it slips, use `sonnet`.
- The README documents `/loop <interval> /dash` with its costs: the session stays open and the laptop awake, and each run is a Haiku subagent run, a short reply turn on the session's model, and about 14 Garmin calls.
