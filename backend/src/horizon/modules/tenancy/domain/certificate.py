"""The certificate of a tenant's erasure (ADR-0028): a document for the locked copy, and the same in Portuguese for the
customer. It says what was erased, what is kept and until when, and what it does not prove."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from horizon.core.retention import BACKUP_DAYS, KEPT_AFTER_ERASURE
from horizon.modules.tenancy.domain.closing import Closing
from horizon.modules.tenancy.domain.erasure import Erasure
from horizon.modules.tenancy.domain.tenant import Tenant

FORMAT = 1
YEARS = 5
NOT_PROVED = (
    "Files that the customer downloaded or received",
    "Disk space that PostgreSQL has not used again: the rows are deleted, and the space is reused later",
    "Workflow histories: encrypted, until the retention of the environment ends",
    "Sign-in and administration events of the identity provider, for 30 days",
    "Technical logs, which can hold the tenant's id and no business data",
)

_KEPT_PT = {
    "audit.events": "Registro de auditoria: quem fez o quê e quando, com ids e sem nomes",
    "billing.invoice_lines": "Itens das faturas",
    "billing.invoices": "Faturas: o que foi cobrado e o vencimento",
    "billing.usage_daily": "Uso diário, que sustenta o que foi cobrado",
    "billing.usage_warnings": "Avisos de uso, que sustentam o que foi cobrado",
    "core.due_work": "Data da próxima verificação do que é guardado",
    "tenancy.closings": "Registro do pedido de encerramento",
    "tenancy.erasures": "Registro da eliminação",
    "tenancy.retention_holds": "Registro de um bloqueio de eliminação",
}
_SHARED = "users_of_other_tenants"  # as the record of an erasure names them
_STORES_PT = {
    "postgresql": "Banco de dados (PostgreSQL)",
    "clickhouse": "Banco analítico (ClickHouse)",
    "lake": "Arquivos",
    "identity_provider": "Contas de acesso",
}
_NOT_PROVED_PT = (
    "Arquivos que o cliente baixou ou recebeu",
    "Espaço em disco ainda não reutilizado pelo PostgreSQL: as linhas foram apagadas, e o espaço é reusado depois",
    "Históricos de processamento: cifrados, até o fim da retenção do ambiente",
    "Eventos de acesso e administração do provedor de identidade, por 30 dias",
    "Registros técnicos, que podem conter o id do cliente e não têm dados de negócio",
)


@dataclass(frozen=True, slots=True)
class Facts:
    """What the database says it still has of the tenant."""

    kept: Mapping[str, int]  # rows by table
    last_usage: date | None
    last_invoice: date | None  # when the last one was due
    addresses_until: datetime | None  # None: no event has an address or a browser
    held_by: str | None  # the reference of a retention hold, which keeps all of it longer

    @classmethod
    def of(cls, found: Mapping[str, Any]) -> Facts:
        usage, invoice, addresses = found["last_usage"], found["last_invoice"], found["addresses_until"]
        return cls(
            found["kept"],
            None if usage is None else date.fromisoformat(usage),
            None if invoice is None else date.fromisoformat(invoice),
            None if addresses is None else datetime.fromisoformat(addresses),
            found["held_by"],
        )


def certificate(tenant: Tenant, closing: Closing, erasure: Erasure, facts: Facts, *, issued_at: datetime) -> bytes:
    """The document, as it is locked: JSON whose SHA-256 the audit log keeps."""
    assert erasure.erased_at is not None, "the database refuses a certificate of an erasure that is not over"
    until = {
        "audit.events": _years_after_month(issued_at.date()),  # the certificate's own event is the last one
        "billing.invoice_lines": _years_after_month(facts.last_invoice),
        "billing.invoices": _years_after_month(facts.last_invoice),
        "billing.usage_daily": _years_after_month(facts.last_usage),
        "billing.usage_warnings": _years_after_month(facts.last_usage),
        "core.due_work": _years_after(issued_at),
        "tenancy.closings": _years_after(issued_at),
        "tenancy.erasures": _years_after(issued_at),
        "tenancy.retention_holds": None,
    }
    document = {
        "format": FORMAT,
        "tenant": {"id": str(tenant.id), "slug": tenant.slug, "name": tenant.name},
        "closing": {
            "id": str(closing.id),
            "reference": closing.reference,
            "closed_at": _at(closing.closed_at),
            "erase_after": _at(closing.erase_after),
        },
        "erasure": {
            "begun_at": _at(erasure.begun_at),
            "last_found_at": _at(erasure.found_at),
            "nothing_found_since": _at(erasure.erased_at),
        },
        "held_when_it_began": erasure.held,
        "looked_again_at": _at(issued_at),
        "kept": [
            {
                "what": table,
                "rows": facts.kept[table],
                "why": kept.why,
                "how_long": kept.how_long,
                "until": until[table],
                "legal_basis": kept.basis,
            }
            for table, kept in KEPT_AFTER_ERASURE.items()
            if facts.kept.get(table)
        ],
        "addresses_and_browsers_until": None if facts.addresses_until is None else _at(facts.addresses_until),
        "kept_longer_by_the_hold": facts.held_by,
        "deletion_of_what_is_kept": "Once a month, after these dates, and once a day for addresses "
        "and browsers. The audit log goes by whole months, for every tenant at once, and a hold of any tenant "
        "delays it",
        "backups_until": (erasure.erased_at.astimezone(UTC).date() + timedelta(days=BACKUP_DAYS + 1)).isoformat(),
        "does_not_prove": list(NOT_PROVED),
        "issued_at": _at(issued_at),
    }
    return json.dumps(document, ensure_ascii=False, indent=2).encode()


def in_portuguese(body: bytes, sha256: str) -> str:
    """The certificate for the customer, from the locked document alone."""
    found = json.loads(body)
    lines = [
        "CERTIFICADO DE ELIMINAÇÃO DE DADOS",
        "",
        f"Cliente: {found['tenant']['name']} ({found['tenant']['slug']}), id {found['tenant']['id']}",
        f"Pedido: {found['closing']['reference']}",
        f"Encerramento do acesso: {_dia(found['closing']['closed_at'])}",
        f"Início da eliminação: {_dia(found['erasure']['begun_at'])}",
        f"Nada mais encontrado desde: {_dia(found['erasure']['nothing_found_since'])}",
        f"Última verificação e emissão: {_dia(found['issued_at'])}",
        "",
        "O QUE FOI ELIMINADO",
    ]
    kept = set(KEPT_AFTER_ERASURE)
    for store, held in found["held_when_it_began"].items():
        lines.append(f"- {_STORES_PT[store]}:")
        rows = {name: count for name, count in held.items() if count and name not in kept}
        if store == "identity_provider":  # who is of another tenant too kept the account
            lines.append(f"    contas excluídas: {rows.get('users', 0)}")
            lines.append(f"    contas de usuários de outros clientes, só desvinculadas: {rows.get(_SHARED, 0)}")
            continue
        lines += [f"    {name}: {_quanto(count)}" for name, count in rows.items()] or ["    nada"]
    lines += [
        "A verificação final procurou de novo em todos esses lugares e não encontrou nada além do que segue.",
        "",
        "O QUE É GUARDADO, ATÉ QUANDO E POR QUÊ",
    ]
    for each in found["kept"]:
        until = f"até {_dia(each['until'])}" if each["until"] else "enquanto durar o bloqueio"
        lines.append(f"- {_KEPT_PT[each['what']]} ({each['rows']} registros): {until}.")
    if found["addresses_and_browsers_until"]:
        lines.append(
            f"- Endereço IP e navegador no registro de auditoria: até {_dia(found['addresses_and_browsers_until'])}."
        )
    if found["kept_longer_by_the_hold"]:
        lines.append(f"- Um bloqueio ({found['kept_longer_by_the_hold']}) mantém esses registros por mais tempo.")
    lines += [
        "A exclusão desses registros roda uma vez por mês, depois dessas datas, e a de endereços e navegadores, "
        "uma vez por dia. A do registro de auditoria é feita por mês inteiro, e um bloqueio de qualquer cliente a "
        "adia.",
        "Base legal: Código Civil, arts. 1.194 e 206, §5º, I; LGPD, arts. 6º, X, 16, I e 37; Marco Civil da Internet, "
        "art. 15.",
        "",
        "CÓPIAS DE SEGURANÇA",
        f"Não são editadas. A última que pode conter dados do cliente deixa de existir até "
        f"{_dia(found['backups_until'])}. Se uma cópia for restaurada antes disso, a eliminação é refeita.",
        "",
        "O QUE ESTE CERTIFICADO NÃO COMPROVA",
        *(f"- {each}" for each in _NOT_PROVED_PT),
        "",
        f"SHA-256 do documento original: {sha256}",
        "",
    ]
    return "\n".join(lines)


def _at(when: datetime) -> str:
    return when.astimezone(UTC).isoformat(timespec="microseconds")


def _years_after(when: datetime) -> str:
    return (when.astimezone(UTC).date() + timedelta(days=YEARS * 365 + 2)).isoformat()


def _years_after_month(day: date | None) -> str | None:
    """The first day after the retention of a record of this day: `YEARS` after its month ended."""
    if day is None:
        return None
    return date(day.year + YEARS + day.month // 12, day.month % 12 + 1, 1).isoformat()


def _dia(value: str) -> str:
    return date.fromisoformat(value[:10]).strftime("%d/%m/%Y")


def _quanto(count: int | Mapping[str, int]) -> str:
    if isinstance(count, Mapping):
        return f"{count['objects']} arquivos, {count['bytes']} bytes"
    return str(count)
