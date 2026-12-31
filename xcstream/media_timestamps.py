"""Immutable packet timestamp endpoints shared by live mux/TS telemetry."""
from dataclasses import dataclass
from fractions import Fraction


@dataclass(frozen=True)
class TrackBoundary:
    first_pts: Fraction | None = None
    last_pts: Fraction | None = None
    first_dts: Fraction | None = None
    last_dts: Fraction | None = None

    def observe(self, pts, dts=None):
        return TrackBoundary(
            pts if self.first_pts is None else self.first_pts, pts,
            dts if self.first_dts is None else self.first_dts, dts,
        )

    def merge(self, other):
        if other.first_pts is None:
            return self
        return TrackBoundary(
            other.first_pts if self.first_pts is None else self.first_pts,
            other.last_pts,
            other.first_dts if self.first_dts is None else self.first_dts,
            other.last_dts,
        )
