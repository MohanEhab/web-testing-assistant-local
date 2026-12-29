"use strict";

const builder = document.getElementById("scenario-builder");
if (builder) {
  const source = document.getElementById("feature-source");
  const choice = document.getElementById("step-kind");
  const value = document.getElementById("step-value");
  const status = document.getElementById("builder-status");
  const preview = document.getElementById("feature-preview");
  builder.hidden = false;

  const refreshValue = () => {
    const kind = choice.selectedOptions[0].dataset.kind;
    value.hidden = !["fill", "message"].includes(kind);
    const label = document.getElementById("step-value-label");
    label.hidden = value.hidden;
    label.textContent = kind === "message" ? "Expected message" : "Text to enter";
    document.getElementById("message-help").hidden = kind !== "message";
  };
  refreshValue();
  choice.addEventListener("change", refreshValue);
  document.getElementById("choose-message").addEventListener("click", () => {
    choice.selectedIndex = choice.querySelector("[data-kind=message]").index;
    refreshValue();
    value.focus();
  });
  source.addEventListener("input", () => {
    if (preview) preview.hidden = true;
  });

  const append = (text) => {
    source.value = source.value.trimEnd() + (source.value.trim() ? "\n" : "") + text + "\n";
    source.dispatchEvent(new Event("input"));
    source.scrollTop = source.scrollHeight;
  };
  document.getElementById("add-scenario").addEventListener("click", () => {
    const title = document.getElementById("feature-title").value.trim();
    const scenario = document.getElementById("scenario-title");
    if ((!source.value.trim() && !title) || !scenario.value.trim()) {
      status.textContent = "Enter the feature and scenario names before adding a scenario.";
      return;
    }
    const heading = source.value.trim() ? "" : "Feature: " + title + "\n";
    append(heading + "\n  Scenario: " + scenario.value.trim() + "\n    Given I am on the inspected page");
    scenario.value = "";
    status.textContent = "Scenario added. Choose an action.";
  });
  document.getElementById("add-step").addEventListener("click", () => {
    const option = choice.selectedOptions[0].dataset;
    const label = JSON.stringify(option.label);
    const literal = JSON.stringify(value.value);
    const action = ["click", "check", "uncheck", "fill"].includes(option.kind);
    const scenario = source.value.split(/^\s*Scenario:/m);
    if (scenario.length < 2) {
      status.textContent = "Add a scenario before adding steps.";
      return;
    }
    const current = scenario.at(-1);
    const hasAction = /^\s*When /m.test(current);
    const hasOutcome = /^\s*Then /m.test(current);
    if ((action && hasOutcome) || (!action && !hasAction)) {
      status.textContent = "Place actions before the expected results in each scenario.";
      return;
    }
    if (option.kind === "message" && !value.value.trim()) {
      status.textContent = "Enter the message you expect to see.";
      return;
    }
    const keyword = action ? (hasAction ? "And" : "When") : (hasOutcome ? "And" : "Then");
    let step;
    if (option.kind === "fill") step = "I enter " + literal + " in " + label;
    else if (option.kind === "message") step = "I see " + literal;
    else if (action) step = "I " + option.kind + " " + label;
    else step = label + " is " + option.kind;
    append("    " + keyword + " " + step);
    value.value = "";
    status.textContent = keyword + " " + step;
  });
}
