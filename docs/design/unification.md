# Design note: unification (building an editable topology from an existing map)

**Status:** built in shapely (2026-12-18); an SQL version is the next step.
**Goal:** a library entry point that turns an existing map's polygons and lines into
linework and identity evidence in a topological layer, so that the normal `update`
rebuilds the map's faces and the map can then be edited like any other. This is the
"import/seed entry point" that `identity-strategy.md` lists as out of scope, and it
is the piece that lets the library stand on its own for anyone holding a published
map, not only for maps drawn in Mapboard.

## Background

The library goes from lines to faces: contacts bound faces, and each face takes its
identity from the evidence under it (`search`) or from the face itself (`direct`).
Published maps (Macrostrat sources, GeMS databases, shapefiles, CDR extractions)
come the other way round. They have polygons as the main geometry, which are:

- not noded: neighbours don't share vertices, so they overlap or leave gaps;
- often cut along unit-internal edges (map sheets, tiles, digitizing sessions);
- accompanied by lines that may be missing, faults only, or offset from the polygon
  edges.

Prior art:

- `Mapboard/macrostrat-mapboard-export` (2020, `ogr2ogr` SQL against Macrostrat's
  burwell): unions polygon boundaries into "Contact" lines, adds the source's lines,
  and reduces each polygon to a small buffered label. This is the recipe below, done
  without cleaning, deduplication or checks.
- The platform's CDR importer (`mapboard cdr create`) inserts extracted polygons as
  non-topological fills and stops there.
- Macrostrat's `map-topology` runs this library with a `direct` strategy over
  `map_area` (map footprints and compilations). That is areal boundaries with held
  identity, a different problem: it never produces editable linework.

## Definition

Unification takes a **source layer** (polygons with a unit type, optionally lines
with a line type) and writes a **target layer** (topological, editable) that holds:

- linework: the boundaries between different units, the source's topological lines,
  and the map's outer edge;
- identity evidence: what the target layer's identity strategy needs to name each face.

**Acceptance (the round trip):** after `update`, the target layer's `map_face`
reproduces the source polygons for each unit within tolerance, except for the places
listed in the report. The round trip is the test, both in the suite and on real maps.

The output is ordinary linework plus evidence. Any engine that solves the library's
model (the PostGIS reference, the bench's Python/SpatiaLite and Swift engines) builds
the same faces from it, so unification itself can stay PostGIS-only: the parity suite
already covers solving.

### Non-goals

- Keeping the target linked to its source. Unification runs once; after that the
  target is edited and the source is a reference. (Continuous derivation is what
  composite layers, `composited_from`, are for.)
- Reading external formats. Hosts load the source layer (Macrostrat, GeMS, CDR,
  shapefiles); the library starts from its own data tables.
- Deciding which lines are topological. That is the host's vocabulary, expressed as it
  is today through `linework_type.topological` and the layer's allowed types.
- Areal-boundary topologies (`boundary_table = map_area`). Unification targets
  linework boundaries; the `direct` strategy only enters through the seed hook below.

## Implementation (2026-12-18)

The geometry runs in **shapely** (2.2, GEOS 3.14) for now: `unify/engine.py` is pure
shapely and knows nothing about the database; `unify/load.py` reads the source layer and
writes the results; `commands/unify.py` runs the whole thing. An **SQL version is the
next step** (below): the stages map onto PostGIS 3.6 functions one for one, and the
engine's tests are written to be run against both.

Shapely is an extra (`mapboard.topology-manager[unify]`: `shapely>=2.2`, Python ≥ 3.11),
imported lazily, so the core library keeps its dependencies. The stages run in memory,
not over working tables: a 500-polygon map takes under 2 s of geometry, so resuming
stage by stage isn't needed yet.

Tried on Macrostrat's Swansea Copper map (`arizona-swanseacopper`: 528 polygons, 791
lines, 79 units) through the platform's `mapboard macrostrat import`: 529 faces, which
match the cleaned coverage except over 0.006% of its area; 10 s in all, half of it
solving. Two lessons are now in the design: the frame must stay (stage 3), and the
derived lines must run from junction to junction across kinds (stage 2), or the
topology splits the long outline at every contact (50 s per pass instead of 5).

