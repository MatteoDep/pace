"""`pace init`: create or refresh an athlete folder; `--adopt` moves the default data in."""

import os
from pathlib import Path

import typer

from pace.envelope import Result, run
from pace.initfolder import init_folder


def init(
    directory: str | None = typer.Argument(None, metavar="[DIR]",
                                           help="Folder to create or refresh (default: the athlete folder the "
                                                "current directory is in; `.` for the current directory)."),
    adopt: bool = typer.Option(False, "--adopt", help="Move ~/.pace and ~/.garminconnect into the folder; "
                                                      "a human step, never run by the coach."),
) -> None:
    """Create or refresh an athlete folder."""
    async def work() -> Result:
        target = Path(directory) if directory is not None else None
        return Result(init_folder(target, adopt, cwd=Path.cwd(), home=Path.home(), env=os.environ))

    run("init", {"dir": directory, "adopt": adopt}, work)
