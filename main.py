"""AEGIS ▚ SEC-GRID — entrypoint."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import signal

from aegis import BOT_NAME, __version__
from aegis.core.bot import AegisBot
from aegis.core.config import load_bot_config
from aegis.core.logging_setup import setup_logging


async def main() -> None:
    cfg = load_bot_config()
    setup_logging(cfg.data_dir, cfg.log_level)
    log = logging.getLogger("aegis")
    log.info("%s v%s booting", BOT_NAME, __version__)
    if not cfg.owner_ids:
        log.warning("OWNER_IDS is empty — only server owners can use owner-level commands")

    bot = AegisBot(cfg)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):  # Windows
            loop.add_signal_handler(sig, lambda: asyncio.create_task(bot.close()))
    async with bot:
        await bot.start(cfg.token)


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(main())
