from __future__ import annotations

from dataclasses import dataclass
from json import dumps

from .update_faces.helpers import log
from ..config import TopologyContext
from ..database import sql
from psycopg.sql import Identifier


# Update faces for composite layers if requested
def update_composite_layers(ctx: TopologyContext):
    log.info("Updating composite layers")
    db = ctx.database
    layers = db.run_query(
        "SELECT id FROM {data_schema}.map_layer WHERE {data_schema}.is_composite_layer(id)"
    ).scalars()
    # Read before the updates, which commit
    layers = list(layers)
    for layer in layers:
        log.info("Updating composite layer %s", layer)
        update_composite_layer(ctx, layer)


def update_composite_layer(ctx, map_layer: int) -> CompositeUpdate:
    layers = get_composite_layers(ctx.database, map_layer)
    return _update_composite_layer(ctx, map_layer, layers)


@dataclass
class CompositeUpdate:
    """How many of a composite's rows an update wrote."""

    faces_created: int = 0
    faces_updated: int = 0
    faces_deleted: int = 0
    lines_created: int = 0
    lines_deleted: int = 0


# What a composite should hold, worked out for one layer at a time
WORKING_TABLES = dict(
    _composite_owner="""
        element_id integer PRIMARY KEY, map_face integer NOT NULL, rank integer NOT NULL""",
    _composite_face="""
        source_id integer PRIMARY KEY, kept integer[] NOT NULL, whole boolean NOT NULL""",
    _composite_change="""
        source_id integer PRIMARY KEY, map_face integer, whole boolean NOT NULL,
        kept integer[] NOT NULL, remake boolean NOT NULL, topo topology.topogeometry""",
    _composite_line="""
        source_id integer NOT NULL, covered boolean, geometry geometry""",
)


def _update_composite_layer(
    ctx: TopologyContext, map_layer: int, layers: list[int]
) -> CompositeUpdate:
    """Make a composite layer what its members (bottom to top) say it should be.

    Each face primitive belongs to the topmost member with an identified face over it.
    What the composite should hold follows from that and is compared with what it holds,
    so it comes out the same whatever was edited, and only the rows that differ are
    written: a composite face keeps its id while its source has anything to show.

    A statement with no rows to write isn't run: the tables' triggers would still tell
    everyone who follows the map that it changed.
    """
    db = ctx.database
    result = CompositeUpdate()

    def run(name: str) -> list[int]:
        res = db.run_query(
            sql(f"procedures/composite-layers/{name}"),
            dict(composite_layer=map_layer, layers=layers),
        )
        return list(res.scalars()) if res.returns_rows else []

    def delete(table: str, ids: list[int]) -> int:
        if ids:
            db.run_query(f"DELETE FROM {table} WHERE id = ANY(:ids)", dict(ids=ids))
        return len(ids)

    def any_in(rows: str) -> bool:
        return db.run_query(f"SELECT EXISTS (SELECT 1 FROM {rows})").scalar()

    def analyze(table: str):
        # Filled a moment ago: without this the planner takes them for empty
        db.run_query(f"ANALYZE {table}")

    for table, columns in WORKING_TABLES.items():
        db.run_query(f"DROP TABLE IF EXISTS pg_temp.{table}")
        db.run_query(f"CREATE TEMP TABLE {table} ({columns})")

    run("find-owners")
    analyze("_composite_owner")
    run("find-faces")
    analyze("_composite_face")
    run("find-face-changes")
    run("release-topogeometries")
    result.faces_deleted = delete("{topo_schema}.map_face", run("find-lost-faces"))
    run("make-topogeometries")
    if any_in("_composite_change WHERE map_face IS NOT NULL"):
        result.faces_updated = len(run("update-faces"))
    if any_in("_composite_change WHERE map_face IS NULL"):
        result.faces_created = len(run("insert-faces"))

    # A host that keeps its own tables gets faces only
    if ctx.manage_data_tables:
        add_composite_layer_types(db, map_layer, layers)
        run("find-lines")
        analyze("_composite_line")
        lost = run("find-lost-lines")
        extents = [lines_extent(db, lost)]
        result.lines_deleted = delete("{boundary_table}", lost)
        run("drop-held-lines")
        if any_in("_composite_line"):
            made = run("insert-lines")
            extents.append(lines_extent(db, made))
            result.lines_created = len(made)
        if result.lines_deleted or result.lines_created:
            announce_lines(db, map_layer, extents)
        # Once no line of the composite has them
        remove_composite_layer_types(db, map_layer, layers)

    for table in WORKING_TABLES:
        db.run_query(f"DROP TABLE pg_temp.{table}")
    db.session.commit()
    log.info("Updated composite layer %s: %s", map_layer, result)
    return result


