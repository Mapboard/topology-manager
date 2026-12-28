"""Unification: polygons and typed lines into a topological, editable layer.

See docs/design/unification.md. The geometry stages (`engine`) need shapely 2.2
(`mapboard.topology-manager[unify]`) and are imported only when used.
"""

from .options import (
    CleanPolygon,
    Issue,
    IssueKind,
    Seed,
    SeedMode,
    SourceLine,
    SourcePolygon,
    UnifiedLine,
    UnifyOptions,
    UnifyReport,
)
