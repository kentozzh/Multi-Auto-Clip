"""Immutable worker flags for the installed package and its rollback."""

import os
from pathlib import Path

# The launcher includes the choice in its immutable package ID. Non-staged
# workspaces (including older hosts and standalone tools) default to native.
_RELEASE = Path(__file__).with_name("review.enabled")
REVIEW = _RELEASE.is_file() and _RELEASE.read_bytes() == b"A\n"
_MIX = _RELEASE.with_name("mix.enabled")
MIX = REVIEW and _MIX.is_file() and _MIX.read_bytes() == b"enhance:1\n"


def active_flags(side, review, *, mix=MIX, windows=False):
    if side not in ("a", "b"):
        raise ValueError("Unknown engine")
    if side == "b":
        return ("B02",) if review and windows else ()
    if not review:
        return ()
    return ("A01", "A02", "A04", "A05") + (("A03",) if mix else ())


def apply_profile(side, review, *, mix=MIX, windows=False):
    flags = active_flags(side, review, mix=mix, windows=windows)
    os.environ["MAC_PHASE0"] = ",".join(flags)
    return flags
