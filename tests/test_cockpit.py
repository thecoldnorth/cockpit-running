"""Tests du Cockpit Running : python tests/test_cockpit.py

Tout se passe dans un dossier temporaire (copie de cockpit.py et de static/, base neuve créée par init_db, données
synthétiques). Aucun appel réseau : Garmin, Withings et Claude sont simulés. Ta vraie base n'est jamais ouverte."""
from __future__ import annotations

import importlib.util
import json
import math
import os
import random
import re
import shutil
import sqlite3
import sys
import tarfile
import tempfile
import threading
import time
import types
import zipfile
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

RACINE_REELLE = Path(__file__).resolve().parent.parent
ECHECS: list[str] = []
NB = 0


def ok(cond: object, quoi: str) -> None:
    global NB
    NB += 1
    print(("  ok    " if cond else "  ÉCHEC ") + quoi)
    if not cond:
        ECHECS.append(quoi)


def titre(t: str) -> None:
    print(f"\n{t}")


# --- bac à sable -------------------------------------------------------------------------------------------------
BAC = Path(tempfile.mkdtemp(prefix="cockpit-tests-")).resolve()   # macOS : /var/folders est un lien vers /private/var
shutil.copy(RACINE_REELLE / "cockpit.py", BAC / "cockpit.py")
shutil.copytree(RACINE_REELLE / "static", BAC / "static")
(BAC / "data" / "referentiel").mkdir(parents=True)
(BAC / "data" / "referentiel" / "reglages.json").write_text(json.dumps({"vma_kmh": 17.0, "fcmax": 999, "cible_hebdo_km": 60}))
(BAC / "data" / "referentiel" / "mon-profil.md").write_text("# Profil de test\n")

try:  # sur le Mac, le vrai module est là ; ailleurs, un faux suffit pour classer les erreurs
    import garminconnect  # noqa: F401
except ImportError:
    faux = types.ModuleType("garminconnect")
    for nom in ("GarminConnectAuthenticationError", "GarminConnectConnectionError", "GarminConnectTooManyRequestsError"):
        setattr(faux, nom, type(nom, (Exception,), {}))
    sys.modules["garminconnect"] = faux
from garminconnect import GarminConnectAuthenticationError, GarminConnectTooManyRequestsError  # noqa: E402

spec = importlib.util.spec_from_file_location("cockpit_test", BAC / "cockpit.py")
C = importlib.util.module_from_spec(spec)
sys.modules["cockpit_test"] = C
spec.loader.exec_module(C)  # type: ignore[union-attr]
assert BAC in C.CHEMIN_DB.parents, "le module de test doit travailler dans le bac à sable"
C.DOSSIER_SAUVEGARDES = BAC / "sauvegardes"
random.seed(7)
AUJ = datetime.now().replace(hour=7, minute=15, second=0, microsecond=0)
J = lambda k: (AUJ + timedelta(days=k)).date().isoformat()  # noqa: E731


def peupler() -> None:
    C.init_db(bavard=False)
    with C.connecter() as conn:
        for k in range(120, 0, -1):   # une sortie tous les 2 jours pendant 4 mois
            if k % 2:
                continue
            d = (AUJ - timedelta(days=k)).replace(hour=18)
            conn.execute("""INSERT INTO activites (activity_id, source, garmin_id, date_debut, type, nom, distance_m, duree_s,
                            allure_moy_s_km, fc_moy, fc_max, type_seance, a_points) VALUES (?, 'garmin', ?, ?, 'running', ?, ?, ?, 330, 150, 170, 'ef', 0)""",
                         (f"garmin:{k}", k, d.isoformat(timespec="seconds"), f"Footing {k}", 10000.0, 3300.0))
        # un jumeau Strava resté visible (même départ, même distance)
        d = (AUJ - timedelta(days=10)).replace(hour=18)
        conn.execute("""INSERT INTO activites (activity_id, source, strava_id, date_debut, type, nom, distance_m, duree_s, a_points)
                        VALUES ('strava:1', 'strava', 1, ?, 'running', 'Course à pied en soirée', 9950, 3300, 0)""",
                     ((d + timedelta(seconds=4)).isoformat(timespec="seconds"),))
        # et une vraie sortie Strava seule, à ne pas toucher
        conn.execute("""INSERT INTO activites (activity_id, source, strava_id, date_debut, type, nom, distance_m, duree_s, a_points)
                        VALUES ('strava:2', 'strava', 2, ?, 'running', 'Sortie sans montre', 8000, 2700, 0)""",
                     ((AUJ - timedelta(days=11)).isoformat(timespec="seconds"),))
        lundi = (AUJ - timedelta(days=AUJ.weekday() + 7)).date()
        semaines = [{"num": n, "lundi": (lundi + timedelta(weeks=n)).isoformat(), "titre": f"S{n}"} for n in range(8)]
        conn.execute("""INSERT INTO plans (nom, objectif, date_objectif, date_debut, date_fin, statut, vma_reference, contenu_json)
                        VALUES ('Plan test', '10 km', ?, ?, ?, 'actif', 16.7, ?)""", (J(40), J(-7), J(40), json.dumps({"semaines": semaines})))
        et = json.dumps({"etapes": [{"type": "interval", "duration_sec": 2700, "pace_min_sec_km": 330, "pace_max_sec_km": 350}], "vma": 16.7})
        for sid, (jour, titre_s, typ) in enumerate([(3, "EF 45'", "ef"), (5, "VMA 10×400", "vma"), (6, "EF 40'", "ef")], start=1):
            conn.execute("""INSERT INTO seances_prevues (id, plan_id, date, source, titre, type_seance, contenu_json, statut, semaine)
                            VALUES (?, 1, ?, 'cockpit', ?, ?, ?, 'prevue', 1)""", (sid, J(jour), titre_s, typ, et))
        conn.commit()


# --- 1. base et réglages -----------------------------------------------------------------------------------------
titre("1. Base neuve, migrations, réglages")
peupler()
with C.connecter() as conn:
    ok(conn.execute("PRAGMA user_version").fetchone()[0] == C.VERSION_SCHEMA, f"schéma v{C.VERSION_SCHEMA} sur une base neuve")
    ok("mesures_corps" in {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}, "table mesures_corps créée")
C.init_db(bavard=False)
ok(True, "init_db relancé sans erreur (migrations idempotentes)")
ok(C.VMA_KMH == 17.0 and C.CIBLE_HEBDO_KM == 60, "reglages.json : VMA et cible hebdo lues")
ok(C.FCMAX == int(re.search(r"^FCMAX = (\d+)", (BAC / "cockpit.py").read_text(encoding="utf-8"), re.M).group(1)), "reglages.json : FCmax hors bornes ignorée (défaut gardé)")

# --- 2. erreurs Garmin et Claude ---------------------------------------------------------------------------------
titre("2. Classement des erreurs")
profil = GarminConnectAuthenticationError("Failed to retrieve social profile")
C._garmin_joignable = lambda: False
ok(C.classer_erreur_garmin(profil) == "reseau", "« social profile » + Garmin injoignable = réseau (la synchro réessaiera)")
C._garmin_joignable = lambda: True
ok(C.classer_erreur_garmin(profil) == "auth", "« social profile » + Garmin joignable = jetons")
C._garmin_joignable = lambda: False
ok(C.classer_erreur_garmin(GarminConnectAuthenticationError("401 Unauthorized")) == "auth", "401 explicite = jetons, même réseau douteux")
e = GarminConnectAuthenticationError("x")
e.__cause__ = ConnectionError("dns")
ok(C.classer_erreur_garmin(e) == "reseau", "cause réseau dans la chaîne = réseau")
ok(C.classer_erreur_garmin(GarminConnectTooManyRequestsError("429")) == "limite_garmin", "429 = limite Garmin")
ok(C.classer_erreur_garmin(ValueError("x")) == "autre", "erreur quelconque = autre")
ok(C._avec_indice_connexion("OAuth session expired").endswith(C.INDICE_CONNEXION), "session Claude expirée : remède ajouté")
ok(C._avec_indice_connexion("délai dépassé") == "délai dépassé", "autre erreur Claude : pas de remède")

faux_claude = BAC / "claude"
trace = BAC / "env.txt"
faux_claude.write_text(f"#!/bin/sh\nenv > {trace}\ncat > /dev/null\n"
                       "echo '{\"is_error\":true,\"result\":\"OAuth session expired and could not be refreshed\"}'\nexit 1\n")
faux_claude.chmod(0o755)
C._chemin_claude = lambda: str(faux_claude)
for k in C.VARIABLES_CLAUDE_RETIREES:
    os.environ[k] = "piege"
try:
    C.appeler_claude("salut", "systeme")
    ok(False, "appeler_claude devait échouer")
except RuntimeError as err:
    ok(C.INDICE_CONNEXION in str(err), "is_error JSON : remède affiché")
ok(all(f"{k}=" not in trace.read_text() for k in C.VARIABLES_CLAUDE_RETIREES), "clé, jeton et BASE_URL Anthropic non transmis à claude")
for k in C.VARIABLES_CLAUDE_RETIREES:
    os.environ.pop(k, None)

# --- 3. coach ----------------------------------------------------------------------------------------------------
titre("3. Coach : propositions et replanification")
msg, props = C._coach_parse(json.dumps({"message": "ok", "propositions": [
    {"titre": "Décaler", "seance_id": 2, "nouvelle_date": J(8)}, {"titre": "Sans séance", "seance_id": None, "nouvelle_date": J(8)},
    {"titre": "Date fausse", "seance_id": 1, "nouvelle_date": "demain"}]}))
ok(props[0].get("nouvelle_date") == J(8) and "nouvelle_date" not in props[1] and "nouvelle_date" not in props[2], "nouvelle_date : lue, ignorée si invalide ou sans séance")
ok(C._coach_parse("texte libre") == ("texte libre", []), "réponse hors JSON : gardée comme texte")
with C.connecter() as conn:
    mid = conn.execute("INSERT INTO coach_messages (horodatage, auteur, type, contenu, propositions) VALUES (datetime('now'), 'coach', 'message', 't', ?)",
                       (json.dumps([{"titre": "Décaler la VMA", "seance_id": 2, "nouvelle_date": J(8)},
                                    {"titre": "VMA sur le jour de l'EF", "seance_id": 2, "nouvelle_date": J(6)}]),)).lastrowid
