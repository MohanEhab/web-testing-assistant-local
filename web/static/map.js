/*
 * The visual element map (extra 6.4): links the numbered boxes on the screenshot with the rows of
 * the findings table.
 *
 * - Clicking a box ticks or unticks its element in the table. The tick fires a "change" event, so
 *   htmx saves the selection exactly as if the tester had ticked the box in the table.
 * - Pointing at (or tabbing to) a row lights up its box on the screenshot, and the other way round.
 * - "Show on screenshot" scrolls the box into view and flashes it.
 * - Each box's number badge goes to the first place beside the box that stays on the screenshot and
 *   covers no other box or badge (static/app.css draws the places).
 *
 * Without JavaScript every box is a plain link to its row.
 * The script uses event delegation on the document, so it keeps working after htmx replaces the
 * findings table (for example when a filter changes).
 */
(function () {
  "use strict";

  // An element may have no captured position, and a filter may hide its row.
  function boxFor(id) { return document.getElementById("box-" + id); }
  function rowFor(id) { return document.getElementById("finding-" + id); }
  function checkboxFor(id) { return document.getElementById("pick-" + id); }

  // Briefly highlight an element so the eye can find it after a scroll.
  function flash(element) {
    if (!element) { return; }
    element.classList.remove("is-flashing");
    void element.offsetWidth; // restart the animation when it is already running
    element.classList.add("is-flashing");
    window.setTimeout(function () { element.classList.remove("is-flashing"); }, 1600);
  }

  // Show the selected state on the box and the row of one element.
  function showSelected(id, selected) {
    var box = boxFor(id);
    var row = rowFor(id);
    if (box) { box.classList.toggle("is-selected", selected); }
    if (row) { row.classList.toggle("is-selected", selected); }
  }

  // Light up the box and row of one element while it is pointed at or focused.
  function showHover(id, on) {
    var box = boxFor(id);
    var row = rowFor(id);
    if (box) { box.classList.toggle("is-hover", on); }
    if (row) { row.classList.toggle("is-hover", on); }
  }

  // The element id carried by the closest box, row or "show on screenshot" link.
  function elementIdOf(target) {
    var holder = target.closest && target.closest("[data-element-id]");
    return holder ? holder.getAttribute("data-element-id") : null;
  }

  function setHiddenMarkers(toggle, visible) {
    toggle.setAttribute("aria-pressed", String(visible));
    toggle.textContent = visible ? "Hide hidden" : "Show hidden";
    document.querySelectorAll("#element-map .map-box[data-hidden-control]").forEach(function (box) {
      box.hidden = !visible;
    });
    placeBadges();
  }

  function toggleSelection(id) {
    var checkbox = checkboxFor(id);
    if (!checkbox || checkbox.disabled) { return; }
    checkbox.checked = !checkbox.checked;
    // The selection form saves this change in the same way as a click on its checkbox.
    checkbox.dispatchEvent(new Event("change", { bubbles: true }));
    showSelected(id, checkbox.checked);
    flash(rowFor(id));
  }

  function revealFilteredFinding(event, onReveal) {
    var form = document.querySelector("#findings-card .filters");
    if (!form || !window.htmx) { return; }
    event.preventDefault();
    // A selection save or filter request can have the table locked. Leave the active request alone.
    if (form.querySelector("select:disabled")) { return; }
    var selects = Array.from(form.querySelectorAll("select"));
    var previousValues = selects.map(function (select) { return select.value; });
    selects.forEach(function (select) { select.value = ""; });
    form.addEventListener("htmx:afterRequest", function (result) {
      var status = result.detail.xhr.status;
      if (status >= 200 && status < 300) {
        onReveal();
      } else {
        selects.forEach(function (select, index) { select.value = previousValues[index]; });
      }
    }, { once: true });
    form.requestSubmit();
  }

  document.addEventListener("click", function (event) {
    var showHidden = event.target.closest("#toggle-hidden");
    if (showHidden) {
      setHiddenMarkers(showHidden, showHidden.getAttribute("aria-pressed") === "false");
      return;
    }
    var box = event.target.closest(".map-box");
    if (box) {
      var id = box.getAttribute("data-element-id");
      if (checkboxFor(id)) {
        event.preventDefault();
        toggleSelection(id);
      } else {
        revealFilteredFinding(event, function () { toggleSelection(id); });
      }
      return;
    }
    var findingLink = event.target.closest("a[data-finding-id]");
    if (findingLink) {
      var findingId = findingLink.getAttribute("data-finding-id");
      if (!rowFor(findingId)) {
        revealFilteredFinding(event, function () {
          var checkbox = checkboxFor(findingId);
          if (checkbox) { checkbox.focus(); }
          flash(rowFor(findingId));
        });
      }
      return;
    }
    var showLink = event.target.closest(".show-box");
    if (showLink) {
      var target = boxFor(showLink.getAttribute("data-element-id"));
      if (!target) { return; }
      event.preventDefault();
      if (target.hidden) { setHiddenMarkers(document.getElementById("toggle-hidden"), true); }
      target.scrollIntoView({ behavior: "smooth", block: "center" });
      target.focus({ preventScroll: true });
      flash(target);
    }
  });

  // Keep the box in step when a checkbox in the table changes.
  document.addEventListener("change", function (event) {
    if (event.target.matches && event.target.matches("input.pick")) {
      showSelected(event.target.value, event.target.checked);
    }
  });

  // Pointing at, or moving the keyboard focus to, a box or a row lights up both.
  ["mouseover", "focusin"].forEach(function (name) {
    document.addEventListener(name, function (event) {
      var id = elementIdOf(event.target);
      if (id) { showHover(id, true); }
    });
  });
  ["mouseout", "focusout"].forEach(function (name) {
    document.addEventListener(name, function (event) {
      var id = elementIdOf(event.target);
      if (id) { showHover(id, false); }
    });
  });

  // A rapid series of edits can queue several saves. Only a response to a
  // request carrying the latest edit can make it safe to leave the page.
  var selectionRevision = 0;
  var selectionWrites = new WeakMap();
  function warnBeforeLeaving(event) {
    event.preventDefault();
    event.returnValue = true;
  }
  function selectionStatus(text) {
    var status = document.getElementById("selection-save-status");
    if (status) {
      status.textContent = text;
      status.hidden = false;
    }
  }
  // Capture the change before htmx's form listener can send the request.
  document.addEventListener("change", function (event) {
    if (!event.target.matches("#selection-form input.pick")) { return; }
    selectionRevision++;
    selectionStatus("Saving selection… Keep this page open.");
    window.addEventListener("beforeunload", warnBeforeLeaving);
  }, true);
  document.addEventListener("htmx:beforeSend", function (event) {
    var source = event.detail.elt;
    if (source && (source.id === "selection-form" || source.id === "ask-form")) {
      selectionWrites.set(event.detail.xhr, selectionRevision);
    }
  });

  // If autosave fails, keep the current rows until a retry or main Ask saves their ticks.
  // Otherwise filtering could discard unsaved ticks before an authoritative Ask includes them.
  document.addEventListener("htmx:beforeSwap", function (event) {
    var source = event.detail.requestConfig.elt;
    if (source.id === "selection-form" && event.detail.xhr.status >= 400) {
      // Keep the Ask button available even for a 422 (which this app normally swaps in).
      event.detail.shouldSwap = false;
    }
  });

  document.addEventListener("htmx:afterRequest", function (event) {
    var source = event.detail.elt;
    var error = document.getElementById("selection-save-error");
    if (!source || !error) { return; }
    var isSelection = source.id === "selection-form";
    var isAsk = source.id === "ask-form";
    var xhr = event.detail.xhr;
    var saved = xhr.status >= 200 && xhr.status < 300;
    var savedByAsk = isAsk && (saved || (xhr.status === 422 &&
      xhr.getResponseHeader("HX-Trigger") === "phase2-state-changed"));
    if (selectionRevision && selectionWrites.get(xhr) === selectionRevision) {
      if ((isSelection && saved) || savedByAsk) {
        window.removeEventListener("beforeunload", warnBeforeLeaving);
        selectionStatus("Selection saved.");
      } else if (isSelection) {
        selectionStatus("Selection not saved. Change a tick to retry.");
      }
    }
    if (isSelection) {
      error.hidden = saved;
    } else if (savedByAsk) {
      // The empty-goal/empty-selection validation response also saves the snapshot.
      error.hidden = true;
    }
    // htmx removes its own disabled attributes before afterRequest, so restore this guard.
    if (!error.hidden) {
      document.querySelectorAll("#findings-card .filters select").forEach(function (select) {
        select.disabled = true;
      });
    }
  });

  // After htmx swaps in a new findings table, mark the boxes from the ticks it shows.
  document.addEventListener("htmx:afterSwap", function () {
    var picks = document.querySelectorAll("input.pick");
    for (var i = 0; i < picks.length; i++) {
      showSelected(picks[i].value, picks[i].checked);
    }
  });

  // The places a number badge can take, best first; the name is the data-num value that app.css draws.
  // Each place gives the box edge the badge's left side starts from, then how many badge widths to
  // move left, and the same for its top side and the badge height. The left of a control is most
  // often empty margin, and text runs on to its right, so the places on the left come first; only
  // the last one puts the badge inside the box, over the element it names.
  var BADGE_PLACES = [
    ["corner", "left", -1, "top", -1],
    ["beside", "left", -1, "top", 0],
    ["corner-right", "right", 0, "top", -1],
    ["beside-right", "right", 0, "top", 0],
    ["above", "left", 0, "top", -1],
    ["below", "left", 0, "bottom", 0],
    ["inside", "left", 0, "top", 0]
  ];
  var TOUCH = 2; // CSS pixels: a badge may touch a box, as boxes drawn edge to edge do, but not cover it

  // Where a badge of the given size lands in one place, in the same coordinates as the box.
  function badgeRect(place, box, width, height) {
    var left = box[place[1]] + place[2] * width;
    var top = box[place[3]] + place[4] * height;
    return { left: left, top: top, right: left + width, bottom: top + height };
  }

  function covers(first, second) {
    return Math.min(first.right, second.right) - Math.max(first.left, second.left) > TOUCH &&
      Math.min(first.bottom, second.bottom) - Math.max(first.top, second.top) > TOUCH;
  }

  // Give each badge the first place that stays on the screenshot and covers no other box and no
  // badge placed before it. When every place covers something, the one that covers least wins. A
  // badge inside its own box counts as half: it covers its element, but it cannot be taken for the
  // badge of another box, as one that covers that box can.
  function placeBadges() {
    var frame = document.getElementById("element-map");
    if (!frame) { return; }
    var origin = frame.getBoundingClientRect();
    var boxes = frame.querySelectorAll(".map-box:not([hidden])");
    var taken = [];
    var sizes = [];
    // Read every size first and write afterwards, so the browser lays the page out only once.
    for (var i = 0; i < boxes.length; i++) {
      var r = boxes[i].getBoundingClientRect();
      taken.push({ left: r.left - origin.left, top: r.top - origin.top,
                   right: r.right - origin.left, bottom: r.bottom - origin.top });
      var num = boxes[i].querySelector(".map-num");
      sizes.push(num ? num.getBoundingClientRect() : null);
    }
    var places = [];
    for (var b = 0; b < boxes.length; b++) {
      if (!sizes[b]) { places.push(null); continue; }
      var best = null;
      var bestRect = null;
      var bestCost = Infinity;
      for (var p = 0; p < BADGE_PLACES.length && bestCost > 0; p++) {
        var rect = badgeRect(BADGE_PLACES[p], taken[b], sizes[b].width, sizes[b].height);
        var onShot = rect.left >= 0 && rect.top >= 0 && rect.right <= origin.width && rect.bottom <= origin.height;
        var cost = (onShot ? 0 : 100) + (BADGE_PLACES[p][0] === "inside" ? 0.5 : 0);
        for (var t = 0; t < taken.length; t++) {
          if (t !== b && covers(rect, taken[t])) { cost += 1; }
        }
        if (cost < bestCost) { best = BADGE_PLACES[p][0]; bestRect = rect; bestCost = cost; }
      }
      places.push(best);
      taken.push(bestRect);
    }
    for (var w = 0; w < boxes.length; w++) {
      if (places[w]) { boxes[w].setAttribute("data-num", places[w]); }
    }
  }

  // Place the badges now, and again when the screenshot changes size or the web font arrives,
  // because the boxes scale with the screenshot while the badges keep their size.
  if (document.getElementById("element-map")) {
    placeBadges();
    if (window.ResizeObserver) {
      new ResizeObserver(placeBadges).observe(document.getElementById("element-map"));
    } else {
      window.addEventListener("resize", placeBadges);
    }
    if (document.fonts && document.fonts.ready) { document.fonts.ready.then(placeBadges); }
  }
})();
