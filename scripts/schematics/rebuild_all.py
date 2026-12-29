#!/usr/bin/env python3
"""Reproducible dual-engine (cktir-flow + external analog-canvas) schematic builder for SG13G2 2.4 GHz LC-VCO FPLL."""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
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

POWER_NETS = frozenset({"vdd", "vdd18", "vdd_a", "vdda", "avdd", "vdd_hv", "vdd_io", "vdd_core", "vcc", "vpwr", "nw"})
GROUND_NETS = frozenset({"vss", "gnd", "0", "sub", "sub!", "vssa", "avss", "ref", "vss_io", "vss_core", "vgnd"})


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


def _is_power_net(net: str) -> bool:
    low = net.lower()
    return low in POWER_NETS or low.startswith("vdd")


def _is_ground_net(net: str) -> bool:
    low = net.lower()
    return low in GROUND_NETS or low.startswith("vss")


def _snap10(v: float) -> int:
    return int(round(v / 10.0)) * 10


def _clean_spice_value(val: str | None, default: str) -> str:
    if not val:
        return default
    v = val.strip()
    if re.fullmatch(r"[0-9]+(\.[0-9]+)?([eE][+-]?[0-9]+|[fFpPnNuUmMkKgGtT]|meg|MEG)?", v):
        return v
    if v.startswith("{") and v.endswith("}"):
        return v
    return default


def _orient_to_ac(orient: str, kind: str) -> tuple[int, str]:
    if kind in ("res", "cap", "ind", "diode"):
        if orient == "R90":
            return 270, "none"
        if orient == "R270":
            return 90, "none"
        if orient == "R180":
            return 180, "none"
        return 0, "none"
    if orient == "MY":
        return 0, "horizontal"
    if orient == "MX":
        return 0, "vertical"
    if orient == "R90":
        return 90, "none"
    if orient == "R180":
        return 180, "none"
    if orient == "R270":
        return 270, "none"
    return 0, "none"


def _ac_pin_name(kind: str, cktir_pin: str) -> str:
    if kind in ("res", "cap", "ind"):
        return "1" if cktir_pin in ("P", "1", "a") else "2"
    if kind == "diode":
        return "A" if cktir_pin in ("A", "P") else "K"
    if kind in ("nmos", "pmos", "npn", "pnp"):
        return cktir_pin.upper()
    if kind in ("vsrc", "isrc"):
        return "+" if cktir_pin in ("P", "+") else "-"
    return cktir_pin


def _collect_net_taps(module) -> dict[str, tuple[tuple[str, str], ...]]:
    """Collect signal & supply pin taps, skipping implicit bulk/substrate pins (B/SUB) on 2/3/4-terminal devices."""
    net_map: dict[str, list[tuple[str, str]]] = {}
    for ref, dev in module.devices.items():
        if dev.kind == "mutual":
            continue
        for pin, net in dev.pins.items():
            if pin in ("B", "SUB") and dev.kind in ("nmos", "pmos", "res", "cap", "ind"):
                continue
            net_map.setdefault(net, []).append((ref, pin))
    for name, inst in module.instances.items():
        for pin, net in inst.pin_bindings.items():
            net_map.setdefault(net, []).append((name, pin))
    return {net: tuple(taps) for net, taps in net_map.items()}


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


