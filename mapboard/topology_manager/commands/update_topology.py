from dataclasses import dataclass
from time import perf_counter
from typing import Optional

from macrostrat.utils import get_logger

from ..config import FaceUpdateMode, TopologyContext, get_context
from ..database import sql
from ..utilities import console, print_step
from .clean_topology import clean_topology
from .update_contacts import BoundaryUpdateResult, update_contacts
from .update_faces import update_faces
from .update_faces.models import FaceUpdateStats
from .update_composite_layers import update_composite_layers

verbose = True

log = get_logger(__name__)

# With `reset`, the map faces are rebuilt only when at most this fraction of the
# topological lines are refused by the topology.
DEFAULT_MAX_FAILED_FRACTION = 0.1


@dataclass
class TopologyUpdateResult:
    """The outcome of `update`.

    `lines_failed` counts the lines this run tried and the topology refused;
    `lines_refused` counts every line of a topological layer that is out of the
    topology because of an error, including ones refused by earlier runs (they
    are retried only with `fix_failed`).
    """

    boundaries: Optional[BoundaryUpdateResult] = None
    faces: Optional[FaceUpdateStats] = None
    # Lines of topological layers, and those currently refused (`topology_error`)
    lines_total: int = 0
    lines_refused: int = 0
    # The faces stage was skipped because too many lines were refused
    faces_skipped: bool = False

    @property
    def lines_attempted(self) -> int:
        return self.boundaries.attempted if self.boundaries else 0

    @property
    def lines_failed(self) -> int:
        return self.boundaries.failed if self.boundaries else 0

    @property
    def refused_fraction(self) -> float:
        return self.lines_refused / self.lines_total if self.lines_total else 0.0

    @property
    def ok(self) -> bool:
        """True when no line failed in this run and none is refused."""
        return self.lines_failed == 0 and self.lines_refused == 0

    def summary(self) -> str:
        parts = []
        if self.boundaries is not None:
            parts.append(self.boundaries.summary())
        parts.append(
            f"{self.lines_refused} of {self.lines_total} lines are out of the topology"
        )
        return "; ".join(parts)


class TopologyUpdateFailed(RuntimeError):
    """An update stopped because too many lines failed to enter the topology.

    Raised before the faces stage, so the existing map faces are kept; dirty
    faces stay queued. `result` holds the counts.
    """

    def __init__(self, message: str, result: TopologyUpdateResult):
        super().__init__(message)
        self.result = result


def update(
    ctx: TopologyContext = None,
    *,
    reset: bool = False,
    fill_holes: bool = False,
    fix_failed: bool = False,
    incremental: bool = False,
    composite_layers: bool = False,
    boundaries: bool = True,
    faces: bool = True,
    face_update_mode: Optional[FaceUpdateMode] = None,
    max_failed_fraction: Optional[float] = DEFAULT_MAX_FAILED_FRACTION,
) -> TopologyUpdateResult:
    """Update the topology, returning what happened to the queued lines and faces.

    `face_update_mode` overrides the context's setting for this run (see
    `FaceUpdateMode`: move primitives between faces, or replace faces).

    Lines the topology refuses are counted in the result (`lines_failed`,
    `lines_refused`) and logged. With `reset`, which discards every map face
    and rebuilds them, the update stops before the faces stage and raises
    `TopologyUpdateFailed` when more than `max_failed_fraction` of the lines of
    topological layers are refused (by this run or an earlier one): faces rebuilt
    from a topology missing that many lines would be wrong, and the faces there
    are now would be gone. `max_failed_fraction=None` turns the check off. Without
    `reset` nothing is discarded, so failures are only reported.
    """
    if ctx is None:
        ctx = get_context()

    result = TopologyUpdateResult()

    t_init = perf_counter()
    t_start = t_init

    if boundaries:
        console.print("Updating boundaries", style="header")
        result.boundaries = update_contacts(ctx, fix_failed=fix_failed)
        t1 = perf_counter()
        print_step("Update boundaries", t1 - t_start)
        t_start = t1

    _count_refused_lines(ctx, result)

    if result.boundaries is not None and result.boundaries.updated > 0:
        console.print("Cleaning topology (pre-faces)", style="header")
        clean_topology(ctx)
        t2 = perf_counter()
        print_step("Clean topology (pre-faces)", t2 - t_start)
        t_start = t2

    if (
        faces
        and reset
        and max_failed_fraction is not None
        and result.lines_refused > max_failed_fraction * result.lines_total
    ):
        result.faces_skipped = True
        message = (
            f"Not rebuilding map faces: {result.summary()}, more than "
            f"{max_failed_fraction:.0%}. The existing map faces were kept."
        )
        log.error(message)
        console.print(message, style="error")
        raise TopologyUpdateFailed(message, result)

    if faces:
        console.print("Updating faces", style="header")
        result.faces = update_faces(
            ctx,
            reset=reset,
            fill_holes=fill_holes,
            incremental=incremental,
            face_update_mode=face_update_mode,
        )
        t3 = perf_counter()
        print_step("Update faces", t3 - t_start)
        t_start = t3

    if boundaries or faces:
        console.print("Cleaning topology", style="header")
        clean_topology(ctx)
        t4 = perf_counter()
        print_step("Clean topology", t4 - t_start)
        t_start = t4

    if composite_layers:
        console.print("Updating composite layers", style="header")
        update_composite_layers(ctx)
        t5 = perf_counter()
        print_step("Update composite layers", t5 - t_start)

    print_step("Total", perf_counter() - t_init)

    if result.lines_refused > 0:
        message = f"Topology updated with errors: {result.summary()}"
        log.warning(message)
        console.print(message, style="error")
    return result


def _count_refused_lines(ctx: TopologyContext, result: TopologyUpdateResult):
    row = ctx.database.run_query(sql("procedures/count-boundary-errors")).one()
    result.lines_total = row.total
    result.lines_refused = row.refused
