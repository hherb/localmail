/**
 * Which of a message's attachments are files and which are images embedded
 * in its HTML body (project convention: logic out of components, unit-tested
 * in isolation).
 *
 * The server decides what is embedded (`"embedded": true` on the entry, since
 * api_minor 8: an image of up to 1 MB that the body shows, such as a logo or
 * a signature image). This module only reads that mark, so the strip lists
 * what the sender attached and keeps the decoration out of the way.
 *
 * Structurally typed so it stays independent of the Tauri API layer.
 */

/** The subset of an attachment entry this module needs. */
interface MaybeEmbedded {
  embedded?: boolean | null;
}

/** An entry with its position in the message's attachment list. */
export interface IndexedAttachment<T> {
  entry: T;
  /**
   * Zero-based position in the list the server sent. It is the entry's
   * address there (`/v1/messages/{id}/attachments/{index}`) and the only thing
   * that tells apart two entries with the same bytes, so it is what a list
   * must be keyed on: `sha256` repeats when a mail uses one image twice.
   */
  index: number;
}

export interface AttachmentGroups<T> {
  /** What the sender attached. */
  files: IndexedAttachment<T>[];
  /** Images the HTML body shows. */
  embedded: IndexedAttachment<T>[];
}

/**
 * Split a message's attachments into files and embedded images, each in the
 * order received.
 *
 * Only a literal `true` counts as embedded, as on the server. An entry
 * without the field is a file: a `serve` older than api_minor 8 does not send
 * it, and listing a logo is the harmless reading of "not known".
 */
export function groupAttachments<T extends MaybeEmbedded>(
  attachments: readonly T[],
): AttachmentGroups<T> {
  const groups: AttachmentGroups<T> = { files: [], embedded: [] };
  attachments.forEach((entry, index) => {
    (entry.embedded === true ? groups.embedded : groups.files).push({ entry, index });
  });
  return groups;
}

/** The text of the button that shows or hides the embedded images. */
export function embeddedToggleLabel(count: number, open: boolean): string {
  const noun = count === 1 ? "embedded image" : "embedded images";
  return `${open ? "Hide" : "Show"} ${count} ${noun}`;
}