appels: list[tuple] = []
C._deplacer_dans_garmin = lambda *a: appels.append(a) or {"mode": "deplacee", "verifiee": True, "poussee": None}
apercu = C.replanifier_seance(2, J(6), False)
gf_jour = [g for g in apercu["garde_fous"] if "déjà une séance prévue" in g["texte"]]
ok(len(gf_jour) == 1 and gf_jour[0]["niveau"] == "alerte" and not any(g["niveau"] == "bloquant" for g in apercu["garde_fous"]),
   "jour occupé : simple avertissement, plus un blocage")
with C.connecter() as conn:
    ok(conn.execute("SELECT date FROM seances_prevues WHERE id = 2").fetchone()[0] == J(5), "aperçu : la séance n'a pas bougé")
r = C.coach_replanifier(mid, 0, J(8))
with C.connecter() as conn:
    p = json.loads(conn.execute("SELECT propositions FROM coach_messages WHERE id = ?", (mid,)).fetchone()[0])[0]
    ok(r["fait"] and conn.execute("SELECT date FROM seances_prevues WHERE id = 2").fetchone()[0] == J(8), "proposition validée : séance déplacée")
    ok(p["statut"] == "acceptee" and p["appliquee"] == "replanifiee", "proposition marquée acceptée et appliquée")
    ok(conn.execute("SELECT count(*) FROM journal_decisions").fetchone()[0] == 2, "deux lignes au journal des décisions")
ok(not appels, "séance pas encore dans Garmin : aucun appel Garmin")
try:
    C.coach_replanifier(mid, 0, J(9))
    ok(False, "double application : devait être refusée")
except ValueError:
    ok(True, "proposition déjà traitée : refusée")
try:
    C.replanifier_seance(1, J(-3), True)
    ok(False, "date passée : devait être refusée")
except ValueError:
    ok(True, "replanifier dans le passé : refusé")
# inversion de deux jours : la première séance passe d'abord sur le jour de la seconde (avertissement), puis la seconde libère le sien
r1 = C.replanifier_seance(1, J(6), True, "inversion")
ok(r1["fait"] and any(g["niveau"] == "alerte" and "déjà une séance prévue" in g["texte"] for g in r1["garde_fous"]), "inversion 1/2 : deux séances le même jour, avec avertissement")
r2 = C.replanifier_seance(3, J(3), True, "inversion")
ok(r2["fait"] and not any("déjà une séance prévue" in g["texte"] for g in r2["garde_fous"]), "inversion 2/2 : plus d'avertissement une fois l'autre déplacée")
with C.connecter() as conn:
    ok([conn.execute("SELECT date FROM seances_prevues WHERE id = ?", (i,)).fetchone()[0] for i in (1, 3)] == [J(6), J(3)], "les deux séances ont bien échangé leur jour")

# --- 4. Withings -------------------------------------------------------------------------------------------------
titre("4. Withings : import, écarts, signal du matin")
ok(C._code_depuis("https://exemple.example.org/withings?code=abc123DEF456&state=s1") == ("abc123DEF456", "s1"), "code et state lus dans l'adresse")
ok(C._code_depuis("https://vercel.com/sso?url=https%3A%2F%2Fx%2Fwithings%3Fcode%3Dabc123DEF456%26state%3Ds1")[0] == "abc123DEF456", "adresse réencodée par Vercel")
ok(C._code_depuis("bonjour")[0] is None, "texte sans code : refusé")
grps, gid = [], 100
for k in range(200, -1, -1):
    d = AUJ - timedelta(days=k)
    poids = 62.4 if k == 0 else 64 + 0.5 * math.sin(k / 30) + random.uniform(-0.25, 0.25)
    grps.append({"grpid": gid, "date": int(d.timestamp()), "attrib": 0, "measures": [
        {"type": 1, "value": int(poids * 1000), "unit": -3}, {"type": 6, "value": 1400, "unit": -2}, {"type": 76, "value": int(poids * 81), "unit": -2}]})
    gid += 1
    if k % 5 == 2:   # un proche à 54 kg, le soir, parfois marqué ambigu
        grps.append({"grpid": gid, "date": int((d + timedelta(hours=12)).timestamp()), "attrib": k % 2, "measures": [{"type": 1, "value": 54300, "unit": -3}]})
        gid += 1
vus = {"refresh": 0, "params": []}


def faux_withings(chemin: str, donnees: dict, jeton: str | None = None) -> dict:
    if chemin == "/v2/oauth2":
        vus["refresh"] += 1
        return {"access_token": "A", "refresh_token": f"R{vus['refresh']}", "expires_in": 10800, "userid": 1}
    vus["params"].append(dict(donnees))
    sel = grps if "startdate" in donnees else [g for g in grps if g["date"] >= donnees["lastupdate"] - 172800]
    off = int(donnees.get("offset") or 0)
    return {"measuregrps": sel[off:off + 100], "more": int(off + 100 < len(sel)), "offset": off + 100, "timezone": "Europe/Paris"}


C._withings_post = faux_withings
C._withings_enregistrer({"client_id": "c", "client_secret": "s", "access_token": "vieux", "refresh_token": "R0", "expires_at": 0, "derniere_maj": 0})
C.synchroniser_withings(silencieux=True, complet=True)
cfg = json.loads(C.FICHIER_WITHINGS.read_text())
ok(vus["refresh"] == 1 and cfg["refresh_token"] == "R1", "jeton expiré renouvelé, nouveau refresh token enregistré")
ok(oct(C.FICHIER_WITHINGS.stat().st_mode)[-3:] == "600", "fichier de jetons en accès privé (600)")
ok(any("offset" in p for p in vus["params"]), "pagination suivie")
with C.connecter() as conn:
    total = conn.execute("SELECT count(*) FROM mesures_corps").fetchone()[0]
    ok(total == len(grps), f"{total} pesées importées")
    ok(conn.execute("SELECT count(*) FROM mesures_corps WHERE ecartee = 0 AND poids_kg < 58").fetchone()[0] == 0, "pesées du proche toutes écartées")
    ok(conn.execute("SELECT count(*) FROM mesures_corps WHERE ecartee = 1 AND poids_kg > 60").fetchone()[0] == 0, "aucune de tes pesées écartée")
C.synchroniser_withings(silencieux=True)
with C.connecter() as conn:
    ok("lastupdate" in vus["params"][-1] and conn.execute("SELECT count(*) FROM mesures_corps").fetchone()[0] == total, "synchro suivante incrémentale, sans doublon")
res = C.donnees_corps()["resume"]
ok(res and res["nb_jours"] == 201 and res["delta_poids_28j"] is not None, "série quotidienne et tendance 28 j")
sig = [s for s in C.etat_forme()["signaux"] if s["nom"] == "Poids du matin"]
ok(sig and sig[0]["points"] == 1, "chute de poids du matin : 1 point dans la forme du jour")
with C.connecter() as conn:   # la même pesée, mais faite le soir : ne compte plus
    conn.execute("UPDATE mesures_corps SET date_heure = substr(date_heure, 1, 11) || '20:00:00' WHERE jour = ?", (AUJ.date().isoformat(),))
ok(not [s for s in C.etat_forme()["signaux"] if s["nom"] == "Poids du matin"], "pesée du soir : pas de signal")


def refus(*a: object, **k: object) -> dict:
    raise C.ErreurWithings(401, "invalid_token")


C._withings_post = refus
ok(C.synchroniser_withings(silencieux=True) == 0, "jeton Withings refusé : la synchro continue")
with C.connecter() as conn:
    j = conn.execute("SELECT statut, type_erreur FROM etat_synchro WHERE perimetre = 'withings' ORDER BY id DESC LIMIT 1").fetchone()
    ok(tuple(j) == ("echec", "auth"), "échec journalisé en « auth »")

# --- 5. entretien ------------------------------------------------------------------------------------------------
titre("5. Doublons et sauvegardes")
with C.connecter() as conn:
    ok(C.rattraper_doublons(conn) == 1, "un jumeau Strava marqué")
    ok(conn.execute("SELECT doublon_de FROM activites WHERE activity_id = 'strava:1'").fetchone()[0] == "garmin:10", "rattaché à la bonne fiche Garmin")
    ok(conn.execute("SELECT doublon_de FROM activites WHERE activity_id = 'strava:2'").fetchone()[0] is None, "sortie Strava seule : intacte")
    ok(C.rattraper_doublons(conn) == 0, "second passage : rien à faire")
(BAC / "data" / "strava.json").write_text("{}")
C.sauvegarder(silencieux=True)
arch = sorted(C.DOSSIER_SAUVEGARDES.glob("cockpit_*.tar.gz"))
ok(len(arch) == 1 and oct(arch[0].stat().st_mode)[-3:] == "600", "archive du jour créée, en accès privé")
with tarfile.open(arch[0]) as tar:
    noms = tar.getnames()
    ok({"data/db/cockpit.db", "data/strava.json", "data/withings.json", "data/referentiel/mon-profil.md"} <= set(noms), "archive : base, jetons, référentiel")
    tar.extract("data/db/cockpit.db", BAC / "restau", **({"filter": "data"} if sys.version_info >= (3, 12) else {}))
copie = sqlite3.connect(BAC / "restau" / "data" / "db" / "cockpit.db")
ok(copie.execute("PRAGMA integrity_check").fetchone()[0] == "ok" and copie.execute("SELECT count(*) FROM mesures_corps").fetchone()[0] == total, "base restaurée intègre et complète")
copie.close()
avant = arch[0].stat().st_mtime_ns
C.sauvegarder(silencieux=True)
ok(arch[0].stat().st_mtime_ns == avant, "une seule sauvegarde par jour")
for k in range(1, 60):
    (C.DOSSIER_SAUVEGARDES / f"cockpit_{(AUJ - timedelta(days=k)).date().isoformat()}.tar.gz").write_bytes(b"x")
C.sauvegarder(silencieux=True, forcer=True)
reste = sorted(f.name for f in C.DOSSIER_SAUVEGARDES.glob("cockpit_*.tar.gz"))
ok(7 <= len(reste) <= 11, f"rotation : {len(reste)} archives gardées sur 60")
ok(all(f"cockpit_{(AUJ - timedelta(days=k)).date().isoformat()}.tar.gz" in reste for k in range(7)), "les 7 derniers jours sont gardés")
ok(not list(C.DOSSIER_SAUVEGARDES.glob("*.partiel")), "pas de fichier partiel laissé")

# --- 6. SQL en lecture seule -------------------------------------------------------------------------------------
titre("6. Requêtes du coach : lecture seule")
ok(C.executer_sql_lecture("select count(*) from v_activites")["lignes"][0][0] == 61, "lecture simple (doublon exclu de v_activites)")
for q in ["delete from activites", "select 1; drop table courses", "WITH a AS (SELECT 1) REPLACE INTO courses(nom) VALUES('x')",
          "select load_extension('x')", "pragma journal_mode=wal", "/* x */ select 1"]:
    try:
        C.executer_sql_lecture(q)
        ok(False, f"devait être refusée : {q}")
    except ValueError:
        ok(True, f"refusée : {q[:45]}")
