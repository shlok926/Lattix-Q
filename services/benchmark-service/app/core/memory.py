import threading
from typing import Optional
import psutil


class PeakMemoryTracker:
    """Tracks peak RSS memory increase (in KB) over a baseline during a code block.

    Combines synchronous ``sample()`` calls with an optional background polling
    thread so transient allocate-then-release spikes inside an operation are
    captured rather than lost to endpoint-only subtraction.
    """

    def __init__(
        self,
        process: Optional[psutil.Process] = None,
        sample_interval: float = 0.002,
    ) -> None:
        self._process = process or psutil.Process()
        self._sample_interval = sample_interval
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._baseline_rss: int = 0
        self._max_rss: int = 0
        self._last_rss: int = 0

    def _read_rss(self) -> int:
        return int(self._process.memory_info().rss)

    def sample(self) -> int:
        """Read current RSS and update the observed high-water mark."""
        rss = self._read_rss()
        with self._lock:
            if rss > self._max_rss:
                self._max_rss = rss
            self._last_rss = rss
        return rss

    def _poll_loop(self) -> None:
        while not self._stop_event.wait(self._sample_interval):
            self.sample()

    def __enter__(self) -> "PeakMemoryTracker":
        baseline = self._read_rss()
        with self._lock:
            self._baseline_rss = baseline
            self._max_rss = baseline
            self._last_rss = baseline

        if self._sample_interval and self._sample_interval > 0:
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._poll_loop,
                name="peak-memory-sampler",
                daemon=True,
            )
            self._thread.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if self._thread is not None:
            self._stop_event.set()
            self._thread.join(timeout=1.0)
            self._thread = None
        self.sample()

    @property
    def peak_memory_kb(self) -> float:
        """Maximum observed RSS increase above baseline in kilobytes (KiB)."""
        with self._lock:
            return max(0.0, (self._max_rss - self._baseline_rss) / 1024.0)

    @property
    def net_rss_delta_kb(self) -> float:
        """Net RSS change between start and end in kilobytes (KiB)."""
        with self._lock:
            return max(0.0, (self._last_rss - self._baseline_rss) / 1024.0)
