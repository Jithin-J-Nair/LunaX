"""Entry point: `freefall-windows` (GUI) and `freefall-windows mcp` passthrough."""

from __future__ import annotations

import argparse
import logging
import sys


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)

    # Frozen builds re-enter this executable to spawn the brain (BrainProcess
    # has no `python -m freefall` to call): route straight to freefall serve.
    if argv and argv[0] == "--serve-brain":
        from freefall.cli import main as freefall_main

        return int(freefall_main(["serve", *argv[1:]]))

    parser = argparse.ArgumentParser(prog="freefall-windows", description="Freefall for Windows 11")
    parser.add_argument("--dry-run", action="store_true", help="start in dry-run mode (default)")
    parser.add_argument("--no-live", action="store_true", help="never inject input (planning only)")
    parser.add_argument("--headless", action="store_true", help="start the brain and client without the GUI window")
    parser.add_argument("--mcp", action="store_true", help="run the Freefall MCP server (stdio) instead of the app")
    parser.add_argument("--mcp-http", metavar="127.0.0.1:8766", help="run the Freefall MCP server over HTTP")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )

    # MCP passthrough: `freefall-windows --mcp` behaves exactly like `freefall mcp`.
    if args.mcp or args.mcp_http:
        from freefall.cli import main as freefall_main

        sub = ["mcp"]
        if args.mcp_http:
            sub += ["--http", args.mcp_http]
        return int(freefall_main(sub))

    from PySide6.QtWidgets import QApplication

    from .gui import MainWindow

    app = QApplication(sys.argv)
    app.setApplicationName("Freefall for Windows")
    win = MainWindow(live=not args.no_live, headless_brain=args.headless)
    if not args.headless:
        win.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
