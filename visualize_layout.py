#!/usr/bin/env python3
"""
Quick 2D visualization of lab layout.

Example:
python visualize_layout.py \
  --large large_equiment.json \
  --small small_equipment.json \
  --placements placements_generated.json \
  --output layout.png
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle, Ellipse


def _ensure_triplet(values: Optional[Iterable[float]], default: float = 0.0) -> Tuple[float, float, float]:
    if values is None:
        return (default, default, default)
    parts = list(values)
    if len(parts) < 3:
        parts = parts + [default] * (3 - len(parts))
    return (float(parts[0]), float(parts[1]), float(parts[2]))


def _sanitize_identifier(raw_value: Optional[str], fallback: str) -> str:
    token = (raw_value or "").strip()
    if not token:
        token = fallback
    token = token.strip("/")
    token = token.replace("/", "_")
    return token or fallback


def _load_json(path: Path):
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def load_surfaces(path: Path) -> List[Dict[str, float]]:
    payload = _load_json(path)
    entries: Dict[str, Dict[str, object]]
    surfaces: List[Dict[str, float]] = []

    if isinstance(payload, dict) and "large_equipments" in payload:
        entries = {str(idx): entry for idx, entry in enumerate(payload["large_equipments"])}
    elif isinstance(payload, list):
        entries = {str(idx): entry for idx, entry in enumerate(payload)}
    elif isinstance(payload, dict):
        entries = payload
    else:
        raise ValueError(f"Unsupported structure in {path}")

    for key, entry in entries.items():
        bbox = entry.get("bounding_box")  # type: ignore[assignment]
        if not isinstance(bbox, dict):
            continue
        min_vec = _ensure_triplet(bbox.get("min"))
        max_vec = _ensure_triplet(bbox.get("max"))
        raw_id = entry.get("prim_name") or entry.get("prim_path") or key
        surf_id = _sanitize_identifier(str(raw_id), key)
        surfaces.append(
            {
                "id": surf_id,
                "x_min": min_vec[0],
                "x_max": max_vec[0],
                "y_min": min_vec[1],
                "y_max": max_vec[1],
            }
        )
    if not surfaces:
        raise ValueError(f"No surfaces parsed from {path}")
    return surfaces


def load_small_items(path: Path) -> Dict[str, Tuple[float, float]]:
    payload = _load_json(path)
    if isinstance(payload, dict) and "small_items" in payload:
        entries = payload["small_items"]
    elif isinstance(payload, list):
        entries = payload
    elif isinstance(payload, dict):
        entries = list(payload.values())
    else:
        raise ValueError(f"Unsupported structure in {path}")

    items: Dict[str, Tuple[float, float]] = {}
    for entry in entries:
        bbox = entry.get("bounding_box")  # type: ignore[assignment]
        if not isinstance(bbox, dict):
            continue
        size = _ensure_triplet(bbox.get("size"))
        if not any(size):
            min_vec = _ensure_triplet(bbox.get("min"))
            max_vec = _ensure_triplet(bbox.get("max"))
            size = (max_vec[0] - min_vec[0], max_vec[1] - min_vec[1], max_vec[2] - min_vec[2])
        raw_id = entry.get("prim_name") or entry.get("prim_path")
        fallback = entry.get("id") or "item"
        item_id = _sanitize_identifier(str(raw_id or fallback), str(fallback))
        items[item_id] = (abs(size[0]), abs(size[1]))
    if not items:
        raise ValueError(f"No small items parsed from {path}")
    return items


# def load_placements(path: Path) -> List[Dict[str, object]]:
#     payload = _load_json(path)
#     return list(payload.get("placements", []))
def load_placements(path: Path) -> Tuple[List[Dict[str, object]], List[Dict[str, object]]]:
    payload = _load_json(path)
    placements = list(payload.get("placements", []))
    rings = list(payload.get("workspace_rings", []))
    return placements, rings


def plot_layout(
    surfaces: List[Dict[str, float]],
    placements: List[Dict[str, object]],
    item_sizes: Dict[str, Tuple[float, float]],
    workspace_rings: List[Dict[str, object]],
    output: Optional[Path],
) -> None:
    fig, ax = plt.subplots(figsize=(8, 6))

    # Draw surfaces
    for surface in surfaces:
        x_min = surface["x_min"]
        y_min = surface["y_min"]
        width = surface["x_max"] - surface["x_min"]
        height = surface["y_max"] - surface["y_min"]
        rect = Rectangle(
            (x_min, y_min),
            width,
            height,
            linewidth=1.5,
            edgecolor="tab:blue",
            facecolor="tab:blue",
            alpha=0.1,
            label=f"Surface {surface['id']}",
        )
        ax.add_patch(rect)
        ax.text(
            x_min + width / 2.0,
            y_min + height / 2.0,
            surface["id"],
            ha="center",
            va="center",
            fontsize=9,
            color="tab:blue",
        )

    # Draw manipulator workspace rings
    for ring in workspace_rings:
        center = ring.get("center", {})
        cx = float(center.get("x", 0.0))
        cy = float(center.get("y", 0.0))
        outer = ring.get("outer_axes", {})
        inner = ring.get("inner_axes", {})
        outer_a = float(outer.get("a", 0.0))
        outer_b = float(outer.get("b", 0.0))
        inner_a = float(inner.get("a", 0.0))
        inner_b = float(inner.get("b", 0.0))
        outer_patch = Ellipse(
            (cx, cy),
            width=outer_a * 2.0,
            height=outer_b * 2.0,
            facecolor="none",
            edgecolor="tab:green",
            linestyle="--",
            linewidth=1.5,
        )
        inner_patch = Ellipse(
            (cx, cy),
            width=inner_a * 2.0,
            height=inner_b * 2.0,
            facecolor="white",
            edgecolor="tab:green",
            linestyle=":",
            linewidth=1.0,
        )
        ax.add_patch(outer_patch)
        ax.add_patch(inner_patch)
        ax.text(
            cx,
            cy + outer_b + 5,
            f"Arm ring ({ring.get('surface_id','')})",
            ha="center",
            va="bottom",
            fontsize=8,
            color="tab:green",
        )

    # Draw placements
    for placement in placements:
        item_id = placement["item_id"]
        pos = placement["position"]
        cx = float(pos["x"])
        cy = float(pos["y"])
        length, width = item_sizes.get(item_id, (5.0, 5.0))
        rect = Rectangle(
            (cx - length / 2.0, cy - width / 2.0),
            length,
            width,
            linewidth=1.5,
            edgecolor="tab:red",
            facecolor="tab:red",
            alpha=0.4,
        )
        ax.add_patch(rect)
        ax.scatter([cx], [cy], color="tab:red", s=20)
        ax.text(cx, cy, item_id, ha="center", va="bottom", fontsize=8, color="tab:red")

    ax.set_aspect("equal", adjustable="box")
    ax.set_xlabel("X (cm)")
    ax.set_ylabel("Y (cm)")
    ax.set_title("2D Lab Layout (Top View)")
    ax.grid(True, linestyle="--", linewidth=0.5, alpha=0.5)

    if output:
        fig.savefig(output, dpi=200, bbox_inches="tight")
        print(f"Saved visualization to {output}")
    else:
        plt.show()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Visualize lab layout in 2D.")
    parser.add_argument("--large", required=True, help="Path to large_equiment.json")
    parser.add_argument("--small", required=True, help="Path to small_equipment.json")
    parser.add_argument("--placements", required=True, help="Path to placements JSON")
    parser.add_argument("--output", help="Optional path to save the plot (png/pdf).")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    surfaces = load_surfaces(Path(args.large))
    item_sizes = load_small_items(Path(args.small))
    placements, rings = load_placements(Path(args.placements))
    output_path = Path(args.output) if args.output else None
    plot_layout(surfaces, placements, item_sizes, rings, output_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

# python visualize_layout.py \
#  --large large_equiment.json \
#   --small small_equipment.json \
#   --placements placements_generated.json \
#   --output layout.png