"""`pace init`: create or refresh an athlete folder; `--adopt` moves the default data in."""

import os
from pathlib import Path

import typer

from pace.envelope import PaceError, Result, run
from pace.initfolder import init_folder


def init(
    directory: str | None = typer.Argument(None, metavar="[DIR]",
                                           help="Folder to create or refresh (default: the athlete folder the "
                                                "current directory is in; `.` for the current directory)."),
    adopt: bool = typer.Option(False, "--adopt", help="Move ~/.pace and ~/.garminconnect into the folder; run it "
                                                      "again to finish one that stopped. A human step, never run by "
                                                      "the coach."),
) -> None:
    """Create or refresh an athlete folder."""
    async def work() -> Result:
        if directory == "":  # Path("") is Path("."): `pace init "$UNSET"` would make the cwd a folder
            raise PaceError("bad_args", "DIR is empty (an unset variable?). Use `.` for the current directory.")
        target = Path(directory) if directory is not None else None
        data = init_folder(target, adopt, cwd=Path.cwd(), home=Path.home(), env=os.environ)
        for note in data["notes"]:  # for the human at the terminal; stdout stays one envelope
            typer.echo(note, err=True)
        return Result(data)

    run("init", {"dir": directory, "adopt": adopt}, work)
