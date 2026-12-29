/*
  Paper Lantern Books: shared script for the demo site.

  Everything here is fake and local. Nothing is sent to a server and nothing is stored: no cookies
  and no browser storage of any kind. Text that comes from the page or the address bar is only ever
  inserted with textContent, never as HTML.
*/
(function () {
  "use strict";

  const DEMO_EMAIL = "demo@paperlantern.test";
  const DEMO_PASSWORD = "lantern123";
  const EMAIL_PATTERN = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;
  const PAGE_SIZE = 5;

  function one(selector, root) {
    return (root || document).querySelector(selector);
  }

  function all(selector, root) {
    return Array.from((root || document).querySelectorAll(selector));
  }

  /* ---------- Shared form helpers ---------- */

  // kind is "error", "success" or "info"; messages is a list of plain strings.
  function showMessages(region, kind, messages) {
    region.textContent = "";
    region.classList.remove("is-error", "is-success");
    if (!messages.length) {
      return;
    }
    if (kind === "error") {
      region.classList.add("is-error");
    } else if (kind === "success") {
      region.classList.add("is-success");
    }
    if (messages.length === 1) {
      const paragraph = document.createElement("p");
      paragraph.textContent = messages[0];
      region.appendChild(paragraph);
      return;
    }
    const list = document.createElement("ul");
    messages.forEach(function (message) {
      const item = document.createElement("li");
      item.textContent = message;
      list.appendChild(item);
    });
    region.appendChild(list);
  }

  // Checks every [required] field in the form. A field's own message comes from data-error.
  function validateRequired(form) {
    const errors = [];
    let firstInvalid = null;
    all("[required]", form).forEach(function (field) {
      const value = (field.value || "").trim();
      let message = "";
      if (!value) {
        message = field.getAttribute("data-error") || "This field is required.";
      } else if (field.type === "email" && !EMAIL_PATTERN.test(value)) {
        message = "Enter an email address in the format name@example.com.";
      }
      if (message) {
        field.setAttribute("aria-invalid", "true");
        errors.push(message);
        if (!firstInvalid) {
          firstInvalid = field;
        }
      } else {
        field.removeAttribute("aria-invalid");
      }
    });
    return { errors: errors, firstInvalid: firstInvalid };
  }

  /* ---------- Home page: basket counter (memory only) ---------- */

  function initBasket() {
    const buttons = all("button.add-to-basket");
    const summary = one("#basket-summary");
    const status = one("#basket-status");
    if (!buttons.length || !summary) {
      return;
    }
    let total = 0;
    buttons.forEach(function (button) {
      button.addEventListener("click", function () {
        total += 1;
        summary.textContent = "Basket: " + total + (total === 1 ? " item" : " items");
        if (status) {
          status.textContent = (button.getAttribute("data-book") || "The book") + " was added to your basket.";
        }
      });
    });
  }

  /* ---------- Modal dialog ---------- */

  function initDialogs() {
    const backdrop = one("#dialog-backdrop");
    let openDialog = null;
    let lastOpener = null;

    function focusable(dialog) {
      return all("a[href], button:not([disabled]), input:not([disabled]), select, textarea, [tabindex]:not([tabindex='-1'])", dialog);
    }

    function close() {
      if (!openDialog) {
        return;
      }
      openDialog.hidden = true;
      if (backdrop) {
        backdrop.hidden = true;
      }
      openDialog = null;
      if (lastOpener) {
        lastOpener.setAttribute("aria-expanded", "false");
        lastOpener.focus();
      }
    }

    function open(dialog, opener) {
      openDialog = dialog;
      lastOpener = opener;
      dialog.hidden = false;
      if (backdrop) {
        backdrop.hidden = false;
      }
      opener.setAttribute("aria-expanded", "true");
      const targets = focusable(dialog);
      if (targets.length) {
        targets[0].focus();
      }
    }

    all("[data-opens-dialog]").forEach(function (opener) {
      const dialog = document.getElementById(opener.getAttribute("aria-controls"));
      if (!dialog) {
        return;
      }
      opener.addEventListener("click", function () {
        open(dialog, opener);
      });
      all("[data-close-dialog]", dialog).forEach(function (closer) {
        closer.addEventListener("click", close);
      });
    });

    if (backdrop) {
      backdrop.addEventListener("click", close);
    }

    document.addEventListener("keydown", function (event) {
      if (!openDialog) {
        return;
      }
      if (event.key === "Escape") {
        event.preventDefault();
        close();
        return;
      }
      if (event.key === "Tab") {
        // Keep keyboard focus inside the open dialog.
        const targets = focusable(openDialog);
        if (!targets.length) {
          event.preventDefault();
          return;
        }
        const first = targets[0];
        const last = targets[targets.length - 1];
        if (event.shiftKey && document.activeElement === first) {
          event.preventDefault();
          last.focus();
        } else if (!event.shiftKey && document.activeElement === last) {
          event.preventDefault();
          first.focus();
        }
      }
    });
  }

  /* ---------- Sign-in page (fake logic, nothing stored) ---------- */

  function initLogin() {
    const form = one("#login-form");
    const region = one("#login-messages");
    if (!form || !region) {
      return;
    }
    form.addEventListener("submit", function (event) {
      event.preventDefault();
      // v3 only: the form has two submit buttons that both read "Continue". The guest one never
      // signs in; the account one keeps the sign-in behaviour below.
      if (event.submitter && event.submitter.id === "continue-guest") {
        showMessages(region, "info", ["Guest access is not available on this demo."]);
        return;
      }
      const result = validateRequired(form);
      if (result.errors.length) {
        showMessages(region, "error", result.errors);
        result.firstInvalid.focus();
        return;
      }
      const emailField = form.elements.namedItem("email");
      const passwordField = form.elements.namedItem("password");
      const email = emailField.value.trim().toLowerCase();
      if (email === DEMO_EMAIL && passwordField.value === DEMO_PASSWORD) {
        showMessages(region, "success", [
          "Signed in as " + DEMO_EMAIL + ". This is a demo: nothing was sent or stored."
        ]);
      } else {
        passwordField.value = "";
        showMessages(region, "error", [
          "The email address or password is not recognised. Use the demo account shown above."
        ]);
      }
    });

    const forgot = one("#forgot-password-link");
    if (forgot) {
      forgot.addEventListener("click", function (event) {
        event.preventDefault();
        showMessages(region, "info", [
          "Password reset is not available in this demo. Use the demo account shown above."
        ]);
      });
    }
  }

  /* ---------- Catalogue: filters, sorting and pagination ---------- */

  function initCatalogue() {
    const form = one("#filter-form");
    const table = one("#results-table");
    if (!form || !table) {
      return;
    }
    const body = table.tBodies[0];
    const allRows = Array.from(body.rows);
    const summary = one("#results-summary");
    const empty = one("#no-results");
    const priceInput = one("#max-price");
    const priceOutput = one("#max-price-value");
    const pagination = one("#pagination");
    const query = (new URLSearchParams(window.location.search).get("q") || "").trim();
    const state = { page: pageFromHash(), sortIndex: -1, sortDirection: "ascending" };

    function pageFromHash() {
      const match = /^#page-(\d+)$/.exec(window.location.hash);
      return match ? Math.max(1, Number(match[1])) : 1;
    }

    function updatePriceOutput() {
      if (priceOutput) {
        priceOutput.textContent = "£" + priceInput.value;
      }
    }

    function matches(row) {
      const genre = form.elements.namedItem("genre").value;
      const checkedFormat = one("input[name='format']:checked", form);
      const format = checkedFormat ? checkedFormat.value : "any";
      const inStockOnly = form.elements.namedItem("in_stock").checked;
      if (genre !== "all" && row.getAttribute("data-genre") !== genre) {
        return false;
      }
      if (format !== "any" && row.getAttribute("data-format") !== format) {
        return false;
      }
      if (Number(row.getAttribute("data-price")) > Number(priceInput.value)) {
        return false;
      }
      if (inStockOnly && row.getAttribute("data-stock") !== "yes") {
        return false;
      }
      if (query && row.textContent.toLowerCase().indexOf(query.toLowerCase()) === -1) {
        return false;
      }
      return true;
    }

    function cellValue(row, index) {
      const cell = row.cells[index];
      if (!cell) {
        return "";
      }
      return cell.hasAttribute("data-value") ? cell.getAttribute("data-value") : cell.textContent.trim();
    }

    function sortType(index) {
      const header = table.tHead.rows[0].cells[index];
      const button = header ? one("button.sort-button", header) : null;
      return button ? button.getAttribute("data-type") || "text" : "text";
    }

    function compareRows(a, b) {
      if (state.sortIndex < 0) {
        return allRows.indexOf(a) - allRows.indexOf(b);
      }
      const left = cellValue(a, state.sortIndex);
      const right = cellValue(b, state.sortIndex);
      let result;
      if (sortType(state.sortIndex) === "number") {
        result = Number(left) - Number(right);
      } else {
        result = left.localeCompare(right, "en", { sensitivity: "base" });
      }
      if (result === 0) {
        result = allRows.indexOf(a) - allRows.indexOf(b);
      }
      return state.sortDirection === "descending" ? -result : result;
    }

    function updatePagination(totalPages) {
      if (!pagination) {
        return;
      }
      all("a[data-page]", pagination).forEach(function (link) {
        const kind = link.getAttribute("data-page");
        let target;
        let disabled;
        if (kind === "prev") {
          target = Math.max(1, state.page - 1);
          disabled = state.page <= 1;
        } else if (kind === "next") {
          target = Math.min(totalPages, state.page + 1);
          disabled = state.page >= totalPages;
        } else {
          target = Number(kind);
          disabled = target > totalPages;
          if (target === state.page) {
            link.setAttribute("aria-current", "page");
          } else {
            link.removeAttribute("aria-current");
          }
        }
        link.setAttribute("href", "#page-" + target);
        if (disabled) {
          link.setAttribute("aria-disabled", "true");
        } else {
          link.removeAttribute("aria-disabled");
        }
      });
    }

    function render() {
      const visible = allRows.filter(matches).sort(compareRows);
      const totalPages = Math.max(1, Math.ceil(visible.length / PAGE_SIZE));
      if (state.page > totalPages) {
        state.page = totalPages;
      }
      const start = (state.page - 1) * PAGE_SIZE;
      const pageRows = visible.slice(start, start + PAGE_SIZE);
      body.textContent = "";
      pageRows.forEach(function (row) {
        body.appendChild(row);
      });
      if (empty) {
        empty.hidden = visible.length !== 0;
      }
      if (summary) {
        let text;
        if (!visible.length) {
          text = "No books match these filters";
        } else {
          text = "Showing " + (start + 1) + " to " + (start + pageRows.length) + " of " + visible.length +
            (visible.length === 1 ? " book" : " books");
        }
        if (query) {
          text += " for “" + query + "”";
        }
        summary.textContent = text + ".";
      }
      updatePagination(totalPages);
    }

    function backToFirstPage() {
      state.page = 1;
      if (window.location.hash) {
        history.replaceState(null, "", window.location.pathname + window.location.search);
      }
    }

    function onFilterChange() {
      updatePriceOutput();
      backToFirstPage();
      render();
    }

    form.addEventListener("input", onFilterChange);
    form.addEventListener("change", onFilterChange);
    form.addEventListener("submit", function (event) {
      event.preventDefault();
      onFilterChange();
    });
    form.addEventListener("reset", function () {
      // The browser resets the values after this event, so render on the next tick.
      window.setTimeout(onFilterChange, 0);
    });

    all("th button.sort-button", table).forEach(function (button) {
      button.addEventListener("click", function () {
        const header = button.closest("th");
        const index = header.cellIndex;
        if (state.sortIndex === index) {
          state.sortDirection = state.sortDirection === "ascending" ? "descending" : "ascending";
        } else {
          state.sortIndex = index;
          state.sortDirection = "ascending";
        }
        all("th", table.tHead).forEach(function (cell) {
          cell.removeAttribute("aria-sort");
        });
        header.setAttribute("aria-sort", state.sortDirection);
        backToFirstPage();
        render();
      });
    });

    if (pagination) {
      pagination.addEventListener("click", function (event) {
        const link = event.target.closest("a[data-page]");
        if (link && link.getAttribute("aria-disabled") === "true") {
          event.preventDefault();
        }
      });
    }

    window.addEventListener("hashchange", function () {
      state.page = pageFromHash();
      render();
    });

    updatePriceOutput();
    render();
  }

  /* ---------- Contact page (fake logic, nothing sent or stored) ---------- */

  function initContact() {
    const form = one("#contact-form");
    const region = one("#contact-messages");
    if (!form || !region) {
      return;
    }
    form.addEventListener("submit", function (event) {
      event.preventDefault();
      const result = validateRequired(form);
      if (result.errors.length) {
        showMessages(region, "error", result.errors);
        result.firstInvalid.focus();
        return;
      }
      const name = form.elements.namedItem("name").value.trim();
      form.reset();
      showMessages(region, "success", [
        "Thank you, " + name + ". This is a demo, so your message was not sent or stored."
      ]);
    });

    const attach = one("#attach-button");
    if (attach) {
      attach.addEventListener("click", function () {
        showMessages(region, "info", ["Attachments are not available in this demo."]);
      });
    }
  }

  function init() {
    initBasket();
    initDialogs();
    initLogin();
    initCatalogue();
    initContact();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
