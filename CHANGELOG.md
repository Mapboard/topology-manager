# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/).

## Unreleased

- Live updates (`commands/live_update.py`, `topo live-update`,
  `TopologyManager.live_update` / `.status` / `.lock`): the update run in short
  passes that can be windowed to an area, each reported as a `TopologyStatus`
  (also sent on the `topology_status` channel). `topology_lock` is an advisory
  lock for one writer per topology. A windowed pass keeps to its window's
  faces: `FaceUpdateLoop.run(seeds, seeds_only=True)` and `dissolve_groups(...,
  _seeds)` settle the components reached from the seeds and leave the layer's
  other dirty faces queued, also after the closing clean.
- Fixed: linework notifications carried no envelope (`ST_Union` with a null).
- Fixed: a composite layer now allows the line types of its sources' parent layers,
  whose lines it carries, as well as its sources' own. An update used to fail on the
  linework foreign key when a parent held a type no source allowed.
- Composite layers are derived by the rule of the SpatiaLite engines
  (`procedures/composite-layers/`): each face primitive belongs to the topmost member
  with a named face there, and a line is covered where both its sides belong to layers
  above its own. Every update compares the whole composite with its members and writes
  only the rows that differ, so a composite follows any edit (an upper unit erased or
  renamed, a line reshaped, members reordered or removed) and one left stale by an
  earlier version repairs itself. Rows that needn't change keep their ids.
  `update_composite_layer` returns what it wrote (`CompositeUpdate`), and runs no
  statement that would write nothing, since the triggers announce those too. No fixture
  changed, so canvases need no migration.
- A composite's lines are announced on the `events` channel when an update writes any
  (`announce_lines`), as the linework trigger, which passes composites over, would say it,
  with `composite` true.
- Fixed: the pieces of a partly covered line in a composite run the way the line was drawn.
  They took the direction of the topology's edges, which keep that of the line first noded
  there, so a reversed line's symbols stayed on the wrong side. The next update of a
  composite rewrites the pieces that are the wrong way round.
- Fixed: the watcher returned its connection to the pool in autocommit mode.

- `search` identity: a face's unit is now weighted by the area each polygon
  *shares* with the face, not only by polygons wholly inside it, so a polygon a
  new contact cuts across names both sides (it used to name neither). A polygon
  that only touches the face's boundary is not evidence.
- `search` identity: polygons may carry a `priority` (default 0). A polygon
  with a higher priority is a marker, placed to name the face it is in: it
  outranks painted polygons whatever their area, and among markers the newest
  wins. The column is optional. The library's own `polygon` table has it; a
  host's table without it is read as all 0 (decided when the strategy's
  functions are installed, so reinstall them after adding the column).
- `search` identity: the choice is its own function. `identity_evidence(face,
  map_layer)` returns the facts per polygon type (priority, newest marker,
  shared area) and `identity_from_evidence(evidence[])` picks the type from
  them without reading a table; `identity_for_area` joins the two. Replace
  `identity_from_evidence` to weigh evidence differently.
- Piecewise noding (`docs/design/piecewise-noding.md`). `update_boundary_topo` gains a
  form that nodes one *piece* of a boundary row's geometry into the row's existing
  topogeometry (the first piece creates it), returning the error text on failure and
  recording nothing on the row; from Python, `update_boundary_piece` /
  `TopologyManager.update_boundary_piece`. Every noding entry point takes the
  snapping tolerance as an argument, defaulting to the topology's precision. The
  noding calls `TopoGeo_AddPolygon` / `TopoGeo_AddLinestring` itself, as `toTopoGeom`
  does, so the primitives a call added are known to it and their faces are marked
  dirty in the same call (an accumulating update keeps the topogeometry id, which
  the boundary trigger takes as no change). The whole-row form empties an existing
  topogeometry before re-noding, keeping its id, so a row's topogeometry never mixes
  two geometries; the `boundary_changed` trigger does the same when a row's geometry
  changes, and resets `topology_error`. Realized face geometry is held to the
  topology's precision, not bitwise (`faces_match_topology` compares to precision).
  `update_line_edge_relation` no longer recomputes a feature's whole edge-relation
  entry on an update that keeps its topogeometry.
