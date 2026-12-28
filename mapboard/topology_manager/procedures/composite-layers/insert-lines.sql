INSERT INTO {boundary_table} (
  map_layer, source_id, source_layer, type, geometry, geometry_hash, covered
)
SELECT
  :composite_layer,
  s.id,
  s.map_layer,
  s.type,
  coalesce(t.geometry, s.geometry),
  s.geometry_hash,
  t.covered
FROM _composite_line t
JOIN {boundary_table} s
  ON s.id = t.source_id
RETURNING id
