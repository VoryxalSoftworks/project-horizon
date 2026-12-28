import { Link } from "@tanstack/react-router";
import { useCallback, useState } from "react";
import { useIntl } from "react-intl";
import { ApiError } from "@horizon/web-kit/lib";
import { Badge, Button, Card } from "@horizon/web-kit/design-system";

import { completeUpload, getBatch, ingestAgain, getUpload, type Batch, type Upload } from "./api";
import { DqReport } from "./DqReport";
import { MappingForm } from "./MappingForm";
import {
  columnName,
  datasetName,
  errorMessage,
  lineList,
  rejectionMessage,
  statusName,
  statusOf,
  statusTone,
} from "./messages";
import { usePolled } from "./usePolled";

/** How long a load may take before the page offers to ask for it again. */
export const LATE_MS = 60_000;

interface Progress {
  upload: Upload;
  batch?: Batch;
  /** Its batch was made long enough ago that its load may have stopped without a result. */
  late: boolean;
}

async function read(uploadId: string): Promise<Progress> {
  const upload = await getUpload(uploadId);
  if (upload.batch === null) return { upload, late: false };
  const batch = await getBatch(upload.batch.id);
  return { upload, batch, late: Date.now() - new Date(batch.created_at).getTime() > LATE_MS };
}

/** The statuses of a batch that has a quality report. One that failed has it only if it failed after the check. */
const CHECKED = new Set(["validated", "committed", "quarantined", "failed"]);

/** Nothing changes on its own any more. A hierarchy batch waits, validated, while other hierarchy files are missing. */
function settled({ upload, batch }: Progress): boolean {
  if (batch === undefined) return upload.status !== "awaiting_file";
  if (batch.status === "validated") return (batch.waiting_for ?? []).length > 0;
  return ["committed", "quarantined", "failed"].includes(batch.status);
}

/** One upload, at the step it is at: its check, its columns to map, its ingestion, or why it was refused. */
export function UploadPage({ uploadId, canIngest }: { uploadId: string; canIngest: boolean }) {
  const intl = useIntl();
  const load = useCallback(() => read(uploadId), [uploadId]);
  const { value, code, stopped, refresh } = usePolled(load, settled);
  const status = value && statusOf(value.upload, value.batch);

  return (
    <div className="flex max-w-5xl flex-col gap-4">
      <Link to="/data/uploads" className="text-sm text-accent underline">
        {intl.formatMessage({ id: "data.upload.back" })}
      </Link>
      {value === undefined && code === undefined && (
        <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
      )}
      {value !== undefined && status !== undefined && (
        <>
          <h1 className="text-2xl font-semibold break-all">{value.upload.filename}</h1>
          <p role="status" className="flex flex-wrap items-center gap-2 text-sm">
            <Badge tone={statusTone(status)}>{statusName(intl, status)}</Badge>
            {value.batch !== undefined && <span>{datasetName(intl, value.batch.dataset)}</span>}
            {typeof value.batch?.rows === "number" && (
              <span>
                {intl.formatMessage({ id: "data.upload.rows" }, { rows: value.batch.rows })}
              </span>
            )}
          </p>
          <Step progress={value} canIngest={canIngest} onChange={refresh} />
        </>
      )}
      {code !== undefined && <p role="alert">{intl.formatMessage({ id: errorMessage(code) })}</p>}
      {stopped && code !== "upload_not_found" && (
        <div className="flex flex-wrap items-center gap-3 text-sm">
          {code === undefined && <p>{intl.formatMessage({ id: "data.upload.slow" })}</p>}
          <Button size="sm" variant="secondary" onClick={refresh}>
            {intl.formatMessage({ id: "data.upload.refresh" })}
          </Button>
        </div>
      )}
    </div>
  );
}

interface StepProps {
  progress: Progress;
  canIngest: boolean;
  onChange: () => void;
}

function Step({ progress: { upload, batch, late }, canIngest, onChange }: StepProps) {
  const intl = useIntl();
  if (batch !== undefined)
    return (
      <>
        <Ingestion batch={batch} late={late} />
        {CHECKED.has(batch.status) && <DqReport batch={batch} />}
        {late && canIngest && !settled({ upload, batch, late }) && (
          <Ask
            label={intl.formatMessage({ id: "data.upload.resume" })}
            ask={() => ingestAgain(batch)}
            onDone={onChange}
          />
        )}
      </>
    );
  if (upload.status === "rejected")
    return (
      <p>
        {intl.formatMessage({ id: rejectionMessage(upload.rejection ?? "") })}{" "}
        {intl.formatMessage({ id: "data.upload.again" })}
      </p>
    );
  if (upload.status === "awaiting_file")
    return <Waiting uploadId={upload.id} canIngest={canIngest} onChange={onChange} />;
  return canIngest ? (
    <MappingForm uploadId={upload.id} header={upload.header ?? []} onIngested={onChange} />
  ) : (
    <p>{intl.formatMessage({ id: "data.upload.unmapped" })}</p>
  );
}

