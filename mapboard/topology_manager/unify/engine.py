"""Unification's geometry stages, in shapely.

Coverage cleaning is GEOS 3.14's (`shapely.coverage_clean`, shapely 2.2). The stages
are plain functions over shapely geometries, so they run and are tested without a
database; `commands/unify.py` reads the source layer and writes the result.
"""

from time import perf_counter
from typing import Iterable, Sequence

import numpy as np
import shapely
from shapely import STRtree
from shapely.ops import substring

from .options import (
    CleanPolygon,
    Issue,
    IssueKind,
    Seed,
    SeedMode,
    SourceLine,
    SourcePolygon,
    UnifiedLine,
    UnifyOptions,
    UnifyReport,
)

_POLYGON = 3
_LINESTRING = 1


def _require_coverage_clean():
    if not hasattr(shapely, "coverage_clean"):
        raise RuntimeError(
            "Unification needs shapely 2.2 or later (GEOS 3.14 coverage cleaning); "
            f"shapely {shapely.__version__} is installed. "
            "Install mapboard.topology-manager[unify]."
        )


def _array(geoms) -> np.ndarray:
    geoms = list(geoms)
    arr = np.empty(len(geoms), dtype=object)
    arr[:] = geoms
    return arr


# ---------------------------------------------------------------------------
# 1. Clean the polygons into a coverage
# ---------------------------------------------------------------------------


def clean_coverage(
    polygons: Sequence[SourcePolygon], options: UnifyOptions, issues: list[Issue]
) -> list[CleanPolygon]:
    """Give every overlap to one polygon and merge narrow enclosed gaps.

    Overlaps go to the polygon with the higher priority, then the smaller one, so
    inliers drawn over a larger unit survive.
    """
    _require_coverage_clean()
    if len(polygons) == 0:
        return []

    geoms = shapely.make_valid(
        _array(p.geometry for p in polygons), method="structure", keep_collapsed=False
    )
    parts, index = shapely.get_parts(geoms, return_index=True)
    keep = (shapely.get_type_id(parts) == _POLYGON) & (shapely.area(parts) > 0)
    parts, index = parts[keep], index[keep]
    if len(parts) == 0:
        return []

    ids = np.array([polygons[i].id for i in index])
    types = np.array([polygons[i].type for i in index], dtype=object)
    priority = np.array([polygons[i].priority for i in index])
    area = shapely.area(parts)

    # Rank 0 wins an overlap under MERGE_MIN_INDEX.
    order = np.lexsort((area, -priority))
    rank = np.empty_like(order)
    rank[order] = np.arange(len(order))

    _report_overlaps(parts, ids, types, rank, options, issues)

    cleaned_sorted = shapely.coverage_clean(
        parts[order],
        gap_width=options.gap,
        snapping_distance=options.tolerance,
        merge_strategy="min_index",
    )
    cleaned = np.empty_like(cleaned_sorted)
    cleaned[order] = cleaned_sorted

    _report_gaps(parts, cleaned, options, issues)

    result: list[CleanPolygon] = []
    for geom, type_, source_id, original in zip(cleaned, types, ids, parts):
        if geom is None or shapely.is_empty(geom):
            issues.append(
                Issue(
                    IssueKind.POLYGON_DROPPED,
                    original,
                    [int(source_id)],
                    {"type": type_, "area": float(shapely.area(original))},
                )
            )
            continue
        for part in shapely.get_parts(geom):
            if shapely.get_type_id(part) == _POLYGON and shapely.area(part) > 0:
                result.append(CleanPolygon(type_, part, int(source_id)))
    return result


