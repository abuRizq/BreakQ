"""The eight evidence suites.

Each suite implements the two-phase protocol in :mod:`.base`: ``plan()``
returns the evaluation tasks it needs (the kernel executes them, deduplicated
and in parallel), ``evaluate()`` turns the returned records into a
:class:`SuiteReport` of machine-checkable gates.
"""