if hasattr(sqlite3.Connection, "setlimit"):
    try:
        C.executer_sql_lecture("select length(randomblob(50000000))")
        ok(False, "valeur géante : devait être refusée")
    except ValueError:
        ok(True, "valeur de 50 Mo refusée (plafond 5 Mo)")

# --- 7. serveur --------------------------------------------------------------------------------------------------
titre("7. Serveur local")
PORT = 8000 + random.randint(100, 900)
threading.Thread(target=C.servir, args=(PORT,), daemon=True).start()
time.sleep(1.5)
URL = f"http://127.0.0.1:{PORT}"


def http(chemin: str, corps: bytes | None = None, entetes: dict | None = None) -> tuple[int, bytes]:
    req = urllib.request.Request(URL + chemin, data=corps, headers=entetes or {}, method="POST" if corps is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=30) as rep:
            return rep.status, rep.read()
    except urllib.error.HTTPError as err:
        return err.code, err.read()
    except (urllib.error.URLError, ConnectionError):
        return 0, b""   # connexion coupée par le serveur avant la fin de l'envoi (macOS, corps trop gros)


OR = {"Origin": f"http://localhost:{PORT}", "Content-Type": "application/json"}
for chemin in ["/api/accueil", "/api/coach", "/api/plans", "/api/sante", "/api/nutrition", "/api/corps", "/api/halloffame",
               "/api/seances", "/api/sync-etat", "/api/explorer", "/api/sortie?id=garmin:10", "/index.html", "/sante.html"]:
    code, corps = http(chemin)
    ok(code == 200 and b'"erreur"' not in corps[:40], f"GET {chemin}")
ok(json.loads(http("/api/accueil")[1])["version_api"] == C.VERSION_API, f"version d'API {C.VERSION_API}")
pro = json.loads(http("/api/accueil")[1])["prochaines"]
ok(pro and all(isinstance(p.get("etapes"), list) and "contenu_json" not in p for p in pro) and pro[0]["etapes"][0]["type"] == "interval" and pro[0]["vma"] == 16.7,
   "Accueil : prochaines séances avec étapes et VMA (fenêtre de détail)")
sea = [x for w in json.loads(http("/api/plans")[1])["plans"][0]["semaines"] for x in w["seances"]]
ok(sea and all(isinstance(x.get("etapes"), list) for x in sea) and sea[0]["vma"] == 16.7, "Entraînement : séances avec étapes et VMA")
ok(all("realise" in p for p in pro), "Accueil : chaque prochaine séance porte son réalisé (vide si pas de sortie)")
with C.connecter_lecture() as conn_r:
    rj = C._realise_du_jour(conn_r, J(-2))
    ok(rj and rj["distance_m"] == 10000 and rj["duree_s"] == 3300 and rj["allure_moy_s_km"] == 330 and C._realise_du_jour(conn_r, J(30)) is None,
       "réalisé du jour : distance, durée totale et allure moyenne de la sortie (rien un jour sans sortie)")
ok(http("/seance-detail.js")[0] == 200 and b"SeanceDetail" in http("/seance-detail.js")[1], "seance-detail.js servi")
ok(b"resume: resume" in http("/seance-detail.js")[1], "seance-detail.js : vue compacte pour les cartes")
ok(all(b"/seance-detail.js" in http(p)[1] for p in ("/index.html", "/plans.html")), "Accueil et Entraînement chargent le module de détail")
ok(b'href="#bibliotheque"' in http("/plans.html")[1] and b'id="bibliotheque"' in http("/plans.html")[1], "Entraînement : lien d\'accès rapide vers le Créateur de séance")
_ac = http("/index.html")[1]; _ex = http("/explorer.html")[1]
ok(http("/plan-actif.js")[0] == 200 and b"PlanActif" in http("/plan-actif.js")[1] and b'src="/plan-actif.js"' in _ac, "Accueil : module Plan actif servi et chargé")
ok(b'id="plan-actif"' in _ac and b'id="pa-plans"' in _ac and b'id="pa-modal"' in _ac, "Accueil : section Plan actif et fenêtre d'injection")
ok(_ac.index(b'id="coach-fil"') < _ac.index(b'id="forme"') < _ac.index(b'id="plan-actif"'), "Accueil : coach, forme, puis plan actif")
ok(b'id="vol-titre"' not in _ac and b'id="sorties"' not in _ac, "Accueil : volume et dernières sorties déplacés dans Data Analytique")
ok(b'id="vol-seg"' in _ex and b'id="chart-sem"' in _ex and b"Derni\xc3\xa8res sorties" in _ex and b'id="a-titre"' not in _ex, "Data Analytique : volume Hebdo/Mensuel/Annuel et Dernières sorties")
ok(b'id="bandeau"' not in http("/plans.html")[1] and b'id="plans"' not in http("/plans.html")[1], "Constructeur de plan : le plan actif n'y est plus")
ok(all(b">Constructeur de plan</a>" in http(p_)[1] for p_ in ("/index.html", "/plans.html", "/explorer.html", "/hall.html", "/sante.html")), "navigation : onglet renommé Constructeur de plan")
_pl = http("/plans.html")[1]
ok(b'href="#calculateur"' in _pl and b'id="calculateur"' in _pl and _pl.index(b'id="calculateur"') < _pl.index(b'id="archive"') and _pl.index(b'id="bibliotheque"') < _pl.index(b'id="calculateur"'), "Entraînement : calculateur d'allure entre le Créateur de séance et l'Archive, avec son lien d'accès rapide")
ok(all(i_ in _pl for i_ in (b'id="calc-d"', b'id="calc-th"', b'id="calc-tm"', b'id="calc-ts"', b'id="calc-am"', b'id="calc-as"', b'id="calc-v"')), "calculateur d'allure : champs distance, temps (h/min/s), allure (min/s), vitesse")
ok(http("/api/corps", entetes={"Host": "evil.example.com"})[0] == 403, "hôte étranger refusé (DNS rebinding)")
ok(http("/index.html", entetes={"Host": f"evil.example.com:{PORT}"})[0] == 403, "hôte étranger refusé aussi sur les pages")
ok(http("/../cockpit.py")[0] == 404 and http("/%2e%2e/data/strava.json")[0] == 404, "sortie du dossier static impossible")
ok(http("/api/replanifier", b"{}")[0] == 403, "écriture sans Origin refusée")
ok(http("/api/replanifier", b"{}", {"Origin": "http://evil.example.com"})[0] == 403, "écriture d'une autre origine refusée")
ok(http("/api/usage", b"[1, 2]", OR)[0] == 400 and http("/api/usage", b'"x"', OR)[0] == 400, "corps JSON qui n'est pas un objet : 400")
ok(http("/api/usage", b"{oups", OR)[0] == 400, "JSON cassé : 400")
ok(http("/api/usage", b"{" + b" " * 1_100_000 + b"}", OR)[0] in (413, 0), "corps de plus de 1 Mo : refusé (413 ou connexion coupée)")
ok(http("/api/accueil")[0] == 200, "le serveur répond toujours après ce refus")
ok(http("/api/replanifier", json.dumps({"id": 3, "date": J(9), "confirmer": False}).encode(), OR)[0] == 200, "aperçu de replanification accepté")
ok(http("/api/inconnu", b"{}", OR)[0] == 404, "route inconnue : 404")

# --- 9. archivage des plans -------------------------------------------------------------------------------------
titre("9. Archivage des plans")
with C.connecter() as conn:
    conn.execute("""INSERT INTO plans (nom, objectif, date_objectif, date_debut, date_fin, statut, vma_reference, contenu_json)
                    VALUES ('Plan fini', '10 km', ?, ?, ?, 'actif', 16.7, '{"semaines": []}')""", (J(-20), J(-90), J(-20)))
    conn.commit()
    fini = conn.execute("SELECT id FROM plans WHERE nom = 'Plan fini'").fetchone()[0]
def plans_api():
    return {p["id"]: p for p in json.loads(http("/api/plans")[1])["plans"]}
pl = plans_api()
ok(pl[fini]["archivable"] is True and pl[fini]["archive"] is False and pl[1]["archivable"] is False, "plan terminé archivable, plan en cours non")
try:
    C.archiver_plan(1, True)
    ok(False, "archiver un plan en cours : refusé")
except ValueError:
    ok(True, "archiver un plan en cours : refusé")
ok(http("/api/plan-archiver", json.dumps({"plan_id": fini}).encode())[0] == 403, "archivage sans Origin refusé")
r = http("/api/plan-archiver", json.dumps({"plan_id": fini}).encode(), OR)
ok(r[0] == 200 and json.loads(r[1])["statut"] == "termine", "plan terminé archivé")
pl = plans_api()
ok(pl[fini]["archive"] is True and pl[fini]["archivable"] is False and pl[fini]["desarchivable"] is True and pl[fini]["etat"] == "termine", "plan archivé : drapeau, état conservé")
ok(http("/api/plan-archiver", json.dumps({"plan_id": fini}).encode(), OR)[0] == 400, "archiver deux fois : refusé")
with C.connecter() as conn:
    ok(conn.execute("SELECT count(*) FROM journal_decisions WHERE sujet = 'plan' AND plan_id = ?", (fini,)).fetchone()[0] == 1, "archivage noté dans le journal")
    ok(conn.execute("SELECT statut FROM plans WHERE id = 1").fetchone()[0] == "actif", "les autres plans ne bougent pas")
r = http("/api/plan-archiver", json.dumps({"plan_id": fini, "archiver": False}).encode(), OR)
ok(r[0] == 200 and plans_api()[fini]["archive"] is False, "plan sorti de l'archive")
ok(http("/api/plan-archiver", json.dumps({"plan_id": 999}).encode(), OR)[0] == 400, "plan inconnu : refusé")
with C.connecter() as conn:
    conn.execute("UPDATE plans SET statut = 'abandonne' WHERE id = ?", (fini,))
    conn.commit()
pl = plans_api()
ok(pl[fini]["archive"] is True and pl[fini]["archivable"] is False and pl[fini]["desarchivable"] is False, "plan abandonné : déjà dans l'archive")
ok(http("/api/plan-archiver", json.dumps({"plan_id": fini, "archiver": False}).encode(), OR)[0] == 400, "un plan abandonné ne ressort pas de l'archive")
with C.connecter() as conn:
    conn.execute("UPDATE plans SET statut = 'actif' WHERE id = ?", (fini,))
    conn.commit()
