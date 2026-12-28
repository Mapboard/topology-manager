"""Inputs, options and results of unification (see docs/design/unification.md)."""

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional


class SeedMode(str, Enum):
    """How the target layer's faces are given their identity.

    - ``marker``: one small polygon (priority 1) deep inside each cleaned polygon.
    - ``painted``: the cleaned polygon itself (priority 0), weighed by area.
    """

    MARKER = "marker"
    PAINTED = "painted"


class IssueKind(str, Enum):
    OVERLAP = "overlap"
    GAP = "gap"
    POLYGON_DROPPED = "polygon_dropped"
    LINE_SNAPPED = "line_snapped"
    LINE_NEAR_MISS = "line_near_miss"
    TOPOLOGY_ERROR = "topology_error"
    UNIDENTIFIED_FACE = "unidentified_face"
    IDENTITY_MISMATCH = "identity_mismatch"


@dataclass
class SourcePolygon:
    id: int
    type: str
    geometry: Any  # shapely Polygon or MultiPolygon
    priority: int = 0


@dataclass
class SourceLine:
    id: int
    type: str
    geometry: Any  # shapely LineString or MultiLineString


@dataclass
class UnifyOptions:
    """Distances are in the layer's units; `None` derives them from `tolerance`."""

    tolerance: float
    # Coverage cleaning merges enclosed gaps narrower than this into a neighbour.
    gap_width: Optional[float] = None
    # How far a typed line may be from the frame it gives its type to. Lines
    # within the tolerance always do: the topology would snap them together anyway.
    conflation_tolerance: float = 0.0
    # Boundary stretches this close to a typed line, but not replaced, are reported.
    near_miss_distance: Optional[float] = None
    # Differences smaller than this are not reported.
    report_area: Optional[float] = None
    # Largest marker radius (markers also stay within half the polygon's inradius).
    marker_radius: Optional[float] = None
    seed: SeedMode = SeedMode.MARKER
    boundary_type: str = "contact"
    outline_type: str = "bounds"

    def __post_init__(self):
        self.seed = SeedMode(self.seed)
        # Tolerances read from the database arrive as Decimal.
        for name in (
            "tolerance",
            "gap_width",
            "conflation_tolerance",
            "near_miss_distance",
            "report_area",
            "marker_radius",
        ):
            value = getattr(self, name)
            if value is not None:
                setattr(self, name, float(value))
        if self.tolerance <= 0:
            raise ValueError("Unification needs a positive tolerance")

    @property
    def gap(self) -> float:
        return 10 * self.tolerance if self.gap_width is None else self.gap_width

    @property
    def replace_distance(self) -> float:
        return max(self.conflation_tolerance, self.tolerance)

    @property
    def near_miss(self) -> float:
        if self.near_miss_distance is not None:
            return max(self.near_miss_distance, self.replace_distance)
        return max(10 * self.tolerance, self.replace_distance)

    @property
    def min_area(self) -> float:
        if self.report_area is not None:
            return self.report_area
        return (10 * self.tolerance) ** 2

    @property
    def max_marker_radius(self) -> float:
        return 10 * self.tolerance if self.marker_radius is None else self.marker_radius


@dataclass
class Issue:
    kind: IssueKind
    geometry: Any
    source_ids: list[int] = field(default_factory=list)
    detail: dict = field(default_factory=dict)


@dataclass
class CleanPolygon:
    """One part of the cleaned coverage."""

    type: str
    geometry: Any  # shapely Polygon
    source_id: int


@dataclass
class UnifiedLine:
    type: str
    geometry: Any  # shapely LineString
    # "boundary", "outline" or "line" (a typed line from the source)
    kind: str
    source_ids: list[int] = field(default_factory=list)


@dataclass
class Seed:
    type: str
    geometry: Any  # shapely Polygon
    priority: int
    source_id: int


@dataclass
class UnifyReport:
    counts: dict[str, int] = field(default_factory=dict)
    timings: dict[str, float] = field(default_factory=dict)
    issues: list[Issue] = field(default_factory=list)
    # Area where the solved faces disagree with the cleaned coverage, and its total.
    mismatch_area: Optional[float] = None
    coverage_area: Optional[float] = None
    run: Optional[str] = None

    def issue_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for issue in self.issues:
            counts[issue.kind.value] = counts.get(issue.kind.value, 0) + 1
        return counts
