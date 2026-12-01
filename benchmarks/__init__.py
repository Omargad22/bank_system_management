"""Benchmark suite package for the Bank System Management Engine."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from benchmarks.benchmark_10k import BenchmarkReport, format_report, run_benchmark

__all__ = ["BenchmarkReport", "format_report", "run_benchmark"]


def __getattr__(name: str) -> Any:
    """Lazily expose benchmark symbols without pre-loading benchmark_10k during -m runs."""
    if name in __all__:
        from benchmarks import benchmark_10k

        return getattr(benchmark_10k, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
