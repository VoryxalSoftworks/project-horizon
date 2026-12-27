"""The daily audit activities, on the audit worker's `horizon-audit` queue, and the metrics its alerts read
(infra/observability/alerts/audit.yaml, 12-observability §3).

- `horizon.audit.seal.last_success` and `horizon.audit.check.last_success`: when the tenant's last seal and check
  finished, in Unix seconds. They stop advancing when a run fails or never starts, so their age is the alert.
- `horizon.audit.clear.last_success`: when no address older than 6 months was left to clear, or a hold kept them.
- `horizon.audit.check.findings`: what checks found, by kind. It names no tenant: the log line of a finding does.

The gauges carry the tenant's id, unlike the platform's other metrics: one tenant whose seal stops must not hide
behind the others'. That is one series per tenant, once a day.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from opentelemetry import metrics
from temporalio import activity
from temporalio.exceptions import ApplicationError

from horizon.core.auditing import not_audited
from horizon.core.tenancy import TENANT_ID_ATTRIBUTE, TenantContext, current_tenant
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.application.integrity import SealBlocked, check_period, last_closed_day, seal_pending
from horizon.modules.audit.application.retention import clear_addresses, drop_expired_month
from horizon.modules.audit.domain.address import last_look
from horizon.modules.audit.domain.integrity import Finding, FindingKind
from horizon.modules.audit.domain.schedule import CHECKED_DAYS
from horizon.modules.audit.infrastructure.digests import DigestStore
from horizon.modules.audit.workflows.daily_audit import CHECK, CLEAR, DROP_MONTH, SEAL, AuditInput

logger = logging.getLogger("horizon.audit")


def _tenant() -> TenantContext:
    context = current_tenant()  # bound by the worker's interceptor from the verified grant
    if context is None:
        raise ApplicationError("no tenant context: activities run behind TenantGrantInterceptor", non_retryable=True)
    return context


class AuditActivities:
    def __init__(self, unit_of_work: UnitOfWork, digests: DigestStore) -> None:
        self._unit_of_work = unit_of_work
        self._digests = digests
        meter = metrics.get_meter("horizon.audit")
        self._sealed = meter.create_gauge(
            "horizon.audit.seal.last_success", unit="s", description="When the tenant's last seal finished"
        )
        self._checked = meter.create_gauge(
            "horizon.audit.check.last_success", unit="s", description="When the tenant's last check finished"
        )
        self._cleared = meter.create_gauge(
            "horizon.audit.clear.last_success",
            unit="s",
            description="When the tenant last had no address past its 6 months, or was on hold",
        )
        self._findings = meter.create_counter(
            "horizon.audit.check.findings", description="Audit days or events that do not match their digest"
        )
        for kind in FindingKind:  # each series starts at 0, so its first finding is an increase
            self._findings.add(0, {"kind": kind.value})

    @activity.defn(name=SEAL)
    @not_audited("writes digests of the audit log to the audit bucket; no business change")
    async def seal(self, arg: AuditInput) -> int:
        """Seal every closed day that has no digest yet; how many."""
        context, now = _tenant(), datetime.now(UTC)
        try:
            result = await seal_pending(self._unit_of_work, self._digests, context, now=now)
        except SealBlocked as error:  # asking again cannot change it: a person must look
            raise ApplicationError(str(error), type="audit_seal_blocked", non_retryable=True) from None
        self._sealed.set(now.timestamp(), {TENANT_ID_ATTRIBUTE: str(context.tenant_id)})
        return len(result.sealed)

    @activity.defn(name=CHECK)
    @not_audited("reads the audit log and its digests")
    async def check(self, arg: AuditInput) -> int:
        """Compare the last days, and those whose addresses are about to go, with their digests; how many findings."""
        context, now = _tenant(), datetime.now(UTC)
        end = last_closed_day(now)
        findings: list[Finding] = []
        for period in (last_look(now), (end - timedelta(days=CHECKED_DAYS - 1), end)):
            checked = await check_period(self._unit_of_work, self._digests, context, *period, now=now)
            findings += checked.findings
        for finding in findings:
            self._findings.add(1, {"kind": finding.kind.value})
            logger.error(
                "audit check found a mismatch",
                extra={
                    "tenant_id": str(finding.tenant_id),
                    "day": finding.day.isoformat(),
                    "kind": finding.kind.value,
                    "event_id": None if finding.event_id is None else str(finding.event_id),
                },
            )
        self._checked.set(now.timestamp(), {TENANT_ID_ATTRIBUTE: str(context.tenant_id)})
        return len(findings)

    @activity.defn(name=CLEAR)
    @not_audited("the log's own retention, daily for every tenant: the events themselves show it")
    async def clear(self, arg: AuditInput) -> int:
        """Clear the addresses and browsers of events older than 6 months; of how many events."""
        context, now = _tenant(), datetime.now(UTC)
        done = await clear_addresses(self._unit_of_work, context, clock=now)
        if done.more:
            logger.warning("audit addresses left for tomorrow", extra={"tenant_id": str(context.tenant_id)})
        else:
            self._cleared.set(now.timestamp(), {TENANT_ID_ATTRIBUTE: str(context.tenant_id)})
        return done.cleared

    @activity.defn(name=DROP_MONTH)
    @not_audited("a month belongs to every tenant: audit.dropped_months records it")
    async def drop_month(self, arg: AuditInput) -> str:
        """Drop the log's oldest month once it ended 5 years ago; what was done."""
        done = await drop_expired_month(self._unit_of_work, _tenant(), clock=datetime.now(UTC))
        if done.month is not None:
            logger.info("audit month dropped", extra={"month": done.month.isoformat()})
        return done.outcome


def worker_activities(unit_of_work: UnitOfWork, digests: DigestStore) -> Sequence[Callable[..., Any]]:
    activities = AuditActivities(unit_of_work, digests)
    return [activities.seal, activities.check, activities.clear, activities.drop_month]