def _report_overlaps(parts, ids, types, rank, options, issues):
    tree = STRtree(parts)
    left, right = tree.query(parts, predicate="intersects")
    pairs = left < right
    left, right = left[pairs], right[pairs]
    if len(left) == 0:
        return
    # Interiors that share area, not polygons that only touch.
    shared = shapely.relate_pattern(parts[left], parts[right], "2********")
    left, right = left[shared], right[shared]
    overlaps = shapely.intersection(parts[left], parts[right])
    areas = shapely.area(overlaps)
    for i, j, geom, a in zip(left, right, overlaps, areas):
        if a < options.min_area or types[i] == types[j]:
            continue
        winner, loser = (i, j) if rank[i] < rank[j] else (j, i)
        issues.append(
            Issue(
                IssueKind.OVERLAP,
                geom,
                [int(ids[winner]), int(ids[loser])],
                {"kept": types[winner], "lost": types[loser], "area": float(a)},
            )
        )


def _report_gaps(parts, cleaned, options, issues):
    valid = _array(g for g in cleaned if g is not None and not shapely.is_empty(g))
    if len(valid) == 0:
        return
    filled = shapely.difference(
        shapely.coverage_union_all(valid), shapely.union_all(parts)
    )
    for gap in shapely.get_parts(filled):
        a = shapely.area(gap)
        if a >= options.min_area:
            issues.append(Issue(IssueKind.GAP, gap, [], {"area": float(a), "filled": True}))


# ---------------------------------------------------------------------------
# 2. Derive the boundaries
# ---------------------------------------------------------------------------


def unit_geometries(coverage: Sequence[CleanPolygon]) -> dict[str, object]:
    """Each unit's area, dissolved."""
    by_type: dict[str, list] = {}
    for p in coverage:
        by_type.setdefault(p.type, []).append(p.geometry)
    return {t: shapely.coverage_union_all(_array(g)) for t, g in by_type.items()}


def derive_boundaries(
    units: dict[str, object], options: UnifyOptions
) -> list[UnifiedLine]:
    """Edges between different units (boundary type) and on the coverage's edge
    (outline type), each one line from junction to junction.

    Edges between two polygons of the same unit disappear in the dissolve, so they
    never reach the topology.
    """
    if not units:
        return []
    unit_geoms = _array(units.values())
    # Shared edges are identical after cleaning, so the union dedupes and nodes
    # them. Merging the whole network (not each kind apart) keeps every line from
    # junction to junction: the outline is cut where contacts meet it, so the
    # topology never splits one long edge over and over.
    merged = shapely.get_parts(
        shapely.line_merge(shapely.union_all(shapely.boundary(unit_geoms)))
    )
    merged = merged[shapely.get_type_id(merged) == _LINESTRING]
    if len(merged) == 0:
        return []

    # A line between two units has a unit on either side; its midpoint touches
    # both. (Junctions always join three edges, so no merged line changes kind.)
    mids = shapely.line_interpolate_point(merged, 0.5, normalized=True)
    tree = STRtree(unit_geoms)
    eps = max(options.tolerance * 1e-3, 1e-9)
    line_idx, _ = tree.query(mids, predicate="dwithin", distance=eps)
    sides = np.bincount(line_idx, minlength=len(merged))

    return [
        UnifiedLine(options.boundary_type, geom, "boundary")
        if n >= 2
        else UnifiedLine(options.outline_type, geom, "outline")
        for geom, n in zip(merged, sides)
    ]


# ---------------------------------------------------------------------------
# 3. Merge in the typed lines
# ---------------------------------------------------------------------------


def _endpoints(line) -> list:
    if shapely.is_closed(line):
        return []
    coords = shapely.get_coordinates(line)
    return [shapely.Point(coords[0]), shapely.Point(coords[-1])]


def _explode_lines(lines: Sequence[SourceLine]) -> list[UnifiedLine]:
    typed: list[UnifiedLine] = []
    for line in lines:
        geom = shapely.make_valid(line.geometry)
        if geom is None:
            continue
        for part in shapely.get_parts(shapely.line_merge(geom)):
            if shapely.get_type_id(part) == _LINESTRING and shapely.length(part) > 0:
                typed.append(UnifiedLine(line.type, part, "line", [line.id]))
    return typed


