/** The faces the composite should hold: each source face that owns any of its
primitives, with those it keeps. `whole` when it keeps them all. */
INSERT INTO _composite_face (source_id, kept, whole)
SELECT
  o.map_face,
  array_agg(o.element_id ORDER BY o.element_id),
  count(*) = (
    SELECT count(*)
    FROM {topo_schema}.map_face f
    JOIN {topo_schema}.relation r
      ON r.topogeo_id = (f.topo).id
     AND r.layer_id = (f.topo).layer_id
     AND r.element_type = 3
    WHERE f.id = o.map_face
  )
FROM _composite_owner o
GROUP BY o.map_face
