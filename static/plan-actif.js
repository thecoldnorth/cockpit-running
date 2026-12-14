/* Plan actif de l'Accueil : bandeau des plans, semaines, séances, injection vers Garmin.
   Monté par index.html dans #pa-bandeau / #pa-plans. Les autres éléments de la page restent hors de ce module. */
(function () {
  "use strict";
  const VERSION_API_ATTENDUE = 28;
  const $ = (id) => document.getElementById(id);
  const fmtAllure = (s) => { if(!s) return "–"; const t=Math.round(s); return `${Math.floor(t/60)}'${String(t%60).padStart(2,"0")}`; };
  const fmtDuree = (s) => { if(!s) return "–"; s=Math.round(s); const h=Math.floor(s/3600), m=Math.floor(s%3600/60); return h?`${h}h${String(m).padStart(2,"0")}`:`${m}'`; };
  const JOURS = {lun:"Lun",mar:"Mar",mer:"Mer",jeu:"Jeu",ven:"Ven",sam:"Sam",dim:"Dim"};
  const fmtDate = (iso, o) => new Date(iso).toLocaleDateString("fr-FR", o || {day:"2-digit", month:"2-digit"});
  const mk = (tag, cls, txt) => { const e=document.createElement(tag); if(cls) e.className=cls; if(txt!=null) e.textContent=txt; return e; };
  async function api(url, corps){
    const r = await fetch(url, corps ? {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(corps)} : {cache:"no-store"});
    const d = await r.json(); if (d.erreur) throw new Error(d.erreur);
    if ((d.version_api||0) < VERSION_API_ATTENDUE) throw new Error("le serveur tourne sur une ancienne version du code. Arrête-le (Ctrl+C) et relance : python cockpit.py serve");
    return d;
  }
  function erreur(e){ $("err").textContent = "Erreur : " + e.message; $("err").style.display = "block"; }
  let surChangement = null;
  let D = null, enCours = null, choisi = null;
const ETATS = {en_cours:["en cours","a"], a_venir:["à venir","b"], termine:["terminé","ok"], abandonne:["abandonné",""]};
  function bandeau(){
    const b=$("pa-bandeau"); b.innerHTML="";
    if (D.plans.length < 1) return;
    for (const p of D.plans.filter(p=>!p.archive)){
      const x=mk("button","pl"+(p.id===choisi?" on":""));
      x.append(mk("div","n",p.nom));
      x.append(mk("div","d",`${p.type_course} · ${p.lieu} · ${fmtDate(p.date_objectif,{day:"2-digit",month:"2-digit",year:"numeric"})}`));
      const e=ETATS[p.etat]||[p.etat,""]; const tg=mk("span","tag "+e[1], e[0] + (p.etat==="termine" && p.resultat ? ` · ${fmtDuree(p.resultat.duree_s)}` : p.etat!=="a_venir" ? ` · ${p.nb_realisees}/${p.nb_seances} séances` : ""));
      x.append(tg);
      x.onclick=()=>{ choisi=p.id; try { localStorage.setItem("plan", String(p.id)); } catch(e){} rendre(); };
      b.append(x);
    }
  }
  async function archiver(p, oui){
    try { await api("/api/plan-archiver", {plan_id:p.id, archiver:oui}); choisi = oui ? null : p.id; await recharger(); } catch(e){ erreur(e); }
  }
  function ligneSeance(x){
    const j = mk("div", "j" + (x.type_seance==="course" ? " course" : ""));
    if (window.SeanceDetail) SeanceDetail.lier(j, x);
    const d = mk("div","d"); d.append(mk("span",null,`${JOURS[x.jour]} ${fmtDate(x.date)}`));
    const st = (x.realise || x.statut==="realisee") ? ["réalisée","ok"] : x.statut==="envoyee" ? ["envoyée","ok"] : x.passee ? ["passée",""] : x.envoyable ? ["prévue","b"] : ["course","a"];
    const droite = mk("span"); droite.style.cssText = "display:inline-flex;gap:5px;align-items:center";
    droite.append(mk("span","tag "+st[1],st[0]));
    if (window.Replanifier && Replanifier.deplacable(x)) droite.append(Replanifier.bouton(x, recharger));
    d.append(droite); j.append(d);
    j.append(mk("div","ti",x.titre));
    const res = window.SeanceDetail && SeanceDetail.resume(x);
    if (res) j.append(res);
    else {
      for (const l of x.lignes.slice(0,6)) j.append(mk("div","li",("· ".repeat(l.niv)) + l.texte + (l.cible && l.cible!=="sans cible" ? " " + l.cible : "")));
      if (x.lignes.length>6) j.append(mk("div","li","…"));
      if (x.but) j.append(mk("div","but",x.but));
    }
    if (x.alerte_forme){ const a=mk("div","tag "+(x.alerte_forme.couleur==="rouge"?"ko":"warn"), `⚠ forme ${x.alerte_forme.couleur}`); a.title=x.alerte_forme.conseil; a.style.marginTop="6px"; j.append(a); }
    if (x.realise){ const r=mk("div","re"); const a=mk("a",null,`✓ ${(x.realise.distance_m/1000).toFixed(1).replace(".", ",")} km à ${fmtAllure(x.realise.allure_moy_s_km)}`); a.href="/sortie.html?id="+encodeURIComponent(x.realise.activity_id); r.append(a); j.append(r); }
    return j;
  }
  function rendre(){
    const box=$("pa-plans"); box.innerHTML="";
    if (!D.plans.length){ const c0=mk("div","card","Aucun plan pour l'instant. Crée le tien dans l'onglet "); const l0=mk("a",null,"Constructeur de plan"); l0.href="/plans.html#constructeur"; l0.style.color="var(--accent)"; c0.append(l0, document.createTextNode(" : course, date, niveau, jours disponibles.")); box.append(c0); return; }
    try { const v = parseInt(sessionStorage.getItem("plan_vue")); if (v){ sessionStorage.removeItem("plan_vue"); if (D.plans.some(p=>p.id===v)) choisi = v; } } catch(e){}
    if (!D.plans.some(p=>p.id===choisi)){
      const memo=(()=>{ try { return parseInt(localStorage.getItem("plan")); } catch(e){ return null; } })();
      const actifs=D.plans.filter(p=>!p.archive&&(p.etat==="en_cours"||p.etat==="a_venir")).sort((a,b)=>a.date_objectif<b.date_objectif?-1:1);
      choisi = D.plans.some(p=>p.id===memo&&!p.archive) ? memo : (actifs[0]||D.plans.find(p=>!p.archive)||D.plans[0]).id;
    }
    bandeau();
    for (const p of D.plans.filter(x=>x.id===choisi)){
      const c=mk("section","card"); const o=mk("div","obj");
      const g=mk("div"); g.append(mk("div","big",p.nom)); g.append(mk("div","sub",`${p.type_course} · ${p.lieu} · ${fmtDate(p.date_objectif,{weekday:"long",day:"numeric",month:"long",year:"numeric"})}`));
      if (p.archive) g.append(mk("span","tag","archivé"));
      if (p.archivable || p.desarchivable){
        const ba=mk("button","ba", p.desarchivable ? "Sortir de l'archive" : "Archiver ce plan");
        ba.onclick=()=>archiver(p, !p.desarchivable); g.append(ba);
      }
      o.append(g);
      const k=mk("div","kpis");
      for (const [l,v] of [["J-", p.jours_restants], ["Chrono cible", fmtDuree(p.chrono_cible_s).replace("'","'00")], ["Allure", fmtAllure(p.allure_cible_s_km)+"/km"]]){
        const x=mk("div","kpi"); x.append(mk("div","l",l)); x.append(mk("div","v",String(v))); k.append(x); }
      let secCur=null; // section de la semaine en cours, renseignée dans la boucle des semaines ci-dessous
      const sc=p.semaines.find(w=>w.en_cours);
      if (sc){
        const bt=mk("button","kpi"); bt.type="button"; bt.title="Aller directement à la semaine en cours";
        bt.append(mk("div","l","Semaine en cours"), mk("div","v",`S${sc.num} ↓`));
        bt.onclick=()=>{ if (secCur) secCur.scrollIntoView({behavior: window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth", block:"start"}); };
        k.append(bt);
      }
      o.append(k); c.append(o);
      if (p.notes) c.append(mk("div","muted",p.notes));
      box.append(c);
      for (const w of p.semaines){
        const s=mk("section","card sem"+(w.en_cours?" cur":""));
        if (w.en_cours) secCur=s;
        const h=mk("div","sem-h");
        h.append(mk("span","t",`S${w.num} · ${w.titre}`));
        h.append(mk("span","tag",`${fmtDate(w.lundi)} → ${fmtDate(w.dimanche)}`));
        h.append(mk("span","tag",`~${w.km_estimes} km prévus`));
        if (w.commencee){
          const ecart = w.km_estimes ? w.km_realises / w.km_estimes : null;
          h.append(mk("span", "tag " + (ecart == null ? "" : ecart >= 0.9 ? "ok" : ecart >= 0.7 ? "warn" : "ko"),
            `${String(w.km_realises).replace(".", ",")} km courus · ${w.nb_sorties} sortie${w.nb_sorties > 1 ? "s" : ""}`));
          if (w.nb_passees) h.append(mk("span", "tag " + (w.nb_faites === w.nb_passees ? "ok" : "warn"),
            `${w.nb_faites}/${w.nb_passees} séance${w.nb_passees > 1 ? "s" : ""} faite${w.nb_faites > 1 ? "s" : ""}`));
        }
        if (w.en_cours) h.append(mk("span","tag a","semaine en cours"));
        const b=mk("button","go", w.num===p.semaine_a_injecter ? "Injecter la semaine suivante" : "Injecter cette semaine");
        b.disabled = !w.nb_a_envoyer; if (!w.nb_a_envoyer) b.textContent = "Rien à envoyer";
        b.onclick=()=>ouvrir(p, w); h.append(b);
        h.append(mk("div","o",w.objectif)); s.append(h);
        const grille=mk("div","jours");
        const lundi=new Date(w.lundi);
        for (let i=0;i<7;i++){
          const dt=new Date(lundi); dt.setDate(lundi.getDate()+i); const iso=`${dt.getFullYear()}-${String(dt.getMonth()+1).padStart(2,"0")}-${String(dt.getDate()).padStart(2,"0")}`;
          const x=w.seances.find(z=>z.date===iso);
          if (x) grille.append(ligneSeance(x));
          else { const v=mk("div","j vide"); const d=mk("div","d"); d.append(mk("span",null,`${["Lun","Mar","Mer","Jeu","Ven","Sam","Dim"][i]} ${fmtDate(iso)}`)); v.append(d); v.append(mk("div","ti","Repos")); grille.append(v); }
        }
        s.append(grille); box.append(s);
      }
    }
  }
  async function ouvrir(p, w){
    try {
      const d = await api("/api/injecter", {plan_id:p.id, semaine:w.num, confirmer:false});
      enCours = {p, w};
      $("pa-m-titre").textContent = `S${w.num} · ${w.titre} : ${d.seances.length} séance(s) vers Garmin`;
      const c=$("pa-m-corps"); c.innerHTML="";
      for (const x of d.seances){
        const a=mk("div","ap"); a.append(mk("div","t",`${fmtDate(x.date,{weekday:"short",day:"2-digit",month:"2-digit"})} · ${x.titre} · ~${fmtDuree(x.duree_s)}`));
        for (const l of x.lignes) a.append(mk("div","li",("   ".repeat(l.niv)) + l.texte + (l.cible ? "  [" + l.cible + "]" : "")));
        for (const g of x.garde_fous) a.append(mk("div","gf "+g.niveau,(g.niveau==="alerte"?"Attention : ":g.niveau==="bloquant"?"Bloquant : ":"")+g.texte));
        c.append(a);
      }
      $("pa-m-ok").disabled=false; $("pa-m-ok").textContent="Confirmer l'envoi vers Garmin";
      $("pa-modal").style.display="flex";
    } catch(e){ erreur(e); }
  }
  $("pa-m-annuler").onclick=()=>{ $("pa-modal").style.display="none"; };
  $("pa-m-ok").onclick=async()=>{
    const {p, w} = enCours; $("pa-m-ok").disabled=true; $("pa-m-ok").textContent="Envoi en cours…";
    try {
      const d = await api("/api/injecter", {plan_id:p.id, semaine:w.num, confirmer:true});
      const ok = d.envoyees.filter(x=>x.ok).length, ko = d.envoyees.filter(x=>!x.ok);
      const c=$("pa-m-corps"); const r=mk("div","gf "+(ko.length?"alerte":"info"), `${ok} séance(s) envoyée(s) et programmée(s) dans Garmin.` + (ko.length ? ` Échec : ${ko.map(x=>x.erreur).join(" ; ")}` : ""));
      c.prepend(r); $("pa-m-ok").textContent="Terminé";
      D = await api("/api/plans"); rendre(); if (surChangement) surChangement();
    } catch(e){ $("pa-modal").style.display="none"; erreur(e); }
  };
  async function recharger(){ try { D = await api("/api/plans"); rendre(); if (surChangement) surChangement(); } catch(e){ erreur(e); } }
  async function charger(){ try { D = await api("/api/plans"); rendre(); } catch(e){ erreur(e); } }
  window.PlanActif = { monter: function (opts) { surChangement = (opts && opts.surChangement) || null; return charger(); }, recharger: charger };
})();
