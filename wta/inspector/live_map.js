// Attach markers to the captured nodes. All updates stay in this document and all input
// goes to the inspected page except for the two map buttons. There is no binding to Python.
(capture, options) => {
  const originals = new Map(options.marks.map(([index, id]) => [capture.elements[index], id]));
  const newIds = new WeakMap();
  const frames = new Map();
  const types = new Set(options.types.map(type => type.trim().toLowerCase()));
  let nextId = 1;
  let nextUntracked = 1;

  const host = document.createElement("div");
  host.setAttribute("data-wta-live-map", "");
  const set = (name, value) => host.style.setProperty(name, value, "important");
  set("all", "initial");
  set("position", "fixed");
  set("inset", "0");
  set("pointer-events", "none");
  set("z-index", "2147483647");
  const shadow = host.attachShadow({mode: "open"});
  // A constructable stylesheet keeps the inspector legible even on pages with a restrictive CSP.
  const sheet = new CSSStyleSheet();
  sheet.replaceSync(`
    .frame {position:absolute;box-sizing:border-box;outline:2px solid #a71d62;border-radius:3px;
      pointer-events:none;color:white;--ink:#902050}
    .new {outline:2px dashed #076e68;--ink:#075f5c}
    .label {position:absolute;background:var(--ink);border-radius:3px;
      padding:1px 4px;font:600 12px/16px ui-monospace,monospace;white-space:nowrap}
    aside {position:absolute;bottom:8px;right:8px;width:max-content;max-width:calc(100% - 16px);box-sizing:border-box;
      padding:6px 8px;background:#172e33;color:white;border-radius:6px;
      font:13px/1.4 system-ui,sans-serif;display:flex;gap:8px;align-items:center}
    button {font:inherit;pointer-events:auto;cursor:pointer;background:white;color:#172e33;
      border:1px solid #bbc9c8;border-radius:4px;padding:4px 8px}
    button:focus-visible {outline:3px solid #ffc849}
  `);
  shadow.adoptedStyleSheets = [sheet];
  const panel = document.createElement("aside");
  panel.setAttribute("aria-label", "Live element map");
  const status = document.createElement("span");
  status.setAttribute("data-map-status", "");
  const done = document.createElement("button");
  done.type = "button";
  done.textContent = "Finish map";
  const move = document.createElement("button");
  move.type = "button";
  move.textContent = "Move panel";
  panel.append(status, done, move);
  shadow.append(panel);
  document.documentElement.append(host);

  function visibleBox(el, rect, viewport) {
    if (!el.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})) return null;
    // IntersectionObserver clips against scroll containers and the layout viewport.
    // Pinching in leaves a smaller, potentially panned visual viewport inside it.
    const left = Math.max(rect.left, viewport.left), top = Math.max(rect.top, viewport.top);
    const width = Math.min(rect.right, viewport.right) - left;
    const height = Math.min(rect.bottom, viewport.bottom) - top;
    if (width <= 0 || height <= 0) return null;
    // A box can remain on screen underneath a menu or sheet. Sample the center and
    // corners against the browser's hit test, stopping as soon as the control is exposed.
    for (const [x, y] of [[0.5,0.5], [0.1,0.1], [0.9,0.1], [0.1,0.9], [0.9,0.9]]) {
      const px = left + x * width, py = top + y * height;
      let hit = document.elementFromPoint(px, py);
      // Test the inspected page even when our own Finish button currently covers this point.
      if (hit === host) hit = document.elementsFromPoint(px, py).find(node => node !== host);
      if (hit && (el.contains(hit) || hit.contains(el) || hit.closest("label")?.control === el)) {
        return {left, top, width, height};
      }
    }
    return null;
  }

  function draw(el, box, origin, scaleX, scaleY) {
    let frame = frames.get(el);
    if (!frame) {
      const saved = originals.get(el);
      if (!saved && !newIds.has(el)) {
        newIds.set(el, capture.initialControls.has(el) ? "Untracked " + nextUntracked++ : "New " + nextId++);
      }
      const label = saved || newIds.get(el);
      frame = document.createElement("div");
      frame.className = saved ? "frame" : "frame new";
      frame.setAttribute("aria-hidden", "true");
      frame.dataset.marker = label;
      const tag = document.createElement("span");
      tag.className = "label";
      tag.textContent = label;
      frame.append(tag);
      shadow.insertBefore(frame, panel);
      frames.set(el, frame);
    }
    const x = (box.left - origin.left) / scaleX, y = (box.top - origin.top) / scaleY;
    const w = box.width / scaleX, h = box.height / scaleY;
    frame.style.cssText = `left:${x}px;top:${y}px;width:${w}px;height:${h}px`;
    return {x, y, w, h, tag: frame.firstChild};
  }

  function overlap(a, b) {
    return Math.max(0, Math.min(a.x + a.w, b.x + b.w) - Math.max(a.x, b.x)) *
      Math.max(0, Math.min(a.y + a.h, b.y + b.h) - Math.max(a.y, b.y));
  }

  const docks = [[1,1], [0,1], [0,0], [1,0], [0,0.5], [1,0.5]];
  let corner = 0, manualCorner = false, dockCount = docks.length;
  move.addEventListener("click", () => {
    corner = (corner + 1) % dockCount;
    manualCorner = true;
    refresh();
  });
  function placePanel(boxes, bounds, scaleX, scaleY) {
    panel.style.maxWidth = Math.max(0, bounds.w - 16) + "px";
    const size = panel.getBoundingClientRect();
    const w = size.width / scaleX, h = size.height / scaleY;
    const freeX = Math.max(0, bounds.w - w - 16), freeY = Math.max(0, bounds.h - h - 16);
    const rects = [];
    for (const [dx, dy] of docks) {
      const x = bounds.x + 8 + freeX * dx, y = bounds.y + 8 + freeY * dy;
      if (!rects.some(r => Math.abs(r.x - x) < 1 && Math.abs(r.y - y) < 1)) rects.push({x, y, w, h});
    }
    dockCount = rects.length;
    corner = corner % dockCount;
    if (!manualCorner) {
      const costs = rects.map(rect => boxes.reduce((sum, box) => sum + overlap(rect, box), 0));
      if (costs[corner] > Math.min(...costs)) corner = costs.indexOf(Math.min(...costs));
    }
    const rect = rects[corner];
    panel.style.left = rect.x + "px";
    panel.style.top = rect.y + "px";
    panel.style.right = "auto";
    panel.style.bottom = "auto";
    return rect;
  }

  function placeLabels(boxes, bounds, panelBox, scaleX, scaleY) {
    // Use nearby controls and labels when choosing a readable side of the numbered frame.
    const targetCells = new Map(), labelCells = new Map();
    function cellKeys(rect) {
      const keys = [];
      for (let x = Math.floor(rect.x / 64); x <= Math.floor((rect.x + rect.w) / 64); x++) {
        for (let y = Math.floor(rect.y / 32); y <= Math.floor((rect.y + rect.h) / 32); y++) keys.push(x + "," + y);
      }
      return keys;
    }
    function remember(index, rect) {
      for (const key of cellKeys(rect)) {
        if (!index.has(key)) index.set(key, []);
        index.get(key).push(rect);
      }
    }
    function coveredArea(index, keys, rect) {
      let area = 0;
      for (const prior of new Set(keys.flatMap(key => index.get(key) || []))) area += overlap(rect, prior);
      return area;
    }
    for (const box of boxes) remember(targetCells, box);
    // Read all dimensions before changing label positions.
    const sizes = boxes.map(({tag}) => {
      const rect = tag.getBoundingClientRect();
      return [Math.ceil(rect.width / scaleX), Math.ceil(rect.height / scaleY)];
    });
    boxes.forEach((box, i) => {
      const [w, h] = sizes[i];
      const xs = [box.x, box.x + box.w - w, box.x - w, box.x + box.w];
      const ys = [box.y - h, box.y + box.h, box.y, box.y + box.h - h, box.y + box.h + h, box.y - 2*h];
      let best, bestCost = Infinity;
      for (const y of ys) {
        for (const x of xs) {
          const rect = {x: Math.max(bounds.x, Math.min(x, bounds.x + bounds.w - w)),
                        y: Math.max(bounds.y, Math.min(y, bounds.y + bounds.h - h)), w, h};
          const keys = cellKeys(rect);
          const cost = overlap(rect, panelBox) + coveredArea(labelCells, keys, rect) +
            coveredArea(targetCells, keys, rect) / (w * h + 1);
          if (cost < bestCost) { best = rect; bestCost = cost; }
          if (cost === 0) break;
        }
        if (bestCost === 0) break;
      }
      remember(labelCells, best);
      box.tag.style.cssText = `left:${best.x - box.x}px;top:${best.y - box.y}px`;
    });
  }

  // Keep saved nodes first. Discover other controls in bounded batches so a large, mostly
  // noninteractive subtree cannot force a full-document traversal on every geometry refresh.
  let root, walker, cursor, extras = [], discovered = [], limited = false, dirty = true;
  let modalChanged = false;
  const observer = new MutationObserver(changes => {
    dirty = true;
    if (changes.some(change => change.attributeName === "open" && change.target === host.parentElement)) {
      modalChanged = true;
    }
  });
  observer.observe(document.documentElement, {subtree:true, childList:true, attributes:true});
  function discover(currentRoot, room) {
    if (root !== currentRoot || (!walker && dirty)) {
      root = currentRoot;
      walker = root && document.createTreeWalker(root, NodeFilter.SHOW_ELEMENT);
      cursor = root;
      discovered = [];
      dirty = false;
    }
    if (!walker) return;
    for (let visited = 0; cursor && visited < 1024; visited++) {
      if (!originals.has(cursor) && capture.liveMatch(cursor, types)) discovered.push(cursor);
      if (discovered.length > room) break;
      cursor = walker.nextNode();
    }
    if (!cursor || discovered.length > room) {
      limited = discovered.length > room;
      extras = discovered.slice(0, room);
      walker = null;
    }
  }

  let present = 0;
  function paint(entries) {
    geometry.disconnect();  // Keep one complete observation batch per sample.
    if (!host.isConnected) return;
    const view = window.visualViewport;
    const viewport = {left:view.offsetLeft, top:view.offsetTop,
                      right:view.offsetLeft + view.width, bottom:view.offsetTop + view.height};
    const boxes = new Map();
    for (const entry of entries) {
      const box = visibleBox(entry.target, entry.intersectionRect, viewport);
      if (box) boxes.set(entry.target, box);
    }
    for (const [el, frame] of frames) {
      if (!boxes.has(el)) {
        frame.remove();
        frames.delete(el);
      }
    }
    const origin = host.getBoundingClientRect();
    const scaleX = origin.width / host.offsetWidth;
    const scaleY = origin.height / host.offsetHeight;
    const placed = Array.from(boxes, ([el, box]) => draw(el, box, origin, scaleX, scaleY));
    const cap = limited ? ` · ${capture.limit}-control limit` : "";
    const resourceNote = options.resourcesBlocked ? " · Some site resources blocked" : "";
    const message = `Live map · ${boxes.size} visible · ${originals.size - present} missing from scope${cap}${resourceNote}`;
    if (status.textContent !== message) status.textContent = message;
    const bounds = {x:(viewport.left - origin.left) / scaleX, y:(viewport.top - origin.top) / scaleY,
                    w:view.width / scaleX, h:view.height / scaleY};
    const panelBox = placePanel(placed, bounds, scaleX, scaleY);
    placeLabels(placed, bounds, panelBox, scaleX, scaleY);
  }
  // Chromium computes the painted intersection with all clipping/scrolling ancestors, including
  // the correct containing block of fixed-position descendants. Request a fresh batch each sample
  // because native observers otherwise skip movements that preserve the intersection ratio.
  const geometry = new IntersectionObserver(paint);
  function refresh() {
    // A modal makes all elements outside its subtree inert. Put Finish inside the active
    // dialog and use a manual popover to keep the markers in viewport coordinates above it.
    const modal = document.activeElement?.closest("dialog:modal") || document.querySelector("dialog:modal");
    const container = modal || document.documentElement;
    if (host.parentElement !== container) {
      container.append(host);
      if (modal) {
        host.popover = "manual";
        for (const name of ["margin", "padding", "border"]) set(name, "0");
        for (const name of ["width", "height"]) set(name, "100%");
        set("background", "transparent");
      } else {
        host.removeAttribute("popover");
      }
    }
    if (modal && (modalChanged || !host.matches(":popover-open"))) {
      if (host.matches(":popover-open")) host.hidePopover();
      host.showPopover();
    }
    modalChanged = false;
    const currentRoot = capture.liveRoot();
    const inScope = el => currentRoot?.contains(el) && capture.liveMatch(el, types);
    const current = Array.from(originals.keys()).filter(inScope);
    present = current.length;
    const room = capture.limit - present;
    discover(currentRoot, room);
    current.push(...extras.filter(inScope).slice(0, room));
    geometry.disconnect();
    geometry.takeRecords();
    let observing = false;
    for (const el of current) {
      if (!modal || modal.contains(el)) {
        geometry.observe(el);
        observing = true;
      }
    }
    if (!observing) paint([]);
  }

  let resolve;
  const finished = new Promise(complete => { resolve = complete; });
  const close = reason => {
    clearInterval(refreshTimer);
    observer.disconnect();
    geometry.disconnect();
    clearTimeout(deadline);
    window.removeEventListener("pagehide", leaving);
    host.remove();
    resolve(reason);
  };
  const leaving = () => close("navigation");
  // Periodic sampling also catches CSS-only motion, scroll containers and property changes that
  // produce no MutationObserver or ResizeObserver event. Read all boxes before writing markers.
  const refreshTimer = setInterval(refresh, 100);
  const deadline = setTimeout(() => close("timeout"), options.timeoutMs);
  window.addEventListener("pagehide", leaving, {once:true});
  done.addEventListener("click", () => close("finished"), {once:true});
  refresh();
  return {finished};
}
