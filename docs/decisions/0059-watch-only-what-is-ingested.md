# ADR 0059: Adapters watch only the directories they ingest from

Status: proposed. Date: 2026-12-01. Amends the OpenClaw adapter's watch setup
and bounds the `watchdog` dependency.

## Context

The OpenClaw adapter put one recursive watch on each configured workspace root
(and on the parent directory of each shared file). It reads far less than that:
`MEMORY.md`, `CLAUDE.md`, `extra_files`, and the `memory_dirs`, `skills_dirs`
and `session_dirs` of the layout. Everything else under the root produced
events that the handler threw away after classifying the path.

On Linux a recursive watch costs one kernel inotify watch per directory, and the
kernel's event queue is bounded (`fs.inotify.max_queued_events`, 16,384 by
default). An agent workspace that also holds source checkouts, git worktrees and
`node_modules` is large. On the maintainer's install the workspace had 199,698
directories; the adapter ingests from about 1,150 of them.

`pyproject.toml` asked for `watchdog>=4.0.0` with no upper bound. watchdog 7.1.0
added an overflow handler: when the kernel reports that the queue overflowed,
watchdog drops every watch below each recursive root and adds them all again by
walking the tree. On a tree with more directories than the queue holds, that
rebuild overflows the queue again, and the handler runs again. It never ends.

What happened on the maintainer's install (2026-11-27 to 2026-12-01):

- A reinstall resolved `watchdog` to 7.1.1. The first overflow came 84 minutes
  later. From then on the daemon logged `Inotify queue overflowed` and
  `reconciling recursive watches below <workspace>` every 13-15 seconds, day
  and night: 3,715 to 5,395 times a day for four days.
- The daemon used about 1.2 CPU cores continuously (0-15% of one core after the
  fix) and 4.6 GB of memory (1.9 GB after). A stack sample showed watchdog's
  dispatcher thread holding the GIL in `on_queue_overflow`.
- A restart did not clear it; the loop resumed four minutes later.
- Search and ingestion kept working. The cost was the CPU, the GIL time taken
  from search and ingest threads, and events lost during every overflow.

Reproduced outside Memstem with a script that builds a directory tree, starts
one recursive watch, forces exactly one overflow (the process is paused while
40,000 file events are written), then watches for 40 seconds and checks that a
file in a brand-new subdirectory is still reported:

| watchdog | Directories | Event filter | Overflow log lines in 40 s | CPU seconds | New file reported |
|---|---|---|---|---|---|
| 7.1.1 | 30,000 | none | 70 | 45.1 | no |
| 7.1.1 | 30,000 | create/modify/move | 128 | 40.4 | no |
| 7.1.1 | 3,000 | create/modify/move | 2 | 0.9 | yes |
| 7.1.0 | 30,000 | none | 166 | 40.3 | no |
| 7.0.0 | 30,000 | none | 0 | 0.7 | yes |
| 7.0.0 | 30,000 | create/modify/move | 0 | 0.4 | yes |
| 6.0.0 | 30,000 | none | 0 | 0.3 | yes |
| 6.0.0 | 30,000 | create/modify/move | 0 | 0.3 | yes |
| 4.0.0 | 30,000 | create/modify/move | 0 | 0.3 | yes |

Two things follow. The loop starts in 7.1.0 and depends on the size of the
watched tree, not on which events are requested: an event filter does not stop
it. And a small tree recovers on 7.1.1 after one rebuild. The filter result is
consistent with the kernel queueing one `IN_IGNORED` event for every watch that
is removed (inotify(7)), so removing more than 16,384 watches is enough to
overflow the queue again; that step was not traced.

Other installs on 7.1.1 with small watch counts (under 13,000) logged at most
two overflows in the same period and recovered.

## Decision

1. **The OpenClaw adapter watches what it ingests, not the workspace.** For each
   workspace the watch plan is: the directory holding each of `memory_md`,
   `claude_md` and `extra_files`, not recursive; each `memory_dirs`,
   `skills_dirs` and `session_dirs` entry, recursive. For each shared file, its
   parent directory, not recursive. The plan is built from the layout, so a new
   layout field that names a path must be added to it (a test pins the plan).
   Legacy mode, where the caller passes paths and there is no workspace config,
   still watches those paths as given.

   Symlinks are followed when the plan is built. A write through a linked
   `MEMORY.md` is reported in the directory that holds the real file, a
   recursive watch does not descend into a linked subdirectory, and watchdog 7.0
   does not follow a link given as the watch path. So each entry is watched at
   its real location inside the workspace, which is where the whole-workspace
   watch saw those events: record refs do not change. An entry that leads
   outside the workspace gets no watch; the path classifiers have always
   rejected such files.
