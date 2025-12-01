#!/usr/bin/env python3
"""
Utility for validating and auto-planning laboratory equipment placements.

Key features
------------
1. Loads large equipment surfaces and small item metadata from JSON files.
2. Validates user-provided placements against:
   - Boundary containment (no overhang)
   - Collision / clearance (respecting optional padding margins)
   - Surface availability (tags + target surface type)
   - Vertical support (no floating / sinking)
   - Soft ergonomic rules (front-edge access, group proximity)
3. Generates feasible placements automatically when no manual layout exists.
4. Optionally queries a large language model (LLM) for textual layout hints
   using the user-provided base_url + API key (read from env var).

CLI examples
------------
# Validate an existing placement file
python arrange_equipment.py validate \
  --large large_equiment.json \
  --small small_equipment.json \
  --placements my_layout.json

# Generate a new placement proposal
python arrange_equipment.py plan \
  --large large_equiment.json \
  --small small_equipment.json \
  --output placements_generated.json

# Ask the LLM for suggestions (optional)
python arrange_equipment.py plan \
  --large large_equiment.json \
  --small small_equipment.json \
  --llm-hint "考虑更高频使用的器材靠近桌沿"
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import statistics
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

try:
    import requests  # type: ignore
except Exception:  # pragma: no cover - requests is optional
    requests = None


# -----------------------------
# Tunable global configuration
# -----------------------------
EPSILON = 1e-4
GRID_STEP_MIN = 5.0  # cm
GROUP_DISTANCE_DEFAULT = 30.0  # cm
NEAR_EDGE_THRESHOLD = 10.0  # cm from front edge
RANDOM_JITTER = 1e-3  # keeps sort stable even when scores tie
LLM_DEFAULT_MODEL = "GPT-5.1"
LLM_DEFAULT_BASE_URL = "http://35.220.164.252:3888/v1"
LLM_ENV_KEY = "sk-nkzqPzJXQeo3tNUU8mMPSWCAqbO9g7rkpCPrCXFu4lVHmrnB"
ANCHOR_MIN_DISTANCE = 30  # cm
ANCHOR_MAX_DISTANCE = 60.0  # cm
ARM_OUTER_RATIO_X = 0.5  # relative to surface length
ARM_OUTER_RATIO_Y = 0.4  # relative to surface width
ARM_INNER_SCALE = 0.55  # percentage of outer axes
ARM_MIN_OUTER_AXIS = 20.0  # cm, clamp to avoid degenerate ellipse


# -----------------------------
# Helper data classes
# -----------------------------
@dataclass(frozen=True)
class Vec3:
    x: float
    y: float
    z: float


@dataclass
class Surface:
    surface_id: str
    equipment_id: str
    equipment_type: str
    description: str
    center: Vec3  # absolute center on the surface plane
    length: float
    width: float
    height: float  # absolute Z height of the plane
    allowed_tags: List[str] = field(default_factory=list)
    friction: Optional[float] = None

    def bounds(self) -> Tuple[float, float, float, float]:
        """Returns (x_min, x_max, y_min, y_max) for the usable surface."""
        half_len = self.length / 2.0
        half_wid = self.width / 2.0
        return (
            self.center.x - half_len,
            self.center.x + half_len,
            self.center.y - half_wid,
            self.center.y + half_wid,
        )


@dataclass
class SmallItem:
    item_id: str
    name: str
    length: float
    width: float
    height: float
    tags: List[str]
    constraints: Dict[str, object] = field(default_factory=dict)

    def padding(self) -> float:
        return float(self.constraints.get("padding_margin", 0.0))

    def group_id(self) -> Optional[str]:
        return self.constraints.get("group_id")

    def target_surface_type(self) -> Optional[str]:
        return self.constraints.get("target_surface_type")

    def preference(self) -> Optional[str]:
        return self.constraints.get("preference")


@dataclass
class Placement:
    item_id: str
    surface_id: str
    center: Vec3


# -----------------------------
# JSON parsing utilities
# -----------------------------
def _vec3_from_dict(data: Dict[str, float], default_z: float = 0.0) -> Vec3:
    return Vec3(
        float(data.get("x", 0.0)),
        float(data.get("y", 0.0)),
        float(data.get("z", default_z)),
    )


def _ensure_triplet(values: Optional[Iterable[float]], default: float = 0.0) -> Tuple[float, float, float]:
    if values is None:
        return (default, default, default)
    arr = list(values)
    if len(arr) < 3:
        arr = arr + [default] * (3 - len(arr))
    return (float(arr[0]), float(arr[1]), float(arr[2]))


def _sanitize_identifier(raw_value: Optional[str], fallback: str) -> str:
    token = (raw_value or "").strip()
    if not token:
        token = fallback
    token = token.strip("/")
    token = token.replace("/", "_")
    return token or fallback


def _bbox_size(box: Dict[str, Iterable[float]]) -> Tuple[float, float, float]:
    size = box.get("size")
    if size:
        return _ensure_triplet(size)
    if "min" in box and "max" in box:
        min_vec = _ensure_triplet(box["min"])
        max_vec = _ensure_triplet(box["max"])
        return (max_vec[0] - min_vec[0], max_vec[1] - min_vec[1], max_vec[2] - min_vec[2])
    return (0.0, 0.0, 0.0)


def _bbox_center(box: Dict[str, Iterable[float]]) -> Tuple[float, float, float]:
    center = box.get("center")
    if center:
        return _ensure_triplet(center)
    if "min" in box and "max" in box:
        min_vec = _ensure_triplet(box["min"])
        max_vec = _ensure_triplet(box["max"])
        return ((max_vec[0] + min_vec[0]) / 2.0, (max_vec[1] + min_vec[1]) / 2.0, (max_vec[2] + min_vec[2]) / 2.0)
    return (0.0, 0.0, 0.0)


def _bbox_top_height(box: Dict[str, Iterable[float]]) -> float:
    if "max" in box:
        return float(_ensure_triplet(box["max"])[2])
    center = _bbox_center(box)
    size = _bbox_size(box)
    return center[2] + size[2] / 2.0


def _load_legacy_surfaces(equipments: Iterable[Dict[str, object]]) -> Dict[str, Surface]:
    surfaces: Dict[str, Surface] = {}
    for equipment in equipments:
        eq_id = str(equipment["id"])
        eq_type = str(equipment.get("type", "unknown"))
        eq_center = _vec3_from_dict(equipment.get("position", {}))  # type: ignore[arg-type]

        for surface in equipment.get("usable_surfaces", []):  # type: ignore[assignment]
            rel_center = _vec3_from_dict(surface.get("relative_center", {}))  # type: ignore[arg-type]
            abs_center = Vec3(
                eq_center.x + rel_center.x,
                eq_center.y + rel_center.y,
                eq_center.z + rel_center.z,
            )
            if "absolute_z_height" in surface:
                plane_height = float(surface["absolute_z_height"])
                abs_center = Vec3(abs_center.x, abs_center.y, plane_height)
            else:
                plane_height = abs_center.z

            s_id = f"{eq_id}::{surface['surface_id']}"
            surfaces[s_id] = Surface(
                surface_id=s_id,
                equipment_id=eq_id,
                equipment_type=eq_type,
                description=str(surface.get("description", "")),
                center=abs_center,
                length=float(surface["dimensions"]["length"]),
                width=float(surface["dimensions"]["width"]),
                height=plane_height,
                allowed_tags=list(surface.get("allowed_tags", [])),
                friction=surface.get("friction_coefficient"),
            )
    return surfaces


def _surfaces_from_prims(payload: Dict[str, Dict[str, object]]) -> Dict[str, Surface]:
    surfaces: Dict[str, Surface] = {}
    for key, entry in payload.items():
        bbox = entry.get("bounding_box")  # type: ignore[assignment]
        if not isinstance(bbox, dict):
            continue
        size = _bbox_size(bbox)
        if not any(size):
            continue
        center = _bbox_center(bbox)
        plane_height = _bbox_top_height(bbox)
        raw_id = entry.get("prim_name") or entry.get("prim_path") or key
        eq_id = _sanitize_identifier(str(raw_id), key)
        surface_id = f"{eq_id}::top"
        surfaces[surface_id] = Surface(
            surface_id=surface_id,
            equipment_id=eq_id,
            equipment_type=str(entry.get("prim_type", "unknown")),
            description=f"{raw_id} top surface",
            center=Vec3(center[0], center[1], plane_height),
            length=size[0],
            width=size[1],
            height=plane_height,
            allowed_tags=list(entry.get("allowed_tags", [])),
            friction=entry.get("friction_coefficient"),
        )
    return surfaces


def load_surfaces(path: Path) -> Dict[str, Surface]:
    with path.open("r", encoding="utf-8") as fh:
        payload = json.load(fh)

    surfaces: Dict[str, Surface] = {}
    if isinstance(payload, dict) and "large_equipments" in payload:
        surfaces = _load_legacy_surfaces(payload.get("large_equipments", []))
    elif isinstance(payload, list):
        surfaces = _load_legacy_surfaces(payload)
    elif isinstance(payload, dict):
        surfaces = _surfaces_from_prims(payload)

    if not surfaces:
        raise ValueError(f"No usable surfaces found in {path}")
    return surfaces


def _legacy_small_items(entries: Iterable[Dict[str, object]]) -> Dict[str, SmallItem]:
    items: Dict[str, SmallItem] = {}
    for entry in entries:
        dims = entry["dimensions"]  # type: ignore[index]
        item = SmallItem(
            item_id=str(entry["id"]),
            name=str(entry.get("name", entry["id"])),
            length=float(dims["length"]),
            width=float(dims["width"]),
            height=float(dims["height"]),
            tags=list(entry.get("tags", [])),
            constraints=entry.get("constraints", {}),
        )
        items[item.item_id] = item
    return items


def _small_items_from_prims(payload: Dict[str, Dict[str, object]]) -> Dict[str, SmallItem]:
    items: Dict[str, SmallItem] = {}
    for key, entry in payload.items():
        bbox = entry.get("bounding_box")  # type: ignore[assignment]
        if not isinstance(bbox, dict):
            continue
        size = _bbox_size(bbox)
        if not any(size):
            continue
        raw_id = entry.get("prim_name") or entry.get("prim_path") or key
        item_id = _sanitize_identifier(str(raw_id), key)
        items[item_id] = SmallItem(
            item_id=item_id,
            name=str(raw_id),
            length=size[0],
            width=size[1],
            height=size[2],
            tags=list(entry.get("tags", [])),
            constraints=entry.get("constraints", {}),
        )
    return items


def load_small_items(path: Path) -> Dict[str, SmallItem]:
    with path.open("r", encoding="utf-8") as fh:
        payload = json.load(fh)

    items: Dict[str, SmallItem] = {}
    if isinstance(payload, dict) and "small_items" in payload:
        items = _legacy_small_items(payload.get("small_items", []))
    elif isinstance(payload, list):
        items = _legacy_small_items(payload)
    elif isinstance(payload, dict):
        items = _small_items_from_prims(payload)

    if not items:
        raise ValueError(f"No small items found in {path}")
    return items


def load_placements(path: Path) -> List[Placement]:
    with path.open("r", encoding="utf-8") as fh:
        payload = json.load(fh)
    placements: List[Placement] = []
    for record in payload.get("placements", []):
        center = _vec3_from_dict(record.get("position", {}))
        placements.append(
            Placement(
                item_id=record["item_id"],
                surface_id=record["surface_id"],
                center=center,
            )
        )
    if not placements:
        raise ValueError(f"No placements found in {path}")
    return placements


# -----------------------------
# Validation logic
# -----------------------------
def _rect_overlap(rect_a: Tuple[float, float, float, float], rect_b: Tuple[float, float, float, float]) -> bool:
    ax, ay, a_half_len, a_half_wid = rect_a
    bx, by, b_half_len, b_half_wid = rect_b
    if abs(ax - bx) < (a_half_len + b_half_len - EPSILON) and abs(ay - by) < (a_half_wid + b_half_wid - EPSILON):
        return True
    return False


def _front_distance(surface: Surface, center_y: float, half_width: float) -> float:
    _, _, _, y_max = surface.bounds()
    item_front_edge = center_y + half_width
    return max(0.0, y_max - item_front_edge)


def _arm_workspace(surface: Surface) -> Tuple[float, float, float, float, float, float]:
    x_min, x_max, y_min, y_max = surface.bounds()
    if x_min <= 0.0 <= x_max:
        center_x = 0.0
    elif 0.0 < x_min:
        center_x = x_min
    else:
        center_x = x_max
    center_y = y_min
    outer_a = max(surface.length * ARM_OUTER_RATIO_X, ARM_MIN_OUTER_AXIS)
    outer_b = max(surface.width * ARM_OUTER_RATIO_Y, ARM_MIN_OUTER_AXIS)
    inner_a = max(outer_a * ARM_INNER_SCALE, ARM_MIN_OUTER_AXIS * 0.5)
    inner_b = max(outer_b * ARM_INNER_SCALE, ARM_MIN_OUTER_AXIS * 0.5)
    return center_x, center_y, inner_a, inner_b, outer_a, outer_b


def _within_arm_workspace(surface: Surface, x: float, y: float) -> bool:
    center_x, center_y, inner_a, inner_b, outer_a, outer_b = _arm_workspace(surface)
    dx = x - center_x
    dy = y - center_y
    outer_val = (dx / outer_a) ** 2 + (dy / outer_b) ** 2
    inner_val = (dx / inner_a) ** 2 + (dy / inner_b) ** 2
    return inner_val >= 1.0 - EPSILON and outer_val <= 1.0 + EPSILON


def validate_placements(
    items: Dict[str, SmallItem],
    surfaces: Dict[str, Surface],
    placements: List[Placement],
    group_distance: float = GROUP_DISTANCE_DEFAULT,
) -> List[str]:
    violations: List[str] = []
    seen_items: Dict[str, Placement] = {}
    rects_by_surface: Dict[str, List[Tuple[float, float, float, float]]] = {}

    for placement in placements:
        item = items.get(placement.item_id)
        if item is None:
            violations.append(f"Unknown item_id '{placement.item_id}' in placements.")
            continue
        if placement.item_id in seen_items:
            violations.append(f"Item '{placement.item_id}' placed more than once.")
            continue
        seen_items[placement.item_id] = placement

        surface = surfaces.get(placement.surface_id)
        if surface is None:
            violations.append(f"Unknown surface_id '{placement.surface_id}'.")
            continue

        # Surface compatibility
        if item.target_surface_type() and item.target_surface_type() != surface.equipment_type:
            violations.append(
                f"Item '{item.item_id}' requires surface type '{item.target_surface_type()}' "
                f"but is on '{surface.equipment_type}'."
            )

        if surface.allowed_tags and not set(item.tags).intersection(surface.allowed_tags):
            violations.append(
                f"Item '{item.item_id}' tags {item.tags} do not match surface '{surface.surface_id}' allowances {surface.allowed_tags}."
            )

        # Horizontal bounds
        padding = item.padding()
        half_len = item.length / 2.0 + padding
        half_wid = item.width / 2.0 + padding
        x_min, x_max, y_min, y_max = surface.bounds()
        cx, cy = placement.center.x, placement.center.y
        if cx - half_len < x_min - EPSILON or cx + half_len > x_max + EPSILON:
            violations.append(f"Item '{item.item_id}' exceeds surface bounds along X on '{surface.surface_id}'.")
        if cy - half_wid < y_min - EPSILON or cy + half_wid > y_max + EPSILON:
            violations.append(f"Item '{item.item_id}' exceeds surface bounds along Y on '{surface.surface_id}'.")

        # Vertical alignment (no floating / sinking)
        expected_z = surface.height + item.height / 2.0
        if abs(placement.center.z - expected_z) > EPSILON:
            violations.append(
                f"Item '{item.item_id}' center.z={placement.center.z:.2f} should equal {expected_z:.2f} on '{surface.surface_id}'."
            )

        # Collision / clearance
        rect = (cx, cy, half_len, half_wid)
        rects = rects_by_surface.setdefault(surface.surface_id, [])
        for other in rects:
            if _rect_overlap(rect, other):
                violations.append(
                    f"Item '{item.item_id}' collides with another object on surface '{surface.surface_id}'."
                )
                break
        rects.append(rect)

        if not _within_arm_workspace(surface, cx, cy):
            violations.append(
                f"Item '{item.item_id}' at ({cx:.1f}, {cy:.1f}) is outside the manipulator workspace on '{surface.surface_id}'."
            )

        # Ergonomic preference checks
        pref = item.preference()
        if pref == "near_edge_front":
            distance = _front_distance(surface, cy, half_wid)
            if distance > NEAR_EDGE_THRESHOLD + EPSILON:
                violations.append(
                    f"Item '{item.item_id}' is {distance:.1f}cm away from the front edge (>{NEAR_EDGE_THRESHOLD}cm)."
                )

    # Group closeness check
    groups: Dict[str, List[Placement]] = {}
    for placement in placements:
        item = items.get(placement.item_id)
        if not item:
            continue
        gid = item.group_id()
        if gid:
            groups.setdefault(gid, []).append(placement)

    for gid, group_members in groups.items():
        if len(group_members) < 2:
            continue
        max_distance = 0.0
        for i in range(len(group_members)):
            for j in range(i + 1, len(group_members)):
                a = group_members[i].center
                b = group_members[j].center
                dist = math.dist((a.x, a.y), (b.x, b.y))
                max_distance = max(max_distance, dist)
        if max_distance > group_distance:
            violations.append(
                f"Group '{gid}' members are {max_distance:.1f}cm apart (> {group_distance}cm)."
            )

    # Ensure every item is placed once
    missing_items = set(items.keys()) - set(seen_items.keys())
    if missing_items:
        violations.append(f"Items missing placement: {sorted(missing_items)}")

    return violations


# -----------------------------
# Auto placement logic
# -----------------------------
def _frange(start: float, stop: float, step: float) -> Iterable[float]:
    if step <= 0:
        raise ValueError("step must be positive")
    count = 0
    current = start
    while current <= stop + EPSILON:
        yield current
        current += step
        count += 1
        if count > 1_000_000:  # safety guard
            break


def _score_candidate(
    coord: Tuple[float, float],
    surface: Surface,
    item: SmallItem,
    anchor: Optional[Tuple[float, float]],
) -> Tuple[float, float, float, float, float, float]:
    cx, cy = coord
    center = (surface.center.x, surface.center.y)
    center_distance = math.dist(center, coord)

    pref = item.preference()
    if pref == "near_edge_front":
        half_wid = item.width / 2.0 + item.padding()
        pref_score = _front_distance(surface, cy, half_wid)
    else:
        pref_score = center_distance

    # anchor_penalty = 0.0
    # if anchor:
    #     dist = math.dist(anchor, coord)
    #     if dist < ANCHOR_MIN_DISTANCE:
    #         anchor_penalty += ANCHOR_MIN_DISTANCE - dist
    #     if dist > ANCHOR_MAX_DISTANCE:
    #         anchor_penalty += dist - ANCHOR_MAX_DISTANCE
    def smooth_penalty(delta: float, k: float = 1.5, thresh: float = 1.0) -> float:
        if delta <= thresh:
            return k * (delta ** 2) / max(thresh, EPSILON)
        return k * (delta - thresh / 2.0)

    anchor_penalty = 0.0
    spacing_penalty = 0.0
    target_x = surface.center.x
    if anchor:
        target_x = anchor[0]
        dist = math.dist(anchor, coord)
        ideal_dist = (ANCHOR_MIN_DISTANCE + ANCHOR_MAX_DISTANCE) / 2.0
        spacing_penalty = smooth_penalty(abs(dist - ideal_dist), k=2.0, thresh=5.0)
        if dist < ANCHOR_MIN_DISTANCE:
            delta = ANCHOR_MIN_DISTANCE - dist
            anchor_penalty += smooth_penalty(delta, k=5.0, thresh=1.0)
        elif dist > ANCHOR_MAX_DISTANCE:
            delta = dist - ANCHOR_MAX_DISTANCE
            anchor_penalty += smooth_penalty(delta, k=1.0, thresh=0.5)

    x_offset = cx - surface.center.x
    negative_bias = abs(x_offset)
    if x_offset > 0:
        negative_bias += x_offset

    x_alignment_penalty = abs(cx - target_x)

    jitter = random.random() * RANDOM_JITTER
    return (
        pref_score,
        anchor_penalty + spacing_penalty,
        x_alignment_penalty,
        negative_bias * 2.0,
        center_distance,
        jitter,
    )


def _generate_candidates(

    surface: Surface,
    item: SmallItem,
    anchor: Optional[Tuple[float, float]],
) -> List[Tuple[float, float]]:
    padding = item.padding()
    half_len = item.length / 2.0 + padding
    half_wid = item.width / 2.0 + padding
    x_min, x_max, y_min, y_max = surface.bounds()

    usable_x_min = x_min + half_len
    usable_x_max = x_max - half_len
    usable_y_min = y_min + half_wid
    usable_y_max = y_max - half_wid

    if usable_x_min > usable_x_max or usable_y_min > usable_y_max:
        return []

    step = max(GRID_STEP_MIN, min(item.length, item.width))
    candidates: List[Tuple[float, float]] = []
    for x in _frange(usable_x_min, usable_x_max, step):
        for y in _frange(usable_y_min, usable_y_max, step):
            candidates.append((x, y))

    if not candidates:
        # fallback to center if grid failed due to rounding
        candidates.append((surface.center.x, surface.center.y))

    candidates.sort(key=lambda coord: _score_candidate(coord, surface, item, anchor))
    return candidates


def auto_plan(
    items: Dict[str, SmallItem],
    surfaces: Dict[str, Surface],
    group_distance: float = GROUP_DISTANCE_DEFAULT,
) -> List[Placement]:
    placements: List[Placement] = []
    rects_by_surface: Dict[str, List[Tuple[float, float, float, float]]] = {sid: [] for sid in surfaces}
    anchor_by_group: Dict[str, Tuple[float, float]] = {}
    surface_anchor: Dict[str, Tuple[float, float]] = {}
    surface_points: Dict[str, List[Tuple[float, float]]] = {sid: [] for sid in surfaces}

    def compatible_surfaces(item: SmallItem) -> List[Surface]:
        candidates = []
        for surface in surfaces.values():
            if item.target_surface_type() and item.target_surface_type() != surface.equipment_type:
                continue
            if surface.allowed_tags and not set(item.tags).intersection(surface.allowed_tags):
                continue
            candidates.append(surface)
        return sorted(candidates, key=lambda s: (-s.length * s.width))

    def place_on_surface(
        item: SmallItem,
        surface: Surface,
        anchor: Optional[Tuple[float, float]],
        surface_ref: Optional[Tuple[float, float]],
    ) -> Optional[Placement]:
        ref_anchor = anchor or surface_ref
        candidates = _generate_candidates(surface, item, ref_anchor)
        padding = item.padding()
        half_len = item.length / 2.0 + padding
        half_wid = item.width / 2.0 + padding
        rects = rects_by_surface[surface.surface_id]
        for cx, cy in candidates:
            if not _within_arm_workspace(surface, cx, cy):
                continue
            rect = (cx, cy, half_len, half_wid)
            if any(_rect_overlap(rect, other) for other in rects):
                continue
            placement = Placement(
                item_id=item.item_id,
                surface_id=surface.surface_id,
                center=Vec3(
                    x=cx,
                    y=cy,
                    z=surface.height + item.height / 2.0,
                ),
            )
            rects.append(rect)
            return placement
        return None

    ordered_items = sorted(
        items.values(),
        key=lambda i: (
            0 if i.target_surface_type() else 1,
            -max(i.length, i.width),
            i.item_id,
        ),
    )

    for item in ordered_items:
        candidates = compatible_surfaces(item)
        if not candidates:
            raise ValueError(f"No compatible surfaces for item '{item.item_id}'.")

        group_anchor = None
        gid = item.group_id()
        if gid and gid in anchor_by_group:
            group_anchor = anchor_by_group[gid]

        placed = None
        for surface in candidates:
            placed = place_on_surface(item, surface, group_anchor, surface_anchor.get(surface.surface_id))
            if placed:
                placements.append(placed)
                surface_points[placed.surface_id].append((placed.center.x, placed.center.y))
                sx = statistics.mean(pt[0] for pt in surface_points[placed.surface_id])
                sy = statistics.mean(pt[1] for pt in surface_points[placed.surface_id])
                surface_anchor[placed.surface_id] = (sx, sy)
                if gid:
                    group_points = [p.center for p in placements if items[p.item_id].group_id() == gid]
                    mean_x = statistics.mean(point.x for point in group_points)
                    mean_y = statistics.mean(point.y for point in group_points)
                    anchor_by_group[gid] = (mean_x, mean_y)
                break
        if not placed:
            raise ValueError(f"Unable to place item '{item.item_id}' without violating constraints.")

    violations = validate_placements(items, surfaces, placements, group_distance=group_distance)
    if violations:
        raise ValueError("Auto-plan produced constraint violations:\n- " + "\n- ".join(violations))
    return placements


# -----------------------------
# LLM helper (optional)
# -----------------------------
def query_llm(prompt: str, context: Dict[str, object], model: str = LLM_DEFAULT_MODEL, base_url: str = LLM_DEFAULT_BASE_URL) -> str:
    api_key = os.environ.get(LLM_ENV_KEY)
    if not api_key:
        raise RuntimeError(
            f"Environment variable {LLM_ENV_KEY} is not set. "
            "Store your API key securely instead of hard-coding it."
        )
    if requests is None:
        raise RuntimeError("The 'requests' package is required for --llm-hint but is not installed.")

    payload = {
        "model": model,
        "messages": [
            {
                "role": "system",
                "content": "You are an assistant that suggests lab equipment placement strategies respecting constraints.",
            },
            {
                "role": "user",
                "content": f"{prompt}\n\nContext:\n{json.dumps(context, ensure_ascii=False, indent=2)}",
            },
        ],
        "temperature": 0.2,
        "max_tokens": 800,
    }
    url = base_url.rstrip("/") + "/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    resp = requests.post(url, headers=headers, json=payload, timeout=30)
    if resp.status_code != 200:
        raise RuntimeError(f"LLM API error {resp.status_code}: {resp.text}")
    data = resp.json()
    try:
        return data["choices"][0]["message"]["content"].strip()
    except (KeyError, IndexError):
        raise RuntimeError(f"Unexpected LLM response format: {data}")


# -----------------------------
# CLI handling
# -----------------------------
def _workspace_ring_payload(surface: Surface) -> Dict[str, object]:
    center_x, center_y, inner_a, inner_b, outer_a, outer_b = _arm_workspace(surface)
    return {
        "surface_id": surface.surface_id,
        "center": {"x": center_x, "y": center_y},
        "inner_axes": {"a": inner_a, "b": inner_b},
        "outer_axes": {"a": outer_a, "b": outer_b},
    }


def _placements_to_dict(placements: List[Placement], surfaces: Dict[str, Surface]) -> Dict[str, object]:
    rings = [_workspace_ring_payload(surface) for surface in surfaces.values()]
    return {
        "placements": [
            {
                "item_id": p.item_id,
                "surface_id": p.surface_id,
                "position": {"x": p.center.x, "y": p.center.y, "z": p.center.z},
            }
            for p in placements
        ],
        "workspace_rings": rings,
    }


def cmd_validate(args: argparse.Namespace) -> int:
    surfaces = load_surfaces(Path(args.large))
    items = load_small_items(Path(args.small))
    placements = load_placements(Path(args.placements))
    violations = validate_placements(items, surfaces, placements, group_distance=args.group_distance)
    if violations:
        print("Validation failed:")
        for violation in violations:
            print(f"- {violation}")
        return 1
    print("All constraints satisfied ✅")
    return 0


def cmd_plan(args: argparse.Namespace) -> int:
    surfaces = load_surfaces(Path(args.large))
    items = load_small_items(Path(args.small))
    random.seed(args.seed)

    if args.llm_hint:
        context = {
            "large_equipment": list(surfaces.keys()),
            "small_items": [item.item_id for item in items.values()],
            "notes": args.llm_hint,
        }
        try:
            suggestion = query_llm(
                prompt=args.llm_hint,
                context=context,
                model=args.llm_model,
                base_url=args.llm_base_url,
            )
            print("LLM suggestion:\n----------------\n", suggestion, "\n----------------")
        except Exception as exc:
            print(f"LLM hint failed: {exc}", file=sys.stderr)

    placements = auto_plan(items, surfaces, group_distance=args.group_distance)
    payload = _placements_to_dict(placements, surfaces)
    output_path = Path(args.output)
    with output_path.open("w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    print(f"Wrote {len(placements)} placements to {output_path}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Lab equipment placement helper.")
    parser.add_argument("--group-distance", type=float, default=GROUP_DISTANCE_DEFAULT, help="Max distance for grouped items (cm).")

    subparsers = parser.add_subparsers(dest="command", required=True)

    validate_parser = subparsers.add_parser("validate", help="Validate an existing placement JSON.")
    validate_parser.add_argument("--large", required=True, help="Path to large_equiment.json")
    validate_parser.add_argument("--small", required=True, help="Path to small_equipment.json")
    validate_parser.add_argument("--placements", required=True, help="Path to placements JSON to validate")
    validate_parser.set_defaults(func=cmd_validate)

    plan_parser = subparsers.add_parser("plan", help="Auto-plan item placements.")
    plan_parser.add_argument("--large", required=True, help="Path to large_equiment.json")
    plan_parser.add_argument("--small", required=True, help="Path to small_equipment.json")
    plan_parser.add_argument("--output", required=True, help="Where to write the generated placements JSON")
    plan_parser.add_argument("--seed", type=int, default=13, help="Random seed for deterministic layouts")
    plan_parser.add_argument("--llm-hint", help="Optional extra prompt sent to the LLM before planning.")
    plan_parser.add_argument("--llm-model", default=LLM_DEFAULT_MODEL, help="LLM model name when --llm-hint is used.")
    plan_parser.add_argument("--llm-base-url", default=LLM_DEFAULT_BASE_URL, help="LLM base URL when --llm-hint is used.")
    plan_parser.set_defaults(func=cmd_plan)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())

# python arrange_equipment.py plan --large large_equiment.json --small small_equipment.json --output placements_generated.json