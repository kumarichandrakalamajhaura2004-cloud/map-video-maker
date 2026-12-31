#!/usr/bin/env python3
"""Cinematic online-CPU map animation renderer (pure Python + Pillow + FFmpeg).

Supports single-country spotlight zoom (e.g. "Nepal") and multi-country
animated route tours (e.g. "Nepal, Malaysia"). Streams raw RGB frames directly
to FFmpeg so RAM stays low and rendering finishes quickly on GitHub Actions.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import sys
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, List, Optional, Sequence, Tuple

from PIL import Image, ImageDraw, ImageFilter, ImageFont

PRIMARY_GEOJSON_URL = (
    "https://raw.githubusercontent.com/nvkelso/natural-earth-vector/"
    "master/geojson/ne_50m_admin_0_countries.geojson"
)
FALLBACK_GEOJSON_URL = (
    "https://raw.githubusercontent.com/datasets/geo-countries/"
    "main/data/countries-110m.geojson"
)

NAME_KEYS = (
    "ADMIN",
    "NAME",
    "name",
    "NAME_LONG",
    "FORMAL_EN",
    "SOVEREIGNT",
    "ADM0_A3",
    "ADM0_ISO",
    "ISO_A3",
    "ISO_A3_EH",
    "ISO_A2",
    "ISO3166-1-Alpha-3",
    "ISO3166-1-Alpha-2",
)

Ring = List[Tuple[float, float]]
Poly = Tuple[Ring, List[Ring]]  # (exterior, holes)


@dataclass
class CountryShape:
    name: str
    aliases: List[str]
    polygons: List[Poly]
    bbox: Tuple[float, float, float, float]  # min_lon, min_lat, max_lon, max_lat
    center: Tuple[float, float]  # lon, lat (largest polygon centroid approx)


def slugify(text: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "_", text.strip().lower()).strip("_")
    return cleaned or "map"


def parse_hex_color(value: str, fallback: Tuple[int, int, int] = (0, 229, 255)) -> Tuple[int, int, int]:
    raw = (value or "").strip().lstrip("#")
    if len(raw) == 3:
        raw = "".join(ch * 2 for ch in raw)
    if len(raw) != 6:
        return fallback
    try:
        return (int(raw[0:2], 16), int(raw[2:4], 16), int(raw[4:6], 16))
    except ValueError:
        return fallback


def lighten(rgb: Tuple[int, int, int], factor: float) -> Tuple[int, int, int]:
    return tuple(min(255, int(c + (255 - c) * factor)) for c in rgb)  # type: ignore[return-value]


def ease_in_out_cubic(t: float) -> float:
    t = max(0.0, min(1.0, t))
    return 4 * t * t * t if t < 0.5 else 1 - ((-2 * t + 2) ** 3) / 2


def ease_out_cubic(t: float) -> float:
    t = max(0.0, min(1.0, t))
    return 1 - (1 - t) ** 3


def lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def download_file(url: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url, headers={"User-Agent": "map-video-maker/1.0"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = resp.read()
    dest.write_bytes(data)


def load_geojson_data(assets_dir: Path, cache_dir: Path) -> dict:
    custom = assets_dir / "countries.geojson"
    if custom.is_file():
        print(f"Using custom GeoJSON: {custom}")
        return json.loads(custom.read_text(encoding="utf-8"))

    cached = cache_dir / "ne_50m_admin_0_countries.geojson"
    if cached.is_file() and cached.stat().st_size > 100_000:
        print(f"Using cached GeoJSON: {cached}")
        return json.loads(cached.read_text(encoding="utf-8"))

    for url, target in (
        (PRIMARY_GEOJSON_URL, cached),
        (FALLBACK_GEOJSON_URL, cache_dir / "countries-110m.geojson"),
    ):
        if target.is_file() and target.stat().st_size > 50_000:
            print(f"Using cached fallback GeoJSON: {target}")
            return json.loads(target.read_text(encoding="utf-8"))
        try:
            print(f"Downloading world borders from {url} ...")
            download_file(url, target)
            return json.loads(target.read_text(encoding="utf-8"))
        except Exception as exc:
            print(f"Download failed for {url}: {exc}", file=sys.stderr)

    raise RuntimeError("Could not load any GeoJSON borders file.")


def ring_area_and_center(ring: Ring) -> Tuple[float, Tuple[float, float]]:
    if len(ring) < 3:
        return (0.0, ring[0] if ring else (0.0, 0.0))
    area2 = 0.0
    cx = 0.0
    cy = 0.0
    for i in range(len(ring)):
        x0, y0 = ring[i]
        x1, y1 = ring[(i + 1) % len(ring)]
        cross = x0 * y1 - x1 * y0
        area2 += cross
        cx += (x0 + x1) * cross
        cy += (y0 + y1) * cross
    if abs(area2) < 1e-9:
        avg_x = sum(p[0] for p in ring) / len(ring)
        avg_y = sum(p[1] for p in ring) / len(ring)
        return (0.0, (avg_x, avg_y))
    return (abs(area2) * 0.5, (cx / (3.0 * area2), cy / (3.0 * area2)))


def parse_geometry(geometry: Optional[dict]) -> List[Poly]:
    if not geometry:
        return []
    gtype = geometry.get("type")
    coords = geometry.get("coordinates") or []
    raw_polys: List[list] = []
    if gtype == "Polygon":
        raw_polys = [coords]
    elif gtype == "MultiPolygon":
        raw_polys = coords
    else:
        return []

    parsed: List[Poly] = []
    for raw_poly in raw_polys:
        if not raw_poly or not raw_poly[0]:
            continue
        exterior: Ring = [(float(pt[0]), float(pt[1])) for pt in raw_poly[0] if len(pt) >= 2]
        if len(exterior) < 3:
            continue
        holes: List[Ring] = []
        for h in raw_poly[1:]:
            hr: Ring = [(float(pt[0]), float(pt[1])) for pt in h if len(pt) >= 2]
            if len(hr) >= 3:
                holes.append(hr)
        parsed.append((exterior, holes))
    return parsed


def build_country_shape(feature: dict, override_name: Optional[str] = None) -> Optional[CountryShape]:
    polys = parse_geometry(feature.get("geometry"))
    if not polys:
        return None
    props = feature.get("properties") or {}
    aliases: List[str] = []
    display_name = override_name or ""
    for key in NAME_KEYS:
        val = props.get(key)
        if isinstance(val, str) and val.strip() and val.strip() != "-99":
            cleaned = val.strip()
            if cleaned.lower() not in [a.lower() for a in aliases]:
                aliases.append(cleaned)
            if not display_name and key in ("NAME", "ADMIN", "name", "NAME_LONG"):
                display_name = cleaned
    if not display_name:
        display_name = aliases[0] if aliases else "Unknown"

    lons = [p[0] for ext, _ in polys for p in ext]
    lats = [p[1] for ext, _ in polys for p in ext]
    bbox = (min(lons), min(lats), max(lons), max(lats))

    # Handle anti-meridian wrap nicely if a polygon crosses +-180 degrees.
    if bbox[2] - bbox[0] > 250.0:
        best_poly = max(polys, key=lambda pl: ring_area_and_center(pl[0])[0])
        _, center = ring_area_and_center(best_poly[0])
        best_lons = [p[0] for p in best_poly[0]]
        best_lats = [p[1] for p in best_poly[0]]
        bbox = (min(best_lons), min(best_lats), max(best_lons), max(best_lats))
    else:
        best_poly = max(polys, key=lambda pl: ring_area_and_center(pl[0])[0])
        _, center = ring_area_and_center(best_poly[0])

    return CountryShape(
        name=display_name,
        aliases=aliases,
        polygons=polys,
        bbox=bbox,
        center=center,
    )


def parse_all_countries(geojson: dict) -> List[CountryShape]:
    shapes: List[CountryShape] = []
    for feat in geojson.get("features") or []:
        shape = build_country_shape(feat)
        if shape:
            shapes.append(shape)
    return shapes


def load_custom_country(query: str, assets_dir: Path) -> Optional[CountryShape]:
    candidate = assets_dir / f"{slugify(query)}.geojson"
    if not candidate.is_file():
        return None
    print(f"Using custom border file for {query}: {candidate}")
    data = json.loads(candidate.read_text(encoding="utf-8"))
    if data.get("type") == "Feature":
        return build_country_shape(data, override_name=query.strip())
    if data.get("type") == "FeatureCollection":
        polys: List[Poly] = []
        for feat in data.get("features") or []:
            polys.extend(parse_geometry(feat.get("geometry")))
        if not polys:
            return None
        lons = [p[0] for ext, _ in polys for p in ext]
        lats = [p[1] for ext, _ in polys for p in ext]
        best = max(polys, key=lambda pl: ring_area_and_center(pl[0])[0])
        _, center = ring_area_and_center(best[0])
        return CountryShape(
            name=query.strip(),
            aliases=[query.strip()],
            polygons=polys,
            bbox=(min(lons), min(lats), max(lons), max(lats)),
            center=center,
        )
    return None


def find_country(query: str, shapes: Sequence[CountryShape], assets_dir: Path) -> CountryShape:
    custom = load_custom_country(query, assets_dir)
    if custom:
        return custom

    q = query.strip().lower()
    for shape in shapes:
        if any(a.lower() == q for a in shape.aliases):
            return shape
    for shape in shapes:
        if any(q in a.lower() for a in shape.aliases):
            return shape
    sample = ", ".join(sorted(s.name for s in shapes)[:15])
    raise ValueError(f"Country '{query}' not found in GeoJSON. Sample names: {sample} ...")


def load_font(size: int, bold: bool = True) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
    ]
    for path in candidates:
        if Path(path).is_file():
            return ImageFont.truetype(path, size=size)
    return ImageFont.load_default()


def make_ocean_background(width: int, height: int) -> Image.Image:
    """Create a rich dark ocean vertical gradient with a subtle vignette."""
    strip = Image.new("RGB", (1, height))
    top = (8, 18, 34)
    mid = (12, 30, 52)
    bot = (5, 11, 22)
    pixels = []
    for y in range(height):
        t = y / max(1, height - 1)
        if t < 0.45:
            u = t / 0.45
            c = tuple(int(lerp(top[i], mid[i], u)) for i in range(3))
        else:
            u = (t - 0.45) / 0.55
            c = tuple(int(lerp(mid[i], bot[i], u)) for i in range(3))
        pixels.append(c)
    strip.putdata(pixels)
    return strip.resize((width, height), resample=Image.Resampling.BILINEAR)


def make_vignette_overlay(width: int, height: int) -> Image.Image:
    overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    top_h = int(height * 0.24)
    for y in range(top_h):
        alpha = int(165 * ((1.0 - y / max(1, top_h)) ** 1.6))
        draw.line([(0, y), (width, y)], fill=(3, 8, 16, alpha))
    bot_h = int(height * 0.20)
    for i in range(bot_h):
        y = height - 1 - i
        alpha = int(180 * ((1.0 - i / max(1, bot_h)) ** 1.6))
        draw.line([(0, y), (width, y)], fill=(3, 8, 16, alpha))
    return overlay


def fit_camera_for_bbox(
    bbox: Tuple[float, float, float, float],
    width: int,
    height: int,
    padding: float = 1.85,
    min_span_lon: float = 6.0,
) -> Tuple[float, float, float]:
    """Return (center_lon, center_lat, lon_span) with cos(lat) aspect correction."""
    min_lon, min_lat, max_lon, max_lat = bbox
    c_lon = (min_lon + max_lon) * 0.5
    c_lat = max(-72.0, min(72.0, (min_lat + max_lat) * 0.5))
    cos_lat = max(0.25, math.cos(math.radians(c_lat)))

    raw_lon = max(max_lon - min_lon, 0.4) * padding
    raw_lat = max(max_lat - min_lat, 0.4) * padding
    aspect = width / max(1.0, float(height))
    # Required lon span so height fits comfortably inside frame:
    needed_lon_for_lat = (raw_lat / cos_lat) * aspect
    lon_span = max(raw_lon, needed_lon_for_lat, min_span_lon)
    return (c_lon, c_lat, min(320.0, lon_span))


def project(
    lon: float,
    lat: float,
    c_lon: float,
    c_lat: float,
    lon_span: float,
    width: int,
    height: int,
) -> Tuple[float, float]:
    cos_lat = max(0.25, math.cos(math.radians(c_lat)))
    px_per_lon = width / max(1e-6, lon_span)
    px_per_lat = px_per_lon / cos_lat
    x = width * 0.5 + (lon - c_lon) * px_per_lon
    y = height * 0.5 - (lat - c_lat) * px_per_lat
    return (x, y)


def project_ring(
    ring: Ring,
    c_lon: float,
    c_lat: float,
    lon_span: float,
    width: int,
    height: int,
) -> List[Tuple[float, float]]:
    cos_lat = max(0.25, math.cos(math.radians(c_lat)))
    px_per_lon = width / max(1e-6, lon_span)
    px_per_lat = px_per_lon / cos_lat
    hw = width * 0.5
    hh = height * 0.5
    return [(hw + (lon - c_lon) * px_per_lon, hh - (lat - c_lat) * px_per_lat) for lon, lat in ring]


def camera_bbox(
    c_lon: float, c_lat: float, lon_span: float, width: int, height: int
) -> Tuple[float, float, float, float]:
    cos_lat = max(0.25, math.cos(math.radians(c_lat)))
    lat_span = lon_span * (height / max(1.0, float(width))) * cos_lat
    return (
        c_lon - lon_span * 0.55,
        c_lat - lat_span * 0.55,
        c_lon + lon_span * 0.55,
        c_lat + lat_span * 0.55,
    )


def bbox_intersects(a: Tuple[float, float, float, float], b: Tuple[float, float, float, float]) -> bool:
    return not (a[2] < b[0] or a[0] > b[2] or a[3] < b[1] or a[1] > b[3])


def partial_polyline(pts: Sequence[Tuple[float, float]], progress: float) -> Tuple[List[Tuple[float, float]], Optional[Tuple[float, float]]]:
    if progress <= 0.0 or len(pts) < 2:
        return ([], None)
    if progress >= 1.0:
        return (list(pts), pts[-1])
    total = 0.0
    lengths: List[float] = []
    for i in range(len(pts) - 1):
        dx = pts[i + 1][0] - pts[i][0]
        dy = pts[i + 1][1] - pts[i][1]
        seg = math.hypot(dx, dy)
        lengths.append(seg)
        total += seg
    target = total * progress
    acc = 0.0
    out = [pts[0]]
    for i, seg in enumerate(lengths):
        if acc + seg >= target:
            rem = target - acc
            u = rem / max(1e-6, seg)
            tip = (lerp(pts[i][0], pts[i + 1][0], u), lerp(pts[i][1], pts[i + 1][1], u))
            out.append(tip)
            return (out, tip)
        out.append(pts[i + 1])
        acc += seg
    return (out, out[-1])


def draw_graticule(
    draw: ImageDraw.ImageDraw,
    c_lon: float,
    c_lat: float,
    lon_span: float,
    width: int,
    height: int,
) -> None:
    step = 20 if lon_span > 80 else 10 if lon_span > 35 else 5 if lon_span > 15 else 2
    min_lon, min_lat, max_lon, max_lat = camera_bbox(c_lon, c_lat, lon_span, width, height)
    start_lon = math.floor(min_lon / step) * step
    start_lat = math.floor(min_lat / step) * step
    lon = start_lon
    while lon <= max_lon + step:
        x0, _ = project(lon, c_lat, c_lon, c_lat, lon_span, width, height)
        if -5 <= x0 <= width + 5:
            draw.line([(x0, 0), (x0, height)], fill=(25, 52, 82), width=1)
        lon += step
    lat = start_lat
    while lat <= max_lat + step:
        _, y0 = project(c_lon, lat, c_lon, c_lat, lon_span, width, height)
        if -5 <= y0 <= height + 5:
            draw.line([(0, y0), (width, y0)], fill=(25, 52, 82), width=1)
        lat += step


def draw_curved_route(
    draw: ImageDraw.ImageDraw,
    p0: Tuple[float, float],
    p1: Tuple[float, float],
    progress: float,
    color: Tuple[int, int, int],
) -> None:
    if progress <= 0.01:
        return
    dist = math.hypot(p1[0] - p0[0], p1[1] - p0[1])
    mx = (p0[0] + p1[0]) * 0.5
    my = (p0[1] + p1[1]) * 0.5 - min(220.0, dist * 0.25)
    steps = 48
    pts: List[Tuple[float, float]] = []
    for i in range(steps + 1):
        t = (i / steps) * min(1.0, progress)
        inv = 1.0 - t
        x = inv * inv * p0[0] + 2 * inv * t * mx + t * t * p1[0]
        y = inv * inv * p0[1] + 2 * inv * t * my + t * t * p1[1]
        pts.append((x, y))
    for i in range(0, len(pts) - 1, 2):
        draw.line([pts[i], pts[i + 1]], fill=color + (210,), width=4)
    tip = pts[-1]
    draw.ellipse([tip[0] - 9, tip[1] - 9, tip[0] + 9, tip[1] + 9], fill=(255, 255, 255, 240))
    draw.ellipse([tip[0] - 16, tip[1] - 16, tip[0] + 16, tip[1] + 16], outline=color + (160,), width=3)


def draw_country_highlight(
    frame_rgba: Image.Image,
    shape: CountryShape,
    c_lon: float,
    c_lat: float,
    lon_span: float,
    accent: Tuple[int, int, int],
    trace_progress: float,
    fill_alpha: float,
    pulse_phase: float,
    is_primary: bool = True,
) -> None:
    width, height = frame_rgba.size
    proj_polys: List[Tuple[List[Tuple[float, float]], List[List[Tuple[float, float]]]]] = []
    for ext, holes in shape.polygons:
        p_ext = project_ring(ext, c_lon, c_lat, lon_span, width, height)
        p_holes = [project_ring(h, c_lon, c_lat, lon_span, width, height) for h in holes]
        proj_polys.append((p_ext, p_holes))

    # Translucent fill layer (supports holes cleanly).
    if fill_alpha > 0.01:
        mask = Image.new("L", (width, height), 0)
        mdraw = ImageDraw.Draw(mask)
        for p_ext, p_holes in proj_polys:
            mdraw.polygon(p_ext, fill=255)
            for h in p_holes:
                mdraw.polygon(h, fill=0)
        shimmer = 0.88 + 0.12 * math.sin(pulse_phase * 2.0)
        a_val = max(0, min(215, int(fill_alpha * shimmer * 165)))
        fill_layer = Image.new("RGBA", (width, height), accent + (0,))
        tint = Image.new("RGBA", (width, height), accent + (a_val,))
        fill_layer.paste(tint, (0, 0), mask)
        frame_rgba.alpha_composite(fill_layer)

    # Outer glow + crisp animated border trace.
    glow_layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(glow_layer)
    border_layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    bdraw = ImageDraw.Draw(border_layer)

    bright = lighten(accent, 0.55)
    glow_w = 10 if is_primary else 6
    line_w = 5 if is_primary else 3

    for p_ext, _ in proj_polys:
        closed = p_ext + [p_ext[0]] if p_ext[0] != p_ext[-1] else p_ext
        seg_pts, tip = partial_polyline(closed, trace_progress)
        if len(seg_pts) >= 2:
            gdraw.line(seg_pts, fill=accent + (185,), width=glow_w, joint="curve")
            bdraw.line(seg_pts, fill=bright + (255,), width=line_w, joint="curve")
        if is_primary and tip and 0.02 < trace_progress < 0.99:
            bdraw.ellipse([tip[0] - 8, tip[1] - 8, tip[0] + 8, tip[1] + 8], fill=(255, 255, 255, 255))

    blurred = glow_layer.filter(ImageFilter.GaussianBlur(radius=9 if is_primary else 5))
    frame_rgba.alpha_composite(blurred)
    frame_rgba.alpha_composite(border_layer)

    # Radar pulse pin at center.
    if is_primary and fill_alpha > 0.25:
        px, py = project(shape.center[0], shape.center[1], c_lon, c_lat, lon_span, width, height)
        if -50 <= px <= width + 50 and -50 <= py <= height + 50:
            pdraw = ImageDraw.Draw(frame_rgba)
            ring_t = (pulse_phase * 0.65) % 1.0
            radius = 12 + ring_t * 48
            r_alpha = int((1.0 - ring_t) * 210 * fill_alpha)
            pdraw.ellipse(
                [px - radius, py - radius, px + radius, py + radius],
                outline=accent + (r_alpha,),
                width=3,
            )
            pdraw.ellipse(
                [px - 8, py - 8, px + 8, py + 8],
                fill=(255, 255, 255, int(255 * fill_alpha)),
                outline=accent + (int(255 * fill_alpha),),
                width=3,
            )


def draw_hud(
    frame_rgba: Image.Image,
    title_text: str,
    subtitle_text: str,
    accent: Tuple[int, int, int],
    progress: float,
    text_alpha: float,
    watermark: str,
    index_label: str,
) -> None:
    width, height = frame_rgba.size
    overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    a = max(0, min(255, int(text_alpha * 255)))
    is_vertical = height > width
    title_size = 76 if is_vertical else 68
    sub_size = 34 if is_vertical else 30
    badge_size = 24 if is_vertical else 22

    title_font = load_font(title_size, bold=True)
    sub_font = load_font(sub_size, bold=False)
    badge_font = load_font(badge_size, bold=True)

    top_y = int(height * (0.09 if is_vertical else 0.06))
    # Small accent pill badge.
    pill_text = index_label.upper()
    pb = draw.textbbox((0, 0), pill_text, font=badge_font)
    pw, ph = pb[2] - pb[0] + 36, pb[3] - pb[1] + 18
    px0 = (width - pw) * 0.5
    draw.rounded_rectangle(
        [px0, top_y, px0 + pw, top_y + ph],
        radius=ph // 2,
        fill=accent + (max(0, min(230, int(a * 0.22))),),
        outline=accent + (a,),
        width=2,
    )
    draw.text((width * 0.5, top_y + ph * 0.5), pill_text, font=badge_font, fill=(255, 255, 255, a), anchor="mm")

    # Main title with drop shadow.
    ty = top_y + ph + int(title_size * 0.85)
    draw.text((width * 0.5 + 3, ty + 4), title_text, font=title_font, fill=(0, 0, 0, int(a * 0.65)), anchor="mm")
    draw.text((width * 0.5, ty), title_text, font=title_font, fill=(255, 255, 255, a), anchor="mm")

    # Subtitle.
    if subtitle_text:
        sy = ty + int(title_size * 0.80)
        draw.text((width * 0.5 + 2, sy + 2), subtitle_text, font=sub_font, fill=(0, 0, 0, int(a * 0.6)), anchor="mm")
        draw.text((width * 0.5, sy), subtitle_text, font=sub_font, fill=(210, 228, 244, a), anchor="mm")

    # Bottom progress bar.
    bar_w = int(width * 0.72)
    bar_h = 8
    bx0 = (width - bar_w) // 2
    by0 = height - int(height * (0.075 if is_vertical else 0.065))
    draw.rounded_rectangle([bx0, by0, bx0 + bar_w, by0 + bar_h], radius=4, fill=(255, 255, 255, 55))
    fill_w = max(8, int(bar_w * max(0.0, min(1.0, progress))))
    draw.rounded_rectangle([bx0, by0, bx0 + fill_w, by0 + bar_h], radius=4, fill=accent + (235,))

    if watermark:
        wm_font = load_font(24, bold=False)
        draw.text(
            (width * 0.5, by0 - 30),
            watermark,
            font=wm_font,
            fill=(200, 220, 235, 165),
            anchor="mm",
        )

    frame_rgba.alpha_composite(overlay)


def find_audio_file(assets_dir: Path) -> Optional[Path]:
    for name in ("bg.mp3", "bg.m4a", "bg.wav", "music.mp3", "audio.mp3"):
        p = assets_dir / name
        if p.is_file():
            return p
    return None


def compute_camera_state(
    t_sec: float,
    total_sec: float,
    targets: Sequence[CountryShape],
    cam_targets: Sequence[Tuple[float, float, float]],
    wide_cam: Tuple[float, float, float],
) -> Tuple[float, float, float, int, float, float, float, Optional[Tuple[int, int, float]]]:
    """Return (c_lon, c_lat, lon_span, active_idx, trace_p, fill_p, text_p, route_info)."""
    n = len(targets)
    if n == 1:
        # Single country: smooth zoom-in -> border trace -> cinematic hold.
        zoom_end = total_sec * 0.42
        trace_start = total_sec * 0.28
        trace_end = total_sec * 0.72
        if t_sec <= zoom_end:
            u = ease_in_out_cubic(t_sec / max(1e-6, zoom_end))
            c_lon = lerp(wide_cam[0], cam_targets[0][0], u)
            c_lat = lerp(wide_cam[1], cam_targets[0][1], u)
            span = math.exp(lerp(math.log(wide_cam[2]), math.log(cam_targets[0][2]), u))
        else:
            # Subtle slow push-in during hold.
            u = (t_sec - zoom_end) / max(1e-6, total_sec - zoom_end)
            c_lon, c_lat = cam_targets[0][0], cam_targets[0][1]
            span = cam_targets[0][2] * lerp(1.0, 0.88, ease_out_cubic(u))

        trace_p = max(0.0, min(1.0, (t_sec - trace_start) / max(1e-6, trace_end - trace_start)))
        fill_p = max(0.0, min(1.0, (t_sec - (trace_start + 0.25)) / max(1e-6, (trace_end - trace_start) * 0.9)))
        text_p = ease_out_cubic(min(1.0, t_sec / 0.8))
        return (c_lon, c_lat, span, 0, trace_p, fill_p, text_p, None)

    # Multi-country animated tour.
    seg_len = total_sec / n
    idx = min(n - 1, int(t_sec / max(1e-6, seg_len)))
    local = (t_sec - idx * seg_len) / max(1e-6, seg_len)
    if idx == 0:
        zoom_u = ease_in_out_cubic(min(1.0, local / 0.36))
        c_lon = lerp(wide_cam[0], cam_targets[0][0], zoom_u)
        c_lat = lerp(wide_cam[1], cam_targets[0][1], zoom_u)
        span = math.exp(lerp(math.log(wide_cam[2]), math.log(cam_targets[0][2]), zoom_u))
        route_info = None
        trace_p = max(0.0, min(1.0, (local - 0.22) / 0.42))
        fill_p = max(0.0, min(1.0, (local - 0.34) / 0.34))
        text_p = ease_out_cubic(min(1.0, local / 0.22))
    else:
        prev_c = cam_targets[idx - 1]
        cur_c = cam_targets[idx]
        if local < 0.42:
            u = ease_in_out_cubic(local / 0.42)
            # Mid-pan lift so user sees both countries connected smoothly.
            arc_zoom = math.sin(u * math.pi)
            base_span = math.exp(lerp(math.log(prev_c[2]), math.log(cur_c[2]), u))
            peak_span = max(base_span, wide_cam[2] * 0.72)
            span = math.exp(lerp(math.log(base_span), math.log(peak_span), arc_zoom * 0.75))
            c_lon = lerp(prev_c[0], cur_c[0], u)
            c_lat = lerp(prev_c[1], cur_c[1], u)
            route_info = (idx - 1, idx, u)
            trace_p = 0.0
            fill_p = 0.0
            text_p = max(0.0, 1.0 - (local / 0.14)) if local < 0.14 else ease_out_cubic(max(0.0, (local - 0.24) / 0.18))
        else:
            u = (local - 0.42) / 0.58
            c_lon, c_lat = cur_c[0], cur_c[1]
            span = cur_c[2] * lerp(1.0, 0.90, ease_out_cubic(u))
            route_info = (idx - 1, idx, 1.0)
            trace_p = max(0.0, min(1.0, (local - 0.38) / 0.32))
            fill_p = max(0.0, min(1.0, (local - 0.46) / 0.28))
            text_p = 1.0

    return (c_lon, c_lat, span, idx, trace_p, fill_p, text_p, route_info)


def render_video(
    countries_raw: str,
    title_override: str,
    subtitle_text: str,
    duration_sec: float,
    aspect_ratio: str,
    fps: int,
    highlight_hex: str,
    watermark: str,
    preview_only: bool = False,
) -> Path:
    root = Path(__file__).resolve().parent.parent
    assets_dir = Path(os.environ.get("ASSETS_DIR", root / "assets"))
    cache_dir = Path(os.environ.get("CACHE_DIR", root / ".cache"))
    output_dir = Path(os.environ.get("OUTPUT_DIR", root / "output"))
    output_dir.mkdir(parents=True, exist_ok=True)

    width, height = (1920, 1080) if aspect_ratio == "16:9" else (1080, 1920)
    accent = parse_hex_color(highlight_hex)

    names = [n.strip() for n in countries_raw.split(",") if n.strip()]
    if not names:
        names = ["Nepal"]

    geojson = load_geojson_data(assets_dir, cache_dir)
    all_shapes = parse_all_countries(geojson)
    targets = [find_country(n, all_shapes, assets_dir) for n in names]
    print("Targets:", [t.name for t in targets])

    # Compute combined bounding box for wide starting camera.
    all_min_lon = min(t.bbox[0] for t in targets)
    all_min_lat = min(t.bbox[1] for t in targets)
    all_max_lon = max(t.bbox[2] for t in targets)
    all_max_lat = max(t.bbox[3] for t in targets)
    wide_bbox = (
        max(-175.0, all_min_lon - 28.0),
        max(-60.0, all_min_lat - 18.0),
        min(175.0, all_max_lon + 28.0),
        min(75.0, all_max_lat + 18.0),
    )
    wide_cam = fit_camera_for_bbox(wide_bbox, width, height, padding=1.25, min_span_lon=58.0)
    cam_targets = [
        fit_camera_for_bbox(t.bbox, width, height, padding=1.95 if height > width else 1.75, min_span_lon=7.5)
        for t in targets
    ]

    ocean_bg = make_ocean_background(width, height)
    vignette = make_vignette_overlay(width, height)

    total_frames = max(1, int(round(duration_sec * fps)))
    slug = "_to_".join(slugify(t.name) for t in targets[:3])
    ratio_tag = aspect_ratio.replace(":", "x")
    out_mp4 = output_dir / f"{slug}_{ratio_tag}.mp4"
    preview_png = output_dir / "preview.png"

    target_name_set = {t.name.lower() for t in targets}

    def compose_frame(frame_idx: int) -> Image.Image:
        t_sec = frame_idx / max(1, fps)
        c_lon, c_lat, span, active_idx, trace_p, fill_p, text_p, route_info = compute_camera_state(
            t_sec, duration_sec, targets, cam_targets, wide_cam
        )
        view_box = camera_bbox(c_lon, c_lat, span, width, height)

        base = ocean_bg.copy()
        draw = ImageDraw.Draw(base)
        draw_graticule(draw, c_lon, c_lat, span, width, height)

        # Draw world / neighbor polygons that fall inside viewport.
        for shape in all_shapes:
            if not bbox_intersects(shape.bbox, view_box):
                continue
            is_target = shape.name.lower() in target_name_set
            fill_c = (28, 49, 71) if is_target else (22, 41, 61)
            line_c = (58, 92, 124)
            for ext, holes in shape.polygons:
                p_ext = project_ring(ext, c_lon, c_lat, span, width, height)
                draw.polygon(p_ext, fill=fill_c, outline=line_c)
                for h in holes:
                    p_h = project_ring(h, c_lon, c_lat, span, width, height)
                    draw.polygon(p_h, fill=(10, 24, 42))

        frame_rgba = base.convert("RGBA")

        # Keep previously visited countries softly highlighted.
        for prev_i in range(active_idx):
            draw_country_highlight(
                frame_rgba,
                targets[prev_i],
                c_lon,
                c_lat,
                span,
                accent,
                trace_progress=1.0,
                fill_alpha=0.45,
                pulse_phase=t_sec,
                is_primary=False,
            )

        # Connecting route arcs between visited countries.
        if route_info is not None:
            rdraw = ImageDraw.Draw(frame_rgba)
            for pair_i in range(route_info[0]):
                a = project(*targets[pair_i].center, c_lon, c_lat, span, width, height)
                b = project(*targets[pair_i + 1].center, c_lon, c_lat, span, width, height)
                draw_curved_route(rdraw, a, b, 1.0, accent)
            a = project(*targets[route_info[0]].center, c_lon, c_lat, span, width, height)
            b = project(*targets[route_info[1]].center, c_lon, c_lat, span, width, height)
            draw_curved_route(rdraw, a, b, route_info[2], accent)

        # Highlight active country with glow + border trace + radar pulse.
        draw_country_highlight(
            frame_rgba,
            targets[active_idx],
            c_lon,
            c_lat,
            span,
            accent,
            trace_progress=trace_p,
            fill_alpha=fill_p,
            pulse_phase=t_sec,
            is_primary=True,
        )

        frame_rgba.alpha_composite(vignette)

        cur_title = title_override.strip() if (title_override.strip() and len(targets) == 1) else targets[active_idx].name
        if title_override.strip() and len(targets) > 1 and active_idx == 0 and t_sec < 1.8:
            cur_title = title_override.strip()
        badge_txt = f"MAP SPOTLIGHT • {active_idx + 1}/{len(targets)}" if len(targets) > 1 else "MAP SPOTLIGHT"
        draw_hud(
            frame_rgba,
            cur_title,
            subtitle_text.strip(),
            accent,
            progress=(frame_idx + 1) / max(1, total_frames),
            text_alpha=text_p,
            watermark=watermark.strip(),
            index_label=badge_txt,
        )

        # Fade-in / fade-out transitions.
        fade_frames = max(1, min(int(fps * 0.45), total_frames // 6))
        fade = 1.0
        if frame_idx < fade_frames:
            fade = frame_idx / fade_frames
        elif frame_idx > total_frames - 1 - fade_frames:
            fade = (total_frames - 1 - frame_idx) / fade_frames
        rgb = frame_rgba.convert("RGB")
        if fade < 0.999:
            rgb = Image.eval(rgb, lambda px: int(px * max(0.0, fade)))
        return rgb

    if preview_only:
        sample_idx = int(total_frames * (0.76 if len(targets) == 1 else 0.86))
        compose_frame(sample_idx).save(preview_png)
        print(f"Saved preview image: {preview_png}")
        return preview_png

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg is not installed or not in PATH.")

    audio_file = find_audio_file(assets_dir)
    cmd = [
        ffmpeg,
        "-y",
        "-f",
        "rawvideo",
        "-vcodec",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-s",
        f"{width}x{height}",
        "-r",
        str(fps),
        "-i",
        "-",
    ]
    if audio_file:
        print(f"Mixing background audio: {audio_file}")
        fade_start = max(0.0, duration_sec - 1.5)
        cmd += [
            "-stream_loop",
            "-1",
            "-i",
            str(audio_file),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:a",
            "aac",
            "-b:a",
            "160k",
            "-af",
            f"afade=t=out:st={fade_start:.2f}:d=1.5",
            "-shortest",
        ]
    cmd += [
        "-c:v",
        "libx264",
        "-preset",
        "fast",
        "-crf",
        "20",
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        str(out_mp4),
    ]

    print(f"Rendering {total_frames} frames ({width}x{height} @ {fps}fps, {duration_sec:.1f}s) -> {out_mp4}")
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    assert proc.stdin is not None
    preview_idx = int(total_frames * (0.76 if len(targets) == 1 else 0.86))
    try:
        for i in range(total_frames):
            img = compose_frame(i)
            if i == preview_idx:
                img.save(preview_png)
            proc.stdin.write(img.tobytes())
            if (i + 1) % max(1, fps) == 0 or i == total_frames - 1:
                print(f"Progress: {i + 1}/{total_frames} frames ({(i + 1) * 100 // total_frames}%)")
    finally:
        proc.stdin.close()
        ret = proc.wait()
    if ret != 0:
        raise RuntimeError(f"FFmpeg exited with code {ret}")

    size_mb = out_mp4.stat().st_size / (1024 * 1024)
    print(f"Done! Created {out_mp4} ({size_mb:.2f} MB)")
    return out_mp4


def main() -> int:
    countries = os.environ.get("INPUT_COUNTRIES", "Nepal, Malaysia")
    title = os.environ.get("INPUT_TITLE", "")
    subtitle = os.environ.get("INPUT_SUBTITLE", "")
    duration_raw = os.environ.get("INPUT_DURATION", "12")
    aspect_ratio = os.environ.get("INPUT_ASPECT_RATIO", "9:16")
    fps_raw = os.environ.get("INPUT_FPS", "30")
    highlight_color = os.environ.get("INPUT_HIGHLIGHT_COLOR", "#00e5ff")
    watermark = os.environ.get("INPUT_WATERMARK", "")
    preview_only = os.environ.get("PREVIEW_ONLY", "0") == "1"

    try:
        duration_sec = max(4.0, min(180.0, float(duration_raw)))
    except ValueError:
        duration_sec = 12.0
    try:
        fps = max(12, min(60, int(fps_raw)))
    except ValueError:
        fps = 30

    render_video(
        countries_raw=countries,
        title_override=title,
        subtitle_text=subtitle,
        duration_sec=duration_sec,
        aspect_ratio=aspect_ratio,
        fps=fps,
        highlight_hex=highlight_color,
        watermark=watermark,
        preview_only=preview_only,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
