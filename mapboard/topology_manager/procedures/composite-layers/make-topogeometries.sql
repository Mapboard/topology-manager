UPDATE _composite_change c
SET topo = topology.createTopoGeom(
  :topo_name,
  3,
  {topo_schema}.__map_face_layer_id(),
  (SELECT array_agg(ARRAY[k.id, 3]) FROM unnest(c.kept) AS k(id))
)
WHERE c.remake
