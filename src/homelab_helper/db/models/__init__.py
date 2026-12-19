"""Slice 1 models — re-exports.

Importing this package eagerly imports every model so that ``Base.metadata``
is fully populated for Alembic autogeneration. New models land in their own
submodule and get re-exported here.
"""

from __future__ import annotations

from .assertion import AssertionRun, ConfigurationAssertion
from .digest import DigestRun
from .discovery import DiscoveryRun, Observation
from .finding import ReconciliationFinding
from .host import Host
from .intent import OperationalIntent
from .maintenance import MaintenanceRun
from .part import PhysicalPart
from .placement import Placement
from .probe import Probe
from .proposal import ProposalLog
from .receipt import ExecutionReceipt
from .service import Service, ServiceEndpoint
from .skill import SkillProfile
from .source_run import SourceRun
from .trust import CellTrust, Domain, ElevationWindow, TrustBoundary, TrustHistory
from .usage import UsageSample
from .virtualization import Cluster, VirtualMachine
from .web_answer import WebAnswer

__all__ = [
    "AssertionRun",
    "CellTrust",
    "Cluster",
    "ConfigurationAssertion",
    "DigestRun",
    "DiscoveryRun",
    "Domain",
    "ElevationWindow",
    "ExecutionReceipt",
    "Host",
    "MaintenanceRun",
    "Observation",
    "OperationalIntent",
    "PhysicalPart",
    "Placement",
    "Probe",
    "ProposalLog",
    "ReconciliationFinding",
    "Service",
    "ServiceEndpoint",
    "SkillProfile",
    "SourceRun",
    "TrustBoundary",
    "TrustHistory",
    "UsageSample",
    "VirtualMachine",
    "WebAnswer",
]