def _subtract(interval, taken):
    """Parts of `interval` not covered by any of `taken` (intervals along a line)."""
    pieces = [interval]
    for a, b in taken:
        next_pieces = []
        for lo, hi in pieces:
            if b <= lo or a >= hi:
                next_pieces.append((lo, hi))
                continue
            if a > lo:
                next_pieces.append((lo, a))
            if b < hi:
                next_pieces.append((b, hi))
        pieces = next_pieces
    return pieces


def _followed_intervals(frame_line, zone, min_length, eps):
    """Stretches of `frame_line` inside `zone`, as distances along it."""
    along = shapely.intersection(frame_line, zone)
    total = shapely.length(frame_line)
    closed = shapely.is_closed(frame_line)
    intervals = []
    for part in shapely.get_parts(along):
        if shapely.get_type_id(part) != _LINESTRING:
            continue
        length = shapely.length(part)
        if length < min_length:
            continue
        coords = shapely.get_coordinates(part)
        a = shapely.line_locate_point(frame_line, shapely.Point(coords[0]))
        b = shapely.line_locate_point(frame_line, shapely.Point(coords[-1]))
        lo, hi = min(a, b), max(a, b)
        if closed and abs((hi - lo) - length) > max(eps, 1e-6 * total):
            # On a ring, a stretch ending at the ring's start locates there as 0.
            lo, hi = hi, total
        intervals.append((lo, hi))
    return intervals


def merge_lines(
    frame: Sequence[UnifiedLine],
    lines: Sequence[SourceLine],
    options: UnifyOptions,
    issues: list[Issue],
) -> list[UnifiedLine]:
    """Give the frame the types of the lines that follow it, and add the rest.

    The frame (derived boundaries and outlines) stays: it closes every polygon by
    construction, which source lines often don't (they stop short of junctions).
    A stretch of frame followed by a typed line within `replace_distance` takes
    that line's type; a type other than the boundary type wins where several
    follow it. The parts of typed lines away from the frame (a fault inside a
    unit, one leaving the map) are added as they are, with their cut ends joined
    to the frame by short connectors.
    """
    typed = _explode_lines(lines)
    if not typed or not frame:
        return list(frame) + typed

    d = options.replace_distance
    eps = max(options.tolerance * 1e-3, 1e-9)
    min_follow = max(4 * d, 2 * options.tolerance)

    typed_geoms = _array(t.geometry for t in typed)
    typed_tree = STRtree(typed_geoms)

    result: list[UnifiedLine] = []
    for f in frame:
        near = typed_tree.query(f.geometry, predicate="dwithin", distance=d)
        if len(near) == 0:
            result.append(f)
            continue
        groups: dict[str, list[int]] = {}
        for i in near:
            groups.setdefault(typed[i].type, []).append(i)
        candidates = []
        for type_, idx in groups.items():
            zone = shapely.buffer(shapely.union_all(typed_geoms[idx]), d)
            intervals = _followed_intervals(f.geometry, zone, min_follow, eps)
            if intervals:
                ids = sorted({sid for i in idx for sid in typed[i].source_ids})
                covered = sum(hi - lo for lo, hi in intervals)
                candidates.append((type_ != options.boundary_type, covered, type_, intervals, ids))
        candidates.sort(key=lambda c: (c[0], c[1]), reverse=True)

        assigned: list[tuple[float, float, str, list[int]]] = []
        for _, _, type_, intervals, ids in candidates:
            taken = [(a, b) for a, b, _, _ in assigned]
            for interval in intervals:
                for lo, hi in _subtract(interval, taken):
                    if hi - lo >= eps:
                        assigned.append((lo, hi, type_, ids))
        assigned.sort()
        total = shapely.length(f.geometry)
        gaps = _subtract((0.0, total), [(a, b) for a, b, _, _ in assigned])
        pieces = assigned + [(lo, hi, f.type, f.source_ids) for lo, hi in gaps]
        for lo, hi, type_, ids in sorted(pieces):
            if hi - lo < eps:
                continue
            geom = substring(f.geometry, lo, hi)
            if shapely.get_type_id(geom) == _LINESTRING:
                result.append(UnifiedLine(type_, geom, f.kind, list(ids)))

    result.extend(_typed_remainders(typed, frame, options, issues))
    return result


