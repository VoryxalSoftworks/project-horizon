import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { axeViolations } from "@horizon/web-kit/testing";

import { ptBR, withIntl } from "../../test/intl";
import { FakeXhr, stubXhr } from "../../test/xhr";
import { ticket, upload, UPLOAD_ID } from "./fixtures";
import { NewUploadPage } from "./NewUploadPage";

type Answer = () => Response;

function open(answers: { request?: Answer; complete?: Answer } = {}) {
  const fetch = vi.fn((request: Request) =>
    Promise.resolve(
      request.url.endsWith(":complete")
        ? (answers.complete?.() ??
            Response.json({ ...upload, status: "awaiting_file" }, { status: 202 }))
        : (answers.request?.() ?? Response.json(ticket(), { status: 201 })),
    ),
  );
  vi.stubGlobal("fetch", fetch);
  const onSent = vi.fn();
  const view = render(withIntl(<NewUploadPage onSent={onSent} />));
  return { fetch, onSent, view };
}

function choose(name: string, content = "a,b") {
  const field = screen.getByLabelText(ptBR["data.new.file"]);
  fireEvent.change(field, { target: { files: [new File([content], name)] } });
  fireEvent.click(screen.getByRole("button", { name: ptBR["data.new.action"] }));
}

async function sending(): Promise<FakeXhr> {
  await waitFor(() => {
    expect(FakeXhr.made).toHaveLength(1);
  });
  return FakeXhr.made[0] as FakeXhr;
}

beforeEach(stubXhr);

describe("NewUploadPage", () => {
  it("asks for a link for the file, shows the progress, and opens the upload once it is sent", async () => {
    const { fetch, onSent } = open();
    choose("vendas.csv");
    const request = await sending();
    request.progress(1, 4);

    const bar = await screen.findByRole("progressbar", { name: ptBR["data.new.progress"] });
    await waitFor(() => {
      expect(bar).toHaveAttribute("value", "0.25");
    });
    expect(screen.getByText("25% enviado")).toBeInTheDocument();
    expect(await axeViolations()).toEqual([]);
    expect(onSent).not.toHaveBeenCalled();
    request.answer(200);
    await waitFor(() => {
      expect(onSent).toHaveBeenCalledWith(UPLOAD_ID);
    });
    const asked = fetch.mock.calls[0]?.[0];
    expect(await asked?.clone().json()).toEqual({
      filename: "vendas.csv",
      content_type: "text/csv",
      size: 3,
    });
  });

  it.each([
    ["a.pdf", "x", ptBR["data.error.unsupported_type"]],
    ["a.csv", "", ptBR["data.error.empty_file"]],
  ])("refuses %s before asking the API", async (name, content, message) => {
    const { fetch } = open();
    choose(name, content);
    expect(await screen.findByRole("alert")).toHaveTextContent(message);
    expect(fetch).not.toHaveBeenCalled();
  });

  it("explains a file the API refuses", async () => {
    open({ request: () => Response.json({ code: "unsupported_file" }, { status: 422 }) });
    choose("a.csv");
    expect(await screen.findByRole("alert")).toHaveTextContent(ptBR["data.error.unsupported_file"]);
    expect(FakeXhr.made).toEqual([]);
  });

  it("explains a link that expired, and lets the user send again", async () => {
    const late = ticket({ expires_at: "2026-01-01T00:00:00Z" });
    const { onSent } = open({ request: () => Response.json(late, { status: 201 }) });
    choose("a.csv");
    (await sending()).answer(403);

    expect(await screen.findByRole("alert")).toHaveTextContent(ptBR["data.error.link_expired"]);
    expect(screen.getByRole("button", { name: ptBR["data.new.action"] })).toBeEnabled();
    expect(onSent).not.toHaveBeenCalled();
  });

  it("does not send the file twice when only the API's answer is missing", async () => {
    let up = false;
    const { onSent } = open({
      complete: () =>
        up
          ? Response.json(upload, { status: 202 })
          : Response.json({ code: "workflows_unavailable" }, { status: 503 }),
    });
    choose("a.csv");
    (await sending()).answer(200);
    const again = await screen.findByRole("button", { name: ptBR["data.new.retry"] });
    up = true;
    fireEvent.click(again);

    await waitFor(() => {
      expect(onSent).toHaveBeenCalledWith(UPLOAD_ID);
    });
    expect(FakeXhr.made).toHaveLength(1);
  });

  it("stops on cancel, and when the page is left", async () => {
    const { onSent, view } = open();
    choose("a.csv");
    const first = await sending();
    fireEvent.click(await screen.findByRole("button", { name: ptBR["data.new.cancel"] }));
    expect(first.aborted).toBe(true);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();

    fireEvent.click(await screen.findByRole("button", { name: ptBR["data.new.action"] }));
    await waitFor(() => {
      expect(FakeXhr.made).toHaveLength(2);
    });
    view.unmount();
    expect(FakeXhr.made[1]?.aborted).toBe(true);
    expect(onSent).not.toHaveBeenCalled();
  });
});
