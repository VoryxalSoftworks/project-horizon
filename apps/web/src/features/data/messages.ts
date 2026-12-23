import type { IntlShape } from "react-intl";

import type { BadgeTone } from "../../design-system";
import { catalogues, DEFAULT_LOCALE, type MessageId } from "../../i18n/locales";
import type { Batch, Upload } from "./api";

/** The message `prefix.name`, or undefined for a name of the API that this version has no words for. */
function known(prefix: string, name: string): MessageId | undefined {
  const id = `${prefix}.${name}`;
  return id in catalogues[DEFAULT_LOCALE] ? (id as MessageId) : undefined;
}

/** The message for an API problem code; codes without their own message get the generic one. */
export function errorMessage(code: string): MessageId {
  if (code === "invalid_grain") return "data.error.invalid_mapping";
  return known("data.error", code) ?? "data.error.generic";
}

export function rejectionMessage(reason: string): MessageId {
  return known("data.rejection", reason) ?? "data.rejection.other";
}

function named(prefix: string) {
  return (intl: IntlShape, name: string): string => {
    const id = known(prefix, name);
    return id === undefined ? name : intl.formatMessage({ id });
  };
}

/** The words for a dataset, a canonical column and a value it allows (a state's code stands for itself). */
export const datasetName = named("data.dataset");
export const columnName = named("data.column");
export const valueName = named("data.value");
export const statusName = named("data.status");

/** Where an upload is: its batch's status once it has one. */
export function statusOf(upload: Upload, batch?: Batch): string {
  return batch?.status ?? upload.batch?.status ?? upload.status;
}

export function statusTone(status: string): BadgeTone {
  if (status === "committed") return "success";
  if (status === "rejected" || status === "failed" || status === "quarantined") return "danger";
  return status === "inspected" ? "accent" : "neutral";
}
