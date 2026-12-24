"""Objectif de course, garde-fous et construction des séances Garmin. Aucun appel réseau ici."""

import json
import os
import re
import threading
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal, get_args
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

DISTANCES = {"5k": ("5 km", 5000.0), "10k": ("10 km", 10000.0),
             "semi": ("Semi-marathon", 21097.5), "marathon": ("Marathon", 42195.0)}
JOURS = ("lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche")
PREFIXE = "Claude - "
HORIZON = 14  # jours : au-delà, les performances auront changé
RETOUR = 30  # jours : ancienneté maximale d'une activité saisie à la main
_verrou = threading.RLock()


class Refus(Exception):
    """Demande hors des limites. Le message est destiné à l'utilisateur."""


# ---------- Fichiers ----------

def lire(f: Path, defaut: Any) -> Any:
    try:
        return json.loads(f.read_text())
    except (FileNotFoundError, ValueError):
        return defaut


def ecrire(f: Path, valeur: Any) -> None:
    tmp = f.with_suffix(".tmp")
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as h:
        json.dump(valeur, h, ensure_ascii=False)
    tmp.replace(f)


# ---------- Durées et allures ----------

def en_secondes(texte: str) -> int:
    """« 44:00 », « 1:45:00 » ou « 4:24 » en secondes."""
    if not re.fullmatch(r"\d{1,2}(:[0-5]\d){1,2}", texte.strip()):
        raise Refus("Temps attendu sous la forme 44:00 ou 1:45:00.")
    s = 0
    for p in texte.strip().split(":"):
        s = s * 60 + int(p)
    return s


def en_texte(s: float) -> str:
    s = round(s)
    h, m, r = s // 3600, s % 3600 // 60, s % 60
    return f"{h}:{m:02d}:{r:02d}" if h else f"{m}:{r:02d}"


# ---------- Objectif ----------

def valider_objectif(f: dict[str, Any], jours: list[str], auj: date) -> dict[str, Any]:
    if f.get("distance") not in DISTANCES:
        raise Refus("Choisis une distance.")
    nom, metres = DISTANCES[f["distance"]]
    temps = en_secondes(str(f.get("temps") or ""))
    if not 150 <= temps / metres * 1000 <= 720:
        raise Refus(f"{en_texte(temps)} ne correspond pas à un {nom}. Pour une heure ou plus, écris 1:45:00.")
    if f.get("date"):
        try:
            fin = date.fromisoformat(str(f["date"]))
        except ValueError:
            raise Refus("Date de course invalide.") from None
    else:
        try:
            semaines = int(str(f.get("semaines") or ""))
        except ValueError:
            raise Refus("Indique une durée en semaines ou une date de course.") from None
        if not 1 <= semaines <= 52:
            raise Refus("La durée doit être comprise entre 1 et 52 semaines.")
        fin = auj + timedelta(weeks=semaines)
    if not 7 <= (fin - auj).days <= 366:
        raise Refus("L'échéance doit être dans une semaine au moins et un an au plus.")
    try:
        n = int(str(f.get("seances") or ""))
        dispo = sorted({int(j) for j in jours})
        longue = int(f["longue"]) if str(f.get("longue") or "") else None
    except ValueError:
        raise Refus("Nombre de séances ou jours invalides.") from None
    if not 2 <= n <= 6:
        raise Refus("Choisis entre 2 et 6 séances par semaine.")
    if not dispo or any(j not in range(7) for j in dispo):
        raise Refus("Coche au moins un jour préféré.")
    if longue is not None and longue not in dispo:
        raise Refus("Le jour de la sortie longue doit faire partie des jours préférés.")
    return {"distance": f["distance"], "nom": nom, "metres": metres, "temps_s": temps, "temps": en_texte(temps),
            "allure": en_texte(temps / metres * 1000), "echeance": fin.isoformat(), "date_de_course": bool(f.get("date")),
            "seances_semaine": n, "jours": dispo, "jour_longue": longue,
            "notes": str(f.get("notes") or "").strip()[:400], "actif": True, "debut": auj.isoformat()}


def etat_objectif(o: dict[str, Any] | None, auj: date) -> str:
    if not o:
        return "aucun"
    if date.fromisoformat(o["echeance"]) < auj:
        return "terminé"
    return "actif" if o.get("actif") else "en pause"


# ---------- Sports ----------

Sport = Literal["course", "renforcement", "ski_alpin", "ski_de_fond", "ski_de_rando", "raquettes", "velo",
                "randonnee", "marche", "natation", "yoga", "autre"]
