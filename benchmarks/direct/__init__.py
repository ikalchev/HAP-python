"""Direct-call benchmarks and race repros for the driver's hot paths.

Unlike the top-level suite (real protocol over TCP), these scripts call the
driver's request handlers directly, so they run against *any* checkout:
point ``PYTHONPATH`` at the checkout under test and run the same script, e.g.
to compare a branch against a base ref see ``compare_refs.py``.

* ``common``: shared helpers - a driver with no sockets, a lightbulb.
* ``v01_read_race``: a read in flight while ``set_value`` lands (base+head).
* ``v02_restore``: a refused/timed-out write restoring over newer state
  (head only, needs delegates).
* ``v03_restore_legacy``: same with a legacy setter (base+head).
* ``v04_perf``: hot-path timing, same script for base and head.
* ``compare_refs``: run these against a base ref and this checkout, print a
  side-by-side table.
"""
