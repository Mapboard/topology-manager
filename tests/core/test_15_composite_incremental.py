"""Composite layers kept up to date as their sources change.

Every update leaves a composite as one derived from nothing would be, and leaves the
rows that needn't change alone. The first part mirrors the parity bench's test of the
same name.
"""

import re
from contextlib import contextmanager

from addict import Dict
from pytest import approx, fixture, mark

from mapboard.topology_manager import update
from mapboard.topology_manager.test_helpers import (
    add_linework_type_to_layer,
    add_polygon_type_to_layer,
    create_composite_layer,
    create_map_layer,
    insert_line,
    insert_polygon,
    n_faces,
    n_lines,
    square,
)


@fixture()
def db(base_db):
    base_db.automap(schemas=["test_map_data"])
    with base_db.transaction(rollback="always"):
        yield base_db


@fixture()
def layers(db, mgr):
    mgr.database = db
    db.run_sql(
        "INSERT INTO {data_schema}.polygon_type (id) VALUES ('unit0'), ('unit1'), ('none') "
        "ON CONFLICT DO NOTHING"
    )
    lyr = Dict(lower=create_map_layer(db, "lower"), upper=create_map_layer(db, "upper"))
    for layer in lyr.values():
        add_linework_type_to_layer(db, layer, "bedrock")
        for unit in ("none", "unit0", "unit1"):
            add_polygon_type_to_layer(db, layer, unit)
    lyr.composite = create_composite_layer(db, "composite", [lyr.lower, lyr.upper])
    return lyr


def unit(db, layer, origin, size=2, type="unit0"):
    """A square unit: its outline, and a polygon identifying it."""
    line = insert_line(db, square(size, origin), type="bedrock", map_layer=layer)
    polygon = insert_polygon(db, square(size / 2, origin), type=type, map_layer=layer)
    return line, polygon


def area(db, composite, layer):
    return db.run_query(
        """SELECT coalesce(sum(ST_Area(geometry)), 0) FROM {topo_schema}.map_face
           WHERE map_layer = :m AND source_layer = :s""",
        dict(m=composite, s=layer),
    ).scalar()


def length(db, composite, layer, covered):
    return db.run_query(
        """SELECT coalesce(sum(ST_Length(geometry)), 0) FROM {data_schema}.linework
           WHERE map_layer = :m AND source_layer = :s AND covered = :c""",
        dict(m=composite, s=layer, c=covered),
    ).scalar()


@contextmanager
def later(db):
    """As another transaction would be: what it writes is newer than what was there."""
    commit = db.session.commit
    with db.session.begin_nested():
        # An update commits as it goes, which would end the nested transaction
        db.session.commit = db.session.flush
        try:
            yield
        finally:
            db.session.commit = commit


def rows(db, composite):
    """Ids of what the composite holds, with the version of each row."""
    return {
        table: set(
            db.run_query(
                "SELECT id, ctid::text FROM " + table + " WHERE map_layer = :m",
                dict(m=composite),
            ).all()
        )
        for table in ("{topo_schema}.map_face", "{data_schema}.linework")
    }


def check(db, composite):
    """That the composite's geometry is its topogeometries', and that it covers each
    primitive of its sources with the unit on top, once."""
    off = db.run_query(
        """SELECT count(*) FROM {topo_schema}.map_face
           WHERE map_layer = :m
             AND ST_Area(ST_SymDifference(geometry, topo::geometry)) > 1e-6""",
        dict(m=composite),
    ).scalar()
    assert off == 0
    wrong = db.run_query(
        """
        WITH held AS (
          SELECT f.map_layer, f.id, f.source_id, f.unit_id, r.element_id
          FROM {topo_schema}.map_face f
          JOIN {topo_schema}.relation r
            ON r.topogeo_id = (f.topo).id AND r.layer_id = (f.topo).layer_id
          WHERE f.unit_id IS NOT NULL AND f.unit_id != 'none'
        ), top AS (
          SELECT DISTINCT ON (h.element_id) h.element_id, h.id, h.unit_id
          FROM held h
          JOIN {data_schema}.map_layer_composition m
            ON m.parent_id = :m AND m.member_id = h.map_layer
          ORDER BY h.element_id, m.priority DESC
        ), composite AS (SELECT * FROM held WHERE map_layer = :m)
        SELECT count(*) FROM top t
        FULL JOIN composite c USING (element_id)
        WHERE t.id IS DISTINCT FROM c.source_id OR t.unit_id IS DISTINCT FROM c.unit_id
        """,
        dict(m=composite),
    ).scalar()
    assert wrong == 0


