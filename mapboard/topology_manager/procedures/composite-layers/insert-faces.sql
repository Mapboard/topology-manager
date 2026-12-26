INSERT INTO {topo_schema}.map_face (
  source_id,
  {face_identity_column},
  source_layer,
  map_layer,
  topo,
  geometry
)
SELECT
  s.id,
  s.{face_identity_column},
  s.map_layer,
  :composite_layer,
  CASE WHEN c.whole THEN s.topo ELSE c.topo END,
  CASE WHEN c.whole THEN s.geometry ELSE ST_Multi(topology.geometry(c.topo)) END
FROM _composite_change c
JOIN {topo_schema}.map_face s
  ON s.id = c.source_id
WHERE c.map_face IS NULL
RETURNING id
