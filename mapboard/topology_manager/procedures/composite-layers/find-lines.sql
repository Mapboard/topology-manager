/** The lines the composite should hold: those of its members and of the layers they are
inside, each counted for the topmost member it bounds.

A line follows its edges, and an edge is covered when the faces on both of its sides
belong to members above the line's. Lines are divided where the topology already divides
them, so nothing is clipped. One that is all covered or all open is carried as drawn, and
so is one the topology doesn't hold (`covered` is null where it never will): those have no
geometry here, but their source's.
*/
INSERT INTO _composite_line (source_id, covered, geometry)
WITH line_layers AS (
  SELECT
    p.id,
    max(s.rank) AS rank,
    NOT {data_schema}.is_composite_layer(p.id) AS solved
  FROM unnest(CAST(:layers AS integer[])) WITH ORDINALITY AS s(id, rank)
  CROSS JOIN LATERAL {topo_schema}.parent_map_layers(s.id) AS p(id)
  GROUP BY p.id
),
lines AS (
  SELECT
    l.id,
    y.rank,
    l.source_id,
    l.covered,
    -- An edited line's edges are those it had, until it is solved
    l.geometry_hash IS NOT NULL AS noded,
    y.solved AND coalesce(t.topological, true) AS topological
  FROM {boundary_table} l
  JOIN line_layers y
    ON y.id = l.map_layer
  LEFT JOIN {data_schema}.linework_type t
    ON t.id = l.type
),
edges AS (
  SELECT
    l.id,
    r.edge_id,
    coalesce(a.rank, 0) > l.rank AND coalesce(b.rank, 0) > l.rank AS covered
  FROM lines l
  JOIN {topo_schema}.__edge_relation r
    ON r.line_id = l.id
  JOIN {topo_schema}.edge_data e
    ON e.edge_id = r.edge_id
  LEFT JOIN _composite_owner a
    ON a.element_id = e.left_face
  LEFT JOIN _composite_owner b
    ON b.element_id = e.right_face
  WHERE l.topological
    AND l.noded
),
cover AS (
  SELECT id, bool_and(covered) AS all_covered, bool_or(covered) AS any_covered
  FROM edges
  GROUP BY id
),
divided AS (
  SELECT
    d.id,
    d.covered,
    ST_Multi(ST_LineMerge(ST_Collect(e.geom ORDER BY e.edge_id))) AS geometry
  FROM edges d
  JOIN cover c
    ON c.id = d.id
   AND c.any_covered
   AND NOT c.all_covered
  JOIN {topo_schema}.edge_data e
    ON e.edge_id = d.edge_id
  GROUP BY d.id, d.covered
)
SELECT
  l.id,
  CASE
    WHEN d.id IS NOT NULL THEN d.covered
    WHEN l.topological THEN coalesce(c.all_covered, false)
    -- A member that is itself a composite has worked this out for its own lines
    WHEN l.source_id IS NOT NULL THEN l.covered
  END,
  d.geometry
FROM lines l
LEFT JOIN cover c
  ON c.id = l.id
LEFT JOIN divided d
  ON d.id = l.id