## Interface

```python
report = manager.unify(
    source_layer,            # map_layer id or name holding the polygons (and, by default, lines)
    target_layer,            # editable topological map_layer; must be empty unless replace=True
    lines_layer=None,        # where the typed lines are, if not the source layer
    options=UnifyOptions(tolerance=...),
    replace=False,           # clear the target layer's features first
    dry_run=False,           # run the geometry and report, write nothing
    solve=True,              # run the normal update afterwards
)
```

CLI: `topo unify --source <layer> --target <layer> [--lines <layer>] [--gap-width]
[--conflation-tolerance] [--seed marker|painted] [--replace] [--dry-run]`.

`UnifyOptions` (all distances in the topology's units; defaults follow the tolerance):

| Option | Meaning | Default |
|---|---|---|
| `tolerance` | the topology's tolerance | required |
| `gap_width` | coverage cleaning's maximum gap width | 10 × tolerance |
| `conflation_tolerance` | how far a typed line may be from the frame it gives its type to | tolerance |
| `near_miss_distance` | typed lines running this close to the frame, but farther than the above, are reported | 10 × tolerance |
| `report_area` | overlaps and gaps smaller than this aren't reported | (10 × tolerance)² |
| `marker_radius` | largest marker radius | 10 × tolerance |
| `seed` | `marker` or `painted` | `marker` |
| `boundary_type` | line type for derived boundaries | `contact` |
| `outline_type` | line type for the map's outer edge | `bounds` |

Overlaps go to the higher `priority`, then the smaller polygon (so inliers survive): the
input is sorted that way and cleaned with `merge_strategy="min_index"`.

Inputs are read from the data tables the library already manages: `polygon` rows of
the source layer whose type is topological (`coalesce(polygon_type.topological, true)`)
and topological `linework` rows of the lines layer. Unification adds every type it
writes to the target layer's `map_layer_*_type` (creating the boundary and outline
types if missing).

`UnifyReport` holds counts and timings per stage, the issue list (also stored, below),
the mismatch area and the run id.

### Identity seeding: a strategy hook

`IdentityStrategy` has one optional member:

```python
seed: Callable[[TopologyContext, Sequence[Seed], int], None] | None = None
# seed(ctx, seeds, target_layer): give the target layer's faces their identity, from
# one Seed(type, geometry, priority, source_id) per cleaned polygon.
```

- `search` (reference): writes the seeds as `polygon` rows of the target layer. A
  **marker** (the default) is a small polygon at the centre of the polygon's largest
  inscribed circle (`maximum_inscribed_circle`), `priority` 1, its radius at most half
  the circle's and `marker_radius`, so it never reaches the face's outline. A
  **painted** seed is the cleaned polygon itself, `priority` 0, weighted by area.
  Seeds come smallest polygon first: the strategy prefers the newest marker, so a face
  that holds several (where a boundary was lost) takes the largest polygon's unit.
- `direct`: writes the identity onto whatever it holds identity on. Not needed now;
  the hook is what keeps the design from being search-only.

A strategy without `seed` cannot be unified into (`unify` raises before doing any work).

## Stages

Stages 1–4 are geometry only (shapely today, SQL next); 5–6 touch the topology. The
writing part of the run takes `topology_lock`, like a batch update. If the SQL version
needs to resume large maps, each stage's output becomes a working table in the topo
schema (`__unify_polygon`, `__unify_line`, …).

### 1. Clean the polygons into a coverage

- `ST_MakeValid`, explode to single polygons, drop empties. No reprojection: the host
  loads the source in the topology's SRID.
- **Overlaps**: give each overlapping area to one polygon by `overlap_policy`. Our
  policy is about identity (`priority`, then the smaller polygon, so inliers and
  veneers survive), which plain geometric merging doesn't know about.
