from dataclasses import dataclass
from enum import Enum
from macrostrat.database import Database as BaseDatabase
import os
from psycopg.sql import SQL, Identifier, Literal
from sqlalchemy.sql.expression import TextClause
from contextvars import ContextVar
from sqlalchemy.dialects.postgresql import base as pg
from pathlib import Path
from typing import Callable, Optional, Sequence


class Database(BaseDatabase):
    def proc(self, name, params=None, **kwargs):
        return super().run_sql(sql(name), params, **kwargs)


class FaceUpdateMode(str, Enum):
    """How the face-update loop persists a dissolved component onto `map_face`.

    - ``replace``: the historical behaviour, unchanged — delete every map face the
      component overlaps (bulk, plain DELETE; relation rows are reclaimed by the
      clean step) and create a new topogeometry for the component. A face only
      partly covered by the component loses its remainder, as it always did.
    - ``move`` (default): reuse an existing topogeometry. When a face overlaps the
      component (`map_face_absorb`), its `relation` rows are updated in place to
      hold exactly the component and its geometry and identity are re-resolved;
      other overlapping faces lose the component's primitives and have *one*
      remaining primitive re-marked dirty, so their remainder is rebuilt (and
      split if disconnected) by the loop. A new topogeometry is created only when
      no suitable face exists. Untouched faces keep their ids.

    Both resolve geometry from the topology the same way; `move` saves the
    delete-and-recreate churn on `map_face` and `relation`, `replace` saves the
    remainder work. `benchmarks/bulk_update.py` compares them.
    """

    MOVE = "move"
    REPLACE = "replace"


DEFAULT_FACE_UPDATE_MODE = FaceUpdateMode.MOVE


class FaceUpdateEngine(str, Enum):
    """Where the face-update loop runs.

    - ``python`` (default): the loop lives in the client (`FaceUpdateLoop`), one
      round trip per component, and re-seeded primitives are carried in memory.
    - ``plpgsql``: whole chunks run server-side (`update_dirty_faces`), one round
      trip per chunk. `dirty_face` itself is the queue, so a re-seed reaches the
      next iteration only if it was written there.

    Both commit per checkpoint and must produce the same faces; CI runs the suites
    under each, crossed with both `FaceUpdateMode`s.
    """

    PYTHON = "python"
    PLPGSQL = "plpgsql"


DEFAULT_FACE_UPDATE_ENGINE = FaceUpdateEngine.PYTHON


@dataclass
class IdentityStrategy:
    """Defines how a map face acquires its identity.

    A strategy owns the *resolution logic* (a set of SQL functions). It only
    *names* the identity column — the column itself (type, constraints) is created
    as part of data-table creation, since the column references a data table. The
    two axes — identity source and boundary geometry — are independent.
    See ``docs/design/identity-strategy.md``.
    """

    # The identity column name on map_face / face_identity. The column is defined
    # by data-table creation (default or host); this is just its name, used to
    # build the {face_identity_column} template variable.
    identity_column: str
    # Install the strategy's SQL functions into a context's topo schema. Must
    # define identity_for_area / identity_for_face / faces_are_joinable /
    # map_face_is_identified.
    install: Callable[["TopologyContext"], None]
    # How identity combines with the contact barrier in dissolve_component
    # (fixtures/07-get-adjacent-faces.sql).
    # Reserved: the SQL currently hardcodes "or"; "and" is for the future
    # direct-identity linework mode.
    combinator: str = "or"
    # Give a unified layer's faces their identity: seed(ctx, seeds, map_layer), with
    # one `unify.Seed` (type, shapely geometry, priority) per cleaned polygon. A
    # strategy without it cannot be unified into (docs/design/unification.md).
    seed: Optional[Callable[["TopologyContext", Sequence, int], None]] = None
    # Whether a composite layer can be *solved* by dissolving, rather than filled
    # by the painter's-algorithm overlay. True only when `faces_are_joinable` is
    # meaningful and identity resolves across a layer's composition closure --
    # the `search` strategy has neither, so it keeps the overlay. This gates
    # whether a change in a layer marks its composition parents dirty: doing so
    # for a strategy that cannot solve them would dissolve a composite into one
    # face.
    solves_composites: bool = False
    # Whether the strategy installs `resolve_layer_identity(map_layer)` -- a
    # set-oriented form of `identity_for_face` returning `(face_id, identity)` for
    # a whole layer. When true, `dissolve_groups` materialises it once per layer
    # and compares cached identities instead of calling `faces_are_joinable` on
    # every candidate edge, which otherwise re-resolves each face's identity once
    # per incident edge.
    bulk_identity: bool = False


