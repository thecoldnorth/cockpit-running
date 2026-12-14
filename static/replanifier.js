/* Replanifier une séance prévue : petite icône calendrier orange + fenêtre de choix de date.
   Utilisé par l'Accueil (Prochaines séances) et Entraînement (grille des semaines).
   Si la séance est déjà dans Garmin, le serveur déplace aussi son entrée de calendrier. */
(function () {
  "use strict";
  var VERSION_API_MIN = 22;
  var ICONE = '<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="4.5" width="18" height="16.5" rx="2.5"/><path d="M3 9.5h18M8 2.5v4M16 2.5v4"/><path d="M8.5 14.5h.01M12 14.5h.01M15.5 14.5h.01M8.5 17.5h.01M12 17.5h.01"/></svg>';
  var STYLE = [
    ".rp-btn{display:inline-flex;align-items:center;justify-content:center;border:1px solid var(--accent,#e4572e);background:var(--accent-soft,#fbe3db);color:var(--accent,#e4572e);border-radius:7px;padding:3px 5px;cursor:pointer;line-height:0;vertical-align:middle}",
    ".rp-btn:hover,.rp-btn:focus-visible{background:var(--accent,#e4572e);color:#fff;outline:none}",
    "dialog.rp{border:1px solid var(--line,#e2e5ea);border-radius:14px;padding:18px;width:min(420px,calc(100vw - 32px));background:var(--panel,#fff);color:var(--ink,#15181d);font:14px/1.45 var(--sans,-apple-system,sans-serif)}",
    "dialog.rp::backdrop{background:rgba(0,0,0,.45)}",
    "dialog.rp h3{margin:0 0 4px;font-size:12px;text-transform:uppercase;letter-spacing:.08em;color:var(--muted,#6a717d)}",
    "dialog.rp .rp-t{font-weight:600;font-size:15px;margin-bottom:2px}",
    "dialog.rp .rp-a{font-size:12.5px;color:var(--muted,#6a717d);margin-bottom:12px}",
    "dialog.rp label{display:block;font-size:11.5px;color:var(--muted,#6a717d);margin:10px 0 3px}",
    "dialog.rp input{width:100%;box-sizing:border-box;padding:8px 10px;border:1px solid var(--line,#e2e5ea);border-radius:8px;background:var(--panel,#fff);color:var(--ink,#15181d);font:14px var(--sans,sans-serif)}",
    "dialog.rp input[type=date]{border-color:var(--accent,#e4572e);font-weight:600;color-scheme:light dark}",
    "dialog.rp .rp-g{font-size:12.5px;padding:7px 10px;border-radius:8px;margin-top:8px;background:var(--panel-2,#f0f2f5);color:var(--muted,#6a717d)}",
    "dialog.rp .rp-g.alerte{background:var(--warn-soft,#fff3d6);color:var(--warn,#9a6b00)}",
    "dialog.rp .rp-g.bloquant{background:var(--ko-soft,#fde7e7);color:var(--ko,#b33)}",
    "dialog.rp .rp-g.ok{background:var(--ok-soft,#e3f5ea);color:var(--ok,#1f9d55)}",
    "dialog.rp .rp-b{display:flex;gap:8px;justify-content:flex-end;margin-top:16px}",
    "dialog.rp .rp-b button{border-radius:9px;padding:8px 14px;font:600 13px var(--sans,sans-serif);cursor:pointer;border:1px solid var(--line,#e2e5ea);background:var(--panel-2,#f0f2f5);color:var(--ink,#15181d)}",
    "dialog.rp .rp-b button.go{background:var(--accent,#e4572e);border-color:var(--accent,#e4572e);color:#fff;margin:0}",
    "dialog.rp .rp-b button:disabled{opacity:.45;cursor:not-allowed}"
  ].join("\n");

  function el(tag, cls, txt) { var e = document.createElement(tag); if (cls) e.className = cls; if (txt != null) e.textContent = txt; return e; }
  function iso(d) { return d.getFullYear() + "-" + String(d.getMonth() + 1).padStart(2, "0") + "-" + String(d.getDate()).padStart(2, "0"); }
  function joli(s) { return new Date(s).toLocaleDateString("fr-FR", { weekday: "long", day: "numeric", month: "long" }); }
  async function appel(corps) {
    var r = await fetch("/api/replanifier", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(corps) });
    var d = await r.json();
    if (d.erreur) throw new Error(d.erreur);
    if ((d.version_api || 0) < VERSION_API_MIN) throw new Error("le serveur tourne sur une ancienne version du code. Arrête-le (Ctrl+C) et relance : python cockpit.py serve");
    return d;
  }

  var dlg = null;
  function preparer() {
    if (dlg) return dlg;
    var st = document.createElement("style"); st.textContent = STYLE; document.head.append(st);
    dlg = document.createElement("dialog"); dlg.className = "rp";
    dlg.innerHTML = '<h3>Replanifier</h3><div class="rp-t"></div><div class="rp-a"></div>' +
      '<label for="rp-date">Nouvelle date</label><input id="rp-date" type="date">' +
      '<div class="rp-gf"></div>' +
      '<label for="rp-motif">Pourquoi ? (optionnel, noté dans le journal des décisions)</label><input id="rp-motif" maxlength="300" placeholder="ex. contrainte perso">' +
      '<div class="rp-b"><button type="button" class="rp-annuler">Annuler</button><button type="button" class="go rp-ok" disabled>Replanifier</button></div>';
    document.body.append(dlg);
    dlg.querySelector(".rp-annuler").onclick = function () { dlg.close(); };
    return dlg;
  }

  /* opts (facultatif, proposition du coach) : {date, motif, entete, libelle, envoyer(date, motif) -> promesse du résultat} */
  function ouvrir(x, apres, opts) {
    opts = opts || {};
    var d = preparer();
    d.querySelector("h3").textContent = opts.entete || "Replanifier";
    var date = d.querySelector("#rp-date"), motif = d.querySelector("#rp-motif"), gf = d.querySelector(".rp-gf"), ok = d.querySelector(".rp-ok");
    var dansGarmin = x.statut === "envoyee";
    d.querySelector(".rp-t").textContent = x.titre;
    d.querySelector(".rp-a").textContent = "Prévue " + joli(x.date) + (dansGarmin ? " · déjà dans ton calendrier Garmin" : "");
    var auj = iso(new Date());
    date.min = auj;
    var dem = new Date(x.date); dem.setDate(dem.getDate() + 1);
    date.value = opts.date && opts.date >= auj ? opts.date : (iso(dem) < auj ? auj : iso(dem));
    var libelle = opts.libelle || "Replanifier";
    motif.value = opts.motif || ""; gf.innerHTML = ""; ok.disabled = true; ok.textContent = libelle;
    var minuteur = null, jeton = 0;
    function info(cls, txt) { var g = el("div", "rp-g " + (cls || ""), txt); gf.append(g); }
    function verifier() {
      clearTimeout(minuteur); ok.disabled = true;
      minuteur = setTimeout(async function () {
        var mon = ++jeton; gf.innerHTML = "";
        if (!date.value) return;
        try {
          var r = await appel({ id: x.id, date: date.value, confirmer: false });
          if (mon !== jeton) return;
          for (var i = 0; i < r.garde_fous.length; i++) {
            var g = r.garde_fous[i];
            info(g.niveau, (g.niveau === "alerte" ? "Attention : " : g.niveau === "bloquant" ? "Bloquant : " : "") + g.texte);
          }
          info("", (r.dans_garmin ? "Garmin : l'entrée de ton calendrier sera déplacée au " : "Pas encore dans Garmin : seule la date du plan change, au ") + joli(r.nouvelle) + ".");
          ok.disabled = r.garde_fous.some(function (g) { return g.niveau === "bloquant"; });
        } catch (e) { if (mon === jeton) info("bloquant", e.message); }
      }, 250);
    }
    date.oninput = verifier; date.onchange = verifier;
    ok.onclick = async function () {
      ok.disabled = true; ok.textContent = dansGarmin ? "Déplacement dans Garmin…" : "Enregistrement…";
      try {
        var r = opts.envoyer ? await opts.envoyer(date.value, motif.value)
                             : await appel({ id: x.id, date: date.value, confirmer: true, motif: motif.value });
        gf.innerHTML = "";
        var g = r.garmin, txt = "Replanifiée au " + joli(r.nouvelle) + ".";
        if (g) txt += g.verifiee ? " Calendrier Garmin à jour" + (g.poussee ? ", envoyée à la montre." : ".") : " Attention : non retrouvée dans le calendrier Garmin, vérifie dans Garmin Connect.";
        info(g && !g.verifiee ? "alerte" : "ok", txt);
        ok.textContent = "Fait";
        setTimeout(function () { d.close(); if (apres) apres(r); }, g && !g.verifiee ? 3500 : 1400);
      } catch (e) {
        gf.innerHTML = ""; info("bloquant", "Impossible : " + e.message);
        ok.textContent = libelle; ok.disabled = false;
      }
    };
    d.showModal();
    verifier();
    if (!opts.date) try { date.focus(); if (date.showPicker) date.showPicker(); } catch (e) { /* le calendrier s'ouvre au clic sur le champ */ }
  }

  /* x : {id, date, titre, statut, type_seance} ; apres : rappel une fois la séance déplacée */
  function bouton(x, apres) {
    preparer();
    var b = el("button", "rp-btn"); b.type = "button"; b.innerHTML = ICONE;
    b.title = "Replanifier cette séance"; b.setAttribute("aria-label", "Replanifier « " + x.titre + " »");
    b.onclick = function (e) { e.stopPropagation(); e.preventDefault(); ouvrir(x, apres); };
    return b;
  }
  /* séance qu'on peut déplacer : pas réalisée, pas une course (une séance manquée peut être reportée) */
  function deplacable(x) {
    return x && x.id != null && (x.statut === "prevue" || x.statut === "envoyee") && x.type_seance !== "course"
      && !x.activity_id && !x.realise;
  }
  window.Replanifier = { bouton: bouton, deplacable: deplacable, ouvrir: ouvrir };
})();
