/** The lines the composite should hold: those of its members and of the layers they are
inside, each counted for the topmost member it bounds.

A line follows its edges, and an edge is covered when the faces on both of its sides
belong to members above the line's. Lines are divided where the topology already divides
them, so nothing is clipped. One that is all covered or all open is carried as drawn, and
so is one the topology doesn't hold (`covered` is null where it never will): those have no
geometry here, but their source's.

The parts of a divided line run the way it was drawn, which the side of a line's symbol
(a thrust's teeth) depends on. Edges can't say: they keep the direction of whatever line
was first noded there.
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
merged AS (
  SELECT
    d.id,
    d.covered,
    ST_LineMerge(ST_Collect(e.geom ORDER BY e.edge_id)) AS geometry
  FROM edges d
  JOIN cover c
    ON c.id = d.id
   AND c.any_covered
   AND NOT c.all_covered
  JOIN {topo_schema}.edge_data e
    ON e.edge_id = d.edge_id
  GROUP BY d.id, d.covered
),
divided AS (
  SELECT
    m.id,
    m.covered,
    ST_Multi(ST_Collect(
      CASE WHEN drawn.along < 0 THEN ST_Reverse(p.geom) ELSE p.geom END
      ORDER BY p.path
    )) AS geometry
  FROM merged m
  JOIN {boundary_table} s
    ON s.id = m.id
  CROSS JOIN LATERAL ST_Dump(m.geometry) p
  CROSS JOIN LATERAL (
    -- Which way the drawn line runs beside the part, at three places along it. A step of
    -- more than half the line is one across the start of a ring.
    SELECT sum(sign(step) * CASE WHEN abs(step) > 0.5 THEN -1 ELSE 1 END) AS along
    FROM (VALUES (0.25), (0.5), (0.75)) AS f(at)
    CROSS JOIN LATERAL (
      SELECT
        ST_LineLocatePoint(l.geom, ST_LineInterpolatePoint(p.geom, f.at + 0.01))
        - ST_LineLocatePoint(l.geom, ST_LineInterpolatePoint(p.geom, f.at - 0.01)) AS step
      FROM ST_Dump(s.geometry) l
      ORDER BY ST_Distance(l.geom, ST_LineInterpolatePoint(p.geom, f.at)), l.path
      LIMIT 1
    ) x
  ) drawn
  GROUP BY m.id, m.covered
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
