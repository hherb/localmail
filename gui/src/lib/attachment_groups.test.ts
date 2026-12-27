import { describe, expect, it } from "vitest";
import { embeddedToggleLabel, groupAttachments } from "./attachment_groups";

interface Entry {
  filename: string;
  sha256: string;
  embedded?: boolean;
}

const pdf: Entry = { filename: "invoice.pdf", sha256: "aa" };
const logo: Entry = { filename: "logo.png", sha256: "bb", embedded: true };

describe("groupAttachments", () => {
  it("puts files and embedded images apart, each in the order received", () => {
    const second: Entry = { filename: "second.png", sha256: "cc", embedded: true };
    const g = groupAttachments([logo, pdf, second]);
    expect(g.files.map((a) => a.entry)).toEqual([pdf]);
    expect(g.embedded.map((a) => a.entry)).toEqual([logo, second]);
  });

  it("remembers each entry's position in the message", () => {
    // The position is the entry's address on the server
    // (/v1/messages/{id}/attachments/{index}) and the only thing that tells
    // two entries with the same bytes apart.
    const g = groupAttachments([logo, pdf, logo]);
    expect(g.files.map((a) => a.index)).toEqual([1]);
    expect(g.embedded.map((a) => a.index)).toEqual([0, 2]);
  });

  it("treats an entry without the field as a file", () => {
    // A `serve` older than api_minor 8 does not send it.
    const old: Entry = { filename: "logo.png", sha256: "bb" };
    const g = groupAttachments([old]);
    expect(g.files).toHaveLength(1);
    expect(g.embedded).toHaveLength(0);
  });

  it("counts only a literal true, as the server does", () => {
    const odd = [false, null, undefined, "true", 1].map((embedded) => ({
      filename: "x.png", sha256: "dd", embedded: embedded as boolean,
    }));
    expect(groupAttachments(odd).embedded).toHaveLength(0);
  });

  it("gives two empty groups for no attachments", () => {
    expect(groupAttachments([])).toEqual({ files: [], embedded: [] });
  });
});

describe("embeddedToggleLabel", () => {
  it("says what the button will do, with the count", () => {
    expect(embeddedToggleLabel(3, false)).toBe("Show 3 embedded images");
    expect(embeddedToggleLabel(3, true)).toBe("Hide 3 embedded images");
  });

  it("uses the singular for one", () => {
    expect(embeddedToggleLabel(1, false)).toBe("Show 1 embedded image");
    expect(embeddedToggleLabel(1, true)).toBe("Hide 1 embedded image");
  });
});
