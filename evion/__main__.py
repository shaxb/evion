"""Evion entry point — ``python -m evion``."""

from __future__ import annotations

import asyncio
import signal
import sys

from evion.core.runtime import Runtime


async def _async_main() -> None:
    """Async entry point — start runtime, handle signals, run until shutdown."""
    runtime = Runtime()

    # --- Signal handling (graceful Ctrl+C / SIGTERM) ------------------------
    loop = asyncio.get_running_loop()

    def _signal_handler() -> None:
        runtime.request_shutdown()

    if sys.platform == "win32":
        # Windows: signal.signal works, but loop.add_signal_handler does not
        signal.signal(signal.SIGINT, lambda *_: _signal_handler())
        signal.signal(signal.SIGBREAK, lambda *_: _signal_handler())
    else:
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, _signal_handler)

    # --- Lifecycle ----------------------------------------------------------
    try:
        await runtime.start()
        await runtime.run()
    except KeyboardInterrupt:
        pass
    finally:
        await runtime.shutdown()


def main() -> None:
    """Synchronous entry point — run the async main."""
    try:
        asyncio.run(_async_main())
    except KeyboardInterrupt:
        # Clean exit on Ctrl+C during startup
        pass


if __name__ == "__main__":
    main()
