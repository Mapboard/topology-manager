/* The lines of topological layers, and how many of them the topology refused
(`topology_error` set: they wait for `fix_failed`). */
SELECT
  count(*)::integer total,
  count(*) FILTER (WHERE l.topology_error IS NOT NULL)::integer refused
FROM {boundary_table} l
WHERE {topo_schema}.get_topological_map_layer(l) IS NOT null
