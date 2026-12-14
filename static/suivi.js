/* Suivi d'usage du cockpit : pages vues, clics, choix dans les listes, temps actif et défilement.
   Tout part vers /api/usage et reste dans la base du Mac (table usage_evenements). Aucun service extérieur.
   Jamais de saisie : seuls les libellés des boutons, liens et listes sont enregistrés, pas le contenu des champs texte. */
(function () {
  "use strict";
  var page = location.pathname.replace(/^\//, "") || "index.html";
  var origine = "";
  try { if (document.referrer && new URL(document.referrer).host === location.host) origine = new URL(document.referrer).pathname.replace(/^\//, "") || "index.html"; } catch (e) {}
  var session;
  try { session = sessionStorage.getItem("cr_session"); if (!session) { session = Math.random().toString(36).slice(2, 10); sessionStorage.setItem("cr_session", session); } }
  catch (e) { session = Math.random().toString(36).slice(2, 10); }

  var file = [], actif = 0, derniereAction = Date.now(), scrollMax = 0;
  var INACTIF_MS = 60000, PAS_MS = 5000;

  function pousser(e) { e.t = Date.now(); e.page = page; e.session = session; file.push(e); if (file.length >= 30) envoyer(); }
  function envoyer() {
    if (!file.length) return;
    var lot = file.splice(0, file.length);
    try {
      fetch("/api/usage", { method: "POST", keepalive: true, headers: { "Content-Type": "application/json" },
                            body: JSON.stringify({ evenements: lot }) }).catch(function () {});
    } catch (e) {}
  }
  function propre(t) { return (t || "").replace(/\s+/g, " ").trim().slice(0, 100); }
  function libelle(el) {
    return propre(el.getAttribute("data-suivi") || el.getAttribute("aria-label") || el.innerText || el.title || el.id || el.tagName.toLowerCase());
  }
  function zone(el) {
    var s = el.closest("[data-zone], section, .card, nav, header, table");
    if (!s) return "";
    if (s.getAttribute("data-zone")) return propre(s.getAttribute("data-zone"));
    var h = s.querySelector("h1, h2, h3");
    return h ? propre(h.textContent).slice(0, 60) : s.tagName.toLowerCase();
  }
  function cliquable(el) {
    var c = el.closest("a, button, summary, label, [role=button], [role=tab], [data-suivi], [onclick]");
    if (c) return c;
    for (var n = el, i = 0; n && n !== document.body && i < 5; n = n.parentElement, i++) {
      try { if (getComputedStyle(n).cursor === "pointer") return n; } catch (e) {}
    }
    return null;
  }
  function action() { derniereAction = Date.now(); }
  function mesurerScroll() {
    var h = document.documentElement.scrollHeight - 1;
    if (h > 0) scrollMax = Math.max(scrollMax, Math.min(100, Math.round((scrollY + innerHeight) / h * 100)));
  }
  function solderTemps() {
    if (actif > 0) { pousser({ type: "temps", duree_s: actif / 1000, scroll_pct: scrollMax }); actif = 0; }
  }

  pousser({ type: "vue", origine: origine, cible: Array.from(new URLSearchParams(location.search).keys()).join(","), largeur: innerWidth });
  mesurerScroll();

  document.addEventListener("click", function (ev) {
    action();
    var el = cliquable(ev.target);
    if (!el) return;
    var cible = libelle(el);
    if (el.tagName === "A" && el.getAttribute("href")) cible = (cible + " → " + el.getAttribute("href").split("?")[0]).slice(0, 120);
    pousser({ type: "clic", cible: cible, zone: zone(el), x_pct: Math.round(ev.clientX / innerWidth * 1000) / 10,
              y_px: Math.round(ev.pageY), largeur: innerWidth });
  }, true);
  document.addEventListener("change", function (ev) {
    var el = ev.target;
    if (!el || el.tagName !== "SELECT") return;  // les champs texte ne sont jamais enregistrés
    var opt = el.options[el.selectedIndex];
    var nom = el.getAttribute("data-suivi") || el.getAttribute("aria-label") || el.name || el.id || "liste";
    pousser({ type: "choix", cible: propre(nom + " = " + (opt ? opt.text : el.value)), zone: zone(el) });
  }, true);
  ["keydown", "mousemove", "wheel", "touchstart"].forEach(function (t) { addEventListener(t, action, { passive: true }); });
  addEventListener("scroll", function () { action(); mesurerScroll(); }, { passive: true });

  // temps actif : la page est visible et il y a eu une action dans la dernière minute
  setInterval(function () {
    if (document.visibilityState === "visible" && Date.now() - derniereAction < INACTIF_MS) actif += PAS_MS;
  }, PAS_MS);
  setInterval(function () { solderTemps(); envoyer(); }, 60000);
  document.addEventListener("visibilitychange", function () { if (document.visibilityState === "hidden") { solderTemps(); envoyer(); } else action(); });
  addEventListener("pagehide", function () { solderTemps(); envoyer(); });

  // Premier lancement : tant que reglages.json n'existe pas, un bandeau renvoie vers la page Réglages (jamais sur Réglages elle-même).
  if (page !== "reglages.html" && page !== "guide.html") {
    fetch("/api/reglages", { cache: "no-store" }).then(function (r) { return r.json(); }).then(function (d) {
      if (!d || d.ok !== false) return;
      var b = document.createElement("a");
      b.href = "/reglages.html";
      b.textContent = "Premier lancement : renseigne ta VMA et ta fréquence cardiaque max pour que les allures et les zones soient justes →";
      b.style.cssText = "display:block;background:#e4572e;color:#fff;text-align:center;padding:9px 14px;font:600 13px -apple-system,system-ui,sans-serif;text-decoration:none";
      document.body.insertBefore(b, document.body.firstChild);
    }).catch(function () {});
  }
})();
