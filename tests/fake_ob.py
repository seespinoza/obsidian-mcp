#!/usr/bin/env python3
"""Stand-in for Obsidian Headless (`ob`) used by the tests.

sync-setup: prints JSON and exits. sync --continuous: "downloads" a note, reports
"Fully synced", then re-reports an upload + "Fully synced" whenever a .md file changes.
"""

import json
import os
import signal
import sys
import time
from pathlib import Path


def main() -> int:
    args = sys.argv[1:]
    path = Path(args[args.index("--path") + 1]) if "--path" in args else Path.cwd()
    if args[0] == "sync-setup":
        if os.environ.get("FAKE_OB_FAIL_SETUP"):
            print("Vault \"nope\" not found.")
            return 3
        print(json.dumps({"vaultPath": str(path)}))
        return 0
    if args[0] != "sync":
        return 2
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    delay = float(os.environ.get("FAKE_OB_DELAY", "0.2"))
    print("Downloading Remote.md", flush=True)
    time.sleep(delay)
    (path / "Remote.md").write_text("# Remote\n\nDownloaded from Obsidian Sync.\n")
    print("Fully synced", flush=True)
    seen = {p: p.stat().st_mtime for p in path.rglob("*.md")}
    while True:
        time.sleep(0.1)
        now = {p: p.stat().st_mtime for p in path.rglob("*.md")}
        changed = [p for p, m in now.items() if seen.get(p) != m] + [p for p in seen if p not in now]
        if changed:
            for p in changed:
                print(f"Uploading file {p.name}", flush=True)
            time.sleep(delay)
            print("Upload complete", flush=True)
            print("Fully synced", flush=True)
            seen = now


if __name__ == "__main__":
    sys.exit(main())
