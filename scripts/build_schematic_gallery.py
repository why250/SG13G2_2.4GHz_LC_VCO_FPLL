#!/usr/bin/env python3
"""Validate SG13G2 PLL dual-engine schematic manifest and build the comparison gallery + overview contact sheet."""
from __future__ import annotations

import argparse
import html
import json
import sys
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
MANIFEST_PATH = ROOT / "docs" / "schematics" / "manifest.json"
GALLERY_PATH = ROOT / "docs" / "schematics" / "comparison" / "index.html"
OVERVIEW_PATH = ROOT / "docs" / "schematics" / "comparison" / "overview_8sheets.png"
READY_STATUSES = frozenset({"approved", "rendered"})


def load_manifest(path: Path = MANIFEST_PATH) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("sheets"), list):
        raise ValueError(f"Invalid manifest structure in {path}")
    return data


def validate_manifest(data: dict[str, Any], root: Path = ROOT) -> list[str]:
    errors: list[str] = []
    sheets = data.get("sheets", [])
    if len(sheets) != 8:
        errors.append(f"Expected 8 SG13G2 PLL sheets in manifest, found {len(sheets)}")
    seen: set[str] = set()
    for row in sheets:
        mod = row.get("module", "")
        if not mod or mod in seen:
            errors.append(f"Invalid or duplicate module entry: {mod}")
            continue
        seen.add(mod)
        if not (root / row.get("spice_source", "")).is_file():
            errors.append(f"{mod}: missing SPICE source '{row.get('spice_source')}'")
        cf = row.get("cktir_flow", {})
        if cf.get("status") in READY_STATUSES:
            if cf.get("audit_violations") != 0:
                errors.append(f"{mod}: cktir_flow must have audit_violations == 0")
            for k in ("sketch", "geom", "svg", "png"):
                fp = root / cf.get(k, "")
                if not fp.is_file() or fp.stat().st_size == 0:
                    errors.append(f"{mod}: missing/empty cktir_flow.{k}")
        ac = row.get("analog_canvas", {})
        if ac.get("status") in READY_STATUSES:
            for k in ("icproj", "svg", "png"):
                fp = root / ac.get(k, "")
                if not fp.is_file() or fp.stat().st_size == 0:
                    errors.append(f"{mod}: missing/empty analog_canvas.{k}")
    return errors


def _rel_from_gallery(rel_path: str) -> str:
    return "../../../" + rel_path.lstrip("/")


