# Cockpit Running

Un cockpit d'entraînement qui tourne sur ton ordinateur (Mac ou Windows) : tes sorties Garmin et Strava, tes plans, tes séances envoyées sur ta montre. Tes données restent chez toi : base SQLite locale. Le cockpit ne contacte que Garmin (et Strava ou Withings si tu les connectes toi-même). Seule la page Guide charge ses polices depuis Internet.

Ce que tu peux faire :
- **Construire un plan** pour n'importe quelle course (5 km, 10 km, semi, marathon ou une autre distance) : tu réponds à quelques questions, le cockpit calcule les semaines, les volumes, les séances et les allures. Le plan se construit à rebours depuis le jour de la course. Aucune IA nécessaire.
- **Créer des séances** et les envoyer dans ton calendrier Garmin.
- **Suivre tes sorties** : détail, zones, records, comparaison au plan.
- **Noter ta santé et ta nutrition** : pépins, produits, protocoles de course, directement dans l'application.
- **Archiver** tes plans terminés avec leur résultat.

Le coach IA conversationnel est une option : il demande Claude Code installé et connecté sur ton ordinateur (non testé sous Windows). Sans lui, sa carte disparaît de l'Accueil et tout le reste fonctionne.

Au départ, le cockpit est **vide** : l'historique, les volumes et les records n'apparaissent qu'après l'import de ton archive Strava et la connexion de ta montre Garmin. Le Hall of Fame (tes courses) est vide au départ.

## Avant de commencer : ce qu'il te faut

1. **Python 3.12 ou plus récent.** Télécharge-le sur python.org et lance l'installeur. **Sur Windows, coche « Add python.exe to PATH »** avant d'installer.
2. **Ton compte Garmin Connect** (e-mail et mot de passe), avec la double authentification si tu l'as activée.
3. **Ton archive Strava.** Demande-la maintenant, le mail peut mettre du temps à arriver. **Mets d'abord la langue de ton compte Strava sur Français** : l'import ne lit que les archives en français. Puis sur strava.com : Paramètres, Mon compte, Télécharger ou supprimer votre compte, Demander une archive.

## Installation (une seule fois)

**1. Dézippe** le fichier reçu (clic droit, « Tout extraire » sur Windows). Tu obtiens un dossier `cockpit-running`.

**2. Ouvre un terminal dans ce dossier.**
- Mac : ouvre Terminal, tape `cd ` (avec un espace), glisse le dossier `cockpit-running` dans la fenêtre, puis Entrée.
- Windows : ouvre le dossier `cockpit-running` dans l'Explorateur, clique dans la barre d'adresse, tape `powershell` et valide.

**3. Vérifie ta version de Python.**
- Mac : `python3 --version`
- Windows : `py --version`

Il doit afficher 3.12 ou plus. Sinon, installe Python depuis python.org, **ferme et rouvre le terminal**, et recommence l'étape 2.

**4. Installe.**

**Mac**

```
python3 -m venv .venv
source .venv/bin/activate
pip install garminconnect curl_cffi fitdecode requests tzdata
python cockpit.py init
```

**Windows (PowerShell)**

```
py -m venv .venv
.venv\Scripts\Activate.ps1
pip install garminconnect curl_cffi fitdecode requests tzdata
python cockpit.py init
```

