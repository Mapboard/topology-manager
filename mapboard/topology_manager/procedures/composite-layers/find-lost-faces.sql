/** Composite faces whose source has nothing to show, or is no longer a member */
SELECT c.id
FROM {topo_schema}.map_face c
WHERE c.map_layer = :composite_layer
  AND (
    c.source_id IS NULL
    OR c.source_id NOT IN (SELECT source_id FROM _composite_face)
  )
