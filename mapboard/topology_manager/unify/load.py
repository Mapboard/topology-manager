"""Reading a source layer for unification and writing its result."""

import json
from typing import Iterable, Optional

import shapely
from sqlalchemy import text

from ..config import TopologyContext
from .options import Issue, SourceLine, SourcePolygon

BATCH_SIZE = 1000


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def insert_rows(ctx: TopologyContext, table: str, rows: Iterable[dict]):
    """Insert rows into a data table in batches; `wkb` is the geometry.

    Every row must have the same keys. Commits, like the rest of the library.
    """
    session = ctx.database.session
    stmt = None
    batch: list[dict] = []

    def flush():
        if batch:
            session.execute(stmt, batch)
            session.commit()
            batch.clear()

    for row in rows:
        if stmt is None:
            columns = [k for k in row if k != "wkb"]
            names = ", ".join(_quote(c) for c in [*columns, "geometry"])
            values = ", ".join(
                [f":{c}" for c in columns]
                + [f"ST_SetSRID(ST_GeomFromWKB(:wkb), {int(ctx.srid)})"]
            )
            stmt = text(
                f"INSERT INTO {_quote(ctx.data_schema)}.{_quote(table)} ({names}) "
                f"VALUES ({values})"
            )
        batch.append(row)
        if len(batch) >= BATCH_SIZE:
            flush()
    flush()


def read_polygons(ctx: TopologyContext, map_layer: int) -> list[SourcePolygon]:
    """The layer's polygons whose type takes part in a topology."""
    rows = ctx.database.run_query(
        """
        SELECT p.id, p.type, p.priority, ST_AsBinary(p.geometry) wkb
        FROM {data_schema}.polygon p
        JOIN {data_schema}.polygon_type pt ON pt.id = p.type
        WHERE p.map_layer = :layer
          AND coalesce(pt.topological, true)
        ORDER BY p.id
        """,
        dict(layer=map_layer),
    ).all()
    return [
        SourcePolygon(r.id, r.type, shapely.from_wkb(bytes(r.wkb)), r.priority or 0)
        for r in rows
    ]


def read_lines(ctx: TopologyContext, map_layer: int) -> list[SourceLine]:
    """The layer's lines whose type is topological (or unset)."""
    rows = ctx.database.run_query(
        """
        SELECT l.id, l.type, ST_AsBinary(l.geometry) wkb
        FROM {data_schema}.linework l
        JOIN {data_schema}.linework_type lt ON lt.id = l.type
        WHERE l.map_layer = :layer
          AND coalesce(lt.topological, true)
          AND l.source_id IS NULL
        ORDER BY l.id
        """,
        dict(layer=map_layer),
    ).all()
    return [SourceLine(r.id, r.type, shapely.from_wkb(bytes(r.wkb))) for r in rows]


def layer_info(ctx: TopologyContext, map_layer: int):
    return ctx.database.run_query(
        """
        SELECT id, name, topological,
          {data_schema}.composite_layer_members(ml.id) composited_from,
          (SELECT count(*) FROM {data_schema}.linework WHERE map_layer = ml.id) n_lines,
          (SELECT count(*) FROM {data_schema}.polygon WHERE map_layer = ml.id) n_polygons
        FROM {data_schema}.map_layer ml
        WHERE id = :layer
        """,
        dict(layer=map_layer),
    ).one_or_none()


def resolve_layer(ctx: TopologyContext, layer: int | str) -> int:
    """A map layer id, given an id or a name."""
    if isinstance(layer, int) or str(layer).isdigit():
        return int(layer)
    found = ctx.database.run_query(
        "SELECT id FROM {data_schema}.map_layer WHERE name = :name",
        dict(name=layer),
    ).all()
    if len(found) != 1:
        raise ValueError(f"Expected one map layer named {layer!r}, found {len(found)}")
    return found[0].id