- `update_contacts` takes `tolerance`, a `row_filter` (a SQL condition over the
  boundary table aliased `l`, with `filter_params`) and `include_failed`; rows with a
  `topology_error` are a selectable set (`failed_boundaries`) and each selected row is
  attempted exactly once per call. The row-selecting procedures refer to
  `{boundary_table}` instead of the literal `linework`; failures are logged to
  `__boundary_failures`, which a fixture now creates. CLI: `update-contacts
  --tolerance --include-failed --filter`.

- Split boundary edges are registered. An edge split by another map changes no
  `relation` row, so its new pieces were never added to `__edge_relation` and the
  dissolve crossed them regardless of identity. `rebuild_dirty_edge_relations`
  now re-derives the rows of every edge bordering a dirty face. Opt-in stress
  cases run with `--pathological`
- The face loop commits after each batch/chunk. Nothing committed before: `run_query`
  abandons the generator that holds its commit, and `update_dirty_faces` is a function,
  which cannot COMMIT. The `plpgsql` engine therefore ran an entire update in one
  transaction, so cancelling discarded every chunk; the `python` engine checkpointed
  only incidentally, because `unmark_dirty` happens to use `run_sql`
- `ANALYZE _component, _frontier` each BFS iteration in `dissolve_component`. Temp
  tables carry no statistics, so the planner hash-joined all of `edge_data` (556k) and
  `__edge_relation` (720k) against a handful of frontier rows: 430 ms a step against
  5.8 ms analyzed, on index scans
- The face edge-relation triggers on `relation` are statement-level (transition
  tables) and skip `map_face` rows, so a `createTopoGeom` or a bulk move of
  primitives queues at most one dirty entry per statement instead of firing a
  row-level trigger per primitive — and never for the map_face layer, whose
  entries the rebuild discarded anyway.
