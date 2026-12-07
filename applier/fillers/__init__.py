"""ATS-specific Playwright form fillers (Greenhouse, Ashby, Lever)."""

from .ashby import AshbyFiller
from .base import BaseFiller, FieldResult, FillReport
from .greenhouse import GreenhouseFiller
from .lever import LeverFiller


def get_filler(ats: str) -> BaseFiller:
    mapping = {
        "greenhouse": GreenhouseFiller,
        "ashby": AshbyFiller,
        "lever": LeverFiller,
    }
    cls = mapping.get(ats)
    if cls is None:
        raise ValueError(f"Unsupported ATS: {ats!r}")
    return cls()


__all__ = [
    "AshbyFiller",
    "BaseFiller",
    "FieldResult",
    "FillReport",
    "GreenhouseFiller",
    "LeverFiller",
    "get_filler",
]
