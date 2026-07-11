"""Reporting: the ValidationReport model and the machine / agent / human tiers.

``model``    — the typed report tree (suites -> gates -> provenance).
``envelope`` — the ``breakq.agent/2`` JSON envelope for ``--json`` mode.
``markdown`` — the human committee memo.
``tearsheet``— the self-contained HTML tearsheet (real distributions, no JS).
``workspace``— writes a ``runs/<id>/`` workspace via
               :class:`breakq.application.artifacts.RunWorkspace`.
"""