# Séance planifiée : Garmin n'a pas de type pour le ski, la marche ou la randonnée. Ils passent par « other ».
SPORT_SEANCE = {"course": (1, "running"), "velo": (2, "cycling"), "renforcement": (5, "strength_training")}
# Activité faite : les noms ont changé avec le temps chez Garmin. Le premier reconnu par le compte est utilisé.
SPORT_ACTIVITE = {
    "course": ("running",), "renforcement": ("strength_training",),
    "ski_alpin": ("resort_skiing", "resort_skiing_snowboarding_ws"),
    "ski_de_fond": ("cross_country_skiing_ws", "cross_country_skiing"),
    "ski_de_rando": ("backcountry_skiing", "backcountry_skiing_snowboarding_ws"),
    "raquettes": ("snow_shoe_ws", "snow_shoe"), "velo": ("cycling",), "randonnee": ("hiking",), "marche": ("walking",),
    "natation": ("lap_swimming", "swimming"), "yoga": ("yoga",), "autre": ("other",),
}


def type_activite(sport: str, connus: Any) -> str:
    """Nom Garmin du sport, vérifié dans la liste des types du compte."""
    cles = {x.get("typeKey") for x in connus if isinstance(x, dict)} if isinstance(connus, list) else set()
    for c in SPORT_ACTIVITE[sport]:
        if c in cles:
            return c
    raise Refus(f"Garmin ne reconnaît pas le type d'activité « {sport} ». Essaie « autre ».")


# ---------- Séances ----------

Allure = Annotated[str, Field(pattern=r"^\d{1,2}:[0-5]\d$", description="Allure en minutes:secondes par km, par exemple 4:24")]


class Etape(BaseModel, extra="forbid"):
    """Une étape. Donner duree_s OU distance_m ; sans les deux, l'étape finit à l'appui sur Lap."""

    type: Literal["echauffement", "effort", "recuperation", "retour_au_calme"]
    duree_s: Annotated[int, Field(ge=10, le=14400)] | None = None
    distance_m: Annotated[int, Field(ge=50, le=45000)] | None = None
    allure_rapide: Allure | None = None
    allure_lente: Allure | None = None
    fc_min: Annotated[int, Field(ge=80, le=210)] | None = None
    fc_max: Annotated[int, Field(ge=80, le=210)] | None = None


class Repetition(BaseModel, extra="forbid"):
    """Bloc répété. La dernière récupération est sautée par la montre."""

    type: Literal["repetition"]
    fois: Annotated[int, Field(ge=2, le=30)]
    etapes: Annotated[list[Etape], Field(min_length=1, max_length=6)]


Mouvement = Literal["squat", "squat_gobelet", "fente", "fente_marchee", "fente_bulgare", "montee_sur_marche",
                    "souleve_jambes_tendues", "souleve_roumain", "pont_fessier", "pont_une_jambe", "ouverture_hanche",
                    "mollets_debout", "mollets_une_jambe", "mollets_assis", "planche", "planche_laterale", "dead_bug",
                    "superman", "grimpeur", "crunch", "pompes", "tractions", "rowing_haltere"]
# Couples catégorie / exercice du catalogue Garmin
MOUVEMENTS = dict(zip(get_args(Mouvement), (
    ("SQUAT", "SQUAT"), ("SQUAT", "GOBLET_SQUAT"), ("LUNGE", "LUNGE"), ("LUNGE", "WALKING_LUNGE"),
    ("LUNGE", "DUMBBELL_BULGARIAN_SPLIT_SQUAT"), ("SQUAT", "STEP_UP"), ("DEADLIFT", "STRAIGHT_LEG_DEADLIFT"),
    ("DEADLIFT", "ROMANIAN_DEADLIFT"), ("HIP_RAISE", "HIP_RAISE"), ("HIP_RAISE", "SINGLE_LEG_HIP_RAISE"),
    ("HIP_RAISE", "CLAMS"), ("CALF_RAISE", "STANDING_CALF_RAISE"), ("CALF_RAISE", "SINGLE_LEG_STANDING_CALF_RAISE"),
    ("CALF_RAISE", "SEATED_CALF_RAISE"), ("PLANK", "PLANK"), ("PLANK", "SIDE_PLANK"), ("HIP_STABILITY", "DEAD_BUG"),
    ("HYPEREXTENSION", "SUPERMAN_FROM_FLOOR"), ("PLANK", "MOUNTAIN_CLIMBER"), ("CRUNCH", "CRUNCH"),
    ("PUSH_UP", "PUSH_UP"), ("PULL_UP", "PULL_UP"), ("ROW", "DUMBBELL_ROW")), strict=True))


