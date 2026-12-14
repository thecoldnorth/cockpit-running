#!/usr/bin/env python3
"""Cockpit Running - point d'entrée unique (single-file).

Usage :
    python cockpit.py init                 # crée / migre la base SQLite (idempotent)
    python cockpit.py schema               # affiche le schéma réel (PRAGMA table_info)
    python cockpit.py import-strava        # importe l'archive Strava (data/import/strava/*.zip)
        [--zip CHEMIN] [--limite N] [--force] [--sans-points]
    python cockpit.py garmin-check         # diagnostic Garmin : réponses brutes dans data/debug/
    python cockpit.py sync                 # synchro Garmin -> SQLite (incrémentale)
        [--depuis AAAA-MM-JJ] [--sante-depuis AAAA-MM-JJ] [--silencieux] [--sans-points]
        [--max-telechargements N]
    python cockpit.py relire-laps          # relit les laps (étapes de séance) depuis les .fit Strava, sans réseau
    python cockpit.py serve [--port 8000]  # interface locale : http://localhost:8000
    python cockpit.py classer              # (re)calcule le type de séance de toutes les courses
    python cockpit.py envoyer FICHIER.json # séance libre (préparée par Claude) : aperçu, confirmation, envoi Garmin
    python cockpit.py charger-plan plans/X.json  # charge / met à jour un plan par objectif
    python cockpit.py charger-referentiel  # charge santé et nutrition depuis data/referentiel/*.json

Lecture : utiliser la vue v_activites (exclut les doublons Strava déjà couverts par Garmin).

Conventions de stockage :
- Allures en secondes par km (REAL), jamais en texte "5:31".
- Distances en mètres, durées en secondes, cadence en pas/min (deux pieds).
- Dates ISO 8601 en heure locale du lieu de la sortie : 'YYYY-MM-DDTHH:MM:SS'.
- Valeur absente = NULL (jamais "non disponible").
"""
from __future__ import annotations

import argparse
import csv
import json
import gzip
import io
import re
import sqlite3
import sys
import threading
import time
import uuid
import zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

RACINE = Path(__file__).resolve().parent
CHEMIN_DB = RACINE / "data" / "db" / "cockpit.db"
DOSSIER_STRAVA = RACINE / "data" / "import" / "strava"
DOSSIER_DEBUG = RACINE / "data" / "debug"
DOSSIER_REFERENTIEL = RACINE / "data" / "referentiel"
DOSSIER_STATIC = RACINE / "static"
DOSSIER_MOBILE = RACINE / "data" / "mobile"          # hors git : contient tes données
FCMAX = 190       # valeur par défaut, remplacée par Réglages (reglages.json)
VMA_KMH = 15.0    # valeur par défaut, remplacée par Réglages (reglages.json)
CIBLE_HEBDO_KM = 40.0  # valeur par défaut, remplacée par Réglages (reglages.json)
FICHIER_REGLAGES = DOSSIER_REFERENTIEL / "reglages.json"   # hors git : remplace les 3 valeurs ci-dessus sans toucher au code
PRENOM = "l'athlète"    # reglages.json : "prenom", utilisé dans les textes du coach
AGE: int | None = None  # reglages.json : "age" (facultatif)
REGLAGES_OK = False     # vrai quand reglages.json existe avec une VMA valide : sinon la page Réglages est proposée


def _charger_reglages() -> None:
    """data/referentiel/reglages.json : {"vma_kmh": 15.5, "fcmax": 190, "cible_hebdo_km": 40}. Valeur absente ou hors bornes = défaut."""
    global FCMAX, VMA_KMH, CIBLE_HEBDO_KM, PRENOM, AGE, REGLAGES_OK
    REGLAGES_OK = False
    try:
        r = json.loads(FICHIER_REGLAGES.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(r, dict):
        return
    REGLAGES_OK = isinstance(r.get("vma_kmh"), (int, float)) and not isinstance(r.get("vma_kmh"), bool) and 10 <= r["vma_kmh"] <= 25
    prenom = r.get("prenom")
    PRENOM = prenom.strip()[:30] if isinstance(prenom, str) and prenom.strip() else "l'athlète"
    age = r.get("age")
    AGE = int(age) if isinstance(age, (int, float)) and not isinstance(age, bool) and 14 <= age <= 90 else None
    def lire(cle: str, defaut: float, mini: float, maxi: float) -> float:
        v = r.get(cle)
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and mini <= v <= maxi else defaut
    VMA_KMH = lire("vma_kmh", VMA_KMH, 10, 25)
    FCMAX = int(lire("fcmax", FCMAX, 140, 230))
    CIBLE_HEBDO_KM = lire("cible_hebdo_km", CIBLE_HEBDO_KM, 5, 200)


_charger_reglages()


def reglages_etat() -> dict[str, Any]:
    return {"version_api": VERSION_API, "ok": REGLAGES_OK, "vma_kmh": VMA_KMH, "fcmax": FCMAX, "cible_hebdo_km": CIBLE_HEBDO_KM,
            "prenom": PRENOM if PRENOM != "l'athlète" else "", "age": AGE, "coach_ia": coach_ia_disponible(),
            "profil": lire_profil_saisi()[0], "profil_a_la_main": lire_profil_saisi()[1]}


MARQUE_PROFIL = "<!-- profil généré depuis la page Réglages : modifie-le là -->"
TITRE_PROFIL_LIBRE = "## Ce que le coach doit savoir"


def lire_profil_saisi() -> tuple[str, bool]:
    """(texte libre saisi dans Réglages, dossier athlète géré à la main). Un mon-profil.md sans marqueur n'est jamais touché."""
    try:
        txt = FICHIER_PROFIL.read_text(encoding="utf-8")
    except OSError:
        return "", False
    if not txt.startswith(MARQUE_PROFIL):
        return "", True
    i = txt.find(TITRE_PROFIL_LIBRE)
    return (txt[i + len(TITRE_PROFIL_LIBRE):].strip() if i >= 0 else ""), False


def ecrire_profil(libre: str) -> None:
    """Génère data/referentiel/mon-profil.md (lu par le coach IA) depuis les réglages et un texte libre."""
    import os
    if lire_profil_saisi()[1]:
        return   # dossier athlète écrit à la main : on n'y touche pas
    prenom = "non renseigné" if PRENOM == "l'athlète" else PRENOM
    lignes = ["# Profil de l'athlète", "", f"- Prénom : {prenom}"]
    if AGE:
        lignes.append(f"- Âge : {AGE} ans")
    lignes += [f"- VMA déclarée : {VMA_KMH:g} km/h", f"- Fréquence cardiaque max : {FCMAX} bpm",
               f"- Volume habituel : {CIBLE_HEBDO_KM:g} km par semaine", "", TITRE_PROFIL_LIBRE, "", libre.strip()]
    FICHIER_PROFIL.parent.mkdir(parents=True, exist_ok=True)
    tmp = FICHIER_PROFIL.with_suffix(".tmp")
    tmp.write_text(MARQUE_PROFIL + "\n" + "\n".join(lignes) + "\n", encoding="utf-8")
    os.replace(tmp, FICHIER_PROFIL)


def enregistrer_reglages(d: dict[str, Any]) -> dict[str, Any]:
    """Écrit reglages.json (valeurs bornées, écriture atomique) et applique tout de suite. Les autres clés du fichier sont gardées."""
    import os
    def num(cle: str, mini: float, maxi: float, entier: bool = False) -> float | int:
        v = d.get(cle)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not mini <= v <= maxi:
            raise ValueError(f"{cle} : une valeur entre {mini:g} et {maxi:g} est attendue")
        return int(v) if entier else float(v)
    nouveau: dict[str, Any] = {"vma_kmh": num("vma_kmh", 10, 25), "fcmax": num("fcmax", 140, 230, True),
                               "cible_hebdo_km": num("cible_hebdo_km", 5, 200)}
    prenom = str(d.get("prenom") or "").strip()
    if len(prenom) > 30 or any(c in prenom for c in "\n\r\t<>{}\"\\"):
        raise ValueError("prénom : 30 caractères au plus, sans guillemets ni signes spéciaux")
    age = d.get("age")
    if age not in (None, ""):
        nouveau["age"] = num("age", 14, 90, True)
    try:
        existant = json.loads(FICHIER_REGLAGES.read_text(encoding="utf-8"))
        existant = existant if isinstance(existant, dict) else {}
    except (OSError, ValueError):
        existant = {}
    fusion = {k: v for k, v in existant.items() if k not in ("prenom", "age")}
    fusion.update(nouveau)
    if prenom:
        fusion["prenom"] = prenom
    FICHIER_REGLAGES.parent.mkdir(parents=True, exist_ok=True)
    tmp = FICHIER_REGLAGES.with_suffix(".tmp")
    tmp.write_text(json.dumps(fusion, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, FICHIER_REGLAGES)
    _charger_reglages()
    globals()["ALLURE_VMA_S"] = 3600 / VMA_KMH
    libre = d.get("profil")
    if libre is not None:
        if not isinstance(libre, str) or len(libre) > 3000:
            raise ValueError("profil : texte de 3000 caractères au plus")
    if libre is not None or not FICHIER_PROFIL.exists():
        ecrire_profil(libre if isinstance(libre, str) else "")
    return reglages_etat()


TOKENSTORE = str(Path("~/.garminconnect").expanduser())
FUSEAU_DEFAUT = ZoneInfo("Europe/Paris")
VERSION_SCHEMA = 16
VERSION_API = 30  # à incrémenter à chaque changement de forme des réponses /api/* (contrôlé par les pages)

# ---------------------------------------------------------------------------
# SCHÉMA v1 (figé : ne plus modifier, toute évolution passe par MIGRATIONS)
# ---------------------------------------------------------------------------
SCHEMA_V1 = """
CREATE TABLE IF NOT EXISTS activites (
    activity_id         TEXT PRIMARY KEY,            -- 'garmin:<id>' ou 'strava:<id>'
    source              TEXT NOT NULL CHECK (source IN ('garmin','strava')),
    garmin_id           INTEGER UNIQUE,
    strava_id           INTEGER UNIQUE,
    date_debut          TEXT NOT NULL,
    type                TEXT,
    nom                 TEXT,
    distance_m          REAL,
    duree_s             REAL,
    duree_mouvement_s   REAL,
    allure_moy_s_km     REAL,
    fc_moy              REAL,
    fc_max              REAL,
    cadence_moy_spm     REAL,
    denivele_pos_m      REAL,
    vo2max              REAL,
    calories            REAL,
    te_aerobie          REAL,
    te_anaerobie        REAL,
    type_seance         TEXT,
    chaussure_id        INTEGER REFERENCES chaussures(id),
    a_points            INTEGER NOT NULL DEFAULT 0,
    doublon_de          TEXT REFERENCES activites(activity_id),
    notes               TEXT,
    cree_le             TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    maj_le              TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE INDEX IF NOT EXISTS idx_activites_date ON activites(date_debut);
CREATE INDEX IF NOT EXISTS idx_activites_type ON activites(type);

CREATE TABLE IF NOT EXISTS laps (
    activity_id         TEXT NOT NULL REFERENCES activites(activity_id) ON DELETE CASCADE,
    lap_index           INTEGER NOT NULL,
    debut_s             REAL,
    distance_m          REAL,
    duree_s             REAL,
    allure_s_km         REAL,
    fc_moy              REAL,
    fc_max              REAL,
    cadence_moy_spm     REAL,
    denivele_pos_m      REAL,
    type_etape          TEXT,
    cible_allure_min_s_km REAL,
    cible_allure_max_s_km REAL,
    PRIMARY KEY (activity_id, lap_index)
);

CREATE TABLE IF NOT EXISTS points (
    activity_id         TEXT NOT NULL REFERENCES activites(activity_id) ON DELETE CASCADE,
    t_s                 INTEGER NOT NULL,
    distance_m          REAL,
    vitesse_ms          REAL,
    fc                  INTEGER,
    cadence_spm         INTEGER,
    altitude_m          REAL,
    lat                 REAL,
    lon                 REAL,
    PRIMARY KEY (activity_id, t_s)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS sommeil (
    date TEXT PRIMARY KEY, score INTEGER, duree_totale_min REAL, profond_min REAL,
    leger_min REAL, paradoxal_min REAL, eveil_min REAL, hrv_moy REAL, spo2_moy REAL,
    stress_moyen_nuit REAL
);

CREATE TABLE IF NOT EXISTS sante_quotidienne (
    date TEXT PRIMARY KEY, pas INTEGER, fc_repos INTEGER, stress_moyen REAL,
    body_battery_min INTEGER, body_battery_max INTEGER, distance_totale_km REAL,
    calories_totales REAL
);

CREATE TABLE IF NOT EXISTS plans (
    id INTEGER PRIMARY KEY, nom TEXT NOT NULL, objectif TEXT, date_objectif TEXT,
    date_debut TEXT, date_fin TEXT,
    statut TEXT NOT NULL DEFAULT 'brouillon'
        CHECK (statut IN ('brouillon','actif','termine','abandonne')),
    notes TEXT, cree_le TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS seances_prevues (
    id INTEGER PRIMARY KEY,
    plan_id INTEGER REFERENCES plans(id) ON DELETE SET NULL,
    date TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'cockpit' CHECK (source IN ('cockpit','garmin','nolio')),
    titre TEXT, type_seance TEXT, contenu_json TEXT,
    distance_prevue_m REAL, duree_prevue_s REAL,
    statut TEXT NOT NULL DEFAULT 'prevue'
        CHECK (statut IN ('prevue','envoyee','realisee','sautee','modifiee')),
    garmin_workout_id INTEGER,
    activity_id TEXT REFERENCES activites(activity_id),
    cree_le TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE INDEX IF NOT EXISTS idx_seances_date ON seances_prevues(date);

CREATE TABLE IF NOT EXISTS produits (
    id INTEGER PRIMARY KEY, marque TEXT, nom TEXT NOT NULL, format_g REAL,
    glucides_g REAL, sucres_g REAL, sodium_mg REAL, cafeine_mg REAL, autres TEXT,
    UNIQUE (marque, nom)
);

CREATE TABLE IF NOT EXISTS nutrition_protocoles (
    id INTEGER PRIMARY KEY, nom TEXT NOT NULL,
    activity_id TEXT REFERENCES activites(activity_id),
    date TEXT, prevu TEXT, realise TEXT, glucides_h REAL,
    verdict TEXT CHECK (verdict IN ('valide','a_ajuster','abandonne')), notes TEXT
);

CREATE TABLE IF NOT EXISTS nutrition_retours (
    id INTEGER PRIMARY KEY, date TEXT NOT NULL,
    activity_id TEXT REFERENCES activites(activity_id),
    protocole_id INTEGER REFERENCES nutrition_protocoles(id),
    prises TEXT,
    tolerance_digestive INTEGER CHECK (tolerance_digestive BETWEEN 0 AND 5),
    energie INTEGER CHECK (energie BETWEEN 0 AND 5),
    remarques TEXT
);

CREATE TABLE IF NOT EXISTS chaussures (
    id INTEGER PRIMARY KEY, nom TEXT NOT NULL UNIQUE, usage TEXT,
    km_initial REAL NOT NULL DEFAULT 0, km_alerte REAL, date_mise_service TEXT,
    active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS journal_decisions (
    id INTEGER PRIMARY KEY,
    horodatage TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    sujet TEXT NOT NULL, decision TEXT NOT NULL, raison TEXT,
    seance_id INTEGER REFERENCES seances_prevues(id),
    plan_id INTEGER REFERENCES plans(id)
);

CREATE TABLE IF NOT EXISTS etat_synchro (
    id INTEGER PRIMARY KEY, debut TEXT NOT NULL, fin TEXT, perimetre TEXT,
    statut TEXT NOT NULL CHECK (statut IN ('en_cours','succes','echec','partiel')),
    type_erreur TEXT CHECK (type_erreur IN ('reseau','auth','limite_garmin','donnees','autre')),
    message TEXT, nb_activites INTEGER, nb_jours INTEGER
);
"""

# ---------------------------------------------------------------------------
# MIGRATIONS : {version_cible: [(table, colonne ou None, sql)]}
# Une colonne n'est ajoutée qu'après vérification PRAGMA table_info.
# ---------------------------------------------------------------------------
MIGRATIONS: dict[int, list[tuple[str, str | None, str]]] = {
    2: [
        ("activites", "materiel_brut", "ALTER TABLE activites ADD COLUMN materiel_brut TEXT"),
        ("activites", "fuseau_offset_min",
         "ALTER TABLE activites ADD COLUMN fuseau_offset_min INTEGER"),  # heure locale - UTC
        ("meteo_activite", None, """
            CREATE TABLE IF NOT EXISTS meteo_activite (
                activity_id      TEXT PRIMARY KEY REFERENCES activites(activity_id) ON DELETE CASCADE,
                source           TEXT NOT NULL,          -- 'strava' (prévision), plus tard 'open-meteo'
                conditions       TEXT,                   -- code météo Strava (ex. '8.0')
                temperature_c    REAL,
                ressentie_c      REAL,
                humidite_pct     REAL,
                vent_ms          REAL,
                rafale_ms        REAL,
                direction_vent_deg REAL                  -- d'où vient le vent, 0 = nord
            )"""),
    ],
    # v3 : équipement jamais repris de Strava (pas à jour). Source unique = Garmin.
    3: [
        ("activites", "-materiel_brut", "ALTER TABLE activites DROP COLUMN materiel_brut"),
    ],
    # v4 : synchro Garmin (charge, label TE, séance structurée, statut HRV) + vue sans doublons
    4: [
        ("activites", "charge_garmin", "ALTER TABLE activites ADD COLUMN charge_garmin REAL"),
        ("activites", "te_label", "ALTER TABLE activites ADD COLUMN te_label TEXT"),
        ("activites", "workout_id", "ALTER TABLE activites ADD COLUMN workout_id INTEGER"),
        ("laps", "etape_seance", "ALTER TABLE laps ADD COLUMN etape_seance INTEGER"),
        ("sommeil", "hrv_statut", "ALTER TABLE sommeil ADD COLUMN hrv_statut TEXT"),
        ("sommeil", "respiration_moy", "ALTER TABLE sommeil ADD COLUMN respiration_moy REAL"),
        ("activites", None, "CREATE INDEX IF NOT EXISTS idx_activites_doublon ON activites(doublon_de)"),
        ("v_activites", None,
         "CREATE VIEW IF NOT EXISTS v_activites AS SELECT * FROM activites WHERE doublon_de IS NULL"),
    ],
    # v5 : nom Garmin conservé à part, vue avec est_course (tapis inclus)
    5: [
        ("activites", "nom_garmin", "ALTER TABLE activites ADD COLUMN nom_garmin TEXT"),
        ("v_activites", None, """
            DROP VIEW IF EXISTS v_activites;
            CREATE VIEW v_activites AS
            SELECT *, (type IN ('running','trail_running','treadmill_running','track_running',
                                'indoor_running','street_running')) AS est_course
            FROM activites WHERE doublon_de IS NULL"""),
    ],
    # v6 : plans par objectif, semaines, santé, catégorie nutrition
    6: [
        ("plans", "cle", "ALTER TABLE plans ADD COLUMN cle TEXT"),
        ("plans", "type_course", "ALTER TABLE plans ADD COLUMN type_course TEXT"),
        ("plans", "lieu", "ALTER TABLE plans ADD COLUMN lieu TEXT"),
        ("plans", "distance_m", "ALTER TABLE plans ADD COLUMN distance_m REAL"),
        ("plans", "chrono_cible_s", "ALTER TABLE plans ADD COLUMN chrono_cible_s REAL"),
        ("plans", "vma_reference", "ALTER TABLE plans ADD COLUMN vma_reference REAL"),
        ("plans", "contenu_json", "ALTER TABLE plans ADD COLUMN contenu_json TEXT"),
        ("plans", None, "CREATE UNIQUE INDEX IF NOT EXISTS idx_plans_cle ON plans(cle)"),
        ("seances_prevues", "cle", "ALTER TABLE seances_prevues ADD COLUMN cle TEXT"),
        ("seances_prevues", "semaine", "ALTER TABLE seances_prevues ADD COLUMN semaine INTEGER"),
        ("seances_prevues", "but", "ALTER TABLE seances_prevues ADD COLUMN but TEXT"),
        ("seances_prevues", "envoyable", "ALTER TABLE seances_prevues ADD COLUMN envoyable INTEGER NOT NULL DEFAULT 1"),
        ("seances_prevues", None, "CREATE UNIQUE INDEX IF NOT EXISTS idx_seances_cle ON seances_prevues(cle)"),
        ("nutrition_protocoles", "categorie", "ALTER TABLE nutrition_protocoles ADD COLUMN categorie TEXT"),
        ("sante_evenements", None, """
            CREATE TABLE IF NOT EXISTS sante_evenements (
                id INTEGER PRIMARY KEY, cle TEXT UNIQUE, debut TEXT, debut_texte TEXT, fin TEXT,
                zone TEXT, type TEXT, titre TEXT NOT NULL, cause TEXT, traitement TEXT, duree_texte TEXT,
                impact TEXT, suivi TEXT, statut TEXT NOT NULL DEFAULT 'resolu'
                    CHECK (statut IN ('actif','resolu','surveillance')),
                a_completer TEXT, maj_le TEXT NOT NULL DEFAULT (datetime('now','localtime')))"""),
    ],
    # v7 : date de tri (approximative si la date exacte est inconnue) pour l'historique santé
    7: [
        ("sante_evenements", "tri", "ALTER TABLE sante_evenements ADD COLUMN tri TEXT"),
    ],
    # v8 : séance poussée dans la bibliothèque de la montre (en plus du calendrier Garmin)
    8: [
        ("seances_prevues", "poussee_montre", "ALTER TABLE seances_prevues ADD COLUMN poussee_montre TEXT"),
    ],
    # v9 : suivi d'usage du cockpit (vues, clics, temps actif), 100 % local
    9: [
        ("usage_evenements", None, """
            CREATE TABLE IF NOT EXISTS usage_evenements (
                id INTEGER PRIMARY KEY, horodatage TEXT NOT NULL, session TEXT, page TEXT NOT NULL,
                type TEXT NOT NULL CHECK (type IN ('vue','clic','choix','temps')),
                cible TEXT, zone TEXT, origine TEXT, x_pct REAL, y_px INTEGER, largeur INTEGER,
                duree_s REAL, scroll_pct INTEGER);
            CREATE INDEX IF NOT EXISTS idx_usage_page ON usage_evenements(page, horodatage);"""),
    ],
    # v10 : ressenti Garmin (effort 1-10, forme 1-5) et coach
    10: [
        ("activites", "rpe", "ALTER TABLE activites ADD COLUMN rpe INTEGER"),
        ("activites", "forme_ressentie", "ALTER TABLE activites ADD COLUMN forme_ressentie INTEGER"),
        ("activites", "description_garmin", "ALTER TABLE activites ADD COLUMN description_garmin TEXT"),
        ("activites", "ressenti_verifie", "ALTER TABLE activites ADD COLUMN ressenti_verifie TEXT"),
        ("v_activites", None, """
            DROP VIEW IF EXISTS v_activites;
            CREATE VIEW v_activites AS
            SELECT *, (type IN ('running','trail_running','treadmill_running','track_running',
                                'indoor_running','street_running')) AS est_course
            FROM activites WHERE doublon_de IS NULL;"""),
        ("coach_messages", None, """
            CREATE TABLE IF NOT EXISTS coach_messages (
                id INTEGER PRIMARY KEY, horodatage TEXT NOT NULL DEFAULT (datetime('now','localtime')),
                auteur TEXT NOT NULL CHECK (auteur IN ('coach','athlete')),
                type TEXT NOT NULL CHECK (type IN ('debrief','message','bilan')),
                activity_id TEXT, contenu TEXT NOT NULL, propositions TEXT, modele TEXT, duree_s REAL);
            CREATE UNIQUE INDEX IF NOT EXISTS idx_coach_debrief ON coach_messages(activity_id) WHERE type = 'debrief';"""),
    ],
    # v11 : Hall of Fame (courses et records, tenus dans data/referentiel/courses.json)
    11: [
        ("courses", None, """
            CREATE TABLE IF NOT EXISTS courses (
                id INTEGER PRIMARY KEY, cle TEXT UNIQUE NOT NULL,
                categorie TEXT NOT NULL CHECK (categorie IN ('marathon','semi','10km','5km','1km')),
                nature TEXT NOT NULL DEFAULT 'course' CHECK (nature IN ('course','effort')),
                nom TEXT NOT NULL, lieu TEXT, date TEXT NOT NULL,
                chrono_officiel_s REAL, chrono_s REAL, major INTEGER NOT NULL DEFAULT 0,
                statut TEXT NOT NULL DEFAULT 'fait' CHECK (statut IN ('fait','a_venir')),
                contexte TEXT, lecon TEXT, activity_id TEXT, a_verifier TEXT,
                maj_le TEXT NOT NULL DEFAULT (datetime('now','localtime')));"""),
    ],
    # v12 : équipement Garmin (chaussures, semelles) et compléments Strava (commentaire, note privée, effort)
    12: [
        ("equipements", None, """
            CREATE TABLE IF NOT EXISTS equipements (
                uuid TEXT PRIMARY KEY, type TEXT, marque TEXT, modele TEXT, nom TEXT,
                statut TEXT, date_debut TEXT, date_fin TEXT, km_max REAL, km_total REAL, nb_activites INTEGER,
                notes TEXT, brut TEXT, maj_le TEXT NOT NULL DEFAULT (datetime('now','localtime')));"""),
        ("activites", "strava_ref", "ALTER TABLE activites ADD COLUMN strava_ref TEXT"),
        ("activites", "note_privee", "ALTER TABLE activites ADD COLUMN note_privee TEXT"),
        ("activites", "rpe_strava", "ALTER TABLE activites ADD COLUMN rpe_strava REAL"),
        ("activites", "strava_maj", "ALTER TABLE activites ADD COLUMN strava_maj TEXT"),
        ("v_activites", None, """
            DROP VIEW IF EXISTS v_activites;
            CREATE VIEW v_activites AS
            SELECT *, (type IN ('running','trail_running','treadmill_running','track_running',
                                'indoor_running','street_running')) AS est_course
            FROM activites WHERE doublon_de IS NULL;"""),
    ],
    13: [
        ("mesures_corps", None, """
            CREATE TABLE IF NOT EXISTS mesures_corps (
                grpid INTEGER PRIMARY KEY,          -- identifiant Withings du groupe de mesures (une pesée)
                date_heure TEXT NOT NULL,           -- heure locale 'YYYY-MM-DDTHH:MM:SS'
                jour TEXT NOT NULL,                 -- 'YYYY-MM-DD'
                attrib INTEGER,                     -- Withings : 0 = attribuée sans ambiguïté, 1 = ambiguë, 2 = saisie manuelle
                poids_kg REAL, mg_pct REAL, masse_grasse_kg REAL, masse_maigre_kg REAL, muscle_kg REAL,
                eau_kg REAL, os_kg REAL, graisse_viscerale REAL, fc_debout REAL, metabolisme_kcal REAL,
                ecartee INTEGER NOT NULL DEFAULT 0, motif_ecart TEXT,
                maj_le TEXT NOT NULL DEFAULT (datetime('now','localtime')));
            CREATE INDEX IF NOT EXISTS idx_mesures_corps_jour ON mesures_corps(jour);"""),
    ],
    14: [
        ("predictions_course", None, """
            CREATE TABLE IF NOT EXISTS predictions_course (
                jour TEXT PRIMARY KEY,              -- 'YYYY-MM-DD' (calendarDate Garmin) : une prédiction par jour
                t5k_s INTEGER, t10k_s INTEGER, semi_s INTEGER, marathon_s INTEGER,   -- temps prédits par Garmin, en secondes
                maj_le TEXT NOT NULL DEFAULT (datetime('now','localtime')));"""),
    ],
    # v15 : capteur de FC déclaré par Garmin ('brassard' = capteur Bluetooth de type FC, 'poignet' = optique, NULL = pas vérifié)
    15: [
        ("activites", "capteur_fc", "ALTER TABLE activites ADD COLUMN capteur_fc TEXT"),
        ("v_activites", None, """
            DROP VIEW IF EXISTS v_activites;
            CREATE VIEW v_activites AS
            SELECT *, (type IN ('running','trail_running','treadmill_running','track_running',
                                'indoor_running','street_running')) AS est_course
            FROM activites WHERE doublon_de IS NULL;"""),
    ],
    # v16 : Hall of Fame alimenté automatiquement (records détectés dans les points GPS de chaque sortie)
    16: [
        ("courses", "origine", "ALTER TABLE courses ADD COLUMN origine TEXT NOT NULL DEFAULT 'referentiel'"),
        ("courses", "en_attente", "ALTER TABLE courses ADD COLUMN en_attente INTEGER NOT NULL DEFAULT 0"),
        ("records_traites", None, """
            CREATE TABLE IF NOT EXISTS records_traites (
                activity_id TEXT PRIMARY KEY,
                traite_le TEXT NOT NULL DEFAULT (datetime('now','localtime')),
                nb_records INTEGER NOT NULL DEFAULT 0);"""),
    ],
}


def connecter(chemin: Path = CHEMIN_DB) -> sqlite3.Connection:
    chemin.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(chemin, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def colonnes(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}


def init_db(chemin: Path = CHEMIN_DB, bavard: bool = True) -> None:
    with connecter(chemin) as conn:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version > VERSION_SCHEMA:
            sys.exit(f"Base en v{version}, code en v{VERSION_SCHEMA} : mets le code à jour.")
        if version == 0:
            conn.executescript(SCHEMA_V1)
            version = 1
            conn.execute("PRAGMA user_version = 1")
        for cible in sorted(MIGRATIONS):
            if version >= cible:
                continue
            for table, col, sql in MIGRATIONS[cible]:
                if col is not None and col.startswith("-"):
                    if col[1:] not in colonnes(conn, table):
                        continue
                elif col is not None and col in colonnes(conn, table):
                    continue
                conn.executescript(sql)
            conn.execute(f"PRAGMA user_version = {cible}")
            version = cible
            if bavard:
                print(f"Migration appliquée : v{cible}")
    if bavard:
        print(f"Base prête : {chemin} (schéma v{VERSION_SCHEMA})")


def afficher_schema(chemin: Path = CHEMIN_DB) -> None:
    if not chemin.exists():
        sys.exit(f"Pas de base à {chemin}. Lance d'abord : python cockpit.py init")
    with connecter(chemin) as conn:
        print(f"user_version = {conn.execute('PRAGMA user_version').fetchone()[0]}")
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        for t in tables:
            n = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            print(f"\n{t} ({n} lignes)")
            for col in conn.execute(f"PRAGMA table_info({t})"):
                pk = " PK" if col["pk"] else ""
                nn = " NOT NULL" if col["notnull"] else ""
                print(f"  - {col['name']:<24} {col['type']}{pk}{nn}")


# ---------------------------------------------------------------------------
# OUTILS COMMUNS
# ---------------------------------------------------------------------------
def num(v: Any) -> float | None:
    """'8884.6' / '8,88' / '' -> float ou None."""
    if v is None:
        return None
    s = str(v).strip().replace("\u202f", "").replace(" ", "")
    if not s:
        return None
    try:
        return float(s.replace(",", "."))
    except ValueError:
        return None


def allure_depuis(distance_m: float | None, duree_s: float | None) -> float | None:
    if not distance_m or not duree_s or distance_m < 50:
        return None
    return duree_s / distance_m * 1000.0


def iso_local(dt_utc: datetime, offset: timedelta | None) -> tuple[str, int]:
    """UTC -> (ISO heure locale, offset en minutes). Offset du .fit si connu, sinon Europe/Paris."""
    if offset is None:
        loc = dt_utc.astimezone(FUSEAU_DEFAUT)
        offset = loc.utcoffset() or timedelta(0)
    loc_naif = (dt_utc + offset).replace(tzinfo=None)
    return loc_naif.isoformat(timespec="seconds"), int(offset.total_seconds() // 60)


def journaliser_synchro(conn: sqlite3.Connection, perimetre: str, debut: str, statut: str,
                         message: str | None, nb_act: int | None,
                         type_erreur: str | None = None) -> None:
    conn.execute(
        "INSERT INTO etat_synchro (debut, fin, perimetre, statut, type_erreur, message, nb_activites)"
        " VALUES (?, datetime('now','localtime'), ?, ?, ?, ?, ?)",
        (debut, perimetre, statut, type_erreur, message, nb_act))
    conn.commit()


# ---------------------------------------------------------------------------
# IMPORT STRAVA
# ---------------------------------------------------------------------------
MOIS_FR = {"janv.": 1, "févr.": 2, "mars": 3, "avr.": 4, "mai": 5, "juin": 6, "juil.": 7,
           "août": 8, "sept.": 9, "oct.": 10, "nov.": 11, "déc.": 12}

TYPES_STRAVA = {"Course à pied": "running", "Vélo": "cycling", "Marche": "walking",
                "Elliptique": "elliptical", "Randonnée": "hiking", "Trail": "trail_running",
                "Course sur tapis": "treadmill_running"}

TYPES_COURSE = {"running", "trail_running", "treadmill_running"}


def date_strava_utc(s: str) -> datetime:
    """'25 oct. 2026, 10:14:36' (UTC dans l'export Strava) -> datetime UTC."""
    jour, mois, reste = s.strip().split(" ", 2)
    annee, heure = reste.split(",", 1)
    h, m, sec = (int(x) for x in heure.strip().split(":"))
    return datetime(int(annee), MOIS_FR[mois], int(jour), h, m, sec, tzinfo=timezone.utc)


class LecteurCsvStrava:
    """Accès aux colonnes par nom, en gérant les en-têtes dupliqués (n = 1re, 2e occurrence)."""

    def __init__(self, entetes: list[str]):
        self.pos: dict[tuple[str, int], int] = {}
        vus: dict[str, int] = {}
        for i, h in enumerate(entetes):
            vus[h] = vus.get(h, 0) + 1
            self.pos[(h, vus[h])] = i

    def get(self, ligne: list[str], nom: str, n: int = 1) -> str:
        i = self.pos.get((nom, n))
        if i is None and n > 1:
            i = self.pos.get((nom, 1))
        return ligne[i] if i is not None and i < len(ligne) else ""


def _val(msg: Any, *champs: str) -> Any:
    for c in champs:
        if msg.has_field(c):
            v = msg.get_value(c)
            if v is not None:
                return v
    return None


def _utc(dt: Any) -> datetime | None:
    if not isinstance(dt, datetime):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def lire_fit(octets: bytes) -> dict[str, Any]:
    """Extrait session, laps et records d'un .fit. Ne lève pas sur un champ manquant."""
    import fitdecode  # import local : init/schema ne dépendent pas de fitdecode

    res: dict[str, Any] = {"session": None, "laps": [], "records": [], "offset": None}
    act_ts = act_local = None
    with fitdecode.FitReader(io.BytesIO(octets),
                             check_crc=fitdecode.CrcCheck.DISABLED) as lecteur:
        for fr in lecteur:
            if not isinstance(fr, fitdecode.FitDataMessage):
                continue
            if fr.name == "record":
                res["records"].append(fr)
            elif fr.name == "lap":
                res["laps"].append(fr)
            elif fr.name == "session" and res["session"] is None:
                res["session"] = fr
            elif fr.name == "activity":
                act_ts = _val(fr, "timestamp")
                act_local = _val(fr, "local_timestamp")
    if isinstance(act_ts, datetime) and isinstance(act_local, datetime):
        off = act_local.replace(tzinfo=None) - act_ts.replace(tzinfo=None)
        # arrondi au quart d'heure, garde-fou sur une valeur aberrante
        minutes = round(off.total_seconds() / 900) * 15
        if -14 * 60 <= minutes <= 14 * 60:
            res["offset"] = timedelta(minutes=minutes)
    return res


def _cadence_spm(msg: Any, champ: str, champ_frac: str) -> float | None:
    c = _val(msg, champ)
    if c is None:
        return None
    frac = _val(msg, champ_frac) or 0
    return round(2 * (float(c) + float(frac)), 1)


SEMI = 180.0 / 2 ** 31


def inserer_fit(conn: sqlite3.Connection, aid: str, fit: dict[str, Any], t_depart: datetime,
                type_: str | None, avec_points: bool = True) -> int:
    """Remplace laps (et points si avec_points) de l'activité par ceux du .fit. Renvoie le nb de points."""
    if not fit["records"]:
        return 0
    if avec_points:
        conn.execute("DELETE FROM points WHERE activity_id = ?", (aid,))
    conn.execute("DELETE FROM laps WHERE activity_id = ?", (aid,))
    course = type_ in TYPES_COURSE
    lap_rows = []
    for k, lap in enumerate(fit["laps"], 1):
        st = _utc(_val(lap, "start_time"))
        v = _val(lap, "enhanced_avg_speed", "avg_speed")
        inten = _val(lap, "intensity")
        etape = _val(lap, "wkt_step_index")
        lap_rows.append((
            aid, k, (st - t_depart).total_seconds() if st else None, _val(lap, "total_distance"),
            _val(lap, "total_timer_time", "total_elapsed_time"), (1000.0 / v) if v else None,
            _val(lap, "avg_heart_rate"), _val(lap, "max_heart_rate"),
            (_cadence_spm(lap, "avg_running_cadence", "avg_fractional_cadence")
             or _cadence_spm(lap, "avg_cadence", "avg_fractional_cadence")) if course else _val(lap, "avg_cadence"),
            _val(lap, "total_ascent"), str(inten) if inten is not None else None,
            int(etape) if isinstance(etape, (int, float)) else None))
    conn.executemany("""
        INSERT OR REPLACE INTO laps (activity_id, lap_index, debut_s, distance_m, duree_s, allure_s_km,
            fc_moy, fc_max, cadence_moy_spm, denivele_pos_m, type_etape, etape_seance)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""", lap_rows)
    if not avec_points:
        return 0
    pts = []
    for rec in fit["records"]:
        ts = _utc(_val(rec, "timestamp"))
        if ts is None:
            continue
        lat, lon = _val(rec, "position_lat"), _val(rec, "position_long")
        cad_p = _cadence_spm(rec, "cadence", "fractional_cadence") if course else _val(rec, "cadence")
        pts.append((aid, int((ts - t_depart).total_seconds()), _val(rec, "distance"),
                    _val(rec, "enhanced_speed", "speed"), _val(rec, "heart_rate"),
                    int(cad_p) if cad_p is not None else None, _val(rec, "enhanced_altitude", "altitude"),
                    lat * SEMI if isinstance(lat, (int, float)) else None,
                    lon * SEMI if isinstance(lon, (int, float)) else None))
    conn.executemany("""
        INSERT OR REPLACE INTO points (activity_id, t_s, distance_m, vitesse_ms, fc, cadence_spm,
            altitude_m, lat, lon) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""", pts)
    conn.execute("UPDATE activites SET a_points = 1 WHERE activity_id = ?", (aid,))
    return len(pts)


def importer_strava(chemin_zip: Path | None, limite: int | None, force: bool,
                    sans_points: bool) -> None:
    init_db(bavard=False)
    if chemin_zip is None:
        zips = sorted(DOSSIER_STRAVA.glob("*.zip"))
        if len(zips) != 1:
            sys.exit(f"Attendu exactement 1 .zip dans {DOSSIER_STRAVA}, trouvé {len(zips)}. Utilise --zip.")
        chemin_zip = zips[0]
    if not sans_points:
        try:
            import fitdecode  # noqa: F401
        except ImportError:
            sys.exit("fitdecode absent : uv pip install fitdecode (ou --sans-points)")

    debut = datetime.now().isoformat(timespec="seconds")
    try:
        z = zipfile.ZipFile(chemin_zip)
        texte = z.read("activities.csv").decode("utf-8-sig")
    except (zipfile.BadZipFile, KeyError, OSError):
        sys.exit(f"{chemin_zip} n'est pas une archive Strava valide : il manque activities.csv à la racine du .zip. "
                 "Redemande l'export complet (Strava > Paramètres > Mon compte > Télécharger ou supprimer votre compte).")
    lignes = list(csv.reader(io.StringIO(texte)))
    if not lignes or not {"ID de l'activité", "Date de l'activité"} <= set(lignes[0]):
        sys.exit("Cet export Strava n'est pas en français (colonnes attendues : « ID de l'activité », « Date de l'activité »). "
                 "Passe ton compte Strava en français (Paramètres > Affichage > Langue), redemande l'export, puis relance l'import.")
    lc = LecteurCsvStrava(lignes[0])
    data = lignes[1:]
    if limite:
        data = data[:limite]
    noms_zip = set(z.namelist())

    stats = {"total": len(data), "importees": 0, "ignorees": 0, "avec_points": 0,
             "fit_ko": 0, "gpx_resume": 0, "points": 0}
    t0 = time.time()
    with connecter() as conn:
        deja = {r[0]: r[1] for r in conn.execute(
            "SELECT strava_id, a_points FROM activites WHERE strava_id IS NOT NULL")}
        for i, ligne in enumerate(data, 1):
            sid = int(lc.get(ligne, "ID de l'activité"))
            if not force and sid in deja and (deja[sid] or sans_points):
                stats["ignorees"] += 1
                continue
            aid = f"strava:{sid}"
            type_ = TYPES_STRAVA.get(lc.get(ligne, "Type d'activité"),
                                     lc.get(ligne, "Type d'activité").lower() or None)
            debut_utc = date_strava_utc(lc.get(ligne, "Date de l'activité"))
            fichier = lc.get(ligne, "Nom du fichier").strip()

            act = {
                "distance_m": num(lc.get(ligne, "Distance", 2)),
                "duree_s": num(lc.get(ligne, "Temps écoulé", 2)),
                "duree_mouvement_s": num(lc.get(ligne, "Durée de déplacement")),
                "fc_moy": num(lc.get(ligne, "Fréquence cardiaque moyenne")),
                "fc_max": num(lc.get(ligne, "Fréquence cardiaque max.", 2)),
                "denivele_pos_m": num(lc.get(ligne, "Dénivelé positif")),
                "calories": num(lc.get(ligne, "Calories")),
                "cadence_moy_spm": None,
            }
            cad = num(lc.get(ligne, "Cadence moyenne"))
            if cad and type_ in TYPES_COURSE:
                act["cadence_moy_spm"] = round(cad * 2, 1)  # Strava = cadence par pied
            duree_allure = act["duree_mouvement_s"]

            fit = None
            if not sans_points and fichier.endswith(".fit.gz") and fichier in noms_zip:
                try:
                    fit = lire_fit(gzip.decompress(z.read(fichier)))
                except Exception as e:  # fichier corrompu : on garde le résumé CSV
                    stats["fit_ko"] += 1
                    print(f"  ! {aid} .fit illisible ({e.__class__.__name__}), résumé CSV seul")
            elif fichier.endswith(".gpx.gz") or fichier.endswith(".gpx"):
                stats["gpx_resume"] += 1

            offset = fit["offset"] if fit else None
            s = fit["session"] if fit else None
            if s is not None:
                debut_utc = _utc(_val(s, "start_time")) or debut_utc
                act["distance_m"] = _val(s, "total_distance") or act["distance_m"]
                act["duree_s"] = _val(s, "total_elapsed_time") or act["duree_s"]
                act["fc_moy"] = _val(s, "avg_heart_rate") or act["fc_moy"]
                act["fc_max"] = _val(s, "max_heart_rate") or act["fc_max"]
                act["denivele_pos_m"] = _val(s, "total_ascent") or act["denivele_pos_m"]
                act["calories"] = _val(s, "total_calories") or act["calories"]
                if type_ in TYPES_COURSE:
                    act["cadence_moy_spm"] = (_cadence_spm(s, "avg_running_cadence", "avg_fractional_cadence")
                                              or _cadence_spm(s, "avg_cadence", "avg_fractional_cadence")
                                              or act["cadence_moy_spm"])
                duree_allure = _val(s, "total_timer_time") or duree_allure

            date_iso, off_min = iso_local(debut_utc, offset)
            meteo = {k: num(lc.get(ligne, c)) for k, c in [
                ("temperature_c", "Température selon les prévisions météo"),
                ("ressentie_c", "Température ressentie"),
                ("humidite_pct", "Humidité"),
                ("vent_ms", "Vitesse du vent"),
                ("rafale_ms", "Rafale de vent"),
                ("direction_vent_deg", "Direction du vent")]}
            meteo["conditions"] = lc.get(ligne, "Conditions météo").strip() or None  # code Strava, pas un libellé
            if meteo["humidite_pct"] is not None and meteo["humidite_pct"] <= 1:
                meteo["humidite_pct"] = round(meteo["humidite_pct"] * 100, 1)  # Strava = fraction 0-1

            conn.execute("DELETE FROM points WHERE activity_id = ?", (aid,))
            conn.execute("DELETE FROM laps WHERE activity_id = ?", (aid,))
            conn.execute("""
                INSERT INTO activites (activity_id, source, strava_id, date_debut, fuseau_offset_min,
                    type, nom, distance_m, duree_s, duree_mouvement_s, allure_moy_s_km, fc_moy, fc_max,
                    cadence_moy_spm, denivele_pos_m, calories, notes, a_points)
                VALUES (?, 'strava', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                ON CONFLICT(activity_id) DO UPDATE SET
                    date_debut=excluded.date_debut, fuseau_offset_min=excluded.fuseau_offset_min,
                    type=excluded.type, nom=excluded.nom, distance_m=excluded.distance_m,
                    duree_s=excluded.duree_s, duree_mouvement_s=excluded.duree_mouvement_s,
                    allure_moy_s_km=excluded.allure_moy_s_km, fc_moy=excluded.fc_moy,
                    fc_max=excluded.fc_max, cadence_moy_spm=excluded.cadence_moy_spm,
                    denivele_pos_m=excluded.denivele_pos_m, calories=excluded.calories,
                    notes=excluded.notes, a_points=0,
                    maj_le=datetime('now','localtime')
            """, (aid, sid, date_iso, off_min, type_, lc.get(ligne, "Nom de l'activité") or None,
                  act["distance_m"], act["duree_s"], act["duree_mouvement_s"],
                  allure_depuis(act["distance_m"], duree_allure) if type_ in TYPES_COURSE else None,
                  act["fc_moy"], act["fc_max"], act["cadence_moy_spm"], act["denivele_pos_m"],
                  act["calories"],
                  lc.get(ligne, "Description de l'activité").strip() or None))

            if any(v is not None for v in meteo.values()):
                conn.execute("""
                    INSERT OR REPLACE INTO meteo_activite (activity_id, source, conditions,
                        temperature_c, ressentie_c, humidite_pct, vent_ms, rafale_ms, direction_vent_deg)
                    VALUES (?, 'strava', ?, ?, ?, ?, ?, ?, ?)""",
                    (aid, meteo["conditions"], meteo["temperature_c"], meteo["ressentie_c"],
                     meteo["humidite_pct"], meteo["vent_ms"], meteo["rafale_ms"],
                     meteo["direction_vent_deg"]))

            if fit and fit["records"]:
                stats["points"] += inserer_fit(conn, aid, fit, debut_utc, type_)
                stats["avec_points"] += 1

            conn.commit()  # commit par activité : import reprenable s'il est interrompu
            stats["importees"] += 1
            if i % 25 == 0 or i == len(data):
                print(f"  {i}/{len(data)}  ({time.time() - t0:.0f} s)", flush=True)

        msg = ", ".join(f"{k}={v}" for k, v in stats.items())
        journaliser_synchro(conn, "import_strava", debut, "succes", msg, stats["importees"])
    print(f"Import Strava terminé en {time.time() - t0:.0f} s : {msg}")


# ---------------------------------------------------------------------------
# GARMIN : connexion et classification des erreurs
# ---------------------------------------------------------------------------
def _garmin_joignable() -> bool:
    import socket
    try:
        socket.getaddrinfo("connectapi.garmin.com", 443)
        return True
    except OSError:
        return False


def classer_erreur_garmin(err: BaseException) -> str:
    """'reseau' | 'auth' | 'limite_garmin' | 'autre'. Corrige la confusion de l'ancien pipeline,
    qui rangeait toute GarminConnectConnectionError (coupure réseau incluse) en 'tokens expirés'."""
    import requests
    from garminconnect import (GarminConnectAuthenticationError, GarminConnectConnectionError,
                               GarminConnectTooManyRequestsError)
    if isinstance(err, GarminConnectTooManyRequestsError):
        return "limite_garmin"
    cur: BaseException | None = err
    vus: set[int] = set()
    while cur is not None and id(cur) not in vus:  # cause réseau dans la chaîne d'exceptions ?
        vus.add(id(cur))
        if isinstance(cur, (requests.ConnectionError, requests.Timeout, ConnectionError, TimeoutError)):
            return "reseau"
        cur = cur.__cause__ or cur.__context__
    if isinstance(err, GarminConnectAuthenticationError):
        # garminconnect lève aussi cette erreur (« Failed to retrieve social profile ») quand le réseau est coupé,
        # typiquement au réveil du Mac : sans 401/403 explicite, on vérifie que Garmin est joignable avant d'accuser les jetons.
        if not any(code in str(err) for code in ("401", "403")) and not _garmin_joignable():
            return "reseau"
        return "auth"
    if isinstance(err, GarminConnectConnectionError):
        msg = str(err)
        if any(code in msg for code in ("401", "403")):
            return "auth"
        if any(m in msg.lower() for m in ("timed out", "timeout", "connection", "resolve", "network")):
            return "reseau"
    return "autre"


def connecter_garmin(interactif: bool) -> Any:
    """Reprend les jetons ~/.garminconnect. Sans jetons valides : login interactif si autorisé,
    sinon lève l'erreur d'origine (classée par classer_erreur_garmin)."""
    try:
        from garminconnect import Garmin, GarminConnectAuthenticationError
    except ImportError:
        sys.exit("garminconnect absent : uv pip install garminconnect curl_cffi")
    try:
        g = Garmin(retry_attempts=3, retry_min_wait=2.0, retry_max_wait=30.0)
        g.login(TOKENSTORE)
        return g
    except GarminConnectAuthenticationError:
        if not interactif:
            raise
    # Jetons absents ou refusés, et mode interactif : identifiants + MFA éventuelle
    from getpass import getpass
    print("Reconnexion Garmin nécessaire (jetons absents ou refusés).")
    g = Garmin(email=input("Email Garmin : ").strip(), password=getpass("Mot de passe Garmin : "),
               prompt_mfa=lambda: input("Code MFA (si demandé) : ").strip(),
               retry_attempts=3, retry_min_wait=2.0, retry_max_wait=30.0)
    g.login(TOKENSTORE)
    return g


def _cles(obj: Any, prefixe: str = "", profondeur: int = 2) -> list[str]:
    """Liste des chemins de clés d'un JSON (aperçu de structure)."""
    out: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            chemin = f"{prefixe}{k}"
            out.append(chemin)
            if profondeur > 1 and isinstance(v, (dict, list)):
                out += _cles(v, chemin + ".", profondeur - 1)
    elif isinstance(obj, list) and obj:
        out += _cles(obj[0], prefixe.rstrip(".") + "[0].", profondeur)
    return out


def garmin_check_seances() -> None:
    """Diagnostic : définitions Garmin (cibles prévues) des dernières séances structurées."""
    DOSSIER_DEBUG.mkdir(parents=True, exist_ok=True)
    with connecter_lecture() as conn:
        lst = conn.execute("""SELECT activity_id, garmin_id, nom, date_debut, workout_id FROM v_activites
                              WHERE workout_id IS NOT NULL ORDER BY date_debut DESC LIMIT 4""").fetchall()
    if not lst:
        sys.exit("Aucune activité avec workout_id en base : lance d'abord python cockpit.py sync")
    g = connecter_garmin(interactif=True)
    for a in lst:
        try:
            w = g.get_workout_by_id(a["workout_id"])
            nom_f = DOSSIER_DEBUG / f"garmin_workout_{a['garmin_id']}.json"
            nom_f.write_text(json.dumps({"activite": dict(a), "workout": w}, ensure_ascii=False, indent=1, default=str),
                             encoding="utf-8")
            print(f"  OK  {a['date_debut'][:10]} {a['nom'][:40]} -> {nom_f.name}")
        except Exception as e:
            print(f"  KO  {a['date_debut'][:10]} {a['nom'][:40]} : {e.__class__.__name__} ({classer_erreur_garmin(e)}) {str(e)[:120]}")


def garmin_check() -> None:
    """Diagnostic en lecture seule : un appel par endpoint, réponses brutes dans data/debug/."""
    DOSSIER_DEBUG.mkdir(parents=True, exist_ok=True)
    rapport: dict[str, Any] = {"horodatage": datetime.now().isoformat(timespec="seconds")}

    def sauver(nom: str, data: Any) -> None:
        (DOSSIER_DEBUG / f"garmin_{nom}.json").write_text(
            json.dumps(data, ensure_ascii=False, indent=1, default=str), encoding="utf-8")

    def etape(nom: str, fn: Any) -> Any:
        try:
            data = fn()
            sauver(nom, data)
            rapport[nom] = {"ok": True, "type": type(data).__name__,
                            "taille": len(data) if hasattr(data, "__len__") else None}
            print(f"  OK  {nom}")
            return data
        except Exception as e:  # diagnostic : on note et on continue
            rapport[nom] = {"ok": False, "classe": e.__class__.__name__,
                            "categorie": classer_erreur_garmin(e), "message": str(e)[:300]}
            print(f"  KO  {nom} : {e.__class__.__name__} ({classer_erreur_garmin(e)})")
            return None

    print("Connexion Garmin...")
    try:
        g = connecter_garmin(interactif=True)
    except Exception as e:
        rapport["connexion"] = {"ok": False, "classe": e.__class__.__name__,
                                "categorie": classer_erreur_garmin(e), "message": str(e)[:300]}
        sauver("rapport", rapport)
        sys.exit(f"Connexion impossible : {e.__class__.__name__} ({classer_erreur_garmin(e)})")
    rapport["connexion"] = {"ok": True}
    print("  OK  connexion")

    hier = (datetime.now() - timedelta(days=1)).date().isoformat()
    acts = etape("activites_page0", lambda: g.get_activities(0, 20)) or []
    if isinstance(acts, list) and acts:
        rapport["cles_activite"] = _cles(acts[0], profondeur=2)
        dernier = acts[0]["activityId"]
        etape("detail_activite", lambda: g.get_activity(dernier))
        etape("splits_derniere", lambda: g.get_activity_splits(dernier))
        etape("typedsplits_derniere", lambda: g.get_activity_typed_splits(dernier))
        # une séance structurée récente, si on en trouve une (laps avec étape de séance)
        for a in acts[1:20]:
            try:
                sp = g.get_activity_splits(a["activityId"])
            except Exception:
                continue
            laps = (sp or {}).get("lapDTOs") or []
            if laps and any(k in laps[0] for k in ("wktStepIndex", "intensityType", "workoutStepIndex")):
                sauver("splits_seance_structuree", sp)
                rapport["seance_structuree"] = {"activityId": a["activityId"],
                                                "nom": a.get("activityName"),
                                                "cles_lap": sorted(laps[0].keys())}
                print(f"  OK  séance structurée trouvée : {a.get('activityName')}")
                break
        try:
            brut = g.download_activity(dernier, dl_fmt=g.ActivityDownloadFormat.ORIGINAL)
            zf = zipfile.ZipFile(io.BytesIO(brut))
            fits = [n for n in zf.namelist() if n.lower().endswith(".fit")]
            info: dict[str, Any] = {"ok": True, "octets": len(brut), "fichiers": zf.namelist()}
            if fits:
                fit = lire_fit(zf.read(fits[0]))
                info.update({"records": len(fit["records"]), "laps": len(fit["laps"]),
                             "offset_min": fit["offset"].total_seconds() / 60 if fit["offset"] else None})
            rapport["download_original"] = info
            print(f"  OK  download_original ({len(brut)} octets)")
        except Exception as e:
            rapport["download_original"] = {"ok": False, "classe": e.__class__.__name__,
                                            "message": str(e)[:300]}
            print(f"  KO  download_original : {e.__class__.__name__}")
    # historique : combien d'activités depuis 2023 ?
    etape("activites_2023_page", lambda: g.get_activities_by_date("2023-01-01", "2023-01-31"))
    etape("sommeil_hier", lambda: g.get_sleep_data(hier))
    etape("resume_hier", lambda: g.get_user_summary(hier))
    etape("fc_hier", lambda: g.get_heart_rates(hier))
    etape("body_battery_hier", lambda: g.get_body_battery(hier))
    etape("hrv_hier", lambda: g.get_hrv_data(hier))
    sauver("rapport", rapport)
    print(f"Rapport : {DOSSIER_DEBUG / 'garmin_rapport.json'}")


# ---------------------------------------------------------------------------
# SYNCHRO GARMIN -> SQLite
# ---------------------------------------------------------------------------
TYPES_COURSE_GARMIN = TYPES_COURSE | {"track_running", "indoor_running", "street_running"}


def _d(dct: Any, *chemin: str) -> Any:
    """Accès défensif dct['a']['b']... -> None si absent."""
    cur = dct
    for k in chemin:
        if not isinstance(cur, dict) or k not in cur:
            return None
        cur = cur[k]
    return cur


def _positif(v: Any) -> Any:
    """Garmin renvoie -1/-2 pour 'pas assez de données' (stress) : -> None."""
    return None if isinstance(v, (int, float)) and v < 0 else v


def upsert_activite_garmin(conn: sqlite3.Connection, a: dict[str, Any]) -> tuple[str, str, float | None, str | None]:
    gid = int(a["activityId"])
    aid = f"garmin:{gid}"
    local = (a.get("startTimeLocal") or "").replace(" ", "T")[:19]
    gmt = (a.get("startTimeGMT") or "").replace(" ", "T")[:19]
    off = None
    if local and gmt:
        diff = datetime.fromisoformat(local) - datetime.fromisoformat(gmt)
        off = round(diff.total_seconds() / 900) * 15
    type_ = _d(a, "activityType", "typeKey")
    vit = a.get("averageSpeed")
    allure = (1000.0 / vit) if type_ in TYPES_COURSE_GARMIN and vit else None
    conn.execute("""
        INSERT INTO activites (activity_id, source, garmin_id, date_debut, fuseau_offset_min, type, nom,
            distance_m, duree_s, duree_mouvement_s, allure_moy_s_km, fc_moy, fc_max, cadence_moy_spm,
            denivele_pos_m, vo2max, calories, te_aerobie, te_anaerobie, te_label, charge_garmin, nom_garmin)
        VALUES (?, 'garmin', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(activity_id) DO UPDATE SET
            nom=excluded.nom, nom_garmin=excluded.nom_garmin, date_debut=excluded.date_debut, fuseau_offset_min=excluded.fuseau_offset_min,
            type=excluded.type, distance_m=excluded.distance_m, duree_s=excluded.duree_s,
            duree_mouvement_s=excluded.duree_mouvement_s, allure_moy_s_km=excluded.allure_moy_s_km,
            fc_moy=excluded.fc_moy, fc_max=excluded.fc_max, cadence_moy_spm=excluded.cadence_moy_spm,
            denivele_pos_m=excluded.denivele_pos_m, vo2max=excluded.vo2max, calories=excluded.calories,
            te_aerobie=excluded.te_aerobie, te_anaerobie=excluded.te_anaerobie,
            te_label=excluded.te_label, charge_garmin=excluded.charge_garmin,
            maj_le=datetime('now','localtime')
    """, (aid, gid, local, off, type_, a.get("activityName"), a.get("distance"),
          a.get("elapsedDuration") or a.get("duration"), a.get("movingDuration"), allure,
          a.get("averageHR"), a.get("maxHR"), a.get("averageRunningCadenceInStepsPerMinute"),
          a.get("elevationGain"), a.get("vO2MaxValue"), a.get("calories"),
          a.get("aerobicTrainingEffect"), a.get("anaerobicTrainingEffect"),
          a.get("trainingEffectLabel"), a.get("activityTrainingLoad"), a.get("activityName")))
    return aid, local, a.get("distance"), type_


def ressenti_garmin(d: dict[str, Any]) -> tuple[int | None, int | None, str | None]:
    """Questions de fin d'activité Garmin. directWorkoutRpe 10-100 -> effort 1-10 ;
    directWorkoutFeel 0/25/50/75/100 -> forme 1-5 (1 = très mal, 5 = très bien). Liste ou détail (summaryDTO)."""
    s = d.get("summaryDTO") if isinstance(d.get("summaryDTO"), dict) else {}
    rpe = d.get("directWorkoutRpe", s.get("directWorkoutRpe"))
    feel = d.get("directWorkoutFeel", s.get("directWorkoutFeel"))
    desc = d.get("description") or s.get("description")
    try:
        r = max(1, min(10, int(round(float(rpe) / 10)))) if rpe not in (None, "") else None
    except (TypeError, ValueError):
        r = None
    try:
        f = max(1, min(5, int(round(float(feel) / 25)) + 1)) if feel not in (None, "") else None
    except (TypeError, ValueError):
        f = None
    return r, f, (desc.strip()[:2000] if isinstance(desc, str) and desc.strip() else None)


def maj_ressenti(conn: sqlite3.Connection, aid: str, d: dict[str, Any], verifie: bool = False) -> bool:
    """Écrit le ressenti trouvé (sans jamais effacer une valeur connue). True si effort ou forme présent."""
    r, f, desc = ressenti_garmin(d)
    if r is None and f is None and desc is None and not verifie:
        return False
    conn.execute("""UPDATE activites SET rpe = coalesce(?, rpe), forme_ressentie = coalesce(?, forme_ressentie),
                    description_garmin = coalesce(?, description_garmin),
                    ressenti_verifie = CASE WHEN ? THEN ? ELSE ressenti_verifie END WHERE activity_id = ?""",
                 (r, f, desc, int(verifie), datetime.now().isoformat(timespec="seconds"), aid))
    return r is not None or f is not None


def recuperer_ressentis(depuis: str, max_details: int) -> int:
    """Rattrapage de l'historique : ressenti Garmin de chaque course depuis `depuis`. Reprend où il s'est arrêté."""
    init_db(bavard=False)
    conn = connecter()
    try:
        g = connecter_garmin(interactif=True)
    except Exception as e:
        print(f"Connexion Garmin impossible ({classer_erreur_garmin(e)}) : {e}", file=sys.stderr)
        return 1
    aujourdhui = datetime.now().date().isoformat()
    print(f"Liste des activités Garmin depuis le {depuis}...", flush=True)
    acts = g.get_activities_by_date(depuis, aujourdhui, sortorder="asc") or []
    connus = {r[0] for r in conn.execute("SELECT activity_id FROM activites WHERE source = 'garmin'")}
    trouves = 0
    for a in acts:
        aid = f"garmin:{int(a['activityId'])}"
        if aid in connus and maj_ressenti(conn, aid, a):
            trouves += 1
    conn.commit()
    print(f"  {len(acts)} activités lues, ressenti présent dans la liste pour {trouves}.", flush=True)
    reste = conn.execute("""SELECT activity_id, garmin_id FROM v_activites
                            WHERE source = 'garmin' AND est_course AND rpe IS NULL AND forme_ressentie IS NULL
                              AND ressenti_verifie IS NULL AND date_debut >= ? ORDER BY date_debut DESC""",
                         (depuis,)).fetchall()
    a_faire = reste[:max_details]
    print(f"Détail à consulter : {len(reste)} courses sans ressenti, {len(a_faire)} dans ce lancement...", flush=True)
    n_det = n_ok = 0
    for r in a_faire:
        try:
            det = g.get_activity(r["garmin_id"])
        except Exception as e:
            print(f"  arrêt ({classer_erreur_garmin(e)}) : {str(e)[:150]}", flush=True)
            break
        n_det += 1
        if maj_ressenti(conn, r["activity_id"], det, verifie=True):
            n_ok += 1
        conn.commit()
        if n_det % 25 == 0:
            print(f"  {n_det}/{len(a_faire)}", flush=True)
        time.sleep(0.8)
    tot = conn.execute("SELECT count(rpe), count(forme_ressentie), count(*) FROM v_activites WHERE est_course").fetchone()
    print(f"Terminé : {n_ok} ressentis de plus via le détail. En base : effort sur {tot[0]} courses, "
          f"forme sur {tot[1]}, sur {tot[2]} courses au total.")
    if len(reste) > n_det:
        print(f"Il reste {len(reste) - n_det} courses à consulter : relance la même commande.")
    return 0


def capteur_fc_garmin(d: dict[str, Any]) -> str | None:
    """Capteur de FC déclaré par Garmin dans le détail d'une activité (get_activity).
    'brassard' : un capteur Bluetooth de type FC est listé dans metadataDTO.sensors ; 'poignet' : détail lu, aucun capteur ;
    None : détail absent ou illisible (on ne conclut pas)."""
    meta = d.get("metadataDTO") if isinstance(d, dict) else None
    if not isinstance(meta, dict):
        return None
    capteurs = meta.get("sensors")
    if not capteurs:
        return "poignet"
    if isinstance(capteurs, list):
        for c in capteurs:
            if isinstance(c, dict) and str(c.get("bleDeviceType") or "").upper() == "HEART_RATE":
                return "brassard"
    return "poignet"


def maj_capteur_fc(conn: sqlite3.Connection, aid: str, d: dict[str, Any]) -> str | None:
    """Écrit le capteur de FC trouvé dans le détail Garmin (jamais d'effacement si le détail est illisible)."""
    c = capteur_fc_garmin(d)
    if c is not None:
        conn.execute("UPDATE activites SET capteur_fc = ? WHERE activity_id = ?", (c, aid))
    return c


def recuperer_capteurs(depuis: str, max_details: int) -> int:
    """Rattrapage : capteur de FC (brassard ou poignet) des courses Garmin depuis `depuis`. Reprend où il s'est arrêté."""
    init_db(bavard=False)
    conn = connecter()
    try:
        g = connecter_garmin(interactif=True)
    except Exception as e:
        print(f"Connexion Garmin impossible ({classer_erreur_garmin(e)}) : {e}", file=sys.stderr)
        return 1
    reste = conn.execute("""SELECT activity_id, garmin_id FROM v_activites
                            WHERE source = 'garmin' AND est_course AND capteur_fc IS NULL AND date_debut >= ?
                            ORDER BY date_debut DESC""", (depuis,)).fetchall()
    a_faire = reste[:max_details]
    print(f"Capteur FC à vérifier : {len(reste)} courses depuis le {depuis}, {len(a_faire)} dans ce lancement...", flush=True)
    n_det = 0
    compte = {"brassard": 0, "poignet": 0}
    for r in a_faire:
        try:
            det = g.get_activity(r["garmin_id"])
        except Exception as e:
            print(f"  arrêt ({classer_erreur_garmin(e)}) : {str(e)[:150]}", flush=True)
            break
        n_det += 1
        c = maj_capteur_fc(conn, r["activity_id"], det)
        if c:
            compte[c] += 1
        conn.commit()
        if n_det % 25 == 0:
            print(f"  {n_det}/{len(a_faire)}", flush=True)
        time.sleep(0.8)
    print(f"Terminé : {compte['brassard']} sorties avec brassard, {compte['poignet']} au poignet.")
    if len(reste) > n_det:
        print(f"Il reste {len(reste) - n_det} courses à vérifier : relance la même commande.")
    return 0


NOM_PAR_DEFAUT = re.compile(
    r"^((Course à pied|Vélo|Marche|Randonnée|Elliptique|Natation)( sur tapis( roulant)?)?"
    r" (le matin|le midi|dans l'après-midi|en soirée|la nuit|de nuit)"
    r"|(Morning|Lunch|Afternoon|Evening|Night) (Run|Ride|Walk|Hike|Swim))$", re.IGNORECASE)


def rattacher_strava(conn: sqlite3.Connection, aid: str, date_iso: str, distance: float | None) -> str | None:
    """Dédoublonnage Garmin <-> Strava. Une sortie Strava est le jumeau de la fiche Garmin si :
      (a) départ à ±2 min, quelle que soit la distance (tapis recalibré, GPS recalculé par Strava), ou
      (b) même jour, distance à ±2 %, et Strava sans fichier détaillé (saisie manuelle, heure approximative).
    Le jumeau Strava est marqué doublon_de (masqué dans v_activites, jamais supprimé).
    Nom : le nom Strava s'il est personnalisé, sinon le nom Garmin. Description Strava reprise.
    Points, laps et météo Strava transférés si la fiche Garmin n'en a pas."""
    r = conn.execute("""
        SELECT activity_id, nom, notes, a_points FROM activites
        WHERE source = 'strava' AND (doublon_de = :aid OR (doublon_de IS NULL AND (
              abs(julianday(date_debut) - julianday(:d)) * 86400 <= 120
              OR (substr(date_debut, 1, 10) = substr(:d, 1, 10) AND a_points = 0
                  AND distance_m IS NOT NULL AND :dist IS NOT NULL
                  AND abs(distance_m - :dist) <= 0.02 * :dist))))
        ORDER BY (doublon_de = :aid) DESC, abs(julianday(date_debut) - julianday(:d)) LIMIT 1
    """, {"aid": aid, "d": date_iso, "dist": distance}).fetchone()
    if r is None:
        return None
    sid = r["activity_id"]
    conn.execute("UPDATE activites SET doublon_de = ? WHERE activity_id = ?", (aid, sid))
    nom_strava = (r["nom"] or "").strip()
    if nom_strava and not NOM_PAR_DEFAUT.match(nom_strava):
        conn.execute("UPDATE activites SET nom = ? WHERE activity_id = ?", (nom_strava, aid))
    else:
        conn.execute("UPDATE activites SET nom = coalesce(nom_garmin, nom) WHERE activity_id = ?", (aid,))
    if r["notes"]:
        conn.execute("UPDATE activites SET notes = coalesce(notes, ?) WHERE activity_id = ?", (r["notes"], aid))
    a_pts_garmin = conn.execute("SELECT a_points FROM activites WHERE activity_id = ?", (aid,)).fetchone()[0]
    if r["a_points"] and not a_pts_garmin:
        conn.execute("DELETE FROM laps WHERE activity_id = ?", (aid,))
        conn.execute("DELETE FROM points WHERE activity_id = ?", (aid,))
        conn.execute("UPDATE laps SET activity_id = ? WHERE activity_id = ?", (aid, sid))
        conn.execute("UPDATE points SET activity_id = ? WHERE activity_id = ?", (aid, sid))
        conn.execute("UPDATE activites SET a_points = 1 WHERE activity_id = ?", (aid,))
        conn.execute("UPDATE activites SET a_points = 0 WHERE activity_id = ?", (sid,))
    elif r["a_points"] and a_pts_garmin:
        # Garmin a déjà son détail (téléchargé) : le détail Strava est redondant
        conn.execute("DELETE FROM laps WHERE activity_id = ?", (sid,))
        conn.execute("DELETE FROM points WHERE activity_id = ?", (sid,))
        conn.execute("UPDATE activites SET a_points = 0 WHERE activity_id = ?", (sid,))
    if not conn.execute("SELECT 1 FROM meteo_activite WHERE activity_id = ?", (aid,)).fetchone():
        conn.execute("UPDATE meteo_activite SET activity_id = ? WHERE activity_id = ?", (aid, sid))
    return sid


def relire_laps(chemin_zip: Path | None) -> None:
    """Réécrit les laps des fiches Garmin depuis le .fit de leur jumeau Strava (étapes de séance,
    intensité warmup/active/recovery). Les points ne sont pas touchés. Aucun appel réseau."""
    init_db(bavard=False)
    if chemin_zip is None:
        zips = sorted(DOSSIER_STRAVA.glob("*.zip"))
        if len(zips) != 1:
            sys.exit(f"Attendu exactement 1 .zip dans {DOSSIER_STRAVA}, trouvé {len(zips)}.")
        chemin_zip = zips[0]
    z = zipfile.ZipFile(chemin_zip)
    lignes = list(csv.reader(io.StringIO(z.read("activities.csv").decode("utf-8-sig"))))
    lc = LecteurCsvStrava(lignes[0])
    fichier_par_sid = {int(lc.get(l, "ID de l'activité")): lc.get(l, "Nom du fichier").strip() for l in lignes[1:]}
    t0 = time.time()
    n = maj = 0
    with connecter() as conn:
        paires = conn.execute("""
            SELECT g.activity_id aid, g.type, s.strava_id sid FROM activites g
            JOIN activites s ON s.doublon_de = g.activity_id AND s.source = 'strava'
            WHERE g.source = 'garmin'""").fetchall()
        for p in paires:
            n += 1
            f = fichier_par_sid.get(p["sid"], "")
            if not f.endswith(".fit.gz"):
                continue
            fit = lire_fit(gzip.decompress(z.read(f)))
            t_dep = _utc(_val(fit["session"], "start_time")) if fit["session"] else None
            if t_dep and fit["laps"]:
                inserer_fit(conn, p["aid"], fit, t_dep, p["type"], avec_points=False)
                maj += 1
            if n % 50 == 0:
                conn.commit()
                print(f"  {n}/{len(paires)}  ({time.time() - t0:.0f} s)", flush=True)
        conn.commit()
        nb_struct = conn.execute("""SELECT COUNT(DISTINCT activity_id) FROM laps
                                    WHERE etape_seance IS NOT NULL AND etape_seance > 0""").fetchone()[0]
    print(f"Laps relus : {maj} activités en {time.time() - t0:.0f} s. "
          f"Activités avec étapes de séance (index > 0) : {nb_struct}")


def synchroniser_jour(conn: sqlite3.Connection, g: Any, jour: str) -> None:
    sl = g.get_sleep_data(jour) or {}
    ds = sl.get("dailySleepDTO") or {}
    if ds.get("sleepTimeSeconds"):
        m = lambda v: round(v / 60, 1) if isinstance(v, (int, float)) else None  # noqa: E731
        conn.execute("""
            INSERT OR REPLACE INTO sommeil (date, score, duree_totale_min, profond_min, leger_min,
                paradoxal_min, eveil_min, hrv_moy, spo2_moy, stress_moyen_nuit, hrv_statut, respiration_moy)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (ds.get("calendarDate") or jour, _d(ds, "sleepScores", "overall", "value"),
             m(ds.get("sleepTimeSeconds")), m(ds.get("deepSleepSeconds")), m(ds.get("lightSleepSeconds")),
             m(ds.get("remSleepSeconds")), m(ds.get("awakeSleepSeconds")), sl.get("avgOvernightHrv"),
             ds.get("averageSpO2Value"), _positif(ds.get("avgSleepStress")), sl.get("hrvStatus"),
             ds.get("averageRespirationValue")))
    r = g.get_user_summary(jour) or {}
    vals = (r.get("totalSteps"), r.get("restingHeartRate"), _positif(r.get("averageStressLevel")),
            r.get("bodyBatteryLowestValue"), r.get("bodyBatteryHighestValue"),
            round(r["totalDistanceMeters"] / 1000, 2) if isinstance(r.get("totalDistanceMeters"), (int, float)) else None,
            r.get("totalKilocalories"))
    if any(v is not None for v in vals):
        conn.execute("""
            INSERT OR REPLACE INTO sante_quotidienne (date, pas, fc_repos, stress_moyen, body_battery_min,
                body_battery_max, distance_totale_km, calories_totales) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (jour, *vals))


def synchroniser_garmin(depuis: str | None, sante_depuis: str | None, silencieux: bool,
                        sans_points: bool, max_telechargements: int, client: Any = None) -> int:
    """0 = succès, 1 = échec (authentification ou autre), 2 = partiel (interrompu, relançable),
    3 = réseau indisponible (jetons non en cause) : le lanceur automatique réessaie plus tard."""
    init_db(bavard=False)
    debut = datetime.now().isoformat(timespec="seconds")
    dire = (lambda *a: None) if silencieux else (lambda *a: print(*a, flush=True))
    conn = connecter()
    stats = {"activites": 0, "nouvelles": 0, "rattachees_strava": 0, "telechargees": 0,
             "points": 0, "seances_structurees": 0, "jours_sante": 0}
    aujourdhui = datetime.now().date()

    try:
        g = client or connecter_garmin(interactif=not silencieux)
    except Exception as e:
        cat = classer_erreur_garmin(e)
        conseil = {"reseau": "réseau indisponible (jetons non en cause), relance plus tard",
                   "auth": "jetons refusés : relance une fois SANS --silencieux pour te reconnecter",
                   "limite_garmin": "limite de requêtes Garmin : attends quelques heures"}.get(cat, str(e)[:200])
        brut = f"{e.__class__.__name__}: {str(e)[:300]}"  # pour trancher jetons ou réseau au réveil du Mac
        journaliser_synchro(conn, "garmin", debut, "echec", f"connexion : {conseil} | brut : {brut}", 0, cat)
        print(f"Synchro Garmin en échec ({cat}) : {conseil}", file=sys.stderr)
        return 3 if cat == "reseau" else 1

    if depuis is None:
        der = conn.execute("SELECT max(substr(date_debut,1,10)) FROM activites WHERE source='garmin'").fetchone()[0]
        depuis = (datetime.fromisoformat(der).date() - timedelta(days=2)).isoformat() if der else "2023-01-01"
    if sante_depuis is None:
        der = conn.execute("SELECT max(date) FROM sommeil").fetchone()[0]
        sante_depuis = ((datetime.fromisoformat(der).date() - timedelta(days=2)) if der
                        else aujourdhui - timedelta(days=180)).isoformat()

    try:
        dire(f"Activités depuis le {depuis}...")
        acts = g.get_activities_by_date(depuis, aujourdhui.isoformat(), sortorder="asc") or []
        existants = {r[0] for r in conn.execute("SELECT activity_id FROM activites WHERE source='garmin'")}
        for n, a in enumerate(acts, 1):
            aid, date_iso, dist, type_ = upsert_activite_garmin(conn, a)
            maj_ressenti(conn, aid, a)
            stats["activites"] += 1
            nouvelle = aid not in existants
            stats["nouvelles"] += int(nouvelle)
            if rattacher_strava(conn, aid, date_iso, dist):
                stats["rattachees_strava"] += 1
            a_pts = conn.execute("SELECT a_points, workout_id, rpe, capteur_fc FROM activites WHERE activity_id=?", (aid,)).fetchone()
            # .fit d'origine : seulement les courses sans points (pas de doublon Strava avec détail)
            if (not sans_points and not a_pts["a_points"] and type_ in TYPES_COURSE_GARMIN
                    and not a.get("manualActivity")  # saisie manuelle : .fit sans enregistrement
                    and stats["telechargees"] < max_telechargements):
                brut = g.download_activity(a["activityId"], dl_fmt=g.ActivityDownloadFormat.ORIGINAL)
                zf = zipfile.ZipFile(io.BytesIO(brut))
                fits = [x for x in zf.namelist() if x.lower().endswith(".fit")]
                if fits:
                    fit = lire_fit(zf.read(fits[0]))
                    t0 = _utc(_val(fit["session"], "start_time")) if fit["session"] else None
                    t0 = t0 or datetime.fromisoformat(a["startTimeGMT"].replace(" ", "T")).replace(tzinfo=timezone.utc)
                    stats["points"] += inserer_fit(conn, aid, fit, t0, type_)
                    stats["telechargees"] += 1
                time.sleep(1.0)
            # 1 appel détail : séance structurée (45 derniers jours) et ressenti Garmin (7 derniers jours)
            recent45 = date_iso[:10] >= (aujourdhui - timedelta(days=45)).isoformat()
            recent7 = date_iso[:10] >= (aujourdhui - timedelta(days=7)).isoformat()
            if type_ in TYPES_COURSE_GARMIN and ((a_pts["workout_id"] is None and recent45)
                                                 or (a_pts["rpe"] is None and recent7)
                                                 or (a_pts["capteur_fc"] is None and recent7)):
                det = g.get_activity(a["activityId"])
                maj_capteur_fc(conn, aid, det)
                wid = _d(det, "metadataDTO", "associatedWorkoutId")
                if wid and a_pts["workout_id"] is None:
                    conn.execute("UPDATE activites SET workout_id = ? WHERE activity_id = ?", (wid, aid))
                    stats["seances_structurees"] += 1
                maj_ressenti(conn, aid, det, verifie=True)
            conn.commit()
            if n % 50 == 0:
                dire(f"  {n}/{len(acts)} activités")

        # séances déjà injectées par l'utilisateur qui entrent dans la fenêtre de la montre
        if "poussee_montre" in colonnes(conn, "seances_prevues"):
            a_pousser = conn.execute("""SELECT id, garmin_workout_id, titre FROM seances_prevues
                                        WHERE statut = 'envoyee' AND garmin_workout_id IS NOT NULL AND poussee_montre IS NULL
                                          AND date BETWEEN ? AND ?""",
                                     (aujourdhui.isoformat(), (aujourdhui + timedelta(days=FENETRE_MONTRE_J)).isoformat())).fetchall()
            stats["poussees_montre"] = 0
            for x in a_pousser:
                try:
                    g.push_workout_to_device(x["garmin_workout_id"])
                    conn.execute("UPDATE seances_prevues SET poussee_montre = ? WHERE id = ?",
                                 (datetime.now().isoformat(timespec="seconds"), x["id"]))
                    conn.commit()
                    stats["poussees_montre"] += 1
                except Exception as e:
                    dire(f"  ! poussée sur la montre impossible pour « {x['titre']} » : {e}")
        jours = []
        j = datetime.fromisoformat(sante_depuis).date()
        while j <= aujourdhui:
            jours.append(j.isoformat())
            j += timedelta(days=1)
        dire(f"Sommeil et santé : {len(jours)} jours depuis le {sante_depuis}...")
        for k, jour in enumerate(jours, 1):
            synchroniser_jour(conn, g, jour)
            conn.commit()
            stats["jours_sante"] += 1
            if len(jours) > 10:
                time.sleep(0.3)
            if k % 30 == 0:
                dire(f"  {k}/{len(jours)} jours")
        try:
            stats["equipements"] = synchroniser_equipement(conn, g)
            conn.commit()
        except Exception as e:  # l'équipement ne doit jamais bloquer la synchro des sorties
            stats["equipements"] = f"erreur {e.__class__.__name__}"
            dire(f"  ! équipement non lu : {str(e)[:150]}")
        try:
            stats["predictions"] = synchroniser_predictions(conn, g)
            conn.commit()
        except Exception as e:  # le prédicteur ne doit jamais bloquer la synchro des sorties
            stats["predictions"] = f"erreur {e.__class__.__name__}"
            dire(f"  ! prédictions de course non lues : {str(e)[:150]}")
    except Exception as e:
        conn.commit()
        cat = classer_erreur_garmin(e) if e.__class__.__module__.startswith(("garminconnect", "requests")) \
            or isinstance(e, (ConnectionError, TimeoutError)) else "donnees"
        msg = f"interrompue ({e.__class__.__name__}: {str(e)[:150]}) ; " + ", ".join(f"{k}={v}" for k, v in stats.items())
        journaliser_synchro(conn, "garmin", debut, "partiel", msg, stats["activites"], cat)
        print(f"Synchro Garmin partielle ({cat}) : {msg}. Relance : elle reprend où elle s'est arrêtée.",
              file=sys.stderr)
        return 3 if cat == "reseau" else 2

    classer_activites(conn, [f"garmin:{a['activityId']}" for a in acts] or None) if acts else None
    msg = ", ".join(f"{k}={v}" for k, v in stats.items())
    journaliser_synchro(conn, "garmin", debut, "succes", msg, stats["activites"])
    conn.execute("UPDATE etat_synchro SET nb_jours = ? WHERE id = (SELECT max(id) FROM etat_synchro)",
                 (stats["jours_sante"],))
    conn.commit()
    print(f"Synchro Garmin OK : {msg}")
    return 0


# ---------------------------------------------------------------------------
# ÉQUIPEMENT (source : Garmin uniquement)
# ---------------------------------------------------------------------------
def _premier(d: dict[str, Any], *cles: str) -> Any:
    for c in cles:
        if d.get(c) not in (None, ""):
            return d[c]
    return None


def synchroniser_predictions(conn: sqlite3.Connection, g: Any) -> int:
    """Prédicteur de course de Garmin (5 km, 10 km, semi, marathon) : un point par jour, temps en secondes.
    Première fois : 365 jours (l'API refuse plus d'un an d'écart). Ensuite : depuis le dernier jour connu moins 7 jours.
    Les jours sans aucun temps valide sont ignorés. Format réel relevé le 21/11/2026 (outils/sonder_predictions.py)."""
    auj = datetime.now().date()
    der = conn.execute("SELECT max(jour) FROM predictions_course").fetchone()[0]
    limite = auj - timedelta(days=365)
    depuis = max(datetime.fromisoformat(der).date() - timedelta(days=7), limite) if der else limite

    def secondes(v: Any) -> int | None:
        return int(round(v)) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else None

    n = 0
    for x in g.get_race_predictions(depuis.isoformat(), auj.isoformat(), "daily") or []:
        jour = str((x or {}).get("calendarDate") or "")[:10]
        t = [secondes(x.get(c)) for c in ("time5K", "time10K", "timeHalfMarathon", "timeMarathon")] if jour else []
        if not jour or not any(t):
            continue
        conn.execute("""INSERT INTO predictions_course (jour, t5k_s, t10k_s, semi_s, marathon_s, maj_le)
                        VALUES (?,?,?,?,?, datetime('now','localtime'))
                        ON CONFLICT(jour) DO UPDATE SET t5k_s=excluded.t5k_s, t10k_s=excluded.t10k_s,
                          semi_s=excluded.semi_s, marathon_s=excluded.marathon_s, maj_le=excluded.maj_le""", (jour, *t))
        n += 1
    return n


def synchroniser_equipement(conn: sqlite3.Connection, g: Any) -> int:
    """Chaussures, semelles, etc. depuis Garmin Connect (actifs et retirés) avec leur kilométrage.
    Les noms de champs de l'API Garmin ne sont pas documentés : lecture défensive, JSON brut conservé."""
    objets: list[dict[str, Any]] = []
    for statut in ("ACTIVE", "RETIRED"):
        debut = 0
        while True:
            r = g.get_gear_list(start=debut, limit=50, gear_statuses=[statut])
            lst = r if isinstance(r, list) else (_premier(r or {}, "gearList", "list", "items") or [])
            for x in lst:
                x["_statut"] = statut
            objets += lst
            if len(lst) < 50:
                break
            debut += 50
    for x in objets:
        uuid = str(_premier(x, "uuid", "gearUuid", "gearPk") or "")
        if not uuid:
            continue
        st: dict[str, Any] = {}
        for u in (uuid, uuid.replace("-", "")):
            try:
                st = g.get_gear_stats(u) or {}
                break
            except Exception:
                continue
        metres = _premier(st, "totalDistance") or _premier(x, "totalDistance", "usageDistanceMeters", "distance")
        statut = str(_premier(x, "gearStatus", "gearStatusName", "status") or x["_statut"]).lower()
        conn.execute("""INSERT INTO equipements (uuid, type, marque, modele, nom, statut, date_debut, date_fin, km_max,
                                                 km_total, nb_activites, notes, brut, maj_le)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?, datetime('now','localtime'))
                        ON CONFLICT(uuid) DO UPDATE SET type=excluded.type, marque=excluded.marque, modele=excluded.modele,
                          nom=excluded.nom, statut=excluded.statut, date_debut=excluded.date_debut, date_fin=excluded.date_fin,
                          km_max=excluded.km_max, km_total=excluded.km_total, nb_activites=excluded.nb_activites,
                          notes=excluded.notes, brut=excluded.brut, maj_le=excluded.maj_le""",
                     (uuid, _premier(x, "gearType", "gearTypeName"), _premier(x, "brand", "gearMakeName"),
                      _premier(x, "model", "gearModelName", "customMakeModel"), _premier(x, "name", "displayName"),
                      "retire" if "retir" in statut else "actif",
                      str(_premier(x, "firstUseDate", "dateBegin") or "")[:10] or None,
                      str(_premier(x, "retiredDate", "dateEnd", "maxUsageDate") or "")[:10] or None,
                      (_premier(x, "maxUsageDistanceMeters", "maximumMeters") or 0) / 1000 or None,
                      round(float(metres) / 1000, 1) if metres is not None else None,
                      _premier(st, "totalActivities") or _premier(x, "totalActivities", "activityCount"),
                      _premier(x, "notes"), json.dumps({"objet": x, "stats": st}, ensure_ascii=False, default=str)))
    return len(objets)


def donnees_equipement() -> list[dict[str, Any]]:
    with connecter_lecture() as conn:
        lignes = [dict(r) for r in conn.execute("""SELECT uuid, type, marque, modele, nom, statut, date_debut, date_fin,
                                                          km_max, km_total, nb_activites, notes, maj_le FROM equipements
                                                   ORDER BY statut = 'retire', date_debut DESC""")]
    for e in lignes:
        txt = f"{e['nom'] or ''} {e['modele'] or ''} {e['notes'] or ''}".lower()
        e["categorie"] = ("semelles" if any(m in txt for m in ("semelle", "insole", "orthè", "orthe", "podo")) else
                          "chaussures" if (e["type"] or "").upper() == "SHOES" else "autre")
    return lignes


# ---------------------------------------------------------------------------
# STRAVA : complément de Garmin (nom, commentaire, note privée, effort ressenti), via l'API officielle
# ---------------------------------------------------------------------------
FICHIER_STRAVA = RACINE / "data" / "strava.json"
STRAVA_API = "https://www.strava.com/api/v3"


def _strava_enregistrer(cfg: dict[str, Any]) -> None:
    import os
    FICHIER_STRAVA.parent.mkdir(parents=True, exist_ok=True)
    FICHIER_STRAVA.write_text(json.dumps(cfg, indent=1), encoding="utf-8")
    os.chmod(FICHIER_STRAVA, 0o600)


def _strava_jeton() -> str:
    import requests
    cfg = json.loads(FICHIER_STRAVA.read_text(encoding="utf-8"))
    if cfg.get("expires_at", 0) < time.time() + 120:
        r = requests.post("https://www.strava.com/oauth/token", timeout=30, data={
            "client_id": cfg["client_id"], "client_secret": cfg["client_secret"],
            "grant_type": "refresh_token", "refresh_token": cfg["refresh_token"]})
        r.raise_for_status()
        t = r.json()
        cfg.update({k: t[k] for k in ("access_token", "refresh_token", "expires_at")})
        _strava_enregistrer(cfg)
    return cfg["access_token"]


def _strava_get(chemin: str, params: dict[str, Any] | None = None) -> Any:
    import requests
    r = requests.get(STRAVA_API + chemin, params=params, timeout=30,
                     headers={"Authorization": f"Bearer {_strava_jeton()}"})
    r.raise_for_status()
    return r.json()


def connecter_strava() -> int:
    """Réglage unique : autorise le cockpit à lire tes sorties Strava (lecture seule)."""
    import requests
    from urllib.parse import parse_qs, urlparse
    print("Connexion du cockpit à Strava (lecture seule). Étape préalable, une seule fois :\n"
          "  sur https://www.strava.com/settings/api, crée une application\n"
          "  (nom : Cockpit Running, site : http://localhost, domaine de rappel : localhost).\n")
    cid = input("Client ID : ").strip()
    secret = input("Client Secret : ").strip()
    url = (f"https://www.strava.com/oauth/authorize?client_id={cid}&response_type=code"
           "&redirect_uri=http://localhost/strava&approval_prompt=force&scope=read,activity:read_all")
    print(f"\nOuvre ce lien, clique « Autoriser ». Ton navigateur affichera une page d'erreur : c'est normal.\n{url}\n")
    retour = input("Colle ici l'adresse complète de cette page d'erreur : ").strip()
    code = (parse_qs(urlparse(retour).query).get("code") or [retour])[0]
    r = requests.post("https://www.strava.com/oauth/token", timeout=30, data={
        "client_id": cid, "client_secret": secret, "code": code, "grant_type": "authorization_code"})
    if r.status_code != 200:
        print(f"Échec ({r.status_code}) : {r.text[:300]}", file=sys.stderr)
        return 1
    t = r.json()
    _strava_enregistrer({"client_id": cid, "client_secret": secret, "access_token": t["access_token"],
                         "refresh_token": t["refresh_token"], "expires_at": t["expires_at"]})
    nom = (t.get("athlete") or {}).get("firstname", "")
    print(f"Strava connecté{(' pour ' + nom) if nom else ''}. Les synchros récupèrent désormais tes commentaires.")
    return 0


def synchroniser_strava(silencieux: bool, jours: int = 21) -> int:
    """Après Garmin : relit les sorties Strava des `jours` derniers jours et complète leur jumelle Garmin.
    Garmin reste la source des chiffres ; Strava apporte nom personnalisé, commentaire, note privée, effort ressenti.
    Ne fait jamais échouer la synchro : le résultat est journalisé (périmètre 'strava')."""
    import requests
    dire = (lambda *a: None) if silencieux else (lambda *a: print(*a, flush=True))
    if not FICHIER_STRAVA.exists():
        dire("Strava non connecté (facultatif) : python cockpit.py strava-connecter")
        return 0
    init_db(bavard=False)
    conn = connecter()
    debut = datetime.now().isoformat(timespec="seconds")
    stats: dict[str, Any] = {"strava": 0, "rapprochees": 0, "commentaires": 0, "strava_seules": 0, "garmin_seules": 0}
    try:
        apres = int((datetime.now() - timedelta(days=jours)).timestamp())
        acts, page = [], 1
        while True:
            lot = _strava_get("/athlete/activities", {"after": apres, "per_page": 100, "page": page})
            acts += lot
            if len(lot) < 100:
                break
            page += 1
        vues, seules = set(), []
        for a in acts:
            stats["strava"] += 1
            sid, local = str(a["id"]), str(a.get("start_date_local") or "")[:19]
            r = conn.execute("SELECT doublon_de FROM activites WHERE strava_id = ? AND doublon_de IS NOT NULL", (int(sid),)).fetchone() \
                or conn.execute("""SELECT activity_id FROM activites WHERE source = 'garmin'
                                   AND abs(julianday(date_debut) - julianday(?)) * 86400 <= 120
                                   ORDER BY abs(julianday(date_debut) - julianday(?)) LIMIT 1""", (local, local)).fetchone()
            if not r:
                seules.append(f"{a.get('name')} ({local[:10]})")
                continue
            aid = r[0]
            d = _strava_get(f"/activities/{sid}")
            time.sleep(0.3)
            desc = (d.get("description") or "").strip() or None
            privee = (d.get("private_note") or "").strip() or None
            effort = d.get("perceived_exertion")
            conn.execute("""UPDATE activites SET strava_ref = ?, notes = coalesce(?, notes), note_privee = coalesce(?, note_privee),
                            rpe_strava = coalesce(?, rpe_strava), strava_maj = ? WHERE activity_id = ?""",
                         (sid, desc, privee, effort, debut, aid))
            nom = (d.get("name") or "").strip()
            if nom and not NOM_PAR_DEFAUT.match(nom):
                conn.execute("UPDATE activites SET nom = ? WHERE activity_id = ?", (nom, aid))
            vues.add(aid)
            stats["rapprochees"] += 1
            stats["commentaires"] += int(bool(desc or privee))
            conn.commit()
        g_seules = [f"{x['nom']} ({x['date_debut'][:10]})" for x in conn.execute(
            """SELECT activity_id, nom, date_debut FROM v_activites WHERE source = 'garmin' AND est_course AND date_debut >= ?""",
            ((datetime.now() - timedelta(days=jours)).isoformat(),)) if x["activity_id"] not in vues]
        stats["strava_seules"], stats["garmin_seules"] = len(seules), len(g_seules)
        msg = ", ".join(f"{k}={v}" for k, v in stats.items())
        if seules:
            msg += " ; sur Strava seulement : " + ", ".join(seules[:5])
        if g_seules:
            msg += " ; sur Garmin seulement : " + ", ".join(g_seules[:5])
        journaliser_synchro(conn, "strava", debut, "succes", msg[:900], stats["strava"])
        print(f"Synchro Strava OK : {msg}")
    except requests.HTTPError as e:
        code = getattr(e.response, "status_code", None)
        cat = "auth" if code in (400, 401, 403) else "limite_garmin" if code == 429 else "autre"
        conseil = {"auth": "accès refusé : relance python cockpit.py strava-connecter",
                   "limite_garmin": "limite de requêtes Strava, réessaie dans 15 minutes"}.get(cat, str(e)[:200])
        journaliser_synchro(conn, "strava", debut, "echec", conseil, stats["strava"], cat)
        print(f"Synchro Strava en échec : {conseil}", file=sys.stderr)
    except Exception as e:
        cat = "reseau" if isinstance(e, (requests.ConnectionError, requests.Timeout)) else "autre"
        journaliser_synchro(conn, "strava", debut, "echec", f"{e.__class__.__name__}: {str(e)[:200]}", stats["strava"], cat)
        print(f"Synchro Strava en échec ({cat}) : {e}", file=sys.stderr)
    return 0


# ---------------------------------------------------------------------------
# WITHINGS : balance Body Smart (poids, composition), via l'API publique officielle (OAuth 2.0, usage personnel)
# ---------------------------------------------------------------------------
FICHIER_WITHINGS = RACINE / "data" / "withings.json"   # hors git : client_id, secret, jetons
WITHINGS_API = "https://wbsapi.withings.net"
WITHINGS_AUTORISATION = "https://account.withings.com/oauth2_user/authorize2"
WITHINGS_REDIRECT = ""   # à renseigner si tu crées ta propre application Withings (developer.withings.com)
# meastype Withings -> colonne de mesures_corps (valeur réelle = value × 10^unit)
WITHINGS_TYPES = {1: "poids_kg", 5: "masse_maigre_kg", 6: "mg_pct", 8: "masse_grasse_kg", 11: "fc_debout",
                  76: "muscle_kg", 77: "eau_kg", 88: "os_kg", 170: "graisse_viscerale", 226: "metabolisme_kcal"}
ECART_MAX_KG = 3.0   # pesée écartée si elle s'éloigne de plus de 3 kg de ta médiane sur ±15 jours (autre membre du foyer)


class ErreurWithings(RuntimeError):
    def __init__(self, statut: int, message: str):
        super().__init__(f"Withings statut {statut} : {message}")
        self.statut = statut


def _withings_enregistrer(cfg: dict[str, Any]) -> None:
    import os
    FICHIER_WITHINGS.parent.mkdir(parents=True, exist_ok=True)
    FICHIER_WITHINGS.write_text(json.dumps(cfg, indent=1), encoding="utf-8")
    os.chmod(FICHIER_WITHINGS, 0o600)


def _withings_post(chemin: str, donnees: dict[str, Any], jeton: str | None = None) -> dict[str, Any]:
    """Appel Withings : toujours POST, réponse {"status": 0, "body": ...} ; status != 0 = erreur métier."""
    import requests
    r = requests.post(WITHINGS_API + chemin, data=donnees, timeout=30,
                      headers={"Authorization": f"Bearer {jeton}"} if jeton else None)
    r.raise_for_status()
    d = r.json()
    if d.get("status") != 0:
        raise ErreurWithings(int(d.get("status") or -1), str(d.get("error") or d)[:200])
    return d.get("body") or {}


def _withings_jetons(cfg: dict[str, Any], corps: dict[str, Any]) -> None:
    cfg.update({"access_token": corps["access_token"], "refresh_token": corps["refresh_token"],
                "expires_at": int(time.time()) + int(corps.get("expires_in") or 10800), "userid": corps.get("userid")})


def _withings_jeton() -> str:
    """Jeton d'accès valide (3 h) ; renouvelé avec le refresh token (12 mois), qui change à chaque renouvellement."""
    cfg = json.loads(FICHIER_WITHINGS.read_text(encoding="utf-8"))
    if cfg.get("expires_at", 0) < time.time() + 120:
        corps = _withings_post("/v2/oauth2", {"action": "requesttoken", "grant_type": "refresh_token",
                                              "client_id": cfg["client_id"], "client_secret": cfg["client_secret"],
                                              "refresh_token": cfg["refresh_token"]})
        _withings_jetons(cfg, corps)
        _withings_enregistrer(cfg)
    return cfg["access_token"]


def _code_depuis(retour: str) -> tuple[str | None, str | None]:
    """Extrait code et state d'une adresse collée (éventuellement réencodée par la protection Vercel), ou d'un code nu."""
    from urllib.parse import unquote
    t = (retour or "").strip()
    for _ in range(3):
        m = re.search(r"[?&]code=([^&#\s]+)", t)
        if m:
            st = re.search(r"[?&]state=([^&#\s]+)", t)
            return m.group(1), (st.group(1) if st else None)
        t = unquote(t)
    return (t, None) if re.fullmatch(r"[A-Za-z0-9._-]{10,}", t) else (None, None)


def connecter_withings() -> int:
    """Réglage unique : autorise le cockpit à lire tes pesées Withings (lecture seule, scope user.metrics)."""
    import getpass
    import secrets
    import webbrowser
    from urllib.parse import urlencode
    if not WITHINGS_REDIRECT:
        print("Withings n'est pas configuré dans ce paquet : il faut ta propre application sur developer.withings.com "
              "et une page publique pour son URL de rappel. Le reste du cockpit marche sans.", file=sys.stderr)
        return 1
    print("Connexion du cockpit à Withings (lecture seule de tes mesures de balance).\n"
          f"Prérequis : une application sur developer.withings.com avec l'URL de rappel {WITHINGS_REDIRECT}\n")
    ancien = json.loads(FICHIER_WITHINGS.read_text(encoding="utf-8")) if FICHIER_WITHINGS.exists() else {}
    cid = input(f"Client ID{' [Entrée = garder l’actuel]' if ancien.get('client_id') else ''} : ").strip() or ancien.get("client_id", "")
    secret = getpass.getpass(f"Client Secret (ne s'affiche pas){' [Entrée = garder l’actuel]' if ancien.get('client_secret') else ''} : ").strip() \
        or ancien.get("client_secret", "")
    if not cid or not secret:
        print("Client ID et Client Secret obligatoires.", file=sys.stderr)
        return 1
    etat = secrets.token_urlsafe(12)
    url = WITHINGS_AUTORISATION + "?" + urlencode({"response_type": "code", "client_id": cid, "scope": "user.metrics",
                                                   "redirect_uri": WITHINGS_REDIRECT, "state": etat})
    print("\nJ'ouvre la page Withings dans ton navigateur (sinon, ouvre ce lien) :\n" + url + "\n\n"
          "Clique « Autoriser ». Tu arrives sur une page d'erreur 404 : c'est normal.\n"
          "ATTENTION : le code n'est valable que 30 secondes. Copie tout de suite l'adresse de la page (Cmd+L, Cmd+C)\n"
          "et colle-la ici (Cmd+V, Entrée).\n")
    try:
        webbrowser.open(url)
    except Exception:
        pass
    code, etat_recu = _code_depuis(input("Adresse de la page d'erreur : "))
    if not code:
        print("Aucun code trouvé dans ce que tu as collé. Relance : python cockpit.py withings-connecter", file=sys.stderr)
        return 1
    if etat_recu and etat_recu != etat:
        print("Réponse Withings inattendue (state différent) : relance la commande.", file=sys.stderr)
        return 1
    cfg = {"client_id": cid, "client_secret": secret, "derniere_maj": 0}
    try:
        _withings_jetons(cfg, _withings_post("/v2/oauth2", {"action": "requesttoken", "grant_type": "authorization_code",
                                                            "client_id": cid, "client_secret": secret, "code": code,
                                                            "redirect_uri": WITHINGS_REDIRECT}))
    except ErreurWithings as e:
        print(f"Échec : {e}. Le code a sans doute expiré (30 s) : relance et colle plus vite.", file=sys.stderr)
        return 1
    _withings_enregistrer(cfg)
    print("Withings connecté. Import de tout ton historique de pesées…")
    return synchroniser_withings(silencieux=False, complet=True)


def _recalculer_ecarts(conn: sqlite3.Connection) -> int:
    """Marque les pesées à écarter : attribution ambiguë (balance partagée) ou poids loin de ta tendance."""
    import statistics as st
    lignes = conn.execute("SELECT grpid, jour, attrib, poids_kg FROM mesures_corps ORDER BY date_heure").fetchall()
    fiables = [(datetime.fromisoformat(r["jour"]).toordinal(), r["poids_kg"], r["grpid"]) for r in lignes
               if r["poids_kg"] is not None and r["attrib"] != 1]
    n = 0
    for r in lignes:
        motif = None
        if r["attrib"] == 1:
            motif = "attribution ambiguë (balance partagée)"
        elif r["poids_kg"] is not None:
            j = datetime.fromisoformat(r["jour"]).toordinal()
            voisins = [p for (o, p, g) in fiables if abs(o - j) <= 15 and g != r["grpid"]]
            if len(voisins) >= 5:
                med = st.median(voisins)
                if abs(r["poids_kg"] - med) > ECART_MAX_KG:
                    motif = f"{r['poids_kg'] - med:+.1f} kg par rapport à ta médiane sur ±15 jours ({med:.1f} kg)".replace(".", ",")
        conn.execute("UPDATE mesures_corps SET ecartee = ?, motif_ecart = ? WHERE grpid = ?", (int(bool(motif)), motif, r["grpid"]))
        n += int(bool(motif))
    return n


def synchroniser_withings(silencieux: bool, complet: bool = False) -> int:
    """Récupère les pesées Withings (nouvelles ou modifiées depuis la dernière synchro ; tout l'historique si complet).
    Ne fait jamais échouer la synchro : le résultat est journalisé (périmètre 'withings')."""
    import requests
    dire = (lambda *a: None) if silencieux else (lambda *a: print(*a, flush=True))
    if not FICHIER_WITHINGS.exists():
        dire("Withings non connecté (facultatif) : python cockpit.py withings-connecter")
        return 0
    init_db(bavard=False)
    conn = connecter()
    debut = datetime.now().isoformat(timespec="seconds")
    n = 0
    try:
        cfg = json.loads(FICHIER_WITHINGS.read_text(encoding="utf-8"))
        depart = int(time.time())
        params: dict[str, Any] = {"action": "getmeas", "category": 1,
                                  "meastypes": ",".join(str(t) for t in WITHINGS_TYPES)}
        if complet or not cfg.get("derniere_maj"):
            params.update({"startdate": 1262304000, "enddate": depart})   # depuis 2010 : tout l'historique
        else:
            params["lastupdate"] = int(cfg["derniere_maj"]) - 3600          # marge d'une heure
        avant = conn.execute("SELECT count(*) FROM mesures_corps").fetchone()[0]
        while True:
            corps = _withings_post("/measure", params, _withings_jeton())
            fuseau = ZoneInfo(corps.get("timezone") or "Europe/Paris")
            for g in corps.get("measuregrps") or []:
                v: dict[str, Any] = {}
                for m in g.get("measures") or []:
                    col = WITHINGS_TYPES.get(m.get("type"))
                    if col:
                        v[col] = round(m["value"] * 10 ** m["unit"], 3)
                if not v:
                    continue
                quand = datetime.fromtimestamp(int(g["date"]), tz=fuseau).replace(tzinfo=None)
                cols = list(WITHINGS_TYPES.values())
                conn.execute(f"""INSERT INTO mesures_corps (grpid, date_heure, jour, attrib, {', '.join(cols)}, maj_le)
                                 VALUES (?, ?, ?, ?, {', '.join('?' for _ in cols)}, datetime('now','localtime'))
                                 ON CONFLICT(grpid) DO UPDATE SET date_heure = excluded.date_heure, jour = excluded.jour,
                                 attrib = excluded.attrib, {', '.join(f'{c} = excluded.{c}' for c in cols)}, maj_le = excluded.maj_le""",
                             (int(g["grpid"]), quand.isoformat(timespec="seconds"), quand.date().isoformat(), g.get("attrib"),
                              *[v.get(c) for c in cols]))
                n += 1
            if not corps.get("more"):
                break
            params["offset"] = corps.get("offset")
        nouvelles = conn.execute("SELECT count(*) FROM mesures_corps").fetchone()[0] - avant
        ecartees = _recalculer_ecarts(conn)
        conn.commit()
        cfg = json.loads(FICHIER_WITHINGS.read_text(encoding="utf-8"))   # relu : les jetons ont pu être renouvelés
        cfg["derniere_maj"] = depart
        _withings_enregistrer(cfg)
        msg = f"mesures={n}, nouvelles={nouvelles}, ecartees_total={ecartees}"
        journaliser_synchro(conn, "withings", debut, "succes", msg, n)
        dire(f"Synchro Withings OK : {msg}")
    except ErreurWithings as e:
        cat = "auth" if e.statut in (100, 101, 102, 200, 300, 301, 302, 303, 304, 305, 306, 401) else \
            "limite" if e.statut == 601 else "autre"
        conseil = {"auth": "accès refusé : relance python cockpit.py withings-connecter",
                   "limite": "limite de requêtes Withings, réessaie dans une heure"}.get(cat, str(e)[:200])
        journaliser_synchro(conn, "withings", debut, "echec", conseil, n, cat)
        print(f"Synchro Withings en échec : {conseil}", file=sys.stderr)
    except Exception as e:
        cat = "reseau" if isinstance(e, (requests.ConnectionError, requests.Timeout)) else "autre"
        journaliser_synchro(conn, "withings", debut, "echec", f"{e.__class__.__name__}: {str(e)[:200]}", n, cat)
        print(f"Synchro Withings en échec ({cat}) : {e}", file=sys.stderr)
    return 0


def donnees_predictions() -> dict[str, Any]:
    """Prédictions de course Garmin : valeur la plus récente et série quotidienne (366 jours au plus), temps en secondes."""
    vide: dict[str, Any] = {"version_api": VERSION_API, "actuel": None, "serie": []}
    with connecter_lecture() as conn:
        try:
            lignes = [dict(r) for r in conn.execute(
                "SELECT jour, t5k_s, t10k_s, semi_s, marathon_s FROM predictions_course ORDER BY jour")]
        except sqlite3.OperationalError:   # base pas encore migrée (serve relancé avant init)
            return vide
    if not lignes:
        return vide
    return {"version_api": VERSION_API, "actuel": lignes[-1], "serie": lignes[-366:]}


def donnees_corps() -> dict[str, Any]:
    """Première pesée fiable de chaque jour, moyennes glissantes 7 j et tendance sur 28 j."""
    vide = {"version_api": VERSION_API, "connecte": FICHIER_WITHINGS.exists(), "jours": [], "dernieres": [],
            "resume": None, "synchro": None}
    with connecter_lecture() as conn:
        try:
            brutes = [dict(r) for r in conn.execute("""SELECT * FROM mesures_corps WHERE poids_kg IS NOT NULL
                                                       ORDER BY date_heure""")]
        except sqlite3.OperationalError:   # base pas encore migrée (serve relancé avant init)
            return vide
        s = conn.execute("""SELECT fin, statut, message FROM etat_synchro WHERE perimetre = 'withings'
                            ORDER BY id DESC LIMIT 1""").fetchone()
    vide["synchro"] = dict(s) if s else None
    if not brutes:
        return vide
    par_jour: dict[str, dict[str, Any]] = {}
    for m in brutes:
        if not m["ecartee"] and m["jour"] not in par_jour:
            par_jour[m["jour"]] = m
    jours = sorted(par_jour)
    ordi = {j: datetime.fromisoformat(j).toordinal() for j in jours}

    def moy7(j: str, col: str) -> float | None:
        vals = [par_jour[k][col] for k in jours if 0 <= ordi[j] - ordi[k] <= 6 and par_jour[k][col] is not None]
        return round(sum(vals) / len(vals), 2) if vals else None

    serie = []
    for j in jours:
        m = par_jour[j]
        serie.append({"jour": j, "heure": m["date_heure"][11:16], "poids": m["poids_kg"], "poids_7j": moy7(j, "poids_kg"),
                      "mg_pct": m["mg_pct"], "masse_maigre": m["masse_maigre_kg"], "muscle": m["muscle_kg"],
                      "muscle_7j": moy7(j, "muscle_kg"), "eau": m["eau_kg"], "os": m["os_kg"],
                      "visceral": m["graisse_viscerale"], "fc_debout": m["fc_debout"], "metabolisme": m["metabolisme_kcal"]})
    dern = serie[-1]
    il_y_a = next((x for x in reversed(serie) if ordi[dern["jour"]] - ordi[x["jour"]] >= 28), None)
    resume = {"dernier": dern, "premiere_date": jours[0], "nb_jours": len(jours), "nb_mesures": len(brutes),
              "nb_ecartees": sum(1 for m in brutes if m["ecartee"]), "reference_28j": il_y_a,
              "delta_poids_28j": round(dern["poids_7j"] - il_y_a["poids_7j"], 2) if il_y_a and il_y_a["poids_7j"] else None,
              "delta_muscle_28j": round(dern["muscle_7j"] - il_y_a["muscle_7j"], 2)
              if il_y_a and il_y_a["muscle_7j"] and dern["muscle_7j"] else None}
    dernieres = [{k: m[k] for k in ("date_heure", "poids_kg", "mg_pct", "muscle_kg", "attrib", "ecartee", "motif_ecart")}
                 for m in brutes[-20:]][::-1]
    vide.update({"jours": serie, "dernieres": dernieres, "resume": resume})
    return vide


HEURE_MAX_MATIN = 10   # seules les pesées faites avant 10h comptent pour le signal (le poids monte dans la journée)
JOURS_REF_POIDS = 30   # référence : tes 5 dernières pesées du matin sur 30 jours (pesées espacées), au moins 3
NB_REF_POIDS, MIN_REF_POIDS = 5, 3


def _poids_du_matin(j: date) -> tuple[float, float] | None:
    """(pesée du matin du jour, moyenne de tes 5 dernières pesées du matin sur 30 jours) si au moins 3 de référence."""
    with connecter_lecture() as conn:
        try:
            rows = conn.execute("""SELECT jour, poids_kg FROM mesures_corps WHERE ecartee = 0 AND poids_kg IS NOT NULL
                                   AND jour BETWEEN ? AND ? AND CAST(substr(date_heure, 12, 2) AS INTEGER) < ?
                                   ORDER BY date_heure""",
                                ((j - timedelta(days=JOURS_REF_POIDS)).isoformat(), j.isoformat(), HEURE_MAX_MATIN)).fetchall()
        except sqlite3.OperationalError:
            return None
    premiere: dict[str, float] = {}
    for r in rows:
        premiere.setdefault(r["jour"], r["poids_kg"])
    cur = premiere.pop(j.isoformat(), None)
    refs = list(premiere.values())[-NB_REF_POIDS:]   # jours triés par date : les plus récentes
    if cur is None or len(refs) < MIN_REF_POIDS:
        return None
    return cur, sum(refs) / len(refs)


# ---------------------------------------------------------------------------
# ENTRETIEN : doublons Garmin/Strava restés non marqués, sauvegarde quotidienne hors du dossier du projet
# ---------------------------------------------------------------------------
DOSSIER_SAUVEGARDES = Path("~/Sauvegardes/cockpit-running").expanduser()
SAUVEGARDES_JOURS, SAUVEGARDES_SEMAINES = 7, 4


def rattraper_doublons(conn: sqlite3.Connection) -> int:
    """Marque les sorties Strava encore visibles alors qu'une fiche Garmin a le même départ (±2 min) et la même distance (±2 %).
    Cas rare : rattacher_strava ne rattache qu'un jumeau par fiche Garmin. Rien n'est supprimé (doublon_de)."""
    paires = conn.execute("""
        SELECT s.activity_id AS sid, g.activity_id AS gid FROM activites s JOIN activites g
          ON g.source = 'garmin' AND g.doublon_de IS NULL
         AND abs(julianday(s.date_debut) - julianday(g.date_debut)) * 86400 <= 120
         AND s.distance_m IS NOT NULL AND g.distance_m IS NOT NULL AND abs(s.distance_m - g.distance_m) <= 0.02 * g.distance_m
        WHERE s.source = 'strava' AND s.doublon_de IS NULL""").fetchall()
    for p in paires:
        conn.execute("UPDATE activites SET doublon_de = ? WHERE activity_id = ? AND doublon_de IS NULL", (p["gid"], p["sid"]))
    conn.commit()
    return len(paires)


def _sauvegardes_a_garder(noms: list[str]) -> set[str]:
    """Les 7 plus récentes + la plus ancienne de chacune des 4 dernières semaines ISO présentes."""
    tri = sorted(noms, reverse=True)
    garder = set(tri[:SAUVEGARDES_JOURS])
    semaines: dict[tuple[int, int], str] = {}
    for n in tri:
        try:
            iso = datetime.strptime(n[8:18], "%Y-%m-%d").isocalendar()
        except ValueError:
            garder.add(n)   # nom inattendu : on n'y touche pas
            continue
        semaines[(iso[0], iso[1])] = n   # tri décroissant : la dernière écrite est la plus ancienne de la semaine
    for cle in sorted(semaines, reverse=True)[:SAUVEGARDES_SEMAINES]:
        garder.add(semaines[cle])
    return garder


def sauvegarder(silencieux: bool, forcer: bool = False) -> int:
    """Une archive par jour dans ~/Sauvegardes/cockpit-running : copie cohérente de la base (API de sauvegarde SQLite),
    jetons Strava/Withings, référentiel, liaison Vercel. Ne fait jamais échouer la synchro (périmètre 'sauvegarde')."""
    import os
    import tarfile
    import tempfile
    dire = (lambda *a: None) if silencieux else (lambda *a: print(*a, flush=True))
    debut = datetime.now().isoformat(timespec="seconds")
    cible = DOSSIER_SAUVEGARDES / f"cockpit_{datetime.now().date().isoformat()}.tar.gz"
    if cible.exists() and not forcer:
        dire(f"Sauvegarde du jour déjà faite : {cible}")
        return 0
    conn = connecter()
    try:
        DOSSIER_SAUVEGARDES.mkdir(parents=True, exist_ok=True)
        os.chmod(DOSSIER_SAUVEGARDES, 0o700)
        with tempfile.TemporaryDirectory() as tmp:
            copie = Path(tmp) / "cockpit.db"
            dst = sqlite3.connect(copie)
            with connecter_lecture() as src:
                src.backup(dst)
            etat = dst.execute("PRAGMA quick_check").fetchone()[0]
            dst.close()
            if etat != "ok":
                raise RuntimeError(f"copie de la base invalide : {etat}")
            partiel = cible.with_suffix(".partiel")
            with tarfile.open(partiel, "w:gz", compresslevel=6) as tar:
                tar.add(copie, arcname="data/db/cockpit.db")
                for chemin in (FICHIER_STRAVA, FICHIER_WITHINGS, DOSSIER_REFERENTIEL, DOSSIER_MOBILE / ".vercel",
                               DOSSIER_MOBILE / ".protection_ok", DOSSIER_MOBILE / ".vercel_bin"):
                    if chemin.exists():
                        tar.add(chemin, arcname=str(chemin.relative_to(RACINE)))
            os.chmod(partiel, 0o600)   # contient des jetons
            os.replace(partiel, cible)
        archives = [f.name for f in DOSSIER_SAUVEGARDES.glob("cockpit_*.tar.gz")]
        garder = _sauvegardes_a_garder(archives)
        for n in archives:
            if n not in garder:
                (DOSSIER_SAUVEGARDES / n).unlink()
        msg = f"{cible} ({cible.stat().st_size / 1e6:.0f} Mo), {len(garder)} archives conservées"
        journaliser_synchro(conn, "sauvegarde", debut, "succes", msg, None)
        dire(f"Sauvegarde OK : {msg}")
    except Exception as e:
        journaliser_synchro(conn, "sauvegarde", debut, "echec", f"{e.__class__.__name__}: {str(e)[:300]}", None, "autre")
        print(f"Sauvegarde en échec : {e}", file=sys.stderr)
    return 0


def entretien(silencieux: bool) -> None:
    """Après chaque synchro : doublons puis sauvegarde. Jamais bloquant."""
    try:
        with connecter() as conn:
            n = rattraper_doublons(conn)
        if n and not silencieux:
            print(f"Doublons Garmin/Strava marqués : {n}", flush=True)
    except sqlite3.Error as e:
        print(f"Doublons non traités : {e}", file=sys.stderr)
    try:  # records (1 km, 5 km, 10 km, semi, marathon) des nouvelles sorties : jamais bloquant
        with connecter() as conn:
            for rp in detecter_records(conn):
                print(f"Record à valider : {rp['libelle']}", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"Records non traités : {e}", file=sys.stderr)
    sauvegarder(silencieux)


# ---------------------------------------------------------------------------
# PAGE MOBILE EN LECTURE SEULE (Vercel) : générée après chaque synchro, déployée si le projet est lié et protégé
# ---------------------------------------------------------------------------
MODELE_MOBILE = RACINE / "static" / "mobile.html"
MARQUE_MOBILE = "cockpit-running-mobile-v1"


def generer_mobile() -> Path:
    """Écrit data/mobile/index.html (+ icônes) avec une photo des données du moment. Aucune action possible depuis la page."""
    import shutil
    acc = donnees_accueil(nb_sorties=8)
    with connecter_lecture() as conn:
        ids = [r[0] for r in conn.execute("""SELECT id FROM coach_messages WHERE auteur = 'coach' ORDER BY id DESC LIMIT 3""")]
        coach = [_coach_ligne(conn, i) for i in ids]
        prochaines = []
        for p in acc.get("prochaines") or []:
            p = dict(p)
            r = conn.execute("SELECT contenu_json, but, distance_prevue_m FROM seances_prevues WHERE id = ?",
                             (p.get("id"),)).fetchone()
            if r:
                try:
                    contenu = json.loads(r[0] or "{}")
                except ValueError:
                    contenu = {}
                p.update({"etapes": contenu.get("etapes") or [], "vma": contenu.get("vma"), "but": r[1],
                          "distance_prevue_m": r[2]})
            prochaines.append(p)
        acc["prochaines"] = prochaines
    for m in coach:
        m["propositions"] = [{"titre": x.get("titre"), "statut": x.get("statut")} for x in m.get("propositions") or []]
    donnees = {"genere_le": datetime.now().isoformat(timespec="minutes"), "marque": MARQUE_MOBILE,
               "accueil": {k: acc.get(k) for k in ("semaine_courante", "cible_hebdo_km", "forme", "prochaines", "sorties",
                                                    "annee", "dernier_succes")},
               "coach": coach, "hall": donnees_hall_of_fame(), "sante": donnees_sante(), "nutrition": donnees_nutrition(),
               "corps": donnees_corps().get("resume")}
    for k in ("courses",):
        for c in donnees["hall"][k]:
            c.pop("activity_id", None)
    html = MODELE_MOBILE.read_text(encoding="utf-8").replace(
        "/*DONNEES*/null", json.dumps(donnees, ensure_ascii=False, default=str).replace("</", "<\\/"))
    DOSSIER_MOBILE.mkdir(parents=True, exist_ok=True)
    (DOSSIER_MOBILE / "index.html").write_text(html, encoding="utf-8")
    for f in ("icone.svg", "icone-180.png", "icone-192.png", "icone-512.png"):
        shutil.copy(RACINE / "static" / f, DOSSIER_MOBILE / f)
    (DOSSIER_MOBILE / "manifest.webmanifest").write_text(json.dumps({
        "name": "Cockpit Running", "short_name": "Cockpit", "start_url": "/", "display": "standalone",
        "background_color": "#15181d", "theme_color": "#15181d",
        "icons": [{"src": "/icone-192.png", "sizes": "192x192", "type": "image/png"},
                  {"src": "/icone-512.png", "sizes": "512x512", "type": "image/png"}]}), encoding="utf-8")
    return DOSSIER_MOBILE / "index.html"


CHEMIN_VERCEL = DOSSIER_MOBILE / ".vercel_bin"   # chemin de vercel retenu lors d'un lancement depuis le Terminal ou l'interface


def _vercel() -> str | None:
    """Trouve la CLI vercel, y compris sous launchd (PATH minimal : /usr/bin:/bin:/usr/sbin:/sbin).

    Ordre : PATH courant (et on mémorise le chemin trouvé), chemin mémorisé, emplacements usuels (npm global, Homebrew, nvm)."""
    import shutil
    trouve = shutil.which("vercel")
    if trouve:
        try:
            if not CHEMIN_VERCEL.exists() or CHEMIN_VERCEL.read_text(encoding="utf-8").strip() != trouve:
                DOSSIER_MOBILE.mkdir(parents=True, exist_ok=True)
                CHEMIN_VERCEL.write_text(trouve, encoding="utf-8")
        except OSError:
            pass
        return trouve
    candidats: list[Path] = []
    try:
        candidats.append(Path(CHEMIN_VERCEL.read_text(encoding="utf-8").strip()))
    except OSError:
        pass
    candidats += [Path("~/.npm-global/bin/vercel").expanduser(), Path("/opt/homebrew/bin/vercel"), Path("/usr/local/bin/vercel")]
    candidats += sorted(Path("~/.nvm/versions/node").expanduser().glob("*/bin/vercel"), reverse=True)
    return next((str(p) for p in candidats if str(p) not in ("", ".") and p.exists()), None)


def _env_vercel() -> dict[str, str]:
    import os
    env = dict(os.environ)
    v = _vercel()
    if v:  # vercel est un script node (#!/usr/bin/env node) : son dossier (où node est installé à côté) doit être dans le PATH
        dossiers = [str(Path(v).parent), str(Path(v).resolve().parent), "/opt/homebrew/bin", "/usr/local/bin"]
        actuel = env.get("PATH", "").split(":")
        env["PATH"] = ":".join(dict.fromkeys([d for d in dossiers if d not in actuel] + actuel))
    ca = Path("~/proxy-root-ca.pem").expanduser()
    actuel = env.get("NODE_EXTRA_CA_CERTS")
    if ca.exists() and (not actuel or not Path(actuel).expanduser().exists()):
        env["NODE_EXTRA_CA_CERTS"] = str(ca)  # proxy d'entreprise (chemin configuré absent) ; jamais NODE_TLS_REJECT_UNAUTHORIZED=0
    return env


def _deployer_vercel() -> list[str]:
    import subprocess
    r = subprocess.run([_vercel(), "deploy", "--prod", "--yes"], cwd=DOSSIER_MOBILE, capture_output=True, text=True,
                       timeout=240, env=_env_vercel())
    if r.returncode != 0:
        raise RuntimeError(f"vercel deploy a échoué : {(r.stderr or r.stdout).strip()[-400:]}")
    return sorted(set(re.findall(r"https://[\w.-]+\.vercel\.app", r.stdout + r.stderr)))


def _protege(urls: list[str]) -> tuple[bool, str]:
    """Vrai si aucune adresse ne sert la page sans connexion Vercel."""
    import requests
    for u in urls:
        try:
            r = requests.get(u, timeout=20, allow_redirects=True)
        except requests.RequestException as e:
            return False, f"{u} injoignable ({e.__class__.__name__}) : impossible de vérifier"
        if r.status_code == 200 and MARQUE_MOBILE in r.text:
            return False, f"{u} est PUBLIQUE"
    return (True, "protégée") if urls else (False, "aucune adresse renvoyée par vercel")


def lier_mobile() -> int:
    """Réglage unique : lie data/mobile à un projet Vercel et vérifie la protection AVANT toute donnée."""
    import subprocess
    if not _vercel():
        print("Outil Vercel absent. Installe-le : npm install -g vercel, puis : vercel login", file=sys.stderr)
        return 1
    DOSSIER_MOBILE.mkdir(parents=True, exist_ok=True)
    (DOSSIER_MOBILE / ".protection_ok").unlink(missing_ok=True)
    print("1/3 Liaison au projet Vercel. Choisis « créer un nouveau projet », nom conseillé : cockpit-running-mobile.\n")
    if subprocess.run([_vercel(), "link"], cwd=DOSSIER_MOBILE, env=_env_vercel()).returncode != 0:
        return 1
    input("\n2/3 Sur vercel.com : projet › Settings › Deployment Protection : choisis « Vercel Authentication »\n"
          "    avec la portée « All Deployments », puis enregistre. Appuie sur Entrée quand c'est fait. ")
    print("\n3/3 Vérification avec une page SANS données...")
    (DOSSIER_MOBILE / "index.html").write_text(f"<!doctype html><title>Cockpit</title><p>Vérification de la protection. {MARQUE_MOBILE}</p>",
                                               encoding="utf-8")
    urls = _deployer_vercel()
    ok, detail = _protege(urls)
    if not ok:
        print(f"PROTECTION NON ACTIVE : {detail}. Aucune donnée n'a été publiée. Active la protection puis relance : "
              "python cockpit.py mobile-lier", file=sys.stderr)
        return 1
    (DOSSIER_MOBILE / ".protection_ok").write_text(datetime.now().isoformat(timespec="seconds"), encoding="utf-8")
    print(f"Protection vérifiée. Publication de tes données... ")
    return publier_mobile(silencieux=False)


def publier_mobile(silencieux: bool) -> int:
    """Génère la page ; la déploie seulement si le projet est lié ET la protection vérifiée. Ne bloque jamais la synchro."""
    dire = (lambda *a: None) if silencieux else (lambda *a: print(*a, flush=True))
    debut = datetime.now().isoformat(timespec="seconds")
    try:
        generer_mobile()
    except Exception as e:
        dire(f"Page mobile non générée : {e}")
        return 0
    if not (DOSSIER_MOBILE / ".vercel").exists() or not (DOSSIER_MOBILE / ".protection_ok").exists():
        dire("Page mobile générée dans data/mobile (pas encore publiée : python cockpit.py mobile-lier)")
        return 0
    conn = connecter()
    if not _vercel():  # page liée mais CLI introuvable (cas de launchd) : on le trace au lieu de se taire
        journaliser_synchro(conn, "mobile", debut, "echec",
                            "CLI vercel introuvable : lance une fois 'python cockpit.py mobile' dans le Terminal "
                            "pour mémoriser son chemin", None, "autre")
        dire("Page mobile non publiée : CLI vercel introuvable (lance une fois : python cockpit.py mobile)")
        return 0
    try:
        urls = _deployer_vercel()
        ok, detail = _protege(urls)
        if not ok:  # la protection a sauté : on écrase tout de suite la page par une page vide, puis on suspend
            (DOSSIER_MOBILE / ".protection_ok").unlink(missing_ok=True)
            (DOSSIER_MOBILE / "index.html").write_text("<!doctype html><title>Cockpit</title><p>Page suspendue.</p>",
                                                       encoding="utf-8")
            try:
                _deployer_vercel()
            except Exception as e:
                detail += f" ; ÉCHEC du retrait ({e}) : supprime le déploiement sur vercel.com"
            journaliser_synchro(conn, "mobile", debut, "echec", f"ALERTE protection : {detail}", None, "autre")
            print(f"ALERTE : la page mobile n'est plus protégée ({detail}). Publication suspendue.", file=sys.stderr)
            return 0
        journaliser_synchro(conn, "mobile", debut, "succes", "publiée : " + ", ".join(urls), None)
        dire(f"Page mobile publiée : {', '.join(urls)}")
    except Exception as e:
        journaliser_synchro(conn, "mobile", debut, "echec", f"{e.__class__.__name__}: {str(e)[:300]}", None, "autre")
        dire(f"Page mobile non publiée : {e}")
    return 0


# ---------------------------------------------------------------------------
# DÉTECTION DU TYPE DE SÉANCE (déterministe, calée sur VMA et FCmax)
# ---------------------------------------------------------------------------
ALLURE_VMA_S = 3600 / VMA_KMH          # ~3'36/km
SEUIL_VMA_S = 250    # < 4'10/km (~86 % VMA)    : zone VMA
SEUIL_SEUIL_S = 280  # 4'10-4'40 (~77-86 % VMA) : zone seuil (semi -> 10K)
SEUIL_SPE_S = 300    # 4'40-5'00 (~72-77 % VMA)  : allure spécifique marathon / tempo
# distance de référence -> (allure max s/km, FC moy min) pour qualifier une course
DISTANCES_COURSE = {5000: (275, 165), 10000: (275, 165), 21097.5: (290, 165), 42195: (315, 160)}
TYPES_SEANCE = {"course": "Course", "vma": "VMA", "seuil": "Seuil", "sl": "Sortie longue",
                "spe": "Allure spé", "ef": "EF", "ef_active": "EF active"}


def temps_par_zone(laps: list[sqlite3.Row]) -> dict[str, float]:
    z = {"vma": 0.0, "seuil": 0.0, "spe": 0.0, "ef": 0.0}
    for l in laps:
        a, d = l["allure_s_km"], l["duree_s"]
        if not a or not d or (l["distance_m"] or 0) < 50:
            continue
        z["vma" if a < SEUIL_VMA_S else "seuil" if a < SEUIL_SEUIL_S else "spe" if a < SEUIL_SPE_S else "ef"] += d
    return z


def detecter_type_seance(act: sqlite3.Row, laps: list[sqlite3.Row]) -> tuple[str | None, str]:
    """Renvoie (code, explication). None si ce n'est pas une course à pied."""
    if act["type"] not in TYPES_COURSE_GARMIN:
        return None, "pas une course à pied"
    dist, duree, allure, fc = act["distance_m"] or 0, act["duree_s"] or 0, act["allure_moy_s_km"], act["fc_moy"]
    for ref, (allure_max, fc_min) in DISTANCES_COURSE.items():
        if abs(dist - ref) <= 0.03 * ref and allure and allure <= allure_max and fc and fc >= fc_min:
            return "course", f"distance de course ({ref / 1000:g} km), allure {allure:.0f} s/km, FC {fc:.0f}"
    z = temps_par_zone(laps)
    actifs = [l["duree_s"] for l in laps if l["type_etape"] == "active" and l["allure_s_km"]
              and l["allure_s_km"] < SEUIL_VMA_S and l["duree_s"]]
    if z["vma"] >= 300 and (not actifs or sorted(actifs)[len(actifs) // 2] <= 240):
        return "vma", f"{z['vma'] / 60:.0f} min sous 4'10/km en fractions"
    t_seuil = z["seuil"] + z["vma"]
    if t_seuil >= 720 and (dist < 18000 or (t_seuil >= 1200 and dist < 24000)):
        return "seuil", f"{(z['seuil'] + z['vma']) / 60:.0f} min sous 4'40/km"
    if dist >= 18000 or duree >= 5700:
        bloc = (z["seuil"] + z["spe"] + z["vma"]) / 60
        return "sl", f"{dist / 1000:.1f} km" + (f", dont {bloc:.0f} min sous 5'00/km" if bloc >= 10 else "")
    if z["spe"] + z["seuil"] >= 900:
        return "spe", f"{(z['spe'] + z['seuil']) / 60:.0f} min entre 4'10 et 5'00/km"
    if allure and allure >= 315:
        return "ef", f"allure moyenne {allure // 60:.0f}'{allure % 60:02.0f}"
    return "ef_active", "endurance plus soutenue, sans bloc identifié"


def classer_activites(conn: sqlite3.Connection, ids: list[str] | None = None) -> int:
    if "type_seance" not in colonnes(conn, "activites"):
        sys.exit("Colonne activites.type_seance absente : base non conforme, lance init.")
    sql = "SELECT activity_id, type, distance_m, duree_s, allure_moy_s_km, fc_moy FROM v_activites"
    acts = conn.execute(sql + (f" WHERE activity_id IN ({','.join('?' * len(ids))})" if ids else ""),
                        ids or []).fetchall()
    n = 0
    for a in acts:
        laps = conn.execute("SELECT allure_s_km, duree_s, distance_m, type_etape FROM laps WHERE activity_id = ?",
                            (a["activity_id"],)).fetchall()
        code, _ = detecter_type_seance(a, laps)
        conn.execute("UPDATE activites SET type_seance = ? WHERE activity_id = ?", (code, a["activity_id"]))
        n += 1
    conn.commit()
    return n


# ---------------------------------------------------------------------------
# DÉCOMPOSITION D'UNE SÉANCE STRUCTURÉE (chauffe / spécifique / récup / retour au calme)
# ---------------------------------------------------------------------------
def _lib_temps(sec: float) -> str:
    sec = int(round(sec))
    if sec < 60:
        return f"{sec}''"
    m, x = divmod(sec, 60)
    return f"{m}'{x:02d}" if x else f"{m}'"


def _lib_dist(m: float) -> str:
    if m < 1000:
        return f"{int(round(m / 10) * 10)} m"
    km = round(m / 100) / 10
    return f"{km:g} km".replace(".", ",")


def _lib_allure(s_km: float | None) -> str:
    if not s_km:
        return "–"
    t = int(round(s_km))  # arrondi global d'abord : évite 3'60
    return f"{t // 60}'{t % 60:02d}"


def _fusionner_etapes(laps: list[Any]) -> list[dict[str, Any]]:
    """Fusionne les laps consécutifs d'une même étape (auto-laps au km dans une étape longue)."""
    out: list[dict[str, Any]] = []
    for l in laps:
        cle = (l["type_etape"], l["etape_seance"])
        d, t = l["distance_m"] or 0.0, l["duree_s"] or 0.0
        fc = l["fc_moy"]
        if out and out[-1]["cle"] == cle and l["etape_seance"] is not None:
            e = out[-1]
            if fc and t:
                e["fc_x_t"] += fc * t
                e["t_fc"] += t
            e["distance_m"] += d
            e["duree_s"] += t
            e["fc_max"] = max(e["fc_max"] or 0, l["fc_max"] or 0) or None
            e["nb_laps"] += 1
        else:
            out.append({"cle": cle, "type": l["type_etape"], "etape": l["etape_seance"], "distance_m": d,
                        "duree_s": t, "fc_x_t": (fc or 0) * t if fc else 0.0, "t_fc": t if fc else 0.0,
                        "fc_max": l["fc_max"], "nb_laps": 1})
    for e in out:
        e["fc_moy"] = round(e["fc_x_t"] / e["t_fc"]) if e["t_fc"] else None
        e["allure_s_km"] = e["duree_s"] / e["distance_m"] * 1000 if e["distance_m"] > 50 else None
    return out


def _temps_exact(t: float) -> bool:
    return abs(t - 5 * round(t / 5)) <= 0.6 and t >= 10


def _dist_exacte(d: float) -> bool:
    return abs(d - 50 * round(d / 50)) <= 1.0 and d >= 100


def _mode_par_etape(etapes: list[dict[str, Any]]) -> dict[Any, str]:
    """Pour chaque numéro d'étape : 'temps' ou 'distance', par vote sur ses répétitions."""
    votes: dict[Any, list[int]] = {}
    for e in etapes:
        v = votes.setdefault(e["cle"], [0, 0])
        v[0] += _temps_exact(e["duree_s"])
        v[1] += _dist_exacte(e["distance_m"])
    return {k: ("distance" if v[1] > v[0] else "temps") for k, v in votes.items()}


def _bloc_simple(e: dict[str, Any]) -> dict[str, Any]:
    return {"duree_s": e["duree_s"], "distance_m": e["distance_m"], "allure_s_km": e["allure_s_km"],
            "fc_moy": e["fc_moy"]}


def _motif_repete(blocs: list[dict[str, Any]]) -> tuple[int, list[dict[str, Any]]] | None:
    """Détecte un motif de séries répété (ex. 30''-1'-1'30 fait 4 fois). La récup absente de la
    dernière répétition (enchaînée sur le retour au calme) est tolérée."""
    if any(b["genre"] != "serie" or b["n"] != 1 for b in blocs) or len(blocs) < 4:
        return None
    sig = [(b["lib_effort"], b["lib_recup"]) for b in blocs]
    for p in range(2, len(sig) // 2 + 1):
        if len(sig) % p:
            continue
        if all(sig[i][0] == sig[i % p][0] and (sig[i][1] is None or sig[i][1] == sig[i % p][1])
               for i in range(len(sig))):
            return len(sig) // p, blocs[:p]
    return None


def _inferer_types(laps: list[Any]) -> list[dict[str, Any]]:
    """Certains .fit (2025) ont les numéros d'étape mais pas l'intensité. On la déduit :
    première étape = chauffe ; étape nettement plus rapide que la chauffe (> 15 s/km) = effort ; sinon récup."""
    out = [dict(l) for l in laps]
    if any(l["type_etape"] for l in out if l["etape_seance"] is not None):
        return out
    par_etape: dict[int, list[float]] = {}
    for l in out:
        if l["etape_seance"] is not None and l["distance_m"] and l["duree_s"]:
            v = par_etape.setdefault(l["etape_seance"], [0.0, 0.0])
            v[0] += l["duree_s"]
            v[1] += l["distance_m"]
    allure = {k: v[0] / v[1] * 1000 for k, v in par_etape.items() if v[1] > 50}
    if not allure:
        return out
    premiere = next(l["etape_seance"] for l in out if l["etape_seance"] is not None)
    ref = allure.get(premiere) or sorted(allure.values())[len(allure) // 2]
    for l in out:
        k = l["etape_seance"]
        if k is None:
            continue
        if k == premiere and k == 0:
            l["type_etape"] = "warmup"
        else:
            l["type_etape"] = "active" if allure.get(k, ref) < ref - 15 else "recovery"
    return out


def decomposer_seance(laps: list[Any]) -> dict[str, Any] | None:
    """Reconstruit la structure d'une séance programmée. None si la sortie n'est pas structurée."""
    if not any((l["etape_seance"] or 0) > 0 for l in laps):
        return None
    etapes = _fusionner_etapes(_inferer_types(laps))
    modes = _mode_par_etape(etapes)
    efforts = [i for i, e in enumerate(etapes) if e["type"] in ("active", "interval") and (e["etape"] or 0) > 0]
    if not efforts:  # étapes programmées mais aucun effort (ex. séance de récup en étapes)
        return None
    i_dernier_effort = max(efforts)
    i_premier = 0
    chauffe = []
    while i_premier < len(etapes) and etapes[i_premier]["type"] == "warmup":
        chauffe.append(etapes[i_premier])
        i_premier += 1
    milieu, retour = etapes[i_premier:i_dernier_effort + 1], etapes[i_dernier_effort + 1:]
    # répétitions : effort + première récup qui suit ; récups supplémentaires = récup entre séries
    elements: list[dict[str, Any]] = []
    k = 0
    while k < len(milieu):
        e = milieu[k]
        if e["type"] in ("recovery", "rest"):
            elements.append({"genre": "recup_serie", "duree_s": e["duree_s"], "distance_m": e["distance_m"],
                             "mode": modes[e["cle"]],
                             "lib": _lib_temps(e["duree_s"]) if modes[e["cle"]] == "temps" else _lib_dist(e["distance_m"])})
            k += 1
            continue
        r = milieu[k + 1] if k + 1 < len(milieu) and milieu[k + 1]["type"] in ("recovery", "rest") else None
        lib_eff = _lib_temps(e["duree_s"]) if modes[e["cle"]] == "temps" else _lib_dist(e["distance_m"])
        lib_rec = (_lib_temps(r["duree_s"]) if modes[r["cle"]] == "temps" else _lib_dist(r["distance_m"])) if r else None
        elements.append({"genre": "rep", "effort": e, "recup": r, "lib_effort": lib_eff, "lib_recup": lib_rec,
                         "mode": modes[e["cle"]], "mode_recup": modes[r["cle"]] if r else None})
        k += 2 if r else 1
    # regroupement des répétitions identiques consécutives en blocs « n × effort r récup »
    blocs: list[dict[str, Any]] = []
    for el in elements:
        if el["genre"] == "recup_serie":
            blocs.append({"genre": "recup_serie", "lib": el["lib"], "duree_s": el["duree_s"],
                          "distance_m": el["distance_m"], "mode": el["mode"]})
            continue
        sig = (el["lib_effort"], el["lib_recup"])
        if blocs and blocs[-1]["genre"] == "serie" and blocs[-1]["sig"] == sig:
            blocs[-1]["reps"].append(el)
        elif (blocs and blocs[-1]["genre"] == "serie" and blocs[-1]["sig"][0] == el["lib_effort"]
              and el["lib_recup"] is None):  # dernière rép. sans récup (enchaînée sur le retour au calme)
            blocs[-1]["reps"].append(el)
        else:
            blocs.append({"genre": "serie", "sig": sig, "reps": [el]})
    for b in blocs:
        if b["genre"] != "serie":
            continue
        eff = [r["effort"] for r in b["reps"]]
        rec = [r["recup"] for r in b["reps"] if r["recup"]]
        d, t = sum(x["distance_m"] for x in eff), sum(x["duree_s"] for x in eff)
        allures = [x["allure_s_km"] for x in eff if x["allure_s_km"]]
        fcs = [(x["fc_moy"], x["duree_s"]) for x in eff if x["fc_moy"]]
        med = lambda v: sorted(v)[len(v) // 2] if v else None  # noqa: E731
        b.update({"n": len(eff), "lib_effort": b["sig"][0], "lib_recup": b["sig"][1], "mode": b["reps"][0]["mode"],
                  "effort_duree_s": med([x["duree_s"] for x in eff]), "effort_distance_m": med([x["distance_m"] for x in eff]),
                  "mode_recup": b["reps"][0]["mode_recup"],
                  "recup_duree_s": med([x["duree_s"] for x in rec]), "recup_distance_m": med([x["distance_m"] for x in rec]),
                  "allure_moy_s_km": t / d * 1000 if d > 50 else None,
                  "allure_min_s_km": min(allures) if allures else None,
                  "allure_max_s_km": max(allures) if allures else None,
                  "fc_moy": round(sum(f * w for f, w in fcs) / sum(w for _, w in fcs)) if fcs else None,
                  "fc_max": max((x["fc_max"] or 0) for x in eff) or None,
                  "allure_recup_s_km": (sum(x["duree_s"] for x in rec) / sum(x["distance_m"] for x in rec) * 1000)
                  if rec and sum(x["distance_m"] for x in rec) > 50 else None,
                  "reps_detail": [{"duree_s": x["duree_s"], "distance_m": x["distance_m"],
                                   "allure_s_km": x["allure_s_km"], "fc_moy": x["fc_moy"]} for x in eff]})
        del b["reps"]
        del b["sig"]
    def agreger(lst: list[dict[str, Any]]) -> dict[str, Any] | None:
        if not lst:
            return None
        d, t = sum(x["distance_m"] for x in lst), sum(x["duree_s"] for x in lst)
        fcs = [(x["fc_moy"], x["duree_s"]) for x in lst if x["fc_moy"]]
        return {"duree_s": t, "distance_m": d, "allure_s_km": t / d * 1000 if d > 50 else None,
                "fc_moy": round(sum(f * w for f, w in fcs) / sum(w for _, w in fcs)) if fcs else None}
    ch, rc = agreger(chauffe), agreger(retour)
    # résumé lisible
    morceaux = []
    if ch:
        morceaux.append(f"Chauffe {_lib_temps(60 * round(ch['duree_s'] / 60))}")
    series = [b for b in blocs if b["genre"] == "serie"]
    pyramide = len(series) >= 3 and all(b["n"] == 1 for b in series) and len({b["lib_recup"] for b in series}) == 1
    if pyramide:
        morceaux.append("-".join(b["lib_effort"] for b in series) + (f" r {series[0]['lib_recup']}" if series[0]["lib_recup"] else "")
                        + f" ({_lib_allure(sum(b['allure_moy_s_km'] or 0 for b in series) / len(series))}/km)")
    motif = None if pyramide else _motif_repete(blocs)
    if pyramide:
        pass
    else:
        if motif:
            k, unite = motif
            el = " / ".join(b["lib_effort"] + (f" r {b['lib_recup']}" if b["lib_recup"] else "") for b in unite)
            allures = [b["allure_moy_s_km"] for b in series if b["allure_moy_s_km"]]
            morceaux.append(f"{k} × ({el}) ({_lib_allure(sum(allures) / len(allures)) if allures else '–'}/km)")
        else:
            for b in blocs:
                if b["genre"] == "recup_serie":
                    morceaux.append(f"récup {b['lib']}")
                else:
                    txt = (f"{b['n']} × " if b["n"] > 1 else "") + b["lib_effort"]
                    txt += f" ({_lib_allure(b['allure_moy_s_km'])}/km)"
                    if b["lib_recup"]:
                        txt += f" r {b['lib_recup']}"
                    morceaux.append(txt)
    if rc and rc["duree_s"] < 60:
        rc = None
    if rc:
        morceaux.append(f"RAC {_lib_temps(60 * round(rc['duree_s'] / 60))}")
    # signature indépendante des allures, pour regrouper les séances « modèles »
    signature = " · ".join(
        (f"{b['n']}×{b['lib_effort']}" + (f" r{b['lib_recup']}" if b["lib_recup"] else "")) if b["genre"] == "serie"
        else f"récup {b['lib']}" for b in blocs)
    return {"chauffe": ch, "blocs": blocs, "retour": rc, "resume": " · ".join(morceaux), "signature": signature,
            "pyramide": pyramide, "motif": {"k": motif[0], "n_unite": len(motif[1])} if motif else None}


# ---------------------------------------------------------------------------
# PROGRAMMATION D'UNE SÉANCE VERS GARMIN (schéma validé sur la montre le 15/09/2026)
# Conventions : chauffe 25' à 5'30-5'45, RAC 10', toutes les fractions avec cible d'allure, récups sans cible.
# Fourchette = convention du coach : « 85 % » s'injecte en 84-86 % de VMA (±1 %).
# ---------------------------------------------------------------------------
SPORT_RUNNING = {"sportTypeId": 1, "sportTypeKey": "running", "displayOrder": 1}
STEP_TYPES = {
    "warmup": {"stepTypeId": 1, "stepTypeKey": "warmup", "displayOrder": 1},
    "cooldown": {"stepTypeId": 2, "stepTypeKey": "cooldown", "displayOrder": 2},
    "interval": {"stepTypeId": 3, "stepTypeKey": "interval", "displayOrder": 3},
    "recovery": {"stepTypeId": 4, "stepTypeKey": "recovery", "displayOrder": 4},
    "repeat": {"stepTypeId": 6, "stepTypeKey": "repeat", "displayOrder": 6},
}
COND_TIME = {"conditionTypeId": 2, "conditionTypeKey": "time", "displayOrder": 2, "displayable": True}
COND_DISTANCE = {"conditionTypeId": 3, "conditionTypeKey": "distance", "displayOrder": 3, "displayable": True}
COND_ITERATIONS = {"conditionTypeId": 7, "conditionTypeKey": "iterations", "displayOrder": 7, "displayable": False}
TARGET_NONE = {"workoutTargetTypeId": 1, "workoutTargetTypeKey": "no.target", "displayOrder": 1}
TARGET_PACE = {"workoutTargetTypeId": 6, "workoutTargetTypeKey": "pace.zone", "displayOrder": 6}
ALLURE_CHAUFFE = (330, 345)  # 5'30-5'45
FENETRE_PCT = 1.0  # ± % de VMA autour de la cible
FENETRE_MONTRE_J = 14  # une séance injectée est poussée sur la montre si elle a lieu dans les 14 jours


def pcts_du_nom(nom: str | None) -> list[int]:
    """Pourcentages de VMA écrits dans le nom de la séance (« à 85 % », « 80%/77%/75% »)."""
    return [int(x) for x in re.findall(r"(\d{2,3})\s*%", nom or "") if 50 <= int(x) <= 120]


def _arrondi(v: float, pas: float) -> float:
    return round(v / pas) * pas


def _valeur_effort(b: dict[str, Any]) -> tuple[str, float]:
    if b["mode"] == "distance":
        d = b["effort_distance_m"] or 0
        return "distance", _arrondi(d, 50 if d < 1000 else 100)
    t = b["effort_duree_s"] or 0
    return "temps", _arrondi(t, 5 if t < 120 else 15)


def _valeur_recup(mode: str | None, duree: float | None, dist: float | None) -> tuple[str, float] | None:
    if mode == "distance" and dist:
        return "distance", _arrondi(dist, 50 if dist < 1000 else 100)
    if duree:
        return "temps", _arrondi(duree, 5 if duree < 120 else 15)
    return None


def _etape_fin(mode: str, val: float) -> dict[str, Any]:
    return {"end_distance_m": val} if mode == "distance" else {"duration_sec": val}


def plan_depuis_activite(aid: str, reglages: dict[str, Any]) -> dict[str, Any]:
    """Construit une séance à programmer à partir d'une séance passée. Les allures cibles viennent
    du %VMA (celui réalisé ce jour-là, ou celui réglé par l'utilisateur), jamais des allures du jour."""
    with connecter_lecture() as conn:
        a = conn.execute("SELECT activity_id, nom, date_debut, type_seance FROM activites WHERE activity_id = ?",
                         (aid,)).fetchone()
        if a is None:
            raise ValueError(f"activité inconnue : {aid}")
        laps = conn.execute("SELECT * FROM laps WHERE activity_id = ? ORDER BY lap_index", (aid,)).fetchall()
    st = decomposer_seance(laps)
    if not st:
        raise ValueError("cette sortie n'est pas une séance structurée")
    vma = float(reglages.get("vma") or VMA_KMH)
    fen = float(reglages.get("fenetre_pct") or FENETRE_PCT)
    pcts = {int(k): float(v) for k, v in (reglages.get("pct") or {}).items()}
    pcts_nom = pcts_du_nom(a["nom"])
    ch_min = reglages.get("chauffe_min")
    ch_min = float(ch_min) if ch_min not in (None, "") else (_arrondi(st["chauffe"]["duree_s"] / 60, 5) if st["chauffe"] else 25)
    rac_min = reglages.get("rac_min")
    rac_min = float(rac_min) if rac_min not in (None, "") else (max(10, _arrondi(st["retour"]["duree_s"] / 60, 5)) if st["retour"] else 10)

    m = st.get("motif")
    pct_moyen: dict[int, int] = {}
    if m:  # %VMA réalisé moyen de chaque position du motif sur ses k répétitions
        for pos in range(m["n_unite"]):
            vals = [st["blocs"][pos + r * m["n_unite"]]["allure_moy_s_km"] for r in range(m["k"])]
            vals = [round(100 * (3600 / v) / vma) for v in vals if v]
            if vals:
                pct_moyen[pos] = round(sum(vals) / len(vals))
    blocs_ui, etapes_bloc = [], []
    n_efforts = sum(1 for k, b in enumerate(st["blocs"]) if b["genre"] == "serie" and not (m and k >= m["n_unite"]))
    rang_effort = -1
    for i, b in enumerate(st["blocs"]):
        if m and i >= m["n_unite"]:
            break
        if b["genre"] == "recup_serie":
            vr = _valeur_recup(b.get("mode"), b["duree_s"], b.get("distance_m"))
            etapes_bloc.append([{"type": "recovery", **_etape_fin(*vr)}] if vr else [])
            blocs_ui.append({"index": i, "genre": "recup_serie", "lib": b["lib"]})
            continue
        rang_effort += 1
        mode, val = _valeur_effort(b)
        pct_realise = pct_moyen.get(i) or (round(100 * (3600 / b["allure_moy_s_km"]) / vma) if b["allure_moy_s_km"] else 80)
        # cible prescrite : %VMA écrit dans le nom (un par bloc, ou un seul pour tous), sinon le réalisé
        if len(pcts_nom) == n_efforts:
            pct_defaut, origine = pcts_nom[rang_effort], "nom de la séance"
        elif len(pcts_nom) == 1 and abs(pcts_nom[0] - pct_realise) <= 5:  # % unique : seulement les blocs concernés
            pct_defaut, origine = pcts_nom[0], "nom de la séance"
        else:
            pct_defaut, origine = pct_realise, "réalisé"
        pct = pcts.get(i, pct_defaut)
        allure_rapide = 3600 / (vma * (pct + fen) / 100)
        allure_lente = 3600 / (vma * (pct - fen) / 100)
        effort = {"type": "interval", **_etape_fin(mode, val), "pace_min_sec_km": round(allure_rapide),
                  "pace_max_sec_km": round(allure_lente)}
        vr = _valeur_recup(b.get("mode_recup"), b.get("recup_duree_s"), b.get("recup_distance_m")) if b["lib_recup"] else None
        unite = [effort] + ([{"type": "recovery", **_etape_fin(*vr)}] if vr else [])
        etapes_bloc.append([{"type": "repeat", "count": b["n"], "etapes": unite}] if b["n"] > 1 else unite)
        blocs_ui.append({"index": i, "genre": "serie", "n": b["n"], "lib_effort": b["lib_effort"],
                         "lib_recup": b["lib_recup"], "pct_realise": pct_realise, "pct": pct, "origine_pct": origine,
                         "allure_realisee_s_km": b["allure_moy_s_km"],
                         "cible_s_km": [round(allure_rapide), round(allure_lente)],
                         "fourchette_pct": [pct - fen, pct + fen]})
    corps: list[dict[str, Any]] = []
    if m:  # motif répété : un seul groupe « k × (unité) »
        unite = [e for blk in etapes_bloc for e in blk]
        corps = [{"type": "repeat", "count": m["k"], "etapes": unite}]
    else:
        corps = [e for blk in etapes_bloc for e in blk]
    etapes = []
    if ch_min > 0:
        etapes.append({"type": "warmup", "duration_sec": ch_min * 60, "pace_min_sec_km": ALLURE_CHAUFFE[0],
                       "pace_max_sec_km": ALLURE_CHAUFFE[1]})
    etapes += corps
    if rac_min > 0:
        etapes.append({"type": "cooldown", "duration_sec": rac_min * 60})
    type_lib = TYPES_SEANCE.get(a["type_seance"] or "", "Séance")
    corps_nom = (f"{m['k']}×(" + " / ".join(b["lib_effort"] for b in blocs_ui) + ")") if m else st["signature"]
    nom = (reglages.get("nom") or f"{type_lib} · {corps_nom}").strip()
    if len(nom) > 60:  # coupe propre sur un séparateur
        nom = nom[:60].rsplit(" ", 1)[0].rstrip(" ·/(")
    return {"source": dict(a), "structure_resume": st["resume"], "vma": vma, "motif": m, "fenetre_pct": fen, "chauffe_min": ch_min,
            "rac_min": rac_min, "blocs": blocs_ui, "etapes": etapes, "nom": nom,
            "duree_estimee_s": _duree_estimee(etapes), "lignes": _lignes_lisibles(etapes),
            "type_seance": a["type_seance"]}


def _duree_estimee(etapes: list[dict[str, Any]]) -> int:
    t = 0.0
    for e in etapes:
        if e["type"] == "repeat":
            t += e["count"] * _duree_estimee(e["etapes"])
        elif "duration_sec" in e:
            t += e["duration_sec"]
        elif "end_distance_m" in e:
            allure = ((e.get("pace_min_sec_km") or 340) + (e.get("pace_max_sec_km") or 340)) / 2
            t += e["end_distance_m"] / 1000 * allure
    return int(t)


def _lignes_lisibles(etapes: list[dict[str, Any]], niv: int = 0) -> list[dict[str, Any]]:
    noms = {"warmup": "Échauffement", "cooldown": "Retour au calme", "interval": "Effort", "recovery": "Récup"}
    out = []
    for e in etapes:
        if e["type"] == "repeat":
            out.append({"niv": niv, "texte": f"Répéter {e['count']} ×"})
            out += _lignes_lisibles(e["etapes"], niv + 1)
            continue
        fin = _lib_dist(e["end_distance_m"]) if "end_distance_m" in e else _lib_temps(e["duration_sec"])
        cible = (f"{_lib_allure(e['pace_min_sec_km'])} – {_lib_allure(e['pace_max_sec_km'])} /km"
                 if e.get("pace_min_sec_km") else "sans cible")
        out.append({"niv": niv, "texte": f"{noms[e['type']]} · {fin}", "cible": cible})
    return out


def _etape_garmin(e: dict[str, Any], compteur: list[int]) -> dict[str, Any]:
    compteur[0] += 1
    if e["type"] == "repeat":
        ordre = compteur[0]
        return {"type": "RepeatGroupDTO", "stepOrder": ordre, "stepType": STEP_TYPES["repeat"],
                "numberOfIterations": e["count"], "workoutSteps": [_etape_garmin(x, compteur) for x in e["etapes"]],
                "endCondition": COND_ITERATIONS, "endConditionValue": float(e["count"]), "smartRepeat": False}
    step = {"type": "ExecutableStepDTO", "stepOrder": compteur[0], "stepType": STEP_TYPES[e["type"]],
            "endCondition": COND_DISTANCE if "end_distance_m" in e else COND_TIME,
            "endConditionValue": float(e.get("end_distance_m") or e["duration_sec"]), "targetType": TARGET_NONE}
    if e.get("pace_min_sec_km") and e.get("pace_max_sec_km"):
        step["targetType"] = TARGET_PACE
        step["targetValueOne"] = round(1000.0 / e["pace_max_sec_km"], 4)  # allure lente -> vitesse basse
        step["targetValueTwo"] = round(1000.0 / e["pace_min_sec_km"], 4)  # allure rapide -> vitesse haute
    return step


def aplatir_repetitions(etapes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Garmin n'accepte pas sûrement les répétitions imbriquées : un groupe qui contient un groupe
    est déroulé (2 × (8 × 30/30 + r3') -> 8 × 30/30, r3', 8 × 30/30). La dernière récup de série est retirée."""
    out: list[dict[str, Any]] = []
    for e in etapes:
        if e["type"] == "repeat" and any(x["type"] == "repeat" for x in e["etapes"]):
            interne = aplatir_repetitions(e["etapes"])
            for k in range(e["count"]):
                bloc = interne if k < e["count"] - 1 else [x for x in interne]
                if k == e["count"] - 1 and bloc and bloc[-1]["type"] == "recovery" and bloc[-1] is interne[-1]:
                    bloc = bloc[:-1]
                out += bloc
        else:
            out.append(e)
    return out


def payload_garmin(nom: str, etapes: list[dict[str, Any]]) -> dict[str, Any]:
    etapes = aplatir_repetitions(etapes)
    compteur = [0]
    steps = [_etape_garmin(e, compteur) for e in etapes]
    return {"workoutName": nom, "sportType": SPORT_RUNNING, "estimatedDurationInSecs": _duree_estimee(etapes),
            "workoutSegments": [{"segmentOrder": 1, "sportType": SPORT_RUNNING, "workoutSteps": steps}]}


DURS = ("vma", "seuil", "course")


def garde_fous(date_str: str, type_seance: str | None, exclure_id: int | None = None,
               plan_id: int | None = None) -> list[dict[str, str]]:
    """Contrôles déterministes avant envoi. Niveau 'bloquant' ou 'alerte'."""
    out: list[dict[str, str]] = []
    try:
        d = datetime.fromisoformat(date_str).date()
    except ValueError:
        return [{"niveau": "bloquant", "texte": "date invalide"}]
    auj = datetime.now().date()
    if d < auj:
        out.append({"niveau": "bloquant", "texte": "date passée"})
    if d > auj + timedelta(days=FENETRE_MONTRE_J):
        out.append({"niveau": "info", "texte": f"au-delà de J+{FENETRE_MONTRE_J} : programmée dans ton calendrier Garmin, "
                                               f"poussée sur la montre par la synchro du matin quand elle entrera dans les {FENETRE_MONTRE_J} jours"})
    if type_seance in DURS:
        with connecter_lecture() as conn:
            voisins = conn.execute("""
                SELECT substr(date_debut,1,10) j, nom, type_seance FROM v_activites
                WHERE type_seance IN ('vma','seuil','course') AND substr(date_debut,1,10) BETWEEN ? AND ?
                UNION ALL
                SELECT date, titre, type_seance FROM seances_prevues
                WHERE statut IN ('prevue','envoyee') AND type_seance IN ('vma','seuil','course') AND date BETWEEN ? AND ?
                  AND id != ?
            """, ((d - timedelta(days=1)).isoformat(), (d + timedelta(days=1)).isoformat(),
                  (d - timedelta(days=1)).isoformat(), (d + timedelta(days=1)).isoformat(), exclure_id or -1)).fetchall()
        for v in voisins:
            if v["j"] != date_str:
                out.append({"niveau": "alerte", "texte": f"séance dure à J{'-' if v['j'] < date_str else '+'}1 : "
                                                         f"{v['nom']} ({v['j']}). Pas deux séances dures d'affilée."})
            else:
                out.append({"niveau": "alerte", "texte": f"déjà une séance dure ce jour-là : {v['nom']}"})
    return out


_CLIENT_GARMIN: Any = None
_SYNC_PROCESS: Any = None


def lancer_synchro_arriere_plan() -> dict[str, Any]:
    """Lance 'cockpit.py sync --silencieux' dans un processus séparé (le serveur reste réactif)."""
    import subprocess
    global _SYNC_PROCESS
    if _SYNC_PROCESS is not None and _SYNC_PROCESS.poll() is None:
        return {"lance": False, "en_cours": True, "message": "synchro déjà en cours"}
    journal = RACINE / "data" / "logs"
    journal.mkdir(parents=True, exist_ok=True)
    f = open(journal / "sync_manuelle.log", "a", encoding="utf-8")
    f.write(f"\n=== {datetime.now().isoformat(timespec='seconds')} synchro lancée depuis l'interface\n")
    f.flush()
    _SYNC_PROCESS = subprocess.Popen([sys.executable, str(RACINE / "cockpit.py"), "sync", "--silencieux"],
                                     cwd=str(RACINE), stdout=f, stderr=subprocess.STDOUT)
    return {"lance": True, "en_cours": True, "message": "synchro lancée"}


def etat_synchro_courante() -> dict[str, Any]:
    en_cours = _SYNC_PROCESS is not None and _SYNC_PROCESS.poll() is None
    with connecter_lecture() as conn:
        d = conn.execute("""SELECT debut, fin, statut, type_erreur, message FROM etat_synchro
                            WHERE perimetre = 'garmin' ORDER BY id DESC LIMIT 1""").fetchone()
    return {"version_api": VERSION_API, "en_cours": en_cours,
            "code_retour": None if en_cours or _SYNC_PROCESS is None else _SYNC_PROCESS.returncode,
            "derniere": dict(d) if d else None}


def programmer_seance(aid: str, reglages: dict[str, Any], date_str: str, confirmer: bool) -> dict[str, Any]:
    plan = plan_depuis_activite(aid, reglages)
    alertes = garde_fous(date_str, plan["type_seance"])
    payload = payload_garmin(plan["nom"], plan["etapes"])
    res = {"plan": plan, "date": date_str, "garde_fous": alertes, "payload": payload, "envoye": False}
    if not confirmer:
        return res
    if any(a["niveau"] == "bloquant" for a in alertes):
        raise ValueError("envoi refusé : " + "; ".join(a["texte"] for a in alertes if a["niveau"] == "bloquant"))
    wid = envoyer_vers_garmin(plan["nom"], plan["etapes"], date_str, plan["type_seance"], plan["duree_estimee_s"],
                              {"source": aid, "vma": plan["vma"]},
                              f"Modèle repris de {plan['source']['nom']} ({plan['source']['date_debut'][:10]}), VMA {plan['vma']}")
    res.update({"envoye": True, "garmin_workout_id": wid})
    return res


def envoyer_vers_garmin(nom: str, etapes: list[dict[str, Any]], date_str: str, type_seance: str | None,
                        duree_s: int, meta: dict[str, Any], raison: str, seance_id: int | None = None) -> int:
    """Crée la séance dans Garmin Connect, la programme à la date, et trace l'envoi en base."""
    payload = payload_garmin(nom, etapes)
    global _CLIENT_GARMIN
    try:
        if _CLIENT_GARMIN is None:
            _CLIENT_GARMIN = connecter_garmin(interactif=False)
        cree = _CLIENT_GARMIN.upload_workout(payload)
        wid = cree["workoutId"]
        _CLIENT_GARMIN.schedule_workout(wid, date_str)
        poussee = None
        if datetime.fromisoformat(date_str).date() <= datetime.now().date() + timedelta(days=FENETRE_MONTRE_J):
            try:  # non bloquant : la séance reste programmée dans le calendrier même si la poussée échoue
                _CLIENT_GARMIN.push_workout_to_device(wid)
                poussee = datetime.now().isoformat(timespec="seconds")
            except Exception as e:
                print(f"  ! séance {wid} programmée, poussée sur la montre impossible : {e}", file=sys.stderr)
    except Exception as e:
        _CLIENT_GARMIN = None
        cat = classer_erreur_garmin(e)
        raise RuntimeError({"reseau": "réseau indisponible, rien n'a été programmé",
                            "auth": "jetons Garmin refusés : relance une fois 'python cockpit.py sync' dans le Terminal",
                            "limite_garmin": "limite de requêtes Garmin, réessaie plus tard"}.get(cat, f"erreur Garmin : {e}"))
    # trace locale (schéma vérifié avant écriture)
    with connecter() as conn:
        manquantes = {"date", "source", "titre", "type_seance", "contenu_json", "duree_prevue_s", "statut",
                      "garmin_workout_id"} - colonnes(conn, "seances_prevues")
        if manquantes:
            raise RuntimeError(f"séance envoyée à Garmin (id {wid}) mais table seances_prevues incomplète : {manquantes}")
        if "poussee_montre" not in colonnes(conn, "seances_prevues"):
            raise RuntimeError(f"séance envoyée à Garmin (id {wid}) mais base pas à jour : lance python cockpit.py init")
        if seance_id:
            conn.execute("UPDATE seances_prevues SET statut = 'envoyee', garmin_workout_id = ?, poussee_montre = ? WHERE id = ?",
                         (wid, poussee, seance_id))
            sid = seance_id
        else:
            sid = conn.execute("""INSERT INTO seances_prevues (date, source, titre, type_seance, contenu_json, duree_prevue_s,
                                      statut, garmin_workout_id, poussee_montre) VALUES (?, 'cockpit', ?, ?, ?, ?, 'envoyee', ?, ?)""",
                               (date_str, nom, type_seance, json.dumps({"etapes": etapes, **meta}, ensure_ascii=False),
                                duree_s, wid, poussee)).lastrowid
        conn.execute("INSERT INTO journal_decisions (sujet, decision, raison, seance_id) VALUES ('seance', ?, ?, ?)",
                     (f"Programmée : {nom} le {date_str}", raison, sid))
        conn.commit()
    return wid


def _semaine_du_plan(conn: sqlite3.Connection, plan_id: int | None, date_s: str) -> int | None:
    """Numéro de la semaine du plan qui contient la date, None si hors plan."""
    if not plan_id:
        return None
    r = conn.execute("SELECT contenu_json FROM plans WHERE id = ?", (plan_id,)).fetchone()
    for w in json.loads((r[0] if r else None) or "{}").get("semaines", []):
        lundi = datetime.fromisoformat(w["lundi"]).date()
        if lundi.isoformat() <= date_s <= (lundi + timedelta(days=6)).isoformat():
            return int(w["num"])
    return None


def _deplacer_dans_garmin(wid: int, titre: str, ancienne: str, nouvelle: str) -> dict[str, Any]:
    """Déplace l'entrée du calendrier Garmin d'une séance déjà programmée, puis vérifie qu'elle est bien à la nouvelle date."""
    global _CLIENT_GARMIN

    def entrees(g: Any, jour: str) -> list[dict[str, Any]]:
        d = datetime.fromisoformat(jour).date()
        cal = g.get_scheduled_workouts(d.year, d.month) or {}
        return [x for x in (cal.get("calendarItems") or []) if x.get("itemType") == "workout" and x.get("date") == jour
                and (str(x.get("workoutId")) == str(wid) or (not x.get("workoutId") and x.get("title") == titre))]

    try:
        if _CLIENT_GARMIN is None:
            _CLIENT_GARMIN = connecter_garmin(interactif=False)
        g = _CLIENT_GARMIN
        trouvees = entrees(g, ancienne)
        if trouvees:
            sid = trouvees[0]["id"]
            try:
                if not hasattr(g, "reschedule_workout"):
                    raise AttributeError("reschedule_workout absent")
                g.reschedule_workout(sid, nouvelle)
            except Exception as e:  # repli : on retire l'entrée puis on reprogramme le même modèle
                if classer_erreur_garmin(e) in ("reseau", "auth", "limite_garmin"):
                    raise
                g.unschedule_workout(sid)
                g.schedule_workout(wid, nouvelle)
            mode = "deplacee"
        else:  # entrée effacée à la main dans Garmin Connect : on reprogramme le modèle
            g.schedule_workout(wid, nouvelle)
            mode = "reprogrammee"
        verifiee = bool(entrees(g, nouvelle))
        poussee = None
        if datetime.fromisoformat(nouvelle).date() <= datetime.now().date() + timedelta(days=FENETRE_MONTRE_J):
            try:
                g.push_workout_to_device(wid)
                poussee = datetime.now().isoformat(timespec="seconds")
            except Exception as e:
                print(f"  ! séance {wid} déplacée, poussée sur la montre impossible : {e}", file=sys.stderr)
    except Exception as e:
        _CLIENT_GARMIN = None
        cat = classer_erreur_garmin(e)
        raise RuntimeError({"reseau": "réseau indisponible, rien n'a été déplacé",
                            "auth": "jetons Garmin refusés : relance une fois 'python cockpit.py sync' dans le Terminal",
                            "limite_garmin": "limite de requêtes Garmin, réessaie plus tard"}.get(cat, f"erreur Garmin : {e}"))
    return {"mode": mode, "verifiee": verifiee, "poussee": poussee}


def replanifier_seance(sid: int, nouvelle: str, confirmer: bool, motif: str = "") -> dict[str, Any]:
    """Change la date d'une séance prévue. Si elle est déjà dans Garmin, son entrée de calendrier est déplacée aussi."""
    try:
        nouvelle = datetime.fromisoformat(str(nouvelle)).date().isoformat()
    except ValueError:
        raise ValueError("date invalide")
    with connecter_lecture() as conn:
        manquantes = {"id", "date", "titre", "type_seance", "statut", "garmin_workout_id", "activity_id", "plan_id",
                      "semaine", "contenu_json", "poussee_montre"} - colonnes(conn, "seances_prevues")
        if manquantes:
            raise RuntimeError(f"table seances_prevues incomplète ({manquantes}) : lance python cockpit.py init")
        x = conn.execute("SELECT * FROM seances_prevues WHERE id = ?", (sid,)).fetchone()
        if not x:
            raise ValueError(f"séance {sid} introuvable")
        x = dict(x)
        if x["statut"] == "realisee" or x["activity_id"]:
            raise ValueError("séance déjà réalisée : rien à replanifier")
        if x["type_seance"] == "course":
            raise ValueError("une course a une date fixe : elle ne se replanifie pas")
        if nouvelle == x["date"]:
            raise ValueError("c'est déjà la date de la séance")
        alertes = garde_fous(nouvelle, x["type_seance"], exclure_id=sid, plan_id=x["plan_id"])
        meme_jour = conn.execute("""SELECT titre FROM seances_prevues WHERE date = ? AND id != ?
                                    AND statut IN ('prevue', 'envoyee')""", (nouvelle, sid)).fetchall()
        for m in meme_jour:  # simple avertissement : indispensable pour inverser deux jours (l'une passe d'abord sur le jour de l'autre)
            alertes.append({"niveau": "alerte", "texte": f"déjà une séance prévue ce jour-là : {m['titre']}. "
                                                         "Tu auras deux séances le même jour tant que tu ne déplaces pas l'autre."})
        semaine = x["semaine"]
        if x["plan_id"]:
            semaine = _semaine_du_plan(conn, x["plan_id"], nouvelle)
            if semaine is None:
                alertes.append({"niveau": "bloquant", "texte": "date hors des semaines du plan"})
    dans_garmin = x["statut"] == "envoyee" and bool(x["garmin_workout_id"])
    if not dans_garmin:  # la mention « programmée dans ton calendrier Garmin » ne concerne que les séances déjà envoyées
        alertes = [a for a in alertes if not (a["niveau"] == "info" and "calendrier Garmin" in a["texte"])]
    res = {"version_api": VERSION_API, "id": sid, "titre": x["titre"], "ancienne": x["date"], "nouvelle": nouvelle,
           "dans_garmin": dans_garmin, "garde_fous": alertes, "fait": False}
    if not confirmer:
        return res
    if any(a["niveau"] == "bloquant" for a in alertes):
        raise ValueError("replanification refusée : " + "; ".join(a["texte"] for a in alertes if a["niveau"] == "bloquant"))
    garmin = _deplacer_dans_garmin(x["garmin_workout_id"], x["titre"], x["date"], nouvelle) if dans_garmin else None
    contenu = json.loads(x["contenu_json"] or "{}")
    contenu.setdefault("date_initiale", x["date"])  # protège la nouvelle date d'un rechargement du plan
    contenu["replanifiee_le"] = datetime.now().isoformat(timespec="seconds")
    poussee = (garmin or {}).get("poussee") or x["poussee_montre"]
    raison = (motif or "").strip()[:300] or "replanifiée depuis le cockpit"
    if garmin:
        raison += {"deplacee": " · calendrier Garmin déplacé", "reprogrammee": " · reprogrammée dans Garmin (entrée d'origine introuvable)"}[garmin["mode"]]
    with connecter() as conn:
        conn.execute("UPDATE seances_prevues SET date = ?, semaine = ?, contenu_json = ?, poussee_montre = ? WHERE id = ?",
                     (nouvelle, semaine, json.dumps(contenu, ensure_ascii=False), poussee, sid))
        conn.execute("""INSERT INTO journal_decisions (sujet, decision, raison, seance_id, plan_id)
                        VALUES ('seance', ?, ?, ?, ?)""",
                     (f"Replanifiée : {x['titre']}, du {x['date']} au {nouvelle}", raison, sid, x["plan_id"]))
        conn.commit()
    res.update({"fait": True, "garmin": garmin})
    return res


def valider_etapes(etapes: list[dict[str, Any]]) -> None:
    """Contrôle du format simplifié avant tout envoi (fichier écrit à la main ou par Claude)."""
    for e in etapes:
        t = e.get("type")
        if t == "repeat":
            if not isinstance(e.get("count"), int) or e["count"] < 1 or not e.get("etapes"):
                raise ValueError(f"répétition invalide : {e}")
            valider_etapes(e["etapes"])
            continue
        if t not in ("warmup", "cooldown", "interval", "recovery"):
            raise ValueError(f"type d'étape inconnu : {t!r}")
        if ("duration_sec" in e) == ("end_distance_m" in e):
            raise ValueError(f"une étape doit avoir duration_sec OU end_distance_m : {e}")
        pmin, pmax = e.get("pace_min_sec_km"), e.get("pace_max_sec_km")
        if (pmin is None) != (pmax is None) or (pmin is not None and not 150 <= pmin < pmax <= 600):
            raise ValueError(f"fourchette d'allure invalide (s/km, min < max, entre 2'30 et 10'00) : {e}")


def envoyer_fichier(chemin: Path) -> int:
    """Séance libre : lit le fichier, affiche l'aperçu et les garde-fous, demande confirmation, envoie."""
    init_db(bavard=False)
    d = json.loads(chemin.read_text(encoding="utf-8"))
    nom, date_str, etapes = d["nom"][:60], d["date"], d["etapes"]
    valider_etapes(etapes)
    type_seance = d.get("type_seance")
    jour = ("lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche")[datetime.fromisoformat(date_str).weekday()]
    print(f"\n  {nom}\n  {jour} {datetime.fromisoformat(date_str).strftime('%d/%m/%Y')} · ~{_duree_estimee(etapes) // 60} min\n")
    for l in _lignes_lisibles(etapes):
        print("    " + "  " * l["niv"] + l["texte"] + (f"   [{l['cible']}]" if l.get("cible") else ""))
    alertes = garde_fous(date_str, type_seance)
    for a in alertes:
        print(f"\n  {a['niveau'].upper()} : {a['texte']}")
    if any(a["niveau"] == "bloquant" for a in alertes):
        print("\nEnvoi impossible.")
        return 1
    if input("\nEnvoyer cette séance dans ton calendrier Garmin ? (oui/non) ").strip().lower() not in ("oui", "o", "y", "yes"):
        print("Rien n'a été envoyé.")
        return 0
    try:
        wid = envoyer_vers_garmin(nom, etapes, date_str, type_seance, _duree_estimee(etapes),
                                  {"source": str(chemin.name)}, d.get("raison") or "séance libre demandée à Claude")
    except RuntimeError as e:
        print(f"Échec : {e}")
        return 1
    print(f"OK : séance créée dans Garmin Connect (id {wid}) et programmée le {date_str}.")
    return 0


# ---------------------------------------------------------------------------
# PLANS PAR OBJECTIF
# ---------------------------------------------------------------------------
JOURS_IDX = {"lun": 0, "mar": 1, "mer": 2, "jeu": 3, "ven": 4, "sam": 5, "dim": 6}


def etapes_depuis_coach(etapes: list[dict[str, Any]], vma: float, fen: float) -> list[dict[str, Any]]:
    """Format coach (pct = %VMA, allure = [lo, hi] s/km) -> format envoyable (pace_min/max_sec_km)."""
    out = []
    for e in etapes:
        e = dict(e)
        if e["type"] == "repeat":
            e["etapes"] = etapes_depuis_coach(e["etapes"], vma, fen)
        elif "pct" in e:
            p = e.pop("pct")
            e["pace_min_sec_km"] = round(3600 / (vma * (p + fen) / 100))
            e["pace_max_sec_km"] = round(3600 / (vma * (p - fen) / 100))
            e["pct"] = p
        elif "allure" in e:
            lo, hi = e.pop("allure")
            e["pace_min_sec_km"], e["pace_max_sec_km"] = lo, hi
        out.append(e)
    return out


def _distance_estimee(etapes: list[dict[str, Any]]) -> float:
    d = 0.0
    for e in etapes:
        if e["type"] == "repeat":
            d += e["count"] * _distance_estimee(e["etapes"])
        elif "end_distance_m" in e:
            d += e["end_distance_m"]
        else:
            allure = ((e.get("pace_min_sec_km") or 360) + (e.get("pace_max_sec_km") or 420)) / 2
            d += e["duration_sec"] / allure * 1000
    return d


def charger_plan(chemin: Path) -> None:
    d = json.loads(chemin.read_text(encoding="utf-8"))
    try:
        r = charger_plan_dict(d)
    except RuntimeError as e:
        sys.exit(str(e))
    print(f"Plan « {d['nom']} » : {r['creees']} séances créées, {r['maj']} mises à jour, {r['figees']} déjà envoyées laissées telles quelles.")


def charger_plan_dict(d: dict[str, Any]) -> dict[str, Any]:
    """Charge un plan (format JSON du cockpit) en base : fichier lu par charger_plan, ou plan produit par generer_plan."""
    init_db(bavard=False)
    vma, fen = float(d["vma_reference"]), float(d.get("fenetre_pct", 1.0))
    with connecter() as conn:
        for t, cols in (("plans", {"cle", "type_course", "lieu", "distance_m", "chrono_cible_s", "vma_reference", "contenu_json"}),
                        ("seances_prevues", {"cle", "semaine", "but", "envoyable", "plan_id"})):
            if cols - colonnes(conn, t):
                raise RuntimeError(f"Table {t} incomplète ({cols - colonnes(conn, t)}) : lance python cockpit.py init")
        dates = [datetime.fromisoformat(w["lundi"]).date() for w in d["semaines"]]
        conn.execute("""INSERT INTO plans (cle, nom, objectif, date_objectif, date_debut, date_fin, statut, notes,
                            type_course, lieu, distance_m, chrono_cible_s, vma_reference, contenu_json)
                        VALUES (?, ?, ?, ?, ?, ?, 'actif', ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(cle) DO UPDATE SET nom=excluded.nom, objectif=excluded.objectif,
                            date_objectif=excluded.date_objectif, date_debut=excluded.date_debut, date_fin=excluded.date_fin,
                            notes=excluded.notes, type_course=excluded.type_course, lieu=excluded.lieu,
                            distance_m=excluded.distance_m, chrono_cible_s=excluded.chrono_cible_s,
                            vma_reference=excluded.vma_reference, contenu_json=excluded.contenu_json""",
                     (d["cle"], d["nom"], f"{d['type_course']} {d['lieu']}", d["date_objectif"], min(dates).isoformat(),
                      d["date_objectif"], d.get("notes"), d["type_course"], d["lieu"], d["distance_m"], d["chrono_cible_s"],
                      vma, json.dumps({"semaines": [{k: w[k] for k in ("num", "lundi", "titre", "objectif")} for w in d["semaines"]],
                                       "fenetre_pct": fen}, ensure_ascii=False)))
        plan_id = conn.execute("SELECT id FROM plans WHERE cle = ?", (d["cle"],)).fetchone()[0]
        n_new = n_maj = n_figees = 0
        for w in d["semaines"]:
            lundi = datetime.fromisoformat(w["lundi"]).date()
            for x in w["seances"]:
                date_s = (lundi + timedelta(days=JOURS_IDX[x["jour"]])).isoformat()
                cle = f"{d['cle']}:S{w['num']}:{x['jour']}"
                etapes = etapes_depuis_coach(x["etapes"], vma, fen)
                if etapes:
                    valider_etapes([{k: v for k, v in e.items()} for e in _sans_pct(etapes)])
                contenu = json.dumps({"etapes": etapes, "vma": vma, "plan": d["cle"]}, ensure_ascii=False)
                ex = conn.execute("SELECT id, statut, date, semaine, contenu_json FROM seances_prevues WHERE cle = ?",
                                  (cle,)).fetchone()
                if ex and ex["statut"] != "prevue":
                    n_figees += 1  # déjà envoyée ou réalisée : on ne réécrit pas
                    continue
                duree = _duree_estimee(etapes) if etapes else None
                dist = _distance_estimee(etapes) if etapes else (d["distance_m"] if x["type_seance"] == "course" else None)
                if ex:
                    ancien = json.loads(ex["contenu_json"] or "{}")
                    sem = w["num"]
                    if ancien.get("date_initiale"):  # replanifiée à la main : on garde sa date
                        date_s, sem = ex["date"], ex["semaine"]
                        contenu = json.dumps({**json.loads(contenu), **{k: ancien[k] for k in ("date_initiale", "replanifiee_le")
                                                                       if k in ancien}}, ensure_ascii=False)
                    conn.execute("""UPDATE seances_prevues SET date=?, titre=?, type_seance=?, contenu_json=?, duree_prevue_s=?,
                                    distance_prevue_m=?, semaine=?, but=?, envoyable=?, plan_id=? WHERE id=?""",
                                 (date_s, x["titre"], x["type_seance"], contenu, duree, dist, sem, x["but"],
                                  int(x.get("envoyable", True)), plan_id, ex["id"]))
                    n_maj += 1
                else:
                    conn.execute("""INSERT INTO seances_prevues (cle, plan_id, date, source, titre, type_seance, contenu_json,
                                    duree_prevue_s, distance_prevue_m, semaine, but, envoyable, statut)
                                    VALUES (?, ?, ?, 'cockpit', ?, ?, ?, ?, ?, ?, ?, ?, 'prevue')""",
                                 (cle, plan_id, date_s, x["titre"], x["type_seance"], contenu, duree, dist, w["num"],
                                  x["but"], int(x.get("envoyable", True))))
                    n_new += 1
        conn.execute("INSERT INTO journal_decisions (sujet, decision, raison, plan_id) VALUES ('plan', ?, ?, ?)",
                     (f"Plan chargé : {d['nom']}", f"{n_new} séances créées, {n_maj} mises à jour, {n_figees} déjà envoyées non touchées",
                      plan_id))
        conn.commit()
    return {"id": plan_id, "cle": d["cle"], "creees": n_new, "maj": n_maj, "figees": n_figees}


def _sans_pct(etapes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for e in etapes:
        e = {k: v for k, v in e.items() if k != "pct"}
        if e["type"] == "repeat":
            e["etapes"] = _sans_pct(e["etapes"])
        out.append(e)
    return out


def _realise_du_jour(conn: sqlite3.Connection, jour: str) -> dict[str, Any] | None:
    """La course du jour (la plus longue) : distance, durée totale et allure moyenne, pour rapprocher le réalisé du prévu."""
    r = conn.execute("""SELECT activity_id, nom, distance_m, duree_s, allure_moy_s_km, type_seance FROM v_activites
                        WHERE est_course AND substr(date_debut,1,10) = ? ORDER BY distance_m DESC LIMIT 1""", (jour,)).fetchone()
    return dict(r) if r else None


def _detail_seance(contenu_json: str | None) -> dict[str, Any]:
    """Étapes brutes (avec % VMA) et VMA d'une séance prévue, pour la fenêtre de détail des pages web."""
    try:
        c = json.loads(contenu_json or "{}")
    except ValueError:
        c = {}
    if not isinstance(c, dict):
        c = {}
    return {"etapes": c.get("etapes") or [], "vma": c.get("vma")}


# --- Générateur de plans : moteur de règles, sans IA --------------------------------------------------------------------
# Tout est déterministe et paramétrable. Aucune valeur personnelle : le plan se calcule à partir des réponses du formulaire.
NIVEAUX = ("debutant", "intermediaire", "confirme")
JOURS_NOMS = ("lun", "mar", "mer", "jeu", "ven", "sam", "dim")
# Par catégorie de distance : semaines mini conseillées, semaines d'affûtage (semaine de course comprise), %VMA d'allure de
# course par défaut, volume hebdo de pointe par niveau (km), sortie longue max (minutes), blocs d'allure spécifique
# (unité début/fin en m, total début/fin en m, récupération en s).
_REGLES = {
    "5k": {"mini": 4, "duree": 8, "affutage": 1, "pct": 95, "pic": (30, 42, 58), "longue": 75, "spe": (800, 1000, 3200, 5000, 90)},
    "10k": {"mini": 6, "duree": 10, "affutage": 1, "pct": 90, "pic": (35, 50, 68), "longue": 90, "spe": (1000, 2000, 4000, 8000, 90)},
    "semi": {"mini": 8, "duree": 12, "affutage": 2, "pct": 85, "pic": (42, 58, 78), "longue": 120, "spe": (2000, 4000, 6000, 12000, 120)},
    "marathon": {"mini": 10, "duree": 16, "affutage": 3, "pct": 80, "pic": (50, 68, 95), "longue": 170, "spe": (3000, 6000, 9000, 24000, 150)},
}
_DECALAGE_PCT = {"debutant": -3, "intermediaire": -1, "confirme": 0}
_PART_LONGUE = {2: 0.45, 3: 0.38, 4: 0.32, 5: 0.30, 6: 0.28, 7: 0.25}
_JOURS_PAR_DEFAUT = {2: ("mar", "dim"), 3: ("mar", "jeu", "dim"), 4: ("mar", "jeu", "sam", "dim"),
                     5: ("mar", "mer", "ven", "sam", "dim"), 6: ("lun", "mar", "mer", "ven", "sam", "dim"),
                     7: JOURS_NOMS}


def categorie_distance(distance_m: float) -> str:
    return "5k" if distance_m <= 7500 else "10k" if distance_m <= 15000 else "semi" if distance_m <= 30000 else "marathon"


def libelle_distance(distance_m: float) -> str:
    for lib, ref in (("5 km", 5000), ("10 km", 10000), ("Semi", 21097.5), ("Marathon", 42195)):
        if abs(distance_m - ref) <= 0.02 * ref:
            return lib
    return f"{distance_m / 1000:g} km"


def vma_depuis_course(distance_m: float, temps_s: float) -> float:
    """VMA (km/h) estimée à partir d'un chrono récent (formules de Daniels). Prudente : une VMA mesurée la remplace."""
    import math
    t = temps_s / 60
    v = distance_m / t
    vo2 = -4.60 + 0.182258 * v + 0.000104 * v * v
    frac = 0.8 + 0.1894393 * math.exp(-0.012778 * t) + 0.2989558 * math.exp(-0.1932605 * t)
    cible = vo2 / frac + 4.60
    a, b = 0.000104, 0.182258
    vm = (-b + math.sqrt(b * b + 4 * a * cible)) / (2 * a)
    return round(vm * 60 / 1000, 1)


def _lundi(d: date) -> date:
    return d - timedelta(days=d.weekday())


def _plage_allure(vma: float, bas: float, haut: float) -> list[int]:
    """[min, max] en s/km pour une plage de %VMA, bornée à la plage acceptée par valider_etapes."""
    lo = max(150, round(3600 / (vma * haut / 100)))
    hi = min(600, round(3600 / (vma * bas / 100)))
    return [lo, max(hi, lo + 5)]


def _choisir_jours(jours: list[str] | None, s: int, longue: str) -> list[str]:
    """Garde s jours en les espaçant au mieux, la sortie longue étant toujours conservée."""
    dispo = [j for j in JOURS_NOMS if j in (jours or JOURS_NOMS)]
    choisis = [longue]
    while len(choisis) < min(s, len(dispo)):
        reste = [j for j in dispo if j not in choisis]
        meilleur = max(reste, key=lambda j: (min(min(abs(JOURS_NOMS.index(j) - JOURS_NOMS.index(c)),
                                                       7 - abs(JOURS_NOMS.index(j) - JOURS_NOMS.index(c))) for c in choisis),
                                              -JOURS_NOMS.index(j)))
        choisis.append(meilleur)
    return sorted(choisis, key=JOURS_NOMS.index)


def _roles(jours: list[str], longue: str, q: int) -> dict[str, str]:
    """Attribue long / qualité (A, B) / ef. La qualité va aux jours les plus éloignés de la sortie longue."""
    i_l = JOURS_NOMS.index(longue)
    dist = lambda j: min((JOURS_NOMS.index(j) - i_l) % 7, (i_l - JOURS_NOMS.index(j)) % 7)
    roles = {longue: "long"}
    autres = [j for j in jours if j != longue]
    for etiquette in ("A", "B")[:q]:
        if not autres:
            break
        pris = [j for j, r in roles.items() if r in ("A", "B")]
        j = max(autres, key=lambda x: (min([dist(x)] + [min((JOURS_NOMS.index(x) - JOURS_NOMS.index(p)) % 7,
                                                            (JOURS_NOMS.index(p) - JOURS_NOMS.index(x)) % 7) for p in pris]),
                                       -JOURS_NOMS.index(x)))
        roles[j] = etiquette
        autres.remove(j)
    for j in autres:
        roles[j] = "ef"
    return roles


def _rep(n: int, travail: dict[str, Any], recup: dict[str, Any]) -> dict[str, Any]:
    return {"type": "repeat", "count": n, "etapes": [travail, recup]}


def _cadre(vma: float, corps: list[dict[str, Any]], echauf_s: int) -> list[dict[str, Any]]:
    return [{"type": "warmup", "duration_sec": echauf_s, "allure": _plage_allure(vma, 58, 66)}, *corps,
            {"type": "cooldown", "duration_sec": 600}]


def _seance_qualite(genre: str, prog: float, niveau: str, vma: float, cat: str, pct_course: float, reduit: bool,
                    echauf_s: int) -> dict[str, Any]:
    """Une séance de qualité. prog = progression 0..1 dans la préparation ; reduit = semaine de récupération ou d'affûtage."""
    deb, conf = niveau == "debutant", niveau == "confirme"
    if genre == "vma_courte":
        reps = round(6 + 4 * prog) - (2 if deb else 0)
        series = 1 if reduit else (2 if (prog < 0.6 or deb) else 3)
        pct = 95 if deb else 100
        interne = [{"type": "interval", "duration_sec": 30, "pct": pct}, {"type": "recovery", "duration_sec": 30}]
        serie = {"type": "repeat", "count": reps, "etapes": interne}
        corps = [serie] if series == 1 else [{"type": "repeat", "count": series,
                                              "etapes": [serie, {"type": "recovery", "duration_sec": 180}]}]
        titre = f"VMA {series}×({reps}×30''/30'')" if series > 1 else f"VMA {reps}×30''/30''"
        return {"titre": titre, "type_seance": "vma", "but": "VMA courte : relever le plafond aérobie à faible coût mécanique.",
                "etapes": _cadre(vma, corps, echauf_s)}
    if genre == "vma_longue":
        if prog < 0.34:
            n, d, pct, rec = 6 + round(prog * 10), 400, 98, 75
        elif prog < 0.67:
            n, d, pct, rec = 5 + (1 if prog > 0.5 else 0), 600, 97, 90
        else:
            n, d, pct, rec = 4 + (1 if conf else 0), 1000, 95, 120
        if cat in ("semi", "marathon"):
            n -= 1
        if reduit:
            n = max(3, round(n * 0.6))
        corps = [_rep(n, {"type": "interval", "end_distance_m": d, "pct": pct}, {"type": "recovery", "duration_sec": rec})]
        return {"titre": f"VMA {n}×{d} m", "type_seance": "vma",
                "but": f"VMA longue : tenir {pct} % de la VMA sur {d} m.", "etapes": _cadre(vma, corps, echauf_s)}
    if genre == "fartlek":
        n = round(6 + 4 * prog) if not reduit else 5
        corps = [_rep(n, {"type": "interval", "duration_sec": 60, "pct": 88}, {"type": "recovery", "duration_sec": 90})]
        return {"titre": f"Fartlek {n}×1' vif", "type_seance": "vma",
                "but": "Fartlek : apprendre à relancer sans se mettre dans le rouge.", "etapes": _cadre(vma, corps, echauf_s)}
    if genre == "tempo":
        pct = 80 if deb else 87 if conf else 85
        total = (15 + 15 * prog) if cat in ("5k", "10k") else (20 + 25 * prog)
        total *= 0.7 if deb else 1
        if reduit:
            total *= 0.6
        blocs = 3 if total <= 24 else 2
        each = max(5, round(total / blocs))
        corps = [_rep(blocs, {"type": "interval", "duration_sec": each * 60, "pct": pct},
                      {"type": "recovery", "duration_sec": 90 if deb else 120})]
        return {"titre": f"Seuil {blocs}×{each}'", "type_seance": "seuil",
                "but": f"Seuil : {each * blocs} min à {pct} % de la VMA, allure tenue mais contrôlée.",
                "etapes": _cadre(vma, corps, echauf_s)}
    # allure spécifique (allure de course)
    u0, u1, t0, t1, rec = _REGLES[cat]["spe"]
    unite = round((u0 + (u1 - u0) * prog) / 100) * 100
    total = (t0 + (t1 - t0) * prog) * (0.7 if deb else 1) * (0.6 if reduit else 1)
    n = max(2, round(total / unite))
    corps = [_rep(n, {"type": "interval", "end_distance_m": unite, "pct": round(pct_course)},
                  {"type": "recovery", "duration_sec": rec})]
    return {"titre": f"{n}×{unite} m allure course", "type_seance": "spe",
            "but": f"Allure de course ({round(pct_course)} % VMA) : {n * unite / 1000:g} km au total, pour mémoriser le rythme.",
            "etapes": _cadre(vma, corps, echauf_s)}


def _choix_qualite(cat: str, phase: str, k: int, niveau: str) -> tuple[str, str]:
    deb = niveau == "debutant"
    if phase == "base":
        return ("fartlek" if deb else "vma_courte"), "tempo"
    court = "fartlek" if deb else "vma_courte"
    if cat in ("5k", "10k"):
        return ("vma_courte" if deb else "vma_longue"), ("spe" if (k % 2 == 0 or cat == "5k") else "tempo")
    return ("tempo" if k % 2 == 0 else court), "spe"


def _normaliser_parametres(p: dict[str, Any], auj: date) -> tuple[dict[str, Any], list[str]]:
    """Valide et complète les réponses du formulaire. Lève ValueError avec un message lisible."""
    alertes: list[str] = []
    try:
        distance_m = float(p.get("distance_m") or float(p.get("distance_km") or 0) * 1000)
    except (TypeError, ValueError):
        raise ValueError("distance invalide") from None
    if not 3000 <= distance_m <= 60000:
        raise ValueError("distance de course entre 3 et 60 km")
    if distance_m > 45000:
        alertes.append("Au-delà du marathon, le plan reste construit sur la logique marathon : ajuste les sorties longues à la main.")
    try:
        obj = date.fromisoformat(str(p.get("date_objectif")))
    except ValueError:
        raise ValueError("date d'objectif invalide (AAAA-MM-JJ)") from None
    if obj <= auj:
        raise ValueError("la date d'objectif est passée ou c'est aujourd'hui")
    niveau = p.get("niveau") or "intermediaire"
    if niveau not in NIVEAUX:
        raise ValueError("niveau inconnu (debutant, intermediaire, confirme)")
    try:
        volume = float(p.get("volume_km"))
    except (TypeError, ValueError):
        raise ValueError("indique ton volume hebdomadaire actuel (km par semaine)") from None
    if not 5 <= volume <= 200:
        raise ValueError("volume hebdomadaire entre 5 et 200 km")
    try:
        s = int(p.get("seances") or 4)
    except (TypeError, ValueError):
        raise ValueError("nombre de séances invalide") from None
    if not 2 <= s <= 7:
        raise ValueError("entre 2 et 7 séances par semaine")
    cat = categorie_distance(distance_m)
    # VMA : mesurée > déduite d'un chrono récent > déduite de l'objectif (en dernier recours)
    vma = p.get("vma")
    source_vma = "mesurée"
    if vma not in (None, ""):
        vma = float(vma)
    elif p.get("ref_temps_s") and p.get("ref_distance_m"):
        vma = vma_depuis_course(float(p["ref_distance_m"]), float(p["ref_temps_s"]))
        source_vma = "estimée depuis ton chrono récent"
        alertes.append(f"VMA {vma:g} km/h estimée depuis ton chrono récent : fais un test de VMA dès que possible pour la corriger.")
    elif p.get("chrono_cible_s"):
        vma = vma_depuis_course(distance_m, float(p["chrono_cible_s"])) * 1.03
        vma = round(vma, 1)
        source_vma = "déduite de l'objectif"
        alertes.append(f"Sans VMA ni chrono récent, la VMA ({vma:g} km/h) est déduite de ton objectif : c'est une hypothèse optimiste.")
    else:
        raise ValueError("indique ta VMA, un chrono récent ou un chrono cible")
    if not 9 <= vma <= 25:
        raise ValueError("VMA entre 9 et 25 km/h")
    pct = _REGLES[cat]["pct"] + _DECALAGE_PCT[niveau]
    cible = p.get("chrono_cible_s")
    if cible:
        cible = float(cible)
        pct_obj = distance_m / cible * 3.6 / vma * 100
        if pct_obj > 100 or (cat != "5k" and pct_obj > pct + 6):
            alertes.append(f"Objectif ambitieux : il demande {pct_obj:.0f} % de ta VMA sur {libelle_distance(distance_m)} "
                           f"(attendu : environ {pct} %). Vérifie ta VMA ou vise plus large.")
        pct = max(60, min(100, pct_obj))
    else:
        cible = round(distance_m / (vma * pct / 100 / 3.6))
    # calendrier
    # Rétro-planning : le plan se compte à rebours depuis la course, il ne démarre pas le jour où on le crée.
    lundi_course = _lundi(obj)
    dispo = (lundi_course - _lundi(auj)).days // 7 + 1   # semaines utilisables, cette semaine comprise
    if dispo < 3:
        raise ValueError(f"trop court : {dispo} semaine(s) avant l'objectif, il en faut au moins 3")
    mini = _REGLES[cat]["mini"]
    demande = p.get("semaines")
    if demande not in (None, ""):
        try:
            n = int(demande)
        except (TypeError, ValueError):
            raise ValueError("durée du plan invalide (nombre de semaines)") from None
        if not 3 <= n <= 30:
            raise ValueError("durée du plan entre 3 et 30 semaines")
    elif p.get("date_debut"):
        try:
            n = (lundi_course - max(_lundi(auj), _lundi(date.fromisoformat(str(p["date_debut"]))))).days // 7 + 1
        except ValueError:
            raise ValueError("date de début invalide") from None
    else:
        n = _REGLES[cat]["duree"]
    if n > dispo:
        if demande not in (None, ""):
            alertes.append(f"Tu demandes {n} semaines, mais il n'en reste que {dispo} avant la course : le plan démarre cette semaine.")
        n = dispo
    debut = lundi_course - timedelta(weeks=n - 1)
    if n < mini:
        alertes.append(f"Préparation courte : {n} semaines pour {libelle_distance(distance_m)}, {mini} sont conseillées. "
                       f"Vise la régularité, pas la performance.")
    # jours
    jours = p.get("jours")
    if jours:
        jours = [j for j in JOURS_NOMS if j in jours]
        if len(jours) < 2:
            raise ValueError("choisis au moins 2 jours d'entraînement")
    longue = p.get("jour_longue") or ("dim" if (not jours or "dim" in jours) else jours[-1])
    if longue not in JOURS_NOMS:
        raise ValueError("jour de sortie longue inconnu")
    if jours and longue not in jours:
        alertes.append(f"La sortie longue ({longue}) n'était pas dans tes jours disponibles : je l'ai ajoutée.")
        jours = [j for j in JOURS_NOMS if j in jours or j == longue]
    if jours and len(jours) < s:
        alertes.append(f"Tu as indiqué {len(jours)} jours : le plan passe à {len(jours)} séances par semaine.")
        s = len(jours)
    if jours and len(jours) > s:
        jours = _choisir_jours(jours, s, longue)
    if not jours:
        jours = list(_JOURS_PAR_DEFAUT[s])
        if longue not in jours:
            jours = sorted(set(jours[:-1]) | {longue}, key=JOURS_NOMS.index)
    lieu = (p.get("lieu") or "").strip()
    nom = (p.get("nom") or "").strip() or f"{libelle_distance(distance_m)}{' ' + lieu if lieu else ''} · {obj.strftime('%d/%m/%Y')}"
    return ({"nom": nom[:80], "lieu": lieu, "distance_m": distance_m, "cat": cat, "obj": obj, "niveau": niveau, "volume": volume,
             "s": s, "vma": vma, "source_vma": source_vma, "pct": pct, "cible": float(cible), "debut": debut, "n": n,
             "jours": jours, "longue": longue}, alertes)


def generer_plan(p: dict[str, Any], auj: date | None = None) -> dict[str, Any]:
    """Réponses du formulaire -> plan au format JSON du cockpit (lisible par charger_plan_dict), plus alertes et résumé."""
    auj = auj or datetime.now().date()
    c, alertes = _normaliser_parametres(p, auj)
    cat, niveau, vma, n, s = c["cat"], c["niveau"], c["vma"], c["n"], c["s"]
    regle = _REGLES[cat]
    deb = niveau == "debutant"
    # --- phases et volumes ---
    affutage = min(regle["affutage"], max(1, n // 3))
    charge = n - affutage
    base = round(charge * (0.5 if deb else 0.4)) if charge >= 5 else 0
    recup = {i for i in range(charge) if (i + 1) % 4 == 0 and i + 1 != charge}
    charges = [i for i in range(charge) if i not in recup]
    pic_table = regle["pic"][NIVEAUX.index(niveau)]
    atteignable = c["volume"] * 1.1 ** max(len(charges) - 1, 0)
    pic = max(c["volume"], min(pic_table, atteignable))
    if pic < 0.6 * regle["pic"][1]:
        alertes.append(f"Volume de départ bas pour {libelle_distance(c['distance_m'])} : le pic du plan est d'environ {pic:.0f} km/semaine. "
                       f"Vise la distance plutôt qu'un chrono.")
    vol: list[float] = []
    for i in range(charge):
        if i in recup:
            vol.append(round((vol[-1] if vol else c["volume"]) * 0.75, 1))
        else:
            j = charges.index(i)
            vol.append(round(c["volume"] * (pic / c["volume"]) ** (j / (len(charges) - 1)) if len(charges) > 1 else c["volume"], 1))
    haut = max(vol) if vol else c["volume"]
    coef = {1: (0.6,), 2: (0.7, 0.45), 3: (0.8, 0.6, 0.4)}.get(affutage, (0.7, 0.45))
    vol += [round(haut * m, 1) for m in coef]
    # --- semaines ---
    jours_idx = {j: i for i, j in enumerate(JOURS_NOMS)}
    q = {2: 1, 3: 1, 4: 1 if deb else 2, 5: 2, 6: 2, 7: 2}[s]
    roles = _roles(c["jours"], c["longue"], q)
    vitesse_ef = vma * 0.67
    echauf = 600 if deb else 900
    semaines: list[dict[str, Any]] = []
    for i in range(n):
        lundi = c["debut"] + timedelta(weeks=i)
        en_affutage = i >= charge
        course_ici = i == n - 1
        phase = "affutage" if en_affutage else "base" if i < base else "specifique"
        reduit = i in recup or en_affutage
        precedentes = [x for x in charges if x <= i]
        j_charge = len(precedentes) - 1 if precedentes else 0
        prog = (j_charge / (len(charges) - 1)) if len(charges) > 1 else 0.5
        if en_affutage:
            prog = 0.3
        k = i - (base if phase == "specifique" else 0)
        qa, qb = _choix_qualite(cat, "base" if phase == "base" else "specifique", max(k, 0), niveau)
        seances: list[dict[str, Any]] = []
        titres_q: list[dict[str, Any]] = []
        for jour in c["jours"]:
            role = roles[jour]
            date_s = lundi + timedelta(days=jours_idx[jour])
            if date_s < auj or date_s > c["obj"] or (course_ici and date_s == c["obj"]):
                continue
            if course_ici and role in ("long", "A", "B"):
                role = "ef"  # semaine de course : plus de charge
            if role in ("A", "B"):
                genre = qa if role == "A" else qb
                if q == 1:  # une seule séance de qualité : on alterne A et B d'une semaine à l'autre
                    genre = qa if i % 2 == 0 else qb
                if role == "B" and (i in recup):
                    role = "ef"
                elif en_affutage and role == "B":
                    role = "ef"
                else:
                    x = _seance_qualite(genre, prog, niveau, vma, cat, c["pct"], reduit, echauf)
                    x["jour"] = jour
                    titres_q.append(x)
                    seances.append(x)
                    continue
            seances.append({"jour": jour, "role": role})
        # sortie longue et EF : on remplit le volume restant
        km_q = sum(_distance_estimee(etapes_depuis_coach(x["etapes"], vma, 1.0)) for x in titres_q) / 1000
        part = _PART_LONGUE[s]
        km_long = vol[i] * part
        cap_min = regle["longue"] * (0.85 if deb else 1.1 if niveau == "confirme" else 1.0)
        min_long = min(cap_min, km_long / vitesse_ef * 60)
        min_long = max(40, 5 * round(min_long / 5))
        n_ef = sum(1 for x in seances if x.get("role") == "ef")
        km_ef = max(0.0, vol[i] - km_q - min_long / 60 * vitesse_ef)
        plafond_ef = 50 if en_affutage else 55 if deb else 75
        plancher_ef = 30 if deb else 35
        min_ef = 5 * round(min(plafond_ef, max(plancher_ef, (km_ef / max(n_ef, 1)) / vitesse_ef * 60)) / 5)
        jours_ef = [x["jour"] for x in seances if x.get("role") == "ef"
                    and (c["obj"] - (lundi + timedelta(days=jours_idx[x["jour"]]))).days >= 2]
        jour_droites = jours_ef[-1] if course_ici and jours_ef else None
        finales: list[dict[str, Any]] = []
        for x in seances:
            r = x.get("role")
            if r is None:
                finales.append(x)
                continue
            if r == "long":
                dur = int(min_long * (0.7 if en_affutage else 1))
                bloc_spe = (cat in ("semi", "marathon") and phase == "specifique" and not deb and i not in recup
                            and (k % 2 == 1) and dur >= 90)
                if bloc_spe:
                    blk = 5 * round(dur * 0.3 / 5)
                    etapes = [{"type": "interval", "duration_sec": (dur - blk) * 60, "allure": _plage_allure(vma, 62, 72)},
                              {"type": "interval", "duration_sec": blk * 60, "pct": round(c["pct"])}]
                    titre, but = f"Sortie longue {dur}' dont {blk}' allure course", "Sortie longue avec bloc à allure de course : répéter le rythme sur jambes fatiguées."
                else:
                    etapes = [{"type": "interval", "duration_sec": dur * 60, "allure": _plage_allure(vma, 60, 72)}]
                    titre, but = f"Sortie longue {dur}'", "Endurance fondamentale longue : capillarisation, économie de course, endurance musculaire."
                finales.append({"jour": x["jour"], "titre": titre, "type_seance": "sl", "but": but, "etapes": etapes, "envoyable": True})
            else:
                dur = min_ef if not course_ici else 30
                etapes = [{"type": "interval", "duration_sec": dur * 60, "allure": _plage_allure(vma, 62, 72)}]
                lignes_droites = (x["jour"] == jour_droites) if course_ici else (not deb and phase != "affutage" and x["jour"] == c["jours"][0])
                titre = f"EF {dur}'"
                if lignes_droites and dur >= 30:
                    etapes.append(_rep(5 if not course_ici else 4, {"type": "interval", "duration_sec": 20, "pct": 95},
                                       {"type": "recovery", "duration_sec": 40}))
                    titre += " + lignes droites"
                finales.append({"jour": x["jour"], "titre": titre, "type_seance": "ef",
                                "but": "Endurance fondamentale : récupérer et construire le volume sans fatigue.", "etapes": etapes,
                                "envoyable": True})
        for x in finales:
            x["titre"] = f"S{i + 1} · {x['titre']}"
            x.pop("role", None)
        if course_ici:
            jour_c = JOURS_NOMS[c["obj"].weekday()]
            finales = [x for x in finales if x["jour"] != jour_c]
            finales.append({"jour": jour_c, "titre": f"{libelle_distance(c['distance_m'])} · objectif {_fmt_chrono_s(c['cible'])}",
                            "type_seance": "course",
                            "but": f"Allure visée {_fmt_allure_s(c['cible'] / (c['distance_m'] / 1000))}/km. Pas de départ trop rapide.",
                            "etapes": [], "envoyable": False})
        finales.sort(key=lambda x: jours_idx[x["jour"]])
        titre_sem = {"base": "Base", "specifique": "Spécifique", "affutage": "Affûtage"}[phase]
        if course_ici:
            titre_sem = "Semaine de course"
        elif i in recup:
            titre_sem += " · récupération"
        km_prevus = sum(_distance_estimee(etapes_depuis_coach(x["etapes"], vma, 1.0)) for x in finales) / 1000
        semaines.append({"num": i + 1, "lundi": lundi.isoformat(), "titre": titre_sem,
                         "objectif": f"Environ {km_prevus:.0f} km prévus." + (" Semaine allégée pour absorber la charge." if i in recup else ""),
                         "seances": finales})
    cle = "gen-" + re.sub(r"[^a-z0-9]+", "-", c["nom"].lower()).strip("-") + "-" + c["obj"].isoformat()
    plan = {"cle": cle, "nom": c["nom"], "type_course": libelle_distance(c["distance_m"]), "lieu": c["lieu"] or "-",
            "date_objectif": c["obj"].isoformat(), "distance_m": int(round(c["distance_m"])), "chrono_cible_s": int(round(c["cible"])),
            "vma_reference": c["vma"], "fenetre_pct": 1.0,
            "notes": f"Plan généré par le cockpit. Niveau {niveau}, VMA {c['vma']:g} km/h ({c['source_vma']}), "
                     f"{s} séances/semaine, allure de course {round(c['pct'])} % VMA.",
            "semaines": semaines}
    return {"plan": plan, "alertes": alertes + _controles_plan(plan, vol, c),
            "resume": {"semaines": n, "debut": c["debut"].isoformat(), "volume_depart_km": c["volume"], "pic_km": round(max(vol), 1), "seances": s,
                       "vma": c["vma"], "source_vma": c["source_vma"], "pct_course": round(c["pct"]),
                       "chrono_cible_s": int(round(c["cible"]))}}


def _fmt_chrono_s(s: float) -> str:
    s = round(s)
    h, m, r = s // 3600, s % 3600 // 60, s % 60
    return f"{h}h{m:02d}'{r:02d}" if h else f"{m}'{r:02d}"


def _fmt_allure_s(s: float) -> str:
    s = round(s)
    return f"{s // 60}'{s % 60:02d}"


def _controles_plan(plan: dict[str, Any], vol: list[float], c: dict[str, Any]) -> list[str]:
    """Contrôles automatiques sur le plan produit : étapes valides, pas de dures d'affilée, volumes cohérents."""
    out: list[str] = []
    dur = {"vma", "seuil", "spe", "course"}
    derniere: tuple[date, str] | None = None
    vus = sorted(((date.fromisoformat(w["lundi"]) + timedelta(days=JOURS_IDX[x["jour"]]), x, w["num"])
                  for w in plan["semaines"] for x in w["seances"]), key=lambda t: t[0])
    for d, x, num in vus:
        etapes = etapes_depuis_coach(x["etapes"], plan["vma_reference"], 1.0)
        if etapes:
            valider_etapes(_sans_pct(etapes))
        if x["type_seance"] in dur:
            if derniere and (d - derniere[0]).days == 1:
                out.append(f"S{num} : deux séances dures d'affilée ({derniere[1]} puis {x['titre']}). Décale l'une des deux.")
            derniere = (d, x["titre"])
    reels = []
    for w in plan["semaines"]:
        km = sum(_distance_estimee(etapes_depuis_coach(x["etapes"], plan["vma_reference"], 1.0)) for x in w["seances"]) / 1000
        reels.append(km)
    for i, (km, cible) in enumerate(zip(reels, vol)):
        if cible >= 15 and km > cible * 1.25 and i < len(reels) - 1:
            out.append(f"S{i + 1} : environ {km:.0f} km prévus pour {cible:.0f} km visés. Réduis une séance si tu sens la charge monter.")
    return out



def coach_ia_disponible() -> bool:
    """Le coach conversationnel passe par la commande « claude ». Absente : le reste du cockpit marche, sans lui."""
    try:
        _chemin_claude()
        return True
    except RuntimeError:
        return False


def defauts_constructeur() -> dict[str, Any]:
    """Valeurs proposées dans le formulaire (modifiables) : volume des 4 dernières semaines, dernière VMA utilisée."""
    with connecter_lecture() as conn:
        km = conn.execute("""SELECT COALESCE(SUM(distance_m), 0) / 1000.0 FROM v_activites
                             WHERE est_course = 1 AND substr(date_debut, 1, 10) >= date('now', '-28 day', 'localtime')""").fetchone()[0]
        v = conn.execute("SELECT vma_reference FROM plans WHERE vma_reference IS NOT NULL ORDER BY date_objectif DESC LIMIT 1").fetchone()
    return {"version_api": VERSION_API, "volume_km": round(km / 4) if km else None,
            "vma": v[0] if v else (VMA_KMH if REGLAGES_OK else None), "reglages_ok": REGLAGES_OK,
            "coach_ia": coach_ia_disponible(), "aujourdhui": datetime.now().date().isoformat()}


def apercu_plan(params: dict[str, Any]) -> dict[str, Any]:
    """Génère le plan sans rien écrire : séances lisibles, alertes, chevauchement avec les plans actifs."""
    r = generer_plan(params)
    plan = r["plan"]
    for w in plan["semaines"]:
        for x in w["seances"]:
            et = etapes_depuis_coach(x["etapes"], plan["vma_reference"], 1.0)
            x["lignes"] = _lignes_lisibles(aplatir_repetitions(_sans_pct(et))) if et else []
            x["duree_s"] = _duree_estimee(et) if et else None
            x["distance_m"] = _distance_estimee(et) if et else (plan["distance_m"] if x["type_seance"] == "course" else None)
        w["km"] = round(sum((x["distance_m"] or 0) for x in w["seances"]) / 1000)
    debut = plan["semaines"][0]["lundi"]
    with connecter_lecture() as conn:
        deja = conn.execute("SELECT 1 FROM plans WHERE cle = ?", (plan["cle"],)).fetchone() is not None
        chevauche = [dict(x) for x in conn.execute(
            "SELECT nom, date_debut, date_objectif FROM plans WHERE statut = 'actif' AND date_objectif >= ? AND date_debut <= ?",
            (debut, plan["date_objectif"]))]
    r["existe"] = deja
    r["chevauche"] = chevauche
    r["version_api"] = VERSION_API
    return r


def creer_plan_genere(params: dict[str, Any]) -> dict[str, Any]:
    """Régénère le plan côté serveur (le client n'envoie que ses réponses), le charge en séances 'prevue'. Rien ne part vers Garmin."""
    r = generer_plan(params)
    plan = r["plan"]
    with connecter_lecture() as conn:
        if conn.execute("SELECT 1 FROM plans WHERE cle = ?", (plan["cle"],)).fetchone():
            raise ValueError("un plan avec ce nom et cette date d'objectif existe déjà : change le nom")
    res = charger_plan_dict(plan)
    return {"version_api": VERSION_API, "id": res["id"], "cle": res["cle"], "seances": res["creees"], "alertes": r["alertes"]}


def donnees_plans() -> dict[str, Any]:
    auj = datetime.now().date()
    with connecter_lecture() as conn:
        plans = [dict(r) for r in conn.execute("SELECT * FROM plans ORDER BY date_objectif DESC")]
        for p in plans:
            meta = json.loads(p.pop("contenu_json") or "{}")
            seances = [dict(r) for r in conn.execute(
                "SELECT * FROM seances_prevues WHERE plan_id = ? ORDER BY date", (p["id"],))]
            # réalisé : une course le même jour
            for x in seances:
                c = json.loads(x.pop("contenu_json") or "{}")
                x["lignes"] = _lignes_lisibles(aplatir_repetitions(_sans_pct(c.get("etapes") or [])))
                x.update({"etapes": c.get("etapes") or [], "vma": c.get("vma")})
                x["realise"] = _realise_du_jour(conn, x["date"])
                x["jour"] = ("lun", "mar", "mer", "jeu", "ven", "sam", "dim")[datetime.fromisoformat(x["date"]).weekday()]
                x["passee"] = x["date"] < auj.isoformat()
            forme = etat_forme()
            for x in seances:
                if (x["type_seance"] in ("vma", "seuil", "course") and not x["passee"]
                        and x["date"] <= (auj + timedelta(days=2)).isoformat() and forme["couleur"] in ("orange", "rouge")):
                    x["alerte_forme"] = {"couleur": forme["couleur"], "conseil": forme["conseil"]}
            semaines = []
            for w in meta.get("semaines", []):
                ss = [x for x in seances if x["semaine"] == w["num"]]
                fin = (datetime.fromisoformat(w["lundi"]).date() + timedelta(days=6)).isoformat()
                km_r = conn.execute("""SELECT round(coalesce(sum(distance_m), 0) / 1000.0, 1), count(*) FROM v_activites
                                       WHERE est_course AND substr(date_debut, 1, 10) BETWEEN ? AND ?""", (w["lundi"], fin)).fetchone()
                passees = [x for x in ss if x["passee"] and x["envoyable"]]
                w = {**w, "km_realises": km_r[0], "nb_sorties": km_r[1], "nb_passees": len(passees),
                     "nb_faites": len([x for x in passees if x["realise"]]), "commencee": w["lundi"] <= auj.isoformat()}
                a_envoyer = [x for x in ss if x["statut"] == "prevue" and x["envoyable"] and not x["passee"]]
                semaines.append({**w, "dimanche": fin, "seances": ss,
                                 "km_estimes": round(sum((x["distance_prevue_m"] or 0) for x in ss) / 1000),
                                 "nb_a_envoyer": len(a_envoyer),
                                 "en_cours": w["lundi"] <= auj.isoformat() <= fin})
            prochaine = next((w["num"] for w in semaines if w["nb_a_envoyer"]), None)
            fini = p["date_objectif"] < auj.isoformat()
            course = next((x for x in seances if x["type_seance"] == "course"), None)
            p.update({"archive": p["statut"] in ("termine", "abandonne"),
                      "archivable": p["statut"] == "actif" and fini,
                      "desarchivable": p["statut"] == "termine",
                      "etat": "abandonne" if p["statut"] == "abandonne" else "termine" if fini else "en_cours" if p["date_debut"] <= auj.isoformat() else "a_venir",
                      "resultat": course["realise"] if course and course.get("realise") else None,
                      "nb_seances": len([x for x in seances if x["envoyable"]]),
                      "nb_realisees": len([x for x in seances if x["envoyable"] and x["realise"]]),
                      "semaines": semaines, "semaine_a_injecter": None if fini else prochaine,
                      "jours_restants": (datetime.fromisoformat(p["date_objectif"]).date() - auj).days,
                      "allure_cible_s_km": p["chrono_cible_s"] / (p["distance_m"] / 1000) if p["distance_m"] else None})
    return {"version_api": VERSION_API, "plans": plans}


def archiver_plan(plan_id: int, archiver: bool = True) -> dict[str, Any]:
    """Range un plan terminé dans l'archive (statut 'termine'), ou l'en sort (retour à 'actif'). Un plan 'abandonne' est
    déjà dans l'archive. Ne touche ni aux séances ni à Garmin. Le statut survit à un rechargement du plan
    (charger_plan ne réécrit pas le statut) ; le coach ne lit que les plans 'actif'."""
    with connecter() as conn:
        p = conn.execute("SELECT id, nom, statut, date_objectif FROM plans WHERE id = ?", (plan_id,)).fetchone()
        if not p:
            raise ValueError("plan introuvable")
        if archiver:
            if p["statut"] in ("termine", "abandonne"):
                raise ValueError("ce plan est déjà archivé")
            if p["statut"] != "actif":
                raise ValueError("seul un plan actif peut être archivé")
            if p["date_objectif"] >= datetime.now().date().isoformat():
                raise ValueError("ce plan n'est pas terminé : archive-le après la date de l'objectif")
            nouveau = "termine"
        else:
            if p["statut"] != "termine":
                raise ValueError("ce plan n'est pas dans l'archive (ou il est abandonné)")
            nouveau = "actif"
        conn.execute("UPDATE plans SET statut = ? WHERE id = ?", (nouveau, plan_id))
        conn.execute("INSERT INTO journal_decisions (sujet, decision, raison, plan_id) VALUES ('plan', ?, ?, ?)",
                     (f"{'Archivé' if archiver else 'Sorti de l archive'} : {p['nom']}", "depuis le cockpit", plan_id))
        conn.commit()
    return {"version_api": VERSION_API, "id": plan_id, "statut": nouveau}


def injecter_semaine(plan_id: int, semaine: int, confirmer: bool) -> dict[str, Any]:
    """Envoie vers Garmin les séances encore 'prévues' (envoyables, non passées) d'une semaine du plan."""
    auj = datetime.now().date().isoformat()
    with connecter_lecture() as conn:
        ss = [dict(r) for r in conn.execute("""SELECT * FROM seances_prevues WHERE plan_id = ? AND semaine = ? AND statut = 'prevue'
                                               AND envoyable = 1 AND date >= ? ORDER BY date""", (plan_id, semaine, auj))]
    apercu = []
    for x in ss:
        c = json.loads(x["contenu_json"])
        etapes = aplatir_repetitions(_sans_pct(c["etapes"]))
        apercu.append({"id": x["id"], "date": x["date"], "titre": x["titre"], "type_seance": x["type_seance"],
                       "lignes": _lignes_lisibles(etapes), "duree_s": _duree_estimee(etapes),
                       "garde_fous": garde_fous(x["date"], x["type_seance"], exclure_id=x["id"], plan_id=plan_id),
                       "_etapes": etapes, "_vma": c.get("vma")})
    res = {"version_api": VERSION_API, "plan_id": plan_id, "semaine": semaine,
           "seances": [{k: v for k, v in a.items() if not k.startswith("_")} for a in apercu], "envoyees": []}
    if not confirmer or not apercu:
        return res
    for a in apercu:
        if any(g["niveau"] == "bloquant" for g in a["garde_fous"]):
            res["envoyees"].append({"id": a["id"], "ok": False, "erreur": "garde-fou bloquant"})
            continue
        try:
            wid = envoyer_vers_garmin(a["titre"], a["_etapes"], a["date"], a["type_seance"], a["duree_s"],
                                      {"vma": a["_vma"]}, f"Plan, semaine {semaine}", seance_id=a["id"])
            res["envoyees"].append({"id": a["id"], "ok": True, "garmin_workout_id": wid})
        except RuntimeError as e:  # on s'arrête net : la suite reste 'prévue', relançable
            res["envoyees"].append({"id": a["id"], "ok": False, "erreur": str(e)})
            break
    return res


# ---------------------------------------------------------------------------
# SANTÉ ET NUTRITION
# ---------------------------------------------------------------------------
def charger_referentiel() -> None:
    init_db(bavard=False)
    fs, fn = DOSSIER_REFERENTIEL / "sante.json", DOSSIER_REFERENTIEL / "nutrition.json"
    with connecter() as conn:
        if fs.exists():
            champs = ["cle", "debut", "debut_texte", "fin", "zone", "type", "titre", "cause", "traitement", "duree_texte",
                      "impact", "suivi", "statut", "a_completer", "tri"]
            if set(champs) - colonnes(conn, "sante_evenements"):
                sys.exit("Table sante_evenements incomplète : lance python cockpit.py init")
            evs = json.loads(fs.read_text(encoding="utf-8"))["evenements"]
            for e in evs:
                vals = [e.get(c) for c in champs]
                conn.execute(f"""INSERT INTO sante_evenements ({','.join(champs)}) VALUES ({','.join('?' * len(champs))})
                                 ON CONFLICT(cle) DO UPDATE SET {','.join(f'{c}=excluded.{c}' for c in champs[1:])},
                                 maj_le=datetime('now','localtime')""", vals)
            print(f"Santé : {len(evs)} événements chargés.")
        if fn.exists():
            nd = json.loads(fn.read_text(encoding="utf-8"))
            for x in nd.get("produits", []):
                conn.execute("""INSERT INTO produits (marque, nom, format_g, glucides_g, sucres_g, sodium_mg, cafeine_mg, autres)
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(marque, nom) DO UPDATE SET format_g=excluded.format_g,
                                glucides_g=excluded.glucides_g, sucres_g=excluded.sucres_g, sodium_mg=excluded.sodium_mg,
                                cafeine_mg=excluded.cafeine_mg, autres=excluded.autres""",
                             (x["marque"], x["nom"], x.get("format_g"), x.get("glucides_g"), x.get("sucres_g"),
                              x.get("sodium_mg"), x.get("cafeine_mg"), x.get("autres")))
            for pr in nd.get("protocoles", []):
                aid = None
                if pr.get("lien_course"):
                    r = conn.execute("SELECT activity_id FROM v_activites WHERE nom LIKE ? ORDER BY date_debut DESC LIMIT 1",
                                     (pr["lien_course"] + "%",)).fetchone()
                    aid = r[0] if r else None
                ex = conn.execute("SELECT id FROM nutrition_protocoles WHERE nom = ?", (pr["nom"],)).fetchone()
                vals = (pr.get("categorie"), aid, pr.get("date"), pr.get("prevu"), pr.get("realise"), pr.get("glucides_h"),
                        pr.get("verdict"), pr.get("notes"))
                if ex:
                    conn.execute("""UPDATE nutrition_protocoles SET categorie=?, activity_id=?, date=?, prevu=?, realise=?,
                                    glucides_h=?, verdict=?, notes=? WHERE id=?""", (*vals, ex[0]))
                else:
                    conn.execute("""INSERT INTO nutrition_protocoles (nom, categorie, activity_id, date, prevu, realise, glucides_h,
                                    verdict, notes) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""", (pr["nom"], *vals))
            print(f"Nutrition : {len(nd.get('protocoles', []))} protocoles, {len(nd.get('produits', []))} produits.")
        fc = DOSSIER_REFERENTIEL / "courses.json"
        if fc.exists():
            n, sans = charger_courses(conn, json.loads(fc.read_text(encoding="utf-8"))["courses"]), []
            sans = [r[0] for r in conn.execute("""SELECT nom || ' (' || date || ')' FROM courses
                                                  WHERE statut = 'fait' AND activity_id IS NULL""")]
            print(f"Hall of Fame : {n} courses et records chargés." + (f" Sans sortie retrouvée : {', '.join(sans)}." if sans else ""))
        conn.commit()


DISTANCES_HOF = {"marathon": 42195.0, "semi": 21097.5, "10km": 10000.0, "5km": 5000.0, "1km": 1000.0}


def charger_courses(conn: sqlite3.Connection, courses: list[dict[str, Any]]) -> int:
    """Upsert du référentiel ; chaque course est rattachée à la sortie du jour la plus proche de la distance.
    Chrono retenu à l'affichage : officiel, sinon chrono_s (effort mesuré), sinon temps écoulé de la sortie."""
    cles = []
    for c in courses:
        aid, duree = None, None
        if c.get("statut", "fait") == "fait":
            if c["categorie"] == "1km":  # kilomètre lancé au milieu d'une sortie : la sortie la plus longue du jour
                r = conn.execute("""SELECT activity_id, duree_s FROM v_activites WHERE est_course AND substr(date_debut, 1, 10) = ?
                                    ORDER BY distance_m DESC LIMIT 1""", (c["date"],)).fetchone()
            else:  # à distance égale (±8 %), la plus rapide : écarte l'échauffement et le retour au calme du même jour
                dn = DISTANCES_HOF[c["categorie"]]
                r = conn.execute("""SELECT activity_id, duree_s FROM v_activites WHERE est_course AND substr(date_debut, 1, 10) = ?
                                    ORDER BY abs(coalesce(distance_m, 0) - ?) > ? * 0.08, duree_s, abs(coalesce(distance_m, 0) - ?)
                                    LIMIT 1""", (c["date"], dn, dn, dn)).fetchone()
            if r:
                aid, duree = r[0], r[1]
        chrono = c.get("chrono_s") or (duree if c["categorie"] != "1km" else None)
        conn.execute("""INSERT INTO courses (cle, categorie, nature, nom, lieu, date, chrono_officiel_s, chrono_s, major, statut,
                                             contexte, lecon, activity_id, a_verifier)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                        ON CONFLICT(cle) DO UPDATE SET categorie=excluded.categorie, nature=excluded.nature, nom=excluded.nom,
                          lieu=excluded.lieu, date=excluded.date, chrono_officiel_s=excluded.chrono_officiel_s,
                          chrono_s=excluded.chrono_s, major=excluded.major, statut=excluded.statut, contexte=excluded.contexte,
                          lecon=excluded.lecon, activity_id=excluded.activity_id, a_verifier=excluded.a_verifier,
                          maj_le=datetime('now','localtime')""",
                     (c["cle"], c["categorie"], c.get("nature", "course"), c["nom"], c.get("lieu"), c["date"],
                      c.get("chrono_officiel_s"), chrono, int(bool(c.get("major"))), c.get("statut", "fait"),
                      c.get("contexte"), c.get("lecon"), aid, c.get("a_verifier")))
        cles.append(c["cle"])
    if cles:  # une course retirée du référentiel disparaît du Hall of Fame (les records détectés automatiquement restent)
        conn.execute(f"DELETE FROM courses WHERE origine = 'referentiel' AND cle NOT IN ({','.join('?' * len(cles))})", cles)
    # le référentiel prime : un record automatique du même jour et de la même distance devient inutile
    conn.execute("""DELETE FROM courses WHERE origine = 'auto' AND EXISTS (
                        SELECT 1 FROM courses r WHERE r.origine = 'referentiel' AND r.categorie = courses.categorie AND r.date = courses.date)""")
    return len(cles)


def _moities(conn: sqlite3.Connection, aid: str) -> dict[str, Any] | None:
    pts = conn.execute("SELECT t_s, distance_m FROM points WHERE activity_id = ? AND distance_m IS NOT NULL ORDER BY t_s",
                       (aid,)).fetchall()
    if len(pts) < 60:
        return None
    tot_d, t0, t1 = pts[-1][1], pts[0][0], pts[-1][0]
    mi = next(p for p in pts if p[1] >= tot_d / 2)
    a1, a2 = (mi[0] - t0) / (mi[1] / 1000), (t1 - mi[0]) / ((tot_d - mi[1]) / 1000)
    return {"allure_1_s_km": round(a1, 1), "allure_2_s_km": round(a2, 1), "ecart_s_km": round(a2 - a1, 1)}


_COURSES_CHARGEES = {"mtime": None}


def courses_a_jour() -> None:
    """Recharge data/referentiel/courses.json dès qu'il change : plus besoin de charger-referentiel pour le Hall of Fame."""
    f = DOSSIER_REFERENTIEL / "courses.json"
    if not f.exists():
        return
    mtime = f.stat().st_mtime
    if _COURSES_CHARGEES["mtime"] == mtime:
        return
    with connecter() as conn:
        charger_courses(conn, json.loads(f.read_text(encoding="utf-8"))["courses"])
    _COURSES_CHARGEES["mtime"] = mtime


_SQL_HOF = """
    SELECT c.*, a.distance_m, a.allure_moy_s_km, a.fc_moy, a.fc_max, a.denivele_pos_m, a.rpe, a.forme_ressentie,
           a.notes, m.temperature_c, m.vent_ms, m.rafale_ms
    FROM courses c LEFT JOIN activites a USING(activity_id) LEFT JOIN meteo_activite m USING(activity_id)
    WHERE c.en_attente = ? ORDER BY c.date"""


def _source_chrono(c: dict[str, Any]) -> str:
    if c["chrono_officiel_s"]:
        return "officiel"
    if c.get("origine") == "auto":
        return "mesuré par GPS"
    return "effort mesuré" if c["nature"] == "effort" else "temps de la sortie"


def donnees_hall_of_fame() -> dict[str, Any]:
    courses_a_jour()
    with connecter_lecture() as conn:
        lignes = [dict(r) for r in conn.execute(_SQL_HOF, (0,))]
        attente = [dict(r) for r in conn.execute(_SQL_HOF, (1,))]  # records détectés, en attente de ton clic (valider ou rejeter)
        for c in lignes + attente:
            c["chrono_retenu_s"] = c["chrono_officiel_s"] or c["chrono_s"]
            c["source_chrono"] = _source_chrono(c)
        for c in lignes:
            c["moities"] = _moities(conn, c["activity_id"]) if c["activity_id"] and c["categorie"] in ("marathon", "semi") else None
    records = {}
    for cat in ("1km", "5km", "10km", "semi", "marathon"):
        progression, meilleur = [], None
        for c in lignes:  # ordre chronologique : chaque amélioration est un ancien record
            if c["categorie"] == cat and c["statut"] == "fait" and c["chrono_retenu_s"]:
                if meilleur is None or c["chrono_retenu_s"] < meilleur:
                    meilleur = c["chrono_retenu_s"]
                    progression.append({k: c[k] for k in ("cle", "nom", "date", "chrono_retenu_s", "source_chrono", "activity_id")})
        if progression:
            records[cat] = {"actuel": progression[-1], "precedent": progression[-2] if len(progression) > 1 else None,
                            "progression": progression, "distance_m": DISTANCES_HOF[cat]}
    for p in attente:
        r = records.get(p["categorie"])
        p["record_s"] = r["actuel"]["chrono_retenu_s"] if r else None
    majors = [c for c in lignes if c["major"] and c["statut"] == "fait"]
    return {"version_api": VERSION_API, "courses": lignes, "records": records, "en_attente": attente,
            "majors": {"faits": [c["lieu"] for c in majors], "six_star": ["Tokyo", "Boston", "Londres", "Berlin", "Chicago", "New York"]}}


# ---------------------------------------------------------------------------
# RECORDS AUTOMATIQUES : après chaque synchro, le meilleur temps de chaque nouvelle sortie sur 1 km, 5 km, 10 km, semi
# et marathon (fenêtre glissante sur les points GPS) est comparé aux records validés du Hall of Fame. Un meilleur temps
# n'entre jamais seul : il apparaît en tête de la page « Nouveaux records à valider », où tu le valides (couleur montre,
# ou verte si tu saisis ton chrono officiel) ou tu le rejettes.
# ---------------------------------------------------------------------------
LIBELLES_HOF = {"1km": "1 km", "5km": "5 km", "10km": "10 km", "semi": "semi", "marathon": "marathon"}
EFFORTS_HOF = ("1km", "5km")      # cherchés dans n'importe quelle sortie de course à pied
MARGE_MIN_S = 1.0                 # 1 s d'avance sur le record validé (en dessous, c'est du bruit de méthode)
TOLERANCE_DISTANCE = 0.015        # une course mesurée jusqu'à 1,5 % trop courte est évaluée au prorata


def meilleur_temps(T: list[float], X: list[float], d: float) -> float | None:
    """Plus petit temps (s) pour couvrir exactement `d` mètres : fenêtre glissante sur les points GPS (T en secondes,
    X distance cumulée croissante en mètres), début interpolé. Écarte les artefacts GPS (plus de 7 m/s)."""
    import bisect
    if len(T) < 30 or X[-1] - X[0] < d:
        return None
    meilleur = None
    for k in range(1, len(X)):
        cible = X[k] - d
        if cible < X[0]:
            continue
        i = bisect.bisect_right(X, cible) - 1      # X[i] <= cible < X[i + 1], donc i + 1 <= k
        t0 = T[i] + (T[i + 1] - T[i]) * (cible - X[i]) / (X[i + 1] - X[i])
        dt = T[k] - t0
        if dt > 0 and d / dt < 7.0 and (meilleur is None or dt < meilleur):
            meilleur = dt
    return meilleur


def _points_gps(conn: sqlite3.Connection, aid: str) -> tuple[list[float], list[float]]:
    T: list[float] = []
    X: list[float] = []
    maxi = 0.0
    for t, x in conn.execute("""SELECT t_s, distance_m FROM points
                                WHERE activity_id = ? AND t_s IS NOT NULL AND distance_m IS NOT NULL ORDER BY t_s""", (aid,)):
        maxi = max(maxi, x)                         # distance cumulée jamais décroissante (artefacts GPS)
        T.append(t)
        X.append(maxi)
    return T, X


def _record_hof(conn: sqlite3.Connection, cat: str) -> tuple[float, bool] | None:
    """Meilleur temps validé de la catégorie : (secondes, est_officiel). Les records en attente ne comptent pas."""
    r = conn.execute("""SELECT coalesce(chrono_officiel_s, chrono_s) AS c, chrono_officiel_s IS NOT NULL AS off FROM courses
                        WHERE categorie = ? AND statut = 'fait' AND en_attente = 0
                          AND coalesce(chrono_officiel_s, chrono_s) IS NOT NULL ORDER BY c LIMIT 1""", (cat,)).fetchone()
    return (float(r[0]), bool(r[1])) if r else None


def detecter_records(conn: sqlite3.Connection, depuis: str | None = None, simuler: bool = False) -> list[dict[str, Any]]:
    """Examine les sorties pas encore traitées (ou toutes celles depuis `depuis`) et ajoute au Hall of Fame les records.
    1 km et 5 km : dans toute sortie de course à pied. 10 km, semi, marathon : seulement dans une sortie classée « course »
    de longueur voisine. Tout meilleur temps est enregistré « en attente » : il ne compte comme record qu'une fois validé
    dans la page. Premier passage : l'historique sert de base, seules les sorties des 3 derniers jours sont examinées."""
    if depuis is None and not conn.execute("SELECT 1 FROM records_traites LIMIT 1").fetchone():
        limite = (datetime.now() - timedelta(days=3)).strftime("%Y-%m-%d")
        conn.execute("INSERT OR IGNORE INTO records_traites (activity_id) SELECT activity_id FROM activites WHERE substr(date_debut, 1, 10) < ?",
                     (limite,))
    base = """SELECT activity_id, nom, date_debut, type_seance FROM v_activites
              WHERE type = 'running' AND a_points = 1 AND coalesce(distance_m, 0) >= 900"""
    if depuis:
        datetime.strptime(depuis, "%Y-%m-%d")       # ValueError si le format est faux
        sorties = conn.execute(base + " AND substr(date_debut, 1, 10) >= ? ORDER BY date_debut", (depuis,)).fetchall()
    else:
        sorties = conn.execute(base + " AND activity_id NOT IN (SELECT activity_id FROM records_traites) ORDER BY date_debut").fetchall()
    resultats: list[dict[str, Any]] = []
    for s in sorties:
        aid, jour = s["activity_id"], s["date_debut"][:10]
        T, X = _points_gps(conn, aid)
        if len(T) < 30:
            continue                                # points pas encore exploitables : revu à la prochaine synchro
        total = X[-1] - X[0]
        nb = 0
        for cat in ("1km", "5km", "10km", "semi", "marathon"):
            d = DISTANCES_HOF[cat]
            course = cat not in EFFORTS_HOF
            if course and (s["type_seance"] != "course" or total > d * 1.08):
                continue
            if total >= d:
                temps = meilleur_temps(T, X, d)
            elif course and total >= d * (1 - TOLERANCE_DISTANCE):
                temps = (T[-1] - T[0]) * d / total  # course mesurée un peu courte : temps ramené à la distance
            else:
                temps = None
            if not temps:
                continue
            rec = _record_hof(conn, cat)
            gain = rec[0] - temps if rec else None
            if rec and gain < MARGE_MIN_S:
                continue
            cle = f"auto-{cat}-{aid.replace(':', '-')}"
            if conn.execute("SELECT 1 FROM courses WHERE cle = ? OR (categorie = ? AND date = ? AND statut = 'fait')",
                            (cle, cat, jour)).fetchone():
                continue                            # déjà au Hall of Fame (référentiel ou détection précédente)
            lib = LIBELLES_HOF[cat]
            nom = (s["nom"] or f"Course {lib}") if course else f"RP {lib} (auto)"
            contexte = (f"Détecté automatiquement après la sortie du {jour} : meilleur temps sur {lib} exactement, par fenêtre glissante "
                        f"sur le GPS (sortie complète : {total / 1000:.2f} km en {_fmt_chrono_s(T[-1] - T[0])}).")
            conn.execute("""INSERT INTO courses (cle, categorie, nature, nom, lieu, date, chrono_officiel_s, chrono_s, major, statut,
                                                 contexte, activity_id, a_verifier, origine, en_attente)
                            VALUES (?, ?, ?, ?, NULL, ?, NULL, ?, 0, 'fait', ?, ?, ?, 'auto', 1)""",
                         (cle, cat, "course" if course else "effort", nom, jour, round(temps, 1), contexte, aid,
                          "temps GPS, souvent un peu optimiste : saisis ton chrono officiel pour le confirmer" if course else None))
            nb += 1
            texte = f"{lib} {_fmt_chrono_s(temps)} le {jour}"
            if rec:
                texte += f" (record {'officiel ' if rec[1] else ''}précédent {_fmt_chrono_s(rec[0])}, {gain:.0f} s de mieux)"
            texte += " : à valider dans le Hall of Fame"
            resultats.append({"activity_id": aid, "date": jour, "categorie": cat, "nature": "course" if course else "effort",
                              "chrono_s": round(temps, 1), "record_s": rec[0] if rec else None, "en_attente": True, "libelle": texte})
        conn.execute("""INSERT INTO records_traites (activity_id, nb_records) VALUES (?, ?)
                        ON CONFLICT(activity_id) DO UPDATE SET nb_records = max(nb_records, excluded.nb_records),
                                                               traite_le = datetime('now','localtime')""", (aid, nb))
    if simuler:
        conn.rollback()
    else:
        conn.commit()
    return resultats


def valider_record_auto(cle: str, chrono_s: Any = None) -> dict[str, Any]:
    """Valide un record détecté automatiquement : il entre au Hall of Fame avec son temps GPS, ou avec ton chrono
    officiel si tu le donnes (il prend alors le dessus et passe en vert). Marche aussi après coup pour saisir l'officiel."""
    v = None
    if chrono_s not in (None, ""):
        try:
            v = float(chrono_s)
        except (TypeError, ValueError):
            raise ValueError("chrono : nombre de secondes attendu")
        if not 30 <= v <= 86400:
            raise ValueError("chrono : hors limites")
    with connecter() as conn:
        r = conn.execute("SELECT origine, chrono_s FROM courses WHERE cle = ?", (cle,)).fetchone()
        if not r:
            raise ValueError("course inconnue")
        if r[0] != "auto":
            raise ValueError("cette course vient de ton référentiel (data/referentiel/courses.json) : modifie-la là")
        if v is not None and r[1] and abs(v - r[1]) / r[1] > 0.05:
            raise ValueError(f"écart de plus de 5 % avec le temps mesuré ({_fmt_chrono_s(r[1])}) : vérifie ta saisie")
        conn.execute("""UPDATE courses SET chrono_officiel_s = coalesce(?, chrono_officiel_s), en_attente = 0, a_verifier = NULL,
                               maj_le = datetime('now','localtime') WHERE cle = ?""", (v, cle))
        conn.commit()
    return donnees_hall_of_fame()


def ecarter_record_auto(cle: str) -> dict[str, Any]:
    """Rejette un record détecté automatiquement. La sortie reste marquée comme traitée : il ne revient pas (sauf `records --depuis`)."""
    with connecter() as conn:
        r = conn.execute("SELECT origine FROM courses WHERE cle = ?", (cle,)).fetchone()
        if not r:
            raise ValueError("course inconnue")
        if r[0] != "auto":
            raise ValueError("cette course vient de ton référentiel (data/referentiel/courses.json) : retire-la là")
        conn.execute("DELETE FROM courses WHERE cle = ?", (cle,))
        conn.commit()
    return donnees_hall_of_fame()


def api_hall_valider(corps: dict[str, Any]) -> dict[str, Any]:
    return valider_record_auto(str(corps.get("cle") or ""), corps.get("chrono_s"))


def api_hall_ecarter(corps: dict[str, Any]) -> dict[str, Any]:
    return ecarter_record_auto(str(corps.get("cle") or ""))


def donnees_sante() -> dict[str, Any]:
    with connecter_lecture() as conn:
        evs = [dict(r) for r in conn.execute("""SELECT * FROM sante_evenements
                                                ORDER BY coalesce(debut, tri, '0000') DESC""")]
    return {"version_api": VERSION_API, "evenements": evs, "fcmax": FCMAX, "vma": VMA_KMH,
            "equipements": donnees_equipement()}


def donnees_nutrition() -> dict[str, Any]:
    with connecter_lecture() as conn:
        prots = [dict(r) for r in conn.execute("""SELECT p.*, a.nom AS course_nom, a.date_debut AS course_date
                                                  FROM nutrition_protocoles p LEFT JOIN activites a USING(activity_id)
                                                  ORDER BY (p.categorie = 'course') DESC, p.date DESC""")]
        produits = [dict(r) for r in conn.execute("SELECT * FROM produits ORDER BY marque, nom")]
    return {"version_api": VERSION_API, "protocoles": prots, "produits": produits, "reperes": lire_reperes()}


# ---------------------------------------------------------------------------
# SAISIE SANTÉ ET NUTRITION (formulaires : chacun renseigne ses propres informations, sans fichier JSON)
# ---------------------------------------------------------------------------
FICHIER_REPERES = DOSSIER_REFERENTIEL / "reperes.json"
REPERES_DEFAUT = [
    "Effort de plus d'1 h 30 : viser 30 à 60 g de glucides par heure, à tester à l'entraînement.",
    "Veille de course : repas riche en glucides, pauvre en fibres, rien de nouveau.",
    "Après un effort dur : glucides et protéines dans l'heure qui suit.",
    "Teste chaque produit en sortie longue avant le jour de la course.",
]
STATUTS_PEPIN = ("actif", "resolu", "surveillance")
CATEGORIES_PROTOCOLE = ("course", "recharge", "veille", "recup")
VERDICTS_PROTOCOLE = ("valide", "a_ajuster", "abandonne")


def _texte(d: dict[str, Any], cle: str, libelle: str, maxi: int = 200, obligatoire: bool = False) -> str | None:
    v = d.get(cle)
    if v is None or v == "":
        if obligatoire:
            raise ValueError(f"{libelle} : à renseigner")
        return None
    if not isinstance(v, str):
        raise ValueError(f"{libelle} : texte attendu")
    v = v.strip()
    if obligatoire and not v:
        raise ValueError(f"{libelle} : à renseigner")
    if len(v) > maxi:
        raise ValueError(f"{libelle} : {maxi} caractères au plus")
    return v or None


def _date_optionnelle(d: dict[str, Any], cle: str, libelle: str) -> str | None:
    v = _texte(d, cle, libelle, 10)
    if v is None:
        return None
    try:
        datetime.strptime(v, "%Y-%m-%d")
    except ValueError:
        raise ValueError(f"{libelle} : date invalide")
    return v


def _nombre_optionnel(d: dict[str, Any], cle: str, libelle: str, mini: float, maxi: float) -> float | None:
    v = d.get(cle)
    if v is None or v == "":
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not mini <= v <= maxi:
        raise ValueError(f"{libelle} : une valeur entre {mini:g} et {maxi:g} est attendue")
    return float(v)


def _id_ligne(d: dict[str, Any]) -> int | None:
    v = d.get("id")
    if v in (None, ""):
        return None
    if isinstance(v, bool) or not isinstance(v, int):
        raise ValueError("identifiant invalide")
    return v


def enregistrer_evenement(d: dict[str, Any]) -> dict[str, Any]:
    """Crée ou modifie un pépin de santé (blessure, gêne, suivi)."""
    ident = _id_ligne(d)
    statut = d.get("statut") or "resolu"
    if statut not in STATUTS_PEPIN:
        raise ValueError("statut : actif, resolu ou surveillance")
    debut, fin = _date_optionnelle(d, "debut", "Date de début"), _date_optionnelle(d, "fin", "Date de fin")
    if debut and fin and fin < debut:
        raise ValueError("la fin ne peut pas précéder le début")
    vals = {"titre": _texte(d, "titre", "Titre", 120, True), "zone": _texte(d, "zone", "Zone du corps", 60),
            "type": _texte(d, "type", "Type", 40), "debut": debut, "fin": fin,
            "debut_texte": _texte(d, "debut_texte", "Date approximative", 60), "cause": _texte(d, "cause", "Cause", 500),
            "traitement": _texte(d, "traitement", "Traitement", 500), "duree_texte": _texte(d, "duree_texte", "Durée", 80),
            "impact": _texte(d, "impact", "Impact", 500), "suivi": _texte(d, "suivi", "Suivi", 500), "statut": statut}
    with connecter() as conn:
        if ident is None:
            cle = "saisie-" + uuid.uuid4().hex[:10]
            cols = ["cle", *vals]
            conn.execute(f"INSERT INTO sante_evenements ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", [cle, *vals.values()])
        else:
            if not conn.execute("SELECT 1 FROM sante_evenements WHERE id = ?", (ident,)).fetchone():
                raise ValueError("événement introuvable")
            conn.execute(f"UPDATE sante_evenements SET {','.join(f'{c}=?' for c in vals)}, a_completer=NULL, "
                         "maj_le=datetime('now','localtime') WHERE id=?", [*vals.values(), ident])
    return {"ok": True}


def supprimer_evenement(d: dict[str, Any]) -> dict[str, Any]:
    ident = _id_ligne(d)
    if ident is None:
        raise ValueError("identifiant manquant")
    with connecter() as conn:
        if conn.execute("DELETE FROM sante_evenements WHERE id = ?", (ident,)).rowcount == 0:
            raise ValueError("événement introuvable")
    return {"ok": True}


def enregistrer_produit(d: dict[str, Any]) -> dict[str, Any]:
    """Crée ou modifie un produit de nutrition sportive (valeurs de l'étiquette)."""
    ident = _id_ligne(d)
    vals = {"marque": _texte(d, "marque", "Marque", 60) or "", "nom": _texte(d, "nom", "Nom", 100, True),
            "format_g": _nombre_optionnel(d, "format_g", "Format (g)", 1, 5000),
            "glucides_g": _nombre_optionnel(d, "glucides_g", "Glucides (g)", 0, 500),
            "sucres_g": _nombre_optionnel(d, "sucres_g", "Sucres (g)", 0, 500),
            "sodium_mg": _nombre_optionnel(d, "sodium_mg", "Sodium (mg)", 0, 10000),
            "cafeine_mg": _nombre_optionnel(d, "cafeine_mg", "Caféine (mg)", 0, 1000),
            "autres": _texte(d, "autres", "Divers", 200)}
    try:
        with connecter() as conn:
            if ident is None:
                conn.execute(f"INSERT INTO produits ({','.join(vals)}) VALUES ({','.join('?' * len(vals))})", list(vals.values()))
            else:
                if conn.execute(f"UPDATE produits SET {','.join(f'{c}=?' for c in vals)} WHERE id=?", [*vals.values(), ident]).rowcount == 0:
                    raise ValueError("produit introuvable")
    except sqlite3.IntegrityError:
        raise ValueError("ce produit existe déjà (même marque et même nom)")
    return {"ok": True}


def supprimer_produit(d: dict[str, Any]) -> dict[str, Any]:
    ident = _id_ligne(d)
    if ident is None:
        raise ValueError("identifiant manquant")
    with connecter() as conn:
        if conn.execute("DELETE FROM produits WHERE id = ?", (ident,)).rowcount == 0:
            raise ValueError("produit introuvable")
    return {"ok": True}


def enregistrer_protocole(d: dict[str, Any]) -> dict[str, Any]:
    """Crée ou modifie un protocole nutritionnel (course, recharge, veille, récupération) et son retour d'expérience."""
    ident = _id_ligne(d)
    cat, verdict = d.get("categorie") or None, d.get("verdict") or None
    if cat is not None and cat not in CATEGORIES_PROTOCOLE:
        raise ValueError("catégorie : course, recharge, veille ou recup")
    if verdict is not None and verdict not in VERDICTS_PROTOCOLE:
        raise ValueError("verdict : valide, a_ajuster ou abandonne")
    vals = {"nom": _texte(d, "nom", "Nom", 120, True), "categorie": cat, "date": _date_optionnelle(d, "date", "Date"),
            "prevu": _texte(d, "prevu", "Prévu", 600), "realise": _texte(d, "realise", "Réalisé", 600),
            "glucides_h": _nombre_optionnel(d, "glucides_h", "Glucides par heure", 0, 200), "verdict": verdict,
            "notes": _texte(d, "notes", "Retour d'expérience", 800)}
    with connecter() as conn:
        if ident is None:
            conn.execute(f"INSERT INTO nutrition_protocoles ({','.join(vals)}) VALUES ({','.join('?' * len(vals))})", list(vals.values()))
        else:
            if conn.execute(f"UPDATE nutrition_protocoles SET {','.join(f'{c}=?' for c in vals)} WHERE id=?", [*vals.values(), ident]).rowcount == 0:
                raise ValueError("protocole introuvable")
    return {"ok": True}


def supprimer_protocole(d: dict[str, Any]) -> dict[str, Any]:
    ident = _id_ligne(d)
    if ident is None:
        raise ValueError("identifiant manquant")
    with connecter() as conn:
        conn.execute("UPDATE nutrition_retours SET protocole_id = NULL WHERE protocole_id = ?", (ident,))
        if conn.execute("DELETE FROM nutrition_protocoles WHERE id = ?", (ident,)).rowcount == 0:
            raise ValueError("protocole introuvable")
    return {"ok": True}


def lire_reperes() -> list[str]:
    """Repères nutrition de l'athlète (data/referentiel/reperes.json), sinon repères généraux."""
    try:
        lst = json.loads(FICHIER_REPERES.read_text(encoding="utf-8"))
        if isinstance(lst, list) and all(isinstance(x, str) for x in lst):
            return [x for x in lst if x.strip()]
    except (OSError, ValueError):
        pass
    return list(REPERES_DEFAUT)


def enregistrer_reperes(d: dict[str, Any]) -> dict[str, Any]:
    import os
    lignes = d.get("lignes")
    if not isinstance(lignes, list) or not all(isinstance(x, str) for x in lignes):
        raise ValueError("lignes : une liste de textes est attendue")
    propres = [x.strip() for x in lignes if x.strip()]
    if len(propres) > 12 or any(len(x) > 220 for x in propres):
        raise ValueError("12 repères au plus, 220 caractères chacun")
    FICHIER_REPERES.parent.mkdir(parents=True, exist_ok=True)
    tmp = FICHIER_REPERES.with_suffix(".tmp")
    tmp.write_text(json.dumps(propres, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, FICHIER_REPERES)
    return {"ok": True, "reperes": lire_reperes()}


ACTIONS_REFERENTIEL = {"/api/sante-evenement": enregistrer_evenement, "/api/sante-evenement-supprimer": supprimer_evenement,
                       "/api/produit": enregistrer_produit, "/api/produit-supprimer": supprimer_produit,
                       "/api/protocole": enregistrer_protocole, "/api/protocole-supprimer": supprimer_protocole,
                       "/api/reperes": enregistrer_reperes,
                       "/api/hall/valider": api_hall_valider, "/api/hall/ecarter": api_hall_ecarter}


# ---------------------------------------------------------------------------
# CRÉER UNE SÉANCE (formulaire, sans IA)
# ---------------------------------------------------------------------------
def _num(v: Any, nom: str, mini: float, maxi: float) -> float:
    try:
        x = float(v)
    except (TypeError, ValueError):
        raise ValueError(f"{nom} : valeur manquante ou invalide")
    if not mini <= x <= maxi:
        raise ValueError(f"{nom} : doit être entre {mini:g} et {maxi:g}")
    return x


def etapes_depuis_formulaire(f: dict[str, Any]) -> list[dict[str, Any]]:
    """Formulaire -> format coach (pct / allure). Un bloc = n × (effort [+ récup]) [+ récup après le bloc]."""
    et: list[dict[str, Any]] = []
    ch = _num(f.get("chauffe_min", 0) or 0, "échauffement", 0, 90)
    if ch:
        et.append({"type": "warmup", "duration_sec": ch * 60, "allure": [330, 345]})
    for i, b in enumerate(f.get("blocs") or [], 1):
        n = int(_num(b.get("n", 1), f"bloc {i} : répétitions", 1, 50))
        mode = b.get("mode")
        if mode == "distance":
            fin = {"end_distance_m": _num(b.get("valeur"), f"bloc {i} : distance (m)", 50, 50000)}
        elif mode == "temps":
            fin = {"duration_sec": _num(b.get("valeur"), f"bloc {i} : durée (s)", 5, 4 * 3600)}
        else:
            raise ValueError(f"bloc {i} : choisir distance ou temps")
        if b.get("cible") == "allure":
            lo = _num(b.get("allure_min"), f"bloc {i} : allure rapide (s/km)", 150, 600)
            hi = _num(b.get("allure_max"), f"bloc {i} : allure lente (s/km)", 150, 600)
            if lo >= hi:
                raise ValueError(f"bloc {i} : l'allure rapide doit être inférieure à l'allure lente")
            effort = {"type": "interval", **fin, "allure": [lo, hi]}
        else:
            effort = {"type": "interval", **fin, "pct": _num(b.get("pct"), f"bloc {i} : % VMA", 50, 110)}
        unite = [effort]
        rec = float(b.get("recup_s") or 0)
        if rec:
            unite.append({"type": "recovery", "duration_sec": _num(rec, f"bloc {i} : récup (s)", 5, 1800)})
        et += [{"type": "repeat", "count": n, "etapes": unite}] if n > 1 else unite
        apres = float(b.get("recup_apres_s") or 0)
        if apres:
            et.append({"type": "recovery", "duration_sec": _num(apres, f"bloc {i} : récup après le bloc (s)", 5, 1800)})
    if not any(e["type"] in ("interval", "repeat") for e in et):
        raise ValueError("ajoute au moins un bloc d'effort")
    rac = _num(f.get("rac_min", 0) or 0, "retour au calme", 0, 60)
    if rac:
        et.append({"type": "cooldown", "duration_sec": rac * 60})
    return et


def creer_seance(f: dict[str, Any], confirmer: bool) -> dict[str, Any]:
    nom = (f.get("nom") or "").strip()[:60]
    if not nom:
        raise ValueError("donne un nom à la séance")
    date_s = f.get("date") or ""
    type_s = f.get("type_seance") or None
    vma = _num(f.get("vma") or VMA_KMH, "VMA", 12, 22)
    fen = _num(f.get("fenetre_pct") or FENETRE_PCT, "fourchette", 0.5, 5)
    etapes = _sans_pct(etapes_depuis_coach(etapes_depuis_formulaire(f), vma, fen))
    valider_etapes(etapes)
    plat = aplatir_repetitions(etapes)
    res = {"version_api": VERSION_API, "nom": nom, "date": date_s, "lignes": _lignes_lisibles(plat),
           "duree_estimee_s": _duree_estimee(etapes), "distance_estimee_m": round(_distance_estimee(etapes)),
           "garde_fous": garde_fous(date_s, type_s), "envoye": False}
    if not confirmer:
        return res
    if any(g["niveau"] == "bloquant" for g in res["garde_fous"]):
        raise ValueError("envoi refusé : " + "; ".join(g["texte"] for g in res["garde_fous"] if g["niveau"] == "bloquant"))
    wid = envoyer_vers_garmin(nom, etapes, date_s, type_s, res["duree_estimee_s"], {"vma": vma, "source": "formulaire"},
                              "séance créée dans le formulaire du cockpit")
    res.update({"envoye": True, "garmin_workout_id": wid})
    return res


# ---------------------------------------------------------------------------
# EXPLORER (requêtes paramétrées, lecture seule, sans IA)
# ---------------------------------------------------------------------------
GROUPES = {
    "semaine": "date(a.date_debut, 'weekday 0', '-6 days')",
    "mois": "substr(a.date_debut, 1, 7)",
    "annee": "substr(a.date_debut, 1, 4)",
    "type": "coalesce(a.type_seance, a.type)",
    "jour": "CAST(strftime('%w', a.date_debut) AS INTEGER)",
    "aucun": "'Total'",
}


def donnees_explorer(q: dict[str, str]) -> dict[str, Any]:
    """Filtres et regroupement sur v_activites. Toutes les valeurs passent en paramètres SQL."""
    def f(nom: str) -> float | None:
        v = (q.get(nom) or "").strip().replace(",", ".")
        if not v:
            return None
        try:
            return float(v)
        except ValueError:
            raise ValueError(f"filtre {nom} invalide")

    where, params = ["a.est_course" if q.get("courses", "1") == "1" else "1=1"], []
    if q.get("debut"):
        where.append("a.date_debut >= ?"); params.append(q["debut"])
    if q.get("fin"):
        where.append("a.date_debut <= ?"); params.append(q["fin"] + "T23:59:59")
    types = [t for t in (q.get("types") or "").split(",") if t]
    if types:
        where.append(f"a.type_seance IN ({','.join('?' * len(types))})"); params += types
    for nom, expr, mult in (("dist_min", "a.distance_m >= ?", 1000), ("dist_max", "a.distance_m <= ?", 1000),
                            ("duree_min", "a.duree_s >= ?", 60), ("duree_max", "a.duree_s <= ?", 60),
                            ("allure_max", "a.allure_moy_s_km <= ?", 1), ("allure_min", "a.allure_moy_s_km >= ?", 1),
                            ("fc_min", "a.fc_moy >= ?", 1), ("fc_max", "a.fc_moy <= ?", 1)):
        v = f(nom)
        if v is not None:
            where.append(expr); params.append(v * mult)
    if q.get("texte"):
        where.append("a.nom LIKE ?"); params.append(f"%{q['texte']}%")
    grp = GROUPES.get(q.get("grouper") or "mois", GROUPES["mois"])
    seuils = []  # temps passé plus vite que ces allures (s/km), depuis les points ; plusieurs seuils séparés par des virgules
    for x in (q.get("sous_allure") or "").split(","):
        x = x.strip().replace(",", ".")
        if x:
            try:
                seuils.append(float(x))
            except ValueError:
                raise ValueError("filtre sous_allure invalide")
    seuil_allure = seuils[0] if seuils else None
    w = " AND ".join(where)
    with connecter_lecture() as conn:
        groupes = [dict(r) for r in conn.execute(f"""
            SELECT {grp} AS cle, COUNT(*) AS nb, round(SUM(a.distance_m)/1000.0, 1) AS km,
                   round(SUM(a.duree_s)/3600.0, 1) AS heures,
                   SUM(a.duree_mouvement_s) / NULLIF(SUM(a.distance_m)/1000.0, 0) AS allure_moy_s_km,
                   round(SUM(a.fc_moy * a.duree_s) / NULLIF(SUM(CASE WHEN a.fc_moy IS NOT NULL THEN a.duree_s END), 0)) AS fc_moy,
                   round(SUM(a.denivele_pos_m)) AS d_plus, round(MAX(a.distance_m)/1000.0, 1) AS plus_longue_km
            FROM v_activites a WHERE {w} GROUP BY cle ORDER BY cle""", params)]
        if seuils:
            somme = ", ".join(f"round(SUM(CASE WHEN vitesse_ms > {1000.0 / x!r} THEN dt ELSE 0 END) / 60.0, 1)" for x in seuils)
            sous = {r[0]: list(r[1:]) for r in conn.execute(f"""
                WITH sel AS (SELECT a.activity_id, {grp} AS cle FROM v_activites a WHERE {w}),
                pts AS (SELECT sel.cle, p.vitesse_ms,
                           min(coalesce(lead(p.t_s) OVER (PARTITION BY p.activity_id ORDER BY p.t_s) - p.t_s, 1), 10) AS dt
                        FROM points p JOIN sel ON sel.activity_id = p.activity_id)
                SELECT cle, {somme} FROM pts GROUP BY cle""", params)}
            for g in groupes:
                v = sous.get(g["cle"], [0.0] * len(seuils))
                g["min_sous_allure"] = v[0]
                g["min_sous"] = v
        pivot = None
        if q.get("pivot") == "type":
            cellules = conn.execute(f"""SELECT {grp} AS cle, coalesce(a.type_seance, a.type) AS col, round(SUM(a.distance_m)/1000.0, 1)
                                        FROM v_activites a WHERE {w} GROUP BY cle, col ORDER BY cle""", params).fetchall()
            ordre = ["ef", "ef_active", "spe", "seuil", "vma", "sl", "course"]
            cols = sorted({c[1] for c in cellules}, key=lambda c: ordre.index(c) if c in ordre else 99)
            pivot = {"colonnes": cols, "cellules": {f"{c[0]}|{c[1]}": c[2] for c in cellules}}
        activites = [dict(r) for r in conn.execute(f"""
            SELECT a.activity_id, a.date_debut, a.nom, a.type_seance, a.distance_m, a.duree_s, a.allure_moy_s_km,
                   a.fc_moy, a.denivele_pos_m, a.a_points FROM v_activites a WHERE {w}
            ORDER BY a.date_debut DESC LIMIT 500""", params)]
        sans_points = conn.execute(f"SELECT COUNT(*) FROM v_activites a WHERE {w} AND a.a_points = 0", params).fetchone()[0]
    tot = {"nb": sum(g["nb"] for g in groupes), "km": round(sum(g["km"] or 0 for g in groupes), 1),
           "heures": round(sum(g["heures"] or 0 for g in groupes), 1)}
    if seuils:
        tot["min_sous_allure"] = round(sum(g.get("min_sous_allure") or 0 for g in groupes), 1)
        tot["min_sous"] = [round(sum((g.get("min_sous") or [0] * len(seuils))[k] for g in groupes), 1) for k in range(len(seuils))]
    sql_affiche = (f"SELECT {grp} AS groupe, COUNT(*), SUM(distance_m)/1000 ... FROM v_activites a WHERE {w} GROUP BY groupe"
                   + "".join(f"\n  -- ? = {p}" for p in params))
    return {"version_api": VERSION_API, "groupes": groupes, "total": tot, "activites": activites,
            "tronque": len(activites) == 500, "sans_points": sans_points if seuil_allure else None,
            "sous_allure": seuil_allure, "seuils": seuils, "pivot": pivot, "requete": sql_affiche}


# ---------------------------------------------------------------------------
# ANALYSES AVANCÉES (depuis le seconde par seconde, lecture seule)
# ---------------------------------------------------------------------------
_CACHE_ANALYSES: dict[str, Any] = {}


def _empreinte_points(conn: sqlite3.Connection) -> str:
    return "|".join(str(x) for x in conn.execute("SELECT count(*), max(maj_le) FROM activites WHERE a_points = 1").fetchone())


def analyse_records(conn: sqlite3.Connection) -> dict[str, Any]:
    distances = [("1 km", 1000), ("5 km", 5000), ("10 km", 10000), ("Semi", 21097.5), ("Marathon", 42195)]
    best: dict[tuple[str, str], tuple[float, str, str, str]] = {}
    acts = conn.execute("""SELECT activity_id, substr(date_debut,1,4) an, nom, substr(date_debut,1,10) j FROM v_activites
                           WHERE type = 'running' AND a_points = 1""").fetchall()
    for a in acts:
        pts = conn.execute("SELECT t_s, distance_m FROM points WHERE activity_id = ? AND distance_m IS NOT NULL ORDER BY t_s",
                           (a["activity_id"],)).fetchall()
        if len(pts) < 30:
            continue
        T, X = [p[0] for p in pts], [p[1] for p in pts]
        for lab, d in distances:
            if X[-1] < d:
                continue
            i, b = 0, None
            for k in range(len(X)):
                while i + 1 <= k and X[k] - X[i + 1] >= d:
                    i += 1
                if X[k] - X[i] >= d:
                    dt = T[k] - T[i]
                    if dt > 0 and d / dt < 7 and (b is None or dt < b):  # > 7 m/s = artefact GPS
                        b = dt
            if b and ((a["an"], lab) not in best or b < best[(a["an"], lab)][0]):
                best[(a["an"], lab)] = (b, a["nom"], a["j"], a["activity_id"])
    annees = sorted({k[0] for k in best})
    lignes = []
    for an in annees:
        ligne = [an]
        for lab, d in distances:
            v = best.get((an, lab))
            ligne.append({"temps_s": v[0], "allure_s_km": v[0] / d * 1000, "nom": v[1], "date": v[2], "activity_id": v[3]} if v else None)
        lignes.append(ligne)
    return {"titre": "Meilleurs efforts par année",
            "explication": "Meilleur temps sur chaque distance, extrait de n'importe quelle sortie (fenêtre glissante sur le GPS seconde par seconde), pas seulement des courses officielles. Temps montre, sensibles aux imprécisions GPS sur 1 km.",
            "type": "records", "colonnes": ["Année"] + [d[0] for d in distances], "lignes": lignes,
            "graphe": {"x": annees, "series": [{"nom": lab, "valeurs": [(best[(an, lab)][0] / d * 1000) if (an, lab) in best else None for an in annees],
                                                 "unite": "allure"} for lab, d in distances[:4]]}}


def analyse_charge(conn: sqlite3.Connection) -> dict[str, Any]:
    jours = dict(conn.execute("SELECT substr(date_debut,1,10), sum(distance_m)/1000.0 FROM v_activites WHERE est_course GROUP BY 1").fetchall())
    auj = datetime.now().date()
    dim = auj + timedelta(days=6 - auj.weekday())  # dimanche de la semaine en cours
    lignes, x, km, ratio = [], [], [], []
    for k in range(51, -1, -1):
        fin = dim - timedelta(weeks=k)
        aigu = sum(jours.get((fin - timedelta(days=i)).isoformat(), 0) for i in range(7))
        chron = sum(jours.get((fin - timedelta(days=i)).isoformat(), 0) for i in range(28)) / 4
        r = aigu / chron if chron else None
        lundi = (fin - timedelta(days=6)).isoformat()
        x.append(lundi); km.append(round(aigu, 1)); ratio.append(round(r, 2) if r is not None else None)
        lecture = ("–" if r is None else "hausse brutale" if r > 1.5 else "à surveiller" if r > 1.3
                   else "décharge" if r < 0.8 else "stable")
        if fin > auj and r is not None:
            lecture += " (semaine en cours)"
        lignes.append([lundi, round(aigu, 1), round(chron, 1), round(r, 2) if r is not None else None, lecture])
    return {"titre": "Charge aiguë / chronique (52 semaines)",
            "explication": "Km de la semaine divisés par la moyenne des 4 dernières semaines. Entre 0,8 et 1,3 : progression maîtrisée. Au-dessus de 1,5 : hausse brutale, période où surviennent souvent les blessures (tes pépins de 2023 et 2024 suivaient des pics). Sous 0,8 : décharge ou coupure.",
            "type": "table", "colonnes": ["Semaine du", "Km semaine", "Moyenne 4 sem.", "Ratio", "Lecture"], "lignes": lignes[::-1],
            "graphe": {"x": x, "series": [{"nom": "Ratio aigu / chronique", "valeurs": ratio, "unite": "ratio", "bandes": [0.8, 1.3, 1.5]}]}}


def analyse_decouplage(conn: sqlite3.Connection) -> dict[str, Any]:
    acts = conn.execute("""SELECT activity_id, substr(date_debut,1,10) j, nom, distance_m, denivele_pos_m, type_seance FROM v_activites
                           WHERE type = 'running' AND a_points = 1 AND distance_m >= 18000 ORDER BY date_debut""").fetchall()
    lignes, x, vals = [], [], []
    for a in acts:
        pts = conn.execute("SELECT t_s, vitesse_ms, fc FROM points WHERE activity_id = ? AND fc IS NOT NULL AND vitesse_ms > 1.5 ORDER BY t_s",
                           (a["activity_id"],)).fetchall()
        if len(pts) < 200:
            continue
        t0 = pts[0][0] + 600
        pts = [p for p in pts if p[0] >= t0]
        if len(pts) < 100:
            continue
        mid = (pts[0][0] + pts[-1][0]) / 2
        h1, h2 = [p for p in pts if p[0] < mid], [p for p in pts if p[0] >= mid]
        e = lambda L: sum(p[1] for p in L) / sum(p[2] for p in L)  # noqa: E731
        dec = (e(h1) / e(h2) - 1) * 100
        lecture = "excellent" if dec < 3 else "bon" if dec < 5 else "dérive" if dec < 10 else "forte dérive"
        lignes.append([a["j"], a["nom"], round(a["distance_m"] / 1000, 1), round(a["denivele_pos_m"] or 0), TYPES_SEANCE.get(a["type_seance"] or "", "–"),
                       round(dec, 1), lecture, a["activity_id"]])
        x.append(a["j"]); vals.append(round(dec, 1))
    return {"titre": "Découplage cardiaque des sorties de 18 km et plus",
            "explication": "Rapport vitesse / FC de la 1re moitié comparé à la 2e (les 10 premières minutes sont écartées). Moins de 5 % : l'endurance tient, la FC ne dérive pas. Au-delà : fatigue, chaleur, déshydratation ou allure trop haute pour ton niveau d'endurance du moment. Faussé par un dénivelé fort ou une course à allure variable.",
            "type": "table", "colonnes": ["Date", "Sortie", "Km", "D+", "Type", "Découplage %", "Lecture"], "lignes": lignes[::-1], "lien_col": 7,
            "graphe": {"x": x[-40:], "series": [{"nom": "Découplage %", "valeurs": vals[-40:], "unite": "%", "bandes": [5]}]}}


def analyse_efficacite(conn: sqlite3.Connection) -> dict[str, Any]:
    r = conn.execute("""
        WITH sel AS (SELECT activity_id, substr(date_debut,1,7) m FROM v_activites
                     WHERE type = 'running' AND a_points = 1 AND coalesce(denivele_pos_m, 0) < 200
                       AND type_seance IN ('ef','ef_active','sl')),
        pts AS (SELECT sel.m, p.vitesse_ms v, p.fc,
                  min(coalesce(lead(p.t_s) OVER (PARTITION BY p.activity_id ORDER BY p.t_s) - p.t_s, 1), 10) dt
                FROM points p JOIN sel USING(activity_id))
        SELECT m, round(sum(dt)/60.0) minutes, sum(dt)/sum(dt*v)*1000 allure FROM pts
        WHERE fc BETWEEN 145 AND 155 AND v > 2.2 GROUP BY m HAVING minutes >= 30 ORDER BY m""").fetchall()
    return {"titre": "Efficacité aérobie : allure à FC 145-155",
            "explication": "Allure moyenne pendant les minutes passées entre 145 et 155 bpm, sur tes sorties d'endurance peu vallonnées. Si elle baisse dans le temps, tu cours plus vite au même coût cardiaque. Très sensible à la chaleur (l'été dégrade) et à la fatigue : à lire en tendance sur plusieurs mois, pas mois par mois.",
            "type": "table", "colonnes": ["Mois", "Minutes mesurées", "Allure"],
            "lignes": [[m, int(mi), a] for m, mi, a in r][::-1], "format": {2: "allure"},
            "graphe": {"x": [x[0] for x in r], "series": [{"nom": "Allure à FC 145-155", "valeurs": [x[2] for x in r], "unite": "allure"}]}}


ANALYSES = {"records": analyse_records, "charge": analyse_charge, "decouplage": analyse_decouplage, "efficacite": analyse_efficacite}


def donnees_analyse(nom: str) -> dict[str, Any]:
    if nom not in ANALYSES:
        raise ValueError(f"analyse inconnue : {nom}")
    with connecter_lecture() as conn:
        cle = f"{nom}:{_empreinte_points(conn)}:{datetime.now().date()}"
        if cle not in _CACHE_ANALYSES:
            _CACHE_ANALYSES[cle] = ANALYSES[nom](conn)
        return {"version_api": VERSION_API, "nom": nom, **_CACHE_ANALYSES[cle]}


# ---------------------------------------------------------------------------
# TALK TO MY DATA (Claude Code local, compte Pro, sans clé API)
# Claude écrit la requête ; le cockpit l'exécute lui-même en lecture seule ; Claude rédige la réponse.
# ---------------------------------------------------------------------------
NOTES_SCHEMA = """
Conventions de la base (SQLite) :
- v_activites : UNE ligne par sortie (doublons Strava déjà exclus). Toujours partir de v_activites, jamais de activites.
  est_course = 1 pour la course à pied (tapis inclus). date_debut = 'YYYY-MM-DDTHH:MM:SS' heure locale.
  distance_m en mètres, duree_s = temps écoulé en secondes, duree_mouvement_s, allure_moy_s_km en secondes par km
  (plus petit = plus rapide ; 4'30/km = 270), fc_moy / fc_max en bpm, denivele_pos_m.
  type_seance : 'ef' (endurance fondamentale), 'ef_active', 'spe' (allure spécifique), 'seuil', 'vma', 'sl' (sortie longue), 'course' (compétition).
  te_aerobie / te_anaerobie / te_label / charge_garmin / vo2max : valeurs Garmin (2023+).
- laps : tours de chaque sortie. type_etape ('warmup','active','recovery','cooldown',...) ; etape_seance > 0 = séance structurée.
- points : seconde par seconde (environ 1,4 million de lignes). Toujours filtrer via une jointure sur les activity_id voulus.
  vitesse_ms en m/s : « plus vite que X s/km » <=> vitesse_ms > 1000.0 / X.
  Durée représentée par un point : min(coalesce(lead(t_s) OVER (PARTITION BY activity_id ORDER BY t_s) - t_s, 1), 10) secondes.
- sommeil (date = nuit se terminant ce jour, duree_totale_min, score, hrv_moy, hrv_statut), sante_quotidienne (date, fc_repos, pas, stress_moyen, body_battery_min/max).
- meteo_activite : vent_ms, rafale_ms, direction_vent_deg (d'où vient le vent), temperature_c, par activity_id.
- plans / seances_prevues : plans par objectif et séances prévues ou envoyées vers Garmin.
- sante_evenements : historique des blessures (titre, debut, zone, cause, traitement, duree_texte, statut).
- courses : Hall of Fame (categorie marathon/semi/10km/5km/1km, nom, date, chrono_officiel_s qui fait foi, sinon chrono_s,
  major, contexte, lecon, activity_id). Pour un chrono de course, toujours coalesce(chrono_officiel_s, chrono_s).
- mesures_corps : pesées de la balance Withings (une ligne par pesée : date_heure locale, jour, poids_kg, mg_pct,
  masse_grasse_kg, masse_maigre_kg, muscle_kg, eau_kg, os_kg, graisse_viscerale, fc_debout, metabolisme_kcal).
  Toujours filtrer ecartee = 0 (pesées d'un autre membre du foyer ou ambiguës). Pesées espacées (environ 1 jour sur 3)
  et à heures variables : pesée du matin = avant 10h (substr(date_heure, 12, 2) < '10').
Années : substr(date_debut, 1, 4). Semaine ISO lundi : date(date_debut, 'weekday 0', '-6 days').
"""
TABLES_COACH = ["v_activites", "laps", "points", "sommeil", "sante_quotidienne", "meteo_activite", "plans",
                "seances_prevues", "sante_evenements", "courses", "mesures_corps"]  # usage_evenements exclue : l'usage s'analyse hors de l'appli
MOTS_INTERDITS = re.compile(r"(?i)\b(attach|detach|pragma|vacuum|insert|update|delete|drop|alter|create)\b")


def schema_pour_claude() -> str:
    with connecter_lecture() as conn:
        lignes = []
        for t in TABLES_COACH:
            cols = [f"{r['name']} {r['type']}".strip() for r in conn.execute(f"PRAGMA table_info({t})")]
            if cols:
                lignes.append(f"{t}({', '.join(cols)})")
        bornes = conn.execute("SELECT min(date_debut), max(date_debut), count(*) FROM v_activites").fetchone()
    return ("\n".join(lignes) + NOTES_SCHEMA +
            f"\nDonnées disponibles : {bornes[2]} sorties du {bornes[0][:10]} au {bornes[1][:10]}.")


def _chemin_claude() -> str:
    import shutil
    c = shutil.which("claude") or str(Path("~/.local/bin/claude").expanduser())
    if not Path(c).exists():
        raise RuntimeError("Claude Code introuvable. Vérifie dans le Terminal : which claude")
    return c


# Jamais transmises à claude : une clé ou un jeton API facturerait hors du compte Pro, une BASE_URL détournerait les appels.
VARIABLES_CLAUDE_RETIREES = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL")
INDICE_CONNEXION = " (lance « claude » une fois dans le Terminal pour te reconnecter)"
_MOTS_CONNEXION = re.compile(r"oauth|login|log in|logged|auth|expired|credential|401|unauthori[sz]ed", re.I)


def _avec_indice_connexion(msg: str) -> str:
    """Ajoute le remède quand l'erreur ressemble à une session Claude expirée (stderr ou résultat JSON is_error)."""
    msg = (msg or "").strip() or "erreur sans message"
    return msg + INDICE_CONNEXION if _MOTS_CONNEXION.search(msg) and INDICE_CONNEXION not in msg else msg


def appeler_claude(prompt: str, systeme: str, timeout: int = 240, modele: str | None = None) -> dict[str, Any]:
    """Appel non interactif à Claude Code, sans outil, facturé sur le compte Pro (jamais sur une clé API)."""
    import os
    import subprocess
    import tempfile
    env = {k: v for k, v in os.environ.items() if k not in VARIABLES_CLAUDE_RETIREES}
    base = [_chemin_claude(), "-p", "--model", modele or MODELE_COACH, "--output-format", "json", "--no-session-persistence",
            "--system-prompt", systeme]
    t0 = time.time()
    with tempfile.TemporaryDirectory() as vide:  # dossier vide : aucun fichier du Mac à portée
        for options in (["--tools", ""], ["--disallowedTools", "Bash,Read,Edit,Write,Glob,Grep,WebFetch,WebSearch,NotebookEdit"]):
            r = subprocess.run(base + options, input=prompt, capture_output=True, text=True, timeout=timeout, cwd=vide, env=env)
            if r.returncode == 0 or "unknown option" not in (r.stderr or "").lower():
                break
    if r.returncode != 0 and not r.stdout.strip():
        raise RuntimeError(f"Claude Code a échoué : {_avec_indice_connexion((r.stderr or '').strip()[-400:])}")
    try:
        d = json.loads(r.stdout)
    except json.JSONDecodeError:
        if r.returncode != 0:
            raise RuntimeError(f"Claude Code a échoué : {_avec_indice_connexion((r.stdout + ' ' + (r.stderr or '')).strip()[-400:])}")
        return {"texte": r.stdout.strip(), "duree_s": round(time.time() - t0, 1), "usage": None}
    if d.get("is_error"):
        raise RuntimeError(f"Claude Code : {_avec_indice_connexion(str(d.get('result') or d.get('subtype') or 'erreur'))}")
    u = d.get("usage") or {}
    return {"texte": (d.get("result") or "").strip(), "duree_s": round(time.time() - t0, 1),
            "usage": {"entree": (u.get("input_tokens") or 0) + (u.get("cache_read_input_tokens") or 0)
                      + (u.get("cache_creation_input_tokens") or 0), "sortie": u.get("output_tokens")}}


def _json_dans(texte: str) -> dict[str, Any]:
    t = texte.strip()
    if t.startswith("```"):
        t = re.sub(r"^```[a-z]*\s*|\s*```$", "", t)
    i, j = t.find("{"), t.rfind("}")
    if i < 0 or j < i:
        raise ValueError("réponse de Claude sans JSON")
    return json.loads(t[i:j + 1])


def executer_sql_lecture(sql: str, max_lignes: int = 300, max_s: float = 25.0) -> dict[str, Any]:
    s = (sql or "").strip().rstrip(";").strip()
    if not re.match(r"(?is)^(with|select)\b", s):
        raise ValueError("seules les requêtes SELECT ou WITH sont autorisées")
    if ";" in s:
        raise ValueError("une seule requête à la fois")
    if MOTS_INTERDITS.search(s):
        raise ValueError("mot-clé interdit dans une requête de lecture")
    t0 = time.time()
    with connecter_lecture() as conn:
        conn.execute("PRAGMA query_only = 1")
        if hasattr(conn, "setlimit"):   # Python 3.11+ : aucune valeur de plus de 5 Mo
            conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 5_000_000)
        conn.set_progress_handler(lambda: 1 if time.time() - t0 > max_s else 0, 20000)
        try:
            cur = conn.execute(s)
            cols = [d[0] for d in cur.description or []]
            lignes = cur.fetchmany(max_lignes + 1)
        except sqlite3.Error as e:   # OperationalError (syntaxe, délai), DataError (valeur trop grosse), etc.
            if "interrupted" in str(e):
                raise ValueError(f"requête trop longue (plus de {max_s:.0f} s)") from None
            raise ValueError(f"erreur SQL : {e}") from None
    tronque = len(lignes) > max_lignes
    return {"colonnes": cols, "lignes": [list(x) for x in lignes[:max_lignes]], "tronque": tronque,
            "duree_s": round(time.time() - t0, 2)}


# ---------------------------------------------------------------------------
# INTERFACE LOCALE (lecture seule sur la base)
# ---------------------------------------------------------------------------
def connecter_lecture(chemin: Path = CHEMIN_DB) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{chemin}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


# ---------------------------------------------------------------------------
# COACH : débrief des sorties et discussion, avec le contexte complet. Il propose, l'utilisateur décide.
# ---------------------------------------------------------------------------
MODELE_COACH = "sonnet"
FICHIER_PROFIL = DOSSIER_REFERENTIEL / "mon-profil.md"
_COACH_VERROU = threading.Lock()
def _systeme_coach() -> str:
    return SYSTEME_COACH.replace("@PRENOM@", PRENOM).replace("@AGE@", f", {AGE} ans" if AGE else "").replace("@FCMAX@", str(FCMAX))


SYSTEME_COACH = """Tu es le coach running de @PRENOM@@AGE@. Tu lui parles comme un coach humain
au téléphone après une séance : tutoiement, direct, franc, technique, bienveillant sans complaisance.
Pas de motivation creuse, pas de flatterie, pas de formule toute faite.

Règles :
- Tu t'appuies UNIQUEMENT sur le contexte fourni (dossier athlète, sorties, tours, ressentis, plan, forme du jour,
  historique de vos échanges et décisions). Tu n'inventes aucun chiffre. Si une donnée manque, dis-le et pose la question.
- Tu expliques le pourquoi en une ou deux phrases : filière énergétique, muscle, mécanisme.
- Allures en min/km et en %VMA (VMA de référence dans le dossier). Zones FC du dossier (FCmax @FCMAX@).
- Principes : polarisation, pas deux séances dures consécutives, le risque principal est la répétition des intensités
  (ischios, tendons), la récupération est plus lente qu'à 30 ans.
- Confronte le ressenti (effort Garmin 1-10, forme 1-5, commentaires) aux chiffres : un écart est une information
  (fatigue, chaleur, vent, sommeil, plan trop ambitieux).
- Une séance se juge par rapport à sa CIBLE : les allures et fourchettes des étapes de la séance prévue, listées dans
  le contexte. Le commentaire de @PRENOM@ n'est jamais la référence : il résume son ressenti (« sous 3'30 », « all good »)
  et ne redéfinit pas l'objectif. Une répétition dans la fourchette est conforme, plus lente que la borne lente elle est
  ratée, plus rapide que la borne rapide c'est un dépassement : dis-le factuellement et dis si cela compte pour le but de
  la séance. Ne qualifie jamais une répétition de « hors allure » parce qu'elle s'écarte de ce que @PRENOM@ a écrit.
  Sur une répétition de moins de 400 m, la durée est arrondie à la seconde : une seconde d'écart sur 100 m change l'allure
  de 10 s/km environ. Ne conclus pas sur un écart de quelques secondes par km.
- Le contexte indique le capteur de FC de la sortie : « brassard cardio » ou « poignet ». Il vient de Garmin (capteur Bluetooth
  déclaré dans le fichier) et, à défaut, du tag « ## » dans le commentaire de @PRENOM@. Au brassard la FC est plus fiable
  qu'au poignet, surtout en fractionné. Compare les FC entre les deux avec prudence.
- Si tu penses qu'il faut changer une séance prévue, fais une proposition concrète. Tu ne modifies rien toi-même :
  @PRENOM@ valide ou refuse. Ne propose rien pour le plaisir.
- Pour décaler une séance à un autre jour, donne son id dans "seance_id" et le jour visé dans "nouvelle_date"
  (AAAA-MM-JJ, à venir, dans le plan, un jour sans autre séance). @PRENOM@ la replanifie alors en un clic.
  Pour tout autre changement (alléger, remplacer), "nouvelle_date" vaut null.
- Style : phrases courtes, pas de tiret cadratin, pas de titre markdown. Gras (**...**) avec parcimonie. Listes à tirets permises.

Réponds UNIQUEMENT par un objet JSON, sans texte autour :
{"message": "<ton texte>", "propositions": [{"titre": "<action courte>", "detail": "<pourquoi, une ou deux phrases>", "seance_id": <id de la séance prévue concernée, ou null>, "nouvelle_date": "<AAAA-MM-JJ si la séance est à décaler, sinon null>"}]}
"propositions" est une liste vide quand rien n'est à changer."""


def _allure(s: float | None) -> str:
    return f"{int(s // 60)}'{int(round(s % 60)):02d}" if s else "–"


def _duree(s: float | None) -> str:
    if not s:
        return "–"
    s = int(round(s))
    return f"{s // 3600}h{s % 3600 // 60:02d}" if s >= 3600 else f"{s // 60}'{s % 60:02d}"


def _n(v: Any, dec: int = 0) -> str:
    """Nombre lisible pour le coach : 178.0 -> 178, 0.8999 -> 0.9, None -> –."""
    if v is None or v == "":
        return "–"
    try:
        return f"{float(v):.{dec}f}"
    except (TypeError, ValueError):
        return str(v)


def _ressenti_txt(rpe: Any, forme: Any) -> str:
    morceaux = ([f"effort {rpe}/10"] if rpe else []) + ([f"forme {forme}/5"] if forme else [])
    return ", ".join(morceaux) or "ressenti non renseigné"


def _brassard(*textes: Any) -> bool:
    """Le tag « ## » dans un commentaire (Strava, privé ou Garmin) signale un brassard cardio."""
    return any("##" in (t or "") for t in textes)


def _capteur_txt(a: Any) -> str:
    """Capteur de FC d'une sortie : la déclaration Garmin fait foi, le tag « ## » sert de repli ou signale une divergence."""
    tag = _brassard(a["notes"], a["note_privee"], a["description_garmin"])
    c = a["capteur_fc"]
    if c == "brassard":
        return "brassard cardio (déclaré par Garmin)" + ("" if tag else " ; pas de tag ## dans son commentaire")
    if c == "poignet":
        return "poignet (Garmin ne déclare aucun capteur externe)" + (" ; mais tag ## dans son commentaire : divergence à signaler" if tag else "")
    return "brassard cardio (tag ## dans son commentaire, non vérifié par Garmin)" if tag else "poignet (non vérifié par Garmin)"


def _sortie_txt(conn: sqlite3.Connection, aid: str) -> str:
    a = conn.execute("SELECT * FROM v_activites WHERE activity_id = ?", (aid,)).fetchone()
    if not a:
        return f"(sortie {aid} introuvable)"
    l = [f"SORTIE À DÉBRIEFER : {a['date_debut'][:16].replace('T', ' ')} · {a['nom']} · type détecté {a['type_seance'] or '?'}",
         f"{(a['distance_m'] or 0) / 1000:.2f} km en {_duree(a['duree_s'])}, allure {_allure(a['allure_moy_s_km'])}/km, "
         f"FC moy {_n(a['fc_moy'])} / max {_n(a['fc_max'])}, D+ {_n(a['denivele_pos_m'])} m, "
         f"cadence {_n(a['cadence_moy_spm'])} pas/min, Training Effect aéro {_n(a['te_aerobie'], 1)} / anaéro {_n(a['te_anaerobie'], 1)} ({a['te_label'] or '–'})",
         f"Ressenti Garmin : {_ressenti_txt(a['rpe'], a['forme_ressentie'])}",
         "Capteur FC : " + _capteur_txt(a)]
    if a["notes"]:
        l.append(f"Commentaire de {PRENOM} (Strava) : {a['notes'][:600]}")
    if a["note_privee"]:
        l.append(f"Note privée de {PRENOM} (Strava) : {a['note_privee'][:600]}")
    if a["rpe_strava"]:
        l.append(f"Effort ressenti saisi dans Strava : {_n(a['rpe_strava'])}/10")
    if a["description_garmin"]:
        l.append(f"Commentaire de {PRENOM} (Garmin) : {a['description_garmin'][:600]}")
    prev = conn.execute("""SELECT id, titre, but, contenu_json FROM seances_prevues WHERE activity_id = ? OR date = ?
                           ORDER BY activity_id IS NULL LIMIT 1""", (aid, a["date_debut"][:10])).fetchone()
    if prev:
        l.append(f"Séance prévue ce jour-là (id {prev['id']}) : {prev['titre']}" + (f" ; but : {prev['but']}" if prev["but"] else ""))
        try:
            etapes = json.loads(prev["contenu_json"] or "{}").get("etapes") or []
        except ValueError:
            etapes = []
        if etapes:
            l.append(f"Cibles de la séance prévue (RÉFÉRENCE pour juger la séance, pas le commentaire de {PRENOM}) :")
            for e in _lignes_lisibles(etapes):
                l.append("  " + "  " * e["niv"] + e["texte"] + (f" [{e['cible']}]" if e.get("cible") else ""))
    m = conn.execute("SELECT * FROM meteo_activite WHERE activity_id = ?", (aid,)).fetchone()
    if m:
        l.append(f"Météo : {_n(m['temperature_c'])} °C (ressenti {_n(m['ressentie_c'])}), humidité {_n(m['humidite_pct'])} %, "
                 f"vent {round((m['vent_ms'] or 0) * 3.6)} km/h (rafales {round((m['rafale_ms'] or 0) * 3.6)}), "
                 f"venant de {_n(m['direction_vent_deg'])}°")
    laps = conn.execute("""SELECT lap_index, type_etape, distance_m, duree_s, allure_s_km, fc_moy, fc_max,
                                  cible_allure_min_s_km cmin, cible_allure_max_s_km cmax
                           FROM laps WHERE activity_id = ? ORDER BY lap_index LIMIT 60""", (aid,)).fetchall()
    if laps:
        l.append("Tours (n° · étape · distance · durée · allure · FC moy/max · cible) :")
        for t in laps:
            cible = f" · cible {_allure(t['cmax'])}-{_allure(t['cmin'])}" if t["cmin"] else ""
            l.append(f"  {t['lap_index']} · {t['type_etape'] or '-'} · {(t['distance_m'] or 0) / 1000:.2f} km · {_duree(t['duree_s'])}"
                     f" · {_allure(t['allure_s_km'])} · {_n(t['fc_moy'])}/{_n(t['fc_max'])}{cible}")
    return "\n".join(l)


def contexte_coach(aid: str | None) -> str:
    """Tout ce que le coach doit savoir, en texte. Le dossier athlète est le même que celui du projet claude.ai."""
    auj = datetime.now().date()
    profil = FICHIER_PROFIL.read_text(encoding="utf-8") if FICHIER_PROFIL.exists() else "(dossier athlète absent)"
    forme = etat_forme()
    blocs = [f"AUJOURD'HUI : {auj.isoformat()} ({['lundi','mardi','mercredi','jeudi','vendredi','samedi','dimanche'][auj.weekday()]})",
             "DOSSIER ATHLÈTE :\n" + profil[:14000]]
    with connecter_lecture() as conn:
        if aid:
            blocs.append(_sortie_txt(conn, aid))
        runs = conn.execute("""SELECT date_debut, nom, type_seance, distance_m, duree_s, allure_moy_s_km, fc_moy, rpe,
                                      forme_ressentie, notes, capteur_fc FROM v_activites
                               WHERE est_course AND date_debut >= ? ORDER BY date_debut""",
                            ((auj - timedelta(days=28)).isoformat(),)).fetchall()
        l = ["COURSES DES 28 DERNIERS JOURS (date · nom · type · km · durée · allure · FC · ressenti · commentaire) :"]
        for r in runs:
            note = f" · « {r['notes'][:90]} »" if r["notes"] else ""
            l.append(f"  {r['date_debut'][:10]} · {r['nom']} · {r['type_seance'] or '?'} · {(r['distance_m'] or 0) / 1000:.1f} · "
                     f"{_duree(r['duree_s'])} · {_allure(r['allure_moy_s_km'])} · {_n(r['fc_moy'])} · "
                     f"{_ressenti_txt(r['rpe'], r['forme_ressentie'])}{' · brassard cardio' if (r['capteur_fc'] == 'brassard' or (r['capteur_fc'] is None and _brassard(r['notes']))) else ''}{note}")
        blocs.append("\n".join(l))
        sig = "; ".join(f"{s['nom']} {s['valeur']} ({s['texte']}, {s['points']} pt)" for s in forme["signaux"])
        blocs.append(f"FORME DU JOUR (calculée par le cockpit) : {forme['titre']}, score {forme['score']}. {sig}")
        corps = donnees_corps().get("resume")
        if corps:
            d, r28 = corps["dernier"], corps["reference_28j"]
            l = [f"BALANCE WITHINGS (pesées espacées, environ 1 jour sur 3, à heures variables ; la composition vient de la bioimpédance, sensible à l'hydratation et au "
                 f"glycogène : n'en tire jamais une forme du jour, raisonne en tendance) : dernière pesée {d['jour']} : "
                 f"{_n(d['poids'], 1)} kg, MG {_n(d['mg_pct'], 1)} %, muscle {_n(d['muscle'], 1)} kg, masse maigre {_n(d['masse_maigre'], 1)} kg. "
                 f"Moyenne 7 j : {_n(d['poids_7j'], 1)} kg, muscle {_n(d['muscle_7j'], 1)} kg."]
            if r28:
                l.append(f"Il y a 28 j ({r28['jour']}) : moyenne 7 j {_n(r28['poids_7j'], 1)} kg, muscle {_n(r28['muscle_7j'], 1)} kg "
                         f"(écart poids {_n(corps['delta_poids_28j'], 1)} kg, muscle {_n(corps['delta_muscle_28j'], 1)} kg).")
            l.append(f"Historique : {corps['nb_jours']} jours pesés depuis le {corps['premiere_date']} (table mesures_corps).")
            blocs.append(" ".join(l))
        plan = conn.execute("SELECT * FROM plans WHERE statut = 'actif' ORDER BY date_objectif LIMIT 1").fetchone()
        if plan:
            blocs.append(f"PLAN EN COURS : {plan['nom']} · objectif {plan['objectif']} le {plan['date_objectif']} · "
                         f"chrono cible {_duree(plan['chrono_cible_s'])} · VMA de référence {plan['vma_reference']}")
        prevues = conn.execute("""SELECT s.id, s.date, s.titre, s.type_seance, s.statut, s.but,
                                         (SELECT count(*) FROM v_activites a WHERE a.est_course AND substr(a.date_debut,1,10) = s.date) faite
                                  FROM seances_prevues s WHERE s.date BETWEEN ? AND ? ORDER BY s.date""",
                               ((auj - timedelta(days=7)).isoformat(), (auj + timedelta(days=14)).isoformat())).fetchall()
        if prevues:
            l = ["SÉANCES PRÉVUES (7 jours passés, 14 à venir) (id · date · titre · statut · but) :"]
            for s in prevues:
                etat = ("course faite ce jour" if s["faite"] else "pas de course ce jour") if s["date"] < auj.isoformat() else s["statut"]
                l.append(f"  {s['id']} · {s['date']} · {s['titre']} · {etat}" + (f" · {s['but']}" if s["but"] else ""))
            blocs.append("\n".join(l))
        sante = conn.execute("SELECT titre, debut_texte, statut, suivi FROM sante_evenements WHERE statut <> 'resolu'").fetchall()
        blocs.append("SANTÉ EN COURS : " + ("; ".join(f"{x['titre']} ({x['statut']}, {x['suivi'] or ''})" for x in sante) or "rien d'actif"))
        dec = conn.execute("SELECT horodatage, decision, raison FROM journal_decisions ORDER BY id DESC LIMIT 8").fetchall()
        if dec:
            blocs.append("DÉCISIONS RÉCENTES :\n" + "\n".join(f"  {d['horodatage'][:10]} · {d['decision']} ({d['raison'] or ''})" for d in reversed(dec)))
        hist = conn.execute("""SELECT horodatage, auteur, type, contenu FROM coach_messages ORDER BY id DESC LIMIT 14""").fetchall()
        if hist:
            blocs.append("VOS DERNIERS ÉCHANGES (du plus ancien au plus récent) :\n" + "\n".join(
                f"  [{h['horodatage'][:16]}] {'Coach' if h['auteur'] == 'coach' else PRENOM} : {h['contenu'][:700]}" for h in reversed(hist)))
    return "\n\n".join(blocs)


def _coach_parse(texte: str) -> tuple[str, list[dict[str, Any]]]:
    try:
        d = _json_dans(texte)
        msg = str(d.get("message") or "").strip()
        props = [{"titre": str(p.get("titre") or "")[:160], "detail": str(p.get("detail") or "")[:600],
                  "seance_id": p.get("seance_id") if isinstance(p.get("seance_id"), int) else None}
                 for p in (d.get("propositions") or []) if isinstance(p, dict) and p.get("titre")][:4]
        for brut, prop in zip([x for x in (d.get("propositions") or []) if isinstance(x, dict) and x.get("titre")], props):
            nd = _date_iso(brut.get("nouvelle_date"))
            if nd and prop["seance_id"]:  # une date sans séance désignée ne sert à rien
                prop["nouvelle_date"] = nd
        if msg:
            return msg, props
    except (ValueError, json.JSONDecodeError, AttributeError):
        pass
    return texte.strip(), []


def _date_iso(v: Any) -> str | None:
    try:
        return datetime.strptime(str(v).strip()[:10], "%Y-%m-%d").date().isoformat() if v else None
    except ValueError:
        return None


def _coach_ligne(conn: sqlite3.Connection, mid: int) -> dict[str, Any]:
    r = conn.execute("""SELECT m.*, a.nom, a.date_debut, a.distance_m, a.allure_moy_s_km, a.rpe, a.forme_ressentie
                        FROM coach_messages m LEFT JOIN activites a ON a.activity_id = m.activity_id WHERE m.id = ?""",
                     (mid,)).fetchone()
    d = dict(r)
    d["propositions"] = json.loads(d["propositions"]) if d["propositions"] else []
    for p in d["propositions"]:  # état actuel de la séance visée, pour le bouton Replanifier de l'Accueil
        if p.get("seance_id"):
            s = conn.execute("""SELECT id, date, titre, statut, type_seance, activity_id FROM seances_prevues
                                WHERE id = ?""", (p["seance_id"],)).fetchone()
            p["seance"] = dict(s) if s else None
    return d


def _coach_ecrire(auteur: str, type_: str, aid: str | None, contenu: str, props: list[Any] | None = None,
                  modele: str | None = None, duree: float | None = None) -> int:
    with connecter() as conn:
        cur = conn.execute("""INSERT INTO coach_messages (horodatage, auteur, type, activity_id, contenu, propositions, modele, duree_s)
                              VALUES (?,?,?,?,?,?,?,?)""",
                           (datetime.now().isoformat(sep=" ", timespec="seconds"), auteur, type_, aid, contenu,
                            json.dumps(props, ensure_ascii=False) if props else None, modele, duree))
        return int(cur.lastrowid)


def coach_debrief(aid: str) -> dict[str, Any]:
    with _COACH_VERROU:
        with connecter_lecture() as conn:
            if not conn.execute("SELECT 1 FROM v_activites WHERE activity_id = ?", (aid,)).fetchone():
                raise ValueError("sortie inconnue")
            deja = conn.execute("SELECT id FROM coach_messages WHERE type = 'debrief' AND activity_id = ?", (aid,)).fetchone()
            if deja:
                return {"deja": True, "message": _coach_ligne(conn, deja[0])}
        tache = ("TÂCHE : débriefe la SORTIE À DÉBRIEFER comme après une séance, en 120 à 220 mots : "
                 "1) ton verdict en une phrase (réussie, trop poussée, ratée, et par rapport à quoi : séance prévue, ressenti, forme) ; "
                 "2) ce que disent les chiffres (régularité, FC, dérive, conditions) ; 3) ce qui aurait pu être mieux fait ; "
                 f"4) la conséquence pour les prochains jours. Termine par une question à {PRENOM} si son ressenti manque "
                 "ou si un point mérite son avis.")
        r = appeler_claude(contexte_coach(aid) + "\n\n" + tache, _systeme_coach(), timeout=300, modele=MODELE_COACH)
        msg, props = _coach_parse(r["texte"])
        mid = _coach_ecrire("coach", "debrief", aid, msg, props, MODELE_COACH, r["duree_s"])
    with connecter_lecture() as conn:
        return {"message": _coach_ligne(conn, mid)}


def coach_message(texte: str) -> dict[str, Any]:
    texte = (texte or "").strip()[:2000]
    if not texte:
        raise ValueError("message vide")
    mid_y = _coach_ecrire("athlete", "message", None, texte)
    with _COACH_VERROU:
        with connecter_lecture() as conn:
            der = conn.execute("""SELECT activity_id FROM v_activites WHERE est_course AND date_debut >= ?
                                  ORDER BY date_debut DESC LIMIT 1""",
                               ((datetime.now() - timedelta(days=7)).isoformat(),)).fetchone()
        tache = (f"TÂCHE : réponds au dernier message de {PRENOM} (il figure à la fin de VOS DERNIERS ÉCHANGES), "
                 "en t'appuyant sur le contexte. Réponse courte (40 à 180 mots) sauf s'il demande un plan ou une analyse détaillée. "
                 "S'il te donne son ressenti sur une sortie, intègre-le à ton analyse.\n\n"
                 "DONNÉES : si la réponse exige des chiffres absents du contexte (historique, records, comparaisons entre années...), "
                 "ne devine pas. Réponds d'abord UNIQUEMENT par {\"sql\": \"<une requête SQLite SELECT ou WITH>\"} : "
                 "l'application l'exécute en lecture seule et te renvoie le résultat, puis tu réponds normalement. "
                 "Une requête à la fois, agrégée (300 lignes max). Présente les chiffres dans un tableau markdown s'il y a plusieurs lignes.\n\n"
                 f"SCHÉMA DE LA BASE :\n{schema_pour_claude()}")
        prompt = contexte_coach(der[0] if der else None) + "\n\n" + tache
        duree, requetes = 0.0, []
        for _ in range(3):  # jusqu'à 2 requêtes (ou 1 + une correction), puis la réponse
            r = appeler_claude(prompt, _systeme_coach(), timeout=300, modele=MODELE_COACH)
            duree += r["duree_s"]
            try:
                d = _json_dans(r["texte"])
            except (ValueError, json.JSONDecodeError):
                d = {}
            if not d.get("sql") or len(requetes) >= 2:
                break
            try:
                res = executer_sql_lecture(str(d["sql"]))
                table = "\t".join(res["colonnes"]) + "\n" + "\n".join(
                    "\t".join("" if v is None else str(v) for v in l) for l in res["lignes"])
                retour = f"RÉSULTAT ({len(res['lignes'])} lignes{', tronqué' if res['tronque'] else ''}) :\n{table[:30000]}"
            except ValueError as e:
                retour = f"ÉCHEC DE LA REQUÊTE : {e}. Corrige-la ou réponds sans."
            requetes.append(str(d["sql"]))
            prompt += f"\n\nTA REQUÊTE :\n{d['sql']}\n{retour}\n\nRéponds maintenant à {PRENOM} (JSON message/propositions)."
        msg, props = _coach_parse(r["texte"])
        if requetes and msg.lstrip().startswith("{"):
            msg = "Je n'ai pas réussi à tirer une réponse fiable de la base. Reformule ta question ?"
        mid_c = _coach_ecrire("coach", "message", None, msg, props, MODELE_COACH, round(duree, 1))
    with connecter_lecture() as conn:
        return {"messages": [_coach_ligne(conn, mid_y), _coach_ligne(conn, mid_c)]}


def coach_decision(mid: int, index: int, decision: str) -> dict[str, Any]:
    if decision not in ("acceptee", "refusee"):
        raise ValueError("décision inconnue")
    with connecter() as conn:
        r = conn.execute("SELECT propositions FROM coach_messages WHERE id = ?", (mid,)).fetchone()
        props = json.loads(r[0]) if r and r[0] else []
        if not 0 <= index < len(props):
            raise ValueError("proposition introuvable")
        p = props[index]
        if p.get("statut"):
            raise ValueError("proposition déjà traitée")
        p["statut"], p["decide_le"] = decision, datetime.now().isoformat(timespec="seconds")
        conn.execute("UPDATE coach_messages SET propositions = ? WHERE id = ?", (json.dumps(props, ensure_ascii=False), mid))
        s = conn.execute("SELECT id, plan_id FROM seances_prevues WHERE id = ?", (p.get("seance_id"),)).fetchone() \
            if p.get("seance_id") else None
        conn.execute("""INSERT INTO journal_decisions (horodatage, sujet, decision, raison, seance_id, plan_id)
                        VALUES (?, 'coach', ?, ?, ?, ?)""",
                     (datetime.now().isoformat(sep=" ", timespec="seconds"),
                      f"{'Acceptée' if decision == 'acceptee' else 'Refusée'} : {p['titre']}", p.get("detail"),
                      s["id"] if s else None, s["plan_id"] if s else None))
    return {"propositions": props}


def coach_replanifier(mid: int, index: int, date_str: str, motif: str = "") -> dict[str, Any]:
    """Proposition du coach validée par l'utilisateur : replanifie la séance (base + Garmin), puis marque la proposition acceptée.

    Jamais déclenché par le coach : uniquement depuis le bouton de l'Accueil. Si la replanification échoue, rien ne change."""
    with connecter_lecture() as conn:
        r = conn.execute("SELECT propositions FROM coach_messages WHERE id = ?", (mid,)).fetchone()
    props = json.loads(r[0]) if r and r[0] else []
    if not 0 <= index < len(props):
        raise ValueError("proposition introuvable")
    p = props[index]
    if p.get("statut"):
        raise ValueError("proposition déjà traitée")
    if not p.get("seance_id"):
        raise ValueError("cette proposition ne désigne aucune séance")
    res = replanifier_seance(int(p["seance_id"]), date_str, True,
                             (motif or "").strip()[:300] or f"proposition du coach : {p.get('titre', '')}"[:300])
    with connecter() as conn:
        r = conn.execute("SELECT propositions FROM coach_messages WHERE id = ?", (mid,)).fetchone()
        props = json.loads(r[0]) if r and r[0] else []
        p = props[index]
        p.update({"statut": "acceptee", "decide_le": datetime.now().isoformat(timespec="seconds"),
                  "appliquee": "replanifiee", "date_appliquee": res["nouvelle"]})
        conn.execute("UPDATE coach_messages SET propositions = ? WHERE id = ?", (json.dumps(props, ensure_ascii=False), mid))
        s = conn.execute("SELECT plan_id FROM seances_prevues WHERE id = ?", (p["seance_id"],)).fetchone()
        conn.execute("""INSERT INTO journal_decisions (horodatage, sujet, decision, raison, seance_id, plan_id)
                        VALUES (?, 'coach', ?, ?, ?, ?)""",
                     (datetime.now().isoformat(sep=" ", timespec="seconds"),
                      f"Acceptée et replanifiée au {res['nouvelle']} : {p['titre']}", p.get("detail"),
                      p["seance_id"], s["plan_id"] if s else None))
        m = _coach_ligne(conn, mid)
    res.update({"version_api": VERSION_API, "propositions": m["propositions"]})
    return res


def _bilan_attendu() -> tuple[str, str] | None:
    """Fenêtre du bilan : du dimanche 14h au mardi soir. Renvoie (lundi, dimanche) de la semaine à faire, sinon None."""
    now = datetime.now()
    wd = now.weekday()
    if wd == 6 and now.hour >= 14:
        dim = now.date()
    elif wd in (0, 1):
        dim = now.date() - timedelta(days=wd + 1)
    else:
        return None
    lundi = dim - timedelta(days=6)
    with connecter_lecture() as conn:
        fait = conn.execute("""SELECT 1 FROM coach_messages WHERE type = 'bilan' AND horodatage >= ?""",
                            (f"{dim.isoformat()} 00:00:00",)).fetchone()
    return None if fait else (lundi.isoformat(), dim.isoformat())


def coach_bilan() -> dict[str, Any]:
    semaine = _bilan_attendu()
    if not semaine:
        raise ValueError("pas de bilan à faire (le bilan se fait du dimanche 14h au mardi)")
    lundi, dim = semaine
    with _COACH_VERROU:
        with connecter_lecture() as conn:
            if conn.execute("SELECT 1 FROM coach_messages WHERE type = 'bilan' AND horodatage >= ?",
                            (f"{dim} 00:00:00",)).fetchone():
                raise ValueError("bilan déjà fait")
            km = conn.execute("""SELECT round(coalesce(sum(distance_m), 0) / 1000.0, 1), count(*) FROM v_activites
                                 WHERE est_course AND substr(date_debut, 1, 10) BETWEEN ? AND ?""", (lundi, dim)).fetchone()
        tache = (f"TÂCHE : fais le BILAN DE LA SEMAINE du {lundi} au {dim}, comme un coach au téléphone le dimanche soir "
                 f"(150 à 250 mots). Volume de la semaine : {km[0]} km en {km[1]} sorties (cible de croisière {CIBLE_HEBDO_KM:.0f} km, "
                 "à adapter à la phase du plan). Structure : 1) ce qui a été fait face au prévu (séances faites, sautées, modifiées) ; "
                 "2) ce que disent la charge, la forme et le ressenti ; 3) la semaine qui vient : ce qu'on garde, ce qu'on ajuste. "
                 "Toute modification de séance passe par une proposition (avec seance_id). Termine par une question si un point mérite son avis.")
        r = appeler_claude(contexte_coach(None) + "\n\n" + tache, _systeme_coach(), timeout=300, modele=MODELE_COACH)
        msg, props = _coach_parse(r["texte"])
        mid = _coach_ecrire("coach", "bilan", None, msg, props, MODELE_COACH, r["duree_s"])
    with connecter_lecture() as conn:
        return {"message": _coach_ligne(conn, mid)}


def coach_etat() -> dict[str, Any]:
    with connecter_lecture() as conn:
        ids = [r[0] for r in conn.execute("SELECT id FROM coach_messages ORDER BY id DESC LIMIT 40")]
        messages = [_coach_ligne(conn, i) for i in reversed(ids)]
        a_debriefer = [dict(r) for r in conn.execute("""
            SELECT activity_id, date_debut, nom, distance_m FROM v_activites
            WHERE est_course AND date_debut >= ?
              AND activity_id NOT IN (SELECT activity_id FROM coach_messages WHERE type = 'debrief' AND activity_id IS NOT NULL)
            ORDER BY date_debut LIMIT 2""", ((datetime.now().date() - timedelta(days=2)).isoformat(),))]
    return {"version_api": VERSION_API, "messages": messages, "a_debriefer": a_debriefer,
            "bilan_a_faire": _bilan_attendu() is not None, "coach_ia": coach_ia_disponible()}


# ---------------------------------------------------------------------------
# SUIVI D'USAGE (static/suivi.js -> /api/usage -> usage_evenements). Rien ne sort du Mac.
# ---------------------------------------------------------------------------
PAGES_COCKPIT = ["index.html", "reglages.html", "plans.html", "programmer.html", "creer.html", "sortie.html",
                 "explorer.html", "hall.html", "sante.html"]


def enregistrer_usage(evenements: list[Any]) -> dict[str, Any]:
    """Valide et insère un lot d'événements envoyé par suivi.js (200 max, champs bornés)."""
    if not isinstance(evenements, list):
        raise ValueError("evenements doit être une liste")
    def txt(v: Any, n: int = 120) -> str | None:
        return None if v in (None, "") else str(v)[:n]
    def num(v: Any, entier: bool = False) -> float | int | None:
        try:
            x = float(v)
        except (TypeError, ValueError):
            return None
        return int(round(x)) if entier else round(x, 2)
    lignes = []
    for e in evenements[:200]:
        if not isinstance(e, dict) or e.get("type") not in ("vue", "clic", "choix", "temps") or not e.get("page"):
            continue
        try:
            quand = datetime.fromtimestamp(float(e.get("t")) / 1000).isoformat(timespec="seconds")
        except (TypeError, ValueError, OverflowError, OSError):
            quand = datetime.now().isoformat(timespec="seconds")
        duree = num(e.get("duree_s"))
        lignes.append((quand, txt(e.get("session"), 20), txt(e.get("page"), 40), e["type"], txt(e.get("cible")),
                       txt(e.get("zone"), 80), txt(e.get("origine"), 40), num(e.get("x_pct")), num(e.get("y_px"), True),
                       num(e.get("largeur"), True), min(duree, 3600) if duree is not None else None,
                       num(e.get("scroll_pct"), True)))
    if lignes:
        with connecter() as conn:
            conn.executemany("""INSERT INTO usage_evenements (horodatage, session, page, type, cible, zone, origine,
                                x_pct, y_px, largeur, duree_s, scroll_pct) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""", lignes)
    return {"enregistres": len(lignes)}


def rapport_usage(jours: int = 14) -> None:
    """Rapport texte de l'usage du cockpit sur les N derniers jours."""
    init_db(bavard=False)
    depuis = (datetime.now() - timedelta(days=jours)).isoformat(timespec="seconds")
    with connecter_lecture() as conn:
        tot = conn.execute("""SELECT count(*) FILTER (WHERE type='vue'), count(DISTINCT substr(horodatage,1,10)),
                              coalesce(sum(duree_s) FILTER (WHERE type='temps'), 0)
                              FROM usage_evenements WHERE horodatage >= ?""", (depuis,)).fetchone()
        if not tot[0]:
            print(f"Aucun usage enregistré depuis le {depuis[:10]}.")
            return
        print(f"Usage du cockpit sur {jours} jours : {tot[0]} pages vues, {tot[1]} jours d'utilisation, "
              f"{tot[2] / 60:.0f} min actives.\n")
        print(f"{'Page':<18}{'Vues':>6}{'Min':>7}{'Min/vue':>9}{'Scroll':>8}")
        par_page = {r["page"]: r for r in conn.execute("""
            SELECT page, count(*) FILTER (WHERE type='vue') vues, coalesce(sum(duree_s) FILTER (WHERE type='temps'),0) s,
                   max(scroll_pct) FILTER (WHERE type='temps') sc
            FROM usage_evenements WHERE horodatage >= ? GROUP BY page ORDER BY vues DESC""", (depuis,))}
        for page, r in par_page.items():
            mv = r["s"] / 60 / r["vues"] if r["vues"] else 0
            print(f"{page:<18}{r['vues']:>6}{r['s'] / 60:>7.1f}{mv:>9.1f}{(str(r['sc']) + ' %') if r['sc'] is not None else '–':>8}")
        jamais = [p for p in PAGES_COCKPIT if p not in par_page]
        if jamais:
            print(f"\nJamais ouvertes : {', '.join(jamais)}")
        print("\nClics les plus fréquents :")
        for r in conn.execute("""SELECT page, zone, cible, count(*) n FROM usage_evenements
                                 WHERE type IN ('clic','choix') AND horodatage >= ?
                                 GROUP BY page, zone, cible ORDER BY n DESC LIMIT 20""", (depuis,)):
            print(f"  {r['n']:>4} × {r['page']:<16} {(r['zone'] or '')[:28]:<30}{(r['cible'] or '')[:60]}")
        print("\nParcours les plus fréquents (page précédente → page) :")
        for r in conn.execute("""SELECT coalesce(origine,'(entrée)') o, page, count(*) n FROM usage_evenements
                                 WHERE type='vue' AND horodatage >= ? GROUP BY o, page ORDER BY n DESC LIMIT 10""", (depuis,)):
            print(f"  {r['n']:>4} × {r['o']} → {r['page']}")


# ---------------------------------------------------------------------------
# FORME DU JOUR (feu tricolore, règles déterministes sur les références personnelles)
# ---------------------------------------------------------------------------
def _tendance_signal(conn: sqlite3.Connection, j: Any, table: str, col: str, haut_mauvais: bool,
                     base_defaut: float | None = None, nb: int = 10) -> dict[str, Any] | None:
    """Mini courbe d'un indicateur : `nb` dernières nuits, bande de ta zone récente (quartiles des jours [j-33, j-3)),
    base saine = centile 75 sur 90 nuits (centile 25 pour la FC de repos, où bas = bon), qui suit ta progression sans
    s'effondrer après deux mauvaises semaines. Repli sur `base_defaut` s'il y a moins de 30 mesures."""
    import statistics as st
    def valeurs(a: Any, b: Any) -> list[tuple[str, float]]:
        # table et col sont des constantes internes (jamais une entrée utilisateur)
        return [(r[0], r[1]) for r in conn.execute(
            f"SELECT date, {col} FROM {table} WHERE date >= ? AND date <= ? AND {col} IS NOT NULL ORDER BY date",
            (a.isoformat(), b.isoformat()))]
    dates = [(j - timedelta(days=k)).isoformat() for k in range(nb - 1, -1, -1)]
    par_date = dict(valeurs(j - timedelta(days=nb - 1), j))
    serie = [par_date.get(d) for d in dates]
    if sum(v is not None for v in serie) < 3:
        return None
    zone = [v for _, v in valeurs(j - timedelta(days=33), j - timedelta(days=3))]
    bande = None
    if len(zone) >= 10:
        q = st.quantiles(zone, n=4)
        bande = [round(q[0], 1), round(q[2], 1)]
    longue = [v for _, v in valeurs(j - timedelta(days=89), j)]
    base = base_defaut
    if len(longue) >= 30:
        q = st.quantiles(longue, n=4)
        base = round(q[0] if haut_mauvais else q[2], 1)
    libelle, etat = "", "zone"
    if bande:
        lo, hi = bande
        n_bas = n_haut = 0
        for v in reversed(serie):
            if v is None:
                continue
            if v < lo and n_haut == 0:
                n_bas += 1
            elif v > hi and n_bas == 0:
                n_haut += 1
            else:
                break
        n, cote = max(n_bas, n_haut), ("sous" if n_bas else "au-dessus de")
        if n:
            etat = "mauvais" if (n_haut > 0) == haut_mauvais else "bon"
            libelle = f"{cote} ta zone depuis {n} nuit{'s' if n > 1 else ''}"
        else:
            libelle = "dans ta zone"
    return {"serie": serie, "dates": dates, "bande": bande, "base": base, "etat": etat, "libelle": libelle}


def etat_forme(jour: str | None = None) -> dict[str, Any]:
    """Score de fatigue : FC repos et VFC vs médiane des 30 jours précédents (hors 3 derniers),
    sommeil de la nuit, Body Battery, charge récente. 0-1 vert, 2-3 orange, 4+ rouge."""
    import statistics as st
    j = datetime.fromisoformat(jour).date() if jour else datetime.now().date()
    d3, d33 = (j - timedelta(days=2)).isoformat(), (j - timedelta(days=33)).isoformat()
    with connecter_lecture() as conn:
        base_fc = [r[0] for r in conn.execute("SELECT fc_repos FROM sante_quotidienne WHERE date >= ? AND date < ? AND fc_repos IS NOT NULL", (d33, d3))]
        base_hrv = [r[0] for r in conn.execute("SELECT hrv_moy FROM sommeil WHERE date >= ? AND date < ? AND hrv_moy IS NOT NULL", (d33, d3))]
        rec_fc = [r[0] for r in conn.execute("SELECT fc_repos FROM sante_quotidienne WHERE date BETWEEN ? AND ? AND fc_repos IS NOT NULL", (d3, j.isoformat()))]
        rec_hrv = conn.execute("SELECT date, hrv_moy, hrv_statut FROM sommeil WHERE date BETWEEN ? AND ? AND hrv_moy IS NOT NULL ORDER BY date", ((j - timedelta(days=3)).isoformat(), j.isoformat())).fetchall()
        nuit = conn.execute("SELECT date, score, duree_totale_min FROM sommeil WHERE date BETWEEN ? AND ? ORDER BY date DESC LIMIT 1", ((j - timedelta(days=1)).isoformat(), j.isoformat())).fetchone()
        bb = conn.execute("SELECT body_battery_max FROM sante_quotidienne WHERE date = ?", (j.isoformat(),)).fetchone()
        km7 = conn.execute("SELECT coalesce(sum(distance_m),0)/1000 FROM v_activites WHERE est_course AND date_debut >= ? AND date_debut < ?", ((j - timedelta(days=6)).isoformat(), (j + timedelta(days=1)).isoformat())).fetchone()[0]
        km28 = conn.execute("SELECT coalesce(sum(distance_m),0)/1000 FROM v_activites WHERE est_course AND date_debut >= ? AND date_debut < ?", ((j - timedelta(days=27)).isoformat(), (j + timedelta(days=1)).isoformat())).fetchone()[0]
        longue = conn.execute("SELECT nom, substr(date_debut,1,10), distance_m FROM v_activites WHERE est_course AND distance_m >= 30000 AND date_debut >= ? AND date_debut < ? ORDER BY date_debut DESC LIMIT 1", ((j - timedelta(days=3)).isoformat(), (j + timedelta(days=1)).isoformat())).fetchone()
    signaux, score = [], 0
    if base_fc and rec_fc:
        ref, cur = st.median(base_fc), sum(rec_fc) / len(rec_fc)
        ecart = cur - ref
        pts = 2 if ecart >= 5 else 1 if ecart >= 3 else 0
        score += pts
        signaux.append({"nom": "FC de repos", "valeur": f"{cur:.0f} bpm (réf. {ref:.0f})", "points": pts,
                        "texte": f"+{ecart:.0f} bpm sur 3 jours" if pts else "dans ta norme",
                        "court": f"{cur:.0f} bpm",
                        "jauge": {"min": ref - 8, "max": ref + 10, "val": cur, "ref": ref, "ref_txt": f"réf. {ref:.0f}",
                                  "zones": [[ref - 8, ref + 3, 0], [ref + 3, ref + 5, 1], [ref + 5, ref + 10, 2]]}})
    if base_hrv and rec_hrv:
        ref = st.median(base_hrv)
        cur = sum(r["hrv_moy"] for r in rec_hrv[-3:]) / len(rec_hrv[-3:])
        ratio = cur / ref - 1
        pts = 2 if ratio <= -0.15 else 1 if ratio <= -0.08 else 0
        if rec_hrv[-1]["hrv_statut"] in ("LOW", "POOR"):
            pts = min(2, pts + 1)
        score += pts
        signaux.append({"nom": "VFC nocturne", "valeur": f"{cur:.0f} ms (réf. {ref:.0f})", "points": pts,
                        "texte": (f"{ratio * 100:+.0f} % sur 3 nuits" + (", statut Garmin bas" if rec_hrv[-1]["hrv_statut"] in ("LOW", "POOR") else ""))
                        if pts else "dans ta norme",
                        "court": f"{cur:.0f} ms",
                        "jauge": {"min": ref * 0.6, "max": ref * 1.3, "val": cur, "ref": ref, "ref_txt": f"réf. {ref:.0f}",
                                  "zones": [[ref * 0.6, ref * 0.85, 2], [ref * 0.85, ref * 0.92, 1], [ref * 0.92, ref * 1.3, 0]]}})
    if nuit and (nuit["score"] is not None or nuit["duree_totale_min"] is not None):
        courte = (nuit["duree_totale_min"] or 999) < 360
        mauvaise = (nuit["score"] or 100) < 50
        pts = 1 if courte or mauvaise else 0
        score += pts
        h = nuit["duree_totale_min"] or 0
        signaux.append({"nom": "Sommeil", "valeur": f"{int(h // 60)}h{int(h % 60):02d}, score {nuit['score'] if nuit['score'] is not None else '–'}",
                        "points": pts, "texte": ("nuit courte" if courte else "nuit de mauvaise qualité") if pts else "correct",
                        "court": f"{int(h // 60)}h{int(h % 60):02d}" + (f" · {nuit['score']}" if nuit["score"] is not None else ""),
                        "jauge": {"min": 4, "max": 9, "val": h / 60, "ref": None, "ref_txt": "",
                                  "zones": [[4, 6, 1], [6, 9, 0]]} if h else None})
    if bb and bb[0] is not None:
        pts = 1 if bb[0] < 50 else 0
        score += pts
        signaux.append({"nom": "Body Battery", "valeur": f"max {bb[0]}", "points": pts, "texte": "batterie basse" if pts else "correct",
                        "court": f"{bb[0]}",
                        "jauge": {"min": 0, "max": 100, "val": bb[0], "ref": None, "ref_txt": "",
                                  "zones": [[0, 50, 1], [50, 100, 0]]}})
    if km28:
        ratio = km7 / (km28 / 4)
        pts = 1 if ratio > 1.5 else 0
        score += pts
        signaux.append({"nom": "Charge 7 j / moyenne 28 j", "valeur": f"{km7:.0f} km / {km28 / 4:.0f} km", "points": pts,
                        "texte": "hausse brutale de charge" if pts else "progressive",
                        "court": f"×{ratio:.1f}".replace(".", ","),
                        "jauge": {"min": 0, "max": 2.5, "val": ratio, "ref": 1.0, "ref_txt": "ta moyenne",
                                  "zones": [[0, 1.5, 0], [1.5, 2.5, 1]]}})
    pm = _poids_du_matin(j)
    if pm:
        cur, ref = pm
        delta = (cur / ref - 1) * 100
        pts = 1 if delta <= -1.5 else 0   # signal de petit poids, pesées avant 10h uniquement : une baisse brutale = déshydratation ou apport insuffisant
        score += pts
        signaux.append({"nom": "Poids du matin", "valeur": f"{cur:.1f} kg (réf. {ref:.1f})", "points": pts,
                        "texte": f"{delta:+.1f} % vs tes pesées du matin : déshydratation ou apport insuffisant ?".replace(".", ",") if pts else "stable",
                        "court": f"{cur:.1f} kg".replace(".", ","),
                        "jauge": {"min": ref * 0.96, "max": ref * 1.03, "val": cur, "ref": ref, "ref_txt": "5 dernières pesées du matin",
                                  "zones": [[ref * 0.96, ref * 0.985, 1], [ref * 0.985, ref * 1.03, 0]]}})
    if longue:
        score += 2
        signaux.append({"nom": "Effort long récent", "valeur": f"{longue[0][:30]} ({longue[2] / 1000:.0f} km, {longue[1][8:10]}/{longue[1][5:7]})",
                        "points": 2, "texte": "moins de 4 jours après une sortie de 30 km ou plus",
                        "court": f"{longue[2] / 1000:.0f} km le {longue[1][8:10]}/{longue[1][5:7]}", "jauge": None})
    with connecter_lecture() as conn:
        specs = {"FC de repos": ("sante_quotidienne", "fc_repos", True, None), "VFC nocturne": ("sommeil", "hrv_moy", False, 40.0),
                 "Sommeil": ("sommeil", "score", False, None), "Body Battery": ("sante_quotidienne", "body_battery_max", False, None)}
        for sg in signaux:
            if sg["nom"] in specs:
                sg["tendance"] = _tendance_signal(conn, j, *specs[sg["nom"]])
    if len(signaux) < 2:
        return {"jour": j.isoformat(), "couleur": "gris", "score": None, "titre": "Données insuffisantes",
                "conseil": "Pas assez de mesures récentes (montre portée la nuit ?).", "signaux": signaux}
    couleur = "rouge" if score >= 4 else "orange" if score >= 2 else "vert"
    titre = {"vert": "Feu vert : tu es récupéré", "orange": "Feu orange : fatigue présente", "rouge": "Feu rouge : récupération en cours"}[couleur]
    conseil = {"vert": "Les séances dures prévues peuvent être faites telles quelles.",
               "orange": "Séance dure possible, mais à la borne basse de la fourchette ou avec 1-2 répétitions de moins. Pas de séance dure ajoutée.",
               "rouge": "Pas d'intensité aujourd'hui : EF courte ou repos. Une séance dure prévue dans les 2 jours est à décaler."}[couleur]
    return {"jour": j.isoformat(), "couleur": couleur, "score": score, "titre": titre, "conseil": conseil, "signaux": signaux}


def donnees_accueil(nb_sorties: int = 25, nb_semaines: int = 12, nb_jours_recup: int = 14) -> dict[str, Any]:
    aujourdhui = datetime.now().date()
    lundi = aujourdhui - timedelta(days=aujourdhui.weekday())
    debut_hist = lundi - timedelta(weeks=nb_semaines - 1)
    with connecter_lecture() as conn:
        sorties = [dict(r) for r in conn.execute("""
            SELECT a.activity_id, a.date_debut, a.type, a.nom, a.distance_m, a.duree_s, a.allure_moy_s_km,
                   a.fc_moy, a.fc_max, a.denivele_pos_m, a.te_aerobie, a.te_anaerobie, a.te_label,
                   a.charge_garmin, a.a_points, a.est_course, a.type_seance,
                   (a.workout_id IS NOT NULL OR EXISTS (SELECT 1 FROM laps l
                        WHERE l.activity_id = a.activity_id AND l.etape_seance > 0)) AS structuree
            FROM v_activites a ORDER BY a.date_debut DESC LIMIT ?""", (nb_sorties,))]
        par_semaine = {r["lundi"]: dict(r) for r in conn.execute("""
            SELECT date(date_debut, 'weekday 0', '-6 days') AS lundi,
                   round(SUM(distance_m) / 1000.0, 1) AS km, COUNT(*) AS nb,
                   round(SUM(duree_s) / 3600.0, 1) AS heures
            FROM v_activites WHERE est_course AND date_debut >= ?
            GROUP BY lundi""", (debut_hist.isoformat(),))}
        semaines = []
        for k in range(nb_semaines):
            d = (debut_hist + timedelta(weeks=k)).isoformat()
            semaines.append(par_semaine.get(d, {"lundi": d, "km": 0.0, "nb": 0, "heures": 0.0}))
        depuis = (aujourdhui - timedelta(days=nb_jours_recup - 1)).isoformat()
        recup = [dict(r) for r in conn.execute("""
            SELECT j.date, s.score, s.duree_totale_min, s.hrv_moy, s.hrv_statut,
                   q.fc_repos, q.body_battery_min, q.body_battery_max, q.stress_moyen
            FROM (SELECT date FROM sommeil WHERE date >= :d UNION SELECT date FROM sante_quotidienne WHERE date >= :d) j
            LEFT JOIN sommeil s ON s.date = j.date
            LEFT JOIN sante_quotidienne q ON q.date = j.date
            ORDER BY j.date""", {"d": depuis})]
        synchro = conn.execute("""SELECT debut, fin, perimetre, statut, type_erreur, message FROM etat_synchro
                                  WHERE perimetre = 'garmin' ORDER BY id DESC LIMIT 1""").fetchone()
        dernier_succes = conn.execute("""SELECT max(fin) FROM etat_synchro
                                         WHERE perimetre = 'garmin' AND statut = 'succes'""").fetchone()[0]
        annee = conn.execute("""SELECT round(SUM(distance_m)/1000.0, 1) km, COUNT(*) nb FROM v_activites
                                WHERE est_course AND date_debut >= ?""", (f"{aujourdhui.year}-01-01",)).fetchone()
        prochaines = [dict(r) for r in conn.execute("""SELECT s.id, s.date, s.titre, s.type_seance, s.statut, s.duree_prevue_s, s.distance_prevue_m, s.but, s.contenu_json,
                                                       p.nom AS plan FROM seances_prevues s LEFT JOIN plans p ON p.id = s.plan_id
                                                       WHERE s.date >= ? ORDER BY s.date LIMIT 6""", (aujourdhui.isoformat(),))]
        for x in prochaines:
            x.update(_detail_seance(x.pop("contenu_json", None)))
            x["realise"] = _realise_du_jour(conn, x["date"])
        # 12 mois glissants (mois en cours inclus)
        a_m, m_m = aujourdhui.year, aujourdhui.month - 11
        while m_m <= 0:
            a_m, m_m = a_m - 1, m_m + 12
        debut_mois = f"{a_m}-{m_m:02d}-01"
        par_mois = {r["mois"]: dict(r) for r in conn.execute("""
            SELECT substr(date_debut, 1, 7) AS mois, round(SUM(distance_m) / 1000.0, 1) AS km, COUNT(*) AS nb,
                   round(SUM(duree_s) / 3600.0, 1) AS heures
            FROM v_activites WHERE est_course AND date_debut >= ? GROUP BY mois""", (debut_mois,))}
        mois = []
        for k in range(12):
            cle = f"{a_m}-{m_m:02d}"
            mois.append(par_mois.get(cle, {"mois": cle, "km": 0.0, "nb": 0, "heures": 0.0}))
            a_m, m_m = (a_m + 1, 1) if m_m == 12 else (a_m, m_m + 1)
        annees = [dict(r) for r in conn.execute("""
            SELECT substr(date_debut, 1, 4) AS annee, round(SUM(distance_m) / 1000.0, 1) AS km, COUNT(*) AS nb,
                   round(SUM(duree_s) / 3600.0, 1) AS heures
            FROM v_activites WHERE est_course GROUP BY annee ORDER BY annee""")]
        # même période l'an dernier (pour lire l'année en cours, forcément partielle)
        an_passe = conn.execute("""SELECT round(SUM(distance_m)/1000.0, 1) FROM v_activites
                                   WHERE est_course AND date_debut >= ? AND date_debut < ?""",
                                (f"{aujourdhui.year - 1}-01-01",
                                 (aujourdhui.replace(year=aujourdhui.year - 1) + timedelta(days=1)).isoformat())).fetchone()[0]
    return {
        "version_api": VERSION_API,
        "genere_le": datetime.now().isoformat(timespec="seconds"),
        "cible_hebdo_km": CIBLE_HEBDO_KM,
        "semaine_courante": semaines[-1],
        "semaines": semaines,
        "sorties": sorties,
        "recup": recup,
        "synchro": dict(synchro) if synchro else None,
        "dernier_succes": dernier_succes,
        "annee": {"annee": aujourdhui.year, "km": annee["km"] or 0, "nb": annee["nb"],
                  "km_meme_date_an_passe": an_passe or 0},
        "mois": mois,
        "annees": annees,
        "prochaines": prochaines,
        "forme": etat_forme(),
    }


# ---------------------------------------------------------------------------
# VENT PAR KM : direction de course (GPS) comparée au vent du jour
# ---------------------------------------------------------------------------
def _cap(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Cap en degrés (0 = nord, 90 = est) du point 1 vers le point 2."""
    import math
    p1, p2, dl = math.radians(lat1), math.radians(lat2), math.radians(lon2 - lon1)
    x = math.sin(dl) * math.cos(p2)
    y = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(x, y)) + 360) % 360


def analyser_vent(pts: list[Any], km: list[dict[str, Any]], meteo: dict[str, Any] | None) -> dict[str, Any] | None:
    """Pour chaque km : cap de course et composante du vent dans l'axe.
    Composante > 0 = vent de face (on court vers d'où vient le vent), < 0 = vent de dos.
    Limite : un seul vent (prévision Strava au départ), pas son évolution pendant la course."""
    import math
    if not meteo or meteo.get("vent_ms") is None or meteo.get("direction_vent_deg") is None or not km:
        return None
    gps = [p for p in pts if p["lat"] is not None and p["lon"] is not None and p["distance_m"] is not None]
    if len(gps) < 50:
        return None
    v_kmh = meteo["vent_ms"] * 3.6
    rafale_kmh = meteo["rafale_ms"] * 3.6 if meteo.get("rafale_ms") is not None else None
    origine = meteo["direction_vent_deg"]  # d'où vient le vent
    par_km, i = [], 0
    for k in km:
        d0, d1 = (k["km"] - 1) * 1000, k["km"] * 1000
        while i < len(gps) and gps[i]["distance_m"] < d0:
            i += 1
        j = i
        while j < len(gps) and gps[j]["distance_m"] < d1:
            j += 1
        if j - i < 3:
            par_km.append({**k, "cap": None, "comp_kmh": None, "exposition": None})
            continue
        a, b = gps[i], gps[min(j, len(gps) - 1)]
        cap = _cap(a["lat"], a["lon"], b["lat"], b["lon"])
        comp = v_kmh * math.cos(math.radians(cap - origine))
        expo = "face" if comp > 0.4 * v_kmh else "dos" if comp < -0.4 * v_kmh else "cote"
        par_km.append({**k, "cap": round(cap), "comp_kmh": round(comp, 1), "exposition": expo})
        i = j
    def resume(expo: str) -> dict[str, Any]:
        lst = [x for x in par_km if x["exposition"] == expo]
        if not lst:
            return {"nb_km": 0}
        fcs = [x["fc"] for x in lst if x.get("fc")]
        return {"nb_km": len(lst), "allure_moy_s_km": sum(x["duree_s"] for x in lst) / len(lst),
                "comp_moy_kmh": round(sum(x["comp_kmh"] for x in lst) / len(lst), 1),
                "fc_moy": round(sum(fcs) / len(fcs)) if fcs else None,
                "km_moyen": round(sum(x["km"] for x in lst) / len(lst), 1),
                "liste": [x["km"] for x in lst]}
    face, dos, cote = resume("face"), resume("dos"), resume("cote")
    ecart = (face["allure_moy_s_km"] - dos["allure_moy_s_km"]) if face["nb_km"] and dos["nb_km"] else None
    return {"vent_kmh": round(v_kmh, 1), "rafale_kmh": round(rafale_kmh, 1) if rafale_kmh else None,
            "origine_deg": origine, "par_km": par_km, "face": face, "dos": dos, "cote": cote,
            "ecart_face_dos_s_km": round(ecart, 1) if ecart is not None else None}


def donnees_sortie(aid: str, max_points: int = 1500) -> dict[str, Any]:
    with connecter_lecture() as conn:
        a = conn.execute("SELECT * FROM activites WHERE activity_id = ?", (aid,)).fetchone()
        if a is None:
            return {"erreur": f"activité inconnue : {aid}"}
        a = dict(a)
        laps = [dict(r) for r in conn.execute("SELECT * FROM laps WHERE activity_id = ? ORDER BY lap_index", (aid,))]
        pts = conn.execute("""SELECT t_s, distance_m, vitesse_ms, fc, cadence_spm, altitude_m, lat, lon
                              FROM points WHERE activity_id = ? ORDER BY t_s""", (aid,)).fetchall()
        meteo = conn.execute("SELECT * FROM meteo_activite WHERE activity_id = ?", (aid,)).fetchone()
    code, pourquoi = detecter_type_seance(_Ligne(a), _lignes(laps))
    # zones FC pondérées par le temps (enregistrement intelligent : écarts plafonnés à 10 s)
    bornes = [0.5, 0.6, 0.7, 0.8, 0.9, 1.01]
    zones = [0.0] * 5
    for i in range(len(pts) - 1):
        fc, dt = pts[i]["fc"], min(pts[i + 1]["t_s"] - pts[i]["t_s"], 10)
        if fc and dt > 0:
            r = fc / FCMAX
            for k in range(5):
                if bornes[k] <= r < bornes[k + 1]:
                    zones[k] += dt
                    break
    # splits au km depuis les points
    km, t_prec, k = [], 0.0, 1
    for p in pts:
        if p["distance_m"] is not None and p["distance_m"] >= k * 1000:
            km.append({"km": k, "duree_s": p["t_s"] - t_prec,
                       "fc": None})
            t_prec, k = p["t_s"], k + 1
    # FC moyenne par km
    if km:
        idx, bornes_t = 0, [sum(x["duree_s"] for x in km[:i + 1]) for i in range(len(km))]
        acc: list[list[int]] = [[] for _ in km]
        for p in pts:
            while idx < len(km) and p["t_s"] > bornes_t[idx]:
                idx += 1
            if idx < len(km) and p["fc"]:
                acc[idx].append(p["fc"])
        for x, v in zip(km, acc):
            x["fc"] = round(sum(v) / len(v)) if v else None
    debrief = None
    dist = a["distance_m"] or 0
    if pts and dist >= 15000:
        moitie = dist / 2
        t_m = next((p["t_s"] for p in pts if (p["distance_m"] or 0) >= moitie), None)
        t_fin = pts[-1]["t_s"]
        if t_m:
            a1, a2 = t_m / (moitie / 1000), (t_fin - t_m) / ((dist - moitie) / 1000)
            allures = [x["duree_s"] for x in km]
            moy = sum(allures) / len(allures) if allures else None
            ecart = (sum((x - moy) ** 2 for x in allures) / len(allures)) ** 0.5 if allures else None
            debrief = {"allure_1": a1, "allure_2": a2, "derive_s_km": a2 - a1,
                       "regularite_cv_pct": ecart / moy * 100 if moy else None,
                       "km_le_plus_rapide": min(km, key=lambda x: x["duree_s"]) if km else None,
                       "km_le_plus_lent": max(km, key=lambda x: x["duree_s"]) if km else None}
    # sous-échantillonnage pour l'affichage, vitesse lissée sur ~15 s
    pas = max(1, len(pts) // max_points)
    serie = []
    for i in range(0, len(pts), pas):
        fen = [q["vitesse_ms"] for q in pts[max(0, i - 7): i + 8] if q["vitesse_ms"]]
        v = sum(fen) / len(fen) if fen else None
        p = pts[i]
        serie.append([p["t_s"], round(p["distance_m"], 1) if p["distance_m"] is not None else None,
                      round(1000 / v, 1) if v and v > 0.8 else None, p["fc"], p["cadence_spm"],
                      round(p["altitude_m"], 1) if p["altitude_m"] is not None else None])
    vent = analyser_vent(pts, km, dict(meteo) if meteo else None)
    try:
        structure = decomposer_seance(_lignes(laps)) if laps else None
    except Exception:
        structure = None
    return {"version_api": VERSION_API, "vent": vent, "structure": structure, "activite": a, "type_seance": code, "type_libelle": TYPES_SEANCE.get(code or "", "–"),
            "type_pourquoi": pourquoi, "laps": laps, "serie": serie,
            "serie_colonnes": ["t_s", "distance_m", "allure_s_km", "fc", "cadence_spm", "altitude_m"],
            "nb_points": len(pts), "zones_fc_s": zones, "fcmax": FCMAX, "km": km, "debrief": debrief,
            "meteo": dict(meteo) if meteo else None}


class _Ligne(dict):
    """dict accessible comme sqlite3.Row (l['cle'])."""


def _lignes(laps: list[dict[str, Any]]) -> list[Any]:
    return [_Ligne(l) for l in laps]


def donnees_seances() -> dict[str, Any]:
    """Toutes les séances structurées, décomposées, et regroupées en modèles (même structure)."""
    with connecter_lecture() as conn:
        acts = conn.execute("""
            SELECT a.activity_id, a.date_debut, a.nom, a.type_seance, a.distance_m, a.duree_s, a.fc_moy
            FROM v_activites a WHERE a.est_course AND EXISTS
                (SELECT 1 FROM laps l WHERE l.activity_id = a.activity_id AND l.etape_seance > 0)
            ORDER BY a.date_debut DESC""").fetchall()
        seances = []
        for a in acts:
            laps = conn.execute("SELECT * FROM laps WHERE activity_id = ? ORDER BY lap_index", (a["activity_id"],)).fetchall()
            try:
                st = decomposer_seance(laps)
            except Exception as e:  # un cas tordu ne doit pas casser la liste
                print(f"  ! décomposition impossible {a['activity_id']} : {e}", file=sys.stderr)
                continue
            if not st:
                continue
            series = [b for b in st["blocs"] if b["genre"] == "serie"]
            dist_spe = sum(sum(r["distance_m"] for r in b["reps_detail"]) for b in series)
            t_spe = sum(sum(r["duree_s"] for r in b["reps_detail"]) for b in series)
            seances.append({**dict(a), "resume": st["resume"], "signature": st["signature"],
                            "chauffe_s": st["chauffe"]["duree_s"] if st["chauffe"] else None,
                            "retour_s": st["retour"]["duree_s"] if st["retour"] else None,
                            "allure_specifique_s_km": t_spe / dist_spe * 1000 if dist_spe > 50 else None,
                            "temps_specifique_s": t_spe})
    modeles: dict[str, dict[str, Any]] = {}
    for x in seances:
        m = modeles.setdefault(x["signature"], {"signature": x["signature"], "nb": 0, "seances": [],
                                                "type_seance": x["type_seance"]})
        m["nb"] += 1
        m["seances"].append({k: x[k] for k in ("activity_id", "date_debut", "nom", "allure_specifique_s_km", "resume")})
    liste = sorted(modeles.values(), key=lambda m: (-m["nb"], m["seances"][0]["date_debut"]), reverse=False)
    liste.sort(key=lambda m: (m["nb"], m["seances"][0]["date_debut"]), reverse=True)
    return {"version_api": VERSION_API, "seances": seances, "modeles": liste}


def servir(port: int) -> None:
    from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

    if not CHEMIN_DB.exists():
        sys.exit(f"Pas de base à {CHEMIN_DB}. Lance d'abord : python cockpit.py init")
    init_db(bavard=False)  # applique une migration éventuelle ; les écritures passent par des actions explicites

    class Gestionnaire(SimpleHTTPRequestHandler):
        def __init__(self, *a: Any, **k: Any) -> None:
            super().__init__(*a, directory=str(DOSSIER_STATIC), **k)

        def end_headers(self) -> None:
            # pages et scripts toujours revalidés : un navigateur ne doit jamais afficher une ancienne version
            if not self.path.startswith("/api/"):
                self.send_header("Cache-Control", "no-cache")
            super().end_headers()

        def log_message(self, fmt: str, *args: Any) -> None:  # console sobre : pas les appels API
            if args and "/api/" in str(args[0]):
                return
            super().log_message(fmt, *args)

        def _json(self, data: Any, code: int = 200) -> None:
            corps = json.dumps(data, ensure_ascii=False, default=str).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(corps)))
            self.end_headers()
            self.wfile.write(corps)

        def _hote_ok(self) -> bool:
            # anti « DNS rebinding » : un site externe qui se fait passer pour localhost arrive avec son propre nom d'hôte
            if (self.headers.get("Host") or "").lower() in {f"localhost:{port}", f"127.0.0.1:{port}"}:
                return True
            self._json({"erreur": "hôte refusé"}, 403)
            return False

        def do_POST(self) -> None:  # noqa: N802
            if not self._hote_ok():
                return
            # protection : seules les pages du cockpit (même origine) peuvent déclencher une écriture
            origine = self.headers.get("Origin") or ""
            autorisees = {f"http://localhost:{port}", f"http://127.0.0.1:{port}"}
            if origine not in autorisees:
                self._json({"erreur": "origine refusée"}, 403)
                return
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if not 0 <= n <= 1_000_000:
                    self.close_connection = True
                    self._json({"erreur": "requête trop volumineuse"}, 413)
                    return
                corps = json.loads(self.rfile.read(n) or b"{}")
            except (ValueError, json.JSONDecodeError):
                self._json({"erreur": "requête invalide"}, 400)
                return
            if not isinstance(corps, dict):
                self._json({"erreur": "requête invalide : objet JSON attendu"}, 400)
                return
            if self.path.startswith("/api/coach/"):
                try:
                    if self.path.startswith("/api/coach/debrief"):
                        self._json(coach_debrief(str(corps.get("activity_id") or "")))
                    elif self.path.startswith("/api/coach/bilan"):
                        self._json(coach_bilan())
                    elif self.path.startswith("/api/coach/message"):
                        self._json(coach_message(corps.get("texte") or ""))
                    elif self.path.startswith("/api/coach/replanifier"):
                        self._json(coach_replanifier(int(corps.get("message_id")), int(corps.get("index")),
                                                     str(corps.get("date") or ""), str(corps.get("motif") or "")))
                    elif self.path.startswith("/api/coach/decision"):
                        self._json(coach_decision(int(corps.get("message_id")), int(corps.get("index")),
                                                  str(corps.get("decision") or "")))
                    else:
                        self._json({"erreur": "inconnu"}, 404)
                except (ValueError, TypeError, RuntimeError) as e:
                    self._json({"erreur": str(e)}, 400)
                except Exception as e:
                    self._json({"erreur": f"{e.__class__.__name__}: {e}"}, 500)
                return
            if self.path.startswith("/api/usage"):
                try:
                    self._json(enregistrer_usage(corps.get("evenements") or []))
                except (ValueError, sqlite3.Error) as e:
                    self._json({"erreur": str(e)}, 400)
                return
            if self.path.startswith("/api/replanifier"):
                try:
                    self._json(replanifier_seance(int(corps.get("id")), str(corps.get("date") or ""),
                                                  bool(corps.get("confirmer")), str(corps.get("motif") or "")))
                except (ValueError, TypeError, RuntimeError) as e:
                    self._json({"erreur": str(e)}, 400)
                except Exception as e:
                    self._json({"erreur": f"{e.__class__.__name__}: {e}"}, 500)
                return
            fn_ref = ACTIONS_REFERENTIEL.get(self.path.split("?")[0])
            if fn_ref:
                try:
                    self._json(fn_ref(corps))
                except (ValueError, TypeError) as e:
                    self._json({"erreur": str(e)}, 400)
                except Exception as e:
                    self._json({"erreur": f"{e.__class__.__name__}: {e}"}, 500)
                return
            if self.path.startswith("/api/reglages"):
                try:
                    self._json(enregistrer_reglages(corps))
                except (ValueError, TypeError) as e:
                    self._json({"erreur": str(e)}, 400)
                except Exception as e:
                    self._json({"erreur": f"{e.__class__.__name__}: {e}"}, 500)
                return
            if self.path.startswith("/api/plan-apercu") or self.path.startswith("/api/plan-creer"):
                try:
                    fn = apercu_plan if self.path.startswith("/api/plan-apercu") else creer_plan_genere
                    self._json(fn(corps.get("reponses") or {}))
                except (ValueError, TypeError, RuntimeError) as e:
                    self._json({"erreur": str(e)}, 400)
                except Exception as e:
                    self._json({"erreur": f"{e.__class__.__name__}: {e}"}, 500)
                return
            if self.path.startswith("/api/plan-archiver"):
                try:
                    self._json(archiver_plan(int(corps.get("plan_id")), bool(corps.get("archiver", True))))
                except (ValueError, TypeError, RuntimeError) as e:
                    self._json({"erreur": str(e)}, 400)
                except Exception as e:
                    self._json({"erreur": f"{e.__class__.__name__}: {e}"}, 500)
                return
            if self.path.startswith("/api/creer"):
                try:
                    self._json(creer_seance(corps.get("seance") or {}, bool(corps.get("confirmer"))))
                except (ValueError, RuntimeError) as e:
                    self._json({"erreur": str(e)}, 400)
                except Exception as e:
                    self._json({"erreur": f"{e.__class__.__name__}: {e}"}, 500)
                return
            if self.path.startswith("/api/synchroniser"):
                try:
                    r = lancer_synchro_arriere_plan()
                    r["version_api"] = VERSION_API
                    self._json(r)
                except Exception as e:
                    self._json({"erreur": f"{e.__class__.__name__}: {e}"}, 500)
                return
            if self.path.startswith("/api/injecter"):
                try:
                    self._json(injecter_semaine(int(corps.get("plan_id")), int(corps.get("semaine")), bool(corps.get("confirmer"))))
                except (ValueError, TypeError, RuntimeError) as e:
                    self._json({"erreur": str(e)}, 400)
                except Exception as e:
                    self._json({"erreur": f"{e.__class__.__name__}: {e}"}, 500)
                return
            if self.path.startswith("/api/programmer"):
                try:
                    r = programmer_seance(corps.get("id", ""), corps.get("reglages") or {}, corps.get("date", ""),
                                          bool(corps.get("confirmer")))
                    r["version_api"] = VERSION_API
                    self._json(r)
                except (ValueError, RuntimeError) as e:
                    self._json({"erreur": str(e)}, 400)
                except Exception as e:
                    self._json({"erreur": f"{e.__class__.__name__}: {e}"}, 500)
                return
            self._json({"erreur": "inconnu"}, 404)

        def do_GET(self) -> None:  # noqa: N802
            if not self._hote_ok():
                return
            anciennes = {"/seances.html": "/plans.html#bibliotheque", "/nutrition.html": "/sante.html#nutrition", "/talk.html": "/"}
            if self.path.split("?")[0] in anciennes:  # pages fusionnées ou retirées en v0.9
                self.send_response(301)
                self.send_header("Location", anciennes[self.path.split("?")[0]])
                self.end_headers()
                return
            if self.path == "/favicon.ico":  # icône déclarée en ligne dans les pages
                self.send_response(204)
                self.end_headers()
                return
            if self.path.startswith("/api/sortie"):
                from urllib.parse import parse_qs, urlparse
                aid = (parse_qs(urlparse(self.path).query).get("id") or [""])[0]
                try:
                    d = donnees_sortie(aid)
                    self._json(d, 404 if "erreur" in d else 200)
                except Exception as e:
                    self._json({"erreur": f"{e.__class__.__name__}: {e}"}, 500)
                return
            if self.path.startswith("/api/analyse"):
                from urllib.parse import parse_qs, urlparse
                nom = (parse_qs(urlparse(self.path).query).get("nom") or [""])[0]
                try:
                    self._json(donnees_analyse(nom))
                except ValueError as e:
                    self._json({"erreur": str(e)}, 400)
                except Exception as e:
                    self._json({"erreur": f"{e.__class__.__name__}: {e}"}, 500)
                return
            if self.path.startswith("/api/explorer"):
                from urllib.parse import parse_qs, urlparse
                q = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
                try:
                    self._json(donnees_explorer(q))
                except ValueError as e:
                    self._json({"erreur": str(e)}, 400)
                except Exception as e:
                    self._json({"erreur": f"{e.__class__.__name__}: {e}"}, 500)
                return
            for route, fn in (("/api/halloffame", donnees_hall_of_fame), ("/api/coach", coach_etat), ("/api/sync-etat", etat_synchro_courante), ("/api/plan-constructeur", defauts_constructeur), ("/api/reglages", reglages_etat), ("/api/plans", donnees_plans), ("/api/sante", donnees_sante), ("/api/nutrition", donnees_nutrition), ("/api/corps", donnees_corps), ("/api/predictions", donnees_predictions)):
                if self.path.startswith(route):
                    try:
                        self._json(fn())
                    except Exception as e:
                        self._json({"erreur": f"{e.__class__.__name__}: {e}"}, 500)
                    return
            if self.path.startswith("/api/seances"):
                try:
                    self._json(donnees_seances())
                except Exception as e:
                    self._json({"erreur": f"{e.__class__.__name__}: {e}"}, 500)
                return
            if self.path.startswith("/api/accueil"):
                try:
                    self._json(donnees_accueil())
                except Exception as e:  # l'erreur s'affiche dans la page, pas de crash serveur
                    self._json({"erreur": f"{e.__class__.__name__}: {e}"}, 500)
                return
            super().do_GET()

    try:
        serveur = ThreadingHTTPServer(("127.0.0.1", port), Gestionnaire)  # localhost uniquement
    except OSError as e:
        sys.exit(f"Le port {port} est déjà utilisé (le cockpit tourne peut-être déjà dans un autre Terminal : ouvre http://localhost:{port}).\n"
                 f"Sinon, choisis un autre port : python cockpit.py serve --port {port + 1}  ({e.strerror or e})")
    print(f"Cockpit Running : http://localhost:{port}  (Ctrl+C pour arrêter)")
    try:
        serveur.serve_forever()
    except KeyboardInterrupt:
        print("\nArrêt.")


# ---------------------------------------------------------------------------
def replanifier_cli(sid: int, date_s: str, motif: str) -> int:
    init_db(bavard=False)
    r = replanifier_seance(sid, date_s, False)
    print(f"« {r['titre']} » : du {r['ancienne']} au {r['nouvelle']}" + (" (aussi dans ton calendrier Garmin)" if r["dans_garmin"] else ""))
    for a in r["garde_fous"]:
        print(f"  [{a['niveau']}] {a['texte']}")
    if any(a["niveau"] == "bloquant" for a in r["garde_fous"]):
        return 1
    if input("Confirmer ? (o/N) ").strip().lower() not in ("o", "oui"):
        print("Rien n'a été modifié.")
        return 0
    r = replanifier_seance(sid, date_s, True, motif)
    g = r.get("garmin")
    print("Fait." + ("" if not g else " Garmin : " + ("entrée déplacée" if g["mode"] == "deplacee" else "reprogrammée")
                    + (", vérifiée dans le calendrier" if g["verifiee"] else ", NON retrouvée dans le calendrier : vérifie dans Garmin Connect")
                    + (", poussée sur la montre" if g["poussee"] else "")))
    return 0


# ---------------------------------------------------------------------------
# PAQUET POUR D'AUTRES COUREURS : une archive sans aucune donnée personnelle
# ---------------------------------------------------------------------------
# Les mots interdits sont coupés en morceaux ici même pour que ce code ne se déclenche pas lui-même.
PAQUET_SUBSTITUTIONS = (
    ('WITHINGS_REDIRECT = "https://cockpit-running-mobile.' + 'vercel' + '.app/withings"   # déclarée dans l\'application Withings',
     'WITHINGS_REDIRECT = ""   # à renseigner si tu crées ta propre application Withings (developer.withings.com)'),
    ('Path("~/' + 'ade' + 'o-root-ca.pem")', 'Path("~/proxy-root-ca.pem")'),
    ("FCMAX = 2" + "05       # valeur par défaut", "FCMAX = 190       # valeur par défaut"),
    ("VMA_KMH = 16" + ".7    # valeur par défaut", "VMA_KMH = 15.0    # valeur par défaut"),
    ("CIBLE_HEBDO_KM = 55" + ".0  # valeur par défaut", "CIBLE_HEBDO_KM = 40.0  # valeur par défaut"),
)
# exemples de la page guide (courses, chronos) : remplacés par des exemples fictifs dans le paquet
PAQUET_REMPLACEMENTS_TEXTE = (
    ("85 % de 16" + ",7 km/h<br>→ 84-86 % = 4'11 – 4'17 /km", "85 % de 15,0 km/h<br>→ 84-86 % = 4'39 – 4'46 /km"),
    ("yann" + "ick", "athlete"),
    ("Valen" + "ce", "Nantes"), ("Marathon de Li" + "lle", "Marathon de Rennes"), ("Li" + "lle", "Rennes"), ("Tourco" + "ing", "Orléans"),
    ("Rou" + "baix", "Amiens"), ("Sec" + "lin", "Nancy"),
    ("3h2" + "7'54", "3h41'12"), ("3h2" + "7'00", "3h40'05"), ("3h2" + "5'30", "3h38'30"),
    ("1h3" + "8'01", "1h49'20"), ("1h4" + "1'53", "1h52'40"), ("1h3" + "8'57", "1h50'10"), ("1h4" + "0'28", "1h51'30"),
    # guide.html : exemples tirés de données réelles, remplacés par des valeurs fictives
    ('10' + ' k' + 'm ' + '· ' + 'so' + 'us' + ' 4' + "3'", "10 km · sous 50'"),
    ('10' + ' k' + 'm ' + '· ' + '13' + '/1' + '2/' + '20' + '26', '10 km · 12/04/2026'),
    ('Se' + 'mi' + ' ·' + ' 1' + 'h3' + '3', 'Semi · 1h50'),
    ('Se' + 'mi' + ' ·' + ' 0' + '1/' + '03' + '/2' + '02' + '6', 'Semi · 15/03/2026'),
    ('Se' + 'mi' + ' ·' + ' 1' + '4/' + '02' + '/2' + '02' + '7', 'Semi · 28/02/2027'),
    ('Se' + 'ui' + 'l ' + '3×' + '2 ' + 'km' + ' ·' + ' 1' + '4/' + '11', 'Seuil 3×2 km · 12/11'),
    ('à ' + "4'" + '16' + ', ' + "4'" + '15' + ' e' + 't ' + "4'" + '14' + ' p' + 'ou' + 'r ' + 'un' + 'e ' + 'ci' + 'bl' + 'e ' + 'à ' + "4'" + '11' + '-4' + "'1" + '7', "à 4'46, 4'45 et 4'44 pour une cible à 4'39-4'46"),
    ('8 ' + '× ' + '1 ' + 'km' + ' (' + "4'" + '19' + '/k' + 'm)', "8 × 1 km (4'48/km)"),
    ('<t' + 'd>' + '6<' + '/t' + 'd>' + '<t' + 'd ' + 'cl' + 'as' + 's=' + '"n' + '">' + "4'" + '18' + '</' + 'td' + '>', '<td>6</td><td class="n">4\'47</td>'),
    ('<t' + 'd>' + '7<' + '/t' + 'd>' + '<t' + 'd ' + 'cl' + 'as' + 's=' + '"n' + '">' + "4'" + '21' + '</' + 'td' + '>', '<td>7</td><td class="n">4\'51</td>'),
    ('<t' + 'd>' + '8<' + '/t' + 'd>' + '<t' + 'd ' + 'cl' + 'as' + 's=' + '"n' + '">' + "4'" + '16' + '</' + 'td' + '>', '<td>8</td><td class="n">4\'45</td>'),
    ('à ' + "3'" + '33' + '-3' + "'3" + '8/' + 'km', "à 3'58-4'02/km"),
    ("3'" + '38' + '-3' + "'4" + '2 ' + '/k' + 'm ' + '(9' + '8 ' + '% ' + 'VM' + 'A)', "4'02-4'07 /km (98 % VMA)"),
    ('fo' + 'nt' + '-s' + 'iz' + 'e:' + '18' + 'px' + '">' + '48' + '9<', 'font-size:18px">310<'),
    ('fo' + 'nt' + '-s' + 'iz' + 'e:' + '18' + 'px' + '">' + '2 ' + '11' + '2<', 'font-size:18px">1 450<'),
    ('fo' + 'nt' + '-s' + 'iz' + 'e:' + '18' + 'px' + '">' + '8 ' + '86' + '5<', 'font-size:18px">6 200<'),
    ('<r' + 'ec' + 't ' + 'x=' + '"5' + '0"' + ' y' + '="' + '58' + '" ' + 'wi' + 'dt' + 'h=' + '"4' + '4"' + ' h' + 'ei' + 'gh' + 't=' + '"2' + '2"' + ' r' + 'x=' + '"2' + '"/' + '><' + 're' + 'ct' + ' x' + '="' + '13' + '0"' + ' y' + '="' + '44' + '" ' + 'wi' + 'dt' + 'h=' + '"4' + '4"' + ' h' + 'ei' + 'gh' + 't=' + '"3' + '6"' + ' r' + 'x=' + '"2' + '"/' + '><' + 're' + 'ct' + ' x' + '="' + '21' + '0"' + ' y' + '="' + '12' + '" ' + 'wi' + 'dt' + 'h=' + '"4' + '4"' + ' h' + 'ei' + 'gh' + 't=' + '"6' + '8"' + ' r' + 'x=' + '"2' + '"/' + '>', '<rect x="50" y="67" width="44" height="13" rx="2"/><rect x="130" y="56" width="44" height="24" rx="2"/><rect x="210" y="39" width="44" height="41" rx="2"/>'),
    ('<t' + 'ex' + 't ' + 'x=' + '"7' + '2"' + ' y' + '="' + '53' + '">' + '39' + '6<' + '/t' + 'ex' + 't>' + '<t' + 'ex' + 't ' + 'x=' + '"1' + '52' + '" ' + 'y=' + '"3' + '9"' + '>6' + '45' + '</' + 'te' + 'xt' + '><' + 'te' + 'xt' + ' x' + '="' + '23' + '2"' + ' y' + '="' + '8"' + '>1' + ' 0' + '72' + '</' + 'te' + 'xt' + '>', '<text x="72" y="62">210</text><text x="152" y="51">380</text><text x="232" y="34">640</text>'),
    ('cl' + 'as' + 's=' + '"f' + 'or' + 't"' + '>B' + 'er' + 'li' + 'n<', 'class="fort">Madrid<'),
    ('cl' + 'as' + 's=' + '"f' + 'or' + 't"' + '>M' + 'il' + 'an' + '<', 'class="fort">Lisbonne<'),
    ('">' + '4h' + '07' + '<', '">4h25<'),
    ('">' + '3h' + '38' + '<', '">3h45<'),
    ('cl' + 'as' + 's=' + '"f' + 'or' + 't"' + '>F' + 'le' + 'ur' + 'ba' + 'ix' + '<', 'class="fort">Angers<'),
    ('cl' + 'as' + 's=' + '"f' + 'or' + 't"' + '>P' + 'ha' + 'le' + 'mp' + 'in' + '<', 'class="fort">Tours<'),
    ('fl' + 'ex' + ':n' + 'on' + 'e"' + '>1' + '9/' + '09' + '</' + 'di' + 'v>', 'flex:none">12/03</div>'),
    ('fl' + 'ex' + ':n' + 'on' + 'e"' + '>1' + '9/' + '04' + '</' + 'di' + 'v>', 'flex:none">07/06</div>'),
    ('<b' + '>L' + 'um' + 'ba' + 'go' + '</' + 'b>', '<b>Contracture du mollet</b>'),
    ('An' + 'ti' + '-i' + 'nf' + 'la' + 'mm' + 'at' + 'oi' + 're' + ' +' + ' p' + 'ar' + 'ac' + 'ét' + 'am' + 'ol' + ' 3' + ' j' + 'ou' + 'rs' + ', ' + 'ch' + 'al' + 'eu' + 'r.' + ' R' + 'ep' + 'ri' + 'se' + ' J' + '+2' + ', ' + 'ré' + 'so' + 'lu' + ' J' + '+4' + '.', 'Repos 3 jours, glace, étirements. Reprise J+2, résolu J+4.'),
    ('<b' + '>I' + 'rr' + 'it' + 'at' + 'io' + 'n ' + 'fé' + 'mo' + 'ro' + '-p' + 'at' + 'el' + 'la' + 'ir' + 'e<' + '/b' + '>', '<b>Périostite tibiale</b>'),
    ('Re' + 'nf' + 'o ' + 'du' + ' v' + 'as' + 'te' + ' i' + 'nt' + 'er' + 'ne' + ' 4' + ' s' + 'em' + 'ai' + 'ne' + 's,' + ' f' + 'oo' + 'ti' + 'ng' + 's ' + 'pl' + 'af' + 'on' + 'né' + 's ' + 'à ' + '8 ' + 'km' + '.', 'Renfo du tibial 4 semaines, footings plafonnés à 8 km.'),
    ('<b' + '>T' + 'en' + 'di' + 'no' + 'pa' + 'th' + 'ie' + ' d' + "'A" + 'ch' + 'il' + 'le' + '</' + 'b>', '<b>Syndrome de la bandelette ilio-tibiale</b>'),
    ('fl' + 'ex' + ':n' + 'on' + 'e"' + '>m' + 'i-' + '20' + '26' + '</' + 'di' + 'v>', 'flex:none">début 2026</div>'),
    ('km' + ' =' + ' [' + '14' + '9,' + ' 1' + '00' + '1,' + ' 1' + '77' + '4,' + ' 2' + '79' + '9,' + ' 2' + '90' + '0,' + ' 2' + '35' + '5]' + ', ' + 'ra' + 'p ' + '= ' + '[0' + ', ' + '0,' + ' 1' + '60' + ', ' + '39' + '6,' + ' 6' + '45' + ', ' + '10' + '72' + ']', 'km = [120, 800, 1500, 2300, 2600, 2100], rap = [0, 0, 120, 210, 380, 640]'),
    ('["' + '20' + '24' + '",' + ' "' + '39' + '6"' + '],' + ' [' + '"2' + '02' + '5"' + ', ' + '"6' + '45' + '"]' + ', ' + '["' + '20' + '26' + '",' + ' "' + '1 ' + '07' + '2"' + ']', '["2024", "210"], ["2025", "380"], ["2026", "640"]'),
    ('/ ' + '10' + '72' + ')', '/ 640)'),
)
PAQUET_INTERDITS = re.compile("|".join(("Yann" + "ick", "trab" + "old", "2001" + "1472", "cockpit-running-mobile" + ".vercel", "AD" + "EO", "ad" + "eo-root",
                                        "Valen" + "ce", "Li" + "lle", "Tourco" + "ing", "Rou" + "baix", "Sec" + "lin", r"\bGa" + r"nd\b", "3h2" + "7", "3h2" + "5'", "1h3" + "8'", "1h4" + "1'", "1h4" + "0'2")), re.I)

PAQUET_INTERDITS_PLUS = (
    ('13' + '/1' + '2/' + '20' + '26'),
    ('so' + 'us' + ' 4' + "3'"),
    ('01' + '/0' + '3/' + '20' + '26'),
    ('14' + '/0' + '2/' + '20' + '27'),
    ('Fl' + 'eu' + 'rb' + 'ai' + 'x'),
    ('Ph' + 'al' + 'em' + 'pi' + 'n'),
    ('Lu' + 'mb' + 'ag' + 'o'),
    ('fé' + 'mo' + 'ro' + '-p' + 'at' + 'el' + 'la' + 'ir' + 'e<'),
    ('Te' + 'nd' + 'in' + 'op' + 'at' + 'hi' + 'e ' + "d'" + 'Ac' + 'hi' + 'll' + 'e<'),
    ('4h' + '07'),
    ('Mi' + 'la' + 'n'),
    ('km' + ' =' + ' [' + '14' + '9'),
    ('>4' + '89' + '<'),
    ('>3' + '96' + '<'),
    ('>6' + '45' + '<'),
    ('[0' + ', ' + '0,' + ' 1' + '60'),
    ('/ ' + '10' + '72'),
    ('19' + '/0' + '9<' + '/d' + 'iv' + '>'),
    ('19' + '/0' + '4<' + '/d' + 'iv' + '>'),
    ("3'" + '33' + '-3' + "'3" + '8'),
    ("4'" + '16' + ', ' + "4'" + '15'),
)
PAQUET_INTERDITS = re.compile(PAQUET_INTERDITS.pattern + "|" + "|".join(re.escape(s) for s in PAQUET_INTERDITS_PLUS), re.I)


def paquet(destination: Path | None = None) -> Path:
    """Construit dist/cockpit-running-amis-AAAA-MM-JJ.zip : code, pages, tests et mode d'emploi. Jamais data/, plans/, séances ni
    jetons. Le build échoue si un mot personnel reste dans un fichier (voir PAQUET_INTERDITS)."""
    manquants = [n for n in ("cockpit.py", "static", "README_AMIS.md") if not (RACINE / n).exists()]
    if manquants:
        raise RuntimeError(f"fichiers absents du dossier du projet : {', '.join(manquants)}")
    code = (RACINE / "cockpit.py").read_text(encoding="utf-8")
    for avant, apres in PAQUET_SUBSTITUTIONS:
        if code.count(avant) != 1:
            raise RuntimeError(f"le code a changé : substitution introuvable ({avant[:50]}...). Mets PAQUET_SUBSTITUTIONS à jour.")
        code = code.replace(avant, apres)
    for avant, apres in PAQUET_REMPLACEMENTS_TEXTE:
        code = code.replace(avant, apres)
    fichiers: dict[str, bytes] = {"cockpit.py": code.encode("utf-8"),
                                  "README.md": (RACINE / "README_AMIS.md").read_bytes(),
                                  ".gitignore": b"data/\n*.db\n.venv/\n__pycache__/\n*.pyc\n.DS_Store\n*.log\ndist/\n"}
    for dossier in ("static", "tests"):
        base = RACINE / dossier
        if base.is_dir():
            for f in sorted(base.rglob("*")):
                if f.is_file() and "__pycache__" not in f.parts:
                    donnees = f.read_bytes()
                    if f.suffix in (".html", ".js", ".py"):
                        txt = donnees.decode("utf-8")
                        for avant, apres in PAQUET_REMPLACEMENTS_TEXTE:
                            txt = txt.replace(avant, apres)
                        txt = re.sub(r"<!--paquet:debut-->.*?<!--paquet:fin-->", "", txt, flags=re.S)
                        donnees = txt.encode("utf-8")
                    fichiers[f.relative_to(RACINE).as_posix()] = donnees
    trouves = []
    for nom, contenu in fichiers.items():
        if nom.endswith((".png", ".ico")):
            continue
        for m in PAQUET_INTERDITS.finditer(contenu.decode("utf-8", errors="ignore")):
            trouves.append(f"{nom}: {m.group(0)}")
    if trouves:
        raise RuntimeError("mots personnels restants, paquet refusé : " + " ; ".join(trouves[:8]))
    sortie = destination or (RACINE / "dist" / f"cockpit-running-amis-{datetime.now().date().isoformat()}.zip")
    sortie.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(sortie, "w", zipfile.ZIP_DEFLATED) as z:
        for nom, contenu in fichiers.items():
            z.writestr(f"cockpit-running/{nom}", contenu)
    return sortie


def main() -> int:
    for flux in (sys.stdout, sys.stderr):
        try:
            flux.reconfigure(encoding="utf-8", errors="replace")   # Windows : la console n'est pas en UTF-8 par défaut
        except (AttributeError, ValueError):
            pass
    parser = argparse.ArgumentParser(description="Cockpit Running")
    sub = parser.add_subparsers(dest="commande", required=True)
    sub.add_parser("init", help="crée / migre la base SQLite")
    sub.add_parser("schema", help="affiche le schéma réel de la base")
    p = sub.add_parser("import-strava", help="importe l'archive Strava")
    p.add_argument("--zip", type=Path, default=None)
    p.add_argument("--limite", type=int, default=None, help="n premières activités (test)")
    p.add_argument("--force", action="store_true", help="réimporte les activités déjà en base")
    p.add_argument("--sans-points", action="store_true", help="résumés CSV seulement")
    p = sub.add_parser("garmin-check", help="diagnostic Garmin (lecture seule)")
    p.add_argument("--seances", action="store_true", help="définitions des dernières séances structurées")
    sub.add_parser("classer", help="recalcule le type de séance de toutes les courses")
    p = sub.add_parser("records", help="cherche tes records (1 km, 5 km, 10 km, semi, marathon) dans tes sorties et les propose au Hall of Fame (à valider dans la page)")
    p.add_argument("--depuis", help="réexamine les sorties depuis cette date (AAAA-MM-JJ)")
    p.add_argument("--simuler", action="store_true", help="affiche ce qui serait ajouté, sans rien écrire")
    p = sub.add_parser("charger-plan", help="charge / met à jour un plan par objectif (JSON)")
    p.add_argument("fichier", type=Path)
    sub.add_parser("charger-referentiel", help="charge santé et nutrition depuis data/referentiel/")
    p = sub.add_parser("envoyer", help="envoie une séance libre décrite dans un fichier JSON")
    p.add_argument("fichier", type=Path)
    sub.add_parser("mobile-lier", help="réglage unique : lie la page mobile à Vercel et vérifie la protection")
    sub.add_parser("mobile", help="régénère et publie la page mobile (lecture seule)")
    sub.add_parser("strava-connecter", help="réglage unique : autorise la lecture de tes sorties Strava")
    sub.add_parser("paquet", help="construit une archive à donner à un ami (code et pages, aucune donnée personnelle)")
    sub.add_parser("sauvegarder", help="sauvegarde immédiate (base, jetons, référentiel) dans ~/Sauvegardes/cockpit-running")
    sub.add_parser("withings-connecter", help="réglage unique : autorise la lecture de tes pesées Withings, puis importe l'historique")
    p = sub.add_parser("withings", help="synchronise les pesées Withings")
    p.add_argument("--complet", action="store_true", help="réimporte tout l'historique")
    p = sub.add_parser("ressentis", help="rattrape l'effort et la forme ressentis Garmin sur l'historique")
    p.add_argument("--depuis", default="2023-01-01")
    p.add_argument("--max-details", type=int, default=300, help="appels détail max par lancement")
    p = sub.add_parser("capteurs", help="rattrape le capteur de FC (brassard ou poignet) déclaré par Garmin sur l'historique")
    p.add_argument("--depuis", default="2026-10-01")
    p.add_argument("--max-details", type=int, default=120, help="appels détail max par lancement")
    p = sub.add_parser("usage", help="rapport d'usage du cockpit (pages, temps, clics)")
    p.add_argument("--jours", type=int, default=14)
    p = sub.add_parser("replanifier", help="change la date d'une séance prévue (et dans Garmin si elle y est)")
    p.add_argument("id", type=int, help="id de la séance (table seances_prevues)")
    p.add_argument("date", help="nouvelle date AAAA-MM-JJ")
    p.add_argument("--motif", default="")
    p = sub.add_parser("serve", help="interface locale")
    p.add_argument("--port", type=int, default=8000)
    p = sub.add_parser("relire-laps", help="relit les laps depuis les .fit Strava (sans réseau)")
    p.add_argument("--zip", type=Path, default=None)
    p = sub.add_parser("sync", help="synchro Garmin -> SQLite")
    p.add_argument("--depuis", default=None, help="AAAA-MM-JJ (défaut : dernière activité Garmin -2 j, ou 2023-01-01)")
    p.add_argument("--sante-depuis", default=None, help="AAAA-MM-JJ (défaut : dernière nuit -2 j, ou 180 j)")
    p.add_argument("--silencieux", action="store_true", help="non interactif (tâche planifiée)")
    p.add_argument("--sans-points", action="store_true")
    p.add_argument("--max-telechargements", type=int, default=150)
    args = parser.parse_args()
    if args.commande == "init":
        init_db()
    elif args.commande == "schema":
        afficher_schema()
    elif args.commande == "import-strava":
        importer_strava(args.zip, args.limite, args.force, args.sans_points)
    elif args.commande == "garmin-check":
        garmin_check_seances() if args.seances else garmin_check()
    elif args.commande == "charger-plan":
        charger_plan(args.fichier)
    elif args.commande == "charger-referentiel":
        charger_referentiel()
    elif args.commande == "envoyer":
        return envoyer_fichier(args.fichier)
    elif args.commande == "classer":
        init_db(bavard=False)
        with connecter() as conn:
            print(f"Type de séance calculé pour {classer_activites(conn)} activités.")
    elif args.commande == "records":
        init_db(bavard=False)
        with connecter() as conn:
            res = detecter_records(conn, args.depuis, args.simuler)
        for rp in res:
            print(("[simulation] " if args.simuler else "") + "Record à valider : " + rp["libelle"])
        print("Aucun nouveau record." if not res else ("Rien n'a été écrit." if args.simuler else f"{len(res)} record(s) à valider dans le Hall of Fame."))
    elif args.commande == "ressentis":
        return recuperer_ressentis(args.depuis, args.max_details)
    elif args.commande == "capteurs":
        return recuperer_capteurs(args.depuis, args.max_details)
    elif args.commande == "usage":
        rapport_usage(args.jours)
    elif args.commande == "replanifier":
        return replanifier_cli(args.id, args.date, args.motif)
    elif args.commande == "serve":
        servir(args.port)
    elif args.commande == "relire-laps":
        relire_laps(args.zip)
    elif args.commande == "mobile-lier":
        return lier_mobile()
    elif args.commande == "mobile":
        return publier_mobile(silencieux=False)
    elif args.commande == "strava-connecter":
        return connecter_strava()
    elif args.commande == "paquet":
        try:
            print(f"Paquet prêt : {paquet()}")
        except RuntimeError as e:
            print(f"Échec : {e}", file=sys.stderr)
            return 1
    elif args.commande == "sauvegarder":
        return sauvegarder(silencieux=False, forcer=True)
    elif args.commande == "withings-connecter":
        return connecter_withings()
    elif args.commande == "withings":
        return synchroniser_withings(silencieux=False, complet=args.complet)
    elif args.commande == "sync":
        code = synchroniser_garmin(args.depuis, args.sante_depuis, args.silencieux, args.sans_points,
                                   args.max_telechargements)
        synchroniser_strava(args.silencieux)  # complément, quel que soit le résultat Garmin
        synchroniser_withings(args.silencieux)  # balance, facultatif, ne bloque jamais
        entretien(args.silencieux)              # doublons + sauvegarde du jour hors du dossier du projet
        publier_mobile(args.silencieux)       # photo en lecture seule pour le téléphone
        return code
    return 0


if __name__ == "__main__":
    sys.exit(main())
