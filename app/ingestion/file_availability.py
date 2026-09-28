from __future__ import annotations

import ctypes
import os
import platform
import shutil
import threading
from dataclasses import dataclass
from pathlib import Path

from app.config import Settings


AVAILABLE_LOCAL = "AVAILABLE"
ONLINE_ONLY = "ONLINE_ONLY"
HYDRATING = "HYDRATING"
WAITING_FOR_DOWNLOAD = "WAITING_FOR_DOWNLOAD"
UNAVAILABLE = "UNAVAILABLE"
ERROR = "ERROR"


class HydrationError(RuntimeError):
    pass


class HydrationTimeout(HydrationError):
    pass


class InsufficientDiskForHydration(HydrationError):
    pass


@dataclass(frozen=True)
class FileAvailability:
    status: str
    source_label: str = "Local"
    provider: str = "local"
    reason: str = ""


class FileAvailabilityProvider:
    def get_availability(self, path: Path) -> FileAvailability:
        raise NotImplementedError

    def ensure_available(self, path: Path, estimated_size: int | None = None, timeout_seconds: float = 60.0) -> FileAvailability:
        availability = self.get_availability(path)
        if availability.status == AVAILABLE_LOCAL:
            return availability
        if availability.status not in {ONLINE_ONLY, HYDRATING, WAITING_FOR_DOWNLOAD}:
            raise HydrationError(availability.reason or f"File is {availability.status}")
        self._ensure_disk_space(path, int(estimated_size or path.stat().st_size if path.exists() else 0))
        return self._trigger_hydration(path, timeout_seconds)

    def get_estimated_size(self, path: Path) -> int:
        try:
            return int(path.stat().st_size)
        except OSError:
            return 0

    def _ensure_disk_space(self, path: Path, estimated_size: int) -> None:
        settings = Settings.from_environment()
        usage = shutil.disk_usage(path.parent if path.parent.exists() else Path.cwd())
        if usage.free - max(0, estimated_size) < settings.cache_min_free_bytes:
            raise InsufficientDiskForHydration("Not enough free disk space to download this iCloud file safely.")
        if estimated_size and estimated_size > settings.max_single_file_bytes:
            raise InsufficientDiskForHydration("File is larger than the configured maximum single-file processing size.")

    def _trigger_hydration(self, path: Path, timeout_seconds: float) -> FileAvailability:
        result: dict[str, object] = {}

        def read_probe() -> None:
            try:
                with path.open("rb") as handle:
                    handle.read(1)
                result["availability"] = self.get_availability(path)
            except OSError as error:
                result["error"] = error

        thread = threading.Thread(target=read_probe, daemon=True)
        thread.start()
        thread.join(timeout_seconds)
        if thread.is_alive():
            raise HydrationTimeout("Waiting for iCloud download")
        if "error" in result:
            raise HydrationError(str(result["error"]))
        availability = result.get("availability")
        if isinstance(availability, FileAvailability):
            if availability.status == AVAILABLE_LOCAL:
                return availability
            raise HydrationError(availability.reason or f"File is {availability.status}")
        return self.get_availability(path)


class LocalFileAvailabilityProvider(FileAvailabilityProvider):
    def get_availability(self, path: Path) -> FileAvailability:
        if not path.exists():
            return FileAvailability(UNAVAILABLE, source_label=source_label_for_path(path), provider=provider_name_for_path(path), reason="File is unavailable")
        return FileAvailability(AVAILABLE_LOCAL, source_label=source_label_for_path(path), provider=provider_name_for_path(path))


class WindowsICloudAvailabilityProvider(LocalFileAvailabilityProvider):
    FILE_ATTRIBUTE_OFFLINE = 0x00001000
    FILE_ATTRIBUTE_RECALL_ON_OPEN = 0x00040000
    FILE_ATTRIBUTE_PINNED = 0x00080000
    FILE_ATTRIBUTE_UNPINNED = 0x00100000
    FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS = 0x00400000
    INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF

    def get_availability(self, path: Path) -> FileAvailability:
        label = source_label_for_path(path)
        provider = provider_name_for_path(path)
        if not path.exists():
            return FileAvailability(UNAVAILABLE, label, provider, "File is unavailable")
        attrs = self._attributes(path)
        if attrs is None:
            return FileAvailability(AVAILABLE_LOCAL, label, provider)
        placeholder = (
            attrs & self.FILE_ATTRIBUTE_OFFLINE
            or attrs & self.FILE_ATTRIBUTE_RECALL_ON_OPEN
            or attrs & self.FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS
            or attrs & self.FILE_ATTRIBUTE_UNPINNED
        )
        if placeholder and not (attrs & self.FILE_ATTRIBUTE_PINNED):
            return FileAvailability(ONLINE_ONLY, label, provider, "Cloud-backed placeholder is not fully downloaded")
        return FileAvailability(AVAILABLE_LOCAL, label, provider)

    def _attributes(self, path: Path) -> int | None:
        try:
            attrs = ctypes.windll.kernel32.GetFileAttributesW(str(path))
        except Exception:
            return None
        if attrs == self.INVALID_FILE_ATTRIBUTES:
            return None
        return int(attrs)


