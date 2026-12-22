import type { MessageId } from "../../i18n/locales";

/** The message for an API problem code; codes without their own message get the generic one. */
export function errorMessage(code: string): MessageId {
  switch (code) {
    case "run_not_found":
      return "review.error.run_not_found";
    case "run_not_projected":
      return "review.error.run_not_projected";
    case "serving_unavailable":
      return "review.error.serving_unavailable";
    case "series_not_found":
      return "review.error.series_not_found";
    case "export_too_large":
      return "review.error.export_too_large";
    case "export_timeout":
      return "review.error.export_timeout";
    case "unauthenticated":
      return "review.error.unauthenticated";
    case "unreachable":
      return "review.error.unreachable";
    default:
      return "review.error.generic";
  }
}

/** A run's status, in words. */
export function statusMessage(status: string): MessageId {
  switch (status) {
    case "running":
      return "review.status.running";
    case "completed":
      return "review.status.completed";
    case "failed":
      return "review.status.failed";
    default:
      return "review.status.cancelled";
  }
}
