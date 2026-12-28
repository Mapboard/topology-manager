"""TopologyManager: a convenient object-oriented interface to the topology manager."""

from .config import TopologyContext
from .commands.update_topology import update
from .commands.update_contacts import (
    failed_boundaries,
    update_boundary_piece,
    update_contacts,
)
from .commands.clean_topology import clean_topology
from .commands.update_faces import update_faces
from .commands.update_composite_layers import update_composite_layers
from .commands.create_tables import create_tables
from .commands.check_setup import check_topology_setup
from .commands.edge_relations import rebuild_edge_relations, validate_edge_relations
from .commands.rebuild_layer_constraints import rebuild_layer_constraints
from .commands.live_update import live_update, topology_lock, topology_status


class TopologyManager:
    """Wraps a TopologyContext and exposes topology operations as methods,
    eliminating the need to pass ``ctx`` to every function call."""

    def __init__(self, ctx: TopologyContext):
        self._ctx = ctx

    # ------------------------------------------------------------------
    # Convenience accessors
    # ------------------------------------------------------------------

    @property
    def db(self):
        """The underlying Database instance."""
        return self._ctx.database

    @property
    def database(self):
        """Alias for :attr:`db` for backward compatibility."""
        return self._ctx.database

    @database.setter
    def database(self, value):
        """Allow replacing the underlying database (e.g. in tests)."""
        self._ctx.database = value

    @property
    def ctx(self) -> TopologyContext:
        """The underlying TopologyContext (for use with lower-level APIs)."""
        return self._ctx

    # ------------------------------------------------------------------
    # Commands
    # ------------------------------------------------------------------

    def update(self, **kwargs):
        """Run a full topology update (contacts → faces → clean → composite)."""
        update(self._ctx, **kwargs)

    def live_update(self, windows=(None,), **kwargs):
        """Bring the topology up to date in short, optionally windowed passes."""
        return live_update(self._ctx, windows, **kwargs)

    def status(self, window=None):
        """What is queued: lines waiting, lines refused, dirty faces."""
        return topology_status(self._ctx, window)

    def lock(self, *, wait: bool = False):
        """Context manager holding the topology for one writer."""
        return topology_lock(self._ctx, wait=wait)

    def unify(self, source_layer, target_layer, **kwargs):
        """Build a topological layer from a layer of polygons and typed lines
        (see `commands.unify.unify`). Needs `mapboard.topology-manager[unify]`."""
        from .commands.unify import unify

        return unify(self._ctx, source_layer, target_layer, **kwargs)

    def update_contacts(self, **kwargs):
        """Node pending boundary rows whole (see `update_contacts`)."""
        return update_contacts(self._ctx, **kwargs)

    def update_boundary_piece(self, row_id: int, piece, tolerance=None):
        """Node one piece of a boundary row's geometry into its topogeometry;
        returns the error text or None (see `update_boundary_piece`)."""
        return update_boundary_piece(self._ctx, row_id, piece, tolerance)

    def failed_boundaries(self, row_filter=None, filter_params=None):
        """Boundary rows whose whole-row noding failed, as (id, topology_error)."""
        return failed_boundaries(self._ctx, row_filter, filter_params)

    def update_faces(self, **kwargs):
        """Recalculate map faces."""
        update_faces(self._ctx, **kwargs)

    def clean_topology(self):
        """Remove empty topogeometries and unused primitives."""
        clean_topology(self._ctx)

    def update_composite_layers(self):
        """Rebuild all composite layers from their source layers."""
        update_composite_layers(self._ctx)

    def create_tables(self, *, check: bool = True):
        """Create the topology schema tables from SQL fixtures."""
        create_tables(self._ctx, check=check)

    def check_setup(self) -> list[str]:
        """Return any setup problems (missing identity column/functions, boundary table)."""
        return check_topology_setup(self._ctx)

    def validate_edge_relations(self):
        """Report drift between the cached __edge_relation table and its view."""
        return validate_edge_relations(self._ctx)

    def rebuild_edge_relations(self):
        """Rebuild the cached __edge_relation table (repair out-of-sync triggers)."""
        return rebuild_edge_relations(self._ctx)

    def rebuild_layer_constraints(self):
        """Rebuild constraints on topology layers"""
        return rebuild_layer_constraints(self._ctx)
