#!/usr/bin/env python3
"""
Post-process OrcaSlicer G-code to apply temporary speed overrides after filament changes.

This is an MVP implementation for https://github.com/OrcaSlicer/OrcaSlicer/issues/13396.
It is intentionally implemented as a post-processing helper first, so the behavior can be
validated before adding native UI/configuration and slicer-side speed planning.

Example OrcaSlicer post-processing command:

    python3 /path/to/filament_transition_overrides.py --target-material PLA --layers 1 --speed-percent 35

Or target a logical tool directly:

    python3 /path/to/filament_transition_overrides.py --target-tool 1 --layers 1 --speed-percent 35

The script edits the G-code file in place, as expected by OrcaSlicer's post-processing
pipeline.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable


TOOL_CHANGE_RE = re.compile(r"^\s*T(\d+)\s*(?:;.*)?$")
MANUAL_TOOL_CHANGE_RE = re.compile(r"^\s*;\s*MANUAL_TOOL_CHANGE\s+T(\d+)\b", re.IGNORECASE)
MATERIAL_TRANSITION_RE = re.compile(r"^\s*;\s*material\s*:\s*(.*?)\s*->\s*(.*?)\s*$", re.IGNORECASE)
LAYER_MARKER_RE = re.compile(
    r"^\s*;\s*(?:"
    r"LAYER_CHANGE|"
    r"LAYER\s*[:=]\s*\d+|"
    r"layer\s+num/|"
    r"Z\s*[:=]"
    r")",
    re.IGNORECASE,
)
HEADER_LIST_RE = re.compile(r"^\s*;\s*([^:=]+?)\s*[:=]\s*(.*?)\s*$")


@dataclass(frozen=True)
class Settings:
    path: Path
    target_tools: set[int]
    target_materials: set[str]
    layers: int
    speed_percent: int
    restore_percent: int
    apply_to_initial_tool: bool
    dry_run: bool


def normalize_material(value: str) -> str:
    return value.strip().strip('"').strip("'").lower()


def material_matches(material: str, targets: set[str]) -> bool:
    material_norm = normalize_material(material)
    if not material_norm:
        return False
    for target in targets:
        target_norm = normalize_material(target)
        if (
            material_norm == target_norm
            or material_norm.startswith(target_norm + "-")
            or material_norm.startswith(target_norm + "_")
            or target_norm in material_norm.split()
        ):
            return True
    return False


def parse_args(argv: list[str]) -> Settings:
    parser = argparse.ArgumentParser(
        description="Apply M220 speed override for the first N layers after switching to selected filament(s)."
    )
    parser.add_argument("gcode", type=Path, help="G-code file path passed by OrcaSlicer's post-processing step")
    parser.add_argument(
        "--target-tool",
        type=int,
        action="append",
        default=[],
        help="Logical tool/filament index to target, matching T0/T1/... in G-code. Can be repeated.",
    )
    parser.add_argument(
        "--target-material",
        action="append",
        default=[],
        help="Filament material/type to target from the G-code header or material transition comments, e.g. PLA. Can be repeated.",
    )
    parser.add_argument("--layers", type=int, default=1, help="Number of printed layers to slow after a matching transition")
    parser.add_argument("--speed-percent", type=int, required=True, help="Temporary M220 speed percentage")
    parser.add_argument("--restore-percent", type=int, default=100, help="M220 percentage to restore after the transition")
    parser.add_argument(
        "--apply-to-initial-tool",
        action="store_true",
        help="Also apply the override when the target filament is the first tool used in the file",
    )
    parser.add_argument("--dry-run", action="store_true", help="Print a summary without modifying the file")
    args = parser.parse_args(argv)

    if args.layers < 1:
        parser.error("--layers must be >= 1")
    if args.speed_percent < 1 or args.speed_percent > 300:
        parser.error("--speed-percent must be between 1 and 300")
    if args.restore_percent < 1 or args.restore_percent > 300:
        parser.error("--restore-percent must be between 1 and 300")
    if not args.target_tool and not args.target_material:
        parser.error("Specify at least one --target-tool or --target-material")

    return Settings(
        path=args.gcode,
        target_tools=set(args.target_tool),
        target_materials={normalize_material(m) for m in args.target_material if normalize_material(m)},
        layers=args.layers,
        speed_percent=args.speed_percent,
        restore_percent=args.restore_percent,
        apply_to_initial_tool=args.apply_to_initial_tool,
        dry_run=args.dry_run,
    )


def split_header_values(value: str) -> list[str]:
    # Orca G-code headers may use semicolon-separated or comma-separated vectors.
    sep = ";" if ";" in value else ","
    return [part.strip().strip('"') for part in value.split(sep)]


def material_tool_map(lines: Iterable[str]) -> dict[int, str]:
    """Return {tool_index: material_type} from header comments when available."""
    for line in lines:
        match = HEADER_LIST_RE.match(line)
        if not match:
            if line and not line.lstrip().startswith(";"):
                break
            continue
        key = match.group(1).strip().lower().replace(" ", "_")
        if key in {"filament_type", "filament_types"}:
            return {i: value for i, value in enumerate(split_header_values(match.group(2))) if value}
        # Stop scanning once real G-code starts; config header is normally at the top.
        if line and not line.lstrip().startswith(";"):
            break
    return {}


def resolve_target_tools(lines: list[str], settings: Settings) -> set[int]:
    targets = set(settings.target_tools)
    if settings.target_materials:
        mapping = material_tool_map(lines)
        for tool, material in mapping.items():
            if material_matches(material, settings.target_materials):
                targets.add(tool)
    return targets


def is_layer_marker(line: str) -> bool:
    return bool(LAYER_MARKER_RE.match(line))


def tool_change(line: str) -> int | None:
    match = TOOL_CHANGE_RE.match(line)
    if match:
        return int(match.group(1))
    match = MANUAL_TOOL_CHANGE_RE.match(line)
    if match:
        return int(match.group(1))
    return None


def material_transition_target(line: str, target_materials: set[str]) -> bool:
    match = MATERIAL_TRANSITION_RE.match(line)
    if not match:
        return False
    new_material = match.group(2)
    return material_matches(new_material, target_materials)


def override_start_block(speed_percent: int) -> list[str]:
    return [
        "; ORCA_FILAMENT_TRANSITION_OVERRIDE_START\n",
        f"M220 S{speed_percent} ; temporary speed override after filament transition\n",
    ]


def override_end_block(restore_percent: int) -> list[str]:
    return [
        f"M220 S{restore_percent} ; restore speed after filament transition override\n",
        "; ORCA_FILAMENT_TRANSITION_OVERRIDE_END\n",
    ]


def apply_transition_overrides(lines: list[str], settings: Settings) -> tuple[list[str], int, set[int]]:
    target_tools = resolve_target_tools(lines, settings)
    output: list[str] = []
    active = False
    transition_layers_seen = 0
    previous_tool: int | None = None
    changes = 0
    pending_material_match = False

    for line in lines:
        if active and is_layer_marker(line):
            transition_layers_seen += 1
            if transition_layers_seen >= settings.layers:
                output.extend(override_end_block(settings.restore_percent))
                active = False
                transition_layers_seen = 0

        output.append(line)

        # Some Orca/Elegoo single-extruder manual-swap G-code exposes the target material
        # in a comment before the commented MANUAL_TOOL_CHANGE marker.
        if settings.target_materials and material_transition_target(line, settings.target_materials):
            pending_material_match = True
            continue

        new_tool = tool_change(line)
        if new_tool is None:
            continue

        is_initial_tool = previous_tool is None
        switched_tool = previous_tool is not None and previous_tool != new_tool
        matches_tool = new_tool in target_tools
        should_apply = (matches_tool or pending_material_match) and (
            switched_tool or pending_material_match or (is_initial_tool and settings.apply_to_initial_tool)
        )

        if should_apply:
            if active:
                output.extend(override_end_block(settings.restore_percent))
            output.extend(override_start_block(settings.speed_percent))
            active = True
            transition_layers_seen = 0
            changes += 1

        previous_tool = new_tool
        pending_material_match = False

    if active:
        output.extend(override_end_block(settings.restore_percent))

    return output, changes, target_tools


def main(argv: list[str]) -> int:
    settings = parse_args(argv)
    if not settings.path.exists():
        print(f"filament_transition_overrides: file does not exist: {settings.path}", file=sys.stderr)
        return 2

    original_text = settings.path.read_text(encoding="utf-8", errors="surrogateescape")
    lines = original_text.splitlines(keepends=True)

    if any("ORCA_FILAMENT_TRANSITION_OVERRIDE_START" in line for line in lines):
        print("filament_transition_overrides: file already contains transition override markers; no changes made")
        return 0

    updated_lines, changes, target_tools = apply_transition_overrides(lines, settings)

    print(
        "filament_transition_overrides: "
        f"target_tools={sorted(target_tools)} target_materials={sorted(settings.target_materials)} "
        f"layers={settings.layers} speed={settings.speed_percent}% "
        f"restore={settings.restore_percent}% changes={changes}"
    )

    if changes == 0 or settings.dry_run:
        return 0

    settings.path.write_text("".join(updated_lines), encoding="utf-8", errors="surrogateescape")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
