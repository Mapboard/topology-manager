"""Live topology updates: short passes, optionally windowed, reporting as they go.

`update` (commands/update_topology.py) is a batch job: every queued line, then
every dirty face, with a whole-topology clean on either side. That is the right
shape for a rebuild and the wrong one for editing, where a handful of lines
change and the map should follow within a second.

A live update runs in *passes*. A pass takes a chunk of queued lines, then the
dirty faces, and commits; the chunk size follows the time a pass takes, so each
pass stays short and can be reported and interrupted between. A *window* (an
envelope in the topology's SRID) restricts a pass to the lines and faces that
touch it, so the area someone is looking at is solved before the rest of a
backlog (`windows=[window, None]`) or instead of it (`windows=[window]`).

The queues are the ones the batch update uses, so the two are interchangeable:
a line is queued while its `geometry_hash` is null, a face while it is in
`dirty_face`. The whole-topology clean runs once, when the queue is empty.

After every pass a `TopologyStatus` goes to `on_status` and, with `notify`, to
the `topology_status` channel as JSON — the message a status display follows.
"""

from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from json import dumps
from time import perf_counter
from typing import Callable, Iterable, Optional, Sequence

from macrostrat.utils import get_logger

from ..config import TopologyContext
from .clean_topology import clean_topology
from .edge_relations import rebuild_dirty_edge_relations
from .update_composite_layers import update_composite_layers
from .update_faces.loop import FaceUpdateLoop
from .update_faces.models import DirtyFace
from .update_faces.persist import get_persister

log = get_logger(__name__)

STATUS_CHANNEL = "topology_status"

# (xmin, ymin, xmax, ymax) in the topology's SRID
Window = tuple[float, float, float, float]

# Passes aim to take between these many seconds; the chunk follows.
FAST_PASS = 0.25
SLOW_PASS = 1.0
MIN_CHUNK = 4
MAX_CHUNK = 256


@dataclass
class TopologyStatus:
    """Where a topology stands. One is sent after every pass of a live update."""

    data_schema: str
    topo_schema: str
    # idle | lines | faces | cleaning | composites | stopped | failed
    state: str = "idle"
    # Lines waiting to be added to the topology, and how many of them the
    # current window holds (equal when there is no window).
    queued_lines: int = 0
    queued_in_window: int = 0
    # Lines the topology refused; they wait for `fix_failed`.
    failed_lines: int = 0
    dirty_faces: int = 0
    window: Optional[Window] = None
    # Totals for the run so far
    passes: int = 0
    lines_added: int = 0
    lines_failed: int = 0
    faces_created: int = 0
    faces_updated: int = 0
    faces_deleted: int = 0
    # Seconds by step, for the run so far
    timings: dict[str, float] = field(default_factory=dict)
    error: Optional[str] = None
    updated_at: str = ""

    @property
    def up_to_date(self) -> bool:
        return self.queued_lines == 0 and self.dirty_faces == 0

    def to_dict(self) -> dict:
        data = asdict(self)
        data["up_to_date"] = self.up_to_date
        data["timings"] = {k: round(v, 3) for k, v in self.timings.items()}
        return data

    def to_json(self) -> str:
        return dumps(self.to_dict())


def _window_clause(window: Optional[Window], column: str) -> tuple[str, dict]:
    if window is None:
        return "true", {}
    x0, y0, x1, y1 = window
    return (
        f"{column} && ST_MakeEnvelope(:wx0, :wy0, :wx1, :wy1, :wsrid)",
        dict(wx0=x0, wy0=y0, wx1=x1, wy1=y1),
    )


def topology_status(
    ctx: TopologyContext, window: Optional[Window] = None, **fields
) -> TopologyStatus:
    """Count what is queued. Cheap enough to call between passes."""
    db = ctx.database
    clause, params = _window_clause(window, "l.geometry")
    row = db.run_query(
        f"""SELECT
              count(*) FILTER (WHERE l.topology_error IS NULL)::integer queued,
              count(*) FILTER (WHERE l.topology_error IS NULL AND {clause})::integer in_window,
              count(*) FILTER (WHERE l.topology_error IS NOT NULL)::integer failed
            FROM {{boundary_table}} l
            WHERE l.geometry_hash IS NULL
              AND {{topo_schema}}.get_topological_map_layer(l) IS NOT NULL""",
        {**params, "wsrid": ctx.srid},
    ).one()
    dirty = db.run_query(
        "SELECT count(*)::integer FROM {topo_schema}.dirty_face"
    ).scalar()
    return TopologyStatus(
        data_schema=ctx.data_schema,
        topo_schema=ctx.topo_schema,
        queued_lines=row.queued,
        queued_in_window=row.in_window,
        failed_lines=row.failed,
        dirty_faces=dirty or 0,
        window=window,
        updated_at=datetime.now(timezone.utc).isoformat(),
        **fields,
    )


