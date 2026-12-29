import { useId } from "react";
import { useIntl } from "react-intl";
import { cx, focusRing } from "@horizon/web-kit/design-system";

import type { Role } from "./api";
import { roleName, ROLES } from "./messages";

export interface RoleChoiceProps {
  value: readonly Role[];
  onChange: (roles: Role[]) => void;
  /** Says that none is chosen. */
  missing: boolean;
}

/** The roles to give, each with what it lets a member do. */
export function RoleChoice({ value, onChange, missing }: RoleChoiceProps) {
  const intl = useIntl();
  const id = useId();
  return (
    <fieldset aria-describedby={missing ? `${id}-missing` : undefined}>
      <legend className="mb-2 text-sm font-medium">
        {intl.formatMessage({ id: "admin.members.roles" })}
      </legend>
      <ul className="grid gap-3 md:grid-cols-2">
        {ROLES.map((role) => (
          <li key={role} className="flex items-start gap-2">
            <input
              id={`${id}-${role}`}
              type="checkbox"
              className={cx("mt-1 accent-accent", focusRing)}
              checked={value.includes(role)}
              aria-describedby={`${id}-${role}-about`}
              onChange={(event) => {
                const { checked } = event.target;
                onChange(ROLES.filter((one) => (one === role ? checked : value.includes(one))));
              }}
            />
            <div>
              <label htmlFor={`${id}-${role}`} className="text-sm font-medium">
                {roleName(intl, role)}
              </label>
              <p id={`${id}-${role}-about`} className="text-sm text-fg-muted">
                {intl.formatMessage({ id: `admin.role.${role}.about` })}
              </p>
            </div>
          </li>
        ))}
      </ul>
      {missing && (
        <p id={`${id}-missing`} role="alert" className="mt-2 text-sm font-medium text-danger">
          {intl.formatMessage({ id: "admin.members.noRole" })}
        </p>
      )}
    </fieldset>
  );
}
