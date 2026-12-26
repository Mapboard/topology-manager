/** Who each face primitive belongs to in a composite: the topmost member layer with
an identified face over it. All layers share one topology, so this is a lookup; nothing
is overlaid. Ranks count from 1, the bottom member. */
INSERT INTO _composite_owner (element_id, map_face, rank)
SELECT DISTINCT ON (r.element_id)
  r.element_id,
  f.id,
  s.rank
FROM unnest(CAST(:layers AS integer[])) WITH ORDINALITY AS s(id, rank)
JOIN {topo_schema}.map_face f
  ON f.map_layer = s.id
JOIN {topo_schema}.relation r
  ON r.topogeo_id = (f.topo).id
 AND r.layer_id = (f.topo).layer_id
 AND r.element_type = 3
WHERE {topo_schema}.map_face_is_identified(f)
ORDER BY r.element_id, s.rank DESC, f.id DESC
