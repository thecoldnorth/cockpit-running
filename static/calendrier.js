/* Mini calendrier : remplace la saisie d'une date au clavier (qui accepte des années à 6 chiffres) par un choix au clic.
   Usage : Calendrier.lier(inputCache, { min: "2026-11-17" }). La valeur ISO (AAAA-MM-JJ) reste dans l'input, qui peut rester
   <input type="hidden">. Un événement "change" est émis à chaque choix. Calendrier.definir(input, iso) fixe la date par code. */
(function () {
  "use strict";
  var MOIS = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre", "novembre", "décembre"];
  var JOURS = ["Lun", "Mar", "Mer", "Jeu", "Ven", "Sam", "Dim"];
  var css = [
    ".cal{position:relative;display:block}",
    ".cal-b{width:100%;text-align:left;display:flex;justify-content:space-between;align-items:center;gap:8px;padding:8px 10px;border:1px solid var(--line,#e2e5ea);border-radius:9px;background:var(--panel,#fff);color:var(--ink,#15181d);font:13px var(--sans,system-ui);cursor:pointer}",
    ".cal-b:focus-visible,.cal-b[aria-expanded=true]{outline:2px solid var(--accent,#e4572e);outline-offset:1px}",
    ".cal-b .vide{color:var(--muted,#6a717d)}",
    ".cal-p{position:absolute;z-index:20;top:calc(100% + 6px);left:0;width:272px;max-width:calc(100vw - 32px);background:var(--panel,#fff);color:var(--ink,#15181d);border:1px solid var(--line,#e2e5ea);border-radius:12px;box-shadow:0 8px 28px rgba(0,0,0,.28);padding:10px}",
    ".cal-p[hidden]{display:none}",
    ".cal-t{display:flex;align-items:center;justify-content:space-between;gap:6px;margin-bottom:8px}",
    ".cal-t b{font:600 13.5px var(--sans,system-ui);text-transform:capitalize}",
    ".cal-t button{border:1px solid var(--line,#e2e5ea);background:var(--panel-2,#f0f2f5);color:var(--ink,#15181d);border-radius:8px;width:30px;height:28px;cursor:pointer;font:600 14px var(--sans,system-ui)}",
    ".cal-t button:disabled{opacity:.35;cursor:default}",
    ".cal-g{display:grid;grid-template-columns:repeat(7,1fr);gap:3px;text-align:center}",
    ".cal-g .j{font:600 10.5px var(--sans,system-ui);color:var(--muted,#6a717d);padding:3px 0}",
    ".cal-g button{border:0;background:none;color:inherit;border-radius:8px;height:32px;font:13px var(--sans,system-ui);cursor:pointer}",
    ".cal-g button:hover:not(:disabled){background:var(--accent-soft,#fbe3db)}",
    ".cal-g button:disabled{opacity:.3;cursor:default}",
    ".cal-g button.auj{box-shadow:0 0 0 1px var(--muted,#6a717d) inset}",
    ".cal-g button.on{background:var(--accent,#e4572e);color:#fff;font-weight:700}"
  ].join("");
  var st = document.createElement("style"); st.textContent = css; document.head.appendChild(st);

  function pad(n) { return String(n).padStart(2, "0"); }
  function iso(y, m, d) { return y + "-" + pad(m + 1) + "-" + pad(d); }
  function lire(s) { var m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(s || ""); return m ? { y: +m[1], m: +m[2] - 1, d: +m[3] } : null; }
  function joli(s) { var x = lire(s); return x ? new Date(x.y, x.m, x.d).toLocaleDateString("fr-FR", { weekday: "short", day: "numeric", month: "long", year: "numeric" }) : ""; }
  function el(tag, cls, txt) { var e = document.createElement(tag); if (cls) e.className = cls; if (txt != null) e.textContent = txt; return e; }

  function lier(input, opts) {
    opts = opts || {};
    var min = opts.min || "";
    var auj = new Date(), aujIso = iso(auj.getFullYear(), auj.getMonth(), auj.getDate());
    var base = lire(input.value) || lire(min) || { y: auj.getFullYear(), m: auj.getMonth(), d: 1 };
    var vue = { y: base.y, m: base.m };
    var boite = el("div", "cal");
    var bouton = el("button", "cal-b"); bouton.type = "button"; bouton.setAttribute("aria-haspopup", "dialog"); bouton.setAttribute("aria-expanded", "false");
    var texte = el("span"), icone = el("span", null, "📅"); icone.setAttribute("aria-hidden", "true");
    bouton.append(texte, icone);
    var pop = el("div", "cal-p"); pop.hidden = true; pop.setAttribute("role", "dialog"); pop.setAttribute("aria-label", "Choisir une date");
    boite.append(bouton, pop);
    input.parentNode.insertBefore(boite, input);
    if (input.id) { var lab = document.querySelector('label[for="' + input.id + '"]'); if (lab) { lab.removeAttribute("for"); lab.onclick = function () { bouton.focus(); }; } }

    function majBouton() {
      texte.textContent = input.value ? joli(input.value) : (opts.vide || "Choisis une date");
      texte.className = input.value ? "" : "vide";
    }
    function dessiner() {
      pop.innerHTML = "";
      var t = el("div", "cal-t");
      var prec = el("button", null, "‹"), suiv = el("button", null, "›"), prec12 = el("button", null, "«"), suiv12 = el("button", null, "»");
      prec.type = suiv.type = prec12.type = suiv12.type = "button"; prec.setAttribute("aria-label", "Mois précédent"); suiv.setAttribute("aria-label", "Mois suivant");
      prec12.setAttribute("aria-label", "Année précédente"); suiv12.setAttribute("aria-label", "Année suivante");
      var m = lire(min);
      prec.disabled = !!m && (vue.y < m.y || (vue.y === m.y && vue.m <= m.m));
      prec12.disabled = !!m && (vue.y - 1 < m.y || (vue.y - 1 === m.y && vue.m < m.m));
      prec12.onclick = function () { vue.y--; dessiner(); };
      suiv12.onclick = function () { vue.y++; dessiner(); };
      prec.onclick = function () { vue.m--; if (vue.m < 0) { vue.m = 11; vue.y--; } dessiner(); };
      suiv.onclick = function () { vue.m++; if (vue.m > 11) { vue.m = 0; vue.y++; } dessiner(); };
      t.append(prec12, prec, el("b", null, MOIS[vue.m] + " " + vue.y), suiv, suiv12);
      var g = el("div", "cal-g");
      JOURS.forEach(function (j) { g.append(el("div", "j", j)); });
      var decal = (new Date(vue.y, vue.m, 1).getDay() + 6) % 7, nb = new Date(vue.y, vue.m + 1, 0).getDate();
      for (var i = 0; i < decal; i++) g.append(el("div"));
      for (var d = 1; d <= nb; d++) {
        (function (d) {
          var v = iso(vue.y, vue.m, d), b = el("button", null, String(d)); b.type = "button";
          b.setAttribute("aria-label", joli(v));
          if (min && v < min) b.disabled = true;
          if (v === aujIso) b.classList.add("auj");
          if (v === input.value) { b.classList.add("on"); b.setAttribute("aria-pressed", "true"); }
          b.onclick = function () { definir(input, v); fermer(true); };
          g.append(b);
        })(d);
      }
      pop.append(t, g);
    }
    function ouvrir() {
      var c = lire(input.value); if (c) vue = { y: c.y, m: c.m };
      dessiner(); pop.hidden = false; bouton.setAttribute("aria-expanded", "true");
      var on = pop.querySelector("button.on") || pop.querySelector(".cal-g button:not(:disabled)"); if (on) on.focus();
    }
    function fermer(rendreFocus) { pop.hidden = true; bouton.setAttribute("aria-expanded", "false"); if (rendreFocus) bouton.focus(); }
    bouton.onclick = function () { if (pop.hidden) ouvrir(); else fermer(false); };
    document.addEventListener("click", function (e) { if (!pop.hidden && e.composedPath().indexOf(boite) < 0) fermer(false); });
    boite.addEventListener("keydown", function (e) { if (e.key === "Escape" && !pop.hidden) { e.stopPropagation(); fermer(true); } });
    input._calMaj = majBouton;
    majBouton();
    return boite;
  }
  function definir(input, valeur) {
    input.value = valeur || "";
    if (input._calMaj) input._calMaj();
    input.dispatchEvent(new Event("change", { bubbles: true }));
  }
  window.Calendrier = { lier: lier, definir: definir };
})();
