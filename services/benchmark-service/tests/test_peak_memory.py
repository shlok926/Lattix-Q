import gc
import json
import sys
import time
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# Ensure services/benchmark-service is on sys.path for `app.*` imports
SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from app.core.memory import PeakMemoryTracker
from app.core.models import AlgoBenchmark
from app.core.exporter import to_csv
from app.core.runner import BenchmarkRunner
from app.benchmarks import (
    aes_bench,
    dilithium_bench,
    ecc_bench,
    falcon_bench,
    kyber_bench,
    rsa_bench,
    sphincs_bench,
)


class FakeProcess:
    """Controllable psutil.Process stand-in for deterministic RSS testing."""

    def __init__(self, initial_rss: int) -> None:
        self.rss = initial_rss

    def memory_info(self) -> SimpleNamespace:
        return SimpleNamespace(rss=self.rss)


# ---------------------------------------------------------------------------
# 1. Unit tests for PeakMemoryTracker
# ---------------------------------------------------------------------------


def test_tracker_captures_allocate_then_release_via_sample():
    baseline = 100 * 1024 * 1024  # 100 MiB
    spike = 8 * 1024 * 1024       # +8 MiB
    proc = FakeProcess(baseline)

    with PeakMemoryTracker(process=proc, sample_interval=0) as tracker:
        proc.rss = baseline + spike
        tracker.sample()
        # Memory released back to baseline before exit
        proc.rss = baseline

    assert tracker.net_rss_delta_kb == 0.0
    assert tracker.peak_memory_kb == pytest.approx(spike / 1024.0)


def test_tracker_background_poller_captures_spike_without_manual_sample():
    baseline = 50 * 1024 * 1024
    spike = 4 * 1024 * 1024
    proc = FakeProcess(baseline)

    with PeakMemoryTracker(process=proc, sample_interval=0.001) as tracker:
        proc.rss = baseline + spike
        time.sleep(0.02)  # Allow background thread to poll
        proc.rss = baseline

    assert tracker.net_rss_delta_kb == 0.0
    assert tracker.peak_memory_kb == pytest.approx(spike / 1024.0)


def test_tracker_clamps_to_zero_when_rss_only_decreases():
    baseline = 100 * 1024 * 1024
    proc = FakeProcess(baseline)

    with PeakMemoryTracker(process=proc, sample_interval=0) as tracker:
        proc.rss = baseline - (5 * 1024 * 1024)
        tracker.sample()

    assert tracker.peak_memory_kb == 0.0
    assert tracker.net_rss_delta_kb == 0.0


def test_tracker_records_maximum_across_multiple_spikes():
    baseline = 60 * 1024 * 1024
    proc = FakeProcess(baseline)

    with PeakMemoryTracker(process=proc, sample_interval=0) as tracker:
        proc.rss = baseline + (2 * 1024 * 1024)
        tracker.sample()
        proc.rss = baseline + (12 * 1024 * 1024)
        tracker.sample()
        proc.rss = baseline + (5 * 1024 * 1024)
        tracker.sample()
        proc.rss = baseline

    assert tracker.peak_memory_kb == pytest.approx((12 * 1024 * 1024) / 1024.0)


def test_tracker_stops_thread_cleanly_on_exception():
    baseline = 40 * 1024 * 1024
    spike = 3 * 1024 * 1024
    proc = FakeProcess(baseline)

    tracker = PeakMemoryTracker(process=proc, sample_interval=0.001)
    with pytest.raises(RuntimeError, match="boom"):
        with tracker:
            proc.rss = baseline + spike
            tracker.sample()
            proc.rss = baseline
            raise RuntimeError("boom")

    assert tracker._thread is None
    assert tracker.peak_memory_kb == pytest.approx(spike / 1024.0)


def test_tracker_real_process_allocate_and_release():
    with PeakMemoryTracker(sample_interval=0.002) as tracker:
        # Allocate and touch ~24 MiB so OS commits pages to RSS
        buf = bytearray(24 * 1024 * 1024)
        for i in range(0, len(buf), 4096):
            buf[i] = 1
        tracker.sample()
        del buf
        gc.collect()

    assert tracker.peak_memory_kb > 1024.0


# ---------------------------------------------------------------------------
# 2. Issue #104 regression tests for run_kyber_benchmark (both branches)
# ---------------------------------------------------------------------------


