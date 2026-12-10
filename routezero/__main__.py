"""Allow running RouteZero directly with `python3 -m routezero` with zero installation."""

import sys
from .cli import main

if __name__ == "__main__":
    sys.exit(main())