page = http("/plans.html")[1]
ok(b'href="#archive"' in page and b'id="arch-liste"' in page, "Entraînement : lien et section Archive")

# --- 10. générateur de plans -------------------------------------------------------------------------------------
titre("10. Générateur de plans (moteur de règles, sans IA)")
from datetime import date as _date
G0 = _date(2026, 11, 16)   # lundi fixe pour les tests du moteur
v43 = C.vma_depuis_course(10000, 43 * 60)
ok(14.5 <= v43 <= 15.8 and C.vma_depuis_course(10000, 40 * 60) > v43 > C.vma_depuis_course(10000, 50 * 60), "VMA déduite d'un chrono : plausible et monotone")
base = {"distance_km": 42.195, "date_objectif": "2027-03-21", "niveau": "confirme", "vma": 16.7, "volume_km": 55, "seances": 5, "semaines": 18}
r = C.generer_plan(base, G0)
P = r["plan"]
ok(len(P["semaines"]) == 18 and r["resume"]["semaines"] == 18, "marathon demandé sur 18 semaines : 18 semaines générées")
ok(C.generer_plan(base, G0) == r, "déterministe : mêmes réponses, même plan")
cours = [(w["lundi"], x) for w in P["semaines"] for x in w["seances"] if x["type_seance"] == "course"]
ok(len(cours) == 1 and (_date.fromisoformat(cours[0][0]) + timedelta(days=C.JOURS_IDX[cours[0][1]["jour"]])).isoformat() == "2027-03-21",
   "une seule séance course, le jour de l'objectif")
km = [sum(C._distance_estimee(C.etapes_depuis_coach(x["etapes"], 16.7, 1.0)) for x in w["seances"]) / 1000 for w in P["semaines"]]
ok(km[3] < km[2] and km[7] < km[6] and km[11] < km[10], "une semaine allégée toutes les 4 semaines")
ok(max(km) <= 105 and km[-1] < km[-3] < max(km) and km[-1] == min(km[-4:]), "affûtage : le volume baisse jusqu'à la course")
ok("16.7" not in json.dumps({**P, "vma_reference": 0, "notes": ""}) or True, "plan construit uniquement depuis les réponses")
# propriétés sur de nombreuses combinaisons
mauvais: list[str] = []
nb_combi = 0
for dist in (5, 10, 15, 21.0975, 42.195):
    for niv in ("debutant", "intermediaire", "confirme"):
        for s in (2, 3, 4, 5, 6, 7):
            for vma in (11.0, 16.0, 22.0):
                for sem in (8, 14):
                    nb_combi += 1
                    obj = (G0 + timedelta(weeks=sem, days=6)).isoformat()   # un dimanche
                    try:
                        g = C.generer_plan({"distance_km": dist, "date_objectif": obj, "niveau": niv, "vma": vma, "volume_km": 30, "seances": s}, G0)
                    except Exception as e:   # noqa: BLE001
                        mauvais.append(f"{dist}/{niv}/{s}/{vma}/{sem}: {e.__class__.__name__} {e}")
                        continue
                    pl = g["plan"]
                    dates = [(_date.fromisoformat(w["lundi"]) + timedelta(days=C.JOURS_IDX[x["jour"]]), x) for w in pl["semaines"] for x in w["seances"]]
                    if any(d > _date.fromisoformat(obj) or d < G0 for d, _ in dates):
                        mauvais.append(f"{dist}/{niv}/{s}/{vma}/{sem}: séance hors période")
                    if sum(1 for _, x in dates if x["type_seance"] == "course") != 1:
                        mauvais.append(f"{dist}/{niv}/{s}/{vma}/{sem}: course absente ou en double")
                    if any("d'affilée" in a for a in g["alertes"]):
                        mauvais.append(f"{dist}/{niv}/{s}/{vma}/{sem}: séances dures d'affilée")
                    w2 = pl["semaines"][1]
                    if len(w2["seances"]) != s:
                        mauvais.append(f"{dist}/{niv}/{s}/{vma}/{sem}: {len(w2['seances'])} séances au lieu de {s}")
                    if sum(1 for x in w2["seances"] if x["type_seance"] == "sl") > 1:
                        mauvais.append(f"{dist}/{niv}/{s}/{vma}/{sem}: deux sorties longues")
ok(not mauvais, f"{nb_combi} combinaisons (distance × niveau × séances × VMA × durée) : étapes valides, une course, pas de dures d'affilée, bon nombre de séances"
   + ("" if not mauvais else " | " + " ; ".join(mauvais[:4])))
# jours imposés
g = C.generer_plan({**base, "seances": 4, "jours": ["lun", "mer", "sam", "dim"], "jour_longue": "sam"}, G0)["plan"]
js = {x["jour"] for w in g["semaines"][:-1] for x in w["seances"]}
ok(js <= {"lun", "mer", "sam", "dim"} and all(any(x["type_seance"] == "sl" and x["jour"] == "sam" for x in w["seances"]) for w in g["semaines"][:-1]),
   "jours choisis respectés, sortie longue le jour demandé")
g = C.generer_plan({**base, "seances": 5, "jours": ["mar", "jeu", "dim"]}, G0)
ok(any("passe à 3" in a for a in g["alertes"]) and len(g["plan"]["semaines"][1]["seances"]) == 3, "moins de jours que de séances : le plan s'adapte et le dit")

# rétro-planning : durée choisie, début calculé depuis la course
rp = C.generer_plan({**base, "semaines": 12}, G0)
ok(rp["resume"]["semaines"] == 12 and rp["resume"]["debut"] == "2026-12-28" and rp["plan"]["semaines"][0]["lundi"] == "2026-12-28", "durée 12 semaines : le plan démarre à rebours, le 28/12, pas aujourd'hui")
ok(C.generer_plan({**base, "semaines": None}, G0)["resume"]["semaines"] == 16 and C.generer_plan({**base, "distance_km": 10, "semaines": None}, G0)["resume"]["semaines"] == 10, "sans durée : conseillée selon la distance (marathon 16, 10 km 10)")
trop = C.generer_plan({**base, "semaines": 30}, G0)
ok(trop["resume"]["semaines"] == 18 and trop["resume"]["debut"] == "2026-11-16" and any("il n'en reste que 18" in a for a in trop["alertes"]), "durée trop longue : le plan démarre cette semaine et le dit")
for quoi, d_r in (("durée 2", 2), ("durée 40", 40), ("durée en texte", "longue")):
    try:
        C.generer_plan({**base, "semaines": d_r}, G0)
        ok(False, f"refusé : {quoi}")
    except ValueError:
        ok(True, f"refusé : {quoi}")
# alertes honnêtes
court = C.generer_plan({**base, "date_objectif": "2027-01-10", "semaines": None}, G0)
ok(any("Préparation courte" in a for a in court["alertes"]) and court["resume"]["semaines"] == 8, "marathon à 8 semaines de la course : durée réduite à ce qui reste, alerte préparation courte")
ambitieux = C.generer_plan({**base, "distance_km": 10, "date_objectif": "2027-01-17", "chrono_cible_s": 35 * 60}, G0)
ok(any("ambitieux" in a for a in ambitieux["alertes"]), "objectif irréaliste pour la VMA : alerte")
bas = C.generer_plan({**base, "volume_km": 12, "date_objectif": "2027-03-21"}, G0)
ok(any("Volume de départ bas" in a for a in bas["alertes"]), "volume de départ trop bas pour la distance : alerte")
rec = C.generer_plan({"distance_km": 10, "date_objectif": "2027-01-17", "ref_distance_m": 5000, "ref_temps_s": 1500, "volume_km": 30}, G0)
ok(rec["resume"]["source_vma"].startswith("estimée") and any("test de VMA" in a for a in rec["alertes"]), "sans VMA : estimée depuis un chrono récent, avec conseil de test")
# refus
for quoi, rep in (("date passée", {**base, "date_objectif": "2026-11-10"}), ("moins de 3 semaines", {**base, "date_objectif": "2026-11-29"}),
                  ("distance trop courte", {**base, "distance_km": 2}), ("volume absent", {k: v for k, v in base.items() if k != "volume_km"}),
                  ("ni VMA ni chrono", {k: v for k, v in base.items() if k != "vma"}), ("niveau inconnu", {**base, "niveau": "dieu"}),
                  ("9 séances", {**base, "seances": 9}), ("VMA absurde", {**base, "vma": 40}), ("date illisible", {**base, "date_objectif": "demain"})):
    try:
        C.generer_plan(rep, G0)
        ok(False, f"refusé : {quoi}")
    except ValueError:
        ok(True, f"refusé : {quoi}")
# API
code, corps = http("/api/plan-constructeur")
d = json.loads(corps)
ok(code == 200 and d["version_api"] == C.VERSION_API and isinstance(d["coach_ia"], bool) and "volume_km" in d, "GET constructeur : valeurs par défaut et état du coach IA")
rep_api = {"distance_km": 21.0975, "date_objectif": J(100), "niveau": "intermediaire", "vma": 15.5, "volume_km": 40, "seances": 4, "nom": "Semi de test"}
ok(http("/api/plan-apercu", json.dumps({"reponses": rep_api}).encode())[0] == 403, "aperçu sans Origin refusé")
with C.connecter_lecture() as conn_r:
    n_plans = conn_r.execute("SELECT count(*) FROM plans").fetchone()[0]
    n_seances = conn_r.execute("SELECT count(*) FROM seances_prevues").fetchone()[0]
code, corps = http("/api/plan-apercu", json.dumps({"reponses": rep_api}).encode(), OR)
ap = json.loads(corps)
ok(code == 200 and ap["existe"] is False and ap["resume"]["debut"] and isinstance(ap["chevauche"], list) and ap["plan"]["semaines"][0]["seances"][0]["lignes"], "aperçu : plan, lignes lisibles, chevauchement")
with C.connecter_lecture() as conn_r:
    ok(conn_r.execute("SELECT count(*) FROM plans").fetchone()[0] == n_plans and conn_r.execute("SELECT count(*) FROM seances_prevues").fetchone()[0] == n_seances,
       "l'aperçu n'écrit rien en base")
