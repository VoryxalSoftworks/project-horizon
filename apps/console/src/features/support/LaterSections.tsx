/** The sections that version 2 of the approved list added (issue 595): plans, schedules, settings and connections. Each is one
 * view, read when somebody opens it. */
import { useState, type ReactNode } from "react";
import { useIntl } from "react-intl";
import { Card } from "@horizon/web-kit/design-system";
import {
  Failure,
  MoreButton,
  useFormat,
  usePages,
  type Page,
  type Pages,
} from "@horizon/web-kit/lib";

import type { ConsoleApi } from "../../api/client";
import { useConsole } from "../../auth/SignIn";
import {
  lookAtAgents,
  lookAtDeliveries,
  lookAtMappings,
  lookAtPlans,
  lookAtSchedules,
  lookAtSettings,
  lookAtVersions,
  lookAtWebhooks,
  supportError,
  type AccessKey,
  type SupportSchedule,
} from "./api";
import { PlanNumbers } from "./Numbers";
import {
  Detail,
  Fact,
  Json,
  Listed,
  Named,
  NUMBERS_SINCE,
  Row,
  Time,
  useRefusal,
  type Column,
  type SectionProps,
} from "./parts";

type Look<T> = (api: ConsoleApi, key: AccessKey, cursor?: string) => Promise<Page<T>>;

interface ListProps<T> extends SectionProps {
  title: "plans" | "schedules" | "agents" | "mappings" | "webhooks" | "deliveries";
  columns: readonly Column[];
  look: Look<T>;
  children: (item: T) => ReactNode;
}

/** A list read a page at a time, each page once. */
function List<T>({ access, onRefused, title, columns, look, children }: ListProps<T>) {
  const intl = useIntl();
  const { api } = useConsole();
  const [round, setRound] = useState(0);
  const pages: Pages<T> = usePages((cursor) => look(api, access, cursor), String(round));
  useRefusal(pages.code, onRefused);
  return (
    <Listed
      title={intl.formatMessage({ id: `support.${title}` })}
      columns={columns}
      pages={pages}
      onRetry={() => {
        setRound((before) => before + 1);
      }}
    >
      {pages.items.map(children)}
    </Listed>
  );
}

export function Plans(props: SectionProps) {
  const [opened, setOpened] = useState<string>();
  const numbers = props.covers >= NUMBERS_SINCE;
  return (
    <List
      {...props}
      title="plans"
      look={lookAtPlans}
      columns={[
        "plan",
        "name",
        "scope",
        "status",
        "run",
        "created",
        "submitted",
        "review",
        "published",
        "closed",
        ...(numbers ? (["more"] as const) : []),
      ]}
    >
      {(plan) => (
        <Row
          key={plan.id}
          id={plan.id}
          cells={[
            plan.name,
            `${plan.scope}, v${String(plan.version)}`,
            <Named key="s" prefix="support.status" name={plan.status} why={null} />,
            <span key="r" className="font-mono text-xs">
              {plan.run_id}
            </span>,
            <Time key="c" at={plan.created_at} />,
            <Time key="u" at={plan.submitted_at} />,
            <Time key="d" at={plan.review_due_at} />,
            <Time key="p" at={plan.published_at} />,
            <Time key="f" at={plan.frozen_at ?? plan.superseded_at ?? plan.freezes_at} />,
          ]}
          more={numbers ? "support.numbers" : undefined}
          isOpen={opened === plan.id}
          onToggle={() => {
            setOpened((before) => (before === plan.id ? undefined : plan.id));
          }}
        >
          <PlanNumbers {...props} versionId={plan.id} runId={plan.run_id} />
        </Row>
      )}
    </List>
  );
}