class Exercice(BaseModel, extra="forbid"):
    """Exercice de renforcement, en séries. Donner reps OU duree_s. Seulement avec sport = renforcement."""

    type: Literal["exercice"]
    mouvement: Mouvement
    series: Annotated[int, Field(ge=1, le=10)]
    reps: Annotated[int, Field(ge=1, le=100)] | None = None
    duree_s: Annotated[int, Field(ge=5, le=600)] | None = None
    repos_s: Annotated[int, Field(ge=5, le=600)] = 60
    poids_kg: Annotated[float, Field(gt=0, le=300)] | None = None


TYPES = {"echauffement": (1, "warmup"), "retour_au_calme": (2, "cooldown"), "effort": (3, "interval"), "recuperation": (4, "recovery")}


def _etape(e: Etape, ordre: int, bloc: int | None) -> tuple[dict[str, Any], float]:
    if e.duree_s and e.distance_m:
        raise Refus("Une étape a une durée ou une distance, pas les deux.")
    if bool(e.allure_rapide) != bool(e.allure_lente) or bool(e.fc_min) != bool(e.fc_max):
        raise Refus("Donne les deux bornes de l'allure ou de la fréquence cardiaque.")
    if e.allure_rapide and e.fc_min:
        raise Refus("Une étape a une cible d'allure ou de fréquence cardiaque, pas les deux.")
    if e.type == "effort" and not (e.duree_s or e.distance_m):
        raise Refus("Un effort doit avoir une durée ou une distance.")
    tid, cle = TYPES[e.type]
    out: dict[str, Any] = {"type": "ExecutableStepDTO", "stepOrder": ordre, "childStepId": bloc,
                           "stepType": {"stepTypeId": tid, "stepTypeKey": cle, "displayOrder": tid}}
    allure = 330.0
    if e.allure_rapide:
        r, l = en_secondes(e.allure_rapide), en_secondes(e.allure_lente)
        if not 150 <= r < l <= 720:
            raise Refus("Allures attendues entre 2:30 et 12:00 par km, la plus rapide en premier, avec un écart entre les deux.")
        allure = (r + l) / 2
        out["targetType"] = {"workoutTargetTypeId": 6, "workoutTargetTypeKey": "pace.zone", "displayOrder": 6}
        out["targetValueOne"], out["targetValueTwo"] = round(1000 / l, 4), round(1000 / r, 4)
    elif e.fc_min:
        if e.fc_min >= e.fc_max:
            raise Refus("fc_min doit être plus petite que fc_max.")
        out["targetType"] = {"workoutTargetTypeId": 4, "workoutTargetTypeKey": "heart.rate.zone", "displayOrder": 4}
        out["targetValueOne"], out["targetValueTwo"] = float(e.fc_min), float(e.fc_max)
    else:
        out["targetType"] = {"workoutTargetTypeId": 1, "workoutTargetTypeKey": "no.target", "displayOrder": 1}
    cond, valeur, duree = (1, "lap.button"), None, 120.0
    if e.duree_s:
        cond, valeur, duree = (2, "time"), float(e.duree_s), float(e.duree_s)
    elif e.distance_m:
        cond, valeur, duree = (3, "distance"), float(e.distance_m), e.distance_m / 1000 * allure
    out["endCondition"] = {"conditionTypeId": cond[0], "conditionTypeKey": cond[1], "displayOrder": cond[0], "displayable": True}
    out["endConditionValue"] = valeur
    return out, duree


def _groupe(ordre: int, bloc: int, fois: int) -> dict[str, Any]:
    return {"type": "RepeatGroupDTO", "stepOrder": ordre, "childStepId": bloc, "numberOfIterations": fois,
            "stepType": {"stepTypeId": 6, "stepTypeKey": "repeat", "displayOrder": 6}, "smartRepeat": False, "skipLastRestStep": True,
            "endCondition": {"conditionTypeId": 7, "conditionTypeKey": "iterations", "displayOrder": 7, "displayable": False},
            "endConditionValue": float(fois), "workoutSteps": []}


