"""Deterministic IOMMU DMA ownership and migration race validator."""

from .acceptance import AcceptanceCampaign, run_acceptance
from .legacy import run_legacy_incident
from .models import CampaignConfig, MemoryLimits
from .scenario import NarrativeWorld, build_narrative_report

__version__ = "0.1.0"

__all__ = [
    "AcceptanceCampaign",
    "CampaignConfig",
    "MemoryLimits",
    "NarrativeWorld",
    "__version__",
    "build_narrative_report",
    "run_acceptance",
    "run_legacy_incident",
]
