"""``python -m amdownloader`` entry point.

The GUI is a later milestone; until then the module runs the CLI engine.  The same
argument handling is used so ``python -m amdownloader URL -o out`` works.
"""

from __future__ import annotations

from amdownloader.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
