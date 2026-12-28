/** Composite lines that are not, or no longer, as they should be */
SELECT l.id
FROM {boundary_table} l
WHERE l.map_layer = :composite_layer
  AND l.id NOT IN (
    SELECT min(c.id)
    FROM {boundary_table} c
    JOIN {boundary_table} s
      ON s.id = c.source_id
     AND s.map_layer = c.source_layer
     AND s.type = c.type
    JOIN _composite_line t
      ON t.source_id = s.id
     AND t.covered IS NOT DISTINCT FROM c.covered
     AND coalesce(t.geometry, s.geometry) = c.geometry
    WHERE c.map_layer = :composite_layer
    GROUP BY c.source_id, c.covered
  )
