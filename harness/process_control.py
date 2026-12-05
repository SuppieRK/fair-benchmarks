"""Own Linux workload processes through launch, signal handling, and exit accounting."""

import os
import select
import signal
import subprocess
import threading
from contextlib import contextmanager
from math import ceil
from time import monotonic, monotonic_ns, sleep, time_ns

CHILD_SIGNALS = (signal.SIGINT, signal.SIGALRM, signal.SIGHUP, signal.SIGTERM)


@contextmanager
def process_transition(signums=(signal.SIGALRM, signal.SIGHUP, signal.SIGTERM)):
    """Defer control handlers while recording process ownership or evidence."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    handlers = {}
    pending = {}

    def defer(signum, frame):
        pending.setdefault(signum, frame)

    try:
        for signum in signums:
            handler = signal.getsignal(signum)
            if callable(handler):
                signal.signal(signum, defer)
                handlers[signum] = handler
        yield
    finally:
        for signum, handler in handlers.items():
            signal.signal(signum, handler)
        for signum, frame in pending.items():
            handlers[signum](signum, frame)


class ObservedChild:
    """Keep one owner for reaping and retain Linux resource usage exactly once."""

    def __init__(self, process, on_exit):
        self.process = process
        self.on_exit = on_exit
        self.exit_usage = None
        self.exit_wait = "nonblocking wait4"

    @property
    def pid(self):
        return self.process.pid

    @property
    def returncode(self):
        return self.process.returncode

    def poll(self):
        if self.returncode is not None:
            return self.returncode
        with process_transition(CHILD_SIGNALS):
            pid, status, usage = os.wait4(self.pid, os.WNOHANG)
            if pid:
                self.process.returncode = os.waitstatus_to_exitcode(status)
                self.exit_usage = {
                    "pid": pid,
                    "exit_code": self.returncode,
                    "observed_exit": {"monotonic_ns": monotonic_ns(), "utc_ns": time_ns()},
                    "cpu_seconds": usage.ru_utime + usage.ru_stime,
                    "peak_rss_kib": usage.ru_maxrss,
                    "scope": "wait4 workload PID and reaped descendants",
                    "exit_wait": self.exit_wait,
                }
                self.on_exit(self.exit_usage)
        return self.returncode

    def wait(self, timeout=None):
        if self.returncode is not None:
            return self.returncode
        deadline = None if timeout is None else monotonic() + timeout
        descriptor = None
        try:
            with process_transition(CHILD_SIGNALS):
                try:
                    descriptor = os.pidfd_open(self.pid)
                except AttributeError, OSError:
                    pass
            if descriptor is not None:
                self.exit_wait = "pidfd"
                poller = select.poll()
                poller.register(descriptor, select.POLLIN)
                remaining_ms = (
                    None if deadline is None else max(0, ceil((deadline - monotonic()) * 1000))
                )
                poller.poll(remaining_ms)
                if self.poll() is not None:
                    return self.returncode
        finally:
            if descriptor is not None:
                os.close(descriptor)

        self.exit_wait = "periodic wait4"
        while self.poll() is None:
            delay = 0.05 if deadline is None else min(0.05, deadline - monotonic())
            if delay <= 0:
                raise subprocess.TimeoutExpired(self.process.args, timeout)
            sleep(delay)
        return self.returncode
