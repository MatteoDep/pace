"""`pace sync`: rides from other apps into Garmin Connect (pace.sync). `login` is human-only, like `auth login`."""

import os
from datetime import date, datetime, timedelta
from pathlib import Path

import typer

import pace.auth
from pace import config
from pace.dates import parse_date
from pace.envelope import PaceError, Result, run
from pace.initfolder import default_data_note
from pace.sync import registry
from pace.sync.run import MAX_CALLS, MAX_SECONDS, RunArgs, run_sync
from pace.sync.source import LoginStore, Source, SourceError, login_hint
from pace.sync.state import MAX_ATTEMPTS, SINCE_DAYS, load_ledger, load_settings, update_settings
from pace.writes import DRY_RUN_OPT

app = typer.Typer(no_args_is_help=True, help="Sync rides from other apps (MyWhoosh) into Garmin Connect.")


def _known(sources: dict[str, Source], name: str) -> Source:
    if name not in sources:
        raise PaceError("bad_args", f"Unknown source {name!r}. Known: {', '.join(sorted(sources)) or 'none'}.")
    return sources[name]


def _session(source: Source) -> tuple[bool, bool, str | None]:
    """(logged_in, remembered, expires_at); a source whose session check fails counts as logged out."""
    try:
        info = source.session(LoginStore(source.name))
    except Exception:  # noqa: BLE001 -- a broken source must not hide the others
        return False, False, None
    return bool(info.logged_in), bool(info.remembered), info.expires_at.isoformat() if info.expires_at else None


def _gave_up(records: object) -> list[dict]:
    """The rides given up, `at` being when (ISO UTC); a record that is not what pace writes (a hand-edited ledger)
    is skipped, never an internal error."""
    rows = []
    for sid, r in records.items() if isinstance(records, dict) else ():
        if not isinstance(r, dict) or r.get("status") != "failed":
            continue
        attempts = r.get("attempts")
        if type(attempts) is not int or attempts < MAX_ATTEMPTS:
            continue
        err = r["error"] if isinstance(r.get("error"), dict) else {}
        rows.append({"source_id": sid, "start": r.get("start"), "title": r.get("title"), "code": err.get("code"),
                     "message": err.get("message"), "at": r.get("at")})
    return rows


@app.command("sources")
def sources() -> None:
    """Every known source: enabled, since, login state, last run and the rides given up. No network call."""
    async def work() -> Result:
        found, settings, ledger = registry.available(), load_settings(), load_ledger()
        rows = []
        for name, source in sorted(found.items()):
            conf = settings.get(name) or {}
            logged_in, remembered, expires_at = _session(source)
            rows.append({"name": name, "title": source.title, "builtin": registry.is_builtin(name),
                         "enabled": bool(conf.get("enabled")), "since": conf.get("since"),
                         "logged_in": logged_in, "remembered": remembered, "expires_at": expires_at,
                         "last_run": conf.get("last_run"), "gave_up": _gave_up(ledger.get(name))})
        return Result(rows)

    run("sync sources", {}, work)


@app.command("login")
def login(source: str = typer.Argument(..., metavar="SOURCE", help="Source name (see pace sync sources)."),
          remember: bool = typer.Option(False, "--remember", help="Keep the password, so later runs renew the session.")) -> None:
    """Interactive login to a source. Meant to be run by a human in a terminal, not by an agent."""
    found = registry.available()
    if source not in found:
        typer.echo(f"Unknown source {source!r}. Known: {', '.join(sorted(found)) or 'none'}.", err=True)
        raise typer.Exit(2)
    if config.FOLDER:
        typer.echo(f"Athlete folder: {config.FOLDER} (login stored under {config.PACE_HOME / 'sync'})")
        if note := default_data_note(config.FOLDER, Path.home(), os.environ):
            typer.echo(note)
    else:
        typer.echo(f"Not inside an athlete folder: the login goes under {config.PACE_HOME / 'sync'} "
                   "(pace init DIR creates a folder).")
    try:
        found[source].login(LoginStore(source), remember)
    except KeyboardInterrupt:
        typer.echo("Login cancelled.", err=True)
        raise typer.Exit(130) from None
    except EOFError:
        typer.echo("Login cancelled.", err=True)
        raise typer.Exit(1) from None
    except SourceError as err:
        typer.echo(err.message, err=True)
        if err.hint:
            typer.echo(err.hint, err=True)
        raise typer.Exit(1) from None
    typer.echo(f"Logged in to {found[source].title}.")


