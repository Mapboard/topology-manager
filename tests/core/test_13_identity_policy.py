"""The `search` strategy's policy for weighing identity evidence.

`identity_from_evidence` reads no tables, so the policy is tested on literal
rows: (type, priority, newest_marker, area).
"""

from pytest import mark


def choose(db, *rows):
    evidence = ", ".join(
        "ROW(:t{0}, :p{0}, :m{0}, :a{0})::test_topology.identity_evidence".format(i)
        for i in range(len(rows))
    )
    params = {}
    for i, (type, priority, newest_marker, area) in enumerate(rows):
        params.update({f"t{i}": type, f"p{i}": priority, f"m{i}": newest_marker, f"a{i}": area})
    return db.run_query(
        f"SELECT test_topology.identity_from_evidence(ARRAY[{evidence}]::test_topology.identity_evidence[])",
        params,
    ).scalar()


def test_no_evidence(db):
    res = db.run_query(
        "SELECT test_topology.identity_from_evidence(ARRAY[]::test_topology.identity_evidence[])"
    ).scalar()
    assert res is None


@mark.parametrize(
    "rows,expected",
    [
        # Painted polygons: the greater shared area
        ([("a", 0, None, 10.0), ("b", 0, None, 20.0)], "b"),
        # A marker outranks any painted area
        ([("a", 0, None, 1000.0), ("b", 1, 5, 0.1)], "b"),
        # A higher priority outranks a newer marker
        ([("a", 2, 3, 0.1), ("b", 1, 9, 0.1)], "a"),
        # Among markers of one priority, the newest
        ([("a", 1, 3, 5.0), ("b", 1, 9, 0.1)], "b"),
        # All else equal, the type keeps the answer stable
        ([("b", 0, None, 10.0), ("a", 0, None, 10.0)], "a"),
    ],
)
def test_ranking(db, rows, expected):
    assert choose(db, *rows) == expected