/** The file is being checked, or never arrived: this page cannot tell, so it offers to ask for the check again. */
function Waiting({
  uploadId,
  canIngest,
  onChange,
}: {
  uploadId: string;
  canIngest: boolean;
  onChange: () => void;
}) {
  const intl = useIntl();
  return (
    <div className="flex flex-col items-start gap-3">
      <p>{intl.formatMessage({ id: "data.upload.waiting" })}</p>
      {canIngest && (
        <>
          <p className="text-sm text-fg-muted">
            {intl.formatMessage({ id: "data.upload.notSent" })}
          </p>
          <Ask
            label={intl.formatMessage({ id: "data.upload.check" })}
            ask={() => completeUpload(uploadId)}
            onDone={onChange}
          />
        </>
      )}
    </div>
  );
}

interface AskProps {
  label: string;
  ask: () => Promise<unknown>;
  onDone: () => void;
}

/** Asks the API to go on with something that may have stopped. Safe to repeat: what runs is not started twice. */
function Ask({ label, ask, onDone }: AskProps) {
  const intl = useIntl();
  const [code, setCode] = useState<string>();
  return (
    <>
      <Button
        size="sm"
        variant="secondary"
        className="self-start"
        onClick={() => {
          setCode(undefined);
          ask().then(onDone, (error: unknown) => {
            setCode(error instanceof ApiError ? error.code : "unexpected");
          });
        }}
      >
        {label}
      </Button>
      {code !== undefined && <p role="alert">{intl.formatMessage({ id: errorMessage(code) })}</p>}
    </>
  );
}

function Ingestion({ batch, late }: { batch: Batch; late: boolean }) {
  const intl = useIntl();
  const waitingFor = batch.waiting_for ?? [];
  const hierarchy = batch.status === "validated" && batch.dataset.startsWith("hierarchy_");
  const treeInvalid = hierarchy && waitingFor.length === 0 && late;
  const lines = batch.problems.some((problem) => (problem.first_rows ?? []).length > 0);
  return (
    <>
      {late && !hierarchy && ["staging", "staged", "validated"].includes(batch.status) && (
        <p>{intl.formatMessage({ id: "data.upload.slow" })}</p>
      )}
      {treeInvalid && <p>{intl.formatMessage({ id: "data.upload.treeInvalid" })}</p>}
      {hierarchy && waitingFor.length > 0 && (
        <p>
          {intl.formatMessage(
            { id: "data.upload.waitingFor" },
            { datasets: intl.formatList(waitingFor.map((name) => datasetName(intl, name))) },
          )}
        </p>
      )}
      {batch.problems.length > 0 && (
        <Card title={intl.formatMessage({ id: "data.upload.problems" })}>
          <ul className="flex list-disc flex-col gap-1 pl-5 text-sm">
            {batch.problems.map((problem, index) => (
              <li key={index}>{problemText(problem)}</li>
            ))}
          </ul>
          {lines && (
            <p className="mt-3 text-sm text-fg-muted">
              {intl.formatMessage({ id: "data.upload.lines" })}
            </p>
          )}
        </Card>
      )}
      {(batch.status === "failed" || batch.status === "quarantined") && (
        <p>{intl.formatMessage({ id: "data.upload.again" })}</p>
      )}
    </>
  );

  function problemText(problem: Batch["problems"][number]): string {
    if (problem.rule === "file")
      return intl.formatMessage({ id: rejectionMessage(problem.reason ?? "") });
    const id =
      problem.rule === "type"
        ? "data.problem.type"
        : problem.rule === "required"
          ? "data.problem.required"
          : "data.problem.other";
    const first = problem.first_rows ?? [];
    return intl.formatMessage(
      { id },
      {
        column: columnName(intl, problem.column ?? ""),
        rows: problem.rows ?? 0,
        lines: lineList(intl, first, problem.rows ?? 0),
      },
    );
  }
}
