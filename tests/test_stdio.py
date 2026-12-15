"""A client may go away without closing every copy of its pipe."""

import subprocess
import sys

import pytest


@pytest.mark.skipif(sys.platform != "linux", reason="Linux stdio watchdog")
@pytest.mark.parametrize("parent_exit", [True, False])
def test_disconnect_ends_stuck_worker(parent_exit: bool) -> None:
    # The parent exits while we retain a writer, or we close the input
    # while the parent is alive. The worker never reads stdin.
    worker = """
from memstem.servers.stdio import watch_disconnect
import time
with watch_disconnect():
    print("watching", flush=True)
    time.sleep(15)
    print("timed out", flush=True)
"""
    parent = """
import subprocess, sys
p = subprocess.Popen([sys.executable, "-c", sys.argv[1]])
sys.stdin.readline()
"""
    cmd = [sys.executable, "-c", parent, worker] if parent_exit else [sys.executable, "-c", worker]
    with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as client:
        assert client.stdout and client.stdin
        assert client.stdout.readline() == b"watching\n"
        if parent_exit:
            client.stdin.write(b"exit\n")
            client.stdin.flush()
            assert client.wait(timeout=5) == 0
        else:
            client.stdin.close()
            assert client.wait(timeout=10) < 0
        assert client.stdout.read() == b""
