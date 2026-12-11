"""Public interface of the ingestion module: service functions and DTOs.

This is the only file other modules may import (repository-structure §2, enforced by import-linter).
Every public function takes a `TenantContext` once tenancy exists and has a docstring that states its
intent and invariants.
"""

__all__: list[str] = []
