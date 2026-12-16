"""Live updates: short passes, windowed, reporting as they go."""

from mapboard.topology_manager.commands.live_update import (
    LiveUpdater,
    live_update,
    topology_lock,
    topology_status,
)
from mapboard.topology_manager.test_helpers import (
    insert_line,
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


def test_one_writer_at_a_time(base_mgr):
    with topology_lock(base_mgr.ctx) as first:
        assert first
        with topology_lock(base_mgr.ctx) as second:
            assert not second
    with topology_lock(base_mgr.ctx) as again:
        assert again
