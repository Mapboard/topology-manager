/** Leave the lines the composite doesn't hold yet, once those it shouldn't are gone */
DELETE FROM _composite_line t
USING {boundary_table} s
WHERE s.id = t.source_id
  AND (
    ST_IsEmpty(s.geometry)
    OR EXISTS (
      SELECT 1
      FROM {boundary_table} c
      WHERE c.map_layer = :composite_layer
        AND c.source_id = t.source_id
        AND c.covered IS NOT DISTINCT FROM t.covered
    )
  )
