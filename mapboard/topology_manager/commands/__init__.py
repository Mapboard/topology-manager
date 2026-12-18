from .check_setup import assert_topology_setup, check_topology_setup
from .clean_topology import clean_topology
from .create_tables import create_tables
from .edge_relations import (
    rebuild_dirty_edge_relations,
    rebuild_edge_relations,
    validate_edge_relations,
)
from .update_contacts import BoundaryUpdateResult, update_contacts
from .update_faces import update_faces
from .update_topology import TopologyUpdateFailed, TopologyUpdateResult, update