def _typed_remainders(typed, frame, options, issues) -> list[UnifiedLine]:
    """The parts of typed lines away from the frame, joined to it at their cuts."""
    d = options.replace_distance
    eps = max(options.tolerance * 1e-3, 1e-9)
    frame_geoms = _array(f.geometry for f in frame)
    frame_tree = STRtree(frame_geoms)

    out: list[UnifiedLine] = []
    for t in typed:
        near = frame_tree.query(t.geometry, predicate="dwithin", distance=options.near_miss)
        if len(near) == 0:
            out.append(t)
            continue
        near_union = shapely.union_all(frame_geoms[near])
        close = frame_tree.query(t.geometry, predicate="dwithin", distance=d)
        if len(close) == 0:
            rest = t.geometry
        else:
            rest = shapely.difference(
                t.geometry, shapely.buffer(shapely.union_all(frame_geoms[close]), d)
            )
        if shapely.is_empty(rest):
            continue
        for piece in shapely.get_parts(shapely.line_merge(rest)):
            if shapely.get_type_id(piece) != _LINESTRING or shapely.length(piece) <= options.tolerance:
                continue
            connectors = []
            for end in _endpoints(piece):
                dist = shapely.distance(end, near_union)
                if eps < dist <= d * 1.001 + eps:
                    connector = shapely.shortest_line(end, near_union)
                    connectors.append(connector)
                    if dist > options.tolerance:
                        issues.append(
                            Issue(
                                IssueKind.LINE_SNAPPED,
                                connector,
                                list(t.source_ids),
                                {"distance": float(dist), "type": t.type},
                            )
                        )
            if connectors:
                piece = shapely.line_merge(shapely.union_all(_array([piece, *connectors])))
            _report_near_miss(piece, near_union, t, options, issues)
            for part in shapely.get_parts(piece):
                out.append(UnifiedLine(t.type, part, "line", list(t.source_ids)))
    return out


def _report_near_miss(piece, near_union, line, options, issues):
    """A typed line running alongside the frame, too far from it to give it its
    type, makes sliver faces."""
    alongside = shapely.intersection(piece, shapely.buffer(near_union, options.near_miss))
    length = shapely.length(alongside)
    if length > 2 * options.near_miss:
        parts = shapely.get_parts(shapely.line_merge(alongside))
        longest = parts[np.argmax(shapely.length(parts))]
        middle = shapely.line_interpolate_point(longest, 0.5, normalized=True)
        issues.append(
            Issue(
                IssueKind.LINE_NEAR_MISS,
                alongside,
                list(line.source_ids),
                {
                    "length": float(length),
                    "distance": float(shapely.distance(middle, near_union)),
                    "type": line.type,
                },
            )
        )


# ---------------------------------------------------------------------------
# 4. Seed identity
# ---------------------------------------------------------------------------


def seed_geometries(
    coverage: Sequence[CleanPolygon], options: UnifyOptions
) -> list[Seed]:
    """What names each face: a marker deep inside each cleaned polygon, or the
    polygon itself painted. A marker never reaches a face's outline.

    Seeds come smallest polygon first. The search strategy prefers the newest
    marker, so a face that ends up holding several (where a boundary was lost)
    takes the unit of the largest polygon in it.
    """
    coverage = sorted(coverage, key=lambda p: shapely.area(p.geometry))
    if options.seed == SeedMode.PAINTED:
        return [Seed(p.type, p.geometry, 0, p.source_id) for p in coverage]
    if not coverage:
        return []
    geoms = _array(p.geometry for p in coverage)
    circles = shapely.maximum_inscribed_circle(geoms)
    centers = shapely.get_point(circles, 0)
    radii = shapely.length(circles)
    sizes = np.minimum(radii / 2, options.max_marker_radius)
    markers = shapely.buffer(centers, sizes, quad_segs=2)
    return [
        Seed(p.type, m, 1, p.source_id)
        for p, m, s in zip(coverage, markers, sizes)
        if s > 0
    ]


