"""Unification's geometry stages, without a database."""

import pytest

shapely = pytest.importorskip("shapely")
if not hasattr(shapely, "coverage_clean"):
    pytest.skip("needs shapely 2.2 (GEOS 3.14)", allow_module_level=True)

from shapely import LineString, box

from mapboard.topology_manager.unify import (
    IssueKind,
    SourceLine,
    SourcePolygon,
    UnifyOptions,
)
from mapboard.topology_manager.unify.engine import (
    clean_coverage,
    compare_faces,
    derive_boundaries,
    merge_lines,
    seed_geometries,
    unify_geometries,
    unit_geometries,
)

TOL = 0.1


def opts(**kwargs):
    return UnifyOptions(tolerance=TOL, **kwargs)


def lines_of(lines, kind):
    return [l for l in lines if l.kind == kind]


def kinds(issues):
    return [i.kind for i in issues]


def total_length(lines):
    return sum(l.geometry.length for l in lines)


class TestClean:
    def test_same_unit_neighbours_have_no_contact(self):
        polys = [
            SourcePolygon(1, "a", box(0, 0, 10, 10)),
            SourcePolygon(2, "a", box(10, 0, 20, 10)),
        ]
        res = unify_geometries(polys, [], opts())
        assert lines_of(res.lines, "boundary") == []
        assert total_length(lines_of(res.lines, "outline")) == pytest.approx(60)
        assert len(res.seeds) == 2

    def test_contact_between_units(self):
        polys = [
            SourcePolygon(1, "a", box(0, 0, 10, 10)),
            SourcePolygon(2, "b", box(10, 0, 20, 10)),
        ]
        res = unify_geometries(polys, [], opts())
        contacts = lines_of(res.lines, "boundary")
        assert len(contacts) == 1
        assert contacts[0].geometry.length == pytest.approx(10)
        assert contacts[0].type == "contact"
        assert total_length(lines_of(res.lines, "outline")) == pytest.approx(60)

    def test_overlap_goes_to_priority_then_smaller(self):
        big = SourcePolygon(1, "a", box(0, 0, 20, 10))
        small = SourcePolygon(2, "b", box(5, 2, 8, 5))
        issues = []
        cov = clean_coverage([big, small], opts(), issues)
        units = unit_geometries(cov)
        assert units["b"].area == pytest.approx(9)
        assert units["a"].area == pytest.approx(200 - 9)
        assert IssueKind.OVERLAP in kinds(issues)

        # A higher priority overrides size.
        issues = []
        big.priority = 1
        cov = clean_coverage([big, small], opts(), issues)
        units = unit_geometries(cov)
        assert "b" not in units
        assert IssueKind.POLYGON_DROPPED in kinds(issues)

    def test_narrow_enclosed_gap_is_filled(self):
        # A 0.5-wide slot between a and b, closed on all sides by c.
        polys = [
            SourcePolygon(1, "a", box(0, 0, 10, 10)),
            SourcePolygon(2, "b", box(10.5, 0, 20, 10)),
            SourcePolygon(3, "c", box(-5, -5, 25, 15).difference(box(0, 0, 20, 10))),
        ]
        issues = []
        cov = clean_coverage(polys, opts(gap_width=1), issues)
        units = unit_geometries(cov)
        total = sum(g.area for g in units.values())
        assert total == pytest.approx(30 * 20)
        assert IssueKind.GAP in kinds(issues)

    def test_wide_gap_stays_open(self):
        polys = [
            SourcePolygon(1, "a", box(0, 0, 10, 10)),
            SourcePolygon(2, "b", box(12, 0, 20, 10)),
            SourcePolygon(3, "c", box(-5, -5, 25, 15).difference(box(0, 0, 20, 10))),
        ]
        res = unify_geometries(polys, [], opts(gap_width=1))
        total = sum(g.area for g in res.units.values())
        assert total == pytest.approx(30 * 20 - 20)
        # The open slot is outlined, as well as the map's edge.
        assert total_length(lines_of(res.lines, "outline")) == pytest.approx(100 + 24)