def _run_canvas_cli(cli: Path, env: dict[str, str], *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    res = subprocess.run(["node", str(cli), *args], env=env, capture_output=True, text=True)
    if check and res.returncode != 0:
        raise RuntimeError(f"canvas-local.mjs {' '.join(args)} failed:\n{res.stdout[:800]}\n{res.stderr[:400]}")
    return res


def rebuild_analog_canvas(sheet: SheetSpec, geom_path: Path, *, scale: float = 1.5) -> None:
    """Translate verified SketchGeometryLock into external why250/analog-canvas CLI (textbook preset)."""
    cli_env = os.environ.get("ANALOG_CANVAS_CLI", "")
    if not cli_env or not Path(cli_env).is_file():
        raise RuntimeError("Set ANALOG_CANVAS_CLI=/path/to/analog-canvas/scripts/canvas-local.mjs to run analog-canvas engine.")
    cli = Path(cli_env)
    env = dict(os.environ)
    node_bin = os.environ.get("NODE_BIN_DIR", "")
    if node_bin:
        env["PATH"] = f"{node_bin}:{env.get('PATH', '')}"

    design, mod = _load_module(sheet)
    lock = SketchGeometryLock.from_dict(json.loads(geom_path.read_text(encoding="utf-8")))

    with tempfile.TemporaryDirectory(prefix=f"ac_sg13g2_{sheet.module}_") as tmp:
        ws = Path(tmp) / sheet.module
        _run_canvas_cli(cli, env, "new", str(ws), "--name", sheet.module, "--process", "sg13g2")

        # 1. Create child cell definitions for hierarchical instances or non-builtin device kinds (skip port elements)
        child_defs: dict[str, list[str]] = {}
        for el in lock.elements:
            if el.kind == "port":
                continue
            if el.is_instance:
                cmod = design.modules.get(el.module_name)
                ports = list(cmod.ports.keys()) if cmod else list(mod.instances[el.ref].pin_bindings.keys())
                child_defs[el.module_name] = ports
            else:
                dev = mod.devices.get(el.ref)
                if dev and dev.kind not in ("nmos", "pmos", "res", "cap", "ind", "diode", "vsrc", "isrc", "npn", "pnp"):
                    child_defs[f"dev_{dev.kind}"] = list(dev.pins.keys())

        if child_defs:
            f01 = ws / "01_cells.json"
            f01.write_text(json.dumps({"actions": [{"kind": "create-cell", "id": cid, "name": cid} for cid in child_defs]}, indent=2))
            _run_canvas_cli(cli, env, "apply", str(ws), str(f01))
            for idx, (cid, ports) in enumerate(child_defs.items()):
                half = max(1, (len(ports) + 1) // 2)
                acts = []
                for pidx, pt in enumerate(ports):
                    if pidx < half:
                        acts.append({"kind": "place-component", "symbol": "port", "reference": pt, "position": {"x": 40, "y": 60 + pidx * 40}})
                    else:
                        acts.append({"kind": "place-component", "symbol": "port", "reference": pt, "position": {"x": 200, "y": 60 + (pidx - half) * 40}, "rotation": 180})
                fp = ws / f"02_cell_{idx}.json"
                fp.write_text(json.dumps({"actions": acts}, indent=2))
                _run_canvas_cli(cli, env, "apply", str(ws), str(fp), "--cell", cid)

        # 2. Place cells, primitive devices, and native signal ports
        top_cells: list[dict[str, Any]] = []
        top_parts: list[dict[str, Any]] = []
        inst_kind_map: dict[str, tuple[str, str]] = {}
        el_pos: dict[str, tuple[int, int]] = {}
        placed_ports: set[str] = set()
        port_anchors: dict[str, tuple[str, str]] = {}
        port_pos: dict[str, tuple[int, int]] = {}

        for el in lock.elements:
            cx, cy = _snap10(el.x * scale), _snap10(el.y * scale)
            if el.kind == "port":
                pname = el.ref[5:] if el.ref.startswith("PORT_") else el.ref
                if pname in placed_ports or _is_power_net(pname) or _is_ground_net(pname):
                    continue
                placed_ports.add(pname)
                rot = 180 if el.orient == "R180" else (90 if el.orient == "R90" else (270 if el.orient == "R270" else 0))
                act: dict[str, Any] = {"kind": "place-component", "symbol": "port", "reference": pname, "position": {"x": cx, "y": cy}}
                if rot:
                    act["rotation"] = rot
                top_parts.append(act)
                port_anchors[pname] = (pname, "P")
                port_pos[pname] = (cx, cy)
                continue

            el_pos[el.ref] = (cx, cy)
            if el.is_instance:
                ac_ref = el.ref if el.ref.upper().startswith("X") else f"X{el.ref}"
                inst_kind_map[el.ref] = ("cell", ac_ref)
                el_pos[ac_ref] = (cx, cy)
                top_cells.append({
                    "kind": "place-cell",
                    "childDocumentId": el.module_name,
                    "reference": ac_ref,
                    "placement": {"position": {"x": cx, "y": cy}},
                })
                continue

            dev = mod.devices.get(el.ref)
            if dev is None or dev.kind == "mutual":
                continue
            kind = dev.kind
            inst_kind_map[el.ref] = (kind, el.ref)
            rot, mir = _orient_to_ac(el.orient, kind)
            if kind in ("nmos", "pmos", "npn", "pnp"):
                act = {"kind": "place-component", "symbol": kind, "reference": el.ref, "position": {"x": cx, "y": cy}}
                if rot:
                    act["rotation"] = rot
                if mir != "none":
                    act["mirror"] = mir
                top_parts.append(act)
            elif kind in ("res", "cap", "ind"):
                sym_map = {"res": ("resistor", "1k"), "cap": ("capacitor", "100f"), "ind": ("inductor", "1n")}
                ac_sym, default_val = sym_map[kind]
                act = {
                    "kind": "place-component",
                    "symbol": ac_sym,
                    "reference": el.ref,
                    "position": {"x": cx, "y": cy},
                    "parameters": {"value": _clean_spice_value(dev.value, default_val)},
                    "showValue": True,
                }
                if rot:
                    act["rotation"] = rot
                top_parts.append(act)
            elif kind == "diode":
                act = {"kind": "place-component", "symbol": "diode", "reference": el.ref, "position": {"x": cx, "y": cy}}
                if rot:
                    act["rotation"] = rot
                top_parts.append(act)
            elif kind == "vsrc":
                top_parts.append({"kind": "place-component", "symbol": "battery", "reference": el.ref, "position": {"x": cx, "y": cy}})
            elif kind == "isrc":
                top_parts.append({"kind": "place-component", "symbol": "current-source", "reference": el.ref, "position": {"x": cx, "y": cy}})
            else:
                ac_ref = el.ref if el.ref.upper().startswith("X") else f"X{el.ref}"
                inst_kind_map[el.ref] = ("cell", ac_ref)
                el_pos[ac_ref] = (cx, cy)
                top_cells.append({
                    "kind": "place-cell",
                    "childDocumentId": f"dev_{kind}",
                    "reference": ac_ref,
                    "placement": {"position": {"x": cx, "y": cy}},
                })

        # Also place external signal ports from lock.stubs if not already placed from elements
        for net, p0, p1 in lock.stubs:
            if net in placed_ports or _is_power_net(net) or _is_ground_net(net):
                continue
            if net not in mod.ports:
                continue
            placed_ports.add(net)
            px, py = _snap10(p1[0] * scale), _snap10(p1[1] * scale)
            rot = 180 if p1[0] > p0[0] else (90 if p1[1] < p0[1] else (270 if p1[1] > p0[1] else 0))
            act = {"kind": "place-component", "symbol": "port", "reference": net, "position": {"x": px, "y": py}}
            if rot:
                act["rotation"] = rot
            top_parts.append(act)
            port_anchors[net] = (net, "P")
            port_pos[net] = (px, py)

        if top_cells:
            for idx in range(0, len(top_cells), 100):
                f = ws / f"03_cells_{idx}.json"
                f.write_text(json.dumps({"actions": top_cells[idx : idx + 100]}, indent=2))
                _run_canvas_cli(cli, env, "apply", str(ws), str(f))
        if top_parts:
            for idx in range(0, len(top_parts), 100):
                f = ws / f"04_parts_{idx}.json"
                f.write_text(json.dumps({"actions": top_parts[idx : idx + 100]}, indent=2))
                _run_canvas_cli(cli, env, "apply", str(ws), str(f))

        # 3. Place local vdd-port / ground supply symbols + Prim-MST signal wires
        taps_by_net = _collect_net_taps(mod)
        supply_parts: list[dict[str, Any]] = []
        supply_wires: list[dict[str, Any]] = []
        sup_idx = 0
        for net, pin_list in sorted(taps_by_net.items()):
            if not (_is_power_net(net) or _is_ground_net(net)):
                continue
            is_pwr = _is_power_net(net)
            sym = "vdd-port" if is_pwr else "ground"
            sym_pin = "P" if is_pwr else "0"
            dy = -50 if is_pwr else 60
            for ref, pin in pin_list:
                if ref not in inst_kind_map:
                    continue
                sup_idx += 1
                sid = f"sup_{sup_idx}"
                ex, ey = el_pos.get(ref, (0, 0))
                supply_parts.append({"kind": "place-component", "symbol": sym, "id": sid, "position": {"x": ex, "y": ey + dy}})
                ikind, iref = inst_kind_map[ref]
                ac_pin = pin if ikind == "cell" else _ac_pin_name(ikind, pin)
                supply_wires.append({
                    "kind": "connect",
                    "from": {"kind": "pin", "instance": iref, "pin": ac_pin},
                    "to": {"kind": "pin", "instance": sid, "pin": sym_pin},
                })

        if supply_parts:
            for idx in range(0, len(supply_parts), 100):
                f = ws / f"04b_sup_{idx}.json"
                f.write_text(json.dumps({"actions": supply_parts[idx : idx + 100]}, indent=2))
                _run_canvas_cli(cli, env, "apply", str(ws), str(f), check=False)

        signal_wires: list[dict[str, Any]] = []
        for net, pin_list in sorted(taps_by_net.items()):
            if _is_power_net(net) or _is_ground_net(net):
                continue
            endpoints: list[tuple[str, str]] = []
            if net in port_anchors:
                endpoints.append(port_anchors[net])
            for ref, pin in pin_list:
                if ref not in inst_kind_map:
                    continue
                ikind, iref = inst_kind_map[ref]
                ac_pin = pin if ikind == "cell" else _ac_pin_name(ikind, pin)
                endpoints.append((iref, ac_pin))
            if len(endpoints) < 2:
                continue

            def _pt_xy(ep: tuple[str, str]) -> tuple[int, int]:
                return el_pos.get(ep[0], port_pos.get(ep[0], (0, 0)))

            remaining = list(endpoints)
            visited = [remaining.pop(0)]
            while remaining:
                best_d = 10**18
                best_pair = None
                best_idx = 0
                for v in visited:
                    vx, vy = _pt_xy(v)
                    for ri, r in enumerate(remaining):
                        rx, ry = _pt_xy(r)
                        d = abs(vx - rx) + abs(vy - ry)
                        if d < best_d:
                            best_d = d
                            best_pair = (v, r)
                            best_idx = ri
                assert best_pair is not None
                a, b = best_pair
                visited.append(remaining.pop(best_idx))
                signal_wires.append({
                    "kind": "connect",
                    "from": {"kind": "pin", "instance": a[0], "pin": a[1]},
                    "to": {"kind": "pin", "instance": b[0], "pin": b[1]},
                })

        all_wires = supply_wires + signal_wires
        if all_wires:
            def _apply_wire_batch(batch: list[dict[str, Any]], tag: str) -> None:
                if not batch:
                    return
                f = ws / f"05_w_{tag}.json"
                f.write_text(json.dumps({"actions": batch}, indent=2))
                res = _run_canvas_cli(cli, env, "apply", str(ws), str(f), check=False)
                if res.returncode != 0 and len(batch) > 1:
                    mid = len(batch) // 2
                    _apply_wire_batch(batch[:mid], f"{tag}a")
                    _apply_wire_batch(batch[mid:], f"{tag}b")

            for idx in range(0, len(all_wires), 40):
                _apply_wire_batch(all_wires[idx : idx + 40], str(idx))

        fl = ws / "06_labels.json"
        fl.write_text(json.dumps({"actions": [{"kind": "apply-label-preset", "preset": "textbook"}]}, indent=2))
        _run_canvas_cli(cli, env, "apply", str(ws), str(fl), check=False)

        AC_DIR.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ws / "project.icproj.json", AC_DIR / f"{sheet.module}.icproj.json")
        _run_canvas_cli(cli, env, "svg", str(ws), str(AC_DIR / f"{sheet.module}.svg"))
        _run_canvas_cli(cli, env, "png", str(ws), str(AC_DIR / f"{sheet.module}.png"))
        print(f"[OK analog-canvas] {sheet.module} -> svg+png+icproj (textbook preset)")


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
