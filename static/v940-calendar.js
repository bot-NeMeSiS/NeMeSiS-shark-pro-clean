/* Calendar progressive enhancement: navigation context, never a second sports feed. */
(() => {
  "use strict";
  const root = document.querySelector("[data-v940-calendar-experience]");
  if (!root || root.dataset.v940Enhanced === "true") return;
  root.dataset.v940Enhanced = "true";

  const search = root.querySelector("[data-v940-calendar-search]");
  const form = root.querySelector("[data-v940-discovery-form]");
  const pending = root.querySelector("[data-v940-pending-filters]");
  if (form && pending) {
    // A detached, reset clone reads server defaults, not browser-restored edits.
    const original = form.cloneNode(true);
    original.reset();
    const applied = new URLSearchParams(new FormData(original)).toString();
    const updatePending = () => {
      pending.hidden = new URLSearchParams(new FormData(form)).toString() === applied;
    };
    form.addEventListener("input", updatePending);
    form.addEventListener("change", updatePending);
    form.addEventListener("reset", () => window.requestAnimationFrame(updatePending));
    window.addEventListener("pageshow", updatePending);
    updatePending();
  }

  // The selected collection is stable. Scroll position is a separate hint.
  const currentPosition = root.querySelector("[data-v940-current-position]");
  const positionRow = root.querySelector("[data-v940-position]");
  const sections = Array.from(root.querySelectorAll("[data-v940-calendar-section]"));
  const leagues = Array.from(root.querySelectorAll('details[data-v940-calendar-section="league"]'));
  function updateLeagueLiveCount(league) {
    const label = league.querySelector("[data-league-live-count]");
    if (!label) return;
    const count = league.querySelectorAll('[data-v934-match-card][data-canonical-live="true"]:not(.is-stale)').length;
    label.hidden = count === 0;
    label.dataset.leagueLiveCount = String(count);
    label.textContent = (label.dataset.liveLabel || "{count}").replace("{count}", String(count));
  }
  if ("MutationObserver" in window) {
    const observer = new MutationObserver((records) => {
      const changed = new Set(records.map((entry) => entry.target.closest('details[data-v940-calendar-section="league"]')).filter(Boolean));
      changed.forEach(updateLeagueLiveCount);
    });
    leagues.forEach((league) => {
      updateLeagueLiveCount(league);
      observer.observe(league, {subtree: true, attributes: true, attributeFilter: ["data-canonical-live"]});
    });
  }
  function openAnchor(hash) {
    let id;
    try { id = decodeURIComponent(hash.replace(/^#/, "")); } catch (_) { return; }
    const league = leagues.find((node) => node.id === id);
    if (league) league.open = true;
  }
  openAnchor(window.location.hash);
  window.addEventListener("hashchange", () => openAnchor(window.location.hash));
  const currentUrl = `${window.location.pathname}${window.location.search}`;
  const storageKey = `nemesis:v940:calendar:${document.documentElement.lang}:${currentUrl}`;
  const maxRestoreAgeMs = 2 * 60 * 60 * 1000;
  let sectionId = "";
  let userInteracted = false;

  const storage = {
    get() {
      try { return window.sessionStorage.getItem(storageKey); }
      catch (_error) { return null; }
    },
    set(value) {
      try { window.sessionStorage.setItem(storageKey, value); }
      catch (_error) { /* Native GET navigation works without storage. */ }
    },
  };

  // Public section anchors contain the current sort index. For a match return,
  // bind to the Madrid day, competition and match rendered for these filters.
  function groupKey(node) {
    if (!node) return "";
    const day = node.dataset.v940Day;
    const id = (node.dataset.v940Competition || "").trim();
    if (!/^\d{4}-\d{2}-\d{2}$/.test(day) || !id || id.length > 140) return "";
    return day + "|" + id;
  }
  function cardsFor(group, match) {
    return Array.from(group.querySelectorAll("[data-v934-match-card]"))
      .filter(card => card.dataset.v934MatchId === match);
  }
  let matchReturn;
  window.addEventListener("pageshow", () => { matchReturn = undefined; });
  function savePosition() {
    const y = Number(window.scrollY || 0);
    storage.set(JSON.stringify({
      contract: matchReturn === undefined ? "calendar-position-v2" : "calendar-position-v3", url: currentUrl,
      scrollY: Number.isFinite(y) ? Math.max(0, Math.round(y)) : 0,
      sectionId, savedAt: Date.now(), matchReturn,
      openLeagues: leagues.filter((node) => node.open).slice(0, 500)
        .map((node) => matchReturn === undefined ? node.id : groupKey(node)).filter(Boolean),
    }));
  }

  function navigationType() {
    if (!window.performance || !window.performance.getEntriesByType) return "";
    const entries = window.performance.getEntriesByType("navigation");
    return entries.length ? entries[0].type : "";
  }

  function showPosition(section) {
    if (!currentPosition) return;
    const value = (section?.getAttribute("data-v940-context-label") || "").trim();
    const label = /^(none|null|undefined)$/i.test(value) ? "" : value;
    currentPosition.textContent = label;
    sectionId = label ? section.id : "";
    if (positionRow) positionRow.hidden = !label || window.scrollY < 160;
  }

  function restorePosition() {
    // Do not override a fresh visit, reload, explicit anchor, or the user's input.
    if (navigationType() !== "back_forward" || window.location.hash) return;
    const raw = storage.get();
    if (!raw) return;
    try {
      const state = JSON.parse(raw);
      if (!state || state.url !== currentUrl ||
          !["calendar-position-v2", "calendar-position-v3"].includes(state.contract)) return;
      const age = Date.now() - state.savedAt;
      if (typeof state.savedAt !== "number" || !Number.isFinite(state.savedAt)
          || age < 0 || age > maxRestoreAgeMs
          || typeof state.scrollY !== "number" || !Number.isFinite(state.scrollY)
          || state.scrollY < 0) return;
      window.requestAnimationFrame(() => window.requestAnimationFrame(() => {
        if (userInteracted || window.location.hash) return;
        if (state.contract === "calendar-position-v3") {
          const point = state.matchReturn;
          if (!point || !point.group || !point.match || !Array.isArray(state.openLeagues)) return;
          const matches = leagues.filter(node => groupKey(node) === point.group);
          if (matches.length !== 1) return;
          const cards = cardsFor(matches[0], point.match);
          if (cards.length !== 1) return;
          const link = cards[0].querySelector('a[href^="/match/"]');
          if (!link) return;
          const opened = new Set(state.openLeagues.slice(0, 500));
          const counts = new Map();
          for (const node of leagues) {
            const key = groupKey(node);
            counts.set(key, (counts.get(key) || 0) + 1);
          }
          for (const node of leagues) {
            const key = groupKey(node);
            if (key && counts.get(key) === 1) node.open = node === matches[0] || opened.has(key);
          }
          if (point.keyboard === true) link.focus({preventScroll:true});
          link.scrollIntoView({block:"center", behavior:"instant"});
          showPosition(matches[0]);
          return;
        }
        if (Array.isArray(state.openLeagues)) {
          const opened = new Set(state.openLeagues.slice(0, 500).filter((id) => typeof id === "string" && id.length <= 160));
          leagues.forEach((node) => { node.open = opened.has(node.id); });
        }
        // Labels always come from this response, not a cached sports observation.
        const section = sections.find((element) => element.id === state.sectionId);
        const maximum = Math.max(0, document.documentElement.scrollHeight - window.innerHeight);
        window.scrollTo({top: Math.min(state.scrollY, maximum), left: 0, behavior: "instant"});
        showPosition(section);
      }));
    } catch (_error) { /* Malformed local state does not alter server content. */ }
  }

  const visibleSections = new Set();
  let contextFrame = null;
  // Updating the position row changes the height of the calendar. Do not
  // move a match link between pointerdown, focus and the native click.
  let pressedLink = null;
  root.addEventListener("pointerdown", (event) => {
    if (event.isPrimary && event.target instanceof Element &&
        event.target.closest("[data-v934-match-card] a")) pressedLink = {pointerId: event.pointerId};
  }, true);
  function releaseLink(event) {
    if (pressedLink === null || (event.type !== "blur" && pressedLink.pointerId !== event.pointerId)) return;
    const press = pressedLink;
    window.requestAnimationFrame(() => {
      if (pressedLink !== press) return;
      pressedLink = null;
      paintPosition();
    });
  }
  window.addEventListener("pointerup", releaseLink, true);
  window.addEventListener("pointercancel", releaseLink, true);
  window.addEventListener("blur", releaseLink);
  function paintPosition() {
    contextFrame = null;
    if (pressedLink !== null) return;
    // A fully visible folded summary must not outrank the open league at the top.
    let target = null;
    let distance = Infinity;
    for (const section of visibleSections) {
      const rect = section.getBoundingClientRect();
      if (rect.bottom <= 110 || rect.top >= window.innerHeight) continue;
      // Prefer actual content in the reading band below the fixed bar.
      // An earlier group can have only its bottom border left in view.
      const gap = Math.max(0, rect.top - 110) + Math.max(0, 170 - rect.bottom);
      const priority = section.matches("details[open]") && section.contains(document.activeElement)
        ? -1 : gap + (section.matches("details") ? 0 : window.innerHeight);
      if (priority < distance || (priority === distance && section.id === sectionId)) { target = section; distance = priority; }
    }
    showPosition(target);
  }
  function updateCurrentContext(entries) {
    if (!currentPosition) return;
    entries.forEach((entry) => {
      if (entry.isIntersecting) visibleSections.add(entry.target);
      else visibleSections.delete(entry.target);
    });
    paintPosition();
  }
  if ("IntersectionObserver" in window && sections.length) {
    const observer = new IntersectionObserver(updateCurrentContext, {
      root: null, rootMargin: "-92px 0px 0px 0px", threshold: 0,
    });
    sections.forEach((section) => observer.observe(section));
    root.addEventListener("focusin", paintPosition);
    root.addEventListener("toggle", paintPosition, true);
  }
  window.addEventListener("scroll", () => {
    if (pressedLink === null && positionRow && window.scrollY < 160) positionRow.hidden = true;
    if (visibleSections.size && contextFrame === null) contextFrame = window.requestAnimationFrame(paintPosition);
  }, {passive: true});

  ["pointerdown", "touchstart", "wheel"].forEach((name) => {
    document.addEventListener(name, () => { userInteracted = true; }, {capture: true, passive: true});
  });
  document.addEventListener("keydown", (event) => {
    userInteracted = true;
    const active = document.activeElement;
    const target = event.target instanceof Element ? event.target : active;
    if (event.key !== "/" || event.defaultPrevented || event.ctrlKey || event.metaKey
        || event.altKey || event.repeat || event.isComposing || !root.contains(active)
        || (target && target.closest("input,textarea,select,[contenteditable]:not([contenteditable='false']),[role='textbox'],[role='combobox'],[role='searchbox'],[role='dialog'],[aria-modal='true']"))) return;
    if (search) { event.preventDefault(); search.focus(); search.select(); }
  });

  root.addEventListener("click", (event) => {
    const target = event.target instanceof Element ? event.target : null;
    if (!target) return;
    const plainClick = !event.defaultPrevented && event.button === 0
      && !event.ctrlKey && !event.metaKey && !event.altKey && !event.shiftKey;
    if (!plainClick) return;
    const link = target.closest("a");
    if (!link || link.hasAttribute("download") || (link.target && link.target !== "_self")) return;
    if (link.hasAttribute("data-v940-scroll-link")) openAnchor(link.hash);
    if (link.getAttribute("href") === "#v933-calendar-filters" && search) {
      // Native anchor scroll and history remain intact; keyboard focus follows.
      window.requestAnimationFrame(() => search.focus({preventScroll: true}));
    }
    const card = link.closest("[data-v934-match-card]");
    matchReturn = undefined;
    if (card && link.matches('a[href^="/match/"]')) {
      const league = card.closest('details[data-v940-calendar-section="league"]');
      const group = groupKey(league);
      const match = card.dataset.v934MatchId;
      // An ambiguous or absent identity leaves the browser's native return alone.
      matchReturn = group && match && match.length <= 180 &&
          leagues.filter(node => groupKey(node) === group).length === 1 && cardsFor(league, match).length === 1
        ? {group, match, keyboard: event.detail === 0}
        : null;
    }
    if (card) savePosition();
  });
  window.addEventListener("pagehide", savePosition);
  restorePosition();
})();
