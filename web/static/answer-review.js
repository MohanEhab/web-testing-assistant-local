"use strict";

// A clarification save replaces one row. A new suggestion replaces the entire panel.
// Keep other drafts intact and never submit the old saved answer during either swap.
const savingAnswers = new Map();
const replacingAnswers = new Set();

function answerFields() {
  return Array.from(document.querySelectorAll(
    "#model-result .clarify-form textarea, #corrected-goal, #model-result input[name=goal_unclear]"
  ));
}

function isChanged(field) {
  if (field.type === "checkbox") return field.checked !== field.defaultChecked;
  return field.value !== field.defaultValue || field.getAttribute("aria-invalid") === "true";
}

function warnLeavingAnswers(event) {
  event.preventDefault();
  event.returnValue = true;
}

function updateDiscardButton(form, fields) {
  let button = form.querySelector("[data-discard-edits]");
  const changed = fields.some(field => field.form === form && isChanged(field));
  if (!button && changed) {
    button = document.createElement("button");
    button.type = "button";
    button.className = "btn btn-secondary btn-small";
    button.dataset.discardEdits = "true";
    button.textContent = "Discard edits";
    button.addEventListener("click", () => {
      for (const field of answerFields().filter(item => item.form === form)) {
        if (field.type === "checkbox") field.checked = field.defaultChecked;
        else field.value = field.defaultValue;
        field.removeAttribute("aria-invalid");
      }
      form.querySelector('[role="alert"]')?.remove();
      refreshAnswerReview();
    });
    form.append(button);
  }
  if (button) button.hidden = !changed || form.getAttribute("aria-busy") === "true";
}

function refreshAnswerReview() {
  const next = document.getElementById("suggestion-next");
  const saved = next?.querySelector("[data-saved-next]");
  const button = document.getElementById("propose-plan");
  const fields = answerFields();
  const changed = fields.some(isChanged) || savingAnswers.size > 0;
  for (const form of new Set(fields.map(field => field.form))) updateDiscardButton(form, fields);
  if (changed) window.addEventListener("beforeunload", warnLeavingAnswers);
  else window.removeEventListener("beforeunload", warnLeavingAnswers);
  if (saved) {
    const status = next.querySelector("[data-unsaved-next]");
    const goal = document.getElementById("goal");
    const selection = document.getElementById("selection-summary");
    const stale = goal?.value.trim() !== next.dataset.goal ||
      selection?.dataset.selection !== next.dataset.selection;
    status.textContent = savingAnswers.size ? "Saving your answer. Wait before continuing."
      : changed ? "You have unsaved edits. Save or discard them before asking again or proposing test cases."
      : stale ? "Your goal or selection changed. Review the current request before proposing test cases." : "";
    status.hidden = !status.textContent;
    saved.hidden = !status.hidden;
  }
  if (changed && button && !button.disabled) {
    const prompt = document.createElement("p");
    prompt.id = "proposal-unsaved";
    const review = document.createElement("a");
    review.href = "#model-result";
    review.textContent = "Review edits in the model answer";
    prompt.append(review, " and save or discard them before proposing test cases.");
    button.before(prompt);
    button.dataset.awaitingEdits = "true";
    button.disabled = true;
  } else if (!changed && button?.dataset.awaitingEdits) {
    document.getElementById("proposal-unsaved")?.remove();
    delete button.dataset.awaitingEdits;
    button.disabled = false;
  }
}

function keepDraft(event, submitting = null) {
  const field = answerFields().find(item => item.form !== submitting && isChanged(item));
  if (!field && !savingAnswers.size) return;
  event.preventDefault();
  if (field) {
    for (let details = field.closest("details"); details; details = details.parentElement.closest("details")) {
      details.open = true;
    }
    field.focus();
  }
}

function replacesAnswers(detail) {
  return detail.target?.id === "model-result" ||
    (detail.target?.id === "test-plan-section" && detail.requestConfig.verb === "post");
}

document.addEventListener("htmx:beforeRequest", event => {
  if (replacesAnswers(event.detail)) keepDraft(event);
});

// The correction form navigates normally. It may submit its own edited fields,
// but it cannot carry another question's pending or unsaved answer.
document.addEventListener("submit", event => {
  const form = event.target;
  if (!form.closest("#model-result") || form.hasAttribute("hx-post")) return;
  keepDraft(event, form);
  if (!event.defaultPrevented) window.removeEventListener("beforeunload", warnLeavingAnswers);
}, true);

document.addEventListener("htmx:beforeSend", event => {
  const {elt, xhr} = event.detail;
  if (replacesAnswers(event.detail)) {
    replacingAnswers.add(xhr);
    document.getElementById("model-result").inert = true;
  }
  if (!elt.matches(".clarify-form, .answer-buttons")) return;
  const field = elt.querySelector("textarea");
  savingAnswers.set(xhr, {form: elt, field});
  elt.setAttribute("aria-busy", "true");
  if (field) field.readOnly = true;
  refreshAnswerReview();
});

document.addEventListener("htmx:afterRequest", event => {
  const {xhr} = event.detail;
  if (replacingAnswers.delete(xhr) && !replacingAnswers.size) {
    const panel = document.getElementById("model-result");
    if (panel) panel.inert = false;
  }
  const pending = savingAnswers.get(xhr);
  if (!pending) return;
  savingAnswers.delete(xhr);
  pending.form.removeAttribute("aria-busy");
  if (pending.field) {
    pending.field.readOnly = false;
    // A rejected save echoes the invalid text. Keep the previous value for Discard.
    const current = document.getElementById(pending.field.id);
    if (current?.getAttribute("aria-invalid") === "true") {
      const typed = current.value;
      current.defaultValue = pending.field.defaultValue;
      current.value = typed;
    }
  }
  refreshAnswerReview();
});

document.addEventListener("input", refreshAnswerReview);
document.addEventListener("htmx:afterSettle", refreshAnswerReview);
window.addEventListener("pageshow", refreshAnswerReview);