# ---------------------------------------------------------------------------
# 6. Compare the solved faces with the coverage
# ---------------------------------------------------------------------------


def compare_faces(
    units: dict[str, object],
    faces: Iterable[tuple[object, str | None]],
    options: UnifyOptions,
    issues: list[Issue],
) -> tuple[float, float]:
    """Where the faces' units disagree with the cleaned coverage.

    Returns the disagreeing area (counted once per unit involved) and the
    coverage's area.
    """
    by_type: dict[str, list] = {}
    unidentified = []
    for geom, unit in faces:
        if unit is None:
            unidentified.append(geom)
        else:
            by_type.setdefault(unit, []).append(geom)

    unit_tree_types = list(units.keys())
    unit_tree = STRtree(_array(units.values())) if units else None
    for geom in unidentified:
        a = shapely.area(geom)
        if a < options.min_area:
            continue
        expected = None
        if unit_tree is not None:
            hits = unit_tree.query(shapely.point_on_surface(geom), predicate="intersects")
            if len(hits):
                expected = unit_tree_types[hits[0]]
        issues.append(
            Issue(IssueKind.UNIDENTIFIED_FACE, geom, [], {"area": float(a), "expected": expected})
        )

    mismatch = 0.0
    for unit in set(units) | set(by_type):
        expected = units.get(unit)
        actual = shapely.union_all(_array(by_type.get(unit, [])))
        if expected is None:
            diff = actual
        elif shapely.is_empty(actual):
            diff = expected
        else:
            diff = shapely.symmetric_difference(expected, actual)
        for part in shapely.get_parts(diff):
            a = shapely.area(part)
            mismatch += a
            if a >= options.min_area:
                issues.append(
                    Issue(IssueKind.IDENTITY_MISMATCH, part, [], {"unit": unit, "area": float(a)})
                )
    total = float(sum(shapely.area(g) for g in units.values()))
    return float(mismatch), total


# ---------------------------------------------------------------------------
# Stages 1–4 together
# ---------------------------------------------------------------------------


class UnifyResult:
    def __init__(self):
        self.coverage: list[CleanPolygon] = []
        self.units: dict[str, object] = {}
        self.lines: list[UnifiedLine] = []
        self.seeds: list[Seed] = []
        self.report = UnifyReport()


def unify_geometries(
    polygons: Sequence[SourcePolygon],
    lines: Sequence[SourceLine],
    options: UnifyOptions,
) -> UnifyResult:
    """Clean, derive boundaries, merge typed lines and seed identity."""
    result = UnifyResult()
    report = result.report
    issues = report.issues

    t = perf_counter()
    result.coverage = clean_coverage(polygons, options, issues)
    report.timings["clean"] = perf_counter() - t

    t = perf_counter()
    result.units = unit_geometries(result.coverage)
    boundaries = derive_boundaries(result.units, options)
    report.timings["boundaries"] = perf_counter() - t

    t = perf_counter()
    result.lines = merge_lines(boundaries, lines, options, issues)
    report.timings["lines"] = perf_counter() - t

    t = perf_counter()
    result.seeds = seed_geometries(result.coverage, options)
    report.timings["seed"] = perf_counter() - t

    report.counts.update(
        source_polygons=len(polygons),
        source_lines=len(lines),
        clean_polygons=len(result.coverage),
        units=len(result.units),
        boundaries=sum(1 for l in result.lines if l.kind == "boundary"),
        outlines=sum(1 for l in result.lines if l.kind == "outline"),
        # Stretches of frame given a source line's type
        typed_frame=sum(1 for l in result.lines if l.kind != "line" and l.source_ids),
        typed_lines=sum(1 for l in result.lines if l.kind == "line"),
        seeds=len(result.seeds),
    )
    return result
