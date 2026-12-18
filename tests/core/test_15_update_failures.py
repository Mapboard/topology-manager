"""Lines the topology refuses are reported, and a rebuild does not discard the
map faces when too many lines are out of the topology."""

from contextlib import contextmanager

import pytest

from mapboard.topology_manager import TopologyUpdateFailed
from mapboard.topology_manager.test_helpers import insert_line, n_faces


@contextmanager
def refused_lines(db):
    """Make the topology refuse every line it is given.

    Points `toTopoGeom` at a topology layer that does not exist, which is how a
    restored canvas whose `topology.layer` rows don't match its data fails
    ("Layer 2 does not exist in topology 201").
    """
    fn = "{topo_schema}.boundary_layer_id()"
    original = db.run_query(f"SELECT pg_get_functiondef('{fn}'::regprocedure)").scalar()
    db.run_sql(
        f"CREATE OR REPLACE FUNCTION {fn} RETURNS integer AS $$ SELECT 999 $$ LANGUAGE SQL VOLATILE"
    )
    try:
        yield
    finally:
        db.session.connection().exec_driver_sql(original)
        db.session.commit()


def line_errors(db):
    return db.run_query(
        "SELECT id, topology_error FROM {data_schema}.linework "
        "WHERE topology_error IS NOT NULL ORDER BY id"
    ).all()


def n_dirty_faces(db):
    return db.run_query("SELECT count(*) FROM {topo_schema}.dirty_face").scalar()


class TestUpdateFailures:
    def test_setup(self, mgr, db):
        """A triangle and a unit: one face, nothing refused"""
        insert_line(db, ((0, 0), (5, 0)), type="bedrock", map_layer="bedrock")
        insert_line(db, ((5, 0), (3, 4), (0, 0)), type="bedrock", map_layer="bedrock")
        db.run_sql(
            "INSERT INTO {data_schema}.polygon (type, map_layer, geometry) "
            "SELECT 'upper-omkyk', id, 'SRID=32612;POLYGON((2 0.5, 3 0.5, 3 1, 2 0.5))' "
            "FROM {data_schema}.map_layer WHERE name = 'bedrock'"
        )
        result = mgr.update()
        assert result.lines_attempted == 2
        assert result.lines_failed == 0
        assert result.lines_total == 2
        assert result.lines_refused == 0
        assert result.ok
        assert result.faces is not None
        assert n_faces(db) == 1

    def test_failed_lines_are_reported(self, mgr, db):
        """An ordinary update reports refused lines but carries on"""
        # A line splitting the triangle
        insert_line(db, ((3, 4), (2.5, 0)), type="bedrock", map_layer="bedrock")
        with refused_lines(db):
            result = mgr.update()
        assert result.lines_attempted == 1
        assert result.lines_failed == 1
        assert result.boundaries.failed_fraction == 1
        (err,) = result.boundaries.errors
        assert "999" in err
        assert result.lines_total == 3
        assert result.lines_refused == 1
        assert not result.ok
        assert not result.faces_skipped

        errors = line_errors(db)
        assert len(errors) == 1
        assert "999" in errors[0].topology_error
        # The refused line is not in the topology, so the face is still whole
        assert n_faces(db) == 1

    def test_refused_lines_are_counted_later(self, mgr, db):
        """Lines refused by an earlier run still count, though not retried"""
        result = mgr.update()
        assert result.lines_attempted == 0
        assert result.lines_failed == 0
        assert result.lines_refused == 1

    def test_rebuild_keeps_faces(self, mgr, db):
        """A rebuild stops before discarding the faces when many lines fail"""
        n_dirty = n_dirty_faces(db)
        with refused_lines(db):
            with pytest.raises(TopologyUpdateFailed) as exc_info:
                mgr.update(reset=True, fix_failed=True)
        result = exc_info.value.result
        assert result.lines_attempted == 1
        assert result.lines_failed == 1
        assert result.lines_refused == 1
        assert result.faces_skipped
        assert result.faces is None
        assert "1 of 3 lines" in str(exc_info.value)

        # The map faces were kept, and no face was queued by a reset
        assert n_faces(db) == 1
        assert n_dirty_faces(db) == n_dirty

    def test_rebuild_with_earlier_failures(self, mgr, db):
        """Refused lines stop a rebuild even when this run retried none"""
        with pytest.raises(TopologyUpdateFailed):
            mgr.update(reset=True)
        assert n_faces(db) == 1

    def test_rebuild_within_threshold(self, mgr, db):
        """With a looser threshold the rebuild runs and reports the refused line"""
        result = mgr.update(reset=True, max_failed_fraction=0.5)
        assert result.lines_refused == 1
        assert not result.faces_skipped
        assert result.faces is not None
        assert n_faces(db) == 1

    def test_fixed_lines(self, mgr, db):
        """Retrying the refused line once the topology accepts it splits the face"""
        result = mgr.update(fix_failed=True)
        assert result.lines_attempted == 1
        assert result.lines_failed == 0
        assert result.lines_refused == 0
        assert result.ok
        assert line_errors(db) == []
        assert n_faces(db) == 2

    def test_rebuild_after_fix(self, mgr, db):
        result = mgr.update(reset=True)
        assert result.ok
        assert n_faces(db) == 2
