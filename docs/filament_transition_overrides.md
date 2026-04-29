# Filament transition override helper

This document describes the experimental helper added for [OrcaSlicer issue #13396](https://github.com/OrcaSlicer/OrcaSlicer/issues/13396): temporary print speed overrides for the first printed layers after switching to a filament.

The current implementation is intentionally small and implemented as a post-processing script. It allows users to validate the workflow before a future native implementation adds UI fields and slicer-side speed planning.

## Use case

A common manual material swap is TPU to PLA. The first PLA layer on TPU may need to print slower than normal to create a reliable interface bond. Once that interface layer has printed, normal PLA speeds can usually be restored.

## Example

In OrcaSlicer, add a post-processing command such as:

```bash
python3 /path/to/scripts/filament_transition_overrides.py --target-material PLA --layers 1 --speed-percent 35
```

Or target a logical filament/tool index directly:

```bash
python3 /path/to/scripts/filament_transition_overrides.py --target-tool 1 --layers 1 --speed-percent 35
```

The script edits the generated G-code in place and inserts:

```gcode
; ORCA_FILAMENT_TRANSITION_OVERRIDE_START
M220 S35 ; temporary speed override after filament transition
```

After the configured number of layer markers, it restores the feedrate multiplier:

```gcode
M220 S100 ; restore speed after filament transition override
; ORCA_FILAMENT_TRANSITION_OVERRIDE_END
```

## Options

```text
--target-tool N          Apply to transitions to logical tool/filament index N. May be repeated.
--target-material NAME   Apply to transitions to a filament material from the G-code header, such as PLA. May be repeated.
--layers N              Number of printed layers to slow after a matching transition. Default: 1.
--speed-percent N       Temporary M220 speed percentage. Required.
--restore-percent N     M220 percentage to restore after the transition. Default: 100.
--apply-to-initial-tool Also apply to the first tool used in the print.
--dry-run               Print a summary without modifying the file.
```

## Limitations

This MVP uses firmware-level `M220`, so it is not as precise as a future native implementation. In particular:

- slicer preview and time estimates do not account for the injected speed multiplier;
- `M220` is global firmware state and must be restored correctly;
- this helper currently only implements speed override, not temperature or fan override;
- material matching depends on the generated G-code header containing `filament_type` values;
- firmware behavior may vary.

A future native implementation should add filament-profile settings such as transition override layers, speed multiplier, nozzle temperature, fan speed, and wait-for-temperature behavior. It should preferably apply speed changes to extrusion moves in the slicer itself rather than relying on `M220`.