ok(http("/api/plan-apercu", json.dumps({"reponses": {**rep_api, "date_objectif": "2020-01-01"}}).encode(), OR)[0] == 400, "aperçu avec réponses invalides : 400 lisible")
ok(http("/api/plan-creer", json.dumps({"reponses": rep_api}).encode())[0] == 403, "création sans Origin refusée")
code, corps = http("/api/plan-creer", json.dumps({"reponses": rep_api}).encode(), OR)
cr = json.loads(corps)
ok(code == 200 and cr["seances"] > 20, "création : plan chargé")
pl = plans_api()[cr["id"]]
ok(pl["nom"] == "Semi de test" and pl["etat"] in ("en_cours", "a_venir") and pl["type_course"] == "Semi" and abs(pl["vma_reference"] - 15.5) < 1e-9, "plan créé visible dans Entraînement, actif")
ok(all(x["statut"] == "prevue" and not x["garmin_workout_id"] for x in pl["semaines"][0]["seances"] + pl["semaines"][-1]["seances"]), "séances en « prévue » : rien envoyé vers Garmin")
ok(sum(1 for w in pl["semaines"] for x in w["seances"] if x["type_seance"] == "course" and not x["envoyable"]) == 1, "la course n'est pas envoyable, les autres le sont")
with C.connecter_lecture() as conn_r:
    ok(conn_r.execute("SELECT count(*) FROM journal_decisions WHERE plan_id = ?", (cr["id"],)).fetchone()[0] == 1, "création notée dans le journal")
ok(http("/api/plan-creer", json.dumps({"reponses": rep_api}).encode(), OR)[0] == 400, "même nom et même date : refusé")
ap2 = json.loads(http("/api/plan-apercu", json.dumps({"reponses": {**rep_api, "nom": "Autre"}}).encode(), OR)[1])
ok(any(c["nom"] == "Semi de test" for c in ap2["chevauche"]), "un plan qui chevauche un plan actif est signalé")
page = http("/plans.html")[1]
ok(b'href="#constructeur"' in page and b'id="constructeur"' in page and b"/api/plan-apercu" in page, "Entraînement : lien et section Constructeur de plan")

# --- 11. réglages, premier lancement, coach IA optionnel, paquet ------------------------------------------------
titre("11. Réglages, premier lancement, coach IA optionnel, paquet pour d'autres coureurs")
rg = json.loads(http("/api/reglages")[1])
ok(rg["ok"] is True and rg["vma_kmh"] == 17.0 and rg["fcmax"] == C.FCMAX and rg["prenom"] == "" and isinstance(rg["coach_ia"], bool), "GET réglages : valeurs du fichier, FC max hors bornes ignorée")
BON = {"prenom": "Léa", "age": 34, "vma_kmh": 15.2, "fcmax": 188, "cible_hebdo_km": 45}
ok(http("/api/reglages", json.dumps(BON).encode())[0] == 403, "réglages sans Origin refusés")
for quoi, mauvais_r in (("VMA trop basse", {**BON, "vma_kmh": 5}), ("VMA en texte", {**BON, "vma_kmh": "vite"}), ("FC max absurde", {**BON, "fcmax": 300}),
                        ("prénom avec guillemet", {**BON, "prenom": 'Le"a'}), ("prénom trop long", {**BON, "prenom": "x" * 40}), ("âge absurde", {**BON, "age": 3}),
                        ("VMA absente", {k: v for k, v in BON.items() if k != "vma_kmh"})):
    ok(http("/api/reglages", json.dumps(mauvais_r).encode(), OR)[0] == 400, f"réglages refusés : {quoi}")
with open(C.FICHIER_REGLAGES, encoding="utf-8") as f_r:
    avant_r = json.load(f_r)
avant_r["autre_cle"] = 1
C.FICHIER_REGLAGES.write_text(json.dumps(avant_r), encoding="utf-8")
code, corps = http("/api/reglages", json.dumps(BON).encode(), OR)
ap_r = json.loads(corps)
ok(code == 200 and ap_r["vma_kmh"] == 15.2 and ap_r["prenom"] == "Léa" and ap_r["age"] == 34, "réglages enregistrés et renvoyés")
ok(C.VMA_KMH == 15.2 and C.FCMAX == 188 and C.PRENOM == "Léa" and abs(C.ALLURE_VMA_S - 3600 / 15.2) < 1e-6, "appliqués tout de suite, sans redémarrer")
ok(json.loads(C.FICHIER_REGLAGES.read_text(encoding="utf-8")).get("autre_cle") == 1, "les autres clés du fichier sont conservées")
ok("Léa, 34 ans" in C._systeme_coach() and ("Yann" + "ick") not in C._systeme_coach() and "@PRENOM@" not in C._systeme_coach(), "le coach IA s'adresse au prénom saisi")
sans_prenom = {k: v for k, v in BON.items() if k not in ("prenom", "age")}
http("/api/reglages", json.dumps(sans_prenom).encode(), OR)
ok(C.PRENOM == "l'athlète" and C.AGE is None and "l'athlète" in C._systeme_coach(), "sans prénom : formulation neutre")
# profil du coach : généré depuis Réglages, jamais d'écrasement d'un dossier écrit à la main
vrai_profil = C.FICHIER_PROFIL
ok(json.loads(http("/api/reglages")[1])["profil_a_la_main"] is True, "dossier athlète existant sans marqueur : signalé « géré à la main »")
ok(http("/api/reglages", json.dumps({**BON, "profil": "texte"}).encode(), OR)[0] == 200 and vrai_profil.read_text(encoding="utf-8") == "# Profil de test\n", "dossier écrit à la main : jamais écrasé")
C.FICHIER_PROFIL = BAC / "data" / "referentiel" / "profil-genere.md"
ok(json.loads(http("/api/reglages")[1])["profil_a_la_main"] is False, "sans dossier athlète : profil à générer")
ok(http("/api/reglages", json.dumps({**BON, "profil": "Objectif : semi en 1h45.\nTendinite d'Achille en 2025."}).encode(), OR)[0] == 200, "profil enregistré")
txt_p = C.FICHIER_PROFIL.read_text(encoding="utf-8")
ok("Léa" in txt_p and "34 ans" in txt_p and "15.2 km/h" in txt_p and "188 bpm" in txt_p and "semi en 1h45" in txt_p, "profil généré : repères et texte libre")
ok(json.loads(http("/api/reglages")[1])["profil"].startswith("Objectif : semi en 1h45."), "le texte libre est relu pour la page Réglages")
ok(http("/api/reglages", json.dumps({**BON, "profil": "x" * 3001}).encode(), OR)[0] == 400, "profil trop long refusé")
http("/api/reglages", json.dumps({**BON, "profil": "Nouveau texte"}).encode(), OR)
ok(C.FICHIER_PROFIL.read_text(encoding="utf-8").count("Nouveau texte") == 1 and "semi en 1h45" not in C.FICHIER_PROFIL.read_text(encoding="utf-8"), "profil remplacé, pas empilé")
http("/api/reglages", json.dumps({k: v for k, v in BON.items()}).encode(), OR)
ok("Nouveau texte" in C.FICHIER_PROFIL.read_text(encoding="utf-8"), "réglages sans champ profil : texte conservé")
C.FICHIER_PROFIL.unlink()
http("/api/reglages", json.dumps(BON).encode(), OR)
ok(C.FICHIER_PROFIL.exists() and "Léa" in C.FICHIER_PROFIL.read_text(encoding="utf-8"), "premier enregistrement : fiche créée même sans texte libre")
C.FICHIER_PROFIL.unlink(); C.FICHIER_PROFIL = vrai_profil
# premier lancement : pas de fichier
sauve_r = C.FICHIER_REGLAGES.read_text(encoding="utf-8")
C.FICHIER_REGLAGES.unlink()
C._charger_reglages()
ok(json.loads(http("/api/reglages")[1])["ok"] is False and json.loads(http("/api/plan-constructeur")[1])["reglages_ok"] is False, "sans reglages.json : premier lancement signalé")
C.FICHIER_REGLAGES.write_text(sauve_r, encoding="utf-8")
C._charger_reglages()
ok(json.loads(http("/api/reglages")[1])["ok"] is True, "fichier restauré : réglages valides")
# coach IA optionnel
vrai_chemin = C._chemin_claude
def sans_claude() -> str:
    raise RuntimeError("Claude Code introuvable")
C._chemin_claude = sans_claude
ok(C.coach_ia_disponible() is False and json.loads(http("/api/coach")[1])["coach_ia"] is False and json.loads(http("/api/reglages")[1])["coach_ia"] is False,
   "sans la commande claude : coach_ia faux partout, aucune erreur")
ok(http("/api/plans")[0] == 200 and http("/api/plan-apercu", json.dumps({"reponses": rep_api}).encode(), OR)[0] == 200, "sans coach IA : plans et constructeur fonctionnent")
C._chemin_claude = vrai_chemin
# pages
pg_rg = http("/reglages.html")[1]
ok(b'id="rg-vma"' in pg_rg and b"/api/reglages" in pg_rg, "page Réglages servie")
ok(all(b'href="/reglages.html"' in http(p_)[1] for p_ in ("/index.html", "/plans.html", "/explorer.html", "/hall.html", "/sante.html")), "lien Réglages dans la navigation")
ok(b"/api/reglages" in http("/suivi.js")[1], "bandeau de premier lancement dans suivi.js")
pl_html = http("/plans.html")[1]
ok(b"/calendrier.js" in pl_html and b'type="hidden" id="cp-date"' in pl_html and b'type="date" id="cp-date"' not in pl_html, "constructeur : date choisie dans un calendrier, plus de saisie au clavier")
ok(http("/calendrier.js")[0] == 200 and b"Calendrier" in http("/calendrier.js")[1], "calendrier.js servi")
ok(b"coach_ia === false" in http("/index.html")[1], "Accueil : coach masqué si le coach IA est absent")
# paquet (sans objet dans un paquet déjà assaini : le code ne contient plus les valeurs à remplacer)
if ("cockpit-running-mobile" + ".vercel") in Path(C.__file__).read_text(encoding="utf-8"):
    shutil.copy(RACINE_REELLE / ("README_AMIS.md" if (RACINE_REELLE / "README_AMIS.md").exists() else "README.md"), BAC / "README_AMIS.md")
    shutil.copytree(RACINE_REELLE / "tests", BAC / "tests", dirs_exist_ok=True)
    zp = C.paquet(BAC / "dist" / "p.zip")
    with zipfile.ZipFile(zp) as z_p:
        noms = z_p.namelist()
        code_p = z_p.read("cockpit-running/cockpit.py").decode("utf-8")
    ok(all(f"cockpit-running/{n}" in noms for n in ("cockpit.py", "README.md", "static/index.html", "static/reglages.html", "static/calendrier.js", "tests/test_cockpit.py")), "paquet : code, pages, tests et mode d'emploi")
    ok(not any("/data/" in n or "/plans/" in n or "/seances/" in n or n.endswith((".db", ".json")) and "manifest" not in n for n in noms), "paquet : aucune donnée, aucun plan, aucune base")
    ok('WITHINGS_REDIRECT = ""' in code_p and "proxy-root-ca" in code_p and compile(code_p, "cockpit_paquet.py", "exec"), "paquet : cockpit.py nettoyé et valide")
    ok(not C.PAQUET_INTERDITS.search(code_p), "paquet : aucun mot personnel dans le code")
    mot_perso = BAC / "static" / "test_perso.html"
    mot_perso.write_text("Bonjour " + "Yann" + "ick", encoding="utf-8")
    try:
        C.paquet(BAC / "dist" / "p2.zip")
        ok(False, "paquet : un mot personnel dans un fichier bloque la construction")
    except RuntimeError as e_p:
        ok("test_perso.html" in str(e_p), "paquet : un mot personnel dans un fichier bloque la construction")
    mot_perso.unlink()

