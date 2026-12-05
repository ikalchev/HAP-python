"""Benchmark suite for the HAP-python accessory server.

See ``benchmarks/README.md`` for usage. The modules are:

* ``pyhap.client``: the mock HAP controller (client) speaking the real
  protocol: pair-verify, encrypted transport and EVENT push events.
* ``benchmarks.server``: the benchmark accessory server, run as a child
  process by the orchestrator.
* ``benchmarks.run``: CLI orchestrator producing JSON result files.
* ``benchmarks.compare``: A/B comparison of two result files.
* ``benchmarks.direct``: direct-call hot-path scripts and race repros that
  run against any checkout (base or head) via ``PYTHONPATH``; see
  ``benchmarks/direct/compare_refs.py``.
"""
