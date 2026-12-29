"use strict";

// Ticket edits may contain private text. Keep them in this document only.
const drafts = [...document.querySelectorAll(".ticket textarea")];
const copied = new Map();
function hasEdits() {
  return drafts.some(field => field.value !== field.defaultValue && field.value !== copied.get(field));
}
function warnOnExit(event) {
  if (hasEdits()) {
    event.preventDefault();
    event.returnValue = true;
  }
}
window.addEventListener("beforeunload", warnOnExit);
document.querySelector("[data-toggle-diagnostics]")?.addEventListener("click", event => {
  if (!hasEdits() || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
  if (!window.confirm("Switching diagnostics replaces the ticket drafts. Discard your uncopied edits?")) {
    event.preventDefault();
    return;
  }
  // A confirmed navigation should not trigger a second browser prompt.
  window.removeEventListener("beforeunload", warnOnExit);
});
window.addEventListener("pageshow", () => window.addEventListener("beforeunload", warnOnExit));

for (const button of document.querySelectorAll("[data-copy-ticket]")) {
  button.hidden = false;
  const draft = document.getElementById(button.dataset.copyTicket);
  const status = button.nextElementSibling;
  draft.addEventListener("input", () => { status.textContent = ""; });
  button.addEventListener("click", async () => {
    const text = draft.value;
    try {
      await navigator.clipboard.writeText(text);
      copied.set(draft, text);
      status.textContent = draft.value === text ? "Ticket copied." : "Draft changed after the copy started.";
    } catch {
      draft.focus();
      draft.select();
      status.textContent = "Draft selected. Use your device’s copy command.";
    }
  });
}