def allow_types(
    ctx: TopologyContext,
    map_layer: int,
    *,
    line_types: Iterable[str] = (),
    polygon_types: Iterable[str] = (),
    new_line_types: Optional[dict[str, str]] = None,
):
    """Let the layer hold these types; create the given line types if missing."""
    db = ctx.database
    for id_, name in (new_line_types or {}).items():
        db.run_query(
            """
            INSERT INTO {data_schema}.linework_type (id, name, color)
            VALUES (:id, :name, '#000000')
            ON CONFLICT (id) DO NOTHING
            """,
            dict(id=id_, name=name),
        )
    for t in sorted(set(line_types)):
        db.run_query(
            """
            INSERT INTO {data_schema}.map_layer_linework_type (map_layer, type)
            VALUES (:layer, :type) ON CONFLICT DO NOTHING
            """,
            dict(layer=map_layer, type=t),
        )
    for t in sorted(set(polygon_types)):
        db.run_query(
            """
            INSERT INTO {data_schema}.map_layer_polygon_type (map_layer, type)
            VALUES (:layer, :type) ON CONFLICT DO NOTHING
            """,
            dict(layer=map_layer, type=t),
        )


def clear_layer(ctx: TopologyContext, map_layer: int):
    db = ctx.database
    db.run_query(
        "DELETE FROM {data_schema}.polygon WHERE map_layer = :layer",
        dict(layer=map_layer),
    )
    db.run_query(
        "DELETE FROM {data_schema}.linework WHERE map_layer = :layer",
        dict(layer=map_layer),
    )


def read_faces(ctx: TopologyContext, map_layer: int):
    rows = ctx.database.run_query(
        """
        SELECT ST_AsBinary(geometry) wkb, {face_identity_column}::text unit
        FROM {topo_schema}.map_face
        WHERE map_layer = :layer AND geometry IS NOT NULL
        """,
        dict(layer=map_layer),
    ).all()
    return [(shapely.from_wkb(bytes(r.wkb)), r.unit) for r in rows]


def topology_errors(ctx: TopologyContext, map_layer: int):
    return ctx.database.run_query(
        """
        SELECT id, ST_AsBinary(geometry) wkb, topology_error
        FROM {data_schema}.linework
        WHERE map_layer = :layer AND topology_error IS NOT NULL
        """,
        dict(layer=map_layer),
    ).all()


def save_issues(ctx: TopologyContext, run: str, map_layer: int, issues: list[Issue]):
    """Store issues where hosts can show them on the map."""
    db = ctx.database
    db.run_sql(
        """
        CREATE TABLE IF NOT EXISTS {topo_schema}.unification_issue (
          id serial PRIMARY KEY,
          run uuid NOT NULL,
          map_layer integer NOT NULL,
          kind text NOT NULL,
          geometry geometry(Geometry, {srid_literal}),
          source_ids integer[] NOT NULL DEFAULT '{{}}',
          detail jsonb NOT NULL DEFAULT '{{}}',
          created timestamptz NOT NULL DEFAULT now()
        );
        CREATE INDEX IF NOT EXISTS unification_issue_layer_idx
          ON {topo_schema}.unification_issue (map_layer, run);
        """
    )
    stmt = text(
        f"INSERT INTO {_quote(ctx.topo_schema)}.unification_issue "
        "(run, map_layer, kind, geometry, source_ids, detail) VALUES "
        f"(CAST(:run AS uuid), :layer, :kind, ST_SetSRID(ST_GeomFromWKB(:wkb), {int(ctx.srid)}), "
        ":source_ids, CAST(:detail AS jsonb))"
    )
    rows = [
        dict(
            run=run,
            layer=map_layer,
            kind=i.kind.value,
            wkb=shapely.to_wkb(i.geometry) if i.geometry is not None else None,
            source_ids=list(i.source_ids),
            detail=json.dumps(i.detail),
        )
        for i in issues
    ]
    session = db.session
    for start in range(0, len(rows), BATCH_SIZE):
        session.execute(stmt, rows[start : start + BATCH_SIZE])
        session.commit()
