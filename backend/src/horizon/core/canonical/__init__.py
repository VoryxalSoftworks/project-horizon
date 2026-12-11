"""The canonical data model's datasets: what every connector produces and every reader expects
(01-domain-model §2 and §4.1, docs/03-engineering/canonical-contracts.md).

`contracts` defines them (pure Python); `validation` checks an Arrow table against one. They live in core
because more than one module speaks them: catalog stores the master data, ingestion validates uploads,
forecasting reads the facts.
"""
