"""The web app has words for every dataset, column, allowed value, status, refusal and quality rule the ingestion API can name
(issues #21 and #394). Its own tests check that its three catalogues have the same messages, so one is enough here."""

from __future__ import annotations

import json
import re
from pathlib import Path

from horizon.core.canonical.contracts import CONTRACTS
from horizon.modules.ingestion.domain.readiness import WEIGHTS
from horizon.modules.ingestion.domain.uploads import BatchStatus, Rejection, UploadStatus

ROOT = Path(__file__).resolve().parents[2]
CATALOGUE = ROOT / "apps/web/src/i18n/en.json"
QUALITY = ("core/canonical/validation.py", "modules/ingestion/domain/quality.py")  # where the rules are named
RULE = re.compile(r'(?:found\.\w+\(|_add\(findings,|Finding\()\s*"(\w+)"')
UNLABELLED = {("locations", "state")}  # its values are the states' own codes


def test_the_web_app_has_words_for_what_ingestion_names() -> None:
    needed = {f"data.dataset.{name}" for name in CONTRACTS}
    for contract in CONTRACTS.values():
        for column in contract.columns:
            needed.add(f"data.column.{column.name}")
            if (contract.name, column.name) not in UNLABELLED:
                needed |= {f"data.value.{value}" for value in column.allowed}
    needed |= {f"data.status.{status.value}" for status in (*UploadStatus, *BatchStatus)}
    needed |= {f"data.rejection.{reason.value}" for reason in Rejection}

    rules = {
        rule
        for file in QUALITY
        for rule in RULE.findall((ROOT / "backend/src/horizon" / file).read_text(encoding="utf-8"))
    }
    assert {"empty_text", "gaps", "future_period", "duplicate_key"} <= rules, "the scan finds every way to name a rule"
    needed |= {f"data.rule.{rule}" for rule in rules}
    needed |= {f"data.readiness.part.{part}" for part in WEIGHTS}

    assert needed - json.loads(CATALOGUE.read_text(encoding="utf-8")).keys() == set()
