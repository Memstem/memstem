"""Bound orphan cleanup without imposing a time limit on connected clients."""

from __future__ import annotations

import os
import select
import signal
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager


@contextmanager
def watch_disconnect() -> Iterator[None]:
    """The SDK handles EOF. Also cover hangs and inherited pipe descriptors.

    Only installed by the stdio entry point, never by an embedded server.
    Poll hangups without consuming any protocol bytes. A pidfd watches the
    process, unlike a parent-death signal tied to a short-lived launcher thread.
    """
    if sys.platform != "linux":
        yield
        return

    poll = select.poll()
    poll.register(0, select.POLLHUP | select.POLLERR)
    parent = os.getppid()
    pidfd = None
    if parent > 1 and hasattr(os, "pidfd_open"):
        try:
            pidfd = os.pidfd_open(parent)
        except OSError:
            # Older kernels or container policies can deny pidfds.
            pass
        else:
            poll.register(pidfd, select.POLLIN)

    done = threading.Event()

    def watch() -> None:
        try:
            while not done.is_set():
                if (parent > 1 and os.getppid() != parent) or poll.poll(1000):
                    # Give the SDK time to finish normal EOF handling first.
                    if not done.wait(3):
                        os.kill(os.getpid(), signal.SIGTERM)
                        if not done.wait(5):
                            os._exit(1)  # stuck after disconnect and SIGTERM
                    return
        finally:
            if pidfd is not None:
                os.close(pidfd)

    threading.Thread(target=watch, name="mcp-disconnect", daemon=True).start()
    try:
        yield
    finally:
        done.set()
