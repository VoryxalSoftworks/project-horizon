/** Asks for a tenant, in two steps: what it is called, then what will be created. Only the second one sends. */
import { Link, useNavigate } from "@tanstack/react-router";
import { useState } from "react";
import { useIntl } from "react-intl";
import { Card, TextField } from "@horizon/web-kit/design-system";
import { ActionForm, ApiError } from "@horizon/web-kit/lib";

import { useConsole } from "../../auth/SignIn";
import { requestTenant, type Wanted } from "./api";
import { askError, codeOf } from "./words";

/** What the service takes. */
const SLUG = /^[a-z][a-z0-9-]{2,39}$/;
const NAME_LENGTH = 200;
/** Refusals that are about the slug, and are said at its field. */
const ABOUT_SLUG = ["tenant_slug_taken", "tenant_request_open", "invalid_slug"];

export function NewTenantPage() {
  const intl = useIntl();
  const { api } = useConsole();
  const navigate = useNavigate();
  const [draft, setDraft] = useState<Wanted>({ slug: "", name: "" });
  const [wanted, setWanted] = useState<Wanted>();
  const [refused, setRefused] = useState<string>();

  const send = async (one: Wanted) => {
    setRefused(undefined);
    try {
      const { id } = await requestTenant(api, one);
      await navigate({ to: "/tenant-requests/$requestId", params: { requestId: id } });
    } catch (error) {
      const code = codeOf(error instanceof ApiError ? error : new ApiError("unexpected"));
      setRefused(code);
      if (ABOUT_SLUG.includes(code)) setWanted(undefined);
    }
  };

  return (
    <div className="flex max-w-2xl flex-col gap-4">
      <h1 className="text-2xl font-semibold">{intl.formatMessage({ id: "tenantRequests.new" })}</h1>
      <Card>
        {wanted === undefined ? (
          <NameForm
            draft={draft}
            refused={refused}
            onDraft={(next) => {
              setDraft(next);
              setRefused(undefined);
            }}
            onReview={setWanted}
            onClose={() => void navigate({ to: "/tenants" })}
          />
        ) : (
          <ActionForm
            label={intl.formatMessage({ id: "tenantRequests.reviewTitle" })}
            action={intl.formatMessage({ id: "tenantRequests.confirm" })}
            closeLabel={intl.formatMessage({ id: "change.back" })}
            code={refused}
            message={askError}
            onSubmit={() => send(wanted)}
            onClose={() => {
              setRefused(undefined);
              setWanted(undefined);
            }}
          >
            <dl className="grid gap-4 sm:grid-cols-2">
              {(["name", "slug"] as const).map((field) => (
                <div key={field}>
                  <dt className="text-fg-muted">
                    {intl.formatMessage({ id: `tenants.${field}` })}
                  </dt>
                  <dd className="font-medium wrap-anywhere">{wanted[field]}</dd>
                </div>
              ))}
            </dl>
            <p className="font-medium text-warning">
              {intl.formatMessage({ id: "tenantRequests.slugStays" })}
            </p>
            <p className="text-fg-muted">{intl.formatMessage({ id: "tenantRequests.audited" })}</p>
          </ActionForm>
        )}
      </Card>
      <Link
        to="/tenant-requests"
        activeOptions={{ exact: true }}
        className="self-start text-accent underline"
      >
        {intl.formatMessage({ id: "tenantRequests.title" })}
      </Link>
    </div>
  );
}

function NameForm({
  draft,
  refused,
  onDraft,
  onReview,
  onClose,
}: {
  draft: Wanted;
  /** Why the service did not take the slug that is typed. */
  refused?: string;
  onDraft: (draft: Wanted) => void;
  onReview: (wanted: Wanted) => void;
  onClose: () => void;
}) {
  const intl = useIntl();
  const [isChecked, setChecked] = useState(false); // errors show from the first try on
  const name = draft.name.trim();
  const isSlug = SLUG.test(draft.slug);
  const isName = name !== "" && name.length <= NAME_LENGTH;
  const slugError = refused ?? (isChecked && !isSlug ? "invalid_slug" : undefined);
  return (
    <ActionForm
      label={intl.formatMessage({ id: "tenantRequests.new" })}
      action={intl.formatMessage({ id: "tenantRequests.review" })}
      message={askError}
      onSubmit={() => {
        if (isSlug && isName) onReview({ slug: draft.slug, name });
        else setChecked(true);
        return Promise.resolve();
      }}
      onClose={onClose}
    >
      <TextField
        label={intl.formatMessage({ id: "tenants.name" })}
        hint={intl.formatMessage({ id: "tenantRequests.nameHint" })}
        error={
          isChecked && !isName
            ? intl.formatMessage({ id: "tenantRequests.error.invalid_tenant_name" })
            : undefined
        }
        value={draft.name}
        autoComplete="off"
        onChange={(event) => {
          onDraft({ ...draft, name: event.target.value });
        }}
      />
      <TextField
        label={intl.formatMessage({ id: "tenants.slug" })}
        hint={intl.formatMessage({ id: "tenantRequests.slugHint" })}
        error={
          slugError === undefined ? undefined : intl.formatMessage({ id: askError(slugError) })
        }
        value={draft.slug}
        autoCapitalize="none"
        autoComplete="off"
        spellCheck={false}
        onChange={(event) => {
          onDraft({ ...draft, slug: event.target.value.trim().toLowerCase() });
        }}
      />
    </ActionForm>
  );
}