def test_composite_over_solved_layers(mgr, db, layers):
    unit(db, layers.lower, (0, 0))
    unit(db, layers.upper, (1, 1))
    update(composite_layers=False)
    update(composite_layers=True)
    c = layers.composite
    assert n_faces(db, map_layer=c) == 2
    assert (area(db, c, layers.upper), area(db, c, layers.lower)) == (4, 3)
    assert length(db, c, layers.lower, True) == 2
    assert length(db, c, layers.lower, False) == 6
    check(db, c)


def test_cover_removed(mgr, db, layers):
    """When the face above loses its identity, the one below shows whole again."""
    c = layers.composite
    unit(db, layers.lower, (0, 0))
    _, polygon = unit(db, layers.upper, (1, 1))
    update(composite_layers=True)
    assert area(db, c, layers.lower) == 3

    db.run_query("DELETE FROM {data_schema}.polygon WHERE id = :id", dict(id=polygon))
    update(composite_layers=True)
    assert n_faces(db, map_layer=c, source_layer=layers.upper) == 0
    assert area(db, c, layers.lower) == 4
    assert length(db, c, layers.lower, True) == 0
    assert length(db, c, layers.lower, False) == 8
    assert length(db, c, layers.upper, False) == 8
    check(db, c)


def test_cover_added(mgr, db, layers):
    c = layers.composite
    unit(db, layers.lower, (0, 0))
    update(composite_layers=True)
    before = {i for i, _ in rows(db, c)["{topo_schema}.map_face"]}
    unit(db, layers.upper, (1, 1))
    update(composite_layers=True)
    assert (area(db, c, layers.upper), area(db, c, layers.lower)) == (4, 3)
    assert length(db, c, layers.lower, True) == 2
    # The face below is the same composite face, reshaped, and its source is whole
    assert before < {i for i, _ in rows(db, c)["{topo_schema}.map_face"]}
    source = "SELECT ST_Area(topo::geometry) FROM {topo_schema}.map_face WHERE map_layer = :l"
    assert db.run_query(source, dict(l=layers.lower)).scalar() == 4
    check(db, c)


def test_source_removed(mgr, db, layers):
    c = layers.composite
    line, _ = unit(db, layers.lower, (0, 0))
    unit(db, layers.upper, (10, 10))
    update(composite_layers=True)
    assert (n_faces(db, map_layer=c), n_lines(db, map_layer=c)) == (2, 2)
    db.run_query("DELETE FROM {data_schema}.linework WHERE id = :id", dict(id=line))
    update(composite_layers=True)
    assert (n_faces(db, map_layer=c), n_lines(db, map_layer=c)) == (1, 1)
    check(db, c)


def test_members_reordered_and_removed(mgr, db, layers):
    """Follows from the comparison: nobody has to say the composite is out of date."""
    c = layers.composite
    unit(db, layers.lower, (0, 0))
    unit(db, layers.upper, (1, 1))
    update(composite_layers=True)
    db.run_query(
        """UPDATE {data_schema}.map_layer_composition
           SET priority = CASE WHEN member_id = :l THEN 100 ELSE 1 END WHERE parent_id = :c""",
        dict(l=layers.lower, c=c),
    )
    update(composite_layers=True)
    assert (area(db, c, layers.lower), area(db, c, layers.upper)) == (4, 3)
    assert length(db, c, layers.upper, True) == 2
    assert length(db, c, layers.lower, True) == 0
    db.run_query(
        "DELETE FROM {data_schema}.map_layer_composition WHERE parent_id = :c AND member_id = :l",
        dict(l=layers.upper, c=c),
    )
    update(composite_layers=True)
    assert (n_faces(db, map_layer=c), n_lines(db, map_layer=c)) == (1, 1)
    check(db, c)


