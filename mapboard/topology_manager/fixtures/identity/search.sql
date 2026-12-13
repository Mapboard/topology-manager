/** Identity strategy: "search" (reference implementation)

Geologic mapping with polygon units. A face has no identity of its own; it is
*derived by searching another table* — the dominant `polygon_type` underneath the
face, area-weighted. Faces dissolve freely (gated only by contacts) and are
labeled afterward; `faces_are_joinable` is therefore a no-op.

The identity column (`unit_id`) is added by `create_tables` from the strategy's
declared column metadata; this file only installs the resolution functions.
*/

/*
Get the polygon-type identifier for a face, from the polygons that overlap it.

Evidence is ranked. A polygon's `priority` comes first (0 for a painted
polygon; higher for a marker, a small polygon placed to say "this face is
unit X"). Among markers the newest wins. Painted polygons are weighted by the
area they share with the face, so one that a new contact cuts across still
identifies both sides in proportion.

`priority` is optional: {polygon_priority} is the column when the polygon
table has one and a constant 0 otherwise (decided when this is installed).
*/
CREATE OR REPLACE FUNCTION {topo_schema}.identity_for_area(
  face geometry,
  _map_layer integer
  )
  RETURNS text AS $$
DECLARE result text;
BEGIN
-- Get polygons in requisite topology
WITH polygon AS (
SELECT
  p.id,
  p.type,
  {polygon_priority} priority,
  -- A polygon inside the face counts whole; one that crosses its boundary
  -- counts for the part inside.
  CASE
    WHEN ST_Contains(face, p.geometry) THEN p.geometry
    WHEN ST_IsValid(p.geometry) THEN ST_Intersection(face, p.geometry)
    ELSE ST_Intersection(face, ST_MakeValid(p.geometry))
  END geometry
FROM {data_schema}.polygon p
JOIN {data_schema}.map_layer ml
  ON p.map_layer = ml.id
JOIN {data_schema}.map_layer_polygon_type mlpt
  ON mlpt.type = p.type
 AND mlpt.map_layer = ml.id
JOIN {data_schema}.polygon_type pt
  ON pt.id = mlpt.type
WHERE ml.id = _map_layer
  AND coalesce(pt.topological, ml.topological)
  AND ST_Intersects(face, p.geometry)
),
evidence AS (
SELECT
  type,
  max(priority) priority,
  max(id) FILTER (WHERE priority > 0) newest_marker,
  ST_Area(ST_Union(geometry)) area
FROM polygon
GROUP BY type
)
SELECT
  type
INTO result
FROM evidence
-- Sharing only a boundary with the face is not evidence
WHERE area > 0
ORDER BY priority DESC, newest_marker DESC NULLS LAST, area DESC, type
LIMIT 1;

RETURN result;
END
$$ LANGUAGE plpgsql;

/** We can compute the face's identity by looking at the unit id of the relation */
CREATE OR REPLACE FUNCTION {topo_schema}.identity_for_face(face_id integer, map_layer integer)
  RETURNS text AS $$
SELECT
  unit_id
FROM {topo_schema}.relation r
JOIN {topo_schema}.map_face f
  ON (f.topo).id = r.topogeo_id
WHERE element_id = $1
  AND element_type = 3
  AND r.layer_id = {topo_schema}.__map_face_layer_id()
  AND f.map_layer = $2;
$$ LANGUAGE SQL IMMUTABLE;


/** Helper function that allows us to check whether two faces should be joined
on the basis of a shared identity.

This (search) strategy returns false: faces carry no intrinsic identity, so
whether two faces dissolve together is governed entirely by `layers_are_joinable`
(i.e. whether a contact separates them). See the join condition in
`get_adjacent_faces_core`, which combines the two with OR. */
CREATE OR REPLACE FUNCTION {topo_schema}.faces_are_joinable(
  f1 integer, f2 integer, _map_layer integer
) RETURNS boolean
AS $$
BEGIN
  RETURN false;
END;
$$ LANGUAGE plpgsql IMMUTABLE;

CREATE OR REPLACE FUNCTION {topo_schema}.map_face_is_identified(map_face {topo_schema}.map_face)
  RETURNS boolean AS $$
BEGIN
  RETURN map_face.unit_id IS NOT NULL AND map_face.unit_id != 'none';
END;
$$ LANGUAGE plpgsql IMMUTABLE;
