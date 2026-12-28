"""Unification through the database: the solved faces reproduce the source."""

import pytest

shapely = pytest.importorskip("shapely")
if not hasattr(shapely, "coverage_clean"):
    pytest.skip("needs shapely 2.2 (GEOS 3.14)", allow_module_level=True)

from shapely import LineString, box
from pytest import fixture

from mapboard.topology_manager.commands.unify import UnificationError
from mapboard.topology_manager.config import _topo_ctx, create_context
from mapboard.topology_manager.manager import TopologyManager
from mapboard.topology_manager.unify import IssueKind, UnifyOptions
from mapboard.topology_manager.unify.load import insert_rows

TOL = 0.1


@fixture(scope="module")
def mgr(empty_db):
    previous = _topo_ctx.get()
    ctx = create_context(
        empty_db,
        topo_schema="test_unify_topology",
        data_schema="test_unify_data",
        srid=32612,
        tolerance=TOL,
    )
    manager = TopologyManager(ctx)
    manager.create_tables()
    db = manager.db
    db.run_sql(
        """
        INSERT INTO {data_schema}.polygon_type (id, name) VALUES ('a', 'A'), ('b', 'B'), ('c', 'C');
        INSERT INTO {data_schema}.linework_type (id, name, topological)
          VALUES ('fault', 'Fault', true), ('fold-axis', 'Fold axis', false);
        """
    )
    yield manager
    _topo_ctx.set(previous)


def add_layer(mgr, name, topological):
    return mgr.db.run_query(
        """
        INSERT INTO {data_schema}.map_layer (name, topological) VALUES (:name, :topo)
        RETURNING id
        """,
        dict(name=name, topo=topological),
    ).scalar()


def add_source(mgr, name, polygons, lines=()):
    layer = add_layer(mgr, name, False)
    mgr.db.run_sql(
        """
        INSERT INTO {data_schema}.map_layer_polygon_type (map_layer, type)
          SELECT :layer, id FROM {data_schema}.polygon_type;
        INSERT INTO {data_schema}.map_layer_linework_type (map_layer, type)
          SELECT :layer, id FROM {data_schema}.linework_type;
        """,
        dict(layer=layer),
    )
    insert_rows(
        mgr.ctx,
        "polygon",
        (
            dict(type=t, map_layer=layer, priority=0, wkb=shapely.to_wkb(shapely.multipolygons([g])))
            for t, g in polygons
        ),
    )
    insert_rows(
        mgr.ctx,
        "linework",
        (
            dict(type=t, map_layer=layer, wkb=shapely.to_wkb(shapely.multilinestrings([g])))
            for t, g in lines
        ),
    )
    return layer


def faces(mgr, layer):
    rows = mgr.db.run_query(
        """
        SELECT unit_id, ST_Area(geometry) area
        FROM {topo_schema}.map_face WHERE map_layer = :layer ORDER BY unit_id
        """,
        dict(layer=layer),
    ).all()
    return [(r.unit_id, r.area) for r in rows]


def n_rows(mgr, table, layer):
    return mgr.db.run_query(
        f"SELECT count(*) FROM {{data_schema}}.{table} WHERE map_layer = :layer",
        dict(layer=layer),
    ).scalar()


class TestRoundTrip:
    def test_units_faults_and_folds(self, mgr):
        source = add_source(
            mgr,
            "source-1",
            [("a", box(0, 0, 100, 100)), ("b", box(100, 0, 200, 100))],
            [
                # Along the contact: replaces it.
                ("fault", LineString([(100, -10), (100, 110)])),
                # Inside unit a: a dangle in the topology.
                ("fault", LineString([(20, 20), (60, 60)])),
                # Not topological: left in the source layer.
                ("fold-axis", LineString([(120, 10), (180, 90)])),
            ],
        )
        target = add_layer(mgr, "target-1", True)
        report = mgr.unify(source, target, options=UnifyOptions(tolerance=TOL))

        assert faces(mgr, target) == [
            ("a", pytest.approx(10000)),
            ("b", pytest.approx(10000)),
        ]
        assert report.mismatch_area == pytest.approx(0, abs=1)
        kinds = report.issue_counts()
        assert IssueKind.TOPOLOGY_ERROR.value not in kinds
        assert IssueKind.IDENTITY_MISMATCH.value not in kinds

        types = mgr.db.run_query(
            "SELECT type, count(*) n FROM {data_schema}.linework WHERE map_layer = :layer GROUP BY type ORDER BY type",
            dict(layer=target),
        ).all()
        # The contact takes the fault's type; the outline is cut where it meets
        # the contact; the fault's ends beyond the map and the one inside unit a
        # are lines of their own.
        assert {(r.type, r.n) for r in types} == {("bounds", 2), ("fault", 4)}
        # One marker per cleaned polygon.
        assert n_rows(mgr, "polygon", target) == 2

        stored = mgr.db.run_query(
            "SELECT count(*) FROM {topo_schema}.unification_issue WHERE run = CAST(:run AS uuid)",
            dict(run=report.run),
        ).scalar()
        assert stored == len(report.issues)

    def test_overlap_and_same_unit_neighbours(self, mgr):
        source = add_source(
            mgr,
            "source-2",
            [
                ("a", box(0, 0, 100, 100)),
                ("a", box(100, 0, 200, 100)),
                # Drawn over both a polygons; smaller, so it keeps the overlap.
                ("b", box(80, 20, 120, 60)),
            ],
        )
        target = add_layer(mgr, "target-2", True)
        report = mgr.unify(source, target, options=UnifyOptions(tolerance=TOL))

        assert faces(mgr, target) == [
            ("a", pytest.approx(20000 - 1600)),
            ("b", pytest.approx(1600)),
        ]
        assert report.mismatch_area == pytest.approx(0, abs=1)
        assert report.issue_counts().get(IssueKind.OVERLAP.value) == 2

    def test_target_must_be_empty_unless_replaced(self, mgr):
        source = add_source(mgr, "source-3", [("c", box(0, 0, 50, 50))])
        target = add_layer(mgr, "target-3", True)

        report = mgr.unify(source, target, dry_run=True)
        assert report.counts["clean_polygons"] == 1
        assert n_rows(mgr, "linework", target) == 0

        mgr.unify(source, target)
        with pytest.raises(UnificationError):
            mgr.unify(source, target)
        mgr.unify(source, target, replace=True)
        assert faces(mgr, target) == [("c", pytest.approx(2500))]
        assert n_rows(mgr, "polygon", target) == 1