2. **Directories that appear later are picked up.** A recursive watch of the
   root used to notice a `skills/` directory created after the daemon started.
   Now each poll tick (`trajectory_poll_seconds`, 30 s by default) compares the
   plan with what is watched: a configured directory that now exists gets a
   watch, one that was deleted and created again gets a fresh watch (a watch
   follows the inode), and the files already in it are queued, because nothing
   written before the watch existed produced an event. This is one `stat` per
   configured directory per tick, run in a worker thread so that attaching a
   large directory does not hold up the event loop. The shared helper is
   `adapters/watching.py`. Two details in it:

   - It keeps a directory descriptor open on every watched directory. After
     `rm -r memory && mkdir memory` a filesystem usually gives the new directory
     the old inode number (50 of 50 tries on ext4), and the old watch is dead;
     the open descriptor keeps the old inode from being reused, so the
     replacement is always seen as a different directory.
   - A directory whose watch could not be attached (typically the user's
     inotify watch limit) is not tried again until it is replaced or the daemon
     restarts. On watchdog 4 and 6 every failed attempt leaks an inotify
     instance, and a retry every tick would use up the user's instance limit
     within hours. The periodic reconcile still ingests the files.
3. **Every adapter passes an event filter.** Handlers act on file created,
   modified and moved events only, so `observer.schedule` is called with exactly
   those (`WATCH_EVENT_FILTER`) in the OpenClaw, Claude Code and Codex adapters.
   On watchdog 6 and 7 this keeps the kernel from queueing an event for every
   `open()` and `close()` under a watched tree. It lowers queue pressure; it is
   not the fix for the loop (see the table).
4. **`watchdog` is bounded to `>=4.0.0,<7.1`.** Decision 1 takes the
   maintainer's install from about 200,000 watches to about 1,150, well under
   the queue size, but a user can still configure a `session_dirs` or
   `memory_dirs` entry, or a Claude Code projects root, with more directories
   than the queue holds. The bound stays until watchdog's overflow handling is
   safe on a large tree or Memstem handles overflow itself. Raising it needs the
   reproduction above run against the new version.

## Consequences

- Nothing that was ingested stops being ingested. Paths outside the plan were
  already ignored by the handler; they no longer cost a kernel watch or an
  event.
- A file in a configured directory created after startup is ingested when the
  next tick attaches the watch, up to `trajectory_poll_seconds` later instead of
  at once. Files in directories that existed at startup are unchanged.
- On watchdog 6.x and 7.0 a queue overflow still loses the events that were in
  the queue, as it always has. The periodic reconcile
  (`adapters.reconcile_interval_seconds`) is what catches those files, as
  before. A much smaller watch set makes an overflow far less likely.
- An install that already has watchdog 7.1.x keeps it until Memstem is
  reinstalled or upgraded; `pip` then moves it to 7.0.x. Until then it is safe
  only if its watched trees are small.
- Other packages in the same environment that need watchdog 7.1 or later would
  conflict with the bound. None is known.
- Not changed, and still a gap: when the workspace path itself is a symlink,
  watchdog 7.0 puts the watch for top-level files on the link, so `MEMORY.md`
  and `CLAUDE.md` edits wait for the periodic reconcile. The whole-workspace
  watch had the same gap on 7.0. Configure the real path to avoid it.
- The adapter interface, storage and search are unchanged.

## Verification

- The reproduction table above (watchdog 4.0.0, 6.0.0, 7.0.0, 7.1.0 and 7.1.1,
  Linux 6.17, Python 3.12).
- `tests/adapters/test_watching.py` pins the event filter, the collapsing of
  overlapping targets, link resolution, and `WatchSet`: attach, late attach,
  re-attach after a directory is replaced (with and without inode reuse) or
  deleted, detach of a target that left the plan, no retry after a failed
  `schedule` call, and release of the descriptors.
- `tests/adapters/test_openclaw.py::TestWatchScope` pins the plan (never the
  workspace root recursively, links followed inside the workspace), checks
  against a live observer that an unrelated tree with nested directories gets
  no watch, and checks that a skill in a new subdirectory, a file moved into
  place, a directory created after startup, a directory replaced while running,
  a top-level file behind a link, a file directly inside a linked directory and
  a shared file are still ingested.
- The replaced-directory and link tests fail when the descriptor or the link
  resolution is switched off.
- The adapter tests pass on watchdog 4.0.0, 6.0.0 and 7.0.0.