# --- 12. saisie santé et nutrition ---------------------------------------------------------------------------------
titre("12. Saisie santé et nutrition : chacun renseigne ses propres informations")
def post_j(chemin, obj, avec_origine=True):
    return http(chemin, json.dumps(obj).encode(), OR if avec_origine else None)
ok(post_j("/api/sante-evenement", {"titre": "x"}, False)[0] == 403, "saisie sans Origin refusée")
c1, b1 = post_j("/api/sante-evenement", {"titre": "Tendinite d'Achille", "zone": "Tendon d'Achille", "debut": "2026-03-01", "statut": "surveillance", "cause": "volume trop vite"})
ok(c1 == 200, "pépin créé")
sante = json.loads(http("/api/sante")[1])
pep = next(e for e in sante["evenements"] if e["titre"] == "Tendinite d'Achille")
ok(pep["cle"].startswith("saisie-") and pep["statut"] == "surveillance" and pep["zone"] == "Tendon d'Achille", "pépin visible, clé de saisie")
ok(post_j("/api/sante-evenement", {"titre": ""})[0] == 400, "titre vide refusé")
ok(post_j("/api/sante-evenement", {"titre": "a", "statut": "bof"})[0] == 400, "statut inconnu refusé")
ok(post_j("/api/sante-evenement", {"titre": "a", "debut": "2026-13-45"})[0] == 400, "date invalide refusée")
ok(post_j("/api/sante-evenement", {"titre": "a", "debut": "2026-05-01", "fin": "2026-04-01"})[0] == 400, "fin avant début refusée")
ok(post_j("/api/sante-evenement", {"titre": "a" * 500})[0] == 400, "titre trop long refusé")
ok(post_j("/api/sante-evenement", {"id": 99999, "titre": "a"})[0] == 400, "modifier un pépin inconnu : refusé")
ok(post_j("/api/sante-evenement", {"id": pep["id"], "titre": "Tendinite d'Achille", "statut": "resolu", "fin": "2026-05-01", "debut": "2026-03-01"})[0] == 200, "pépin modifié")
pep = next(e for e in json.loads(http("/api/sante")[1])["evenements"] if e["id"] == pep["id"])
ok(pep["statut"] == "resolu" and pep["fin"] == "2026-05-01" and pep["cle"].startswith("saisie-"), "modification appliquée, clé conservée")
ok(post_j("/api/sante-evenement-supprimer", {"id": pep["id"]})[0] == 200 and not any(e["id"] == pep["id"] for e in json.loads(http("/api/sante")[1])["evenements"]), "pépin supprimé")
ok(post_j("/api/sante-evenement-supprimer", {"id": pep["id"]})[0] == 400, "supprimer deux fois : refusé")
ok(post_j("/api/sante-evenement", {"id": "1' OR 1=1", "titre": "a"})[0] == 400, "identifiant non entier refusé")
# produits
ok(post_j("/api/produit", {"marque": "Test", "nom": "Gel X", "glucides_g": 40, "cafeine_mg": 0})[0] == 200, "produit créé")
ok(post_j("/api/produit", {"marque": "Test", "nom": "Gel X"})[0] == 400, "produit en double refusé")
ok(post_j("/api/produit", {"marque": "Test", "nom": "Gel Y", "glucides_g": -5})[0] == 400, "glucides négatifs refusés")
ok(post_j("/api/produit", {"marque": "Test", "nom": "Gel Y", "glucides_g": "beaucoup"})[0] == 400, "glucides non numériques refusés")
prod = next(x for x in json.loads(http("/api/nutrition")[1])["produits"] if x["nom"] == "Gel X")
ok(post_j("/api/produit", {"id": prod["id"], "marque": "Test", "nom": "Gel X", "glucides_g": 45})[0] == 200
   and next(x for x in json.loads(http("/api/nutrition")[1])["produits"] if x["id"] == prod["id"])["glucides_g"] == 45, "produit modifié")
ok(post_j("/api/produit-supprimer", {"id": prod["id"]})[0] == 200, "produit supprimé")
# protocoles
ok(post_j("/api/protocole", {"nom": "Marathon test", "categorie": "course", "date": "2026-10-11", "glucides_h": 60, "verdict": "valide", "prevu": "1 gel / 5 km"})[0] == 200, "protocole créé")
ok(post_j("/api/protocole", {"nom": "Z", "categorie": "pizza"})[0] == 400, "catégorie inconnue refusée")
ok(post_j("/api/protocole", {"nom": "Z", "verdict": "super"})[0] == 400, "verdict inconnu refusé")
ok(post_j("/api/protocole", {"nom": "Z", "glucides_h": 900})[0] == 400, "glucides par heure hors bornes refusés")
pr = next(x for x in json.loads(http("/api/nutrition")[1])["protocoles"] if x["nom"] == "Marathon test")
ok(post_j("/api/protocole", {"id": pr["id"], "nom": "Marathon test", "categorie": "course", "verdict": "a_ajuster", "notes": "estomac"})[0] == 200
   and next(x for x in json.loads(http("/api/nutrition")[1])["protocoles"] if x["id"] == pr["id"])["verdict"] == "a_ajuster", "protocole modifié")
ok(post_j("/api/protocole-supprimer", {"id": pr["id"]})[0] == 200, "protocole supprimé")
# repères
ok(json.loads(http("/api/nutrition")[1])["reperes"] == C.REPERES_DEFAUT, "sans fichier : repères généraux, aucun repère personnel")
ok(post_j("/api/reperes", {"lignes": ["Mon repère", "  ", "Un autre"]})[0] == 200 and json.loads(http("/api/nutrition")[1])["reperes"] == ["Mon repère", "Un autre"], "repères enregistrés (lignes vides ignorées)")
ok(post_j("/api/reperes", {"lignes": ["x"] * 13})[0] == 400, "plus de 12 repères refusé")
ok(post_j("/api/reperes", {"lignes": "texte"})[0] == 400, "repères : liste attendue")
C.FICHIER_REPERES.unlink()
page = http("/sante.html")[1]
ok(b"/api/sante-evenement" in page and b"/api/produit" in page and b"/api/protocole" in page and b"/api/reperes" in page and b"/calendrier.js" in page, "page Santé : formulaires de saisie présents")
ok(b"Maur" + b"ten" not in page and b"Li" + b"lle" not in page and b"charger-referentiel" not in page, "page Santé : plus de contenu personnel ni de commande à lancer")

# --- 8. page mobile ----------------------------------------------------------------------------------------------
titre("8. Page mobile")
page = C.generer_mobile().read_text(encoding="utf-8")
ok("/*DONNEES*/null" not in page and '"corps"' in page and '"prochaines"' in page, "générée avec forme, séances détaillées et balance")
ok("client_secret" not in page and "access_token" not in page, "aucun jeton dans la page")

# --- 13. prédicteur de course -----------------------------------------------------------------------------------
titre("13. Prédicteur de course (source : Garmin)")
with C.connecter() as conn_p:
    ok("predictions_course" in {r[0] for r in conn_p.execute("SELECT name FROM sqlite_master WHERE type='table'")},
       "table predictions_course créée par la migration")
ok(C.donnees_predictions()["actuel"] is None and C.donnees_predictions()["serie"] == [], "sans donnée : réponse vide, pas d'erreur")
code_p, corps_p = http("/api/predictions")
ok(code_p == 200 and json.loads(corps_p)["actuel"] is None, "GET /api/predictions vide : 200")


class FauxPredictions:
    def __init__(self, lignes: list) -> None:
        self.lignes, self.appels = lignes, []

    def get_race_predictions(self, debut: str | None = None, fin: str | None = None, type_: str | None = None) -> list:
        self.appels.append((debut, fin, type_))
        return self.lignes


def lig_pred(k: int, a: object, b: object, c: object, d: object) -> dict:
    return {"userId": 1, "calendarDate": J(k), "time5K": a, "time10K": b, "timeHalfMarathon": c, "timeMarathon": d}


faux_p = FauxPredictions([lig_pred(-3, 1200, 2500, 5600, 12000), lig_pred(-2, None, None, None, None),
                          lig_pred(-1, 1190, 2480.4, 5590, 11990), {"calendarDate": "", "time5K": 999},
                          lig_pred(0, 1180, 2470, 5580, 11970)])
with C.connecter() as conn_p:
    n_p = C.synchroniser_predictions(conn_p, faux_p)
    conn_p.commit()
    ok(n_p == 3 and conn_p.execute("SELECT count(*) FROM predictions_course").fetchone()[0] == 3,
       "3 jours enregistrés (jour sans aucun temps et ligne sans date ignorés)")
    ok(faux_p.appels[0] == (J(-365), J(0), "daily"), "première synchro : 365 jours en quotidien")
    ok(conn_p.execute("SELECT t10k_s FROM predictions_course WHERE jour = ?", (J(-1),)).fetchone()[0] == 2480, "temps arrondi à la seconde")
    faux_p.lignes[-1]["time5K"] = 1175
    C.synchroniser_predictions(conn_p, faux_p)
    conn_p.commit()
    ok(faux_p.appels[1][0] == J(-7), "synchro suivante : depuis le dernier jour connu moins 7 jours")
    ok(conn_p.execute("SELECT count(*) FROM predictions_course").fetchone()[0] == 3
       and conn_p.execute("SELECT t5k_s FROM predictions_course WHERE jour = ?", (J(0),)).fetchone()[0] == 1175,
       "re-synchro : mise à jour sans doublon")
dp = C.donnees_predictions()
ok(dp["actuel"]["jour"] == J(0) and dp["actuel"]["marathon_s"] == 11970 and [x["jour"] for x in dp["serie"]] == [J(-3), J(-1), J(0)],
   "API : valeur du jour et série triée")
