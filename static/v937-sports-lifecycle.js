(()=>{"use strict";document.documentElement.dataset.v937SportsLifecycle="ready";document.querySelectorAll("[data-v937-confidence-score]").forEach((badge)=>{const score=Number(badge.dataset.v937ConfidenceScore||0);badge.setAttribute("aria-label",`Índice de Confianza del dato: ${score} sobre 100. No mide probabilidad de ganar.`)})})();

// Run in the independent deferred lifecycle file, after the normal Directo controller.
(function protectDirectoFirstDraw() {
  'use strict';
  function message(value) {
    return window.NemesisI18n && typeof window.NemesisI18n.text === 'function' ?
      window.NemesisI18n.text(value) : value;
  }
  function show(node, value) {
    if (node) { node.textContent = message(value); node.hidden = false; }
  }
  function protect() {
    if (typeof window.NemesisRealtimeBoot === 'function') {
      try { window.NemesisRealtimeBoot(); } catch (_) { /* Failed boot is not LIVE proof. */ }
    }
  document.querySelectorAll('[data-v934-directo="inplace-v1"]').forEach(function (board) {
    if (board.getAttribute('data-directo-lane') === 'finished' ||
        board.hasAttribute('data-directo-live-count-state')) return;
    var notice = board.querySelector('[data-directo-notice]');
    if (notice && (notice.hidden || !notice.textContent.trim())) {
      show(notice, 'Actualización automática no disponible. Consulta la hora del último marcador o actualiza la lista.');
    }
    var retry = board.querySelector('[data-directo-refresh-list]');
    if (retry) retry.hidden = false;
    board.setAttribute('data-directo-boot-state', 'UNAVAILABLE');
    ['data-sports-live-confirmed','data-sports-matches-today','data-sports-matches-available',
     'data-sports-finished-verified','data-sports-matches-with-picks','data-directo-identity-generation',
     'data-directo-view-live-count','data-directo-visible-live-count'].forEach(function (name) {
      board.removeAttribute(name);
    });
    board.querySelectorAll('.ns16-kpi-strip .v933-kpi').forEach(function (item) {
      show(item.querySelector('strong'), '—');
      show(item.querySelector('small'), 'Pendiente de confirmar');
      item.setAttribute('aria-label', ((item.querySelector('span') || {}).textContent || '').trim() + ' · ' + message('Pendiente de confirmar'));
    });
    board.querySelectorAll('[data-realtime-consumer="directo-v1"]').forEach(function (wrapper) {
      var card = wrapper.querySelector('[data-canonical-live="true"]');
      if (!card) return;
      var minute = card.querySelector('[data-v934-minute]');
      if (minute) { minute.hidden = true; minute.textContent = ''; }
      card.setAttribute('data-canonical-live','false');
      card.setAttribute('data-canonical-status','INCOMPLETE');
      card.classList.add('is-stale');
      var chip = card.querySelector('[data-v934-status] .v933-status-chip');
      if (chip) {
        chip.classList.remove('is-success','is-blue'); chip.classList.add('is-warning');
        show(chip,'Último marcador');
      }
      var meta = wrapper.querySelector('[data-realtime-freshness]');
      if (meta) meta.setAttribute('data-realtime-freshness','NOT_ESTABLISHED');
      show(wrapper.querySelector('[data-realtime-freshness-label]'),'Última lectura');
    });
  });
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', protect, {once:true});
  else protect();
  window.addEventListener('pageshow', protect);
})();
