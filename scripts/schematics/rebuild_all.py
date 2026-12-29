#!/usr/bin/env python3
"""Reproducible dual-engine (cktir-flow + external analog-canvas) schematic builder for SG13G2 2.4 GHz LC-VCO FPLL."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cairosvg

from cktir.import_spice import import_spice_file
from cktir.parser import load_design
from cktir_flow.sketch import (
    SketchGeometryLock,
    audit_sketch_aesthetics,
    audit_sketch_lock,
    compile_sketch,
    render_sketch_svg,
    sketch_spec_from_dict,
)

REPO = Path(__file__).resolve().parents[2]
CF_DIR = REPO / "docs" / "schematics" / "cktir_flow"
AC_DIR = REPO / "docs" / "schematics" / "analog_canvas"
MANIFEST_PATH = REPO / "docs" / "schematics" / "manifest.json"


@dataclass(frozen=True)
class SheetSpec:
    module: str
    block: str
    spice_source: str
    description: str


SG13G2_SHEETS: tuple[SheetSpec, ...] = (
    SheetSpec("BANDGAP_REF", "bias", "spice/BANDGAP_REF.spice", "Brokaw/CMOS Bandgap Voltage Reference (53 devices)"),
    SheetSpec("CHARGE_PUMP", "cp", "spice/CHARGE_PUMP.spice", "Differential Cascode Charge Pump (16 devices)"),
    SheetSpec("LOOP_FILTER", "lf", "spice/LOOP_FILTER.spice", "3rd-Order Passive RC Loop Filter (9 devices)"),
    SheetSpec("PHASE_FREQ_DET", "pfd", "spice/PHASE_FREQ_DET.spice", "2-DFF + NAND2 Phase-Frequency Detector (3 stdcells)"),
    SheetSpec("PFD_CP_LF", "loop", "spice/PFD_CP_LF.spice", "Hierarchical PFD -> Charge Pump -> Loop Filter Chain (3 blocks)"),
    SheetSpec("LC_VCO_NOIND", "vco", "spice/LC_VCO_NOIND.spice", "2.4 GHz Complementary Cross-Coupled VCO Core without Inductor (26 devices)"),
    SheetSpec("LC_VCO", "vco", "spice/LC_VCO.spice", "2.4 GHz Complementary LC-VCO with 4 nH Inductor (26 devices + 1 inductor)"),
    SheetSpec("LC_VCO_FPLL", "top", "spice/LC_VCO_FPLL.spice", "Top-Level 2.4 GHz Fractional-N LC-VCO PLL (6 blocks + 1 cap)"),
)


def _load_module(sheet: SheetSpec):
    spice_path = REPO / sheet.spice_source
    if not spice_path.is_file():
        raise FileNotFoundError(f"Missing SPICE netlist: {spice_path}")
    with tempfile.TemporaryDirectory() as td:
        ir_files = import_spice_file(spice_path, Path(td))
        if not ir_files:
            raise RuntimeError(f"import_spice_file produced no IR for {spice_path}")
        target = next((f for f in ir_files if f.name.lower() == f"{sheet.module.lower()}.ckt.json"), ir_files[-1])
        design = load_design(target)
        if not design.ok:
            raise RuntimeError(f"Failed to load CktIR design for {sheet.module}")
        return design, design.root


def rebuild_cktir_flow(sheet: SheetSpec) -> tuple[Path, int, int]:
    """Compile committed .sketch.json -> .geom.json + textbook-v1 SVG & 1400px PNG."""
    _, mod = _load_module(sheet)
    sketch_path = CF_DIR / f"{sheet.module}.sketch.json"
    if not sketch_path.is_file():
        raise FileNotFoundError(f"Missing SketchSpec lockfile: {sketch_path}")
    spec = sketch_spec_from_dict(json.loads(sketch_path.read_text(encoding="utf-8")))
    lock, comp_v = compile_sketch(mod, spec)
    audit_v = audit_sketch_lock(mod, lock, check_port_terminals=True, check_signal_continuity=True)
    warns = audit_sketch_aesthetics(mod, lock)
    if comp_v or audit_v or warns:
        raise RuntimeError(
            f"{sheet.module} failed cktir-flow audit: comp={len(comp_v)}, audit={len(audit_v)}, warns={len(warns)}"
        )
    CF_DIR.mkdir(parents=True, exist_ok=True)
    lock_dict = lock.to_dict()
    _ = SketchGeometryLock.from_dict(lock_dict)
    geom_path = CF_DIR / f"{sheet.module}.geom.json"
    geom_path.write_text(json.dumps(lock_dict, indent=2) + "\n", encoding="utf-8")
    compiled = render_sketch_svg(mod, lock, theme="textbook-v1")
    (CF_DIR / f"{sheet.module}.svg").write_text(compiled.svg, encoding="utf-8")
    cairosvg.svg2png(bytestring=compiled.svg.encode("utf-8"), write_to=str(CF_DIR / f"{sheet.module}.png"), output_width=1400)
    print(f"[OK cktir-flow] {sheet.module} -> 0 violations, 0 warnings")
    return geom_path, len(mod.devices), len(mod.instances)


def rebuild_analog_canvas(sheet: SheetSpec, geom_path: Path) -> None:
    """Invoke external why250/analog-canvas import_cktir_geom.py subprocess via .geom.json v2 contract."""
    importer = os.environ.get("ANALOG_CANVAS_IMPORTER", "")
    if not importer or not Path(importer).is_file():
        raise RuntimeError("Set ANALOG_CANVAS_IMPORTER=/path/to/analog-canvas/scripts/import_cktir_geom.py to run analog-canvas engine.")
    env = dict(os.environ)
    node_bin = os.environ.get("NODE_BIN_DIR", "")
    if node_bin:
        env["PATH"] = f"{node_bin}:{env.get('PATH', '')}"
    AC_DIR.mkdir(parents=True, exist_ok=True)
    res = subprocess.run(
        [sys.executable, importer, str(geom_path), "--out-dir", str(AC_DIR), "--process", "sg13g2", "--scale", "1.5"],
        env=env,
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        raise RuntimeError(f"analog-canvas failed for {sheet.module}:\n{res.stdout}\n{res.stderr}")
    print(f"[OK analog-canvas] {sheet.module}")


def write_manifest(counts: dict[str, tuple[int, int]]) -> None:
    sheets_out: list[dict[str, Any]] = []
    for s in SG13G2_SHEETS:
        devs, insts = counts[s.module]
        m = s.module
        ac_ready = all((AC_DIR / f"{m}.{ext}").is_file() for ext in ("icproj.json", "svg", "png"))
        sheets_out.append(
            {
                "module": m,
                "block": s.block,
                "description": s.description,
                "spice_source": s.spice_source,
                "device_count": devs,
                "instance_count": insts,
                "cktir_flow": {
                    "status": "approved",
                    "audit_violations": 0,
                    "aesthetic_warnings": 0,
                    "sketch": f"docs/schematics/cktir_flow/{m}.sketch.json",
                    "geom": f"docs/schematics/cktir_flow/{m}.geom.json",
                    "svg": f"docs/schematics/cktir_flow/{m}.svg",
                    "png": f"docs/schematics/cktir_flow/{m}.png",
                },
                "analog_canvas": {
                    "status": "approved" if ac_ready else "pending",
                    "icproj": f"docs/schematics/analog_canvas/{m}.icproj.json",
                    "svg": f"docs/schematics/analog_canvas/{m}.svg",
                    "png": f"docs/schematics/analog_canvas/{m}.png",
                },
            }
        )
    MANIFEST_PATH.parent.mkdir(parents=True, exist_ok=True)
    MANIFEST_PATH.write_text(
        json.dumps({"project": "SG13G2_2.4GHz_LC_VCO_FPLL", "pdk": "ihp-sg13g2", "sheets": sheets_out}, indent=2) + "\n",
        encoding="utf-8",
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--list", action="store_true", help="List all 8 registered SG13G2 PLL sheets.")
    ap.add_argument("--module", default=None, help="Rebuild only a single module by name.")
    ap.add_argument("--engine", choices=("cktir-flow", "analog-canvas", "both"), default="cktir-flow")
    args = ap.parse_args(argv)

    if args.list:
        for idx, s in enumerate(SG13G2_SHEETS, 1):
            print(f"{idx:2d}. {s.module:16s} [{s.block:4s}] {s.spice_source} — {s.description}")
        return 0

    selected = [s for s in SG13G2_SHEETS if args.module is None or s.module == args.module]
    if not selected:
        raise SystemExit(f"Unknown module: {args.module}")

    counts: dict[str, tuple[int, int]] = {}
    for s in SG13G2_SHEETS:
        if s in selected and args.engine in ("cktir-flow", "both"):
            geom_path, devs, insts = rebuild_cktir_flow(s)
            counts[s.module] = (devs, insts)
        else:
            _, mod = _load_module(s)
            counts[s.module] = (len(mod.devices), len(mod.instances))
            geom_path = CF_DIR / f"{s.module}.geom.json"
        if s in selected and args.engine in ("analog-canvas", "both"):
            rebuild_analog_canvas(s, geom_path)

    write_manifest(counts)
    print(f"Updated {MANIFEST_PATH.relative_to(REPO)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
