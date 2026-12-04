"""Test package.

``python -m unittest discover -s tests -t .`` runs from the repository root, where
``src`` is not on ``sys.path``.  Putting it (and the repository root, for
``tools.testserver``) there once keeps every test module's imports plain.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for _entry in (ROOT / "src", ROOT):
    _text = str(_entry)
    if _text not in sys.path:
        sys.path.insert(0, _text)
