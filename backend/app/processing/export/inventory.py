"""Bounded inventory of the export cache, shared only within one process."""

from collections.abc import Callable
from dataclasses import dataclass
from itertools import islice

from app.platform.storage.provider import StorageProvider

_MAX_OBJECTS = 1000
_MAX_PAGES = 8
_MAX_AGE_SECONDS = 30
_RESERVATION_BYTES = 16 * 1024 * 1024


@dataclass
class SweepReservation:
    """Local writes against one complete sweep, including writes during its walk."""

    storage: StorageProvider
    expires_at: float
    remaining: int
    complete: bool = False
    added: int = 0
    reserved: int = 0

    def fits(self, size: int, now: float) -> bool:
        return (
            self.complete
            and now < self.expires_at
            and size <= self.remaining
            and self.added < _MAX_OBJECTS
            and self.reserved + size <= _RESERVATION_BYTES
        )

    def charge(self, size: int) -> None:
        self.added += 1
        self.reserved += size
        self.remaining -= size


@dataclass
class Inventory:
    storage: StorageProvider
    measured_at: float
    remaining: int
    objects: int = 0
    reserved: int = 0
    cacheable: bool = False
    reclaimable: bool = False
    capped: bool = False

    def reusable(self, storage: StorageProvider, now: float, size: int) -> bool:
        """Limit how much this process can add without seeing other writers."""
        return (
            storage is self.storage
            and now - self.measured_at < _MAX_AGE_SECONDS
            and (
                self.capped
                or self.remaining <= 0
                or self.reserved + size <= _RESERVATION_BYTES
            )
        )

    def fits(self, size: int) -> bool:
        return (
            not self.capped and self.objects < _MAX_OBJECTS and size <= self.remaining
        )

    def reserve(self, size: int, sweep: SweepReservation | None, now: float) -> bool:
        if size > self.remaining:
            return False
        if sweep and sweep.storage is not self.storage:
            sweep = None
        if not self.fits(size) and not (sweep and sweep.fits(size, now)):
            return False
        # Debit even ordinary admissions so a later capped scan cannot reuse them.
        if sweep:
            sweep.charge(size)
        self.remaining -= size
        self.reserved += size
        self.objects += 1
        return True

    async def measure(
        self,
        prefix: str,
        size: int,
        cutoff: float,
        published_at: Callable[[float, float], float],
    ) -> None:
        """Stop at either limit. A truncated scan never grants free space."""
        pages = 0
        has_expired = False
        try:
            async for page in self.storage.iter_object_pages(prefix):
                pages += 1
                for obj in islice(page, _MAX_OBJECTS - self.objects):
                    self.objects += 1
                    parsed = parse_artifact_key(obj.key)
                    if parsed is not None:
                        self.remaining -= parsed[1]
                        stamp = published_at(obj.last_modified.timestamp(), parsed[0])
                        has_expired |= 0 < stamp < cutoff
                if self.objects >= _MAX_OBJECTS or pages >= _MAX_PAGES:
                    self.capped = True
                    self.cacheable = True
                    return
                if size > self.remaining and not has_expired:
                    return
        except Exception:  # broad: retry storage failures on the next measurement
            # An unreadable store has historically failed open for one write.
            # A partial listing never proves room, and neither result is reused.
            if pages:
                self.remaining = -1
            return
        self.cacheable = True
        self.reclaimable = has_expired and size > self.remaining


def parse_artifact_key(key: str) -> tuple[float, int, str] | None:
    """``(built_at, size, digest)`` from a key, or None if not one of ours.

    Callers must leave a None alone: acting on a parse failure is how a
    naming change turns into data loss.
    """
    name = key.rsplit("/", 1)[-1]
    if not name.endswith(".bin"):
        return None
    parts = name[: -len(".bin")].split("-")
    if len(parts) != 4:
        return None
    stamp, size, digest, nonce = parts
    if not stamp.isdigit() or not size.isdigit() or not digest or not nonce:
        return None
    return float(stamp), int(size), digest
