"""Shared file-watch plumbing for adapters (ADR 0059).

Two rules live here so every adapter follows them the same way:

* :data:`WATCH_EVENT_FILTER` — adapters react to files being created,
  modified or moved into place, and to nothing else. Passing the filter
  to ``observer.schedule`` keeps the kernel from queueing an event for
  every ``open()`` and ``close()`` under a watched tree, which is most of
  the traffic on a busy directory.
* :class:`WatchSet` — an adapter watches the directories it ingests
  from, not a whole workspace. A directory that does not exist yet, or
  that is deleted and created again, is picked up on the next
  :meth:`WatchSet.sync` instead of relying on a recursive watch of some
  parent to notice it.

Why it matters: an inotify watch costs one kernel watch per directory,
and the kernel's event queue is bounded (``fs.inotify.max_queued_events``,
16,384 by default). A recursive watch of an agent workspace that also
holds source checkouts and ``node_modules`` reached 200,000 directories
on one host; see the ADR for what happened next.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from watchdog.events import (
    FileCreatedEvent,
    FileModifiedEvent,
    FileMovedEvent,
    FileSystemEvent,
    FileSystemEventHandler,
)

logger = logging.getLogger(__name__)

#: The only events an adapter's handler acts on. Directory events are not
#: listed: watchdog adds its own bookkeeping for new subdirectories of a
#: recursive watch regardless of this filter.
WATCH_EVENT_FILTER: list[type[FileSystemEvent]] = [
    FileCreatedEvent,
    FileModifiedEvent,
    FileMovedEvent,
]


@dataclass(frozen=True)
class WatchTarget:
    """One directory to watch, with or without its subdirectories."""

    path: Path
    recursive: bool


def collapse_targets(targets: Iterable[WatchTarget]) -> list[WatchTarget]:
    """Drop targets another target already covers.

    A directory listed twice keeps its recursive form, and anything at
    or below a recursive target is dropped, so no directory is watched
    by two watches of the same observer. Order of first appearance is
    kept, which keeps logs and tests stable.
    """
    merged: dict[Path, bool] = {}
    for target in targets:
        merged[target.path] = merged.get(target.path, False) or target.recursive
    recursive_roots = [path for path, recursive in merged.items() if recursive]
    kept: list[WatchTarget] = []
    for path, recursive in merged.items():
        if any(root in path.parents for root in recursive_roots):
            continue
        kept.append(WatchTarget(path=path, recursive=recursive))
    return kept


def real_location(base: Path, path: Path) -> Path | None:
    """Where ``path`` really is, written below ``base`` as it was given.

    Symlinks in ``path`` are followed; ``base`` keeps the spelling the
    caller configured, so the paths in events (and the record refs built
    from them) look the way they did under a recursive watch of ``base``.
    ``None`` when the real location is outside ``base``. A path that does
    not exist yet resolves to itself.
    """
    try:
        relative = path.resolve().relative_to(base.resolve())
    except (OSError, ValueError):
        return None
    return base / relative


def _identity(path: Path) -> tuple[int, int] | None:
    """Device and inode of ``path`` when it is a directory, else ``None``."""
    try:
        stat = path.stat()
    except OSError:
        return None
    if not path.is_dir():
        return None
    return (stat.st_dev, stat.st_ino)


def _pin(path: Path) -> int | None:
    """Open ``path`` as a directory and return the descriptor, or ``None``.

    While the descriptor is open the kernel cannot hand the directory's
    inode to a new one, so "same inode" keeps meaning "same directory".
    Without it, ``rm -r memory && mkdir memory`` usually gives the new
    directory the old inode number, and the dead watch would look alive.
    """
    flag = getattr(os, "O_DIRECTORY", None)
    if flag is None:  # not POSIX; fall back to comparing ``stat`` results
        return None
    try:
        return os.open(path, os.O_RDONLY | flag)
    except OSError:
        return None


def _unpin(pin: int | None) -> None:
    if pin is None:
        return
    try:
        os.close(pin)
    except OSError:
        pass


@dataclass
class _Attached:
    identity: tuple[int, int]
    recursive: bool
    watch: Any
    pin: int | None


class WatchSet:
    """Keeps an observer's watches in step with a list of targets.

    ``sync`` is cheap enough to call on every poll tick: one ``stat`` per
    target. It attaches a watch for each target directory that exists
    and has none, replaces the watch of a directory that was deleted and
    created again (a watch follows the inode, so the old one would stay
    silent forever), and drops the watch of a directory that left the
    list. It returns the targets it attached on this call so the caller
    can read files that appeared before the watch did.

    A directory whose watch could not be attached is not tried again
    until it is replaced: on watchdog 4 and 6 every failed attempt leaks
    an inotify instance, and the usual cause (the user's inotify watch
    limit) does not clear by itself.

    Not thread-safe: call ``sync`` from one thread at a time.
    """

    def __init__(self, observer: Any, handler: FileSystemEventHandler) -> None:
        self._observer = observer
        self._handler = handler
        self._active: dict[Path, _Attached] = {}
        self._failed: dict[Path, tuple[tuple[int, int], bool]] = {}

    def sync(self, targets: Iterable[WatchTarget]) -> list[WatchTarget]:
        plan = collapse_targets(targets)
        planned = {target.path for target in plan}
        for stale in [path for path in self._active if path not in planned]:
            self._detach(stale)
        for stale in [path for path in self._failed if path not in planned]:
            del self._failed[stale]

        attached: list[WatchTarget] = []
        for target in plan:
            identity = _identity(target.path)
            current = self._active.get(target.path)
            if current is not None:
                if (
                    identity is not None
                    and current.identity == identity
                    and current.recursive == target.recursive
                ):
                    continue
                self._detach(target.path)
            if identity is None:
                self._failed.pop(target.path, None)
                continue
            if self._failed.get(target.path) == (identity, target.recursive):
                continue
            pin = _pin(target.path)
            if pin is not None:
                # The directory the descriptor holds is the one to compare
                # against later, even if the path was replaced just now.
                pinned = os.fstat(pin)
                identity = (pinned.st_dev, pinned.st_ino)
            try:
                watch = self._observer.schedule(
                    self._handler,
                    str(target.path),
                    recursive=target.recursive,
                    event_filter=WATCH_EVENT_FILTER,
                )
            except OSError as exc:
                # ENOSPC (out of inotify watches) and a directory that
                # vanished between the stat and the schedule both land
                # here. The periodic reconcile still ingests the files.
                _unpin(pin)
                self._failed[target.path] = (identity, target.recursive)
                logger.warning(
                    "could not watch %s: %s; not retried until the directory is "
                    "replaced or the daemon restarts",
                    target.path,
                    exc,
                )
                continue
            self._active[target.path] = _Attached(identity, target.recursive, watch, pin)
            attached.append(target)
        return attached

    def _detach(self, path: Path) -> None:
        entry = self._active.pop(path)
        _unpin(entry.pin)
        try:
            self._observer.unschedule(entry.watch)
        except (KeyError, OSError) as exc:
            logger.debug("unschedule of %s failed: %s", path, exc)

    def close(self) -> None:
        """Release the directory descriptors. The observer owns the watches."""
        for entry in self._active.values():
            _unpin(entry.pin)
        self._active.clear()
        self._failed.clear()

    @property
    def targets(self) -> list[WatchTarget]:
        """Targets that currently have a watch attached."""
        return [
            WatchTarget(path=path, recursive=entry.recursive)
            for path, entry in self._active.items()
        ]


def iter_target_files(target: WatchTarget, patterns: Iterable[str]) -> Iterator[Path]:
    """Files under ``target`` matching any glob in ``patterns``.

    Used after a late attach: whatever was written before the watch
    existed produced no event, so the caller queues these by hand.
    """
    seen: set[Path] = set()
    for pattern in patterns:
        matches = target.path.rglob(pattern) if target.recursive else target.path.glob(pattern)
        try:
            for path in matches:
                if path not in seen and path.is_file():
                    seen.add(path)
                    yield path
        except OSError as exc:
            logger.debug("listing %s failed: %s", target.path, exc)


__all__ = [
    "WATCH_EVENT_FILTER",
    "WatchSet",
    "WatchTarget",
    "collapse_targets",
    "iter_target_files",
    "real_location",
]