def lines_extent(db, ids: list[int]) -> str | None:
    """The box around some lines, as hexadecimal EWKB"""
    if not ids:
        return None
    return db.run_query(
        """SELECT ST_SetSRID(ST_Extent(geometry)::geometry, max(ST_SRID(geometry)))::text
           FROM {boundary_table} WHERE id = ANY(:ids)""",
        dict(ids=ids),
    ).scalar()


def announce_lines(db, map_layer: int, extents: list[str | None]):
    """Tell those who follow the map that a composite's lines changed.

    The linework trigger says nothing of composites, whose lines are no edit to solve; this
    is what it would say, marked `composite` so that whoever solves edits passes it over.
    Sent when the transaction commits."""
    envelope = db.run_query(
        """SELECT ST_AsGeoJSON(ST_Envelope(ST_Collect(g::geometry)))::jsonb
           FROM unnest(CAST(:extents AS text[])) AS e(g)""",
        dict(extents=extents),
    ).scalar()
    payload = dict(
        schema=db.instance_params["data_schema_name"],
        table="linework",
        operation="UPDATE",
        envelope=envelope,
        map_layers=[map_layer],
        affected_layers=[map_layer],
        editable=False,
        composite=True,
    )
    db.run_query("SELECT pg_notify('events', :payload)", dict(payload=dumps(payload)))


def _composite_type_layers(db, layers: list[int]):
    """The tables of types a layer allows, and the layers a composite takes them from.

    The composite carries the lines of the layers its sources are inside as well, so it
    allows their line types too.
    """
    line_layers = list(
        db.run_query(
            """
            SELECT DISTINCT p.id
            FROM unnest(CAST(:layers AS integer[])) AS l(id)
            CROSS JOIN LATERAL {topo_schema}.parent_map_layers(l.id) AS p(id)
            """,
            dict(layers=layers),
        ).scalars()
    )
    for feature_type, type_layers in [("linework", line_layers), ("polygon", layers)]:
        yield Identifier(
            db.instance_params["data_schema_name"], f"map_layer_{feature_type}_type"
        ), type_layers


def add_composite_layer_types(db, map_layer: int, layers: list[int]):
    """Allow a composite the linework and polygon types of its sources."""
    for table, type_layers in _composite_type_layers(db, layers):
        db.run_query(
            """
            INSERT INTO {table} (map_layer, "type")
            SELECT DISTINCT CAST(:map_layer AS integer), "type"
            FROM {table}
            WHERE map_layer = ANY(:layers)
            ON CONFLICT DO NOTHING
            """,
            dict(table=table, map_layer=map_layer, layers=type_layers),
        )


def remove_composite_layer_types(db, map_layer: int, layers: list[int]):
    """Take back the types that no source of a composite allows any more."""
    for table, type_layers in _composite_type_layers(db, layers):
        db.run_query(
            """
            DELETE FROM {table}
            WHERE map_layer = :map_layer
              AND "type" NOT IN (
                SELECT "type" FROM {table} WHERE map_layer = ANY(:layers)
              )
            """,
            dict(table=table, map_layer=map_layer, layers=type_layers),
        )


def get_composite_layers(db, map_layer: int) -> list[int]:
    """Get the list of composite layers that a given map layer is part of."""
    layers = db.run_query(
        "SELECT {data_schema}.composite_layer_members(:map_layer)",
        dict(map_layer=map_layer),
    ).scalar()
    if layers is None:
        raise ValueError(
            f"Layer {map_layer} is not a composite layer or does not exist."
        )
    return layers
