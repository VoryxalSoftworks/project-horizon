"""Benchmark harness: every model change is measured on the same datasets with the same metrics.

A development tool, like `horizon.synthetic`: production code never imports it. The datasets manifest is
`benchmarks/datasets.toml`; `python -m horizon.benchmarks --help` lists the commands. Metrics and models
live in `horizon.ml`, which production uses too.
"""
