import { fireEvent, render, screen } from "@testing-library/svelte";
import { tick } from "svelte";
import { afterEach, describe, expect, it, vi } from "vitest";
import AttachmentsStrip from "./AttachmentsStrip.svelte";
import { mail } from "../lib/stores/mail.svelte";

vi.mock("@tauri-apps/plugin-dialog", () => ({
  save: vi.fn(async () => "/tmp/x.pdf"),
}));
vi.mock("../lib/tauri", () => ({
  downloadAttachment: vi.fn(async () => ({ bytes_written: 1234, path: "/tmp/x.pdf" })),
}));

afterEach(() => { mail.reset(); vi.clearAllMocks(); });

function select(id: string, attachments: unknown[]): void {
  (mail as any).snapshot.selectedMessage = {
    id, attachments,
    body_text: null, body_html: null, subject: null,
    from: { name: null, address: null }, to: [], cc: [], bcc: [], date: null,
    account: { id: "1", name: null, address: null }, folders: [],
  };
}

const PDF = { filename: "invoice.pdf", sha256: "deadbeef", embedded: false };
const LOGO = { filename: "logo.png", sha256: "feedface", embedded: true };

function names(container: HTMLElement): string[] {
  return [...container.querySelectorAll(".attachment .name")].map((n) => n.textContent ?? "");
}

describe("AttachmentsStrip: embedded images (#365)", () => {
  it("lists the file and keeps the logo behind a toggle", async () => {
    select("1", [LOGO, PDF]);
    const { container } = render(AttachmentsStrip);
    expect(names(container)).toEqual(["invoice.pdf"]);
    const toggle = screen.getByRole("button", { name: "Show 1 embedded image" });
    expect(toggle.getAttribute("aria-expanded")).toBe("false");

    await fireEvent.click(toggle);
    expect(names(container)).toEqual(["invoice.pdf", "logo.png"]);
    const open = screen.getByRole("button", { name: "Hide 1 embedded image" });
    expect(open.getAttribute("aria-expanded")).toBe("true");

    await fireEvent.click(open);
    expect(names(container)).toEqual(["invoice.pdf"]);
  });

  it("offers the toggle alone for a mail with nothing but embedded images", async () => {
    select("1", [LOGO, { ...LOGO, filename: "second.png", sha256: "cafe" }]);
    const { container } = render(AttachmentsStrip);
    expect(names(container)).toEqual([]);
    await fireEvent.click(screen.getByRole("button", { name: "Show 2 embedded images" }));
    expect(names(container)).toEqual(["logo.png", "second.png"]);
  });

  it("shows no toggle when nothing is embedded", () => {
    select("1", [PDF]);
    render(AttachmentsStrip);
    expect(screen.queryByRole("button", { name: /embedded/ })).toBeNull();
  });

  it("lists everything for a server that does not send the field", () => {
    select("1", [
      { filename: "invoice.pdf", sha256: "deadbeef" },
      { filename: "logo.png", sha256: "feedface" },
    ]);
    const { container } = render(AttachmentsStrip);
    expect(names(container)).toEqual(["invoice.pdf", "logo.png"]);
    expect(screen.queryByRole("button", { name: /embedded/ })).toBeNull();
  });

  it("renders two entries that share their bytes", async () => {
    // One spacer image used twice in a mail is two entries with one sha256.
    select("1", [PDF, LOGO, LOGO, PDF]);
    const { container } = render(AttachmentsStrip);
    expect(names(container)).toEqual(["invoice.pdf", "invoice.pdf"]);
    await fireEvent.click(screen.getByRole("button", { name: "Show 2 embedded images" }));
    expect(names(container)).toEqual(["invoice.pdf", "invoice.pdf", "logo.png", "logo.png"]);
  });

  it("is collapsed again for the next message", async () => {
    select("1", [LOGO, PDF]);
    const { container } = render(AttachmentsStrip);
    await fireEvent.click(screen.getByRole("button", { name: "Show 1 embedded image" }));
    expect(names(container)).toEqual(["invoice.pdf", "logo.png"]);

    select("2", [LOGO, PDF]);
    await tick();
    expect(names(container)).toEqual(["invoice.pdf"]);
    expect(screen.getByRole("button", { name: "Show 1 embedded image" })).toBeTruthy();
  });

  it("previews an embedded image like any other", async () => {
    select("1", [LOGO]);
    render(AttachmentsStrip);
    await fireEvent.click(screen.getByRole("button", { name: "Show 1 embedded image" }));
    expect(screen.getByTitle("Preview")).toBeTruthy();
  });
});

describe("AttachmentsStrip", () => {
  it("renders nothing when selectedMessage has no attachments", () => {
    const { container } = render(AttachmentsStrip);
    expect(container.querySelectorAll(".attachment").length).toBe(0);
  });

  it("renders one row per attachment with download button", () => {
    (mail as any).snapshot.selectedMessage = {
      id: "1", attachments: [
        { filename: "invoice.pdf", sha256: "deadbeef" },
        { filename: "photo.jpg", sha256: "feedface" },
      ],
      body_text: null, body_html: null, subject: null,
      from: { name: null, address: null }, to: [], cc: [], bcc: [], date: null,
      account: { id: "1", name: null, address: null }, folders: [],
    };
    render(AttachmentsStrip);
    expect(screen.getByText("invoice.pdf")).toBeTruthy();
    expect(screen.getByText("photo.jpg")).toBeTruthy();
  });

  it("clicking download opens save dialog and calls downloadAttachment", async () => {
    (mail as any).snapshot.selectedMessage = {
      id: "1", attachments: [{ filename: "invoice.pdf", sha256: "deadbeef" }],
      body_text: null, body_html: null, subject: null,
      from: { name: null, address: null }, to: [], cc: [], bcc: [], date: null,
      account: { id: "1", name: null, address: null }, folders: [],
    };
    render(AttachmentsStrip);
    await fireEvent.click(screen.getByRole("button", { name: /download/i }));
    const { save } = await import("@tauri-apps/plugin-dialog");
    const { downloadAttachment } = await import("../lib/tauri");
    expect(save).toHaveBeenCalled();
    expect(downloadAttachment).toHaveBeenCalledWith("deadbeef", "/tmp/x.pdf");
  });
});