- **Gaps**: gaps under `sliver_area` join the neighbour with the longest shared edge.
  Larger gaps stay empty; their faces come out unidentified and are reported.
- Result: `__unify_polygon` (cleaned geometry, unit type, source polygon ids).

**Shapely now, SQL next.** Shapely 2.2 has GEOS 3.14's coverage cleaning,
`shapely.coverage_clean(…, merge_strategy="min_index")`, with GEOS 3.14.1 in its wheels;
the engine uses it. PostGIS 3.6 has the same operation as a window function, so the SQL
version of this stage is one query, the overlap policy being the window's `ORDER BY`:

```sql
SELECT id, type,
  ST_CoverageClean(geometry, :gap_width, :tolerance, 'MERGE_MIN_INDEX')
    OVER (ORDER BY priority DESC, ST_Area(geometry) ASC) AS geometry
FROM __unify_input;
```

Tried on `postgis/postgis:15-3.6-alpine` (Postgres 15, PostGIS 3.6.4, GEOS 3.14.1):
reversing the `ORDER BY` moves the overlap to the other polygon, and an enclosed
0.05-wide gap is merged with `gapMaximumWidth` 0.1. Tiger's clusters run PostGIS 3.3,
so the SQL version waits for the custom image (below, and the Workbench's PostGIS
upgrade note). Once it exists, `unify` picks SQL when the database has
`ST_CoverageClean` with GEOS ≥ 3.14 and shapely otherwise; the two must give the same
coverage on the same input, which the tests compare.

Either way:

- Gaps are filled only when **enclosed**. A sliver open to the outside (along the map's
  edge, or into a large empty area) is not a gap to GEOS and stays open. The library
  finds those itself in SQL (thin parts of the difference between the coverage and its
  outline closed by the gap width) and merges or reports them.
- Snapping uses the topology tolerance rather than GEOS's automatic distance, so
  cleaning and solving agree.
- Users reported trouble with narrow polygons and the gap/snapping parameters in
  PostGIS's wrapper in autumn 2025 (postgis-users; GEOS itself was said to be right).
  Cover narrow polygons in the tests, on both paths.

### PostGIS requirements

| | Core library | `unify`, shapely (now) | `unify`, SQL (next) |
|---|---|---|---|
| PostGIS | as today (3.3 in production) | as today | ≥ 3.6 |
| GEOS (server) | as today | as today | ≥ 3.14 |
| Client | — | `shapely>=2.2`, Python ≥ 3.11 | — |

The custom image for Tiger, tried as a spike (2026-12-17), on Crunchy's
`ubi8-15.8-3.3-2` base with a database created by that image:

- **Build PostGIS from source against the cluster's exact Postgres minor.** PGDG's
  prebuilt `postgis36_15` is built against 15.20 and fails to load on 15.8
  (`undefined symbol: heap_datum_check`). Built from the 3.6.4 source against PGDG's
  `postgresql15-devel-15.8`, with PGDG's `geos314`, `proj96` and `SFCGAL` 1.5 and
  Crunchy's own GDAL 3.8, it loads. The build is the h3 pattern (Rocky 8 stage, files
  copied into the Crunchy image); the Postgres binaries, Patroni and pgBackRest stay
  Crunchy's, which is what keeps the operator compatible. A later Postgres minor bump
  means rebuilding PostGIS with it.