def _make_fake_oqs_kem(proc: FakeProcess, baseline: int, spike: int):
    class FakeKEM:
        def __init__(self, alg_name: str) -> None:
            self.details = {
                "length_public_key": 1184,
                "length_secret_key": 2400,
                "length_ciphertext": 1088,
            }

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_val, exc_tb):
            return False

        def generate_keypair(self) -> bytes:
            proc.rss = baseline + spike
            return b"pk"

        def encap_secret(self, pub_key: bytes):
            return b"ct", b"ss"

        def decap_secret(self, ciphertext: bytes) -> bytes:
            # Release memory before the final RSS read
            proc.rss = baseline
            return b"ss"

    return SimpleNamespace(KeyEncapsulation=FakeKEM)


def test_kyber_oqs_branch_reports_nonzero_peak_after_allocate_release(monkeypatch):
    baseline = 100 * 1024 * 1024
    spike = 6 * 1024 * 1024
    proc = FakeProcess(baseline)

    monkeypatch.setattr(kyber_bench, "HAS_OQS", True)
    monkeypatch.setattr(kyber_bench, "oqs", _make_fake_oqs_kem(proc, baseline, spike), raising=False)
    monkeypatch.setattr("app.core.memory.psutil.Process", lambda: proc)

    result = kyber_bench.run_kyber_benchmark(variant=768, iterations=3)

    assert isinstance(result, AlgoBenchmark)
    assert result.algorithm == "Kyber-768"
    assert result.category == "Post-Quantum"
    assert result.nist_security_level == 3
    assert result.post_quantum_security_bits == 192
    assert result.quantum_safe is True
    assert result.pk_size_bytes == 1184
    assert result.sk_size_bytes == 2400
    assert result.ct_size_bytes == 1088
    assert result.peak_memory_kb == pytest.approx(spike / 1024.0)


def test_kyber_fallback_branch_reports_nonzero_peak_after_allocate_release(monkeypatch):
    baseline = 100 * 1024 * 1024
    spike = 5 * 1024 * 1024
    proc = FakeProcess(baseline)
    calls = {"n": 0}

    def fake_uniform(a, b):
        calls["n"] += 1
        # Spike during the first iteration, then return to baseline before exit
        if calls["n"] <= 3:
            proc.rss = baseline + spike
        else:
            proc.rss = baseline
        return 1.0

    monkeypatch.setattr(kyber_bench, "HAS_OQS", False)
    monkeypatch.setattr("app.core.memory.psutil.Process", lambda: proc)
    monkeypatch.setattr("random.uniform", fake_uniform)

    result = kyber_bench.run_kyber_benchmark(variant=512, iterations=3)

    assert result.algorithm == "Kyber-512"
    assert result.nist_security_level == 1
    assert result.peak_memory_kb == pytest.approx(spike / 1024.0)


@pytest.mark.parametrize("variant,expected_level", [(512, 1), (768, 3), (1024, 5)])
def test_kyber_real_execution_all_variants(variant: int, expected_level: int):
    result = kyber_bench.run_kyber_benchmark(variant=variant, iterations=3)
    assert result.algorithm == f"Kyber-{variant}"
    assert result.nist_security_level == expected_level
    assert result.peak_memory_kb >= 0.0
    assert result.keygen_ms > 0.0
    assert result.encrypt_ms > 0.0
    assert result.decrypt_ms > 0.0


# ---------------------------------------------------------------------------
# 3. Sibling benchmarks allocate-then-release regression & smoke tests
# ---------------------------------------------------------------------------


def _make_fake_oqs_sig(proc: FakeProcess, baseline: int, spike: int):
    class FakeSig:
        def __init__(self, alg_name: str) -> None:
            self.details = {
                "length_public_key": 1952,
                "length_secret_key": 4000,
                "length_signature": 3293,
            }

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_val, exc_tb):
            return False

        def generate_keypair(self) -> bytes:
            proc.rss = baseline + spike
            return b"pk"

        def sign(self, message: bytes) -> bytes:
            return b"sig"

        def verify(self, message: bytes, signature: bytes, pub_key: bytes) -> bool:
            proc.rss = baseline
            return True

    return SimpleNamespace(Signature=FakeSig)