Si PowerShell refuse d'activer l'environnement (« l'exécution de scripts est désactivée »), tu peux ne pas l'activer : remplace simplement `python` par `.venv\Scripts\python` dans toutes les commandes (par exemple `.venv\Scripts\python cockpit.py init`). Si `python` n'est pas reconnu sous Windows, écris `py` à la place.

La dernière commande doit afficher « Base prête ». Si une ligne affiche une erreur, copie-la telle quelle et envoie-la à celui qui t'a donné le cockpit.

## Lancer le cockpit (à chaque fois)

1. Ouvre un terminal dans le dossier `cockpit-running` (étape 2 ci-dessus).
2. Active l'environnement : `source .venv/bin/activate` (Mac) ou `.venv\Scripts\Activate.ps1` (Windows).
3. Lance le serveur :

```
python cockpit.py serve
```

4. Ouvre http://localhost:8000 dans ton navigateur.

**Laisse la fenêtre du terminal ouverte** tant que tu utilises le cockpit : c'est elle qui fait tourner le serveur. Pour l'arrêter : `Ctrl` + `C` dans cette fenêtre. Pour le relancer le lendemain, reprends les étapes 1 à 4.

Si le terminal affiche une erreur « Address already in use » (ou une erreur de port), le cockpit tourne déjà dans une autre fenêtre (ouvre http://localhost:8000), ou un autre programme utilise ce port. Dans ce cas : `python cockpit.py serve --port 8001`, puis ouvre http://localhost:8001.

Au premier lancement, un bandeau orange te mène à **Réglages**.

## Premiers pas

1. **Réglages** : prénom, âge, VMA, fréquence cardiaque max, volume habituel, et un texte libre sur toi (objectifs, blessures, contraintes).
2. **Importer ton historique Strava** : dépose le `.zip` reçu par mail, sans le dézipper, dans `data/import/strava/` (crée le dossier s'il n'existe pas), puis lance `python cockpit.py import-strava`.
3. **Connecter Garmin** : lance `python cockpit.py sync`. Le terminal te demande ton e-mail et ton mot de passe Garmin (le mot de passe ne s'affiche pas quand tu le tapes), puis le code de double authentification. Ils ne sont envoyés qu'à Garmin. La session est gardée sur ton ordinateur (dossier `.garminconnect` dans ton dossier personnel). Lance ensuite `python cockpit.py classer` pour que chaque sortie soit rangée (EF, seuil, VMA, sortie longue, course).
4. **Constructeur de plan** : course, date (choisie dans un calendrier), durée du plan en semaines, niveau, volume actuel, nombre de séances. Prévisualise, puis crée. Le plan démarre le lundi qui te donne la durée voulue ; si tu demandes plus de semaines qu'il n'en reste, le cockpit te prévient et raccourcit.
5. **Santé · Nutrition** : ajoute tes pépins passés, tes produits et tes protocoles avec les boutons « + Ajouter ».
6. Sur l'Accueil, dans le **Plan actif**, **Injecter la semaine** envoie les séances de la semaine dans ton calendrier Garmin, après un aperçu et une confirmation.

Le guide complet est dans la page `/guide.html` du cockpit.

## Ce qui n'est pas inclus

- **Withings** (balance) : il faut créer ton application sur developer.withings.com. L'onglet Biométrie reste vide sans elle.
- **Page mobile** (Vercel) : non fournie. Ignore les messages qui en parlent.
- **Synchro automatique du matin** : non fournie. Clique sur ⟳ Synchroniser sur l'Accueil, ou lance `python cockpit.py sync`.

## Bon à savoir

- Le plan généré est une trame, pas une vérité. Il ne regarde ni ton sommeil ni ta forme du jour : ajuste avec le bouton Replanifier quand ta semaine change.
- Si tu ne connais pas ta VMA, donne un chrono récent au constructeur : il l'estime avec prudence. Fais un vrai test de VMA dès que possible.
- Une alerte orange sur un objectif trop ambitieux ou une préparation trop courte est à prendre au sérieux.
- Vérifier l'installation : `python tests/test_cockpit.py` (utilise une base temporaire, ne touche pas à tes données). Le dernier message doit indiquer que tous les tests passent.
- Sauvegarde : `python cockpit.py sauvegarder` (le dossier `Sauvegardes/cockpit-running` est créé dans ton dossier personnel).
- Le cockpit a été écrit et testé sur Mac. Sous Windows, signale ce qui ne marche pas : copie le message exact du terminal et dis à quelle étape tu étais.
