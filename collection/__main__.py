"""Launcher for python -m collection. Importing the L2 library never loads the CLI."""

if __name__ == "__main__":
    from recorder.cli import main

    raise SystemExit(main())
