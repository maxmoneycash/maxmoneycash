"""Pick one native reader before collecting a local usage report."""

import os
from pathlib import Path
import re
import subprocess
import sys


def native_version(path):
    try:
        result = subprocess.run(
            [path, "--version"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=5, check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.fullmatch(rb"turbotokens ([0-9]{1,9})\.([0-9]{1,9})\.([0-9]{1,9})", result.stdout.strip())
    return tuple(map(int, match.groups())) if match else None


def newest_reader(candidates):
    installed = False
    best = None
    for path in candidates:
        if not path.is_file() or not os.access(path, os.X_OK):
            continue
        installed = True
        version = native_version(path)
        if version is None:
            print(f"Skipping unverified Turbo Tokens executable at {path}", file=sys.stderr)
        elif best is None or version > best[0]:
            best = version, path
    if installed and best is None:
        raise ValueError("No installed Turbo Tokens reader reported a stable version. "
                         "Set CCUSAGE explicitly to select a custom reader.")
    return best


if __name__ == "__main__":
    try:
        selected = newest_reader(map(Path, sys.argv[1:]))
    except ValueError as exc:
        sys.exit(str(exc))
    if selected:
        version, path = selected
        print(f"Selected Turbo Tokens {'.'.join(map(str, version))} at {path}", file=sys.stderr)
        print(path)
