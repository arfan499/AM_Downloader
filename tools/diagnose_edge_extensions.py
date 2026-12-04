"""Read-only: list extensions installed in the local Edge default profile."""

from __future__ import annotations

import json
import os
from pathlib import Path

base = Path(os.environ["LOCALAPPDATA"], "Microsoft", "Edge", "User Data", "Default")
for name in ("Preferences", "Secure Preferences"):
    path = base / name
    if not path.exists():
        print(name, "absent")
        continue
    data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    settings = data.get("extensions", {}).get("settings", {})
    print(f"{name}: {len(settings)} extensions")
    for ext_id, info in settings.items():
        manifest = info.get("manifest", {})
        state = info.get("state")
        print(f"  {ext_id}  state={state}  path={info.get('path')}  "
              f"name={manifest.get('name')!r}")
