# Pace plugins

Third-party packages can register new top-level command groups via the
`pace.commands` entry-point.

## Contract

1.
Export a `typer.Typer` instance from a module in your package.
2.
Declare it in your `pyproject.toml`:

   ```toml
   [project.entry-points."pace.commands"]
   hello = "myplugin.cli:app"
   ```

   `hello` becomes the subcommand name -- `pace hello ...`.

3.
Reuse pace's infrastructure where applicable:

   - `pace.api.safe_call(method, ...)` -- rate-limited Garmin client; returns `(ok, data, ApiError | None)`.
   - `pace.commands._helpers.cached_call(method, *args, cache=, ttl=, tracker=)` -- cached call raising `PaceError`.
   - `pace.envelope.run(command, args, work)` -- run an async `work() -> Result` and print the envelope.
   - `pace.shape.apply(...)` -- prune, field selection, series bucketing.
   - `pace.factory.FIELDS_OPT / BUCKET_OPT / RAW_OPT / NO_CACHE_OPT / FROM_OPT / TO_OPT / DAYS_OPT` -- the standard flags.
   - `pace.factory.build_command(app, EndpointSpec(...))` -- declare an endpoint instead of writing a command.

Plugins must print nothing to stdout except through `pace.envelope`.

## Minimal example

```toml
# pyproject.toml
[project]
name = "pace-hello"
dependencies = ["pace-cli", "typer"]

[project.entry-points."pace.commands"]
hello = "pace_hello.cli:app"
```

```python
# pace_hello/cli.py
import typer

from pace.envelope import Result, run

app = typer.Typer(help="Demo plugin.")

@app.command("world")
def world() -> None:
    """One JSON envelope on stdout, like every other pace command."""
    async def work() -> Result:
        return Result({"greeting": "hello from a pace plugin"})

    run("hello world", {}, work)
```

`typer.echo` / `print` would put bare text on stdout and break the one-JSON-document
contract; use `pace.envelope.run` (or `pace.envelope.fail` for an error) instead.

After `pip install -e .`, the subcommand appears in `pace --help` and runs
as `pace hello world`.

## Error handling

Load failures are logged through `pace.envelope.log` -- visible only with `--verbose`,
so stdout and stderr both stay clean -- and never abort pace startup; the
broken plugin is silently dropped from the command list.
Make sure your top-level imports are cheap -- they run on every pace
invocation.

## Sync sources

A package can add a source for `pace sync` through the `pace.sources` entry-point.
The value is a class (instantiated with no arguments) or an instance.

```toml
[project.entry-points."pace.sources"]
myapp = "myapp.source:MyAppSource"
```

The entry-point name must equal the source's `name` (lowercase letters, digits, `_` and `-`, at most 32 characters).
A source implements `pace.sync.source.Source`:

- `name` and `title`: the entry-point name and the name shown to the user.
- `login(store, remember)`: the interactive login, run by `pace sync login`.
  It is the only method that may print or prompt.
- `session(store) -> SessionInfo(logged_in, remembered, expires_at)`: no network call.
- `list(store, start, end, timeout_s) -> Listing(activities, skipped)`: the rides in the window, as `SourceActivity(source_id, start, duration_s, title, sport, ref)`.
  `start` is an aware UTC datetime, and `skipped` counts rows you could not read.
  When rows were skipped and none could be read, the run reports the source as `error`.
- `download(store, activity, timeout_s) -> SourceFile(data, ext)`: the file as the app made it; `ext` is `fit`, `gpx` or `tcx`, and the file may be at most `MAX_FILE_BYTES` (50 MiB).
  A download raising `SourceError("error", ...)` (or an unexpected exception) leaves that ride for the next run; a second one in a row stops the source for this run.
- `logout(store) -> list[str]`: delete the session and stored password, and return the names of the files removed.

`timeout_s` is the deadline for the whole call, not for one request.
Raise `SourceError(status, message, hint=None)` for a problem the user can act on.
The status is one of `ok`, `in_use`, `auth_required`, `not_logged_in` or `error`.
For a login problem, `pace.sync.source.login_hint(name)` gives the command the user runs in their own terminal.

`LoginStore(name)` is your private directory, `$PACE_HOME/sync/<name>/`.
Use its `read`, `write` and `delete` with file names; JSON is written atomically with mode 0600.
Keep tokens and passwords there and nowhere else.

Rules:

- Methods are synchronous.
- Print nothing except in `login`.
- Never put a password, token or signed URL in a message, including text from an exception.
- A source whose name is taken loses to the first one: built-ins win a clash.
- A source that fails to load or start is skipped and logged (visible with `--verbose`).