def _exercice(e: Exercice, ordre: int, bloc: int) -> tuple[dict[str, Any], float]:
    """Bloc de séries : l'exercice, puis le repos."""
    if bool(e.reps) == bool(e.duree_s):
        raise Refus("Un exercice a un nombre de répétitions ou une durée, l'un des deux.")
    categorie, exercice = MOUVEMENTS[e.mouvement]
    libre = {"workoutTargetTypeId": 1, "workoutTargetTypeKey": "no.target", "displayOrder": 1}
    temps = {"conditionTypeId": 2, "conditionTypeKey": "time", "displayOrder": 2, "displayable": True}
    effort: dict[str, Any] = {
        "type": "ExecutableStepDTO", "stepOrder": ordre + 1, "childStepId": bloc,
        "stepType": {"stepTypeId": 3, "stepTypeKey": "interval", "displayOrder": 3}, "targetType": libre,
        "endCondition": temps if e.duree_s else {"conditionTypeId": 10, "conditionTypeKey": "reps", "displayOrder": 10, "displayable": True},
        "endConditionValue": float(e.duree_s or e.reps), "category": categorie, "exerciseName": exercice}
    if e.poids_kg:
        effort["weightValue"], effort["weightUnit"] = e.poids_kg, {"unitId": 8, "unitKey": "kilogram", "factor": 1000.0}
    repos = {"type": "ExecutableStepDTO", "stepOrder": ordre + 2, "childStepId": bloc, "targetType": libre,
             "stepType": {"stepTypeId": 5, "stepTypeKey": "rest", "displayOrder": 5}, "endCondition": temps, "endConditionValue": float(e.repos_s)}
    groupe = _groupe(ordre, bloc, e.series)
    # Garder le dernier repos : il sert à changer d'exercice.
    groupe["skipLastRestStep"], groupe["workoutSteps"] = False, [effort, repos]
    return groupe, e.series * ((e.duree_s or e.reps * 4) + e.repos_s)


def construire(nom: str, but: str, etapes: list[Etape | Repetition | Exercice], sport: str = "course") -> dict[str, Any]:
    """Séance au format Garmin Connect."""
    ordre, bloc, total, steps = 0, 0, 0.0, []
    if sport != "course" and any(x.allure_rapide for e in etapes if not isinstance(e, Exercice)
                                 for x in (e.etapes if isinstance(e, Repetition) else [e])):
        raise Refus("Une cible d'allure ne vaut que pour la course. Utilise la fréquence cardiaque.")
    for e in etapes:
        ordre += 1
        if isinstance(e, Exercice):
            if sport != "renforcement":
                raise Refus("Les exercices ne vont que dans une séance de renforcement.")
            bloc += 1
            s, d = _exercice(e, ordre, bloc)
            ordre += 2
            steps.append(s)
            total += d
        elif isinstance(e, Repetition):
            bloc += 1
            groupe = _groupe(ordre, bloc, e.fois)
            for x in e.etapes:
                ordre += 1
                s, d = _etape(x, ordre, bloc)
                groupe["workoutSteps"].append(s)
                total += d * e.fois
            steps.append(groupe)
        else:
            s, d = _etape(e, ordre, None)
            steps.append(s)
            total += d
    if sport == "course" and not 600 <= total <= 18000:
        raise Refus("Une séance dure entre 10 minutes et 5 heures.")
    if not 300 <= total <= 36000:
        raise Refus("Une séance dure entre 5 minutes et 10 heures.")
    n, cle = SPORT_SEANCE.get(sport, (3, "other"))
    genre = {"sportTypeId": n, "sportTypeKey": cle, "displayOrder": n}
    return {"workoutName": (PREFIXE + nom)[:80], "description": but[:900], "sportType": genre,
            "estimatedDurationInSecs": round(total),
            "workoutSegments": [{"segmentOrder": 1, "sportType": genre, "workoutSteps": steps}]}


# ---------- Activités déjà faites ----------