@pytest.mark.parametrize(
    "module,fn_name,kwargs",
    [
        (dilithium_bench, "run_dilithium_benchmark", {"level": 3, "iterations": 3}),
        (falcon_bench, "run_falcon_benchmark", {"variant": 512, "iterations": 3}),
        (sphincs_bench, "run_sphincs_benchmark", {"variant": "sha2_128f", "iterations": 3}),
    ],
)
def test_pqc_signature_benchmarks_capture_peak_after_release(monkeypatch, module, fn_name, kwargs):
    baseline = 80 * 1024 * 1024
    spike = 4 * 1024 * 1024
    proc = FakeProcess(baseline)

    monkeypatch.setattr(module, "HAS_OQS", True)
    monkeypatch.setattr(module, "oqs", _make_fake_oqs_sig(proc, baseline, spike), raising=False)
    monkeypatch.setattr("app.core.memory.psutil.Process", lambda: proc)

    result = getattr(module, fn_name)(**kwargs)
    assert result.peak_memory_kb == pytest.approx(spike / 1024.0)


@pytest.mark.parametrize(
    "module,fn_name,kwargs",
    [
        (rsa_bench, "run_rsa_benchmark", {"key_size": 2048, "iterations": 2}),
        (ecc_bench, "run_ecc_benchmark", {"curve_bits": 256, "iterations": 2}),
        (aes_bench, "run_aes_benchmark", {"key_size": 256, "iterations": 2}),
    ],
)
def test_classical_benchmarks_capture_peak_after_release(monkeypatch, module, fn_name, kwargs):
    baseline = 90 * 1024 * 1024
    spike = 7 * 1024 * 1024
    proc = FakeProcess(baseline)
    real_tracker_cls = PeakMemoryTracker
    call_count = {"n": 0}

    class SpikingTracker(real_tracker_cls):
        def sample(self) -> int:
            call_count["n"] += 1
            if call_count["n"] == 1:
                proc.rss = baseline + spike
            else:
                proc.rss = baseline
            return super().sample()

    monkeypatch.setattr("app.core.memory.psutil.Process", lambda: proc)
    monkeypatch.setattr(module, "PeakMemoryTracker", SpikingTracker)

    result = getattr(module, fn_name)(**kwargs)
    assert result.peak_memory_kb == pytest.approx(spike / 1024.0)


def test_all_benchmarks_real_smoke():
    results = [
        aes_bench.run_aes_benchmark(256, iterations=2),
        ecc_bench.run_ecc_benchmark(256, iterations=2),
        rsa_bench.run_rsa_benchmark(2048, iterations=2),
        kyber_bench.run_kyber_benchmark(768, iterations=2),
        dilithium_bench.run_dilithium_benchmark(3, iterations=2),
        falcon_bench.run_falcon_benchmark(512, iterations=2),
        sphincs_bench.run_sphincs_benchmark("sha2_128f", iterations=2),
    ]
    assert len(results) == 7
    for r in results:
        assert isinstance(r, AlgoBenchmark)
        assert r.peak_memory_kb >= 0.0


# ---------------------------------------------------------------------------
# 4. Integration tests: exporter & BenchmarkRunner
# ---------------------------------------------------------------------------


def test_exporter_csv_includes_peak_memory_kb():
    bench = kyber_bench.run_kyber_benchmark(768, iterations=2)
    csv_out = to_csv([asdict(bench)])
    assert "peak_memory_kb" in csv_out
    assert "Kyber-768" in csv_out


@pytest.mark.asyncio
async def test_runner_full_suite_stores_peak_memory_kb():
    mock_redis = MagicMock()
    mock_redis.setex = AsyncMock()

    with patch("app.core.runner.redis.from_url", return_value=mock_redis):
        runner = BenchmarkRunner()
        results = await runner.run_full_suite()

    assert len(results) == 7
    kyber_entry = next(r for r in results if r["algorithm"] == "Kyber-768")
    assert "peak_memory_kb" in kyber_entry
    assert kyber_entry["peak_memory_kb"] >= 0.0
    mock_redis.setex.assert_awaited_once()
    key, ttl, payload = mock_redis.setex.await_args.args
    assert key == "bench:latest"
    assert ttl == 900
    parsed = json.loads(payload)
    assert len(parsed) == 7