def lock_key(ctx: TopologyContext) -> str:
    return f"mapboard-topology:{ctx.topo_schema}"


@contextmanager
def topology_lock(ctx: TopologyContext, *, wait: bool = False):
    """Hold the topology for one writer: a live update or a rebuild, not both.

    Two updates of one topology deadlock, so both take this advisory lock. It
    yields whether the lock was obtained; with `wait` it always is. The lock is
    held on a connection of its own, since the update commits as it goes.
    """
    conn = ctx.database.engine.connect()
    held = False
    try:
        fn = "pg_advisory_lock" if wait else "pg_try_advisory_lock"
        res = conn.exec_driver_sql(
            f"SELECT {fn}(hashtext(%(key)s))", dict(key=lock_key(ctx))
        ).scalar()
        # pg_advisory_lock returns void
        held = True if wait else bool(res)
        conn.commit()
        yield held
    finally:
        if held:
            conn.exec_driver_sql(
                "SELECT pg_advisory_unlock(hashtext(%(key)s))", dict(key=lock_key(ctx))
            )
            conn.commit()
        conn.close()


class LiveUpdater:
    """Runs a topology's queues down in short passes. See the module docstring."""

    def __init__(
        self,
        ctx: TopologyContext,
        *,
        on_status: Optional[Callable[[TopologyStatus], None]] = None,
        should_stop: Optional[Callable[[], bool]] = None,
        notify: bool = True,
        chunk: int = 16,
    ):
        self.ctx = ctx
        self.db = ctx.database
        self.on_status = on_status
        self.should_stop = should_stop or (lambda: False)
        self.notify = notify
        self.chunk = chunk
        self._totals: dict = {}
        self._faces_settled = False
        self._timings: dict[str, float] = {}

    # -- queue ------------------------------------------------------------------

    def _add_lines(self, window: Optional[Window], limit: int) -> tuple[int, int]:
        """Add up to `limit` queued lines to the topology: (added, failed).

        Newest first, so an edit is answered ahead of a backlog."""
        clause, params = _window_clause(window, "l.geometry")
        rows = self.db.run_query(
            f"""SELECT l.id, {{topo_schema}}.update_boundary_topo(l) err
                FROM {{boundary_table}} l
                WHERE {{topo_schema}}.get_topological_map_layer(l) IS NOT NULL
                  AND l.topology_error IS NULL
                  AND l.geometry_hash IS NULL
                  AND {clause}
                ORDER BY l.id DESC
                LIMIT :n""",
            {**params, "wsrid": self.ctx.srid, "n": limit},
        ).all()
        self.db.session.commit()
        failed = sum(1 for r in rows if r.err is not None)
        return len(rows) - failed, failed

    def _dirty_faces(self, window: Optional[Window] = None) -> list[DirtyFace]:
        # The universal face has no bounding box; it belongs to every window.
        clause, params = _window_clause(window, "f.mbr")
        rows = self.db.run_query(
            f"""SELECT df.id, df.map_layer
                FROM {{topo_schema}}.dirty_face df
                LEFT JOIN {{topo_schema}}.face f ON f.face_id = df.id
                WHERE df.id = 0 OR {clause}
                ORDER BY df.map_layer, df.id""",
            {**params, "wsrid": self.ctx.srid},
        ).all()
        return [DirtyFace(id=r.id, map_layer=r.map_layer) for r in rows]

    def _update_faces(
        self,
        window: Optional[Window],
        *,
        waiting: Optional[set[tuple[int, int]]] = None,
    ):
        """Settle the dirty faces of the window (and whatever they re-seed).

        The dirty faces outside the window stay queued. `waiting` names dirty
        faces, as (id, map_layer), that were left so on purpose: with it, every
        other dirty face is settled, in the window or not."""
        rebuild_dirty_edge_relations(self.ctx)
        seeds = self._dirty_faces(window)
        if waiting is not None:
            inside = {(s.id, s.map_layer) for s in seeds}
            seeds += [
                f
                for f in self._dirty_faces()
                if (f.id, f.map_layer) not in waiting
                and (f.id, f.map_layer) not in inside
            ]
        if len(seeds) == 0:
            return None
        loop = FaceUpdateLoop(
            self.db,
            get_persister(self.db, self.ctx.face_update_mode),
            batch_size=100,
            progress=False,
        )
        # The loop takes a layer's whole dirty set unless told to keep to the seeds
        stats = loop.run(seeds, seeds_only=window is not None)
        self.db.session.commit()
        return stats

    # -- reporting --------------------------------------------------------------

    def _time(self, step: str, since: float) -> float:
        now = perf_counter()
        self._timings[step] = self._timings.get(step, 0) + now - since
        return now

    def _report(self, state: str, window: Optional[Window], error: str = None):
        status = topology_status(
            self.ctx,
            window,
            state=state,
            error=error,
            timings=dict(self._timings),
            **self._totals,
        )
        if self.notify:
            self.db.run_query(
                "SELECT pg_notify(:channel, :payload)",
                dict(channel=STATUS_CHANNEL, payload=status.to_json()),
            ).all()
            self.db.session.commit()
        if self.on_status is not None:
            self.on_status(status)
        return status

    # -- passes -----------------------------------------------------------------

    def run_pass(self, window: Optional[Window] = None) -> TopologyStatus:
        """One pass: a chunk of queued lines, then the dirty faces."""
        t0 = start = perf_counter()
        self._report("lines", window)
        added, failed = self._add_lines(window, self.chunk)
        t0 = self._time("lines", t0)
        self._totals["lines_added"] += added
        self._totals["lines_failed"] += failed

        if added > 0:
            self._report("faces", window)
        stats = self._update_faces(window)
        self._time("faces", t0)
        if stats is not None:
            self._faces_settled = True
            self._totals["faces_created"] += stats.created
            self._totals["faces_updated"] += stats.updated
            self._totals["faces_deleted"] += stats.deleted
        self._totals["passes"] += 1

        elapsed = perf_counter() - start
        if elapsed < FAST_PASS:
            self.chunk = min(MAX_CHUNK, self.chunk * 2)
        elif elapsed > SLOW_PASS:
            self.chunk = max(MIN_CHUNK, self.chunk // 2)
        return self._report("lines", window)

    def update(
        self,
        windows: Sequence[Optional[Window]] = (None,),
        *,
        composite_layers: bool = False,
        clean: bool = True,
        max_passes: Optional[int] = None,
    ) -> TopologyStatus:
        """Run passes over each window in turn until its queue is empty.

        `windows=[w, None]` solves a window first and then everything else;
        `[w]` leaves the rest queued. Returns the final status.
        """
        self._totals = dict(
            passes=0,
            lines_added=0,
            lines_failed=0,
            faces_created=0,
            faces_updated=0,
            faces_deleted=0,
        )
        self._timings = {}
        # Whether any pass settled dirty faces, even with nothing to show for it:
        # a deleted line dirties its faces and queues no line.
        self._faces_settled = False
        window = windows[0] if windows else None
        try:
            for window in windows:
                waiting = None
                while True:
                    if self.should_stop():
                        return self._report("stopped", window)
                    status = self.run_pass(window)
                    in_window = len(self._dirty_faces(window))
                    if status.queued_in_window == 0 and in_window == 0:
                        break
                    # A pass that settles nothing would repeat forever
                    if waiting == (status.queued_in_window, in_window):
                        log.warning("Live update made no progress; leaving the rest")
                        break
                    waiting = (status.queued_in_window, in_window)
                    if max_passes is not None and status.passes >= max_passes:
                        return self._report("stopped", window)

            changed = self._totals["lines_added"] > 0
            if clean and changed:
                # Whole-topology work, so only once the editing has been answered
                self._report("cleaning", window)
                # A windowed run has left dirty faces outside its window; they
                # are still not this run's to settle after the clean.
                waiting = None
                if window is not None:
                    waiting = {(f.id, f.map_layer) for f in self._dirty_faces()}
                t0 = perf_counter()
                clean_topology(self.ctx)
                self.db.session.commit()
                t0 = self._time("clean", t0)
                # Healing edges can dirty the faces beside them
                if self._update_faces(window, waiting=waiting) is not None:
                    self._time("faces", t0)

            # Composites are derived from their sources' faces and lines, so any
            # change to those leaves them stale
            if composite_layers and (changed or self._faces_settled):
                self._report("composites", window)
                t0 = perf_counter()
                update_composite_layers(self.ctx)
                self.db.session.commit()
                self._time("composites", t0)
        except Exception as err:
            self.db.session.rollback()
            log.exception("Live topology update failed")
            self._report("failed", window, error=f"{type(err).__name__}: {err}")
            raise
        return self._report("idle", window)


def live_update(
    ctx: TopologyContext,
    windows: Iterable[Optional[Window]] = (None,),
    **kwargs,
) -> TopologyStatus:
    """Bring the topology up to date in short passes; see `LiveUpdater`."""
    update_kwargs = {
        k: kwargs.pop(k)
        for k in ("composite_layers", "clean", "max_passes")
        if k in kwargs
    }
    return LiveUpdater(ctx, **kwargs).update(list(windows), **update_kwargs)
