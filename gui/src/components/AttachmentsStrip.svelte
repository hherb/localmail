<script lang="ts">
  import AttachmentRow from "./AttachmentRow.svelte";
  import { embeddedToggleLabel, groupAttachments } from "../lib/attachment_groups";
  import { mail } from "../lib/stores/mail.svelte";

  let previewSha: string | null = $state(null);
  let previewFilename: string | null = $state(null);

  function openPreview(sha256: string | null, filename: string | null) {
    previewSha = sha256; previewFilename = filename;
  }
  function closePreview() {
    previewSha = null; previewFilename = null;
  }

  let message = $derived(mail.snapshot.selectedMessage);
  let groups = $derived(groupAttachments(message?.attachments ?? []));

  // The message the embedded images are shown for, so that opening the next
  // message starts collapsed again without an effect to reset it.
  let shownFor: string | null = $state(null);
  let showEmbedded = $derived(message !== null && shownFor === message.id);

  function toggleEmbedded() {
    shownFor = showEmbedded ? null : (message?.id ?? null);
  }
</script>

{#snippet rows(list: typeof groups.files)}
  <!-- Keyed on the position in the message: a sha256 repeats when a mail
       uses one image twice, and Svelte refuses a duplicate key. -->
  {#each list as { entry, index } (index)}
    <AttachmentRow
      filename={entry.filename}
      sha256={entry.sha256}
      onPreview={entry.sha256 ? () => openPreview(entry.sha256, entry.filename) : null}
    />
  {/each}
{/snippet}

{#if groups.files.length > 0 || groups.embedded.length > 0}
  <div class="strip">
    {@render rows(groups.files)}
    {#if groups.embedded.length > 0}
      <button type="button" class="toggle" aria-expanded={showEmbedded}
              onclick={toggleEmbedded}>
        {embeddedToggleLabel(groups.embedded.length, showEmbedded)}
      </button>
      {#if showEmbedded}
        {@render rows(groups.embedded)}
      {/if}
    {/if}
  </div>
{/if}

{#if previewSha}
  {#await import("./AttachmentPreviewModal.svelte") then mod}
    {@const C = mod.default}
    <C sha256={previewSha} filename={previewFilename} onClose={closePreview} />
  {/await}
{/if}

<style>
  .strip { padding: 6px 12px; border-top: 1px solid #eee; background: #fafbfd;
           display: flex; flex-wrap: wrap; align-items: flex-start; }
  .toggle { background: none; border: none; color: #456; cursor: pointer;
            font-size: 12px; padding: 5px 8px; margin: 0 6px 6px 0;
            text-decoration: underline; }
</style>
