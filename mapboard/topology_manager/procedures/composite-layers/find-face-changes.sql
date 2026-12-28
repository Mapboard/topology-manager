/** Which composite faces differ from what they should be.

A whole face shares its source's topogeometry and copies its geometry. A partly covered
one has a topogeometry of its own, whose outline is only worked out again when it may
have moved. Its primitives can stay the same while their shape changes, but then either
an edge of the outline was written since the composite face was (`xmin`), or edges have
gone from it and it is shorter. In one transaction the two are the same age, which
counts as changed.
*/
INSERT INTO _composite_change (source_id, map_face, whole, kept, remake)
WITH current AS (
  SELECT
    t.source_id,
    t.whole,
    t.kept,
    c.id,
    c.xmin AS written,
    c.geometry,
    c.topo,
    (c.topo).id IS NOT DISTINCT FROM (s.topo).id AS shared,
    c.source_layer IS DISTINCT FROM s.map_layer
      OR c.{face_identity_column} IS DISTINCT FROM s.{face_identity_column}
      OR (t.whole AND c.geometry IS DISTINCT FROM s.geometry) AS differs
  FROM _composite_face t
  JOIN {topo_schema}.map_face s
    ON s.id = t.source_id
  LEFT JOIN {topo_schema}.map_face c
    ON c.source_id = t.source_id
   AND c.map_layer = :composite_layer
),
own AS MATERIALIZED (
  -- Partly covered faces that hold the right primitives already
  SELECT c.source_id, c.kept, c.written, ST_Perimeter(c.geometry) AS perimeter
  FROM current c
  WHERE NOT c.whole
    AND NOT c.shared
    AND c.kept = (
      SELECT array_agg(r.element_id ORDER BY r.element_id)
      FROM {topo_schema}.relation r
      WHERE r.topogeo_id = (c.topo).id
        AND r.layer_id = (c.topo).layer_id
        AND r.element_type = 3
    )
),
sides AS (
  SELECT o.source_id, e.edge_id
  FROM own o
  CROSS JOIN LATERAL unnest(o.kept) AS k(face_id)
  JOIN {topo_schema}.edge_data e ON e.left_face = k.face_id
  UNION ALL
  SELECT o.source_id, e.edge_id
  FROM own o
  CROSS JOIN LATERAL unnest(o.kept) AS k(face_id)
  JOIN {topo_schema}.edge_data e ON e.right_face = k.face_id
),
outline AS (
  SELECT source_id, edge_id
  FROM sides
  GROUP BY source_id, edge_id
  HAVING count(*) = 1
),
moved AS (
  SELECT o.source_id
  FROM own o
  JOIN outline l USING (source_id)
  JOIN {topo_schema}.edge_data e USING (edge_id)
  GROUP BY o.source_id
  HAVING bool_or(age(e.xmin) <= age(o.written))
    OR abs(sum(ST_Length(e.geom)) - min(o.perimeter))
       > 1e-9 * sum(ST_Length(e.geom))
)
SELECT
  c.source_id,
  c.id,
  c.whole,
  c.kept,
  NOT c.whole AND c.source_id NOT IN (SELECT source_id FROM own)
FROM current c
WHERE c.id IS NULL
   OR c.differs
   OR (c.whole AND NOT c.shared)
   OR (NOT c.whole AND c.source_id NOT IN (SELECT source_id FROM own))
   OR c.source_id IN (SELECT source_id FROM moved)
