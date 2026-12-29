# Dashboard

## Which page

The profile's `dashboard.url` (`pace diary show`) decides; a folder uses one page, never both.

| `dashboard.url` | Who applies the presses and refreshes |
|---|---|
| `https://claude.ai/...` | you and `/dash`: every section from "The claude.ai page" on |
| `https://<host>.<tailnet>.ts.net[:port]/` | the server (`pace serve`, run by the athlete): only this section |
| unset | nobody: offer either, an artifact (Create) or `pace serve`, which the athlete sets up (https://github.com/MatteoDep/pace/blob/master/README.md#dashboard-on-your-own-devices); once they give you its address, `pace diary set dashboard.url <address>` |

With a `ts.net` address:
- Refresh, wherever a skill asks for one: `pace export` with a 10-minute timeout, nothing to upload and no page to check; the page picks up the new file.
  On `internal` with "busy", run it once more after a minute, then leave it: the server exports every hour.
  Report `auth_required` and stale datasets as in Refresh below.
- Settings: the page writes them to the diary at once; a change made in conversation is `pace diary set` alone.
- Requests: the server applies them; `pace requests list` shows what waits (`waiting`) and what became of the last 50 (`outcomes`).
  Never write a `waiting` request to Garmin yourself, nor run `pace requests apply`: it would be done twice.
  When the athlete now gives another value for the same thing, the older press would overwrite yours: run `pace requests list` again after a minute, and write once the request has left `waiting`; if it still waits, do not write, say so, and suggest pressing the new value on the page (requests run in press order, and a later one never passes an earlier failed one).
- Never open the page's address to read data: use `pace export`, `pace requests list` and the other commands.
- When the page does not open or its data is old, say so and point to the README link above; the server is the athlete's to start.

Add, hide or move a part of this page, on the athlete's request only: edit `layout` in the recipe, never a copy of the page.
1. `pace export --init` writes the default recipe and returns its path (refused, naming the path, when the file exists: edit that one).
2. For data the recipe lacks, add a dataset; `layout` goes next to `datasets` and is the ordered list of all that the page shows (rules: https://github.com/MatteoDep/pace/blob/master/docs/CONTRACT.md#recipe).
   An item is the name of one of the built-in sections: `week`, `weekly_chart`, `plan`, `health`, `predictions`, `activities`.
   Or it is a view of one dataset: `{"title": "Sleep", "dataset": "sleep", "view": "line", "x": "date", "y": ["score"]}`, with view `"line"` or `"bar"`; a `"table"` takes `"columns": [...]` in place of `x` and `y`.
   In a recipe without a `layout`, list the built-in ones too when you add a view: what is not listed is hidden.
3. `pace export --check`, then Refresh.
   The check does not catch a wrong column path, which gives null: for a new dataset look at `stale` and `rows` in the summary, and at its values with `jq -c '.datasets["<id>"].rows[-3:]' PATH` (`path` of the summary).
4. Record a diary `note` with what changed and why.
Another kind of chart or another design is a change to pace itself: say so.

Switching from the claude.ai page, on the athlete's request, once they say the README's four checks passed:
1. Apply what still waits on the artifact (Settings and Requests below), or let `/dash` do it.
   Go on only when `data/requests/pending` and `data/settings-pending` are both empty; otherwise (a failed request, "busy", an expired login) try again later.
   When a document is left that can never be applied (no valid id), tell the athlete what it holds and let them decide whether to switch without it.
2. `pace diary set dashboard.url <address>`, then Refresh as above.
Until step 2 the claude.ai page is the one in use, and requests in `pace requests list` are the server's all the same.
Never delete the artifact on your own: only when the athlete asks for it, after the switch.

## The claude.ai page

This section and all below apply to an `https://claude.ai/` address only.
The dashboard is one claude.ai artifact made from the Data type.
Its page reads one attached bundle, produced by `pace export` from the recipe `dashboard/recipe.json` in the athlete's data directory (or the shipped default when that file is missing; `pace export --init` writes it and returns its path): one section per dataset, at `answer.datasets["<id>"]`.
Each dataset of the artifact (`datasets/<id>`) points at the same uploaded bundle and reads its own section with a loader declared in the page script: `dash.loader("<id>", {description, fn: ({answer}) => ...})`.
A section loader is `({answer}) => answer.datasets["<id>"].rows` (brackets, since an id may contain `-`); throw an `Error` when the section is missing, which fails that source only.
A loader may use nothing from outside itself, since readers see its code.
Dataset `load` keeps its calcs `weeks`, `days`, `thisweek` and `nextsession` and the page filters `metric` (`km`, `elev_m`, `hours`) and `sport` (`running`, `all`).
The bundle file is the `path` in the `pace export` result; never build its path from `PACE_HOME`, which is usually unset.

## Create

Only when the user asks for the claude.ai page, never in an unattended run.
Run `pace export` (default recipe) with a 10-minute timeout (Refresh, step 1); when the athlete's page needs a custom recipe, run `pace export --init` first, edit the file, and check it with `pace export --check`.
Then follow the Data type's instructions: create the artifact from its `type_url` with title "Training Load", upload the bundle as an asset, and write in one batch `dash/meta`, `dash/params` (`{"metric": "km", "sport": "running"}`), one `datasets/<id>` per section the page uses (each a `file` source with the same `/_blob/<id>` url, `name`, `format: "json"`, and `updated: {at, by: "pace coach"}` with `at` as in Refresh step 3), and `files/index.html` with a `dash.loader` for each dataset.
The page source used for the current dashboard is in the artifact itself (`files/index.html`); read it there rather than rewriting it from scratch.
Then `pace diary set dashboard.url <url>`.
Tell the user the attached file is readable by anyone who can open the link.

## Refresh

When: at the end of a full check-in, and once after a batch of plan edits (not after each edit).
Steps, exactly:
1. `pace export`, with a 10-minute timeout: its time budget is 8 minutes and a cold run took over 4, so the default 2-minute tool timeout can kill it before it writes the bundle.
   Its summary lists per dataset `stale`, `reason` and `error` (`code`, `message`).
   If it fails with `auth_required` (exit 3, no bundle written): stop, no refresh this time, and tell the athlete to log in again with the command in the error's `hint` (`cd <folder> && pace auth login`; you never run it).
2. Upload the bundle (`path` of the summary) to the artifact as an asset (`asset: true`); note the new `/_blob/<id>`.
3. ArtifactData `list` the `datasets` collection.
   The previous bundle's `/_blob/<id>` is the `source.url` that the file datasets share in this listing, read before any update; matching on it skips the `settings_*` store datasets.
   For each dataset with that `source.url`, one `update` in a single `batch`, pinned to that dataset's `version`: `{"source": {"url": "<new>"}, "updated": {"at": "<at>", "by": "pace coach"}}`.
   `<at>` is the value of the `meta` entry labelled `Generated` in the bundle file (the `path` in the summary); for a dataset whose section in that file is stale, it is the section's `meta.generated` instead, so old rows never show as fresh.
4. Keep the asset you just replaced, since a page open during the refresh may still fetch it; delete the older bundles (Artifact `list` with `scope: "assets"`, then delete each `application/json` asset that is neither the new one nor the replaced one; never touch assets of other types).
   Each delete passes `url` and `path` (the asset id): a `delete` without `path` deletes the whole dashboard.
5. ArtifactData `list` on collection `data/users/me`, once: a `check` with `failed` means the page broke; fix it now. No `check` means nobody has the page open or it passed; move on, never loop.
6. Write the current settings (Settings below).

A dataset with `stale: true` and `reason: "deferred"` is not reported: the call budget ran out and the next refresh continues from the cache.
Any other stale dataset (`reason: "error"`): tell the athlete once, with its `error` message; its section still holds the previous rows.
A dataset whose `errors` has an item with a code other than `deferred`, or whose `day_errors` is above 0, is mentioned once the same way: those parents or days kept their previous rows or have none.
`day_errors` carries no codes and also counts days the budget deferred, so leave it out when anything in the run was deferred.

## Settings

The profile panel on the page shows the coach settings and lets the user request changes.
Two store documents under `data/`, where everyone who can open the page reads and only editors write:
- `data/settings-current`: `{"weight_days": int, "gear": bool, "units": "metric"|"imperial", "at": "<ISO time>"}`, defaults filled in for unset keys.
  Only the coach writes it, with ArtifactData `set`: at the end of every Refresh, after applying pending settings, and after a change made in conversation.
- `data/settings-pending`: the requested fields (any of the three) plus `at`.
  Only the page writes it, merging a new request into the existing document; the coach reads it with ArtifactData `get`, applies it (SKILL.md, Settings), then `delete`s it pinned to the version it read.
The page reads both through the datasets `settings_current` and `settings_pending` (`kind: "store"`).

## Requests

The page's quick actions (a shoe picker and RPE and feel controls on an activity, a weigh-in form) never write to Garmin themselves.
Each press adds one document, with a fresh id from `crypto.randomUUID()`, to the store collection `data/requests/pending`, which everyone who can open the page reads and only editors write.
A document is `{"op", "params", "at"}`, with `at` the press time from `new Date().toISOString()` and numbers in SI (the page converts pounds to kg):
- `shoe.set`: `{"activity_id", "gear_uuid"}`, offered only for the active shoes of the bundle's `shoes` section.
- `effort.set`: `{"activity_id", "rpe", "feel"}` with either or both; RPE an integer 1-10, feel one of `very-weak`, `weak`, `normal`, `strong`, `very-strong`.
- `weight.add`: `{"kg", "date"}`, the date `YYYY-MM-DD`, today or up to a year back.
Before the press the page shows exactly what will be written; after it, the request shows as pending ("applied at the next session") until its document is gone.
`pace schema requests` has the exact rules.

Apply them at session start (SKILL.md) and in unattended runs:
1. ArtifactData `list` the collection `data/requests/pending`; when it is empty, stop.
2. Write the documents to a scratch file as a JSON list of `{"id", "version", "at", "op", "params"}` (id and version from the listing, the other fields copied unchanged from the document), and run `pace requests apply FILE` with a 5-minute timeout.
   The list may go on stdin instead (`pace requests apply -`), as `/dash` does.
3. In one `batch`, delete each document whose result is `applied` or `refused`, pinned to the `version` you read; keep the `failed` ones for the next run.
4. Tell the athlete in one line what was applied, and each refused request with its reason, once.
5. When anything was applied, refresh the dashboard (Refresh) so the page shows it, unless a full check-in in this session refreshes it at its end.

The press is the athlete's yes for these writes, so never ask again; this holds because the dashboard is private and only its editors can write to the collection.
If it is ever shared with edit rights, stop applying requests and tell the athlete.
`auth_required` stops the run like any call (SKILL.md, Session start); the next run reports the requests already applied as `applied` ("already applied"), and they are deleted then.
`internal` with "busy" in the message means another `pace requests apply` is running: leave the requests for the next session.
Any other error of the command itself (`bad_args`, `internal`): tell the athlete once, with its message, and leave the documents.
A result with no `id` comes from a document without a valid id: tell the athlete once and leave the document.

## Add a view

On the user's request only, never unprompted:
1. `pace export --init` writes the default recipe and returns its path, `dashboard/recipe.json` in the athlete's data directory (refused, with that path in the message, when the file exists); add a recipe line for the new data to that file (recipe format: https://github.com/MatteoDep/pace/blob/master/docs/CONTRACT.md#recipe).
2. `pace export --check`, then `pace export` with a 10-minute timeout; read the new section's `stale` and row count in the summary.
3. Run Refresh steps 2 to 4 so the new bundle is uploaded and the existing datasets point at it.
4. Add the dataset `datasets/<id>` (file source on the new `/_blob/<id>`, loader `({answer}) => answer.datasets["<id>"].rows`) and the page section as in Change a view.

Deep dives (one run, one block, a comparison) are separate plain artifacts or `pace chart` PNGs, never extra sections on this page.

## Change a view

On the user's request only.
Read `files/index.html` again first (they may have edited words with the pencil), change only what was asked, keep the `<meta name="dash-one-writer">` rule, and write it back pinned to its version.
Read `check` once, and record a diary `note` with what changed and why.

## Unattended runs

The unattended session refreshes and applies requests only; it never creates or redesigns the dashboard.
`/dash` (`.claude/skills/dash`) runs Requests, Settings and Refresh alone on Haiku, typed or under `/loop`; it never edits the page, so a failed page check is reported for a coach session to fix.
It needs permission for Bash `pace export` and `pace requests apply`, the Artifact asset upload and delete, and ArtifactData reads, batched dataset updates, sets and deletes on this artifact (the dataset documents, the settings documents and the request documents).