class TestLines:
    polys = [
        SourcePolygon(1, "a", box(0, 0, 10, 10)),
        SourcePolygon(2, "b", box(10, 0, 20, 10)),
    ]

    def frame(self, lines, kind="boundary"):
        return [l for l in lines if l.kind == kind]

    def test_fault_along_contact_types_it(self):
        fault = SourceLine(10, "fault", LineString([(10, -2), (10, 12)]))
        res = unify_geometries(self.polys, [fault], opts())
        frame = self.frame(res.lines)
        assert [(l.type, l.source_ids) for l in frame] == [("fault", [10])]
        assert frame[0].geometry.length == pytest.approx(10)
        # The ends beyond the map stay, joined to its edge.
        ends = lines_of(res.lines, "line")
        assert len(ends) == 2
        assert all(e.geometry.distance(frame[0].geometry) == pytest.approx(0, abs=1e-9) for e in ends)
        assert total_length(lines_of(res.lines, "outline")) == pytest.approx(60)

    def test_fault_along_part_of_contact(self):
        fault = SourceLine(10, "fault", LineString([(10, 5), (10, 12)]))
        res = unify_geometries(self.polys, [fault], opts())
        by_type = {l.type: l.geometry for l in self.frame(res.lines)}
        assert by_type["contact"].length == pytest.approx(5, abs=TOL)
        assert by_type["fault"].length == pytest.approx(5, abs=TOL)
        # Contact and fault meet: the frame stays closed.
        assert by_type["contact"].distance(by_type["fault"]) == pytest.approx(0, abs=1e-9)

    def test_line_stopping_short_of_a_junction_leaves_the_frame_closed(self):
        # Ends 2 m short of the map's edge; the contact closes the gap.
        fault = SourceLine(10, "fault", LineString([(10, 2), (10, 10)]))
        res = unify_geometries(self.polys, [fault], opts())
        frame = self.frame(res.lines)
        assert total_length(frame) == pytest.approx(10)
        assert {l.type for l in frame} == {"contact", "fault"}

    def test_fault_inside_a_unit_is_kept(self):
        fault = SourceLine(10, "fault", LineString([(2, 2), (8, 8)]))
        res = unify_geometries(self.polys, [fault], opts())
        assert [l.type for l in self.frame(res.lines)] == ["contact"]
        assert len(lines_of(res.lines, "line")) == 1
        assert res.report.issues == []

    def test_offset_fault_is_reported_not_moved(self):
        fault = SourceLine(10, "fault", LineString([(10.3, -2), (10.3, 12)]))
        res = unify_geometries(self.polys, [fault], opts())
        assert [l.type for l in self.frame(res.lines)] == ["contact"]
        assert IssueKind.LINE_NEAR_MISS in kinds(res.report.issues)

    def test_offset_fault_types_the_frame_within_conflation_tolerance(self):
        fault = SourceLine(10, "fault", LineString([(10.3, 5), (10.3, 12)]))
        issues = []
        units = unit_geometries(clean_coverage(self.polys, opts(), issues))
        o = opts(conflation_tolerance=0.5)
        lines = merge_lines(derive_boundaries(units, o), [fault], o, issues)
        by_type = {l.type: l.geometry for l in self.frame(lines)}
        assert by_type["fault"].length == pytest.approx(5.4, abs=TOL)
        assert by_type["contact"].length == pytest.approx(4.6, abs=TOL)
        # The part beyond the map is joined to its edge, half a metre away.
        assert IssueKind.LINE_SNAPPED in kinds(issues)
        assert IssueKind.LINE_NEAR_MISS not in kinds(issues)


class TestSeeds:
    def test_markers_sit_inside_their_polygons(self):
        polys = [
            SourcePolygon(1, "a", box(0, 0, 10, 10)),
            SourcePolygon(2, "b", box(10, 0, 30, 0.4)),
        ]
        cov = clean_coverage(polys, opts(), [])
        seeds = seed_geometries(cov, opts())
        assert len(seeds) == 2
        # Smallest polygon first, so the largest polygon's marker is the newest.
        assert [s.source_id for s in seeds] == [2, 1]
        by_source = {p.source_id: p for p in cov}
        for seed in seeds:
            p = by_source[seed.source_id]
            assert seed.priority == 1
            assert p.geometry.contains(seed.geometry)
            # Well inside, never reaching the outline.
            assert p.geometry.exterior.distance(seed.geometry) > 0
        # Capped at ten times the tolerance.
        big = seeds[1].geometry
        assert big.bounds[2] - big.bounds[0] <= 2 * 10 * TOL + 1e-9

    def test_painted(self):
        cov = clean_coverage([SourcePolygon(1, "a", box(0, 0, 10, 10))], opts(), [])
        seeds = seed_geometries(cov, opts(seed="painted"))
        assert seeds[0].priority == 0
        assert seeds[0].geometry.equals(cov[0].geometry)


class TestCompare:
    units = {"a": box(0, 0, 10, 10), "b": box(10, 0, 20, 10)}

    def test_matching_faces(self):
        issues = []
        faces = [(box(0, 0, 10, 10), "a"), (box(10, 0, 20, 10), "b")]
        mismatch, total = compare_faces(self.units, faces, opts(), issues)
        assert mismatch == pytest.approx(0)
        assert total == pytest.approx(200)
        assert issues == []

    def test_wrong_and_missing_identity(self):
        issues = []
        faces = [(box(0, 0, 10, 10), "b"), (box(10, 0, 20, 10), None)]
        mismatch, _ = compare_faces(self.units, faces, opts(), issues)
        assert mismatch == pytest.approx(300)
        found = kinds(issues)
        assert IssueKind.UNIDENTIFIED_FACE in found
        assert IssueKind.IDENTITY_MISMATCH in found
        unidentified = next(i for i in issues if i.kind == IssueKind.UNIDENTIFIED_FACE)
        assert unidentified.detail["expected"] == "b"
