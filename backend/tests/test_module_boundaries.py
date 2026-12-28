"""Module boundaries (repository-structure §2) are enforced by the import-linter contracts in pyproject.toml.

Each test copies `src/horizon` to a temporary directory, adds modules from the template and, where it
tests a rule, one import that breaks it, then runs `lint-imports` with the real contracts on the copy.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
ROOT = BACKEND.parent
CONTRACTS = BACKEND / "pyproject.toml"
sys.path.insert(0, str(ROOT / "tools"))

import new_module  # noqa: E402


def lint_imports(src: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - argv is the test interpreter and paths it built
        [
            sys.executable,
            "-c",
            "from importlinter.cli import lint_imports_command; lint_imports_command()",
            "--config",
            str(CONTRACTS),
            "--no-cache",
        ],
        cwd=src.parent,
        env={**os.environ, "PYTHONPATH": str(src)},
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.fixture
def src(tmp_path: Path) -> Path:
    """A copy of src/ with two modules generated from the template: ledger and scenarios."""
    copy = tmp_path / "src"
    shutil.copytree(BACKEND / "src", copy, ignore=shutil.ignore_patterns("__pycache__"))
    for module in ("ledger", "scenarios"):
        new_module.create_module(module, copy / "horizon/modules")
    return copy


def add(src: Path, relative: str, code: str) -> None:
    path = src / "horizon" / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(code, encoding="utf-8")


def assert_broken(result: subprocess.CompletedProcess[str], contract: str) -> None:
    assert result.returncode != 0, result.stdout
    assert f"{contract} BROKEN" in result.stdout, result.stdout


def test_repository_keeps_every_contract() -> None:
    result = lint_imports(BACKEND / "src")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "8 kept, 0 broken" in result.stdout


def test_the_gateway_may_not_import_a_module_beyond_ingestions_api(src: Path) -> None:
    (src / "horizon_gateway/rogue.py").write_text(
        "from horizon.modules.ingestion.infrastructure import agents_table\n", encoding="utf-8"
    )
    assert_broken(lint_imports(src), "The gateway imports only core and ingestion's api.py (ADR-0014)")


CONSOLE = "The console imports only core and three modules' api.py (ADR-0031)"


@pytest.mark.parametrize(
    "statement",
    ["from horizon.modules.planning import api", "from horizon.modules.billing.infrastructure import usage_tables"],
)
def test_the_admin_console_may_not_import_business_modules(src: Path, statement: str) -> None:
    (src / "horizon_console/rogue.py").write_text(f"{statement}\n", encoding="utf-8")
    assert_broken(lint_imports(src), CONSOLE)


@pytest.mark.slow
def test_generated_module_has_section_2_layout_and_passes_contracts(src: Path) -> None:
    module_dir = src / "horizon/modules/scenarios"
    for part in ("api.py", "events.py", "domain", "application", "infrastructure", "http", "workflows", "tests"):
        assert (module_dir / part).exists(), part

    result = lint_imports(src)
    assert result.returncode == 0, result.stdout + result.stderr

    own_tests = subprocess.run(  # noqa: S603 - argv is the test interpreter and paths it built
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "--rootdir",
            str(src),
            str(module_dir / "tests"),
        ],
        cwd=src,
        env={**os.environ, "PYTHONPATH": str(src)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert own_tests.returncode == 0, own_tests.stdout + own_tests.stderr


def test_importing_another_modules_api_is_allowed(src: Path) -> None:
    add(src, "modules/scenarios/application/use_case.py", "from horizon.modules.ledger import api\n")

    assert lint_imports(src).returncode == 0


@pytest.mark.parametrize(
    "target",
    ["horizon.modules.ledger.domain.errors", "horizon.modules.ledger.infrastructure", "horizon.modules.ledger"],
)
def test_cross_module_internal_import_is_rejected(src: Path, target: str) -> None:
    add(src, "modules/scenarios/application/use_case.py", f"import {target}\n")

    assert_broken(lint_imports(src), "Modules import each other only through api.py (rule 1)")


@pytest.mark.parametrize(
    "statement",
    [
        "from horizon.modules.scenarios import infrastructure",
        "from horizon.modules.scenarios.http import router",
        "import fastapi",
        "import sqlalchemy",
        "from horizon.core import readiness",  # reaches sqlalchemy, redis and boto3 indirectly
    ],
)
def test_domain_importing_infrastructure_or_framework_is_rejected(src: Path, statement: str) -> None:
    add(src, "modules/scenarios/domain/model.py", f"{statement}\n")

    assert_broken(lint_imports(src), "domain/ imports no infrastructure, http, workflows or framework (rule 2)")


def test_core_importing_a_module_is_rejected(src: Path) -> None:
    add(src, "core/uses_a_module.py", "from horizon.modules.ledger import api\n")

    assert_broken(lint_imports(src), "core/ imports no module (rule 3)")


# Provider SDKs only in horizon.core.platform (ADR-0017, 13-hosting-substrates-and-sandbox §3).
PROVIDER_SDKS = "Provider SDKs only in horizon.core.platform (ADR-0017)"


@pytest.mark.parametrize("sdk", ["boto3", "botocore", "oci"])
@pytest.mark.parametrize("where", ["modules/ledger/infrastructure/store.py", "core/files.py", "entrypoints/job.py"])
def test_provider_sdk_outside_platform_breaks_the_contract(src: Path, sdk: str, where: str) -> None:
    add(src, where, f"import {sdk}\n")

    assert_broken(lint_imports(src), PROVIDER_SDKS)


@pytest.mark.parametrize("where", ["core/platform/oci_vault.py", "core/platform/__init__.py"])
@pytest.mark.parametrize("sdk", ["boto3", "botocore", "oci"])
def test_provider_sdk_inside_platform_keeps_the_contract(src: Path, where: str, sdk: str) -> None:
    add(src, where, f"import {sdk}\n")

    result = lint_imports(src)
    assert result.returncode == 0, result.stdout + result.stderr


def test_code_that_uses_an_adapter_keeps_the_contract(src: Path) -> None:
    # The SDK stays behind the adapter: importing the adapter is the intended way to reach the provider.
    add(
        src,
        "modules/ledger/infrastructure/files.py",
        "from horizon.core.platform.object_storage import ObjectStorage\n",
    )

    result = lint_imports(src)
    assert result.returncode == 0, result.stdout + result.stderr


# Binding a tenant without a context is reserved to tenant creation (08-multi-tenancy-and-security §4.1).
PROVISIONING = "Tenants are bound only by the unit of work, provisioning, admin"


@pytest.mark.parametrize(
    "where",
    ["modules/ledger/application/use_case.py", "modules/tenancy/http/router.py", "core/jobs.py", "entrypoints/job.py"],
)
@pytest.mark.parametrize(
    "statement",
    [
        "from horizon.core.provisioning import provisioning_transaction",
        "from horizon.core.tenant_binding import bound_transaction",
    ],
)
def test_binding_a_tenant_outside_the_unit_of_work_and_tenancy_breaks_the_contract(
    src: Path, where: str, statement: str
) -> None:
    add(src, where, f"{statement}\n")

    assert_broken(lint_imports(src), PROVISIONING)


def test_tenant_creation_may_not_bind_a_tenant_directly(src: Path) -> None:
    add(src, "modules/tenancy/application/onboarding.py", "from horizon.core.tenant_binding import bound_transaction\n")

    assert_broken(lint_imports(src), PROVISIONING)


@pytest.mark.parametrize(
    "where", ["modules/tenancy/application/onboarding.py", "modules/tenancy/application/__init__.py"]
)
def test_tenant_creation_may_bind_the_new_tenant(src: Path, where: str) -> None:
    add(src, where, "from horizon.core import provisioning\n")

    result = lint_imports(src)
    assert result.returncode == 0, result.stdout + result.stderr


OPERATOR = "Only commands and the console make an operator's tenant context"


@pytest.mark.parametrize(
    "where",
    [
        "modules/tenancy/application/onboarding.py",
        "modules/ledger/http/router.py",
        "core/jobs.py",
        "entrypoints/api.py",
    ],
)
def test_an_operator_context_outside_the_operator_commands_breaks_the_contract(src: Path, where: str) -> None:
    add(src, where, "from horizon.core.operator import operator_context\n")

    assert_broken(lint_imports(src), OPERATOR)


def test_only_the_consoles_identity_makes_its_tenant_context(src: Path) -> None:
    (src / "horizon_console/rogue.py").write_text(
        "from horizon.core.operator import operator_context\n", encoding="utf-8"
    )
    assert_broken(lint_imports(src), OPERATOR)
