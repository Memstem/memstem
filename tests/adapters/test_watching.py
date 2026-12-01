"""Tests for the shared watch plumbing (ADR 0059)."""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any

import pytest
from watchdog.events import (
    FileCreatedEvent,
    FileModifiedEvent,
    FileMovedEvent,
    FileSystemEventHandler,
)

from memstem.adapters.watching import (
    WATCH_EVENT_FILTER,
    WatchSet,
    WatchTarget,
    collapse_targets,
    iter_target_files,
    real_location,
)


class _FakeObserver:
    """Records schedule/unschedule calls; hands back a token per watch."""

    def __init__(self) -> None:
        self.scheduled: list[tuple[str, bool, Any]] = []
        self.unscheduled: list[Any] = []
        self.fail_for: set[str] = set()
        self.attempts = 0

    def schedule(
        self, handler: Any, path: str, *, recursive: bool = False, event_filter: Any = None
    ) -> object:
        self.attempts += 1
        if path in self.fail_for:
            raise OSError(28, "No space left on device")
        self.scheduled.append((path, recursive, event_filter))
        return ("watch", path, len(self.scheduled))

    def unschedule(self, watch: Any) -> None:
        self.unscheduled.append(watch)


def _watch_set() -> tuple[WatchSet, _FakeObserver]:
    observer = _FakeObserver()
    return WatchSet(observer, FileSystemEventHandler()), observer


class TestEventFilter:
    def test_only_the_events_handlers_act_on(self) -> None:
        assert WATCH_EVENT_FILTER == [FileCreatedEvent, FileModifiedEvent, FileMovedEvent]


class TestCollapseTargets:
    def test_same_directory_twice_keeps_the_recursive_form(self, tmp_path: Path) -> None:
        targets = [
            WatchTarget(tmp_path, recursive=False),
            WatchTarget(tmp_path, recursive=True),
        ]
        assert collapse_targets(targets) == [WatchTarget(tmp_path, recursive=True)]

    def test_drops_anything_below_a_recursive_target(self, tmp_path: Path) -> None:
        targets = [
            WatchTarget(tmp_path / "memory" / "topics", recursive=True),
            WatchTarget(tmp_path / "memory", recursive=True),
            WatchTarget(tmp_path / "memory" / "notes", recursive=False),
            WatchTarget(tmp_path, recursive=False),
        ]
        assert collapse_targets(targets) == [
            WatchTarget(tmp_path / "memory", recursive=True),
            WatchTarget(tmp_path, recursive=False),
        ]

    def test_a_plain_parent_does_not_swallow_its_children(self, tmp_path: Path) -> None:
        targets = [
            WatchTarget(tmp_path, recursive=False),
            WatchTarget(tmp_path / "skills", recursive=True),
        ]
        assert collapse_targets(targets) == targets


class TestWatchSet:
    def test_attaches_existing_directories_with_the_event_filter(self, tmp_path: Path) -> None:
        (tmp_path / "memory").mkdir()
        watch_set, observer = _watch_set()
        attached = watch_set.sync(
            [WatchTarget(tmp_path, recursive=False), WatchTarget(tmp_path / "memory", True)]
        )
        assert [t.path for t in attached] == [tmp_path, tmp_path / "memory"]
        assert observer.scheduled == [
            (str(tmp_path), False, WATCH_EVENT_FILTER),
            (str(tmp_path / "memory"), True, WATCH_EVENT_FILTER),
        ]

    def test_missing_directory_is_attached_once_it_appears(self, tmp_path: Path) -> None:
        skills = tmp_path / "skills"
        watch_set, observer = _watch_set()
        targets = [WatchTarget(skills, recursive=True)]
        assert watch_set.sync(targets) == []
        assert observer.scheduled == []

        skills.mkdir()
        assert watch_set.sync(targets) == targets
        assert watch_set.sync(targets) == []  # already attached: no second watch
        assert len(observer.scheduled) == 1

    def test_a_file_at_the_target_path_is_not_watched(self, tmp_path: Path) -> None:
        (tmp_path / "skills").write_text("not a directory")
        watch_set, observer = _watch_set()
        assert watch_set.sync([WatchTarget(tmp_path / "skills", recursive=True)]) == []
        assert observer.scheduled == []

    def test_recreated_directory_gets_a_fresh_watch(self, tmp_path: Path) -> None:
        skills = tmp_path / "skills"
        skills.mkdir()
        watch_set, observer = _watch_set()
        targets = [WatchTarget(skills, recursive=True)]
        watch_set.sync(targets)
        first_watch = ("watch", str(skills), 1)

        # Move the old directory aside so the new one cannot reuse its inode.
        skills.rename(tmp_path / "skills.old")
        skills.mkdir()
        assert watch_set.sync(targets) == targets
        assert observer.unscheduled == [first_watch]
        assert len(observer.scheduled) == 2

    def test_deleted_directory_is_detached_and_reattached_later(self, tmp_path: Path) -> None:
        skills = tmp_path / "skills"
        skills.mkdir()
        watch_set, observer = _watch_set()
        targets = [WatchTarget(skills, recursive=True)]
        watch_set.sync(targets)

        shutil.rmtree(skills)
        assert watch_set.sync(targets) == []
        assert len(observer.unscheduled) == 1
        assert watch_set.targets == []

        skills.mkdir()
        assert watch_set.sync(targets) == targets

    def test_directory_replaced_between_syncs_gets_a_fresh_watch(self, tmp_path: Path) -> None:
        # ``rm -r skills && mkdir skills`` between two syncs. A filesystem
        # usually gives the new directory the inode the old one had, so the
        # set must not rely on the inode number alone.
        skills = tmp_path / "skills"
        skills.mkdir()
        watch_set, observer = _watch_set()
        targets = [WatchTarget(skills, recursive=True)]
        watch_set.sync(targets)

        shutil.rmtree(skills)
        skills.mkdir()
        assert watch_set.sync(targets) == targets
        assert len(observer.unscheduled) == 1
        assert len(observer.scheduled) == 2

    def test_target_that_left_the_plan_is_detached(self, tmp_path: Path) -> None:
        (tmp_path / "old").mkdir()
        (tmp_path / "new").mkdir()
        watch_set, observer = _watch_set()
        watch_set.sync([WatchTarget(tmp_path / "old", recursive=True)])

        attached = watch_set.sync([WatchTarget(tmp_path / "new", recursive=True)])
        assert attached == [WatchTarget(tmp_path / "new", recursive=True)]
        assert observer.unscheduled == [("watch", str(tmp_path / "old"), 1)]
        assert watch_set.targets == attached

    def test_failed_attach_is_not_retried_until_the_directory_is_replaced(
        self, tmp_path: Path
    ) -> None:
        # Each failed attempt leaks an inotify instance on watchdog 4 and 6,
        # so a directory that could not be watched is left alone.
        (tmp_path / "memory").mkdir()
        (tmp_path / "skills").mkdir()
        watch_set, observer = _watch_set()
        observer.fail_for = {str(tmp_path / "memory")}
        targets = [WatchTarget(tmp_path / "memory", True), WatchTarget(tmp_path / "skills", True)]
        assert watch_set.sync(targets) == [WatchTarget(tmp_path / "skills", True)]
        assert observer.attempts == 2

        observer.fail_for = set()
        assert watch_set.sync(targets) == []
        assert observer.attempts == 2  # no second attempt on the same directory

        (tmp_path / "memory").rename(tmp_path / "memory.old")
        (tmp_path / "memory").mkdir()
        assert watch_set.sync(targets) == [WatchTarget(tmp_path / "memory", True)]

    def test_close_releases_the_directory_descriptors(self, tmp_path: Path) -> None:
        (tmp_path / "memory").mkdir()
        watch_set, _observer = _watch_set()
        watch_set.sync([WatchTarget(tmp_path / "memory", True)])
        pins = [entry.pin for entry in watch_set._active.values() if entry.pin is not None]
        assert pins, "expected a directory descriptor on POSIX"

        watch_set.close()
        for pin in pins:
            with pytest.raises(OSError):
                os.fstat(pin)
        assert watch_set.targets == []