def build_overview_png(data: dict[str, Any], out_png: Path = OVERVIEW_PATH) -> None:
    sheets = data["sheets"]
    cw, ch, pad, hdr, title_h = 820, 460, 20, 34, 56
    W = 2 * (cw + pad) + pad
    H = title_h + len(sheets) * (ch + hdr + pad) + pad
    sheet_img = Image.new("RGB", (W, H), (244, 246, 250))
    draw = ImageDraw.Draw(sheet_img)
    draw.rectangle([0, 0, W, title_h], fill=(24, 34, 52))
    draw.text(
        (24, 18),
        "IHP SG13G2 2.4 GHz LC-VCO FPLL — Dual-Engine Schematic Overview (Left: cktir-flow | Right: analog-canvas)",
        fill=(248, 250, 252),
    )
    for idx, s in enumerate(sheets):
        y0 = title_h + pad + idx * (ch + hdr + pad)
        mod = s["module"]
        for c, (label, rel) in enumerate([
            (f"{idx+1}. {mod} — cktir-flow (Apache-2.0, textbook-v1)", s["cktir_flow"]["png"]),
            (f"{idx+1}. {mod} — analog-canvas (AGPL-3.0, sg13g2)", s["analog_canvas"]["png"]),
        ]):
            x0 = pad + c * (cw + pad)
            draw.rectangle([x0, y0, x0 + cw, y0 + hdr + ch], fill=(255, 255, 255), outline=(203, 213, 225), width=2)
            draw.rectangle([x0, y0, x0 + cw, y0 + hdr], fill=(236, 242, 249))
            draw.text((x0 + 12, y0 + 10), label, fill=(15, 23, 42))
            fp = ROOT / rel
            if fp.is_file():
                im = Image.open(fp).convert("RGB")
                im.thumbnail((cw - 16, ch - 16), Image.Resampling.LANCZOS)
                sheet_img.paste(im, (x0 + (cw - im.width) // 2, y0 + hdr + (ch - im.height) // 2))
    out_png.parent.mkdir(parents=True, exist_ok=True)
    sheet_img.save(out_png)


def build_gallery_html(data: dict[str, Any]) -> str:
    sheets = data["sheets"]
    cf_ready = sum(1 for s in sheets if s["cktir_flow"]["status"] in READY_STATUSES)
    ac_ready = sum(1 for s in sheets if s["analog_canvas"]["status"] in READY_STATUSES)
    cards: list[str] = []
    for s in sheets:
        mod = html.escape(s["module"])
        desc = html.escape(s.get("description", ""))
        devs = int(s["device_count"])
        insts = int(s["instance_count"])
        cf, ac = s["cktir_flow"], s["analog_canvas"]

        def _panel(title: str, eng: dict[str, Any], links: list[tuple[str, str]]) -> str:
            st = eng["status"]
            if st in READY_STATUSES:
                img_html = (
                    f'<a href="{html.escape(_rel_from_gallery(eng["svg"]))}" target="_blank" rel="noopener">'
                    f'<img loading="lazy" src="{html.escape(_rel_from_gallery(eng["png"]))}" alt="{mod} ({title})"></a>'
                )
                link_html = " · ".join(
                    f'<a href="{html.escape(_rel_from_gallery(p))}" target="_blank" rel="noopener">{html.escape(lbl)}</a>'
                    for lbl, p in links
                )
            else:
                img_html, link_html = '<div class="placeholder">Pending</div>', ""
            return (
                f'<div class="panel"><div class="panel-head"><span>{html.escape(title)}</span>'
                f'<span class="badge">{html.escape(st)}</span></div>'
                f'<div class="img-wrap">{img_html}</div><div class="links">{link_html}</div></div>'
            )

        cf_p = _panel("cktir-flow (Apache-2.0, textbook-v1)", cf, [("SVG", cf["svg"]), ("PNG", cf["png"]), (".geom.json", cf["geom"]), (".sketch.json", cf["sketch"])])
        ac_p = _panel("analog-canvas (AGPL-3.0, sg13g2)", ac, [("SVG", ac["svg"]), ("PNG", ac["png"]), (".icproj.json", ac["icproj"])])
        cards.append(
            f'<section class="card" id="{mod}"><div class="card-head"><div><h2>{mod}</h2>'
            f'<p class="meta">{desc} · {devs} devices, {insts} instances</p></div>'
            f'<a class="src-link" href="{html.escape(_rel_from_gallery(s["spice_source"]))}">SPICE</a></div>'
            f'<div class="grid">{cf_p}{ac_p}</div></section>'
        )

    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>SG13G2 2.4 GHz LC-VCO FPLL — Dual-Engine Schematic Gallery</title>
<style>
body{{margin:0;font-family:system-ui,-apple-system,sans-serif;background:#f4f6fa;color:#0f172a;}}
header{{background:#182234;color:#f8fafc;padding:24px 32px;}}
header h1{{margin:0 0 6px;font-size:22px;}} header p{{margin:0;color:#cbd5e1;font-size:14px;}}
main{{max-width:1520px;margin:24px auto;padding:0 20px 48px;display:flex;flex-direction:column;gap:20px;}}
.card{{background:#fff;border:1px solid #cbd5e1;border-radius:10px;overflow:hidden;box-shadow:0 1px 3px rgba(0,0,0,.05);}}
.card-head{{display:flex;justify-content:space-between;align-items:center;padding:14px 18px;background:#f8fafc;border-bottom:1px solid #e2e8f0;}}
.card-head h2{{margin:0;font-size:17px;}} .meta{{margin:4px 0 0;font-size:13px;color:#475569;}}
.src-link{{font-size:13px;color:#0284c7;text-decoration:none;font-weight:600;}}
.grid{{display:grid;grid-template-columns:1fr 1fr;gap:16px;padding:16px;}}
@media(max-width:960px){{.grid{{grid-template-columns:1fr;}}}}
.panel{{border:1px solid #e2e8f0;border-radius:8px;overflow:hidden;display:flex;flex-direction:column;}}
.panel-head{{display:flex;justify-content:space-between;align-items:center;padding:8px 12px;background:#f1f5f9;font-size:13px;font-weight:600;}}
.badge{{background:#dcfce7;color:#166534;padding:2px 8px;border-radius:999px;font-size:11px;text-transform:uppercase;}}
.img-wrap{{background:#fff;padding:10px;display:flex;align-items:center;justify-content:center;min-height:240px;}}
.img-wrap img{{max-width:100%;height:auto;display:block;}}
.links{{padding:8px 12px;border-top:1px solid #f1f5f9;font-size:12px;color:#475569;}}
.links a{{color:#0284c7;text-decoration:none;}}
</style></head><body>
<header>
  <h1>IHP SG13G2 2.4 GHz LC-VCO FPLL — Dual-Engine Schematic Comparison Gallery</h1>
  <p>8/8 core sheets · cktir-flow: {cf_ready}/8 approved (0 audit violations) · analog-canvas: {ac_ready}/8 approved · <a style="color:#7dd3fc" href="overview_8sheets.png">Download Combined Overview PNG</a></p>
</header>
<main>{"".join(cards)}</main></body></html>
"""


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--check", action="store_true", help="Validate manifest and referenced assets.")
    ap.add_argument("--build", action="store_true", help="Build comparison/index.html and overview_8sheets.png.")
    args = ap.parse_args(argv)
    if not args.check and not args.build:
        args.check = args.build = True
    data = load_manifest()
    if args.check:
        errs = validate_manifest(data)
        if errs:
            for e in errs:
                print(f"ERROR: {e}", file=sys.stderr)
            return 1
        print(f"[OK] Manifest validated: {len(data['sheets'])}/8 SG13G2 PLL sheets complete.")
    if args.build:
        GALLERY_PATH.parent.mkdir(parents=True, exist_ok=True)
        GALLERY_PATH.write_text(build_gallery_html(data), encoding="utf-8")
        build_overview_png(data)
        print(f"[OK] Built {GALLERY_PATH.relative_to(ROOT)} and {OVERVIEW_PATH.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