def test_nothing_is_written_twice(mgr, db, layers):
    c = layers.composite
    unit(db, layers.lower, (0, 0), size=6)
    unit(db, layers.lower, (20, 0))
    unit(db, layers.upper, (0, 0))
    update(composite_layers=True)
    # Later than the edges it goes by, as in any other transaction
    with later(db):
        mgr.update_composite_layers()
    before = rows(db, c)
    # Nor does it announce anything: whoever follows the map would load it again
    db.run_sql(
        """
        CREATE TEMP TABLE announced (what text);
        CREATE FUNCTION pg_temp.announce() RETURNS trigger LANGUAGE plpgsql AS
          'BEGIN INSERT INTO announced VALUES (TG_TABLE_NAME || TG_OP); RETURN NULL; END';
        CREATE TRIGGER announce_faces AFTER INSERT OR UPDATE OR DELETE ON {topo_schema}.map_face
          FOR EACH STATEMENT EXECUTE FUNCTION pg_temp.announce();
        CREATE TRIGGER announce_lines AFTER INSERT OR UPDATE OR DELETE ON {data_schema}.linework
          FOR EACH STATEMENT EXECUTE FUNCTION pg_temp.announce();
        """
    )
    with later(db):
        mgr.update_composite_layers()
    assert rows(db, c) == before
    assert db.run_query("SELECT what FROM announced").all() == []


def test_types_no_longer_allowed(mgr, db, layers):
    """A type its sources give up goes, once the composite's lines of it have gone."""
    c = layers.composite
    db.run_sql("INSERT INTO {data_schema}.linework_type (id) VALUES ('dike')")
    add_linework_type_to_layer(db, layers.upper, "dike")
    insert_line(db, square(2, (0, 0)), type="dike", map_layer=layers.upper)
    update(composite_layers=True)
    assert n_lines(db, map_layer=c) == 1
    db.run_sql(
        """UPDATE {data_schema}.linework SET type = 'bedrock' WHERE source_id IS NULL;
           DELETE FROM {data_schema}.map_layer_linework_type
           WHERE type = 'dike' AND map_layer = :upper""",
        dict(upper=layers.upper),
    )
    update(composite_layers=True)
    allowed = db.run_query(
        """SELECT type FROM {data_schema}.map_layer_linework_type WHERE map_layer = :c""",
        dict(c=c),
    ).scalars()
    assert set(allowed) == {"bedrock"}
    assert n_lines(db, map_layer=c) == 1


@mark.parametrize("move", ["moved", "deleted", "resized"])
def test_a_hole_that_changes(mgr, db, layers, move):
    """The face around a covered unit can keep the primitive it has while the hole in it
    moves or closes: its outline is what tells."""
    c = layers.composite
    unit(db, layers.lower, (0, 0), size=20)
    insert_polygon(db, square(1, (8, 8)), type="unit0", map_layer=layers.lower)
    lens, name = unit(db, layers.upper, (-4, -4))
    # Always partly covered
    unit(db, layers.upper, (6, -6))
    update(composite_layers=True)
    assert area(db, c, layers.lower) == 400 - 8
    if move == "deleted":
        db.run_query("DELETE FROM {data_schema}.linework WHERE id = :id", dict(id=lens))
        db.run_query("DELETE FROM {data_schema}.polygon WHERE id = :id", dict(id=name))
    else:
        size = 2 if move == "moved" else 3
        for table, id, s in (("linework", lens, size), ("polygon", name, 1)):
            geometry = "ST_Boundary(e.g)" if table == "linework" else "e.g"
            db.run_query(
                "UPDATE {data_schema}." + table + " SET geometry = ST_Multi(" + geometry + ") "
                "FROM (SELECT ST_MakeEnvelope(4 - :h, 4 - :h, 4 + :h, 4 + :h, :srid) AS g) e "
                "WHERE id = :id",
                dict(h=s / 2, id=id),
            )
    # As a later transaction would be: only what this edit writes is newer
    with later(db):
        update(composite_layers=True)
    hole = dict(moved=4, deleted=0, resized=9)[move]
    assert area(db, c, layers.lower) == approx(400 - 4 - hole)
    check(db, c)


