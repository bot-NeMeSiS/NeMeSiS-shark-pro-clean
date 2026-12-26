/* Progressive enhancement only: normal links/forms remain functional without JS.
 * No odds math, account data in localStorage, provider fetch, or POST replay. */
(() => {
  'use strict';
  document.querySelectorAll('[data-copy-combi][data-action="copy-combi"]').forEach((button) => {
    button.hidden = false;
    button.addEventListener('click', async () => {
      const box = button.closest('details');
      const source = box && box.querySelector('textarea');
      const status = box && box.querySelector('[data-copy-status]');
      if (!source || !status) return;
      try {
        if (!navigator.clipboard) throw new Error('unavailable');
        await navigator.clipboard.writeText(source.value);
        status.textContent = 'Borrador copiado. No se ha colocado ninguna apuesta.';
      } catch (_) {
        source.focus(); source.select();
        status.textContent = 'Copia el texto seleccionado con el menú del dispositivo.';
      }
    });
  });
})();

// One private, cache-only catalogue consumer. The existing sports job owns all
// acquisition. Saved drafts, preview revisions, amounts and chosen prices are
// never replaced by this controller.
(() => {
  'use strict';
  const root = document.querySelector('[data-combi-as-of]');
  const providerView = root && root.dataset.combiView === 'provider';
  const form = document.getElementById('combi-manual-builder') || (providerView && root.querySelector('[data-provider-service-form]'));
  if (!root || !form || root.dataset.combiRefreshStarted) return;
  root.dataset.combiRefreshStarted = 'true';
  const scope = providerView ? root : form;
  const options = scope.querySelector('[data-combi-options]');
  const retained = scope.querySelector('[data-combi-session-selection]');
  const status = scope.querySelector('[data-combi-refresh-status]');
  if (!options || !retained || !status) return;
  status.hidden = false;
  const aware = (value) => typeof value === 'string' && /(?:Z|[+-]\d{2}:\d{2})$/.test(value) ? Date.parse(value) : NaN;
  let base = aware(root.dataset.combiAsOf);
  let received = performance.now();
  let next = received + 300000;
  let retryUntil = 0;
  let lastAttempt = -Infinity;
  let pending = null;
  let timer = null;
  let stopped = false;
  let failures = 0;
  let generation = 0;
  // A discarded response cannot clear an expiry, access or connection warning.
  let keepWarning = false;
  const serverNow = () => base + performance.now() - received;
  const madridDay = (instant) => {
    if (!Number.isFinite(instant)) return '';
    const parts = new Intl.DateTimeFormat('en-CA', {timeZone:'Europe/Madrid',
      year:'numeric', month:'2-digit', day:'2-digit'}).formatToParts(new Date(instant));
    const value = (type) => parts.find((p) => p.type === type).value;
    return value('year') + '-' + value('month') + '-' + value('day');
  };
  let day = madridDay(base);
  const field = (name) => form.elements.namedItem(name);
  const selected = () => [...form.querySelectorAll('input[name="pick_ids"]:checked')];
  // A changed but still eligible choice may reuse its ID. Keep the new
  // server label out of the form until the original is explicitly removed.
  let replacements = new WeakMap();
  function pruneRetained(replacing = false) {
    retained.querySelectorAll('input[name="pick_ids"]:not(:checked)').forEach((input) => {
      if (!replacing && input.hasAttribute('data-combi-proposed') && !input.disabled
          && !input.dataset.combiUnconfirmed && !input.dataset.combiExpired) return;
      const label = input.closest('label');
      const replacement = replacements.get(input);
      replacements.delete(input);
      const focused = document.activeElement === input;
      if (label) label.remove();
      if (!replacing && replacement && replacement.slot.isConnected && navigator.onLine
          && Math.max(serverNow(), Date.now()) < replacement.deadline) {
        replacement.slot.replaceWith(replacement.label);
      }
      if (focused && !replacing) {
        const stake = form.elements.namedItem('stake');
        if (stake) stake.focus();
      }
    });
    retained.hidden = !retained.querySelector('input[name="pick_ids"]');
  }
  function notice(input, message) {
    const label = input.closest('label');
    if (!label) return;
    let node = label.querySelector('[data-combi-condition-notice]');
    if (!node) { node = document.createElement('small'); node.dataset.combiConditionNotice = ''; label.append(node); }
    node.textContent = message;
  }
  function requireReview() {
    const preview = document.getElementById('combi-preview');
    if (!preview) return;
    const buttons = [...preview.querySelectorAll('button[type="submit"]')];
    const jump = root.querySelector('[data-draft-preview][href]');
    const wasFocused = buttons.includes(document.activeElement) || document.activeElement === jump;
    if (jump) {
      jump.removeAttribute('href');
      jump.textContent = 'Vuelve a revisar las condiciones antes de guardar.';
    }
    buttons.forEach((button) => { button.disabled = true; });
    let node = preview.querySelector('[data-combi-needs-review]');
    if (!node) { node = document.createElement('p'); node.dataset.combiNeedsReview = ''; node.setAttribute('role','status'); preview.append(node); }
    node.textContent = 'Las condiciones requieren una nueva revisión. Se conservan los precios originales; vuelve a pulsar Revisar combinada.';
    if (wasFocused) { node.setAttribute('tabindex','-1'); node.focus({preventScroll:true}); }
  }
  function retireOffer(link, reason) {
    // Remove the positive label even if the browser lacks CSS :has().
    const quote = link.closest('.ns-jornada-quote');
    const current = quote && quote.querySelector('.ns-quote-current');
    if (current) current.remove();
    link.removeAttribute('href');
    link.setAttribute('aria-disabled','true');
    link.classList.remove('is-primary','is-blue');
    if (link.textContent !== reason) link.textContent = reason;
  }
  function expire() {
    // A cached document or clock rollback must not mint another quote lifetime.
    // Wall time is an additional conservative veto, never an admission clock.
    const now = Math.max(serverNow(), Date.now());
    let retired = false;
    root.querySelectorAll('a[data-provider-valid-until]').forEach((link) => {
      const deadline = aware(link.dataset.providerValidUntil);
      if (!Number.isFinite(now) || !Number.isFinite(deadline) || now >= deadline) {
        const start = (link.dataset.providerStart || '').split('|').some(value => aware(value) === deadline);
        const reason = !Number.isFinite(now) || !Number.isFinite(deadline)
          ? 'Vigencia sin confirmar'
          : start ? 'Hora de inicio alcanzada' : 'Cuota vencida';
        if (link.hasAttribute('href')) retired = true;
        retireOffer(link, reason + ' · vuelve a revisar');
      }
    });
    form.querySelectorAll('input[name="pick_ids"][data-combi-valid-until]').forEach((input) => {
      const deadline = aware(input.dataset.combiValidUntil);
      if (!Number.isFinite(now) || !Number.isFinite(deadline) || now >= deadline) {
        if (input.checked) {
          input.dataset.combiExpired = 'true';
          const cause = !Number.isFinite(now) || !Number.isFinite(deadline)
            ? 'Vigencia sin confirmar' : aware(input.dataset.combiStart) === deadline
              ? 'Hora de inicio alcanzada' : 'Cuota vencida';
          notice(input, cause + '. Puedes retirarla. Se conserva tu selección original.');
          requireReview();
        } else input.disabled = true;
      }
    });
    if (retired && !stopped && navigator.onLine) {
      keepWarning = true;
      status.textContent = 'Algunas opciones han dejado de estar disponibles. Comprueba las condiciones antes de continuar.';
    }
    options.querySelectorAll('[data-market-match]').forEach((card) => {
      const count = card.querySelectorAll('input[data-market-choice]:not(:disabled):not([data-combi-expired]):not([data-combi-unconfirmed])').length;
      const label = card.querySelector('[data-combi-usable-count]');
      if (label) label.textContent = count ? count + ' selecciones utilizables' : 'Cuotas no utilizables ahora';
    });
    options.querySelectorAll('[data-market-reading="current"][data-combi-reading-deadline]').forEach((reading) => {
      const deadline = aware(reading.dataset.combiReadingDeadline);
      if (!Number.isFinite(now) || !Number.isFinite(deadline) || now >= deadline) {
        reading.dataset.marketReading = 'expired';
        const note = document.createElement('strong');
        note.textContent = 'Lectura histórica: requiere una nueva revisión. ';
        reading.prepend(note);
      }
    });
  }
  function unavailable(message) {
    replacements = new WeakMap();
    keepWarning = true;
    status.textContent = message;
    root.querySelectorAll('a[data-provider-valid-until]').forEach((link) => {
      retireOffer(link, 'Vigencia sin confirmar · vuelve a revisar');
    });
    root.querySelectorAll('[data-combi-suggest]').forEach((button) => { button.disabled = true; });
    form.querySelectorAll('input[name="pick_ids"]').forEach((input) => {
      input.dataset.combiUnconfirmed = 'true';
      if (!input.checked) input.disabled = true;
      else notice(input, 'La lectura actual no está disponible. Conservamos tu selección original para revisarla.');
    });
    requireReview();
  }
  function retireRestrictedView() {
    const active = document.activeElement;
    const proposals = root.querySelector('[data-provider-proposals]');
    const preview = document.getElementById('combi-preview');
    const history = root.querySelector('#combinadas-guardadas');
    const review = root.querySelector('[data-combi-review]');
    const keptFilters = filters();
    if (!providerView && !form.querySelector('[data-combi-access-filters]')) {
      const controls = keptFilters.filter(([name]) => options.querySelector('[name="' + name + '"]'));
      if (controls.length) {
        const recovery = document.createElement('div'); recovery.dataset.combiAccessFilters = ''; recovery.hidden = true;
        controls.forEach(([name,value]) => {
          const copy = document.createElement('input'); copy.type = 'hidden'; copy.name = name; copy.value = value;
          recovery.append(copy);
        });
        form.append(recovery);
      }
    }
    const moveFocus = options.contains(active) || retained.contains(active)
      || (proposals && proposals.contains(active)) || (preview && preview.contains(active))
      || (history && history.contains(active)) || (review && review.contains(active));
    generation += 1;
    unavailable('Tu sesión o acceso ha cambiado. Abre de nuevo esta página para comprobarlo.');
    options.replaceChildren(); retained.replaceChildren(); retained.hidden = true;
    if (proposals) proposals.replaceChildren();
    if (preview) preview.replaceChildren();
    if (review) review.remove();
    const count = form.querySelector('[data-selection-count]');
    if (count) count.textContent = '0 selecciones marcadas';
    if (!providerView) form.querySelectorAll('button[type="submit"]:not([name="action"][value="browse"])').forEach((button) => {
      if (!button.disabled) { button.dataset.combiAccessDisabled = 'true'; button.disabled = true; }
    });
    const link = document.createElement('a');
    const destination = new URL(window.location.href);
    keptFilters.forEach(([name,value]) => { if (value) destination.searchParams.set(name,value); else destination.searchParams.delete(name); });
    link.href = destination.pathname + destination.search;
    link.textContent = 'Comprobar acceso'; status.append(' ', link);
    if (history) {
      const heading = document.createElement('h2'); heading.textContent = 'Mis borradores';
      const note = document.createElement('p'); note.textContent = 'Tus borradores guardados se conservan. Abre de nuevo esta página para consultar tu acceso actual.';
      const revisit = link.cloneNode(true); revisit.textContent = 'Consultar mis borradores';
      history.replaceChildren(heading, note, revisit);
    }
    if (moveFocus) { status.setAttribute('tabindex','-1'); status.focus({preventScroll:true}); }
  }
  const filters = () => ['q','day','date_mode','league'].map((name) => [name,field(name) ? field(name).value : '']);
  function detailsKey(node) {
    const provider = node.closest('[data-provider-match]');
    if (provider) return provider.dataset.providerMatch + ':' + (node.hasAttribute('data-provider-original-advice') ? 'basis' : 'books');
    const card = node.closest('[data-market-match]');
    const kind = ['ns-market-quotes','ns-market-info','ns-market-search'].find((name) => node.classList.contains(name))
      || (node.closest('.ns-editorial-options') ? 'editorial-more' : '');
    return kind ? (card ? card.dataset.marketMatch : '') + ':' + kind : '';
  }
  function apply(payload, requestStart, submitted, submittedFilters) {
    if (!payload || payload.ok !== true || payload.contract !== 'COMBI-CATALOGUE-REFRESH-V1'
        || payload.external_calls !== 0 || !payload.catalogue || !payload.selections
        || typeof payload.html !== 'string' || payload.html.length > 2000000) throw new Error('invalid catalogue');
    const stamp = aware(payload.as_of);
    if (!Number.isFinite(stamp) || stamp < base) throw new Error('invalid observation');
    // A user action while the request was in flight must not be overwritten.
    if (JSON.stringify(selected().map((input) => input.value)) !== JSON.stringify(submitted)
        || JSON.stringify(filters()) !== submittedFilters) return false;
    const fragment = document.createElement('div');
    fragment.innerHTML = payload.html;
    if (!fragment.querySelector('[data-combi-catalogue]') || fragment.querySelector('script,form,iframe')) throw new Error('invalid fragment');
    const proposals = root.querySelector('[data-provider-proposals]');
    let proposalFragment = null;
    if (proposals && typeof payload.provider_html === 'string') {
      if (payload.provider_html.length > 1000000) throw new Error('invalid proposals');
      proposalFragment = document.createElement('div'); proposalFragment.innerHTML = payload.provider_html;
      if (proposalFragment.querySelector('script,form,iframe')) throw new Error('invalid proposals');
    }
    const active = document.activeElement;
    replacements = new WeakMap();
    pruneRetained(true);
    const activeKey = active && active.name ? {name:active.name,value:active.value} : null;
    const activeDetails = active && active.tagName === 'SUMMARY' ? detailsKey(active.parentElement) : '';
    const activeHref = active && active.tagName === 'A' ? active.getAttribute('href') : '';
    const focusWasInside = options.contains(active) || (proposals && proposals.contains(active));
    const detailsState = new Map([...options.querySelectorAll('details')].map((node) => [detailsKey(node),node.open]));
    let changed = false;
    selected().forEach((input) => {
      const label = input.closest('label');
      if (!label) return;
      const state = payload.selections[input.value];
      const same = state && state.eligible === true && state.evidence === input.dataset.combiEvidence;
      if (same && input.dataset.combiUnconfirmed) {
        delete input.dataset.combiUnconfirmed;
        const oldNotice = label.querySelector('[data-combi-condition-notice]');
        if (oldNotice && !input.dataset.combiExpired) {
          if (input.hasAttribute('data-combi-proposed')) oldNotice.textContent = 'Precio confirmado en la última lectura';
          else oldNotice.remove();
        }
      }
      fragment.querySelectorAll('input[name="pick_ids"]').forEach((other) => {
        const freshLabel = other.closest('label');
        if (other.value !== input.value || !freshLabel) return;
        if (!same && !other.disabled && state && state.eligible === true && state.evidence
            && state.evidence === other.dataset.combiEvidence) {
          const slot = document.createComment('current choice');
          other.checked = false;
          other.defaultChecked = false;
          freshLabel.replaceWith(slot);
          replacements.set(input, {slot, label:freshLabel, deadline:aware(other.dataset.combiValidUntil)});
        } else freshLabel.remove();
      });
      if (!input.dataset.combiOriginalShown) {
        const note = document.createElement('small');
        note.textContent = input.dataset.combiOriginalLabel || 'Condiciones originales; hora no disponible.';
        label.append(note); input.dataset.combiOriginalShown = 'true';
      }
      if (!retained.contains(label)) retained.append(label);
      retained.hidden = false;
      if (!same) {
        changed = true;
        input.dataset.combiUnconfirmed = 'true';
        notice(input, 'Hay condiciones nuevas o esta selección ya no está disponible. El precio original se conserva hasta que la revises.');
      }
      // Never extend a chosen price's original lifetime from a later receipt.
    });
    options.replaceChildren(...fragment.childNodes);
    const recoveredFilters = form.querySelector('[data-combi-access-filters]');
    if (recoveredFilters) recoveredFilters.remove();
    if (proposalFragment) proposals.replaceChildren(...proposalFragment.childNodes);
    options.querySelectorAll('details').forEach((node) => {
      const key = detailsKey(node); if (key && detailsState.has(key)) node.open = detailsState.get(key);
    });
    if (active && active.isConnected) active.focus({preventScroll:true});
    else if (activeKey) {
      const replacement = [...form.querySelectorAll('input,select,button')]
        .find((node) => node.name === activeKey.name && node.value === activeKey.value);
      if (replacement && !replacement.disabled) replacement.focus({preventScroll:true});
      else { status.setAttribute('tabindex','-1'); status.focus({preventScroll:true}); }
    } else if (activeDetails) {
      const details = [...options.querySelectorAll('details')].find((node) => detailsKey(node) === activeDetails);
      if (details) details.querySelector('summary').focus({preventScroll:true});
      else { status.setAttribute('tabindex','-1'); status.focus({preventScroll:true}); }
    } else if (activeHref) {
      const link = [...root.querySelectorAll('a')].find((node) => node.getAttribute('href') === activeHref);
      if (link) link.focus({preventScroll:true});
      else { status.setAttribute('tabindex','-1'); status.focus({preventScroll:true}); }
    } else if (focusWasInside) {
      status.setAttribute('tabindex','-1'); status.focus({preventScroll:true});
    }
    base = stamp; received = requestStart; day = madridDay(base);
    root.dataset.combiPage = String(payload.catalogue.page || 1);
    form.querySelectorAll('button[data-combi-access-disabled]').forEach((button) => {
      delete button.dataset.combiAccessDisabled; button.disabled = false;
    });
    root.querySelectorAll('[data-combi-suggest]').forEach((button) => { button.disabled = payload.can_suggest !== true; });
    if (changed) requireReview();
    keepWarning = false;
    status.textContent = providerView ? 'Pronósticos y cuotas actualizados. Tus borradores no se han sustituido.'
      : changed ? 'Catálogo actualizado. Revisa las condiciones de tus selecciones conservadas.'
      : 'Catálogo actualizado. Tus selecciones y borradores no se han sustituido.';
    expire();
    return true;
  }
  async function boundedJSON(response) {
    if (!response.ok || response.redirected) throw new Error('unavailable');
    const reader = response.body.getReader();
    const chunks = []; let length = 0;
    try {
      for (;;) {
        const part = await reader.read(); if (part.done) break;
        length += part.value.byteLength;
        if (length > 2000000) throw new Error('oversize catalogue');
        chunks.push(part.value);
      }
    } finally { await reader.cancel().catch(() => {}); }
    const joined = new Uint8Array(length); let offset = 0;
    chunks.forEach((chunk) => { joined.set(chunk, offset); offset += chunk.byteLength; });
    return JSON.parse(new TextDecoder().decode(joined));
  }
  async function refresh() {
    if (pending || stopped || document.hidden || !navigator.onLine || performance.now() < retryUntil || performance.now() - lastAttempt < 30000) return;
    if ((options.contains(document.activeElement) || (providerView && form.contains(document.activeElement)))
        && document.activeElement.matches('input:not([type="checkbox"]),select')) return;
    const ids = selected().map((input) => input.value);
    const header = JSON.stringify(ids).replace(/[\u007f-\uffff]/g, (c) => '\\u' + c.charCodeAt(0).toString(16).padStart(4,'0'));
    if (ids.length > 15 || header.length > 4096) { status.textContent = 'Conservamos tu selección. Revisa el máximo de 15 partidos antes de actualizarla.'; next = performance.now() + 300000; return; }
    const query = new URLSearchParams({view:providerView ? 'provider' : 'catalogue',page:root.dataset.combiPage || '1'});
    ['q','day','date_mode','league'].forEach((name) => { const input = field(name); if (input && input.value) query.set(name,input.value); });
    if (root.dataset.combiTarget) query.set('match_id',root.dataset.combiTarget);
    const controller = new AbortController(); pending = controller;
    const requestGeneration = generation;
    const submittedFilters = JSON.stringify(filters());
    lastAttempt = performance.now(); const began = lastAttempt;
    const timeout = setTimeout(() => controller.abort(),12000);
    try {
      const response = await fetch('/api/client/combinadas?' + query, {method:'GET',credentials:'same-origin',cache:'no-store',
        headers:{'Accept':'application/json','X-Combi-Selections':header},signal:controller.signal});
      if (stopped || generation !== requestGeneration || !navigator.onLine) return;
      if (response.status === 401 || response.status === 403) {
        retireRestrictedView(); failures += 1;
        next = performance.now() + Math.min(900000,300000 * Math.pow(2,Math.min(failures - 1,2))); retryUntil = next;
        return;
      }
      const payload = await boundedJSON(response);
      if (stopped || generation !== requestGeneration || !navigator.onLine) return;
      if (!apply(payload,began,ids,submittedFilters) && !keepWarning) {
        status.textContent = 'La vista no se actualizó porque cambiaste los filtros o la selección. Revisa las condiciones antes de continuar.';
      }
      failures = 0; retryUntil = 0; next = performance.now() + 300000;
    } catch (_) {
      if (stopped || generation !== requestGeneration) return;
      unavailable('No se pudo actualizar el catálogo. Lectura histórica conservada, sin vigencia confirmada; revisa las condiciones antes de continuar.');
      failures += 1; next = performance.now() + Math.min(900000,300000 * Math.pow(2,Math.min(failures - 1,2)));
      retryUntil = next;
    } finally { clearTimeout(timeout); if (pending === controller) pending = null; }
  }
  function tick() {
    clearTimeout(timer); if (stopped) return;
    expire();
    if (!document.hidden && navigator.onLine) {
      const currentDay = madridDay(serverNow());
      const relative = field('date_mode') && field('date_mode').value === 'today' && !(field('day') && field('day').value);
      if (performance.now() >= next || (relative && currentDay && currentDay !== day)) refresh();
    }
    timer = setTimeout(tick,document.hidden ? 60000 : 1000);
  }
  document.addEventListener('visibilitychange', () => { if (!document.hidden) { expire(); next = 0; tick(); } });
  window.addEventListener('online', () => { next = 0; tick(); });
  window.addEventListener('offline', () => {
    generation += 1; if (pending) pending.abort();
    unavailable('Sin conexión. Lectura conservada, sin vigencia confirmada. Conservamos tus selecciones originales para revisarlas.');
  });
  window.addEventListener('pagehide', () => { generation += 1; stopped = true; clearTimeout(timer); if (pending) pending.abort(); });
  window.addEventListener('pageshow', (event) => { if (event.persisted) { stopped = false; next = 0; tick(); } });
  document.addEventListener('change', (event) => {
    if (!form.contains(event.target)) return;
    const input = event.target;
    if (!retained.contains(input) && input.matches('input[name="pick_ids"]') && !input.checked
        && (input.dataset.combiExpired || input.dataset.combiUnconfirmed)) input.disabled = true;
    // Bubbling reaches document after the existing form's one-market listener.
    pruneRetained();
  });
  tick();
})();

// Local selection feedback only. No prices are trusted or calculated in the browser.
(() => {
  'use strict';
  document.querySelectorAll('form[data-combi-form]').forEach((form) => {
    const status = form.querySelector('[data-selection-count]');
    if (!status) return;
    const update = (changed) => {
      if (changed && changed.matches('[data-market-choice]') && changed.checked) {
        form.querySelectorAll('[data-market-choice]').forEach((other) => {
          if (other !== changed && other.dataset.marketEvent === changed.dataset.marketEvent) other.checked = false;
        });
      }
      const count = form.querySelectorAll('input[name="pick_ids"]:checked:not(:disabled)').length;
      status.textContent = count + (count === 1 ? ' selección marcada' : ' selecciones marcadas');
    };
    form.addEventListener('change', (event) => update(event.target));
    update(null);
  });
})();