export function Schedules(props: SectionProps) {
  return (
    <List
      {...props}
      title="schedules"
      look={lookAtSchedules}
      columns={["scope", "when", "status", "next", "attempts", "changed"]}
    >
      {(schedule) => (
        <Row
          key={schedule.scope}
          id={schedule.scope}
          cells={[
            <When key="w" schedule={schedule} />,
            <Named
              key="s"
              prefix="support.status"
              name={schedule.paused ? "paused" : "active"}
              why={null}
            />,
            <Time key="n" at={schedule.next_start_at} />,
            schedule.failed_starts ?? "—",
            <Time key="u" at={schedule.updated_at} />,
          ]}
        />
      )}
    </List>
  );
}

const A_MONDAY = Date.UTC(2024, 0, 1);

function When({ schedule }: { schedule: SupportSchedule }) {
  const intl = useIntl();
  const { weekday, at_time: at, time_zone: zone } = schedule;
  const time = `${at.slice(0, 5)} (${zone})`;
  if (weekday === null) return intl.formatMessage({ id: "support.daily" }, { time });
  const day = intl.formatDate(A_MONDAY + weekday * 86_400_000, {
    weekday: "long",
    timeZone: "UTC",
  });
  return intl.formatMessage({ id: "support.weekly" }, { day, time });
}

export function TenantSettings({ access, onRefused }: SectionProps) {
  const intl = useIntl();
  const { api } = useConsole();
  const { number } = useFormat();
  const standard = intl.formatMessage({ id: "support.tenant.standard" });
  const days = (value: number | null) =>
    value === null
      ? standard
      : intl.formatMessage({ id: "support.tenant.days" }, { days: number(value) });
  const share = (value: number) => intl.formatNumber(value, { maximumFractionDigits: 4 });
  const pair = (low: number | null, high: number | null) =>
    low === null || high === null ? standard : `${share(low)} · ${share(high)}`;
  return (
    <Card title={intl.formatMessage({ id: "support.tenantSettings" })}>
      <Detail id="settings" load={() => lookAtSettings(api, access)} onRefused={onRefused}>
        {(found) => (
          <dl className="flex flex-col gap-3">
            <Fact name="support.tenant.integrity">
              {found.referential_integrity ?? standard}
              <Since at={found.quality_changed_at} />
            </Fact>
            <Fact name="support.tenant.classes">
              {pair(found.a_share, found.b_share)}
              <Since at={found.segmentation_changed_at} />
            </Fact>
            <Fact name="support.tenant.variation">{pair(found.x_limit, found.y_limit)}</Fact>
            <Fact name="support.tenant.levels">
              {found.service_levels === null ? standard : <Json value={found.service_levels} />}
            </Fact>
            <Fact name="support.tenant.leadTime">
              {found.lead_time_deviation_days === null
                ? days(found.lead_time_days)
                : `${days(found.lead_time_days)} ± ${days(found.lead_time_deviation_days)}`}
              <Since at={found.inventory_changed_at} />
            </Fact>
            <Fact name="support.tenant.review">{days(found.review_days)}</Fact>
          </dl>
        )}
      </Detail>
    </Card>
  );
}

/** When it was saved last; nothing for what never was. */
function Since({ at }: { at: string | null }) {
  const intl = useIntl();
  if (at === null) return null;
  const when = intl.formatDate(at, { dateStyle: "short", timeStyle: "short" });
  return ` (${intl.formatMessage({ id: "support.tenant.saved" }, { when })})`;
}

export function Agents(props: SectionProps) {
  return (
    <List
      {...props}
      title="agents"
      look={lookAtAgents}
      columns={["agent", "name", "status", "version", "seen", "certificate", "created"]}
    >
      {(agent) => (
        <Row
          key={agent.id}
          id={agent.id}
          cells={[
            agent.name,
            <Named key="s" prefix="support.status" name={agent.status} why={null} />,
            agent.version ?? "—",
            <Time key="l" at={agent.last_seen_at} />,
            <Time key="e" at={agent.certificate_expires_at ?? agent.enrolment_expires_at} />,
            <Time key="c" at={agent.created_at} />,
          ]}
        />
      )}
    </List>
  );
}

