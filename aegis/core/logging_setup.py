"""Process logging: rich console + rotating file.

``Client.start()`` (unlike ``Client.run()``) does not configure logging, so without this
every discord.py warning — rate limits, gateway reconnects, listener crashes — is invisible.
"""
from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

from rich.logging import RichHandler


def setup_logging(data_dir: Path, level: str = "INFO") -> None:
    lvl = getattr(logging, level.upper(), logging.INFO)
    root = logging.getLogger()
    for h in list(root.handlers):
        root.removeHandler(h)
    root.setLevel(lvl)

    console = RichHandler(rich_tracebacks=True, show_path=False, markup=False, omit_repeated_times=False)
    console.setFormatter(logging.Formatter("%(name)s · %(message)s"))
    root.addHandler(console)

    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        fh = RotatingFileHandler(data_dir / "aegis.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)-8s %(name)s: %(message)s"))
        root.addHandler(fh)
    except OSError:
        logging.getLogger("aegis").warning("file logging unavailable — console only")

    # discord.py is chatty at INFO for gateway/http internals.
    logging.getLogger("discord").setLevel(max(lvl, logging.INFO))
    logging.getLogger("discord.http").setLevel(logging.WARNING)
    logging.getLogger("discord.gateway").setLevel(logging.WARNING)
