UPDATE {topo_schema}.map_face f
SET
  source_layer = s.map_layer,
  {face_identity_column} = s.{face_identity_column},
  topo = CASE WHEN c.whole THEN s.topo ELSE coalesce(c.topo, f.topo) END,
  geometry = CASE
    WHEN c.whole THEN s.geometry
    ELSE ST_Multi(topology.geometry(coalesce(c.topo, f.topo)))
  END
FROM _composite_change c
JOIN {topo_schema}.map_face s
  ON s.id = c.source_id
WHERE f.id = c.map_face
RETURNING f.id
