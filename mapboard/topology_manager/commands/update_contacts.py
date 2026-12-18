from collections import Counter
from dataclasses import dataclass, field
from time import perf_counter

from rich.progress import Progress

from ..config import TopologyContext, get_context
from ..database import Database, get_database, sql
from ..utilities import console
from .clean_topology import clean_topology
from .edge_relations import rebuild_dirty_edge_relations
from macrostrat.utils import get_logger

count = sql("procedures/count-contact")
get_contacts = sql("procedures/get-contacts-to-update")
reset_errors = sql("procedures/reset-linework-errors")

log = get_logger(__name__)


@dataclass
class BoundaryUpdateResult:
    """What the boundaries stage did with the queued lines.

    A line the topology refuses keeps its `topology_error` and is left out of the
    topology (and so out of the faces) until it is retried with `fix_failed`.
    """

    # Queued lines this run tried to bring into the topology
    attempted: int = 0
    # Those the topology refused
    failed: int = 0
    # How many lines failed with each error message
    errors: Counter = field(default_factory=Counter)

    @property
    def updated(self) -> int:
        return self.attempted - self.failed

    @property
    def failed_fraction(self) -> float:
        return self.failed / self.attempted if self.attempted else 0.0

    def summary(self) -> str:
        msg = f"{self.failed} of {self.attempted} lines failed to enter the topology"
        if self.errors:
            err, n = self.errors.most_common(1)[0]
            msg += f" (most common error, {n} lines: {err})"
        return msg


def update_contacts(
    ctx: TopologyContext, fix_failed: bool = False
) -> BoundaryUpdateResult:
    """Bring queued lines into the topology.

    Returns how many lines were attempted and how many the topology refused.
    """
    db = ctx.database
    result = BoundaryUpdateResult()

    if fix_failed:
        db.run_sql(reset_errors)

    # Counted after resetting errors, so the progress bar covers retried lines
    nlines = db.run_query(count).scalar()

    if nlines == 0:
        console.print("No boundaries to update")

    res = db.run_query(get_contacts).all()
    remaining = len(res)
    if remaining == 0:
        return result

    with Progress() as progress:
        bar = progress.add_task("Updating lines", total=nlines)
        nops = 0
        batch_size = 1
        while remaining > 0:
            # if nops % 100 == 0:
            #    _clean_topology(db)

            t0 = perf_counter()
            rows = db.run_query(
                sql("procedures/update-contact"), {"n": batch_size}
            ).all()
            db.session.commit()
            t1 = perf_counter()
            nrows = len(rows)
            for row in rows:
                if row.err is not None:
                    result.failed += 1
                    result.errors[row.err] += 1
                    progress.console.print(
                        f"[dim]{row.id}[/dim]: [error]{row.err}[/error]"
                    )
            progress.update(bar, advance=nrows)
            if nrows == 0:
                # Nothing left that matches the queue (e.g. lines changed meanwhile)
                break
            remaining -= nrows
            result.attempted += nrows
            duration = t1 - t0
            log.info("Updated %s lines in %.2f seconds", nrows, duration)
            # Dynamically adjust batch size
            if duration < 1:
                batch_size = min(1000, batch_size * 10)
                progress.console.print(f"Batch size: {batch_size}")
                log.info("Speeding up, using batch size %s", batch_size)
            elif duration > 5:
                batch_size = max(1, batch_size // 10)
                progress.console.print(f"Batch size: {batch_size}")
                log.info("Slowing down, using batch size %s", batch_size)

            nops += 1

    # Face-based boundaries defer their edge-relation cache maintenance
    rebuild_dirty_edge_relations(ctx)

    if result.failed > 0:
        log.warning(result.summary())
        console.print(result.summary(), style="error")
    return result
