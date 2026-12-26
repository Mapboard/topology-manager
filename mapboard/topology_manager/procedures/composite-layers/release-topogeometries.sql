/** Empty the topogeometries that composite faces are about to give up, unless a source
face shares them. */
SELECT count(topology.clearTopoGeom(c.topo))
FROM {topo_schema}.map_face c
WHERE c.map_layer = :composite_layer
  AND c.topo IS NOT NULL
  AND (
    c.source_id IS NULL
    OR c.source_id NOT IN (SELECT source_id FROM _composite_face)
    OR c.id IN (
      SELECT map_face FROM _composite_change
      WHERE whole OR remake
    )
  )
  AND NOT EXISTS (
    SELECT 1 FROM {topo_schema}.map_face o
    WHERE (o.topo).id = (c.topo).id
      AND o.id != c.id
  )
