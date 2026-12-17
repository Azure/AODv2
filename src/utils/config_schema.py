"""Top level configuration for the AOD."""

from dataclasses import dataclass, field
from typing import Optional


@dataclass(slots=True, frozen=True)
class AnomalyConfig:
    """AnomalyConfig is a dataclass that defines the configuration for an
    anomaly detection tool."""

    type: str
    tool: str
    acceptable_count: int
    default_threshold_ms: Optional[int] = None
    track: dict[int, Optional[int]] = field(default_factory=dict)
    actions: list[str] = field(default_factory=list)


@dataclass(slots=True, frozen=True)
class GuardianConfig:
    """GuardianConfig will tell which anomalies to detect and how to handle
    them."""

    anomalies: dict[str, AnomalyConfig]


@dataclass(slots=True, frozen=True)
class WatcherConfig:
    """WatcherConfig will tell which actions to be taken."""

    actions: list[str]


@dataclass(slots=True, frozen=True)
class UploadConfig:
    """Upload of collected packages to a customer-owned Azure blob container."""

    enabled: bool = False
    account_url: Optional[str] = None  # e.g. https://<account>.blob.core.windows.net
    container: Optional[str] = None
    client_id: Optional[str] = None  # user-assigned identity; None uses the system-assigned one
    prefix: str = "aodv2"
    interval_sec: int = 10
    max_package_size_mb: int = 64  # larger packages stay on local disk
    max_uploads_per_hour: int = 12  # Azure bills per upload request


@dataclass(slots=True, frozen=True)
class Config:
    """Top level configuration for the AOD."""

    watch_interval_sec: int
    aod_output_dir: str
    watcher: WatcherConfig
    guardian: GuardianConfig
    cleanup: dict  # could make a dataclass if desired
    audit: dict  # could make a dataclass if desired
    upload: UploadConfig = field(default_factory=UploadConfig)
