"""The web app has words for every dataset, column, allowed value, status and refusal the ingestion API can name
(issue #394). Its own tests check that its three catalogues have the same messages, so one is enough here."""

from __future__ import annotations

import json
from pathlib import Path

from horizon.core.canonical.contracts import CONTRACTS
from horizon.modules.ingestion.domain.uploads import BatchStatus, Rejection, UploadStatus

CATALOGUE = Path(__file__).resolve().parents[2] / "apps/web/src/i18n/en.json"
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

    assert needed - json.loads(CATALOGUE.read_text(encoding="utf-8")).keys() == set()
