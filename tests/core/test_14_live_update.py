"""Live updates: short passes, windowed, reporting as they go."""

from mapboard.topology_manager.commands.live_update import (
    LiveUpdater,
    live_update,
    topology_lock,
    topology_status,
)
from mapboard.topology_manager.test_helpers import (
    add_linework_type_to_layer,
    add_polygon_type_to_layer,
    create_composite_layer,
    create_map_layer,
    insert_line,
    insert_polygon,
    map_layer_id,
    n_faces,
    square,
    unfaced_primitives,
)

NEAR = (-5, -5, 5, 5)


class TestLiveUpdate:
    def test_window_is_solved_alone(self, mgr, db):
        layer = map_layer_id(db, "surficial")
        insert_line(db, square(2, (0, 0)), type="bedrock", map_layer=layer)
        insert_line(db, square(2, (100, 100)), type="bedrock", map_layer=layer)

        before = topology_status(mgr.ctx, NEAR)
        assert before.queued_lines == 2
        assert before.queued_in_window == 1
        assert not before.up_to_date

        status = live_update(mgr.ctx, [NEAR], notify=False)
        assert status.state == "idle"
        assert status.lines_added == 1
        # The far square is still waiting, and has no face yet
        assert status.queued_lines == 1
        assert status.queued_in_window == 0
        assert n_faces(db, map_layer=layer) == 1

    def test_rest_follows(self, mgr, db):
        layer = map_layer_id(db, "surficial")
        seen = []
        status = live_update(mgr.ctx, [NEAR, None], notify=False, on_status=seen.append)
        assert status.up_to_date
        assert status.lines_added == 1
        assert n_faces(db, map_layer=layer) == 2
        assert unfaced_primitives(db, layer) == []
        # Every pass reports, and the last word is that it is idle
        assert seen[-1].state == "idle"
        assert {"lines", "faces"} <= {s.state for s in seen}
        assert seen[-1].to_dict()["up_to_date"] is True

    def test_edit_in_window_updates_faces(self, mgr, db):
        """Splitting the near square is answered without touching the far one."""
        layer = map_layer_id(db, "surficial")
        insert_line(db, ((-1, 0), (1, 0)), type="bedrock", map_layer=layer)
        status = live_update(mgr.ctx, [NEAR], notify=False)
        assert status.up_to_date
        assert n_faces(db, map_layer=layer) == 3

    def test_passes_are_bounded(self, mgr, db):
        layer = map_layer_id(db, "surficial")
        for i in range(6):
            insert_line(
                db, square(1, (20 + 3 * i, 20)), type="bedrock", map_layer=layer
            )
        updater = LiveUpdater(mgr.ctx, notify=False, chunk=2)
        status = updater.update([None], max_passes=1)
        assert status.state == "stopped"
        assert status.lines_added == 2
        assert status.queued_lines == 4

        status = live_update(mgr.ctx, notify=False)
        assert status.up_to_date
        assert n_faces(db, map_layer=layer) == 9

    def test_stop_is_honoured(self, mgr, db):
        layer = map_layer_id(db, "surficial")
        insert_line(db, square(1, (60, 60)), type="bedrock", map_layer=layer)
        status = live_update(mgr.ctx, notify=False, should_stop=lambda: True)
        assert status.state == "stopped"
        assert status.queued_lines == 1


class TestWindowedFaces:
    """A window holds for faces as it does for lines: dirty faces outside it wait."""

    HERE = (995, 995, 1005, 1005)

    def test_dirty_faces_outside_the_window_wait(self, mgr, db):
        layer = create_map_layer(db, "live-windowed")
        add_linework_type_to_layer(db, layer, "bedrock")
        db.session.commit()
        insert_line(db, square(2, (1000, 1000)), type="bedrock", map_layer=layer)
        insert_line(db, square(2, (2000, 2000)), type="bedrock", map_layer=layer)
        divider = insert_line(
            db, ((1999, 2000), (2001, 2000)), type="bedrock", map_layer=layer
        )
        assert live_update(mgr.ctx, notify=False).up_to_date
        assert n_faces(db, map_layer=layer) == 3

        # Deleting a line queues no line, only the faces beside it. An inner
        # line, since the universal face belongs to every window. The split is
        # the edit in view.
        db.run_sql(
            "DELETE FROM {data_schema}.linework WHERE id = :id", dict(id=divider)
        )
        insert_line(db, ((999, 1000), (1001, 1000)), type="bedrock", map_layer=layer)
        db.session.commit()

        status = live_update(mgr.ctx, [self.HERE], notify=False)
        assert status.state == "idle"
        assert status.lines_added == 1
        # The near square is split; the far halves are stale and still queued
        assert n_faces(db, map_layer=layer) == 4
        assert status.dirty_faces > 0
        assert not status.up_to_date

    def test_the_rest_follows(self, mgr, db):
        layer = map_layer_id(db, "live-windowed")
        status = live_update(mgr.ctx, notify=False)
        assert status.up_to_date
        assert n_faces(db, map_layer=layer) == 3
        assert unfaced_primitives(db, layer) == []


class TestLiveCompositeLayers:
    """A live update with `composite_layers` keeps composites in step with their
    sources, including after an edit that only dirties faces."""

    def test_composite_follows_a_new_face(self, mgr, db):
        db.run_sql(
            "INSERT INTO {data_schema}.polygon_type (id) VALUES ('unit0') ON CONFLICT DO NOTHING"
        )
        source = create_map_layer(db, "live-source")
        add_linework_type_to_layer(db, source, "bedrock")
        add_polygon_type_to_layer(db, source, "unit0")
        # An empty layer on top, since a composite needs two sources
        overlay = create_map_layer(db, "live-overlay")
        composite = create_composite_layer(db, "live-composite", [source, overlay])
        db.session.commit()

        insert_line(db, square(2, (300, 300)), type="bedrock", map_layer=source)
        insert_polygon(db, square(0.5, (300, 300)), type="unit0", map_layer=source)
        seen = []
        status = live_update(
            mgr.ctx, notify=False, composite_layers=True, on_status=seen.append
        )
        assert status.up_to_date
        assert "composites" in {s.state for s in seen}
        assert n_faces(db, map_layer=source) == 1
        assert n_faces(db, map_layer=composite, source_layer=source) == 1

    def test_composite_follows_a_deleted_line(self, mgr, db):
        """Deleting a line queues no line, only dirty faces."""
        source = map_layer_id(db, "live-source")
        composite = map_layer_id(db, "live-composite")
        db.run_sql(
            "DELETE FROM {data_schema}.linework WHERE map_layer = :lyr",
            dict(lyr=source),
        )
        db.session.commit()
        seen = []
        status = live_update(
            mgr.ctx, notify=False, composite_layers=True, on_status=seen.append
        )
        assert status.up_to_date
        assert status.lines_added == 0
        assert "composites" in {s.state for s in seen}
        assert n_faces(db, map_layer=source) == 0
        assert n_faces(db, map_layer=composite, source_layer=source) == 0


def test_one_writer_at_a_time(base_mgr):
    with topology_lock(base_mgr.ctx) as first:
        assert first
        with topology_lock(base_mgr.ctx) as second:
            assert not second
    with topology_lock(base_mgr.ctx) as again:
        assert again