export function Mappings(props: SectionProps) {
  const [opened, setOpened] = useState<string>();
  const { day } = useFormat();
  return (
    <List
      {...props}
      title="mappings"
      look={lookAtMappings}
      columns={["mapping", "name", "agent", "dataset", "status", "version", "ran", "more"]}
    >
      {(mapping) => (
        <Row
          key={mapping.id}
          id={mapping.id}
          cells={[
            mapping.name,
            <span key="a" className="font-mono text-xs">
              {mapping.agent_id}
            </span>,
            <span key="f" className="whitespace-nowrap">
              {mapping.feeds}
            </span>,
            <Named key="s" prefix="support.status" name={mapping.status} why={null} />,
            `${String(mapping.approved_version ?? "—")} / ${String(mapping.latest_version)}`,
            <span key="r">
              <Time at={mapping.ran_at} />
              {mapping.run_code !== null &&
                `, v${String(mapping.run_version)}: ${[mapping.run_code, mapping.run_database_code].filter(Boolean).join(" ")}`}
              {mapping.read_through !== null && `, ${day(mapping.read_through)}`}
            </span>,
          ]}
          more="support.versions"
          isOpen={opened === mapping.id}
          onToggle={() => {
            setOpened((before) => (before === mapping.id ? undefined : mapping.id));
          }}
        >
          <Versions {...props} mappingId={mapping.id} />
        </Row>
      )}
    </List>
  );
}

function Versions({ access, onRefused, mappingId }: SectionProps & { mappingId: string }) {
  const intl = useIntl();
  const { api } = useConsole();
  const [round, setRound] = useState(0);
  const pages = usePages(
    (cursor) => lookAtVersions(api, access, mappingId, cursor),
    `${mappingId} ${String(round)}`,
  );
  useRefusal(pages.code, onRefused);
  return (
    <div className="flex flex-col gap-3">
      <p>{intl.formatMessage({ id: "support.versionsHint" })}</p>
      {pages.state === "loading" && (
        <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
      )}
      {pages.state === "failed" && (
        <Failure
          code={pages.code ?? "unexpected"}
          message={supportError}
          onRetry={() => {
            setRound((before) => before + 1);
          }}
        />
      )}
      {pages.items.map((one) => (
        <section key={one.version}>
          <p className="font-medium">
            v{one.version}, <Time at={one.created_at} />
            {one.approved_at !== null && (
              <>
                {" "}
                ({intl.formatMessage({ id: "support.approvedAt" })} <Time at={one.approved_at} />)
              </>
            )}
          </p>
          <Json value={one.definition} />
        </section>
      ))}
      {pages.items.length > 0 && <MoreButton pages={pages} message={supportError} />}
    </div>
  );
}

export function Webhooks(props: SectionProps) {
  return (
    <List
      {...props}
      title="webhooks"
      look={lookAtWebhooks}
      columns={["webhook", "host", "events", "failing", "disabled", "created"]}
    >
      {(webhook) => (
        <Row
          key={webhook.id}
          id={webhook.id}
          cells={[
            webhook.host,
            webhook.events.join(", "),
            <Time key="f" at={webhook.failing_since} />,
            <Time key="d" at={webhook.disabled_at} />,
            <Time key="c" at={webhook.created_at} />,
          ]}
        />
      )}
    </List>
  );
}

export function Deliveries(props: SectionProps) {
  return (
    <List
      {...props}
      title="deliveries"
      look={lookAtDeliveries}
      columns={["delivery", "webhook", "event", "status", "attempts", "answer", "next", "created"]}
    >
      {(delivery) => (
        <Row
          key={delivery.id}
          id={delivery.id}
          cells={[
            <span key="w" className="font-mono text-xs">
              {delivery.webhook_id}
            </span>,
            <span key="e" className="whitespace-nowrap">
              {delivery.event_type}
            </span>,
            <Named
              key="s"
              prefix="support.status"
              name={delivery.status}
              why={delivery.error_code}
            />,
            delivery.attempts,
            delivery.response_status ?? "—",
            <Time key="n" at={delivery.next_attempt_at} />,
            <Time key="c" at={delivery.created_at} />,
          ]}
        />
      )}
    </List>
  );
}
