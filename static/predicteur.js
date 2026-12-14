"use strict";
/* Prédicteur de course (source : Garmin, table predictions_course). Monté par plans.html (Constructeur de plan). */
window.Predicteur = (() => {
  const $ = (id) => document.getElementById(id);
  const el = (tag, attrs={}, txt) => { const e=document.createElementNS(tag==="svg"||["rect","line","text","polyline","circle","path"].includes(tag)?"http://www.w3.org/2000/svg":"http://www.w3.org/1999/xhtml", tag);
    for (const [k,v] of Object.entries(attrs)) e.setAttribute(k,v); if (txt!=null) e.textContent=txt; return e; };
  // ---- Prédicteur de course (source : Garmin, table predictions_course) ----
  const PRED_DIST = [
    {k:"t5k_s", nom:"5 km", km:5, forme:"cercle", c:"var(--s1)"},
    {k:"t10k_s", nom:"10 km", km:10, forme:"triangle", c:"var(--s2)"},
    {k:"semi_s", nom:"Semi", km:21.0975, forme:"carre", c:"var(--s3)"},
    {k:"marathon_s", nom:"Marathon", km:42.195, forme:"losange", c:"var(--s4)"}];
  let PRED = {actuel:null, serie:[]};
  let predPeriode = (() => { try { return localStorage.getItem("predp") || "28"; } catch(e){ return "28"; } })();
  let predDist = (() => { try { return localStorage.getItem("predd") || "tout"; } catch(e){ return "tout"; } })();
  const predSauve = (k, v) => { try { localStorage.setItem(k, v); } catch(e){} };
  const pad2 = (n) => String(n).padStart(2, "0");
  const fmtT = (s) => { s = Math.round(s); const h = Math.floor(s/3600), m = Math.floor(s%3600/60), x = s%60;
    return h ? `${h}:${pad2(m)}:${pad2(x)}` : `${m}:${pad2(x)}`; };
  const fmtA = (s) => { s = Math.round(s); return `${Math.floor(s/60)}:${pad2(s%60)}`; };
  const fmtDelta = (s) => s < 60 ? `${s} s` : `${Math.floor(s/60)} min ${pad2(s%60)} s`;
  const jourDate = (j) => new Date(j + "T12:00:00");
  const jourIso = (d) => `${d.getFullYear()}-${pad2(d.getMonth()+1)}-${pad2(d.getDate())}`;
  const jourMoins = (j, n) => { const d = jourDate(j); d.setDate(d.getDate() - n); return jourIso(d); };
  const jjmmaa = (j) => `${j.slice(8,10)}/${j.slice(5,7)}/${j.slice(2,4)}`;
  const hPred = (tag, cls, txt) => { const e = document.createElement(tag); if (cls) e.className = cls; if (txt != null) e.textContent = txt; return e; };

  function predMarque(forme, cx, cy, r, couleur, anneau){
    const a = anneau ? {stroke:"var(--panel)", "stroke-width":2} : {};
    if (forme === "cercle") return el("circle", {cx, cy, r, fill:couleur, ...a});
    const d = forme === "triangle" ? `M${cx} ${cy-r}L${cx+r} ${cy+r*0.8}L${cx-r} ${cy+r*0.8}Z`
            : forme === "carre" ? `M${cx-r*0.85} ${cy-r*0.85}H${cx+r*0.85}V${cy+r*0.85}H${cx-r*0.85}Z`
            : `M${cx} ${cy-r*1.1}L${cx+r*1.1} ${cy}L${cx} ${cy+r*1.1}L${cx-r*1.1} ${cy}Z`;
    return el("path", {d, fill:couleur, ...a});
  }
  function predIcone(d){
    const s = el("svg", {width:12, height:12, viewBox:"0 0 12 12", "aria-hidden":"true"});
    s.append(predMarque(d.forme, 6, 6, 5, d.c, false)); return s;
  }

  function predVueActuel(corps){
    const der = PRED.actuel, ref = jourMoins(der.jour, 28);
    const avant = [...PRED.serie].reverse().find((p) => p.jour <= ref);
    const g = hPred("div", "pred-grille");
    for (const d of PRED_DIST){
      const t = der[d.k], t0 = avant ? avant[d.k] : null;
      const tu = hPred("div", "pred-tuile");
      const l = hPred("div", "l"); l.append(predIcone(d), document.createTextNode(d.nom));
      tu.append(l, hPred("div", "v", t ? fmtT(t) : "–"), hPred("div", "a", t ? `${fmtA(t / d.km)} /km` : ""));
      let txt = "Pas de point il y a 4 semaines";
      if (t && t0){
        const diff = t - t0;
        txt = Math.abs(diff) < 3 ? "Stable depuis 4 semaines"
            : `${fmtDelta(Math.abs(diff))} ${diff < 0 ? "plus rapide" : "plus lent"} qu'il y a 4 semaines`;
      }
      tu.append(hPred("div", "d", txt)); g.append(tu);
    }
    corps.append(g);
    $("pred-note").textContent = `Prédictions Garmin du ${jjmmaa(der.jour)}, calculées par Garmin et non par Cockpit.`;
  }

  function predVueCourbes(corps, jours){
    const der = PRED.actuel.jour, debut = jourMoins(der, jours);
    const pts = PRED.serie.filter((p) => p.jour >= debut);
    const actives = predDist === "tout" ? PRED_DIST : PRED_DIST.filter((d) => d.k === predDist);
    const allure = (p, d) => p[d.k] ? p[d.k] / d.km : null;
    const vals = actives.flatMap((d) => pts.map((p) => allure(p, d))).filter((v) => v != null);
    if (pts.length < 2 || !vals.length){
      corps.append(hPred("div", "pred-vide", "Pas assez de points sur cette période."));
      $("pred-note").textContent = ""; return;
    }
    // filtre : une distance à la fois, ou toutes
    const chips = hPred("div", "pred-chips");
    const puce = (cle, libelle, d) => {
      const b = hPred("button", predDist === cle ? "on" : ""); b.type = "button";
      if (d) b.append(predIcone(d));
      b.append(document.createTextNode(libelle));
      b.onclick = () => { predDist = cle; predSauve("predd", cle); rendrePredictions(); };
      return b;
    };
    chips.append(puce("tout", "Toutes", null));
    PRED_DIST.forEach((d) => chips.append(puce(d.k, d.nom, d)));
    corps.append(chips);

    const W = 720, H = 230, pl = 46, pr = 158, pt = 14, pb = 26;
    const t0 = jourDate(pts[0].jour).getTime(), t1 = jourDate(pts[pts.length-1].jour).getTime();
    const x = (j) => pl + (jourDate(j).getTime() - t0) / ((t1 - t0) || 1) * (W - pl - pr);
    let lo = Math.min(...vals), hi = Math.max(...vals);
    const marge = (hi - lo) * 0.12 || 6; lo -= marge; hi += marge;
    const y = (v) => pt + (v - lo) / (hi - lo) * (H - pt - pb);       // plus rapide = plus haut
    const pas = [5, 10, 15, 30, 60, 120].find((q) => (hi - lo) / q <= 5) || 120;

    const zone = hPred("div", "pred-zone"); zone.tabIndex = 0;
    zone.setAttribute("aria-label", "Courbes d'allure prédite par Garmin. Flèches gauche et droite pour parcourir les jours.");
    const svg = el("svg", {viewBox:`0 0 ${W} ${H}`, width:"100%", role:"img", style:"touch-action:pan-y;display:block"});
    for (let v = Math.ceil(lo / pas) * pas; v <= hi; v += pas){
      svg.append(el("line", {x1:pl, x2:W-pr, y1:y(v), y2:y(v), stroke:"var(--line)", "stroke-width":1}));
      svg.append(el("text", {x:pl-6, y:y(v)+3.5, "text-anchor":"end"}, fmtA(v)));
    }
    for (let i = 0; i <= 4; i++){
      const dt = new Date(t0 + (t1 - t0) * i / 4);
      const lab = jours <= 60 ? `${pad2(dt.getDate())}/${pad2(dt.getMonth()+1)}` : `${MOIS[dt.getMonth()]} ${String(dt.getFullYear()).slice(2)}`;
      svg.append(el("text", {x:pl + (W-pl-pr) * i / 4, y:H-8, "text-anchor": i === 0 ? "start" : i === 4 ? "end" : "middle"}, lab));
    }
    for (const d of actives){
      const ligne = pts.filter((p) => p[d.k]).map((p) => `${x(p.jour).toFixed(1)},${y(allure(p, d)).toFixed(1)}`).join(" ");
      svg.append(el("polyline", {points:ligne, fill:"none", stroke:d.c, "stroke-width":2, "stroke-linejoin":"round", "stroke-linecap":"round"}));
    }
    // repère de fin + étiquette directe (décalée si deux étiquettes se touchent)
    const fins = actives.map((d) => { const p = [...pts].reverse().find((q) => q[d.k]); return p ? {d, p, ly:y(allure(p, d))} : null; })
      .filter(Boolean).sort((a, b) => a.ly - b.ly);
    let prec = -99;
    for (const f of fins){
      svg.append(predMarque(f.d.forme, x(f.p.jour), f.ly, 5, f.d.c, true));
      const ty = Math.max(f.ly, prec + 13); prec = ty;
      svg.append(el("text", {x:x(f.p.jour) + 11, y:ty + 3.5, style:"fill:var(--ink)"}, `${f.d.nom} ${fmtA(allure(f.p, f.d))} · ${fmtT(f.p[f.d.k])}`));
    }
    // survol : réticule vertical sur le jour le plus proche, une seule infobulle pour toutes les séries
    const vline = el("line", {y1:pt, y2:H-pb, stroke:"var(--muted)", "stroke-width":1, visibility:"hidden"});
    const points = actives.map((d) => { const c = el("circle", {r:4, fill:d.c, stroke:"var(--panel)", "stroke-width":2, visibility:"hidden"}); return c; });
    svg.append(vline, ...points);
    const tip = hPred("div", "pred-tip");
    const cache = () => { vline.setAttribute("visibility", "hidden"); points.forEach((c) => c.setAttribute("visibility", "hidden")); tip.style.display = "none"; };
    let idx = pts.length - 1;
    const montre = (i) => {
      idx = Math.max(0, Math.min(pts.length - 1, i)); const p = pts[idx], px = x(p.jour);
      vline.setAttribute("x1", px); vline.setAttribute("x2", px); vline.setAttribute("visibility", "visible");
      actives.forEach((d, k) => { const a = allure(p, d);
        if (a == null){ points[k].setAttribute("visibility", "hidden"); return; }
        points[k].setAttribute("cx", px); points[k].setAttribute("cy", y(a)); points[k].setAttribute("visibility", "visible"); });
      tip.replaceChildren(hPred("div", "j", jjmmaa(p.jour)));
      for (const d of actives){
        const r = hPred("div", "r"); const k = el("svg", {width:14, height:6, viewBox:"0 0 14 6", "aria-hidden":"true"});
        k.append(el("line", {x1:0, x2:14, y1:3, y2:3, stroke:d.c, "stroke-width":2}));
        r.append(k, document.createTextNode(d.nom), hPred("b", "", p[d.k] ? `${fmtT(p[d.k])} · ${fmtA(allure(p, d))}/km` : "–"));
        tip.append(r);
      }
      const haut = px / W > 0.6;
      tip.style.left = `${(px / W * 100).toFixed(1)}%`;
      tip.style.transform = haut ? "translateX(calc(-100% - 12px))" : "translateX(12px)";
      tip.style.display = "block";
    };
    const hit = el("rect", {x:pl, y:pt, width:W-pl-pr, height:H-pt-pb, fill:"transparent", style:"cursor:crosshair"});
    hit.addEventListener("pointermove", (e) => {
      const r = svg.getBoundingClientRect(), ux = (e.clientX - r.left) / r.width * W;
      const tx = t0 + (ux - pl) / (W - pl - pr) * (t1 - t0);
      let best = 0, bd = Infinity;
      pts.forEach((p, i) => { const dd = Math.abs(jourDate(p.jour).getTime() - tx); if (dd < bd){ bd = dd; best = i; } });
      montre(best);
    });
    hit.addEventListener("pointerleave", cache);
    svg.append(hit);
    zone.addEventListener("focus", () => montre(pts.length - 1));
    zone.addEventListener("blur", cache);
    zone.addEventListener("keydown", (e) => {
      if (e.key === "ArrowLeft"){ e.preventDefault(); montre(idx - 1); }
      else if (e.key === "ArrowRight"){ e.preventDefault(); montre(idx + 1); }
      else if (e.key === "Escape") cache();
    });
    zone.append(svg, tip); corps.append(zone);

    // tableau de valeurs (les valeurs restent lisibles sans survol, et en mode clair où aqua et jaune contrastent peu)
    const det = hPred("details", "det"); det.append(hPred("summary", "", "Valeurs en tableau"));
    const sc = hPred("div", "scroll"), tb = hPred("table", "tbl"), th = hPred("tr");
    th.append(hPred("th", "", "Date"), ...actives.map((d) => hPred("th", "", d.nom)));
    tb.append(hPred("thead")); tb.firstChild.append(th);
    const corpsT = hPred("tbody"); const pasT = Math.ceil(pts.length / 30);
    pts.forEach((p, i) => {
      if (i % pasT && i !== pts.length - 1) return;
      const tr = hPred("tr"); tr.append(hPred("td", "", jjmmaa(p.jour)),
        ...actives.map((d) => hPred("td", "", p[d.k] ? `${fmtT(p[d.k])} · ${fmtA(allure(p, d))}/km` : "–")));
      corpsT.append(tr);
    });
    tb.append(corpsT); sc.append(tb); det.append(sc); corps.append(det);
    $("pred-note").textContent = `Du ${jjmmaa(pts[0].jour)} au ${jjmmaa(der)} : allure prédite par Garmin pour chaque distance (plus rapide en haut).`;
  }

  function rendrePredictions(){
    const corps = $("pred-corps"); corps.replaceChildren();
    for (const b of $("pred-seg").children) b.classList.toggle("on", b.dataset.p === predPeriode);
    if (!PRED.actuel){
      corps.append(hPred("div", "pred-vide", "Pas encore de prédictions. Elles arrivent avec la synchro Garmin (⟳ Synchroniser)."));
      $("pred-note").textContent = ""; return;
    }
    if (predPeriode === "0") predVueActuel(corps); else predVueCourbes(corps, +predPeriode);
  }
  async function chargerPredictions(){
    try {
      const d = await (await fetch("/api/predictions", {cache:"no-store"})).json();
      if (d.erreur) throw new Error(d.erreur);
      PRED = d;
    } catch(e){
      PRED = {actuel:null, serie:[]};
      $("pred-corps").replaceChildren(hPred("div", "pred-vide", "Prédictions indisponibles : " + e.message)); return;
    }
    rendrePredictions();
  }
  function monter(){
    for (const b of $("pred-seg").children) b.onclick = () => { predPeriode = b.dataset.p; predSauve("predp", predPeriode); rendrePredictions(); };
    return chargerPredictions();
  }
  return { monter, recharger: chargerPredictions };
})();