# ---------------------------------------------------------------------------
# Reference identity strategy: "search" (the default)
#
# Geologic mapping — a face has no identity of its own; it is derived by
# searching the typed-polygon table (area-weighted dominant polygon_type).
# Hosts override it simply by passing their own IdentityStrategy to
# create_context (e.g. a "direct" strategy for footprints).
# ---------------------------------------------------------------------------
_fixtures_dir = Path(__file__).parent / "fixtures"


def _install_search_strategy(ctx: "TopologyContext") -> None:
    # Polygons may carry a `priority` (markers outrank painted polygons). The
    # column is optional, so a host's own polygon table need not have it.
    has_priority = ctx.database.run_query(
        """SELECT EXISTS (
          SELECT 1 FROM information_schema.columns
          WHERE table_schema = :schema
            AND table_name = 'polygon'
            AND column_name = 'priority'
        )""",
        {"schema": ctx.data_schema},
    ).scalar()
    ctx.database.run_sql(
        _fixtures_dir / "identity" / "search.sql",
        {"polygon_priority": SQL("p.priority" if has_priority else "0")},
    )


def _seed_search_strategy(ctx: "TopologyContext", seeds: Sequence, map_layer: int):
    # Evidence for the search strategy is polygons: markers (priority > 0) or
    # painted fills (priority 0).
    import shapely

    from .unify.load import insert_rows

    insert_rows(
        ctx,
        "polygon",
        (
            dict(
                type=s.type,
                map_layer=map_layer,
                priority=s.priority,
                wkb=shapely.to_wkb(shapely.multipolygons([s.geometry])),
            )
            for s in seeds
        ),
    )


SEARCH_STRATEGY = IdentityStrategy(
    identity_column="unit_id",
    install=_install_search_strategy,
    seed=_seed_search_strategy,
)


@dataclass
class TopologyContext:
    """Configuration for the Mapboard topology instance"""

    database: Database
    data_schema: str
    topo_schema: str
    identity_strategy: IdentityStrategy
    srid: int = 4326
    tolerance: float = 0.0001
    create_extra_fields: bool = False
    composite_layers: bool = False
    # The table holding boundary features (lines or polygons) that drive the topology.
    boundary_table: str = "linework"
    # Optional host-supplied callable that creates the data tables (and the identity
    # column, which references them). When None, the library creates its default data
    # tables; when set, the library's data-table / polygon-trigger fixtures are skipped.
    create_data_tables: Optional[Callable[["TopologyContext"], None]] = None
    # Whether to include listen/notify triggers for layer updates
    notify_triggers: bool = True
    # How dissolved components are persisted onto map_face (see FaceUpdateMode).
    face_update_mode: FaceUpdateMode = DEFAULT_FACE_UPDATE_MODE
    # Where the face-update loop runs (see FaceUpdateEngine).
    face_update_engine: FaceUpdateEngine = DEFAULT_FACE_UPDATE_ENGINE

    @property
    def manage_data_tables(self) -> bool:
        """True when the library owns the data tables (no host callable supplied)."""
        return self.create_data_tables is None


# Context vars to store the current TopologyContext
_topo_ctx: ContextVar[TopologyContext | None] = ContextVar("topo_ctx", default=None)
_statement_cache: ContextVar[dict[str, TextClause]] = ContextVar(
    "_statement_cache", default={}
)


def get_context() -> TopologyContext:
    ctx = _topo_ctx.get()
    if ctx is None:
        raise RuntimeError("Topology context not initialized")
    return ctx


