#!/usr/bin/env python3
"""Constrain workerd's Android-only module lock refresh to pinned BCR inputs."""

import json
import sys
from pathlib import Path

# https://bcr.bazel.build/modules/rules_android_ndk/0.1.5/
# Keep these hashes in sync with the exact version in patch_workerd_android.py.
REGISTRY_PREFIX = "https://bcr.bazel.build/modules/rules_android_ndk/0.1.5/"
NDK_FILES = {
    REGISTRY_PREFIX + "MODULE.bazel": "ab43d418846060de6396e3f1b515a692e945bcd92a9d4541fddcddc8589004ce",
    REGISTRY_PREFIX + "source.json": "2950fc77b8e1f1e3874c4e073776f2258ce46926b43c236620c93517fd2e5865",
}


def verify_lock(before: dict, after: dict) -> None:
    # Bazel rewrites extension metadata when the patched dependency file or
    # Android target list changes. Do not let it also change registry pins,
    # add unseen modules, change yanked versions, or change lock formats.
    old = before["registryFileHashes"]
    if not old or any(key in old and old[key] != value for key, value in NDK_FILES.items()):
        raise ValueError("Unexpected original Bazel registry pins")
    if after["registryFileHashes"] != {**old, **NDK_FILES}:
        raise ValueError("Android module refresh changed unrelated pins or lacked a known NDK input")
    for field in before.keys() | after.keys():
        if field not in {"moduleExtensions", "registryFileHashes"} and before[field] != after[field]:
            raise ValueError(f"Android module refresh unexpectedly changed {field}")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit(f"Usage: {sys.argv[0]} original.lock android.lock")
    verify_lock(*(json.loads(Path(p).read_text(encoding="utf-8")) for p in sys.argv[1:]))
    print("workerd Android Bazel registry: original pins preserved and both NDK inputs verified")
