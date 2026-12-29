// capture.js: the page-side half of the inspector.
//
// The worker (worker.py) reads this file and runs it in the page with page.evaluate_handle(). It is
// one arrow function that receives a few options and returns an object with two parts:
//
//   data      plain JSON: one record per interactive element, the text samples for the injection
//             guard, repeated id values, the page title and the page size;
//   elements  the element objects themselves, in the same order as data.records, so the worker can
//             ask Playwright whether a locator matches exactly this element.
//
// The code only reads the page. It changes nothing, follows nothing and never runs page text as code.
// The rules for roles, accessible names, "hidden" and "disabled" follow the ones Playwright uses for
// get_by_role, is_visible and is_enabled, so the locators the worker builds from these records match.

(options) => {
  const MAX_ELEMENTS = options.maxElements || 500;
  const MAX_SAMPLES = options.maxSamples || 2000;
  const MAX_SAMPLE_TEXT = 2000;

  // ---------------------------------------------------------------------------------------------
  // Small helpers
  // ---------------------------------------------------------------------------------------------

  // A scoped capture can contain a copy of a value from a form outside its root.
  // Read native form state in this document only. The comparison vocabulary never leaves this closure.
  const folded = (text) => text.normalize("NFKC").toLowerCase().replace(/\s+/g, " ").trim();
  const styleOf = (el) => window.getComputedStyle(el);
  const privateValues = new Set();
  const singleWords = new Set();
  const publicInputTypes = new Set(["button", "submit", "reset", "image", "checkbox", "radio", "range", "color"]);
  // A hidden return_to default can repeat the exact address the tester already supplied.
  // Treat it as redundant only for checking that address. All other observations remain filtered.
  const address = location.href;
  const addressEchoKey = address === options.requestedUrl && address === location.origin + location.pathname
    ? folded(address) : null;
  // A requested /resource/123 or /resources/123 may also use 123 as the form's
  // resource_id. Only that exact path component is redundant, never a query, a
  // redirect, or an unrelated hidden token. A quantity alone proves nothing.
  const route = addressEchoKey && /\/([a-z][a-z0-9]*)(?:[-_][a-z0-9_-]+)?\/([1-9][0-9]{0,9})\/?$/i.exec(location.pathname);
  const routeId = route?.[2];
  let hasRouteId = false;
  let protectRouteId = false;
  let protectAddressEcho = false;
  let privateSize = 0;
  // Some forms echo the public action in a hidden routing field. Never infer a
  // public word from arbitrary input. Require the route AND a visible submit.
  const actionWords = new Set(["signup", "login", "register", "subscribe"]);
  const actionSources = new Map();
  function publicActionSource(field, word) {
    const form = field.form;
    if (!form || field.type !== "hidden" || field.name !== "form_type" ||
        field.value !== word || field.defaultValue !== word || field.getAttribute("value") !== word ||
        form.method !== "post" || !form.hasAttribute("action") ||
        !["http:", "https:"].includes(location.protocol)) return null;
    let target;
    try { target = new URL(form.getAttribute("action"), document.baseURI); }
    catch { return null; }
    if (target.href !== location.origin + "/" + word) return null;
    for (const button of form.querySelectorAll("button")) {
      if (button.form !== form || button.type !== "submit" || button.matches(":disabled, [formaction], [formmethod]") ||
          !button.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})) continue;
      if (!hiddenReason(button) && folded(button.innerText) === word) return field;
    }
    return null;
  }
  for (const field of document.querySelectorAll("input,textarea")) {
    if (field.tagName === "INPUT" && publicInputTypes.has(field.type)) continue;
    for (const raw of [field.value, field.defaultValue]) {
      if (!raw) continue;
      if (raw.length <= 8192) {
        const key = folded(raw);
        // A second source (including an editable field's default) vetoes the
        // exception regardless of order. Check it before vocabulary deduplication.
        if (actionWords.has(key)) {
          if (!actionSources.has(key)) actionSources.set(key, publicActionSource(field, key));
          else if (actionSources.get(key) !== field) actionSources.set(key, null);
        }
        if (key === addressEchoKey && !(raw === address && field.tagName === "INPUT" &&
          field.type === "hidden" && field.name === "return_to" && field.defaultValue === address)) {
          protectAddressEcho = true;
        }
        // Check every source before deduplication, including a changed live
        // value whose original default still matches the address.
        if (key === routeId) {
          const pristine = field.tagName === "INPUT" && field.value === routeId &&
            field.defaultValue === routeId && field.getAttribute("value") === routeId;
          const resource = /^([a-z][a-z0-9]*)[-_]id$/i.exec(field.name)?.[1].toLowerCase();
          if (pristine && field.type === "hidden" && resource &&
            [resource, resource + "s"].includes(route[1].toLowerCase())) {
            hasRouteId = true;
          } else if (!(pristine && field.type === "number" && /^(quantity|qty)$/i.test(field.name))) {
            protectRouteId = true;
          }
        }
        if (!key || privateValues.has(key) || singleWords.has(key)) continue;
        (/^[\p{L}\p{N}]$/u.test(key) ? singleWords : privateValues).add(key);
        privateSize += key.length;
      }
      if (raw.length > 8192 || privateSize > 65536 || privateValues.size + singleWords.size > 256) {
        return {data: {error: "Private form values exceed the capture privacy limit.",
          hasPrivateFormValues: true, title: ""}, elements: []};
      }
    }
  }
  const hasPrivateFormValues = privateValues.size + singleWords.size > 0;
  function safeText(text, {redundantAddress = null, redundantId = null, label = false} = {}) {
    if (!hasPrivateFormValues || !text) return text;
    const key = folded(text);
    for (const value of privateValues) {
      if (value === redundantAddress || value === redundantId || !key.includes(value)) continue;
      if (label && actionSources.get(value) && key.split(/[^\p{L}\p{N}_]+/u)
        .every(part => !part.includes(value) || part === value)) continue;
      return "";
    }
    if (singleWords.size && (key.match(/[\p{L}\p{N}_]+/gu) || [])
      .some((word) => word !== redundantId && singleWords.has(word))) return "";
    return text;
  }
  const privacy = {hasPrivateFormValues, title: safeText(document.title, {label: true})};
  const redundantId = hasRouteId && !protectRouteId ? routeId : null;
  if (hasPrivateFormValues && !safeText(address, {redundantAddress: protectAddressEcho ? null : addressEchoKey, redundantId})) {
    return {data: {...privacy, error: "The page address contains a private form value.",
      privateLocation: true}, elements: []};
  }
  if (options.privacyOnly) return {
    data: privacy, elements: [],
    // The worker may offer a CORS-readable public display resource's text for comparison.
    // Only the yes/no result crosses back into the worker; the private vocabulary stays here.
    allowsCacheText: value => Boolean(safeText(value))
  };

  // Withhold complete observations before any display-length clipping.
  const normalise = (text, label = false) => (safeText(text, {label}) || "").replace(/\s+/g, " ").trim();
  const visibleAction = el => (el.tagName === "A" || el.tagName === "BUTTON") &&
    actionSources.size > 0 && !hiddenReason(el) && el.checkVisibility({checkOpacity: true});
  const publicHook = (el, name, value) => name === "data-qa" &&
    /^[a-z]+-(?:email|name|button)$/.test(value) && el.form &&
    actionSources.get(value.split("-")[0])?.form === el.form && !hiddenReason(el);

  const tagOf = (el) => el.tagName.toUpperCase();

  // Roles Playwright accepts in a role attribute (the first valid token wins).
  const VALID_ROLES = new Set((
    "alert alertdialog application article banner blockquote button caption cell checkbox code " +
    "columnheader combobox complementary contentinfo definition deletion dialog directory document " +
    "emphasis feed figure form generic grid gridcell group heading img insertion link list listbox " +
    "listitem log main mark marquee math meter menu menubar menuitem menuitemcheckbox menuitemradio " +
    "navigation none note option paragraph presentation progressbar radio radiogroup region row " +
    "rowgroup rowheader scrollbar search searchbox separator slider spinbutton status strong " +
    "subscript superscript switch tab table tablist tabpanel term textbox time timer toolbar " +
    "tooltip tree treegrid treeitem").split(" "));

  // Roles that make an element with a role attribute interactive.
  const INTERACTIVE_ROLES = new Set((
    "button checkbox combobox link listbox menuitem menuitemcheckbox menuitemradio option radio " +
    "scrollbar searchbox slider spinbutton switch tab textbox treeitem").split(" "));

  // Roles whose accessible name comes from their content (their text).
  const NAME_FROM_CONTENT = new Set((
    "button cell checkbox columnheader gridcell heading link menuitem menuitemcheckbox " +
    "menuitemradio option radio row rowheader switch tab tooltip treeitem").split(" "));

  // Roles for which aria-disabled="true" counts (Playwright's list).
  const ARIA_DISABLED_ROLES = new Set((
    "application button composite gridcell group input link menuitem scrollbar separator tab " +
    "checkbox columnheader combobox grid listbox menu menubar menuitemcheckbox menuitemradio " +
    "option radio radiogroup row rowheader searchbox select slider spinbutton switch tablist " +
    "textbox toolbar tree treegrid treeitem").split(" "));

  // Containers a locator can be scoped by when a name repeats on the page.
  const SCOPE_ROLES = new Set((
    "article navigation complementary main banner contentinfo region form search dialog " +
    "alertdialog group tabpanel").split(" "));

  // Input types whose role is decided by the type.
  const INPUT_TYPE_ROLE = {
    button: "button", checkbox: "checkbox", image: "button", number: "spinbutton", radio: "radio",
    range: "slider", reset: "button", submit: "button",
  };

  // Input types a person types text into (these can be "editable").
  const TEXT_ENTRY_TYPES = new Set((
    "text email password search tel url number date datetime-local month time week").split(" "));

  // An ancestor of these kinds stops <header> and <footer> from being the page's banner or footer.
  const LANDMARK_BLOCKERS = "article, aside, main, nav, section";

  // ---------------------------------------------------------------------------------------------
  // Which elements are interactive
  // ---------------------------------------------------------------------------------------------

  const CANDIDATES = [
    "a[href]", "area[href]", "button", 'input:not([type="hidden" i])', "select", "textarea",
    "summary", "[contenteditable]", "[role]", "[tabindex]", "[onclick]", "a.btn", "a.button",
  ].join(", ");

  // A delegated listener is invisible in markup. Accept a named button-style anchor
  // only with an action or item identifier. Never infer an ARIA role or a click handler.
  function scriptedAnchor(el) {
    if (tagOf(el) !== "A" || el.hasAttribute("href") || el.hasAttribute("role") ||
        el.hasAttribute("onclick") || !el.matches("a.btn, a.button")) return false;
    for (const {name, value} of el.attributes) {
      if (/^data-(?:action|command|id|[a-z0-9_-]+-id)$/.test(name) && value.trim()) {
        return hasExplicitName(el) || !!normalise(el.textContent);
      }
    }
    return false;
  }

  function isInteractive(el) {
    const tag = tagOf(el);
    if (["BUTTON", "SELECT", "TEXTAREA"].includes(tag)) return true;
    if (tag === "INPUT") return (el.getAttribute("type") || "").toLowerCase() !== "hidden";
    if ((tag === "A" || tag === "AREA") && el.hasAttribute("href")) return true;
    // A <summary> is the clickable heading of a <details>, but only the first one counts.
    if (tag === "SUMMARY") {
      const details = el.parentElement;
      return !!details && tagOf(details) === "DETAILS" && details.querySelector(":scope > summary") === el;
    }
    const role = explicitRole(el);
    if (role && INTERACTIVE_ROLES.has(role)) return true;
    // Only the outermost element of an editable area is recorded.
    if (el.isContentEditable && !(el.parentElement && el.parentElement.isContentEditable)) return true;
    // tabindex="0" or higher puts the element in the keyboard order, so a user can act on it.
    if (el.hasAttribute("tabindex") && parseInt(el.getAttribute("tabindex"), 10) >= 0) return true;
    if (el.hasAttribute("onclick")) return true;
    return scriptedAnchor(el);
  }

  // ---------------------------------------------------------------------------------------------
  // Roles
  // ---------------------------------------------------------------------------------------------

  // The first valid token of the role attribute. "none" and "presentation" are ignored, because a
  // focusable element keeps its own role (the ARIA conflict rule).
  function explicitRole(el) {
    const tokens = (el.getAttribute("role") || "").trim().split(/\s+/);
    for (const token of tokens) {
      const role = token.toLowerCase();
      if (VALID_ROLES.has(role)) return role === "none" || role === "presentation" ? null : role;
    }
    return null;
  }

  function hasExplicitName(el) {
    return !!(normalise(el.getAttribute("aria-label")) || el.getAttribute("aria-labelledby") ||
      normalise(el.getAttribute("title")));
  }

  // The role an element has without a role attribute (only the tags this file needs).
  function implicitRole(el) {
    const tag = tagOf(el);
    switch (tag) {
      case "A":
      case "AREA":
        return el.hasAttribute("href") ? "link" : null;
      case "BUTTON":
        return "button";
      case "INPUT": {
        const type = (el.type || "").toLowerCase();
        if (["email", "search", "tel", "text", "url", ""].includes(type)) {
          const listId = el.getAttribute("list");
          const list = listId ? document.getElementById(listId) : null;
          if (list && tagOf(list) === "DATALIST") return "combobox";
          return type === "search" ? "searchbox" : "textbox";
        }
        if (type === "hidden") return null;
        if (type === "file") return "button";
        return INPUT_TYPE_ROLE[type] || "textbox";
      }
      case "SELECT":
        return el.multiple || el.size > 1 ? "listbox" : "combobox";
      case "TEXTAREA":
        return "textbox";
      case "ARTICLE": return "article";
      case "ASIDE": return "complementary";
      case "DIALOG": return "dialog";
      case "DETAILS":
      case "FIELDSET":
        return "group";
      case "MAIN": return "main";
      case "NAV": return "navigation";
      case "SEARCH": return "search";
      case "FORM": return hasExplicitName(el) ? "form" : null;
      case "SECTION": return hasExplicitName(el) ? "region" : null;
      case "HEADER": return el.parentElement && el.parentElement.closest(LANDMARK_BLOCKERS) ? null : "banner";
      case "FOOTER": return el.parentElement && el.parentElement.closest(LANDMARK_BLOCKERS) ? null : "contentinfo";
      default:
        return null;
    }
  }

  const roleOf = (el) => explicitRole(el) || implicitRole(el);

  // ---------------------------------------------------------------------------------------------
  // Hidden for assistive technology (what get_by_role skips unless include_hidden=True)
  // ---------------------------------------------------------------------------------------------

  function hiddenByDisplayOrAriaHidden(el) {
    for (let node = el; node; node = node.parentElement) {
      const style = styleOf(node);
      if (style.display === "none") return true;
      if ((node.getAttribute("aria-hidden") || "").toLowerCase() === "true") return true;
    }
    return false;
  }

  function isHiddenForAria(el) {
    if (["STYLE", "SCRIPT", "NOSCRIPT", "TEMPLATE"].includes(tagOf(el))) return true;
    const style = styleOf(el);
    if (!el.checkVisibility() || style.visibility !== "visible") return true;
    return hiddenByDisplayOrAriaHidden(el);
  }

  function hasAriaHiddenAncestorOrSelf(el) {
    return !!el.closest('[aria-hidden="true" i]');
  }

  // ---------------------------------------------------------------------------------------------
  // Accessible names (a reduced form of the W3C accessible name rules, in Playwright's order)
  // ---------------------------------------------------------------------------------------------

  // The text of an element's content, as used for names: text nodes, image alt text, the names of
  // child elements that have their own aria-label, and the values of embedded fields. `skip` is the
  // element being named, which must not be read into its own label.
  // Text that CSS adds before or after an element (content: "..." or content: attr(name)).
  // Browsers and Playwright include it in the accessible name, so a sort arrow added by a style
  // sheet is part of a button's name. Images and counters are left out, as Playwright does.
  function pseudoText(el, which) {
    const style = window.getComputedStyle(el, which);
    if (!style || style.visibility === "hidden") return "";
    const content = style.content || "";
    let text = null;
    const quote = content[0];
    if (content.length >= 2 && (quote === '"' || quote === "'") && content[content.length - 1] === quote) {
      text = content.slice(1, -1).replace(/\\(.)/g, "$1");
    } else {
      const attribute = /^attr\(\s*([\w-]+)\s*\)$/.exec(content);
      if (attribute) text = el.getAttribute(attribute[1]) || "";
    }
    if (text === null) return "";
    return (style.display || "inline") === "inline" ? text : " " + text + " ";
  }

  function contentText(el, skip, insideReference) {
    return pseudoText(el, "::before") + childrenText(el, skip, insideReference) + pseudoText(el, "::after");
  }

  function childrenText(el, skip, insideReference) {
    let out = "";
    for (const child of el.childNodes) {
      if (child.nodeType === Node.TEXT_NODE) {
        out += child.data;
        continue;
      }
      if (child.nodeType !== Node.ELEMENT_NODE || child === skip) continue;
      // Hidden children are left out, except inside an element named by aria-labelledby.
      if (!insideReference && isHiddenForAria(child)) continue;
      const tag = tagOf(child);
      if (["STYLE", "SCRIPT", "NOSCRIPT", "TEMPLATE"].includes(tag)) continue;
      const label = normalise(child.getAttribute("aria-label"));
      let piece;
      if (label) piece = label;
      else if (tag === "IMG" || (tag === "INPUT" && child.type === "image")) piece = child.getAttribute("alt") || "";
      else if (tag === "INPUT" && TEXT_ENTRY_TYPES.has((child.type || "").toLowerCase())) piece = child.value || "";
      else if (tag === "SELECT") piece = child.selectedOptions.length ? child.selectedOptions[0].textContent : "";
      else if (tag === "TEXTAREA") piece = child.value || "";
      else piece = contentText(child, skip, insideReference);
      // Block-level children are separate words.
      const display = styleOf(child).display;
      out += display && display.startsWith("inline") ? piece : " " + piece + " ";
    }
    return out;
  }

  function textOfLabels(el) {
    const labels = el.labels ? Array.from(el.labels) : [];
    return normalise(labels.map((label) => contentText(label, el, false)).join(" "));
  }

  // Returns [name, source]; source is one of aria-labelledby, aria-label, label, alt, title,
  // placeholder, text, value or none.
  function accessibleName(el, role) {
    const tag = tagOf(el);

    const labelledBy = (el.getAttribute("aria-labelledby") || "").split(/\s+/).filter(Boolean);
    if (labelledBy.length) {
      const parts = labelledBy
        .map((id) => document.getElementById(id))
        .filter(Boolean)
        .map((ref) => normalise(ref.getAttribute("aria-label")) || contentText(ref, null, true));
      const text = normalise(parts.join(" "));
      if (text) return [text, "aria-labelledby"];
    }

    const ariaLabel = normalise(el.getAttribute("aria-label"));
    if (ariaLabel) return [ariaLabel, "aria-label"];

    const title = normalise(el.getAttribute("title"));

    if (tag === "INPUT") {
      const type = (el.type || "").toLowerCase();
      if (["button", "submit", "reset"].includes(type)) {
        const value = normalise(el.getAttribute("value"));
        if (value) return [value, "value"];
        if (type === "submit") return ["Submit", "value"];
        if (type === "reset") return ["Reset", "value"];
        return title ? [title, "title"] : ["", "none"];
      }
      if (type === "image") {
        const fromLabels = textOfLabels(el);
        if (fromLabels) return [fromLabels, "label"];
        const alt = normalise(el.getAttribute("alt"));
        if (alt) return [alt, "alt"];
        if (title) return [title, "title"];
        return ["Submit", "value"];
      }
    }

    if (["INPUT", "SELECT", "TEXTAREA"].includes(tag)) {
      if (el.labels && el.labels.length) {
        const fromLabels = textOfLabels(el);
        return fromLabels ? [fromLabels, "label"] : ["", "none"];
      }
      if (tag === "INPUT" && (el.type || "").toLowerCase() === "file") return ["Choose File", "value"];
      const type = (el.type || "").toLowerCase();
      const usesPlaceholder = tag === "TEXTAREA" ||
        (tag === "INPUT" && ["text", "password", "search", "tel", "email", "url"].includes(type));
      if (title) return [title, "title"];
      const placeholder = normalise(el.getAttribute("placeholder"));
      if (usesPlaceholder && placeholder) return [placeholder, "placeholder"];
      return ["", "none"];
    }

    if (tag === "IMG" || tag === "AREA") {
      const alt = normalise(el.getAttribute("alt"));
      if (alt) return [alt, "alt"];
    }

    if (NAME_FROM_CONTENT.has(role) || (tag === "SUMMARY" && !role)) {
      const text = normalise(contentText(el, null, false), visibleAction(el));
      if (text) return [text, "text"];
    }

    if (title) return [title, "title"];
    return ["", "none"];
  }

  // The name of a container used for scoping (an article, a nav, a dialog, ...). Containers are not
  // named by their content, only by aria-labelledby, aria-label, a fieldset's legend or a title.
  function containerName(el) {
    const labelledBy = (el.getAttribute("aria-labelledby") || "").split(/\s+/).filter(Boolean);
    if (labelledBy.length) {
      const text = normalise(labelledBy
        .map((id) => document.getElementById(id))
        .filter(Boolean)
        .map((ref) => contentText(ref, null, true))
        .join(" "));
      if (text) return text;
    }
    const ariaLabel = normalise(el.getAttribute("aria-label"));
    if (ariaLabel) return ariaLabel;
    if (tagOf(el) === "FIELDSET") {
      const legend = el.querySelector(":scope > legend");
      if (legend) {
        const text = normalise(contentText(legend, null, false));
        if (text) return text;
      }
    }
    return normalise(el.getAttribute("title"));
  }

  // ---------------------------------------------------------------------------------------------
  // Visibility as a person sees it, with the reason when it is not visible
  // ---------------------------------------------------------------------------------------------

  // True when the element sits in a closed <details> (outside its summary), or inside a region that
  // a control with aria-expanded="false" says it controls.
  function isCollapsed(el) {
    const details = el.parentElement ? el.parentElement.closest("details:not([open])") : null;
    if (details) {
      const summary = details.querySelector(":scope > summary");
      if (!(summary && summary.contains(el))) return true;
    }
    for (const control of document.querySelectorAll('[aria-expanded="false" i][aria-controls]')) {
      for (const id of control.getAttribute("aria-controls").split(/\s+/)) {
        const region = id ? document.getElementById(id) : null;
        if (region && region.contains(el)) return true;
      }
    }
    return false;
  }

  function hiddenByHiddenAttribute(el) {
    for (let node = el; node; node = node.parentElement) {
      if (node.hasAttribute("hidden") && styleOf(node).display === "none") return true;
    }
    return false;
  }

  // True when an ancestor with overflow hidden or clip cuts the element off completely, or the
  // element is shrunk to one pixel or less (the usual "visually hidden" trick).
  function isClipped(el, rect) {
    if (rect.width <= 1 && rect.height <= 1) return true;
    for (let node = el.parentElement; node && node !== document.body; node = node.parentElement) {
      const style = styleOf(node);
      const clips = ["hidden", "clip"].includes(style.overflowX) || ["hidden", "clip"].includes(style.overflowY);
      if (!clips) continue;
      const box = node.getBoundingClientRect();
      const outside = rect.right <= box.left || rect.left >= box.right || rect.bottom <= box.top || rect.top >= box.bottom;
      if (outside) return true;
    }
    return false;
  }

  // Off-screen: the box lies wholly outside the document (above it or to its left, for example a
  // "skip to content" link parked at top: -3rem until it gets focus).
  function isOffScreen(rect) {
    const page = document.documentElement;
    const left = rect.left + window.scrollX;
    const top = rect.top + window.scrollY;
    const width = Math.max(page.scrollWidth, page.clientWidth);
    const height = Math.max(page.scrollHeight, page.clientHeight);
    return left + rect.width <= 0 || top + rect.height <= 0 || left >= width || top >= height;
  }

  function hiddenReason(el) {
    const rendered = el.getClientRects().length > 0;
    if (!rendered) {
      if (isCollapsed(el)) return "collapsed";
      if (hiddenByHiddenAttribute(el)) return "hidden attribute";
      return "display none";
    }
    if (!el.checkVisibility()) return isCollapsed(el) ? "collapsed" : "display none";
    if (styleOf(el).visibility !== "visible") return "visibility hidden";
    const rect = el.getBoundingClientRect();
    if (rect.width === 0 || rect.height === 0) return "zero size";
    if (isClipped(el, rect)) return "clipped";
    if (isOffScreen(rect)) return "off-screen";
    return null;
  }

  // ---------------------------------------------------------------------------------------------
  // Enabled and editable, as Playwright's is_enabled and is_editable decide them
  // ---------------------------------------------------------------------------------------------

  function disabledByAria(el) {
    let node = el;
    let ancestor = false;
    while (node) {
      if (!ancestor && !ARIA_DISABLED_ROLES.has(roleOf(node) || "")) return false;
      const value = (node.getAttribute("aria-disabled") || "").toLowerCase();
      if (value === "true") return true;
      if (value === "false") return false;
      node = node.parentElement;
      ancestor = true;
    }
    return false;
  }

  function nativelyDisabled(el) {
    return ["BUTTON", "INPUT", "SELECT", "TEXTAREA", "OPTION", "OPTGROUP"].includes(tagOf(el)) && el.matches(":disabled");
  }

  function isEditable(el, enabled) {
    if (!enabled) return false;
    const tag = tagOf(el);
    const readOnly = el.hasAttribute("readonly") || (el.getAttribute("aria-readonly") || "").toLowerCase() === "true";
    if (tag === "TEXTAREA") return !readOnly;
    if (tag === "INPUT") return TEXT_ENTRY_TYPES.has((el.type || "").toLowerCase()) && !readOnly;
    return el.isContentEditable && !readOnly;
  }

  // ---------------------------------------------------------------------------------------------
  // Where the element is: CSS path, XPath, landmark region, scopes, nearby text
  // ---------------------------------------------------------------------------------------------

  // An id that looks made by a framework (long numbers or hex, or a known prefix) may change on
  // every build, so it is not used as an anchor.
  function looksGenerated(id) {
    return /\d{4,}|[0-9a-f]{8,}|^(ember|react|ng-|mui-|radix-|headlessui-|:r)/i.test(id) || id.includes(":");
  }

  function idIsUsable(id) {
    return !!safeText(id) && !looksGenerated(id) && document.querySelectorAll("#" + CSS.escape(id)).length === 1;
  }

  // One step of a CSS path: the tag, with :nth-of-type when a sibling has the same tag.
  function cssStep(node) {
    const tag = node.localName;
    const parent = node.parentElement;
    if (!parent) return tag;
    const same = Array.from(parent.children).filter((child) => child.localName === tag);
    return same.length > 1 ? `${tag}:nth-of-type(${same.indexOf(node) + 1})` : tag;
  }

  // A CSS path anchored at the nearest ancestor with a unique, stable id (not the element's own id,
  // which already has its own locator), or at <html> when there is none.
  function cssPath(el) {
    const steps = [cssStep(el)];
    for (let node = el.parentElement; node; node = node.parentElement) {
      if (idIsUsable(node.id)) {
        steps.unshift("#" + CSS.escape(node.id));
        return steps.join(" > ");
      }
      steps.unshift(cssStep(node));
    }
    return steps.join(" > ");
  }

  function xPath(el) {
    const steps = [];
    for (let node = el; node && node.nodeType === Node.ELEMENT_NODE; node = node.parentElement) {
      const tag = node.localName;
      const parent = node.parentElement;
      if (!parent) {
        steps.unshift(tag);
        break;
      }
      const same = Array.from(parent.children).filter((child) => child.localName === tag);
      steps.unshift(same.length > 1 ? `${tag}[${same.indexOf(node) + 1}]` : tag);
    }
    return "/" + steps.join("/");
  }

  // The nearest landmark around the element, in the words of wta/models.py.
  function regionOf(el) {
    for (let node = el.parentElement; node; node = node.parentElement) {
      const tag = tagOf(node);
      const role = explicitRole(node);
      if (role === "dialog" || role === "alertdialog" || tag === "DIALOG") return "dialog";
      if (tag === "FORM" || role === "form" || role === "search" || tag === "SEARCH") return "form";
      if (role === "navigation" || (!role && tag === "NAV")) return "nav";
      if (role === "main" || (!role && tag === "MAIN")) return "main";
      if (role === "complementary" || (!role && tag === "ASIDE")) return "aside";
      if (role === "banner" || (!role && tag === "HEADER" && implicitRole(node) === "banner")) return "header";
      if (role === "contentinfo" || (!role && tag === "FOOTER" && implicitRole(node) === "contentinfo")) return "footer";
    }
    return null;
  }

  // Up to three containers around the element that a role locator can be chained from, nearest first.
  function scopesOf(el) {
    const scopes = [];
    for (let node = el.parentElement; node && scopes.length < 3; node = node.parentElement) {
      const role = roleOf(node);
      if (!role || !SCOPE_ROLES.has(role)) continue;
      const name = containerName(node);
      // An unnamed container is useful only for the landmarks a page normally has once.
      if (!name && !["banner", "main", "contentinfo", "navigation", "search"].includes(role)) continue;
      scopes.push({ role, name });
    }
    return scopes;
  }

  const HEADING = "h1, h2, h3, h4, h5, h6, [role='heading']";
  const CONTAINERS = "section, article, aside, nav, main, header, footer, dialog, fieldset, form, search, " +
    "[role='dialog'], [role='region'], [role='group'], [role='form'], [role='search']";
  // Containers that own their headings: a heading inside one of these describes only that part.
  const SECTIONS = "section, article, aside, nav, dialog, fieldset, form, search, " +
    "[role='dialog'], [role='region'], [role='group'], [role='form'], [role='search']";

  // True when the heading describes the part of the page that holds `el`: it is not inside
  // another section (for example a neighbouring card) that does not contain `el`.
  function headingCovers(heading, el) {
    const section = heading.parentElement ? heading.parentElement.closest(SECTIONS) : null;
    return !section || section.contains(el);
  }

  // The text that names the table row around the element, so that a control repeated in every row
  // (an "Add" button per product) can be told apart: the row's header cell, or else its first cell
  // with visible text, leaving out the cell that holds the element. Null outside a row, and for a
  // control in a header row (a row of column headers), whose own header already names it.
  const ROW_CELLS = "th, td, [role='cell'], [role='gridcell'], [role='rowheader'], [role='columnheader']";
  const HEADER_CELLS = "th, [role='rowheader'], [role='columnheader']";

  // A header cell that names a column, not a row: a <th> without scope="row", or a columnheader.
  function isColumnHeader(cell) {
    if (cell.matches("[role='columnheader']")) return true;
    return tagOf(cell) === "TH" && !cell.matches("[role='rowheader']") &&
      (cell.getAttribute("scope") || "").toLowerCase() !== "row";
  }

  function rowTextOf(el) {
    const row = el.parentElement ? el.parentElement.closest("tr, [role='row']") : null;
    if (!row) return null;
    const cells = Array.from(row.children).filter((cell) => cell.matches(ROW_CELLS));
    if (!cells.length || cells.every(isColumnHeader)) return null;
    const texts = cells.filter((cell) => !cell.contains(el) && cell.getClientRects().length > 0)
      .map((cell) => [cell, normalise(cell.innerText)])
      .filter(([, text]) => text);
    if (!texts.length) return null;
    const header = texts.find(([cell]) => cell.matches(HEADER_CELLS));
    return (header || texts[0])[1].slice(0, 120);
  }

  // Text next to the element that helps a person tell it apart: the name of its table row, a
  // fieldset's legend, the nearest heading before it in its container, the container's name, or the
  // visible text just before it.
  function nearbyText(el, role, name) {
    // Context for an icon button beside a search field. Keep its actual
    // accessible name for role matching; never use the field's live value.
    const previousField = el.previousElementSibling;
    if (role === "button" && /^[\ue000-\uf8ff]*$/.test(name) && previousField &&
        tagOf(previousField) === "INPUT" && ["search", "text"].includes(previousField.type) &&
        hiddenReason(previousField) === null) {
      const [label] = accessibleName(previousField, "textbox");
      if (label && (previousField.type === "search" || /\bsearch\b/i.test(label))) return label.slice(0, 120);
    }
    const rowText = rowTextOf(el);
    if (rowText) return rowText;
    const fieldset = el.closest("fieldset");
    if (fieldset) {
      const legend = fieldset.querySelector(":scope > legend");
      if (legend && normalise(legend.textContent)) return normalise(legend.textContent).slice(0, 120);
    }
    let container = el.parentElement ? el.parentElement.closest(CONTAINERS) : null;
    for (let level = 0; level < 3; level += 1) {
      const scope = container || document.body;
      const headings = Array.from(scope.querySelectorAll(HEADING)).filter(
        (heading) => !heading.contains(el) && headingCovers(heading, el) &&
          (heading.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING));
      if (headings.length) {
        const text = normalise(headings[headings.length - 1].textContent);
        if (text) return text.slice(0, 120);
      }
      if (container) {
        const name = containerName(container);
        if (name) return name.slice(0, 120);
      }
      if (!container) break;
      container = container.parentElement ? container.parentElement.closest(CONTAINERS) : null;
    }
    // The text just before the element, inside its parent. Comments and elements that are not
    // shown are skipped, so hidden text never becomes the element's nearby text.
    let previous = el.previousSibling;
    while (previous) {
      const shown = previous.nodeType === Node.TEXT_NODE ||
        (previous.nodeType === Node.ELEMENT_NODE && previous.getClientRects().length > 0);
      const text = shown ? normalise(previous.textContent) : "";
      if (text) return text.slice(-120);
      previous = previous.previousSibling;
    }
    return null;
  }

  // True for a link that sits inside a line of text (WCAG's "inline" exception for target size).
  function isInlineInText(el) {
    if (tagOf(el) !== "A" || !styleOf(el).display.startsWith("inline")) return false;
    let block = el.parentElement;
    while (block && styleOf(block).display.startsWith("inline")) block = block.parentElement;
    if (!block) return false;
    const walker = document.createTreeWalker(block, NodeFilter.SHOW_TEXT);
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      if (!normalise(node.data)) continue;
      if (node.parentElement && node.parentElement.closest("a, button, input, select, textarea")) continue;
      return true;
    }
    return false;
  }

  // ---------------------------------------------------------------------------------------------
  // Attributes kept in the record
  // ---------------------------------------------------------------------------------------------

  // Every attribute except style, event handlers and srcdoc. A field's value is left out (it may be
  // something the user typed); only the value of buttons, checkboxes and radio buttons is kept. An
  // inline click handler is recorded as the record's has_click_handler flag, never as its code.
  function attributesOf(el) {
    const kept = {};
    const tag = tagOf(el);
    const type = (el.getAttribute("type") || "").toLowerCase();
    const valueIsSafe = tag !== "INPUT" || ["button", "submit", "reset", "checkbox", "radio", "image"].includes(type);
    let count = 0;
    for (const attribute of el.attributes) {
      const name = attribute.name.toLowerCase();
      if (name === "style" || name === "srcdoc" || name.startsWith("on")) continue;
      if (name === "value" && !valueIsSafe) continue;
      if (count >= 30) break;
      const label = publicHook(el, name, attribute.value);
      if (!safeText(name) || safeText(attribute.value, {label}) !== attribute.value) continue;
      kept[name] = attribute.value.slice(0, 200);
      count += 1;
    }
    return kept;
  }

  // ---------------------------------------------------------------------------------------------
  // The records
  // ---------------------------------------------------------------------------------------------

  const round = (value) => Math.round(value * 10) / 10;

  function boxOf(el) {
    if (!el.getClientRects().length) return null;
    const rect = el.getBoundingClientRect();
    if (rect.width === 0 || rect.height === 0) return null;
    return {
      x: round(rect.left + window.scrollX),
      y: round(rect.top + window.scrollY),
      width: round(rect.width),
      height: round(rect.height),
    };
  }

  function recordOf(el) {
    const tag = tagOf(el);
    const role = roleOf(el);
    const [name, nameSource] = accessibleName(el, role);
    const reason = hiddenReason(el);
    const natively = nativelyDisabled(el);
    const byAria = disabledByAria(el);
    const inferred = scriptedAnchor(el);
    // These anchors have no native disabled state. Respect explicit unavailability
    // and avoid presenting a pointer-blocked action as ready to click.
    const blocked = inferred && (el.closest('[inert], [aria-disabled="true" i], fieldset[disabled]') ||
      el.matches('.disabled, [disabled], [data-disabled=""], [data-disabled="true" i], [data-disabled="1"]') ||
      styleOf(el).pointerEvents === "none");
    const enabled = !natively && !byAria && !blocked;
    const isField = ["INPUT", "SELECT", "TEXTAREA"].includes(tag) &&
      !(tag === "INPUT" && ["button", "submit", "reset", "image"].includes((el.type || "").toLowerCase()));
    const form = el.form || el.closest("form");
    return {
      tag: el.localName,
      role,
      name,
      name_source: nameSource,
      // A field's text would be its value, which may be private, so fields have no text.
      text: isField ? null : normalise(el.innerText !== undefined ? el.innerText : el.textContent, visibleAction(el)).slice(0, 200),
      attributes: attributesOf(el),
      label_text: el.labels && el.labels.length ? textOfLabels(el) : null,
      nearby_text: nearbyText(el, role, name),
      // The row's text again on its own: the worker scopes a repeated role locator by it.
      row_text: rowTextOf(el),
      visible: reason === null,
      hidden_reason: reason,
      aria_hidden: hasAriaHiddenAncestorOrSelf(el),
      a11y_hidden: isHiddenForAria(el),
      enabled,
      natively_disabled: natively,
      disabled_by_aria: byAria && !natively,
      editable: isEditable(el, enabled),
      bbox: boxOf(el),
      css_path: cssPath(el),
      xpath: xPath(el),
      id_selector: safeText(el.id) ? "#" + CSS.escape(el.id) : null,
      id_generated: el.id ? looksGenerated(el.id) : false,
      test_id: safeText(el.getAttribute("data-testid")),
      form_selector: form && idIsUsable(form.id) ? "#" + CSS.escape(form.id) : null,
      region: regionOf(el),
      scopes: scopesOf(el),
      href: (tag === "A" || tag === "AREA") && el.hasAttribute("href") ? safeText(el.href) : null,
      inline_in_text: isInlineInText(el),
      // The onclick attribute is one reason an element is captured; only the flag is kept.
      has_click_handler: el.hasAttribute("onclick"),
      scripted_anchor: inferred,
    };
  }

  // ---------------------------------------------------------------------------------------------
  // Text samples for the injection guard
  // ---------------------------------------------------------------------------------------------

  const SKIP_TEXT = "script, style, noscript, template";
  const BLOCK_DISPLAYS = new Set(["block", "flex", "grid", "list-item", "table", "table-cell", "table-row", "flow-root"]);

  // Whether text in this element is hidden, remembered per element because a page has many text nodes.
  const hiddenCache = new Map();
  function isTextHidden(el) {
    if (!hiddenCache.has(el)) hiddenCache.set(el, hiddenReason(el) !== null);
    return hiddenCache.get(el);
  }

  // The nearest ancestor that starts its own block of text.
  function blockOf(el) {
    for (let node = el; node && node !== document.documentElement; node = node.parentElement) {
      const display = styleOf(node).display;
      if (BLOCK_DISPLAYS.has(display) || display === "none" || node.hasAttribute("hidden")) return node;
    }
    return document.body;
  }

  function collectTextSamples(elements, ownerIndex) {
    const samples = [];
    // Apply the same narrow label policy when collecting local guard evidence.
    const actions = elements.map(visibleAction);
    const ownerOf = (node) => {
      for (let current = node; current; current = current.parentElement) {
        if (ownerIndex.has(current)) return ownerIndex.get(current);
      }
      return -1;
    };

    // One sample per block of text, owning element and hidden state. `groups` maps a block element
    // to a small map keyed by "owner|hidden"; `ordered` keeps the samples in page order.
    const groups = new Map();
    const ordered = [];
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      const parent = node.parentElement;
      if (!parent || parent.closest(SKIP_TEXT) || !node.data.trim()) continue;
      const block = blockOf(parent);
      const hidden = isTextHidden(parent);
      const owner = ownerOf(parent);
      if (!normalise(node.data, !hidden && actions[owner])) continue;
      if (!groups.has(block)) groups.set(block, new Map());
      const inBlock = groups.get(block);
      const key = owner + "|" + hidden;
      if (!inBlock.has(key)) {
        const group = { text: "", source: hidden ? "hidden_text" : "visible_text", hidden, owner, css_path: cssPath(block) };
        inBlock.set(key, group);
        ordered.push(group);
      }
      const group = inBlock.get(key);
      if (group.text.length < MAX_SAMPLE_TEXT) group.text += " " + node.data;
    }
    for (const group of ordered) {
      if (samples.length >= MAX_SAMPLES) break;
      group.text = normalise(group.text, !group.hidden && actions[group.owner]).slice(0, MAX_SAMPLE_TEXT);
      samples.push(group);
    }

    // Attributes that hold text a model might read.
    const named = ["aria-label", "aria-description", "title", "alt", "placeholder"];
    for (const el of document.body.querySelectorAll("*")) {
      if (samples.length >= MAX_SAMPLES) break;
      if (el.closest(SKIP_TEXT)) continue;
      for (const attribute of el.attributes) {
        const name = attribute.name.toLowerCase();
        if ((!named.includes(name) && !name.startsWith("data-")) || !safeText(name)) continue;
        const text = normalise(attribute.value, publicHook(el, name, attribute.value));
        if (!text) continue;
        samples.push({
          text: text.slice(0, MAX_SAMPLE_TEXT),
          source: "attribute:" + name,
          hidden: isTextHidden(el),
          owner: ownerOf(el),
          css_path: cssPath(el),
        });
      }
    }
    return samples;
  }

  // ---------------------------------------------------------------------------------------------
  // Main
  // ---------------------------------------------------------------------------------------------

  let root = document.body || document.documentElement;
  if (options.rootSelector) {
    try {
      const matches = document.querySelectorAll(options.rootSelector);
      if (matches.length > 1) {
        return { data: { ...privacy, error: `the scope selector '${options.rootSelector}' matches more than one element; choose one container, or leave it empty for the whole page` }, elements: [] };
      }
      root = matches[0];
    } catch (error) {
      return { data: { ...privacy, error: `the scope selector '${options.rootSelector}' is not a valid CSS selector` }, elements: [] };
    }
    if (!root) {
      return { data: { ...privacy, error: `the scope selector '${options.rootSelector}' matches nothing on the page` }, elements: [] };
    }
  }

  function interactiveElements(container) {
    const controls = [];
    if (!container) return controls;
    if (container.matches(CANDIDATES) && isInteractive(container)) controls.push(container);
    for (const el of container.querySelectorAll(CANDIDATES)) {
      if (isInteractive(el)) controls.push(el);
    }
    return controls;
  }
  const found = interactiveElements(root);
  const initialControls = new WeakSet(found);
  const skipped = Math.max(0, found.length - MAX_ELEMENTS);
  const elements = found.slice(0, MAX_ELEMENTS);
  const records = elements.map(recordOf);
  const ownerIndex = new Map(elements.map((el, index) => [el, index]));

  const idCounts = {};
  for (const el of document.querySelectorAll("[id]")) {
    if (safeText(el.id)) idCounts[el.id] = (idCounts[el.id] || 0) + 1;
  }
  const duplicateIds = {};
  for (const [id, count] of Object.entries(idCounts)) {
    if (count > 1) duplicateIds[id] = count;
  }

  const page = document.documentElement;
  return {
    data: {
      error: null,
      records,
      skipped,
      text_samples: collectTextSamples(elements, ownerIndex),
      duplicate_ids: duplicateIds,
      ...privacy,
      viewport_width: window.innerWidth,
      viewport_height: window.innerHeight,
      page_width: Math.max(page.scrollWidth, page.clientWidth),
      page_height: Math.max(page.scrollHeight, page.clientHeight),
    },
    elements,
    limit: MAX_ELEMENTS,
    initialControls,
    liveRoot: () => {
      if (!options.rootSelector) return document.body;
      const matches = document.querySelectorAll(options.rootSelector);
      return matches.length === 1 ? matches[0] : null;
    },
    liveMatch(el, types) {
      return el.matches(CANDIDATES) && isInteractive(el) &&
        (!types.size || types.has(el.localName) || types.has(roleOf(el)));
    },
  };
}