class TestRealLocation:
    def test_a_plain_path_is_returned_as_given(self, tmp_path: Path) -> None:
        (tmp_path / "memory").mkdir()
        assert real_location(tmp_path, tmp_path / "memory") == tmp_path / "memory"

    def test_a_missing_path_resolves_to_itself(self, tmp_path: Path) -> None:
        assert real_location(tmp_path, tmp_path / "skills") == tmp_path / "skills"

    def test_a_link_inside_the_base_is_followed(self, tmp_path: Path) -> None:
        (tmp_path / "data" / "memory").mkdir(parents=True)
        (tmp_path / "memory").symlink_to("data/memory")
        assert real_location(tmp_path, tmp_path / "memory") == tmp_path / "data" / "memory"

    def test_a_link_out_of_the_base_has_no_location(self, tmp_path: Path) -> None:
        (tmp_path / "elsewhere").mkdir()
        (tmp_path / "ws").mkdir()
        (tmp_path / "ws" / "memory").symlink_to(tmp_path / "elsewhere")
        assert real_location(tmp_path / "ws", tmp_path / "ws" / "memory") is None
        assert real_location(tmp_path / "ws", tmp_path / "ws" / ".." / "elsewhere") is None

    def test_the_base_keeps_its_configured_spelling(self, tmp_path: Path) -> None:
        (tmp_path / "real" / "memory").mkdir(parents=True)
        (tmp_path / "alias").symlink_to("real")
        alias = tmp_path / "alias"
        assert real_location(alias, alias / "memory") == alias / "memory"


class TestIterTargetFiles:
    def test_recursive_target_lists_nested_matches(self, tmp_path: Path) -> None:
        (tmp_path / "a" / "b").mkdir(parents=True)
        (tmp_path / "top.md").write_text("x")
        (tmp_path / "a" / "b" / "deep.md").write_text("x")
        (tmp_path / "a" / "skip.txt").write_text("x")
        found = sorted(iter_target_files(WatchTarget(tmp_path, recursive=True), ("*.md",)))
        assert found == [tmp_path / "a" / "b" / "deep.md", tmp_path / "top.md"]

    def test_plain_target_lists_only_its_own_files(self, tmp_path: Path) -> None:
        (tmp_path / "a").mkdir()
        (tmp_path / "top.md").write_text("x")
        (tmp_path / "a" / "deep.md").write_text("x")
        found = list(iter_target_files(WatchTarget(tmp_path, recursive=False), ("*.md",)))
        assert found == [tmp_path / "top.md"]

    def test_a_file_matching_two_patterns_is_listed_once(self, tmp_path: Path) -> None:
        (tmp_path / "s.trajectory.jsonl").write_text("{}")
        found = list(
            iter_target_files(
                WatchTarget(tmp_path, recursive=True), ("*.jsonl", "*.trajectory.jsonl")
            )
        )
        assert found == [tmp_path / "s.trajectory.jsonl"]
