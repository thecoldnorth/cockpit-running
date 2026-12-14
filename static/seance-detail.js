/* Détail d'une séance prévue : fenêtre de lecture « macro » (échauffement / corps de séance / retour au calme),
   même présentation que la page mobile. Utilisé par l'Accueil (Prochaines séances) et Entraînement (grille des semaines).
   x : {titre, date, duree_prevue_s, distance_prevue_m, vma, but, etapes, type_seance}. Lecture seule : rien n'est modifié. */
(function () {
  "use strict";
  var STYLE = [
    ".sd-clic{cursor:pointer}",
    ".sd-clic:hover{border-color:var(--accent,#e4572e)}",
    ".sd-clic:focus-visible{outline:2px solid var(--accent,#e4572e);outline-offset:2px}",
    "dialog.sd{border:1px solid var(--line,#e2e5ea);border-radius:14px;padding:0;width:min(560px,calc(100vw - 32px));background:var(--panel,#fff);color:var(--ink,#15181d);font:14px/1.45 var(--sans,sans-serif)}",
    "dialog.sd::backdrop{background:rgba(0,0,0,.45)}",
    "dialog.sd .sd-in{padding:18px 20px 20px;overflow:auto;max-height:min(86vh,720px)}",
    "dialog.sd .sd-tete{display:flex;align-items:flex-start;gap:10px}",
    "dialog.sd .sd-tete h3{margin:0;font-size:17px;flex:1}",
    "dialog.sd .sd-x{border:0;background:var(--panel-2,#f0f2f5);color:var(--ink,#15181d);width:32px;height:32px;border-radius:50%;font-size:18px;line-height:1;cursor:pointer;flex:none}",
    "dialog.sd .sd-meta{display:flex;flex-wrap:wrap;gap:6px;margin:8px 0 10px}",
    "dialog.sd .sd-tag{font-size:12px;padding:3px 9px;border-radius:999px;background:var(--panel-2,#f0f2f5);color:var(--muted,#6a717d)}",
    "dialog.sd .sd-tag.b{background:var(--accent-soft,#fbe3db);color:var(--accent,#e4572e);font-weight:600}",
    "dialog.sd .sd-but{font-size:13.5px;color:var(--muted,#6a717d);margin:0 0 12px}",
    "dialog.sd .sd-vide{color:var(--muted,#6a717d);font-size:13px;padding:6px 0}",
    ".sd-ph{border-left:4px solid var(--line,#e2e5ea);background:var(--panel-2,#f0f2f5);border-radius:10px;padding:9px 12px;margin-bottom:8px}",
    ".sd-ph.chauffe{border-left-color:var(--blue,#3b82f6)}.sd-ph.corps{border-left-color:var(--accent,#e4572e)}.sd-ph.rac{border-left-color:var(--ok,#1f9d55)}",
    ".sd-ph .lb{font-size:11px;text-transform:uppercase;letter-spacing:.08em;font-weight:700;color:var(--muted,#6a717d);margin-bottom:3px}",
    ".sd-ph .l{font-size:14px;padding:2px 0}.sd-ph .l b{font-family:var(--mono,monospace);font-weight:600}",
    ".sd-ph .sous{margin-left:14px;border-left:2px dashed var(--line,#e2e5ea);padding-left:10px}",
    ".sd-ph .r{color:var(--muted,#6a717d);font-size:13px}",
    ".sd-resume{margin-top:4px}",
    ".sd-resume .sd-ph{border-left-width:3px;border-radius:6px;padding:5px 8px;margin-bottom:5px}",
    ".sd-resume .sd-ph .lb{font-size:10px;margin-bottom:1px}",
    ".sd-resume .sd-ph .l{font-size:12px;padding:1px 0}",
    "dialog.sd .sd-fait{border:1px solid var(--ok,#1f9d55);border-radius:10px;padding:10px 12px;margin-bottom:10px}",
    "dialog.sd .sd-fait .lb{font-size:11px;text-transform:uppercase;letter-spacing:.08em;font-weight:700;color:var(--ok,#1f9d55);margin-bottom:6px}",
    "dialog.sd .sd-stats{display:grid;grid-template-columns:repeat(3,1fr);gap:8px}",
    "dialog.sd .sd-st{background:var(--panel-2,#f0f2f5);border-radius:8px;padding:7px 10px}",
    "dialog.sd .sd-st .k{display:block;font-size:11px;color:var(--muted,#6a717d);margin-bottom:2px}",
    "dialog.sd .sd-st b{font-family:var(--mono,monospace);font-size:15px;font-weight:600}",
    "dialog.sd .sd-lien{display:inline-block;margin-top:8px;font-size:12.5px;color:var(--accent,#e4572e);text-decoration:none;font-weight:600}",
    "dialog.sd .sd-lien:hover{text-decoration:underline}"
  ].join("\n");

  var dlg = null;
  function el(tag, cls, txt) { var e = document.createElement(tag); if (cls) e.className = cls; if (txt != null) e.textContent = txt; return e; }
  function pad(n) { return String(n).padStart(2, "0"); }
  function allure(s) { if (!s) return "–"; s = Math.round(s); return Math.floor(s / 60) + "'" + pad(s % 60); }
  function duree(s) { s = Math.round(s); if (s < 60) return s + "''"; var m = Math.floor(s / 60), x = s % 60; return x ? m + "'" + pad(x) : m + "'"; }
  function dist(m) { return m >= 1000 ? (m / 1000).toLocaleString("fr-FR", { maximumFractionDigits: 2 }) + " km" : Math.round(m) + " m"; }
  /* un chrono se tronque, comme sur la montre */
  function chrono(s) { s = Math.floor(s); var h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), x = s % 60; return h ? h + "h" + pad(m) + "'" + pad(x) : m + "'" + pad(x); }
  function quoi(e) { return e.duration_sec ? duree(e.duration_sec) : e.end_distance_m ? dist(e.end_distance_m) : "libre"; }
  function cible(e) { return e.pace_min_sec_km ? allure(e.pace_min_sec_km) + "-" + allure(e.pace_max_sec_km || e.pace_min_sec_km) + "/km" : ""; }

  function ligneEtape(e, entreBlocs) {
    var l = el("div", "l");
    if (e.type === "recovery") {
      l.classList.add("r");
      l.textContent = "récup " + quoi(e) + (cible(e) ? " à " + cible(e) : "") + (entreBlocs ? " entre les blocs" : "");
      return l;
    }
    l.append(el("b", null, quoi(e)));
    if (cible(e)) l.append(document.createTextNode(" à " + cible(e)));
    else if (e.type === "warmup" || e.type === "cooldown") l.append(el("span", "r", " sans cible"));
    if (e.pct) l.append(document.createTextNode(" (" + e.pct + " % VMA)"));
    return l;
  }
  function blocEtapes(etapes, dans, dansBloc) {
    etapes.forEach(function (e, k) {
      if (e.type !== "repeat") { dans.append(ligneEtape(e, dansBloc && k === etapes.length - 1)); return; }
      var f = e.etapes || [];
      /* forme courte « 8 × (30'' à x / récup 30'') » quand la répétition ne contient qu'un effort et sa récup */
      if (f.length <= 2 && f[0] && f[0].type !== "repeat" && (!f[1] || f[1].type === "recovery")) {
        var l = el("div", "l"); l.append(el("b", null, e.count + " × "));
        Array.prototype.slice.call(ligneEtape(f[0]).childNodes).forEach(function (n) { l.append(n); });
        if (f[1]) l.append(el("span", "r", " · récup " + quoi(f[1])));
        dans.append(l); return;
      }
      var t = el("div", "l"); t.append(el("b", null, e.count + " ×"), document.createTextNode(" le bloc :")); dans.append(t);
      var sous = el("div", "sous"); blocEtapes(f, sous, true); dans.append(sous);
    });
  }

  function phases(et) {
    var i = 0, j = et.length;
    while (i < j && et[i].type === "warmup") i++;
    while (j > i && et[j - 1].type === "cooldown") j--;
    return [["chauffe", "Échauffement", et.slice(0, i)], ["corps", "Corps de séance", et.slice(i, j)], ["rac", "Retour au calme", et.slice(j)]];
  }

  /* vue compacte des cartes : « 8 × 30/30 », « 3 × 2 km r2' », « 2 × 8 × 30/30 » ; le détail complet reste dans la fenêtre */
  function effortRecup(f) {
    if (!f || !f.length || f.length > 2) return null;
    var e = f[0], r = f[1];
    if (!e || e.type === "repeat" || e.type === "recovery") return null;
    if (r && r.type !== "recovery") return null;
    return { e: e, r: r };
  }
  function formeCourte(n, e, r) {
    if (r && e.duration_sec && e.duration_sec < 60 && r.duration_sec && r.duration_sec < 60) return n + " × " + Math.round(e.duration_sec) + "/" + Math.round(r.duration_sec);
    return n + " × " + quoi(e) + (r ? " r" + quoi(r) : "");
  }
  function sousLigne(e) { var c = cible(e); return c ? "à " + c + (e.pct ? " (" + e.pct + " % VMA)" : "") : ""; }
  function corpsCompact(part, ph) {
    part.forEach(function (e) {
      if (e.type !== "repeat") { ph.append(ligneEtape(e)); return; }
      var f = e.etapes || [], s = effortRecup(f), label = null;
      if (s) label = formeCourte(e.count, s.e, s.r);
      else if (f[0] && f[0].type === "repeat" && (f.length === 1 || (f.length === 2 && f[1].type === "recovery")) && (s = effortRecup(f[0].etapes))) label = e.count + " × " + formeCourte(f[0].count, s.e, s.r);
      if (label === null) { blocEtapes([e], ph); return; }
      var l = el("div", "l"); l.append(el("b", null, label)); ph.append(l);
      if (sousLigne(s.e)) ph.append(el("div", "l", sousLigne(s.e)));
    });
  }
  function resume(x) {
    var et = Array.isArray(x.etapes) ? x.etapes : [];
    if (!et.length) return null;
    preparer();
    var box = el("div", "sd-resume");
    phases(et).forEach(function (p) {
      if (!p[2].length) return;
      var ph = el("div", "sd-ph " + p[0]); ph.append(el("div", "lb", p[1]));
      if (p[0] === "corps") corpsCompact(p[2], ph); else blocEtapes(p[2], ph);
      box.append(ph);
    });
    return box;
  }

  function preparer() {
    if (dlg) return;
    var st = document.createElement("style"); st.textContent = STYLE; document.head.append(st);
    dlg = el("dialog", "sd"); dlg.setAttribute("aria-labelledby", "sd-titre");
    dlg.append(el("div", "sd-in"));
    dlg.addEventListener("click", function (ev) { if (ev.target === dlg) dlg.close(); });
    document.body.append(dlg);
  }

  function ouvrir(x) {
    preparer();
    var box = dlg.firstChild; box.textContent = "";
    var tete = el("div", "sd-tete"), h = el("h3", null, x.titre); h.id = "sd-titre";
    var fermer = el("button", "sd-x", "×"); fermer.type = "button"; fermer.setAttribute("aria-label", "Fermer");
    fermer.onclick = function () { dlg.close(); };
    tete.append(h, fermer); box.append(tete);

    var meta = el("div", "sd-meta");
    if (x.date) meta.append(el("span", "sd-tag", new Date(x.date + "T12:00:00").toLocaleDateString("fr-FR", { weekday: "long", day: "numeric", month: "long" })));
    if (x.duree_prevue_s) meta.append(el("span", "sd-tag", "≈ " + chrono(x.duree_prevue_s).replace(/'00$/, "'")));
    if (x.distance_prevue_m) meta.append(el("span", "sd-tag", "≈ " + (x.distance_prevue_m / 1000).toFixed(1).replace(".", ",") + " km"));
    if (x.vma) meta.append(el("span", "sd-tag b", "VMA " + String(x.vma).replace(".", ",")));
    box.append(meta);
    if (x.but) box.append(el("p", "sd-but", x.but));

    /* réalisé : la sortie du jour, quand elle existe */
    var r = x.realise;
    if (r && r.distance_m) {
      var fait = el("div", "sd-fait"), stats = el("div", "sd-stats");
      fait.append(el("div", "lb", "Réalisé"));
      [["Distance", (r.distance_m / 1000).toFixed(1).replace(".", ",") + " km"], ["Allure moyenne", allure(r.allure_moy_s_km) + "/km"], ["Durée totale", chrono(r.duree_s)]].forEach(function (c) {
        var t = el("div", "sd-st"); t.append(el("span", "k", c[0]), el("b", null, c[1])); stats.append(t);
      });
      fait.append(stats);
      if (r.activity_id) { var a = el("a", "sd-lien", "Voir la sortie →"); a.href = "/sortie.html?id=" + encodeURIComponent(r.activity_id); fait.append(a); }
      box.append(fait);
    }

    var et = Array.isArray(x.etapes) ? x.etapes : [];
    if (!et.length) {
      box.append(el("div", "sd-vide", x.type_seance === "course" ? "Course : pas de détail d'étapes." : "Détail des étapes indisponible pour cette séance."));
    } else {
      /* phases : échauffement en tête, retour au calme en queue, le reste = corps de séance */
      phases(et).forEach(function (p) {
        if (!p[2].length) return;
        var ph = el("div", "sd-ph " + p[0]); ph.append(el("div", "lb", p[1])); blocEtapes(p[2], ph); box.append(ph);
      });
    }
    if (typeof dlg.showModal === "function") dlg.showModal(); else dlg.setAttribute("open", "");
    fermer.focus();
  }

  /* rend une ligne ou une carte cliquable (souris et clavier) ; les boutons et liens qu'elle contient gardent leur action */
  function lier(node, x) {
    preparer();
    node.classList.add("sd-clic"); node.tabIndex = 0; node.setAttribute("role", "button"); node.title = "Voir le détail de la séance";
    node.addEventListener("click", function (e) { if (e.target.closest("a,button")) return; ouvrir(x); });
    node.addEventListener("keydown", function (e) { if ((e.key === "Enter" || e.key === " ") && e.target === node) { e.preventDefault(); ouvrir(x); } });
  }
  window.SeanceDetail = { ouvrir: ouvrir, lier: lier, resume: resume };
})();