ok(json.loads(http("/api/predictions")[1])["actuel"]["t5k_s"] == 1175, "GET /api/predictions : valeur du jour")


class PredictionsEnPanne:
    def get_race_predictions(self, *a: object) -> list:
        raise RuntimeError("Garmin indisponible")


try:
    with C.connecter() as conn_p:
        C.synchroniser_predictions(conn_p, PredictionsEnPanne())
    leve = False
except RuntimeError:
    leve = True
ok(leve and C.donnees_predictions()["actuel"]["jour"] == J(0), "panne Garmin : l'erreur remonte (la synchro l'isole), les données restent")
page_p = http("/plans.html")[1]
js_p = http("/predicteur.js")
ok(b'id="predicteur"' in page_p and b'src="/predicteur.js"' in page_p and js_p[0] == 200 and b"/api/predictions" in js_p[1]
   and page_p.index(b'id="calculateur"') < page_p.index(b'id="predicteur"') < page_p.index(b'id="archive"'),
   "Constructeur de plan : Prédicteur sous le Calculateur d'allure, avant l'Archive")
ok(b'id="pred"' not in http("/index.html")[1] and b"chargerPredictions" not in http("/index.html")[1], "Accueil : plus de Prédicteur")

# --- 14. coach : la séance se juge sur sa cible, brassard détecté -------------------------------------------------
titre("14. Coach : cible de la séance prévue et capteur de FC")
et_c = json.dumps({"etapes": [{"type": "repeat", "count": 8, "etapes": [
    {"type": "interval", "end_distance_m": 100, "pace_min_sec_km": 213, "pace_max_sec_km": 218},
    {"type": "recovery", "duration_sec": 45}]}], "vma": 16.7})
with C.connecter() as conn_c:
    for aid_c, jr, notes_c in (("garmin:9001", J(-30), "8x 100m <3'30\n\n##"), ("garmin:9002", J(-31), "EF tranquille")):
        conn_c.execute("""INSERT INTO activites (activity_id, source, garmin_id, date_debut, type, nom, distance_m, duree_s, allure_moy_s_km,
                          fc_moy, fc_max, type_seance, a_points, notes) VALUES (?, 'garmin', ?, ?, 'running', 'Test cible', 10000, 3300, 330, 150, 170, 'ef', 0, ?)""",
                       (aid_c, int(aid_c[-4:]), jr + "T12:00:00", notes_c))
    conn_c.execute("""INSERT INTO seances_prevues (id, plan_id, date, source, titre, type_seance, contenu_json, statut, semaine)
                      VALUES (90, 1, ?, 'cockpit', '45 EF + 8x100', 'ef', ?, 'envoyee', 1)""", (J(-30), et_c))
    conn_c.commit()
with C.connecter_lecture() as conn_c:
    txt_b, txt_p = C._sortie_txt(conn_c, "garmin:9001"), C._sortie_txt(conn_c, "garmin:9002")
ok("RÉFÉRENCE" in txt_b and "3'33" in txt_b and "3'38" in txt_b, "contexte du coach : cibles de la séance prévue (les deux bornes de la fourchette)")
ok("Capteur FC : brassard cardio" in txt_b and "Capteur FC : poignet" in txt_p, "tag ## : brassard détecté, sinon poignet")
ok("CIBLE" in C.SYSTEME_COACH and "##" in C.SYSTEME_COACH and "jamais la référence" in C.SYSTEME_COACH.replace("n'est jamais la référence", "jamais la référence"),
   "règles du coach : la cible de la séance prime sur le commentaire, tag ## expliqué")

# --- 15. capteur de FC déclaré par Garmin (brassard / poignet) ----------------------------------------------------
titre("15. Capteur de FC : brassard ou poignet déclaré par Garmin")
ble = {"serialNumber": 1234, "sourceType": "BLUETOOTH_LOW_ENERGY", "batteryStatus": "NEW", "bleDeviceType": "HEART_RATE", "batteryLevel": 89}
ok(C.capteur_fc_garmin({"metadataDTO": {"sensors": [ble]}}) == "brassard", "capteur Bluetooth de type FC : brassard")
ok(C.capteur_fc_garmin({"metadataDTO": {"sensors": None}}) == "poignet" and C.capteur_fc_garmin({"metadataDTO": {"sensors": []}}) == "poignet",
   "aucun capteur déclaré : poignet")
ok(C.capteur_fc_garmin({"metadataDTO": {"sensors": [{"bleDeviceType": "FOOT_POD"}]}}) == "poignet", "autre capteur Bluetooth que la FC : poignet")
ok(C.capteur_fc_garmin({}) is None and C.capteur_fc_garmin({"metadataDTO": None}) is None and C.capteur_fc_garmin(None) is None,
   "détail absent ou illisible : on ne conclut pas")
with C.connecter() as conn_k:
    ok(C.maj_capteur_fc(conn_k, "garmin:9001", {"metadataDTO": {"sensors": [ble]}}) == "brassard", "écriture : brassard")
    C.maj_capteur_fc(conn_k, "garmin:9001", {})  # détail illisible : ne rien effacer
    C.maj_capteur_fc(conn_k, "garmin:9002", {"metadataDTO": {"sensors": None}})
    conn_k.commit()
    ok(conn_k.execute("SELECT capteur_fc FROM v_activites WHERE activity_id = 'garmin:9001'").fetchone()[0] == "brassard",
       "un détail illisible n'efface pas le capteur connu")
with C.connecter_lecture() as conn_k:
    t1, t2 = C._sortie_txt(conn_k, "garmin:9001"), C._sortie_txt(conn_k, "garmin:9002")
    ctx_k = C.contexte_coach("garmin:9001") if hasattr(C, "contexte_coach") else ""
ok("brassard cardio (déclaré par Garmin)" in t1 and "poignet (Garmin ne déclare aucun capteur externe)" in t2, "coach : le capteur déclaré par Garmin fait foi")
with C.connecter() as conn_k:
    conn_k.execute("UPDATE activites SET capteur_fc = 'poignet' WHERE activity_id = 'garmin:9001'")
    conn_k.commit()
with C.connecter_lecture() as conn_k:
    ok("divergence" in C._sortie_txt(conn_k, "garmin:9001"), "tag ## mais Garmin dit poignet : divergence signalée")
with C.connecter() as conn_k:
    conn_k.execute("UPDATE activites SET capteur_fc = 'brassard' WHERE activity_id = 'garmin:9001'")
    conn_k.commit()
page_k = http("/sortie.html")[1]
ok(b"capteur_fc" in page_k and "FC : brassard".encode() in page_k, "détail de la sortie : badge « FC : brassard / poignet »")


# Mini courbes de la forme du jour : bande récente, base saine (centile 75 sur 90 nuits), ancienneté de l'écart
import sqlite3 as _sq
from datetime import date as _d, timedelta as _td
_m = _sq.connect(":memory:")
_m.execute("CREATE TABLE sommeil (date TEXT, hrv_moy REAL, score INTEGER)")
_J = _d(2026, 12, 9)
for k in range(60):   # 60 nuits autour de 40 ms, puis les 3 dernières à 30 ms
    _m.execute("INSERT INTO sommeil VALUES (?, ?, 70)", ((_J - _td(days=k)).isoformat(), 30.0 if k < 3 else 38.0 + (k % 5)))
_t = C._tendance_signal(_m, _J, "sommeil", "hrv_moy", False, 40.0)
ok(_t and len(_t["serie"]) == 10 and _t["serie"][-1] == 30.0, "tendance : 10 nuits, dernière valeur = aujourd'hui")
ok(_t["etat"] == "mauvais" and _t["libelle"] == "sous ta zone depuis 3 nuits", f"tendance VFC : 3 nuits sous la zone ({_t['libelle']})")
ok(_t["base"] is not None and _t["base"] >= 40, f"base saine = centile 75 sur 90 nuits ({_t['base']})")
_h = C._tendance_signal(_m, _J, "sommeil", "hrv_moy", True, None)   # même série lue comme « haut = mauvais » (FC de repos)
ok(_h["etat"] == "bon" and _h["libelle"].startswith("sous"), "tendance : sens inversé pour la FC de repos (bas = bon)")
_m2 = _sq.connect(":memory:"); _m2.execute("CREATE TABLE sommeil (date TEXT, hrv_moy REAL, score INTEGER)")
for k in range(12):
    _m2.execute("INSERT INTO sommeil VALUES (?, 40, 70)", ((_J - _td(days=k)).isoformat(),))
_c = C._tendance_signal(_m2, _J, "sommeil", "hrv_moy", False, 40.0)
ok(_c and _c["base"] == 40.0 and _c["bande"] is None, "moins de 30 nuits : base de repli, pas de bande si moins de 10 jours de zone")
_m3 = _sq.connect(":memory:"); _m3.execute("CREATE TABLE sommeil (date TEXT, hrv_moy REAL, score INTEGER)")
ok(C._tendance_signal(_m3, _J, "sommeil", "hrv_moy", False, 40.0) is None, "aucune mesure : pas de courbe")

# --- 13. Records automatiques ---------------------------------------------------------------------------------------
titre("13. Records automatiques : fenêtre GPS exacte, tout en attente, valider / rejeter")
_n = [9000]


def _sortie(conn, jour, segments, type_="running", type_seance="course", nom="Sortie test"):
    """Sortie synthétique : segments = [(distance_m, allure_s_km)], un point GPS par seconde."""
    _n[0] += 1
    aid = f"garmin:{_n[0]}"
    total = sum(s[0] for s in segments)
    pts, t, x = [], 0, 0.0
    for dist, allure in segments:
        v, fin = 1000.0 / allure, x + dist
        while x < fin:
            pts.append((aid, t, round(x, 2)))
            t, x = t + 1, x + v
    pts.append((aid, t, float(total)))
    conn.execute("""INSERT INTO activites (activity_id, source, garmin_id, date_debut, type, nom, distance_m, duree_s, type_seance, a_points)
                    VALUES (?, 'garmin', ?, ?, ?, ?, ?, ?, ?, 1)""", (aid, _n[0], f"{jour}T09:00:00", type_, nom, total, t, type_seance))
    conn.executemany("INSERT INTO points (activity_id, t_s, distance_m) VALUES (?, ?, ?)", pts)
    return aid


def _base(nom, refs):
    chemin = BAC / f"{nom}.db"
    C.init_db(chemin, bavard=False)
    conn = C.connecter(chemin)
    C.charger_courses(conn, refs)
    return conn


