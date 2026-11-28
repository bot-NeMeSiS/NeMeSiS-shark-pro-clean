/* Explicit server links are primary; reveal their own card after returning. */
(() => {
  "use strict";
  function reveal() {
    const id = window.location.hash.slice(1);
    if (!/^match-return-[a-f0-9]{16}(?:-[1-9][0-9]{0,2})?$/.test(id)) return;
    const card = document.getElementById(id);
    if (!card || !card.hasAttribute("data-match-return-anchor")) return;
    for (let node = card.parentElement; node; node = node.parentElement) {
      if (node.tagName === "DETAILS") node.open = true;
    }
    card.dispatchEvent(new CustomEvent("nemesis:match-return", {bubbles: true}));
    window.requestAnimationFrame(() => {
      if (!card.getClientRects().length) return;
      card.scrollIntoView({block: "center", behavior: "instant"});
      const link = card.matches('a[href^="/match/"]') ? card : card.querySelector('a[href^="/match/"]');
      if (link) link.focus({preventScroll: true});
    });
  }
  window.addEventListener("pageshow", reveal);
  window.addEventListener("hashchange", reveal);
})();