def test_line_changes_announced(mgr, db, layers, monkeypatch):
    """The linework trigger passes composites over, so their update says what it wrote."""
    from mapboard.topology_manager.commands import update_composite_layers as module

    said = []
    announce = module.announce_lines

    def record(db, map_layer, extents):
        said.append((map_layer, [e is not None for e in extents]))
        announce(db, map_layer, extents)

    monkeypatch.setattr(module, "announce_lines", record)
    unit(db, layers.lower, (0, 0))
    update(composite_layers=True)
    assert said == [(layers.composite, [False, True])]
    # Nothing written, nothing said
    update(composite_layers=True)
    assert len(said) == 1
    # Lines of the lower layer are cut where the upper one covers them
    unit(db, layers.upper, (1, 1))
    update(composite_layers=True)
    assert said[1:] == [(layers.composite, [True, True])]


def carried(db, composite, source):
    """The parts of a line in the composite, each as its coordinates"""
    parts = []
    for wkt in db.run_query(
        "SELECT ST_AsText(geometry) FROM {data_schema}.linework "
        "WHERE map_layer = :m AND source_id = :s ORDER BY id",
        {"m": composite, "s": source},
    ).scalars():
        for part in re.findall(r"\(([^()]+)\)", wkt):
            parts.append([tuple(map(float, p.split())) for p in part.split(",")])
    return parts


def reverse(db, line):
    db.run_query(
        "UPDATE {data_schema}.linework SET geometry = ST_Reverse(geometry) WHERE id = :id",
        {"id": line},
    )


def test_pieces_follow_the_drawn_line(mgr, db, layers):
    """A partly covered line's pieces run the way it was drawn, whichever way the edges
    under it do: symbols on one side of a line depend on it."""
    comp = layers.composite
    unit(db, layers.upper, (3, 0), size=2)
    unit(db, layers.upper, (7, 0), size=2)
    coords = [(0, 0), (5, 0.5), (10, 0)]
    line = insert_line(db, coords, type="bedrock", map_layer=layers.lower)

    for sign in (1, -1, 1):
        update(composite_layers=True)
        parts = carried(db, comp, line)
        assert len(parts) == 5
        assert all(sign * (p[-1][0] - p[0][0]) > 0 for p in parts)
        reverse(db, line)


def test_pieces_follow_a_drawn_ring(mgr, db, layers):
    """The same for a closed line, whose piece may run across the ring's start."""
    comp = layers.composite
    lower, _ = unit(db, layers.lower, (2, 2), size=4)
    unit(db, layers.upper, (4, 2), size=2)

    def turns(part):
        """Twice the area swept about the ring's middle: its sign is the direction"""
        cx, cy = 2, 2
        return sum(
            (x0 - cx) * (y1 - cy) - (x1 - cx) * (y0 - cy)
            for (x0, y0), (x1, y1) in zip(part, part[1:])
        )

    drawn = db.run_query(
        "SELECT ST_AsText(geometry) FROM {data_schema}.linework WHERE id = :id", {"id": lower}
    ).scalar()
    ring = [
        tuple(map(float, p.split()))
        for p in re.search(r"\(([^()]+)\)", drawn).group(1).split(",")
    ]
    sign = turns(ring)
    for _ in range(3):
        update(composite_layers=True)
        parts = carried(db, comp, lower)
        assert len(parts) == 2
        assert all(sign * turns(p) > 0 for p in parts)
        reverse(db, lower)
        sign = -sign
