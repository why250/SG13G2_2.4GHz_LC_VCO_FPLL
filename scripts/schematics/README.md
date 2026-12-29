# Reproducible Dual-Engine Schematic Builders (8 SG13G2 PLL Core Sheets)

This folder archives the reproducible Python builder used to generate all **8 textbook-readable IHP SG13G2 2.4 GHz LC-VCO FPLL schematics** in `docs/schematics/`.

## Prerequisites

- **Apache-2.0 (`cktir-flow`)**: `pip install cktir cktir-flow cairosvg pillow`
- **Optional (`analog-canvas`, external AGPL-3.0 CLI)**: Clone [`why250/analog-canvas`](https://github.com/why250/analog-canvas) with Node 24 (`pnpm build`) and set:
  ```bash
  export ANALOG_CANVAS_IMPORTER=/path/to/analog-canvas/scripts/import_cktir_geom.py
  export NODE_BIN_DIR=/path/to/node24/bin   # optional if node 24 is already on PATH
  ```
  *(Zero `analog-canvas` source code is vendored in this repository; `rebuild_all.py` invokes the external importer purely as a subprocess via the `.geom.json` v2 contract.)*

## Usage

```bash
# List all 8 registered SG13G2 PLL sheets
python3 scripts/schematics/rebuild_all.py --list

# Rebuild a single sheet with cktir-flow (0 audit violations enforced)
python3 scripts/schematics/rebuild_all.py --module LC_VCO --engine cktir-flow

# Rebuild all 8 sheets with both engines, then validate and refresh the comparison gallery
python3 scripts/schematics/rebuild_all.py --engine both
python3 scripts/build_schematic_gallery.py --check --build
```