def get_database() -> Database:
    return get_context().database


def create_context(
    database: BaseDatabase,
    *,
    create_extra_fields: bool = True,
    composite_layers: bool = True,
    identity_strategy: IdentityStrategy = None,
    boundary_table: str = None,
    create_data_tables: Optional[Callable[["TopologyContext"], None]] = None,
    notify_triggers: bool = True,
    face_update_mode: Optional[FaceUpdateMode | str] = None,
    face_update_engine: Optional[FaceUpdateEngine | str] = None,
    **kwargs,
) -> TopologyContext:
    """Create a new TopologyContext instance to configure the topology manager application"""

    env = kwargs.get("env", os.environ)

    data_schema = kwargs.get("data_schema", env.get("MAPBOARD_DATA_SCHEMA"))
    topo_schema = kwargs.get("topo_schema", env.get("MAPBOARD_TOPO_SCHEMA"))
    srid = kwargs.get("srid", int(env.get("MAPBOARD_SRID", 4326)))
    tolerance = kwargs.get(
        "tolerance", float(env.get("MAPBOARD_TOPO_TOLERANCE", 0.00001))
    )

    if data_schema is None or topo_schema is None:
        raise RuntimeError("Database schema not set")
    data_schema = str(data_schema)
    topo_schema = str(topo_schema)

    if boundary_table is None:
        boundary_table = env.get("MAPBOARD_BOUNDARY_TABLE", "linework")

    strategy = identity_strategy or SEARCH_STRATEGY
    face_identity_column = strategy.identity_column

    if face_update_mode is None:
        face_update_mode = env.get(
            "MAPBOARD_FACE_UPDATE_MODE", DEFAULT_FACE_UPDATE_MODE
        )
    face_update_mode = FaceUpdateMode(face_update_mode)

    if face_update_engine is None:
        face_update_engine = env.get("TOPO_ENGINE", DEFAULT_FACE_UPDATE_ENGINE)
    face_update_engine = FaceUpdateEngine(face_update_engine)

    _database = Database(database.engine.url)
    _database.instance_params = {
        "data_schema": Identifier(data_schema),
        "topo_schema": Identifier(topo_schema),
        "index_prefix": SQL(f"{data_schema}_"),
        "topo_prefix": SQL(f"{topo_schema}_"),
        "topo_name": topo_schema,
        "topo_name_literal": Literal(topo_schema),
        "data_schema_name": data_schema,
        "data_schema_name_literal": Literal(data_schema),
        "srid": srid,
        "srid_literal": Literal(srid),
        "tolerance": tolerance,
        "boundary_table": Identifier(data_schema, boundary_table),
        "boundary_table_literal": Literal(boundary_table),
        "face_identity_column": Identifier(face_identity_column),
        "solves_composites": SQL("true" if strategy.solves_composites else "false"),
        "bulk_identity": SQL("true" if strategy.bulk_identity else "false"),
    }

    ctx = TopologyContext(
        database=_database,
        data_schema=data_schema,
        topo_schema=topo_schema,
        identity_strategy=strategy,
        srid=srid,
        tolerance=tolerance,
        create_extra_fields=create_extra_fields,
        composite_layers=composite_layers,
        boundary_table=boundary_table,
        create_data_tables=create_data_tables,
        notify_triggers=notify_triggers,
        face_update_mode=face_update_mode,
        face_update_engine=face_update_engine,
    )

    _side_effects(ctx)
    return ctx


def _side_effects(ctx):
    # This quiets a warning about an unknown topogeometry type
    pg.ischema_names["topogeometry"] = pg.ischema_names["geometry"]
    _topo_ctx.set(ctx)


def sql(key_path: str) -> TextClause:
    if key_path in _statement_cache.get():
        return _statement_cache.get()[key_path]

    _path = Path(__file__).parent / f"{key_path}.sql"
    with open(_path) as f:
        stmt = f.read()
        _statement_cache.get()[key_path] = stmt
        return stmt