- Build quirks: SFCGAL 1.5 ships no `sfcgal-config` (a small pkg-config shim does),
  PROJ is in `/usr/proj96/lib64` (link it as `lib`), and `with_llvm=no` (no clang;
  only JIT bitcode is lost). The runtime adds `geos314`, `proj96` and `SFCGAL-libs`
  1.5 (replacing Crunchy's 1.4).
- **The image swap alone is safe.** On the old catalog every PostGIS function, the
  topology, raster and SFCGAL worked, and reverting the image is still possible.
- **The extension upgrade (`SELECT postgis_extensions_upgrade()`) needs a repair
  step.** PostGIS 3.6 widens `topogeometry.id` to `bigint`, and existing TopoGeometry
  values then read as garbage (`Invalid TopoGeometries (unknown type 0)`). Running
  `topology.FixCorruptTopoGeometryColumn(schema_name, table_name, feature_column)` for
  every row of `topology.layer` rewrites them; afterwards every value read correctly
  and `ValidateTopology` found no errors (PostGIS trac #6016). TopoGeometries held
  indirectly (arrays, composite fields, materialized views) are only warned about, not
  rewritten. After the upgrade there is no going back to the old image except by a
  restore, and every clone or restore of an upgraded cluster needs the new image.
- Stay on UBI 8: moving the same data directory to a UBI 9 image changes glibc, and
  with it text collation, which means reindexing.
- **It also sets up the Postgres 18 upgrade.** PGO's `PGUpgrade` refuses PostGIS
  clusters only because its upgrade image has no PostGIS libraries; an upgrade image
  with PostGIS added for both versions (`PGUpgrade.spec.image`) is the known workaround
  (CrunchyData/postgres-operator#3572). Tried with PGDG packages: `pg_upgrade` 15 → 18
  with PostGIS 3.6.4 on both sides is clean (no `update_extensions.sql`, TopoGeometries
  read as before); with 3.3 → 3.6 it also completes, but the extension update and the
  TopoGeometry repair then fall inside the upgrade window. Keep this image's PostGIS no
  newer than the Postgres 18 image's.

### 2. Derive the boundaries

- From the clean coverage, take each edge shared by two polygons of **different**
  units, and each edge on the coverage's outer edge. Edges between two polygons of the
  same unit are dropped here, before anything reaches the topology.
- Node and merge the whole network at once (`line_merge` over the union of the units'
  boundaries), so every line runs from junction to junction, and only then tell
  boundaries (a unit on both sides) from outline. Merging each kind apart leaves the
  outline as one ring that every contact meeting it splits, edge by edge, in the
  topology: on Swansea Copper that made the boundary pass ten times slower.
- Result: the **frame** (geometry, `boundary_type` or `outline_type`). It closes every
  cleaned polygon by construction.

Dropping same-unit edges before loading avoids trimming lines out of a built topology
afterwards, which is fragile: trimmed ends can stop short of their node by more than
the tolerance and open a ring (the platform's erase bug, Findings log 2026-12-17).

### 3. Merge in the typed lines

The frame stays; typed lines give it their type. For each topological line in the lines
layer (non-topological lines are left out and stay where the host put them):

- **Along the frame** (within `conflation_tolerance`, default the tolerance, for at
  least a few tolerances' length): that stretch of frame takes the line's type, keeping
  the frame's geometry. Where several types follow it, a type other than the boundary
  type wins (a fault over a contact).
- **Near but too far** (within `near_miss_distance`): left as its own line and reported
  (`line_near_miss`), because a line and the frame a little apart make sliver faces.
- **Away from the frame**: kept as is (a fault inside a unit is a dangle; one crossing
  a unit splits it into two faces of the same unit, which is correct). Where it was cut
  away from the frame, its end is joined to the frame by a short connector
  (`line_snapped` when longer than the tolerance).

The first design had typed lines *replace* the boundary stretches they followed. On a
real map that fails: Macrostrat's lines trace the polygon edges well but stop metres
short of junctions, so replacing opened most rings and the faces merged across units
(90% of the area wrong on Swansea Copper). Keeping the frame closes every face by
construction; the typed lines only ever add types and dangles.

### 4. Seed identity

Call `identity_strategy.seed(ctx, seeds, target_layer)` (the hook above).

### 5. Load and solve

- Insert the lines into `linework` in the target layer, in batches, then run the
  normal `update` (contacts, clean, faces). On Swansea Copper (1,400 lines) that is 5 s
  of boundaries and 5 s of faces, so the bulk path below can wait for a state map.
- `toTopoGeom` per line is the known cost (`update_boundary_topo`). Measure against a
  large state map early. If it is too slow, a bulk path: add every line with
  `TopoGeo_AddLinestring`, then build each line's topogeometry from the edges it
  covers, and mark every face dirty once. That path must leave the same state as the
  per-line one (geometry hashes, `__edge_relation`, `dirty_face`), which the tests
  check by comparing the two on the same input.
- Edge-relation triggers stay on unless the bulk path disables them; if it does, it
  rebuilds the cache (`rebuild_edge_relations`) before the face pass, as `AGENTS.md`
  requires.

### 6. Check and report

- Lines the topology refused (`topology_error`) become issues.
- Compare the solved faces with the clean coverage for each unit: symmetric-difference
  area, and the faces responsible (`unidentified_face`, `identity_mismatch`).
- Write every issue to `{topo_schema}.unification_issue`:

  | Column | |
  |---|---|
  | `id`, `run` | the issue and the unification run it belongs to |
  | `map_layer` | target layer |
  | `kind` | `overlap`, `gap`, `polygon_dropped`, `line_snapped`, `line_near_miss`, `topology_error`, `unidentified_face`, `identity_mismatch` |
  | `geometry` | where it is, in the layer's SRID |
  | `source_ids` | the source polygons or lines involved |
  | `detail` | jsonb (areas, distances, the types in conflict) |

  Hosts show it on the map so someone can fix each issue by hand; fixing is ordinary
  editing, after which the issue can be cleared.

## Tests

`tests/unify/test_engine.py` tests the geometry alone (no database): cleaning
(overlaps by priority and size, enclosed and open gaps, same-unit neighbours, dropped
slivers), lines (a fault along a contact, along part of one, stopping short of a
junction, inside a unit, offset beyond and within `conflation_tolerance`), seeds, and
the face comparison. `tests/unify/test_round_trip.py` runs the whole command on the
test database: units, faults and a non-topological fold axis; an overlap and same-unit
neighbours; the empty-target rule and dry runs.

Still to add: islands, holes and multipart polygons; narrow polygons (PostGIS's
`ST_CoverageClean` wrapper had reports of trouble with them); both face-update modes
and engines, as CI's matrix does; and, with the SQL version, running each engine test
against both and comparing. One real map as an opt-in integration test, behind an
environment variable like the app's `MAPBOARD_LIVE_COG`.

## Open decisions

1. **Input.** A source layer in the library's data tables (as built). It keeps the
   library self-contained and gives every importer the same front door.
2. **The SQL version.** When the custom Tiger image has PostGIS 3.6, port stages 1–4 to
   SQL (`ST_CoverageClean`, `ST_CoverageUnion`, `ST_LineMerge`,
   `ST_MaximumInscribedCircle`), keep shapely as the fallback for older databases, and
   test them against each other.
3. **Seeding.** Markers are the default and keep face identity depending on the
   topology alone; painted fills are more forgiving where solved faces drift from the
   source polygons. Both are built; real maps will say whether markers are enough.
4. **Near misses.** Swansea Copper has 76: typed lines between 1.2 m and 12 m from the
   frame, kept apart and reported. Whether to raise `conflation_tolerance` by default
   (from the map's scale) or keep reporting them is open.

## Hosts

- **Mapboard Platform, Macrostrat import** (`mapboard macrostrat import <slug|file.gpkg>`,
  built): exports a Macrostrat map package with the `macrostrat` CLI (or reads one),
  makes a project in the map's UTM zone with tolerance and gap width from the map's
  scale, loads it into a source layer (polygons typed by legend entry, lines by type,
  contact and fault types topological), a non-topological "Structures" layer for the
  rest, and points as stations, then runs `unify` into a "Geologic map" layer. The
  same applies later to the CDR, GeMS and shapefile imports.
- **Mapboard app:** imports a unified canvas through the mobile export; the app's
  engine rebuilds the faces from the linework and evidence.
