// Plan forms navigate to a new page. Keep the clicked button's name and value
// intact (Confirm and Reject submit the same form), but ignore a second submit.
(() => {
  let pending = null;
  const questions = document.querySelector("#plan-questions");
  const notice = document.querySelector("#pending-answer");
  const actions = [...document.querySelectorAll("#propose-answers button, #native-email-choice button")]
    .filter(button => !button.disabled);

  // Use the same help text as the server. A changed action never changes
  // the tester's target or text, including an empty fill that clears a field.
  function reviewStep(row) {
    const action = row.querySelector("[name=action]");
    const value = row.querySelector("[name=step_value]");
    const element = row.querySelector("[name=step_element]");
    const key = action.value;
    const help = action.selectedOptions[0]?.dataset.help || "";
    const warning = "Step " + row.dataset.step + ". " + help;
    const hint = row.querySelector("small");
    if (hint.textContent !== help) hint.textContent = help;
    element.required = !!key && key !== "goto";
    element.setCustomValidity((element.required && !element.value) ||
      (key === "goto" && element.value) ? warning : "");
    value.required = ["goto", "select", "press"].includes(key);
    value.placeholder = key === "press" ? "Enter" : "";
    const unexpected = ["click", "check", "uncheck"].includes(key) && value.value;
    const missing = value.required && !(key === "press" ? value.value.trim() : value.value);
    value.setCustomValidity(unexpected || missing ? warning : "");
  }
  const rows = document.querySelectorAll(".case-edit [data-step]");
  for (const row of rows) {
    reviewStep(row);
    row.addEventListener("input", () => reviewStep(row));
    row.addEventListener("change", () => reviewStep(row));
  }

  function checkAnswers() {
    if (!notice) return;
    let dirty = false;
    for (const field of questions.querySelectorAll("textarea[name=answer]")) {
      const changed = field.value !== field.defaultValue;
      const saved = field.form.querySelector("[data-saved]");
      if (saved) saved.hidden = changed;
      dirty ||= changed;
    }
    notice.hidden = !dirty;
    for (const button of actions) button.disabled = dirty;
  }

  questions?.addEventListener("input", checkAnswers);
  const editWarning = document.querySelector("#pending-plan-edits");
  const unsaved = document.querySelector("#unsaved-plan");
  const instructions = document.querySelector("#edit-instructions");
  const clearInstructions = document.querySelector("#clear-instructions");
  const pendingInstructions = document.querySelector("#pending-instructions");
  const savedActions = document.querySelectorAll("[data-saved-plan] button:not([aria-describedby='approval-required'])");
  const manualFields = [...document.querySelectorAll(
    ".case-edit input, .case-edit select, .case-edit textarea, #plan-questions textarea[name=answer]"
  )];
  function hasManualChanges() {
    const dirty = manualFields.some(field => {
      if (field.tagName === "SELECT") {
        const initial = [...field.options].findIndex(option => option.defaultSelected);
        return field.selectedIndex !== Math.max(initial, 0);
      }
      return field.value !== field.defaultValue;
    });
    if (editWarning) editWarning.hidden = !dirty;
    const hasInstructions = Boolean(instructions?.value.trim());
    if (pendingInstructions) pendingInstructions.hidden = !hasInstructions;
    if (clearInstructions) clearInstructions.hidden = !hasInstructions;
    const pendingChanges = dirty || hasInstructions;
    if (unsaved) unsaved.hidden = !pendingChanges;
    for (const button of savedActions) button.disabled = pendingChanges;
    for (const button of document.querySelectorAll("#request-edit button:not([type=button]), #confirm-block-title ~ form button")) {
      button.disabled = dirty;
    }
    return dirty;
  }
  instructions?.addEventListener("input", hasManualChanges);
  clearInstructions?.addEventListener("click", () => {
    instructions.value = "";
    hasManualChanges();
    instructions.focus();
  });
  for (const field of manualFields) {
    field.addEventListener("input", hasManualChanges);
    field.addEventListener("change", hasManualChanges);
  }
  document.addEventListener("submit", event => {
    const form = event.target;
    if (event.defaultPrevented || form.method !== "post") return;
    if (pending || (form.matches("#request-edit form, #confirm-block-title ~ form") && hasManualChanges()) ||
        (form.matches("[data-saved-plan]") && (hasManualChanges() || instructions?.value.trim()))) {
      event.preventDefault();
      return;
    }
    pending = form;
    form.setAttribute("aria-busy", "true");
  });
  window.addEventListener("pageshow", () => {
    pending?.removeAttribute("aria-busy");
    pending = null;
    checkAnswers();
    hasManualChanges();
    rows.forEach(reviewStep);
  });
})();
