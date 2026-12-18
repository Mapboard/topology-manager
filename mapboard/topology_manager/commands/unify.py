"""Unify a layer of polygons and typed lines into a topological, editable layer.

The geometry stages run in shapely (`unify.engine`); this reads the source layer,
writes linework and identity seeds into the target layer, solves it with the
normal update, and checks the faces against the cleaned coverage.
See docs/design/unification.md.
"""

from time import perf_counter
from typing import Optional
from uuid import uuid4

from ..config import TopologyContext
from ..utilities import console, print_step
from .live_update import topology_lock
from .update_topology import update as update_topology


class UnificationError(Exception):
    pass


def unify(
    ctx: TopologyContext,
    source_layer: int | str,
    target_layer: int | str,
    *,
    lines_layer: Optional[int | str] = None,
    options=None,
    replace: bool = False,
    dry_run: bool = False,
    solve: bool = True,
):
    """Build `target_layer` from the polygons (and lines) of `source_layer`.

    - `lines_layer`: where the typed lines are, if not the source layer.
    - `replace`: clear the target layer first (it must otherwise be empty).
    - `dry_run`: run the geometry stages and report, writing nothing.
    - `solve`: run the topology update and the check after loading.

    Returns a `UnifyReport`; its issues are also stored in
    `{topo_schema}.unification_issue` under the report's `run`.
    """
    from ..unify import IssueKind, UnifyOptions
    from ..unify import load
    from ..unify.engine import compare_faces, unify_geometries

    strategy = ctx.identity_strategy
    if strategy.seed is None:
        raise UnificationError(
            f"The identity strategy ({strategy.identity_column}) has no seed function"
        )

    source = load.resolve_layer(ctx, source_layer)
    target = load.resolve_layer(ctx, target_layer)
    lines_src = source if lines_layer is None else load.resolve_layer(ctx, lines_layer)
    if target in (source, lines_src):
        raise UnificationError("The target layer must differ from the source layers")

    info = load.layer_info(ctx, target)
    if info is None:
        raise UnificationError(f"Map layer {target} does not exist")
    if not info.topological or info.composited_from:
        raise UnificationError(f"Map layer {info.name!r} is not an editable topological layer")
    if (info.n_lines or info.n_polygons) and not replace and not dry_run:
        raise UnificationError(
            f"Map layer {info.name!r} already holds features; pass replace=True to clear it"
        )

    if options is None:
        options = UnifyOptions(tolerance=ctx.tolerance)

    t0 = perf_counter()
    polygons = load.read_polygons(ctx, source)
    lines = load.read_lines(ctx, lines_src)
    print_step("Read source", perf_counter() - t0)

    result = unify_geometries(polygons, lines, options)
    report = result.report
    for name, elapsed in report.timings.items():
        print_step(f"Unify: {name}", elapsed)
    report.run = str(uuid4())
    report.coverage_area = float(sum(g.area for g in result.units.values()))

    if dry_run:
        return report

    import shapely

    with topology_lock(ctx) as held:
        if not held:
            raise UnificationError("The topology is being updated; try again later")

        t = perf_counter()
        if replace:
            load.clear_layer(ctx, target)
        load.allow_types(
            ctx,
            target,
            line_types=[l.type for l in result.lines],
            polygon_types=[s.type for s in result.seeds],
            new_line_types={
                options.boundary_type: options.boundary_type.capitalize(),
                options.outline_type: options.outline_type.capitalize(),
            },
        )
        load.insert_rows(
            ctx,
            "linework",
            (
                dict(
                    type=l.type,
                    map_layer=target,
                    wkb=shapely.to_wkb(shapely.multilinestrings([l.geometry])),
                )
                for l in result.lines
            ),
        )
        strategy.seed(ctx, result.seeds, target)
        report.timings["load"] = perf_counter() - t
        print_step("Load", report.timings["load"])

        if solve:
            t = perf_counter()
            update_topology(ctx)
            report.timings["solve"] = perf_counter() - t

    if solve:
        t = perf_counter()
        for row in load.topology_errors(ctx, target):
            report.issues.append(
                load.Issue(
                    IssueKind.TOPOLOGY_ERROR,
                    shapely.from_wkb(bytes(row.wkb)),
                    [],
                    {"linework_id": row.id, "error": row.topology_error},
                )
            )
        faces = load.read_faces(ctx, target)
        report.mismatch_area, _ = compare_faces(result.units, faces, options, report.issues)
        report.counts["faces"] = len(faces)
        report.timings["check"] = perf_counter() - t
        print_step("Check", report.timings["check"])

    load.save_issues(ctx, report.run, target, report.issues)
    return report


def print_report(report):
    console.print("Unification", style="header")
    for key, value in report.counts.items():
        console.print(f"  {key.replace('_', ' ')}: {value}")
    if report.mismatch_area is not None and report.coverage_area:
        pct = 100 * report.mismatch_area / report.coverage_area
        console.print(f"  faces differ from the coverage over {pct:.3f}% of its area")
    counts = report.issue_counts()
    if counts:
        console.print("Issues", style="header")
        for kind, n in sorted(counts.items()):
            console.print(f"  {kind}: {n}")
    if report.run:
        console.print(f"[dim]run {report.run}[/]")
