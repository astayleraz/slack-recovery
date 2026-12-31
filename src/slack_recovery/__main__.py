"""Allow running via `python -m slack_recovery`."""
from __future__ import annotations

import sys

from slack_recovery.cli import main

if __name__ == "__main__":
    sys.exit(main())
