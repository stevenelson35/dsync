"""Compare registered drive inventories."""

import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from .inventory import files, marker


@dataclass
class Differences:
    only_source: list[str] = field(default_factory=list)
    only_target: list[str] = field(default_factory=list)
    different: list[str] = field(default_factory=list)

    @property
    def equal(self) -> bool:
        return not self.only_source and not self.only_target and not self.different


def compare(source: Path, target: Path) -> Differences:
    marker(source)
    marker(target)
    if marker(source)["id"] == marker(target)["id"]:
        raise ValueError("Source and target use the same drive marker.")
    left, right = files(source), files(target)
    left_paths, right_paths = set(left), set(right)
    only_source = sorted(left_paths - right_paths)
    only_target = sorted(right_paths - left_paths)
    different = sorted(
        path
        for path in left_paths & right_paths
        if left[path]["size"] != right[path]["size"] or left[path]["sha256"] != right[path]["sha256"]
    )
    return Differences(only_source, only_target, different)


def export(rows: dict[str, sqlite3.Row], path: Path) -> None:
    path.write_text("\n".join(f"{row['sha256']}  {name}" for name, row in sorted(rows.items())) + "\n")