class MacICloudAvailabilityProvider(LocalFileAvailabilityProvider):
    def get_availability(self, path: Path) -> FileAvailability:
        label = source_label_for_path(path)
        provider = provider_name_for_path(path)
        if path.name.endswith(".icloud"):
            return FileAvailability(ONLINE_ONLY, label, provider, "iCloud placeholder is not fully downloaded")
        if not path.exists():
            placeholder = path.with_name(path.name + ".icloud")
            if placeholder.exists():
                return FileAvailability(ONLINE_ONLY, label, provider, "iCloud placeholder is not fully downloaded")
            return FileAvailability(UNAVAILABLE, label, provider, "File is unavailable")
        try:
            attrs = set(os.listxattr(path))
        except OSError:
            attrs = set()
        cloud_attrs = {name for name in attrs if "icloud" in name.lower() or "ubiquit" in name.lower()}
        if cloud_attrs and path.stat().st_size == 0:
            return FileAvailability(ONLINE_ONLY, label, provider, "Cloud-backed placeholder is not fully downloaded")
        return FileAvailability(AVAILABLE_LOCAL, label, provider)


def default_file_availability_provider() -> FileAvailabilityProvider:
    system = platform.system().lower()
    if system == "windows":
        return WindowsICloudAvailabilityProvider()
    if system == "darwin":
        return MacICloudAvailabilityProvider()
    return LocalFileAvailabilityProvider()


def discover_icloud_drive_paths(home: Path | None = None) -> list[Path]:
    home = (home or Path.home()).expanduser()
    raw_candidates = [
        home / "iCloudDrive",
        home / "iCloud Drive",
        home / "CloudStorage" / "iCloud Drive",
        home / "CloudStorage" / "iCloudDrive",
        home / "Library" / "Mobile Documents" / "com~apple~CloudDocs",
    ]
    env_path = os.environ.get("ICLOUDDRIVE") or os.environ.get("ICLOUD_DRIVE")
    if env_path:
        raw_candidates.insert(0, Path(env_path).expanduser())
    found = []
    seen = set()
    for candidate in raw_candidates:
        try:
            resolved = candidate.resolve(strict=False)
        except OSError:
            resolved = candidate
        key = os.path.normcase(str(resolved))
        if key in seen:
            continue
        seen.add(key)
        if candidate.is_dir():
            found.append(resolved)
    return found


def source_label_for_path(path: Path) -> str:
    provider = provider_name_for_path(path)
    return "Local / iCloud" if provider == "icloud" else ("Local / Cloud" if provider == "cloud" else "Local")


def provider_name_for_path(path: Path) -> str:
    normalized = str(path).replace("\\", "/").lower()
    parts = [part.lower() for part in path.parts]
    if "icloud drive" in parts or "com~apple~clouddocs" in normalized or normalized.endswith(".icloud"):
        return "icloud"
    cloud_markers = ("onedrive", "dropbox", "google drive")
    return "cloud" if any(marker in normalized for marker in cloud_markers) else "local"


def availability_label(status: str | None) -> str:
    return {
        AVAILABLE_LOCAL: "Available locally",
        ONLINE_ONLY: "Online only",
        HYDRATING: "Downloading",
        WAITING_FOR_DOWNLOAD: "Waiting for iCloud download",
        UNAVAILABLE: "Unavailable",
        ERROR: "Error",
        "AVAILABLE_LOCAL": "Available locally",
        "MISSING": "Unavailable",
    }.get((status or AVAILABLE_LOCAL).upper(), str(status or AVAILABLE_LOCAL).replace("_", " ").title())
