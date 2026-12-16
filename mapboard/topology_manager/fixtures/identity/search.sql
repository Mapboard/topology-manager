/** Identity strategy: "search" (reference implementation)

Geologic mapping with polygon units. A face has no identity of its own; it is
*derived by searching another table* — the dominant `polygon_type` underneath the
face, area-weighted. Faces dissolve freely (gated only by contacts) and are
labeled afterward; `faces_are_joinable` is therefore a no-op.

The identity column (`unit_id`) is added by `create_tables` from the strategy's
declared column metadata; this file only installs the resolution functions.
*/

/*
A face's identity is found in two steps, kept apart so the second can change
without touching the first:

1. `identity_evidence` gathers the facts: for each polygon type with polygons
   in the face, how much area they share with it and how they were placed.
2. `identity_from_evidence` is the policy: given those facts, which type the
   face takes. It reads no tables, so it can be tried with literal rows.

`identity_for_area` (what the rest of the library calls) only joins the two.
To change how evidence is weighed, replace `identity_from_evidence`; to give it
more to weigh, add a field to the `identity_evidence` type and fill it in.
*/

DROP TYPE IF EXISTS {topo_schema}.identity_evidence CASCADE;
/** What the polygons of one type say about a face. */
CREATE TYPE {topo_schema}.identity_evidence AS (
  type text,             -- the polygon type
  priority integer,      -- highest priority among its polygons in the face (0: painted)
  newest_marker integer, -- newest polygon id among those with priority > 0, if any
  area double precision  -- area its polygons share with the face (their union)
);

/*
The evidence for a face's identity: one row per polygon type with polygons that
share area with the face. Types the layer does not allow, and non-topological
ones, are left out. A polygon that only touches the face's boundary shares no
area with it and is not evidence.

`priority` is optional: {polygon_priority} is the column when the polygon
table has one and a constant 0 otherwise (decided when this is installed).
*/
CREATE OR REPLACE FUNCTION {topo_schema}.identity_evidence(
  face geometry,
  _map_layer integer
  )
  RETURNS SETOF {topo_schema}.identity_evidence AS $$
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
  type::text,
  max(priority)::integer priority,
  (max(id) FILTER (WHERE priority > 0))::integer newest_marker,
  ST_Area(ST_Union(geometry)) area
FROM polygon
GROUP BY type
)
SELECT type, priority, newest_marker, area
FROM evidence
WHERE area > 0;
$$ LANGUAGE SQL STABLE;

/*
The policy: which type a face takes, given the evidence for each.

A polygon's `priority` comes first (0 for a painted polygon; higher for a
marker, a small polygon placed to say "this face is unit X"), so a marker
outranks painted polygons whatever their area. Among markers the newest wins.
Painted polygons are weighted by the area they share with the face, so one
that a new contact cuts across still identifies both sides in proportion.
The type breaks ties, to keep the answer stable.

NULL when there is no evidence.
*/
CREATE OR REPLACE FUNCTION {topo_schema}.identity_from_evidence(
  evidence {topo_schema}.identity_evidence[]
  )
  RETURNS text AS $$
SELECT e.type
FROM unnest(evidence) e
ORDER BY e.priority DESC, e.newest_marker DESC NULLS LAST, e.area DESC, e.type
LIMIT 1;
$$ LANGUAGE SQL IMMUTABLE;

/* Get the polygon-type identifier for a face, from the polygons that overlap it. */
CREATE OR REPLACE FUNCTION {topo_schema}.identity_for_area(
  face geometry,
  _map_layer integer
  )
  RETURNS text AS $$
SELECT {topo_schema}.identity_from_evidence(array_agg(e))
FROM {topo_schema}.identity_evidence(face, _map_layer) e;
$$ LANGUAGE SQL STABLE;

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
`dissolve_component` (and `joinable_face_edges`) in 07-get-adjacent-faces.sql,
which combines the two with OR. */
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
