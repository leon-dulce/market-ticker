"""Entry point for the packaged app (PyInstaller): the same as `python -m market_ticker`."""
from market_ticker.main import main

raise SystemExit(main())