@app.command("logout")
def logout(source: str = typer.Argument(..., metavar="SOURCE", help="Source name.")) -> None:
    """Delete the source's session and stored password (its device id stays)."""
    async def work() -> Result:
        src = _known(registry.available(), source)
        return Result({"source": source, "removed": src.logout(LoginStore(source))})

    run("sync logout", {"source": source}, work)


@app.command("enable")
def enable(source: str = typer.Argument(..., metavar="SOURCE", help="Source name."),
           since: str | None = typer.Option(None, "--since", help="First ride day to sync (default: an existing "
                                            f"since, else {SINCE_DAYS} days ago); YYYY-MM-DD | -Nd.")) -> None:
    """Turn the source on for `sync run`: its rides are uploaded to Garmin from the since day on."""
    async def work() -> Result:
        src = _known(registry.available(), source)
        explicit = parse_date(since).isoformat() if since else None
        chosen: list[str] = []

        def change(settings: dict[str, dict]) -> None:
            conf = settings.get(source)
            conf = settings[source] = dict(conf) if isinstance(conf, dict) else {}
            conf["enabled"] = True
            conf["since"] = explicit or conf.get("since") or (date.today() - timedelta(days=SINCE_DAYS)).isoformat()
            chosen.append(conf["since"])

        update_settings(change)
        logged_in = _session(src)[0]
        return Result({"source": source, "enabled": True, "since": chosen[0], "logged_in": logged_in,
                       "hint": None if logged_in else login_hint(source)})

    run("sync enable", {"source": source, "since": since}, work)


@app.command("disable")
def disable(source: str = typer.Argument(..., metavar="SOURCE", help="Source name.")) -> None:
    """Stop automatic runs for the source; its login and ledger stay."""
    async def work() -> Result:
        if source not in load_settings():
            _known(registry.available(), source)

        def change(settings: dict[str, dict]) -> None:
            conf = settings.get(source)
            conf = settings[source] = dict(conf) if isinstance(conf, dict) else {}
            conf["enabled"] = False

        update_settings(change)
        return Result({"source": source, "enabled": False})

    run("sync disable", {"source": source}, work)


@app.command("run")
def run_cmd(source: str | None = typer.Option(None, "--source", help="Only this (enabled) source."),
            from_: str | None = typer.Option(None, "--from", help="First day (default: the later of since and 30 days ago)."),
            to: str | None = typer.Option(None, "--to", help="Last day (default: today)."),
            max_calls: int = typer.Option(MAX_CALLS, "--max-calls", min=1, help="Garmin call budget of the run."),
            max_seconds: int = typer.Option(MAX_SECONDS, "--max-seconds", min=1, help="Time budget of the run, seconds."),
            dry_run: bool = DRY_RUN_OPT) -> None:
    """Upload the new rides of the enabled sources to Garmin Connect, newest first, within the budget."""
    cmd = "sync run"
    args_echo = {"source": source, "from": from_, "to": to, "max_calls": max_calls, "max_seconds": max_seconds,
                 "dry_run": dry_run}

    async def work() -> Result:
        start = parse_date(from_) if from_ else None
        end = parse_date(to) if to else None
        if start and end and start > end:
            start, end = end, start
        args = RunArgs(source=source, from_=start, to=end, max_calls=max_calls, max_seconds=max_seconds,
                       dry_run=dry_run)
        return Result(await run_sync(args, registry.available(), now=datetime.now().astimezone()))

    # No credential prompt: rejected tokens become auth_required, which ends the run.
    with pace.auth.noninteractive():
        run(cmd, args_echo, work)