def valider_activite(debut: str, duree_min: int, fuseau: str, maintenant: datetime | None = None) -> datetime:
    """Début de l'activité, dans son fuseau. Refuse le futur : une activité saisie est une activité faite."""
    try:
        zone = ZoneInfo(fuseau)
    except (KeyError, ValueError, OSError):
        raise Refus("Fuseau horaire inconnu. Exemple attendu : Europe/Paris.") from None
    if not re.fullmatch(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d", debut.strip()):
        raise Refus("Début attendu sous la forme 2026-12-24T14:00.")
    try:
        d = datetime.fromisoformat(debut.strip()).replace(tzinfo=zone)
    except ValueError:
        raise Refus("Date ou heure de début invalide.") from None
    m = maintenant or datetime.now(zone)
    if d + timedelta(minutes=duree_min) > m:
        raise Refus("Cette activité n'est pas terminée. Enregistre-la après, ou crée une séance planifiée.")
    if d < m - timedelta(days=RETOUR):
        raise Refus(f"Activités de moins de {RETOUR} jours seulement.")
    return d


def chevauchement(debut: datetime, duree_min: int, activites: Any) -> str | None:
    """Nom de la première activité déjà présente au même moment."""
    a = debut.replace(tzinfo=None)
    b = a + timedelta(minutes=duree_min)
    for x in activites if isinstance(activites, list) else []:
        try:
            c = datetime.fromisoformat(x["startTimeLocal"])
        except (KeyError, TypeError, ValueError):
            continue
        if a < c + timedelta(seconds=x.get("duration") or 0) and c < b:
            return x.get("activityName") or "sans nom"
    return None


class Carnet:
    """Objectif et séances créées par ce serveur, dans le dossier de données de l'application."""

    def __init__(self, dossier: Path) -> None:
        self.f_objectif, self.f_seances = dossier / "objectif.json", dossier / "seances.json"
        self.f_activites = dossier / "activites.json"

    def objectif(self) -> dict[str, Any] | None:
        return lire(self.f_objectif, None)

    def enregistrer(self, o: dict[str, Any] | None) -> None:
        with _verrou:
            if o is None:
                self.f_objectif.unlink(missing_ok=True)
            else:
                ecrire(self.f_objectif, o)

    def seances(self, depuis: date | None = None) -> list[dict[str, Any]]:
        s = lire(self.f_seances, [])
        return sorted((x for x in s if not depuis or x["jour"] >= depuis.isoformat()), key=lambda x: x["jour"])

    def ajouter(self, s: dict[str, Any]) -> None:
        with _verrou:
            ecrire(self.f_seances, (self.seances() + [s])[-300:])

    def retirer(self, seance_id: int) -> None:
        with _verrou:
            ecrire(self.f_seances, [x for x in self.seances() if x["seance_id"] != seance_id])

    def activites(self) -> list[dict[str, Any]]:
        return lire(self.f_activites, [])

    def ajouter_activite(self, a: dict[str, Any]) -> None:
        with _verrou:
            ecrire(self.f_activites, (self.activites() + [a])[-300:])

    def retirer_activite(self, activite_id: int) -> None:
        with _verrou:
            ecrire(self.f_activites, [x for x in self.activites() if x["activite_id"] != activite_id])

    def verifier(self, jour: date, auj: date, sport: str = "course", nom: str = "") -> list[str]:
        """Refuse une course sans objectif actif, et toute séance hors période ou en double.

        Les jours et le nombre de séances sont des préférences : s'en écarter donne une remarque, pas un refus.
        """
        if sport != "course":  # l'objectif ne concerne que la course
            if not auj <= jour <= auj + timedelta(days=HORIZON):
                raise Refus(f"Séances possibles d'aujourd'hui à {HORIZON} jours au plus.")
            titre = (PREFIXE + nom)[:80]
            if any(s["jour"] == jour.isoformat() and s["nom"] == titre for s in self.seances()):
                raise Refus("Une séance du même nom existe déjà ce jour-là. Supprime-la, ou change le nom.")
            return []
        o = self.objectif()
        etat = etat_objectif(o, auj)
        if etat != "actif":
            debut = "Aucun objectif fixé" if etat == "aucun" else f"Objectif {etat}"
            raise Refus(f"{debut} : aucune séance ne peut être créée. L'utilisateur le règle dans l'écran Garmin de Home Assistant.")
        if not auj <= jour <= auj + timedelta(days=HORIZON):
            raise Refus(f"Séances possibles d'aujourd'hui à {HORIZON} jours au plus.")
        if jour.isoformat() > o["echeance"]:
            raise Refus("Cette date dépasse l'échéance de l'objectif.")
        lundi = jour - timedelta(days=jour.weekday())
        semaine = [s for s in self.seances() if lundi.isoformat() <= s["jour"] <= (lundi + timedelta(days=6)).isoformat()
                   and s.get("sport", "course") == "course"]
        if any(s["jour"] == jour.isoformat() for s in semaine):
            raise Refus("Une séance de course créée par Claude existe déjà ce jour-là. Supprime-la avant de la remplacer.")
        remarques = []
        if jour.weekday() not in o["jours"]:
            remarques.append(f"Le {JOURS[jour.weekday()]} ne fait pas partie des jours préférés.")
        if len(semaine) >= o["seances_semaine"]:
            remarques.append(f"{len(semaine) + 1} séances de course créées cette semaine-là, pour {o['seances_semaine']} prévues dans l'objectif.")
        return remarques