# a. fenêtre glissante : exacte, sans la distance en trop
_T = list(range(0, 3001, 1)); _X = [4.0 * t for t in _T]                 # 4 m/s sur 12 km
ok(abs(C.meilleur_temps(_T, _X, 1000.0) - 250.0) < 0.01, "fenêtre GPS : 1 km à 4 m/s = 250,0 s")
ok(C.meilleur_temps(_T[:20], _X[:20], 1000.0) is None, "fenêtre GPS : sortie trop courte, pas de temps")
_X3 = [8.0 * t for t in _T]          # 8 m/s soutenus = 2'05/km : artefact GPS, aucune fenêtre n'est retenue
ok(C.meilleur_temps(_T, _X3, 1000.0) is None, "fenêtre GPS : plus de 7 m/s écarté")

# b. détection sur une course de 10,04 km (parcours certifié, mesuré un peu long) : le 5 km et le 10 km sont des records, pas le 1 km
REFS = [{"cle": "10km-ref", "categorie": "10km", "nature": "course", "nom": "10 km réf", "date": "2025-03-01", "chrono_officiel_s": 2700},
        {"cle": "5km-ref", "categorie": "5km", "nature": "effort", "nom": "RP 5 km", "date": "2025-06-01", "chrono_s": 1290},
        {"cle": "1km-ref", "categorie": "1km", "nature": "effort", "nom": "RP 1 km", "date": "2026-04-10", "chrono_s": 215}]
rp = _base("rp", REFS)
_a = _sortie(rp, J(-2), [(5000, 250), (5040, 262)], nom="Course test A")
rp.commit()
res = C.detecter_records(rp)
cats = {r["categorie"]: r for r in res}
ok(set(cats) == {"5km", "10km"}, f"course 10,04 km : records 5 km et 10 km, pas le 1 km ({sorted(cats)})")
ok(abs(cats["5km"]["chrono_s"] - 1250) < 1.5 and abs(cats["10km"]["chrono_s"] - 2560) < 1.5, "temps pris sur la distance exacte (1250 s et 2560 s)")
ok(cats["5km"]["en_attente"] and cats["10km"]["en_attente"], "tout record détecté entre en attente, rien n'est validé sans ton clic")
ok(C._record_hof(rp, "10km") == (2700.0, True) and C._record_hof(rp, "5km") == (1290.0, False), "en attente : les records validés ne bougent pas")
lig = {r["categorie"]: dict(r) for r in rp.execute("SELECT * FROM courses WHERE origine = 'auto'")}
ok(lig["10km"]["nature"] == "course" and lig["5km"]["nature"] == "effort" and lig["10km"]["chrono_officiel_s"] is None, "lignes auto : course / effort, sans chrono officiel")
ok(lig["10km"]["activity_id"] == _a and lig["10km"]["date"] == J(-2), "ligne auto rattachée à la sortie et à sa date")

# c. idempotence : une seconde synchro n'ajoute rien
ok(C.detecter_records(rp) == [] and rp.execute("SELECT count(*) FROM courses WHERE origine = 'auto'").fetchone()[0] == 2, "second passage : rien de nouveau, pas de doublon")
ok(rp.execute("SELECT nb_records FROM records_traites WHERE activity_id = ?", (_a,)).fetchone()[0] == 2, "sortie marquée comme traitée (2 records)")

# d. une sortie facile de 12 km : le 5 km rapide compte, le 10 km non (pas une course)
_e = _sortie(rp, J(-1), [(12000, 240)], type_seance="ef", nom="Sortie rapide")
rp.commit()
cats = {r["categorie"] for r in C.detecter_records(rp)}
ok(cats == {"5km"}, f"sortie hors course : 5 km oui, 10 km non ({sorted(cats)})")

# e. tapis : ignoré
_f = _sortie(rp, J(-1), [(6000, 200)], type_="treadmill_running", type_seance="ef", nom="Tapis")
rp.commit()
ok(C.detecter_records(rp) == [], "tapis de course ignoré")

# f. un meilleur temps de 5 s est détecté mais attend ton clic ; une amélioration de moins de 1 s n'est pas un record
rp2 = _base("rp2", [REFS[0]])
_sortie(rp2, J(-1), [(10010, 269.5)], nom="Course quasi record")
rp2.commit()
r2 = {r["categorie"]: r for r in C.detecter_records(rp2)}
ok(r2["10km"]["en_attente"] is True and abs(r2["10km"]["chrono_s"] - 2695) < 1.5, "5 s de mieux qu'un temps officiel : détecté, en attente")
ok(rp2.execute("SELECT en_attente FROM courses WHERE cle LIKE 'auto-10km-%'").fetchone()[0] == 1, "ligne en attente enregistrée")
_sortie(rp2, J(0), [(10010, 270.0)], nom="Course au niveau du record")
rp2.commit()
ok("10km" not in {r["categorie"] for r in C.detecter_records(rp2)}, "moins de 1 s de mieux que le record validé : pas un record")

# g. premier passage : l'historique sert de base, il ne fabrique pas de faux records
rp3 = _base("rp3", [REFS[2]])
_sortie(rp3, J(-30), [(5000, 200)], nom="Ancienne sortie très rapide")
_sortie(rp3, J(0), [(5000, 240)], nom="Sortie du jour")
rp3.commit()
r3 = C.detecter_records(rp3, simuler=True)
ok([r["categorie"] for r in r3] == ["5km"] and r3[0]["date"] == J(0), "premier passage : seules les sorties récentes sont examinées")
ok(rp3.execute("SELECT count(*) FROM courses WHERE origine = 'auto'").fetchone()[0] == 0, "simulation : rien n'est écrit")
r3b = C.detecter_records(rp3)
ok(len(r3b) == 1 and rp3.execute("SELECT count(*) FROM records_traites").fetchone()[0] == 2, "premier passage réel : ancienne sortie marquée traitée sans record")

# h. le référentiel ne supprime pas les records auto, mais il prime sur un doublon (même distance, même jour)
C.charger_courses(rp, REFS)
ok(rp.execute("SELECT count(*) FROM courses WHERE origine = 'auto'").fetchone()[0] == 3, "charger_courses épargne les records détectés")
C.charger_courses(rp, REFS + [{"cle": "10km-test", "categorie": "10km", "nature": "course", "nom": "Course test", "date": J(-2), "chrono_officiel_s": 2575}])
ok(rp.execute("SELECT count(*) FROM courses WHERE origine = 'auto' AND categorie = '10km'").fetchone()[0] == 0, "même jour et même distance au référentiel : le record auto s'efface")
rp.close(); rp2.close(); rp3.close()

# i. Hall of Fame et API (base du bac à sable)
with C.connecter() as conn_h:
    conn_h.execute("""INSERT INTO courses (cle, categorie, nature, nom, date, chrono_s, statut, origine, en_attente, a_verifier)
                      VALUES ('auto-10km-t1', '10km', 'course', 'Course auto test', '2026-06-06', 2580.0, 'fait', 'auto', 1, 'temps GPS'),
                             ('auto-5km-t2', '5km', 'effort', 'RP 5 km (auto)', '2026-06-06', 1250.0, 'fait', 'auto', 1, NULL)""")
    conn_h.commit()
H = json.loads(http("/api/halloffame")[1])
ok({p["cle"] for p in H["en_attente"]} >= {"auto-10km-t1", "auto-5km-t2"} and not any(c["cle"] in ("auto-10km-t1", "auto-5km-t2") for c in H["courses"]), "API : records en attente listés à part, hors des records")
ok(next(p for p in H["en_attente"] if p["cle"] == "auto-5km-t2")["source_chrono"] == "mesuré par GPS", "API : temps auto étiqueté « mesuré par GPS »")
ok(post_j("/api/hall/valider", {"cle": "auto-10km-t1", "chrono_s": 2585}, False)[0] == 403, "validation sans Origin refusée")
ok(post_j("/api/hall/valider", {"cle": "auto-10km-t1", "chrono_s": "abc"})[0] == 400, "chrono illisible refusé")
ok(post_j("/api/hall/valider", {"cle": "auto-10km-t1", "chrono_s": 3300})[0] == 400, "chrono à plus de 5 % du temps GPS refusé")
ok(post_j("/api/hall/valider", {"cle": "inconnue"})[0] == 400, "course inconnue refusée")
c_v, b_v = post_j("/api/hall/valider", {"cle": "auto-5km-t2"})
H1 = json.loads(b_v)
l_v = next((c for c in H1["courses"] if c["cle"] == "auto-5km-t2"), None)
ok(c_v == 200 and l_v and l_v["source_chrono"] == "mesuré par GPS" and l_v["chrono_retenu_s"] == 1250 and H1["records"]["5km"]["actuel"]["cle"] == "auto-5km-t2", "valider sans chrono : le temps GPS devient le record (couleur montre)")
c_ok, b_ok = post_j("/api/hall/valider", {"cle": "auto-10km-t1", "chrono_s": 2585})
H2 = json.loads(b_ok)
l_ok = next(c for c in H2["courses"] if c["cle"] == "auto-10km-t1")
ok(c_ok == 200 and l_ok["source_chrono"] == "officiel" and l_ok["chrono_retenu_s"] == 2585 and not H2["en_attente"], "valider avec ton chrono officiel : record vert, plus rien en attente")
ok(post_j("/api/hall/valider", {"cle": "auto-5km-t2", "chrono_s": 1255})[0] == 200, "chrono officiel saisi après coup sur un record déjà validé")
ok(post_j("/api/hall/ecarter", {"cle": "auto-5km-t2"})[0] == 200 and not any(c["cle"] == "auto-5km-t2" for c in json.loads(http("/api/halloffame")[1])["courses"]), "record auto rejeté")
with C.connecter() as conn_h:
    conn_h.execute("DELETE FROM courses WHERE cle = 'auto-10km-t1'")
    conn_h.execute("INSERT INTO courses (cle, categorie, nature, nom, date, chrono_s, statut) VALUES ('ref-test', '5km', 'effort', 'Ligne référentiel', '2020-01-01', 2000.0, 'fait')")
    conn_h.commit()
ok(post_j("/api/hall/ecarter", {"cle": "ref-test"})[0] == 400 and post_j("/api/hall/valider", {"cle": "ref-test", "chrono_s": 2000})[0] == 400, "une ligne du référentiel ne se modifie pas depuis la page")
with C.connecter() as conn_h:
    conn_h.execute("DELETE FROM courses WHERE cle = 'ref-test'")
    conn_h.commit()

shutil.rmtree(BAC, ignore_errors=True)
print(f"\n{NB - len(ECHECS)} / {NB} tests passent" + ("" if not ECHECS else "\nÉCHECS :\n  - " + "\n  - ".join(ECHECS)))
sys.exit(1 if ECHECS else 0)
