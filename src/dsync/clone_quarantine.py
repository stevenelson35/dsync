"""Names used for reversible clone-file quarantine."""

import re


_NAME = re.compile(r"\.dsync-quarantine-[0-9a-f]{32}--(.+)", re.DOTALL)


def original_name(name: str) -> str | None:
    match = _NAME.fullmatch(name)
    if match is None:
        return None
    original = match.group(1)
    if ("/" in original or "\0" in original or original in (".", "..")
            or original.casefold() == ".dsync"):
        return None
    return original
