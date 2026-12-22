"""Entry point of the frozen engine: exactly `python3 -m hrpatch`."""
import sys

from hrpatch.cli import main

if __name__ == "__main__":
    sys.exit(main())
