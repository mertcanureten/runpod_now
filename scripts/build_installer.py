#!/usr/bin/env python3
"""CLI helper script to build the standalone macOS (.dmg) or Windows (Setup.exe/.zip) installer."""

from __future__ import annotations

from pathlib import Path

from runpod_now.packaging import build_standalone_installer


def main() -> None:
    project_root = Path(__file__).resolve().parent.parent
    artifact = build_standalone_installer(project_root=project_root, embed_moonlight=True)
    print(f"\n[OK] Standalone installer created: {artifact}")


if __name__ == "__main__":
    main()