- `replace` mode is the historical face-update path again, verbatim: batch
  dissolve (`dissolve_groups`), one bulk plain `DELETE` of overlapping faces per
  batch (relation rows reclaimed by the clean step), `createTopoGeom` per
  component, nothing re-marked. `move` mode keeps in-place topogeometry reuse,
  and a shed now re-marks one primitive of the remainder rather than all of
  them, so the dirty set grows by one row per shed face. The Python engine uses
  the same batch loop as before (#28); the server-side engine is unchanged.
- Add `benchmarks/bulk_update.py`: a fixed bulk-update scenario (large existing
  faces, a dirty set that does not cover them) timed across both modes and both
  engines, so changes to the face loop are measured against the same thing.
- Face-update progress is counted in dirty primitives settled, not seeds popped
  (Python engine) or components persisted (plpgsql engine). A component settles
  every dirty primitive it covers, so the bar read ~0% through batches that had
  cleared a sixth of the queue
- `prepare_layer_identity(map_layer)` fills the identity cache; `dissolve_groups`,
  `update_dirty_faces` and now the Python loop all use it. The Python loop was the
  only path still resolving identity per candidate edge -- measured at 13.7 s vs
  5.2 s on the same 42,759-face component, against a 180 ms whole-layer fill
- `tests/map_areas` declares `resolve_layer_identity` and `bulk_identity=True`, so
  the suites cover the cached dissolve path a bulk strategy actually runs; it had
  no test before
- `update_dirty_faces` takes `_refresh_identity`, so the identity cache is filled
  once per layer rather than once per chunk (a whole-layer resolve, ~180 ms on a
  214k-face layer, which small chunks would otherwise pay every time)
- The `plpgsql` engine sizes its chunks adaptively, starting at one component and
  timing each chunk to land in 1-10 s, instead of a fixed 100. A component ranges
  from a millisecond to ten seconds, so 100 was simultaneously a wasted round trip
  and a five-minute gap between checkpoints
- The face-update engine is a context setting (`FaceUpdateEngine`,
  `create_context(face_update_engine=...)`), resolved like `face_update_mode`: explicit
  argument, else the context. `TOPO_ENGINE` is now read when the context is built
  rather than inside `update_faces`, so callers that never touch the CLI can choose it
- Re-seeded primitives enter the progress denominator once. A batch sheds the same
  map face from several components, so one primitive is re-seeded repeatedly; counting
  each occurrence made the bar slide backwards and stop short of 100%
- Replace `map_layer.composited_from integer[]` with a `map_layer_composition` linking
  table carrying an explicit `priority` (higher wins), plus `is_composite_layer()`
  and `composite_layer_members()` helpers
- Membership is foreign-keyed and cycle-checked; single-member composites are now
  allowed, and one layer can sit at different priorities under different parents
- Existing `composited_from` values are migrated on `create-tables` (array
  ordinality becomes priority) and the column is dropped
- Add `dissolve_groups()`: walks every dirty component in a layer server-side and
  returns a bounded batch of them (`dissolve_layer_groups` in Python). The face
  loop's round-trip saving now comes from the `plpgsql` engine below, which
  dissolves *and* persists server-side; `dissolve_groups` remains the batch form
  for callers that want components without persisting them. Strategies that set
  `IdentityStrategy.bulk_identity` and provide `resolve_layer_identity(layer)`
  get identities cached once per layer/chunk in both, instead of resolved per edge.
  `joinable_face_edges()` -- built for a whole-layer label propagation that was
  never written, and never called -- is left in place but is still not the path
  taken: per-component BFS is proportional to the component, where label
  propagation would take as many passes as the graph is wide
- Index the referencing side of `map_face`'s cascading foreign keys
  (`face_identity.map_face`, `map_face.source_id`): PostgreSQL does not create
  these, so every deleted face sequentially scanned both tables
- Add `IdentityStrategy.solves_composites` (default false) and
  `dirty_layers_for()`, replacing `child_map_layers()` in `mark_surrounding_faces`:
  a change in a layer now marks its composition parents dirty, so a composite
  layer can be *solved* by dissolving rather than filled by overlay. Gated,
  because a strategy without a meaningful `faces_are_joinable` would dissolve a
  composite into a single face; the overlay remains for linework mode
- Add `constraining_layers()`, replacing `parent_map_layers()` in the dissolve:
  a layer's barriers are now its ancestors *and* its composition closure, so a
  composite layer solved by dissolving cannot span a contact that exists in one
  of its members (the local remainder-connectivity check uses the same set)
- Update map faces by moving topology primitives between existing faces instead
  of deleting and recreating them (#27). New `FaceUpdateMode` setting
  (`create_context(face_update_mode=...)`, `MAPBOARD_FACE_UPDATE_MODE`,
  `--face-update-mode`): `move` (default) or the legacy `replace`. In both modes
  the remainder of any face that loses primitives is re-seeded, so a
  reprioritization no longer leaves a region without a face, disconnected
  remainders are split into one face per component, and every delete clears the
  topogeometry (no orphaned `relation` rows).
- Simplify `move` mode back to the original design plus topogeometry reuse:
  the dissolve is the plain topological sweep again, geometry is always
  resolved from the topology (once per touched face), and the per-run
  "reshaped region", incremental geometry assembly and local connectivity
  walk are removed. What `move` saves over `replace` is the delete/recreate
  churn on `map_face` and `relation`.
- `--engine plpgsql` (`TOPO_ENGINE`) runs the face loop server-side in chunks
  (`update_dirty_faces`), one round trip per chunk instead of two per component.
- `commands/update_faces` is now a package: `dissolve` (components), `store`
  (primitive-level CRUD over `map_face`, backed by the new
  `fixtures/07.1-map-face-elements.sql` functions), `persist` (the two modes),
  `loop` (the dirty-face queue). `helpers` re-exports the old names.
- The update pipeline now drains the deferred `__edge_relation` cache
  (`rebuild_dirty_edge_relations`) before dissolving faces, so face-based
  boundaries added since the last update act as barriers.
- `TopologyInspector` gains `orphaned_relations`, `faces_match_topology`,
  `unfaced_primitives` and `n_dirty_faces`; `check_topology_setup` verifies the
  face-update functions compiled.
- Fix the `update-faces` CLI command's signature and the test/README spelling of
  `TOPO_TESTING_DATABASE_URL`.

## `[5.0.0]` - 2026-06-11

- Switch to UV
- Incorporate composite map layers
- Support managing topology for sets of identified polygons (map areas) using
  face-based topogeometries, alongside the existing linework mode
- Make face identity a pluggable strategy: `create_context` now takes an
  `identity_strategy` (default `SEARCH_STRATEGY`), `boundary_table`, and
  `manage_data_tables`, replacing the `in_macrostrat_mode` flag
- Fix `__edge_relation` maintenance for face-based topogeometries (record the
  exterior bounding edges of each area)
- Add `rebuild-edge-relations` (and a `validate_edge_relations` API) to repair the
  `__edge_relation` cache if its triggers fall out of sync
- Speed up face dissolving: each dirty face's component is expanded lazily
  server-side (PL/pgSQL `dissolve_component`, a frontier BFS over indexed temp
  tables that only touches edges incident to faces already reached), replacing
  the per-dirty-face rebuild of the whole joinable graph. Python filters already-
  dissolved faces out of the dirty list so each component is computed once.
- `incremental` face updates now mean *checkpointed persistence* (commit every
  `persist_interval` dissolves, default 100), decoupling persistence from the
  adjacency join graph
- Add a post-installation setup check (`check_topology_setup` /
  `assert_topology_setup`, run by `create_tables`) that verifies the identity
  column, identity functions, and boundary table/topogeometry exist — surfacing a
  misconfigured host strategy or `create_data_tables` callable immediately

## `[4.0.0]` - 2024-03

This is a major rewrite of the application to refocus on the core task of
maintaining map topology.

### Removed components

Map styling and layer management code has been moved to the
[Mapboard Platform](https://github.com/Mapboard/Mapboard-Platform) repository,
and the `mapboard-server` application has been removed (its replacement, which
focuses only on serving an advanced feature editing API for the
[Mapboard GIS app](https://mapboard-gis.app/), is now closed source). Other
extensions, such as the StraboSpot integration, are currently unused but will be
shifted to other projects in the future.

### Major changes

- Shift orchestration code to Python from Typescript
- Remove the `mapboard-server` application

## Version 3 series - 2022-2024

This release adds prototypes and previews of technical features, but it is a
stopgap for a more serious pending reorganization and refocusing.

The last legacy version, with orchestration code in TypeScript, can be found at
the [`v3-legacy`](https://github.com/Mapboard/topology-manager/tree/v3-legacy)
tag.

- Add live tiles support for more map types
- Add prototype extension for StraboSpot integration
- Fixes to Docker container
- Reorganize codebase
- Add tile Gzipping, fix protobuf errors
- NPM -> Yarn
- Add QGIS-specific notify channel in watcher
- Remove web frontend from this repository
- Allow config JSON to be loaded from hex-encoded JSON

## `[2.0.0]` = 2021-04-25

- Shift from Coffeescript to Typescript
- Added a standalone web frontend with more advanced visualization options
- Fixed snapping behavior
- Improved vector tiling server

## `[2.0.0-beta]` - 2020-12-29

### Changed

- The bundled `mapboard-server` application was updated to version 2, which
  includes support for higher-quality streaming topology to the Mapboard client
- Added a hybrid database-in-Docker/local development for quicker iteration on
  containerized app. This can be accessed using `make dev`.
- Added a basic test suite using a Docker-containerized database. This can be
  accessed by running `make test`.
- Move to `npm@7` package manager (including "workspaces"). This will break on
  npm v6.

## [Unreleased] - 2020-08-31

### Changed

- Added a slightly more aggressive function to prune unused map faces during
  map_topology updates.

## [1.0.0] - 2017-2018

The 1.0 series of **PostGIS Geologic Map** was not formally versioned, but it
provided the basis for quite a lot of PhD mapping when paired with the
**Mapboard GIS** app.
