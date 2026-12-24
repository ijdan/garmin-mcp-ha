"""Serveur MCP pour Garmin Connect, sous forme d'add-on Home Assistant."""

import hashlib
import json
import logging
import os
import secrets
import socket
import threading
import time
import urllib.request
from datetime import date, timedelta
from pathlib import Path
from typing import Annotated, Any, Callable

import anyio
import uvicorn
from garminconnect import (
    Garmin,
    GarminConnectAuthenticationError,
    GarminConnectTooManyRequestsError,
)
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import Field
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from starlette.routing import Route

import plan
from compteur import Compteur, origine
from tableau import resumer

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("garmin_mcp")

DATA = Path(os.getenv("DATA_DIR", "/data"))
TOKENS = DATA / "tokens"
MCP_PORT = 8765
INGRESS_PORT = 8099
INGRESS_IP = os.getenv("INGRESS_IP", "172.30.32.2")  # proxy Ingress du Supervisor
CACHE_SECONDS = 300
MAX_DAYS = 90


def write_private(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)


def secret_path() -> str:
    f = DATA / "secret"
    if not f.exists():
        write_private(f, secrets.token_urlsafe(32))
    return f"/{f.read_text().strip()}/mcp"


class Session:
    """Une seule session Garmin, partagée par tous les outils."""

    def __init__(self) -> None:
        opts = json.loads((DATA / "options.json").read_text())
        self.email = (opts.get("email") or "").strip()
        self.password = opts.get("password") or ""
        self.lock = threading.Lock()
        self.state = "connexion"  # connexion | code | ok | erreur
        self.message = "Connexion à Garmin en cours."
        self.api: Garmin | None = None
        self.mfa_state: Any = None
        self.cache: dict[Any, tuple[float, Any]] = {}

    def _set(self, state: str, message: str) -> None:
        self.state, self.message = state, message
        log.info("État Garmin : %s - %s", state, message)

    def _fail(self, e: Exception) -> None:
        if isinstance(e, GarminConnectTooManyRequestsError):
            msg = "Garmin limite les connexions. Attends au moins une heure avant de réessayer."
        elif isinstance(e, GarminConnectAuthenticationError):
            msg = "Garmin a refusé la connexion. Vérifie l'e-mail, le mot de passe ou le code."
        else:
            msg = "Garmin est injoignable ou bloque la connexion. Réessaie plus tard."
        log.warning("Échec de connexion : %s", type(e).__name__)
        self._set("erreur", msg)

    def _saved(self) -> None:
        # Le client réécrit ce fichier lui-même à chaque renouvellement de jeton.
        self.api.client._tokenstore_path = str(TOKENS)
        self.api.client.dump(str(TOKENS))
        write_private(DATA / "account", self._account())
        self.mfa_state = None
        self.cache.clear()
        self._set("ok", "Connecté à Garmin.")

    def _account(self) -> str:
        return hashlib.sha256(self.email.lower().encode()).hexdigest()

    def connect(self, fresh: bool = False) -> None:
        """Jetons enregistrés d'abord, identifiants ensuite. Une seule tentative : pas de boucle."""
        origine.set("connexion")  # propre à ce fil
        with self.lock:
            self._set("connexion", "Connexion à Garmin en cours.")
            account = DATA / "account"
            same = account.exists() and account.read_text() == self._account()
            if same and not fresh and TOKENS.exists():
                try:
                    self.api = Garmin()
                    compteur.brancher(self.api.client)
                    self.api.login(str(TOKENS))
                    self._set("ok", "Connecté à Garmin (session enregistrée).")
                    return
                except GarminConnectAuthenticationError:
                    log.info("Session enregistrée expirée, reconnexion avec les identifiants.")
                except Exception as e:  # réseau coupé : garder les jetons
                    self._fail(e)
                    return
            try:
                self.api = Garmin(self.email, self.password, return_on_mfa=True)
                compteur.brancher(self.api.client)
                status, state = self.api.login()
                if status == "needs_mfa":
                    self.mfa_state = state
                    self._set("code", "Garmin demande un code de vérification.")
                else:
                    self._saved()
            except Exception as e:
                self._fail(e)

    def submit_code(self, code: str) -> None:
        with self.lock:
            if self.state != "code":
                return
            try:
                self.api.resume_login(self.mfa_state, code)
                self._saved()
            except Exception as e:
                self._fail(e)

    def start(self, fresh: bool = False) -> None:
        if self.lock.locked():
            return
        self.state = "connexion"
        threading.Thread(target=self.connect, args=(fresh,), daemon=True).start()

    def call(self, method: str, *args: Any, **kw: Any) -> Any:
        key = (method, args, tuple(sorted(kw.items())))
        with self.lock:
            if self.state != "ok":
                raise ToolError(f"{self.message} Ouvre l'écran Garmin dans Home Assistant.")
            hit = self.cache.get(key)
            if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
                compteur.noter("evitees", sauver=False)
                return hit[1]
            try:
                result = getattr(self.api, method)(*args, **kw)
            except GarminConnectTooManyRequestsError:
                raise ToolError("Garmin limite les requêtes. Réessaie plus tard.") from None
            except GarminConnectAuthenticationError:
                raise ToolError(
                    "Garmin a refusé la session. Ouvre l'écran Garmin dans "
                    "Home Assistant et appuie sur Reconnecter."
                ) from None
            except ValueError as e:
                raise ToolError(str(e)) from None
            except Exception as e:
                log.warning("%s : %s", method, type(e).__name__)
                raise ToolError(f"Garmin n'a pas renvoyé cette donnée ({method}).") from None
            if len(self.cache) > 200:
                self.cache.clear()
            self.cache[key] = (time.monotonic(), result)
            return result

    def write(self, method: str, *args: Any) -> Any:
        """Écriture : jamais de cache ni de nouvel essai automatique."""
        with self.lock:
            if self.state != "ok":
                raise ToolError(f"{self.message} Ouvre l'écran Garmin dans Home Assistant.")
            self.cache.clear()
            try:
                return getattr(self.api, method)(*args)
            except GarminConnectTooManyRequestsError:
                raise ToolError("Garmin limite les requêtes. Réessaie plus tard.") from None
            except Exception as e:
                log.warning("%s : %s", method, type(e).__name__)
                raise ToolError(f"Garmin n'a pas confirmé l'opération ({method}).") from None


session: Session
compteur = Compteur(DATA)
carnet = plan.Carnet(DATA)


# ---------- Mise en forme ----------

def compact(value: Any, limit: int | None = 40) -> Any:
    """Retire les champs vides et remplace les longues séries par leur taille."""
    if isinstance(value, dict):
        return {k: compact(v, limit) for k, v in value.items() if v not in (None, [], {})}
    if isinstance(value, list):
        if limit and len(value) > limit:
            return f"[{len(value)} points omis, demander detail=true]"
        return [compact(v, limit) for v in value]
    return value


def day(value: str | None) -> str:
    if not value:
        return date.today().isoformat()
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise ToolError("Date attendue au format AAAA-MM-JJ.") from None


def period(debut: str | None, fin: str | None, default: int = 7) -> tuple[str, str]:
    end = date.fromisoformat(day(fin))
    start = date.fromisoformat(day(debut)) if debut else end - timedelta(days=default - 1)
    if start > end:
        raise ToolError("La date de début est après la date de fin.")
    if (end - start).days >= MAX_DAYS:
        raise ToolError(f"Période limitée à {MAX_DAYS} jours par appel.")
    return start.isoformat(), end.isoformat()


async def get(method: str, *args: Any, **kw: Any) -> Any:
    return await anyio.to_thread.run_sync(lambda: session.call(method, *args, **kw))


async def bundle(**calls: tuple) -> dict[str, Any]:
    """Plusieurs appels : une donnée manquante n'empêche pas de renvoyer les autres."""
    out: dict[str, Any] = {}
    errors = 0
    for name, (method, *args) in calls.items():
        try:
            out[name] = await get(method, *args)
        except ToolError as e:
            errors += 1
            out[name] = {"indisponible": str(e)}
            last = e
    if errors == len(calls):
        raise last
    return out


def text(value: Any, limit: int | None = None) -> str:
    if value in (None, [], {}):
        return "Aucune donnée Garmin pour cette demande."
    return json.dumps(compact(value, limit), ensure_ascii=False, default=str)


# ---------- Outils MCP ----------

mcp = MCPServer(
    "garmin",
    instructions=(
        "Données Garmin Connect du propriétaire. creer_seance et supprimer_seance modifient le calendrier (séances "
        "à venir), enregistrer_activite et supprimer_activite l'historique (activités faites), toujours avec l'accord "
        "de l'utilisateur. La course demande un objectif actif, pas les autres sports. Dates au format AAAA-MM-JJ, "
        "aujourd'hui par défaut. Distances en mètres, durées en secondes, vitesses en m/s, "
        "poids en grammes, sauf mention contraire. Préférer les outils de période à plusieurs "
        "appels journaliers."
    ),
)


def tool(fn: Callable) -> Callable:
    return mcp.tool(
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
        structured_output=False,
    )(fn)


@tool
async def etat_connexion() -> str:
    """État de la connexion à Garmin, et nombre de requêtes envoyées à Garmin par jour (14 derniers jours).

    total = claude + ecran + connexion. evitees : réponses servies par le cache, sans requête. limitees : refus de
    Garmin pour excès de requêtes. La saisie de l'e-mail et du mot de passe n'est pas comptée.
    """
    return json.dumps({"etat": session.state, "message": session.message, "requetes_par_jour": compteur.resume()}, ensure_ascii=False)


@tool
async def resume_journee(jour: str | None = None) -> str:
    """Résumé d'une journée : pas, calories, FC repos, stress, Body Battery, minutes intensives."""
    return text(await get("get_stats", day(jour)), 40)


@tool
async def resume_periode(debut: str | None = None, fin: str | None = None) -> str:
    """Résumés quotidiens sur une période (7 derniers jours par défaut)."""
    return text(await get("get_daily_summaries", *period(debut, fin)))


@tool
async def sommeil(jour: str | None = None, detail: bool = False) -> str:
    """Sommeil d'une nuit (date du réveil) : phases, score, HRV, respiration. detail ajoute les séries."""
    return text(await get("get_sleep_data", day(jour)), None if detail else 40)


@tool
async def sommeil_periode(debut: str | None = None, fin: str | None = None) -> str:
    """Durée, phases et score de sommeil par nuit sur une période."""
    return text(await get("get_sleep_daily", *period(debut, fin)))


@tool
async def hrv(debut: str | None = None, fin: str | None = None) -> str:
    """Variabilité cardiaque nocturne (HRV), statut et plage de référence sur une période."""
    return text(await get("get_hrv_data_range", *period(debut, fin)))


@tool
async def fc_repos(debut: str | None = None, fin: str | None = None) -> str:
    """Fréquence cardiaque de repos par jour sur une période."""
    return text(await get("get_rhr_daily", *period(debut, fin, 28)))


@tool
async def frequence_cardiaque(jour: str | None = None, detail: bool = False) -> str:
    """Fréquence cardiaque d'une journée. detail ajoute la courbe complète."""
    return text(await get("get_heart_rates", day(jour)), None if detail else 40)


@tool
async def stress_body_battery(jour: str | None = None, detail: bool = False) -> str:
    """Stress et Body Battery d'une journée. detail ajoute les courbes."""
    d = day(jour)
    data = await bundle(stress=("get_stress_data", d), body_battery=("get_body_battery", d))
    return text(data, None if detail else 40)


@tool
async def spo2_respiration(jour: str | None = None, detail: bool = False) -> str:
    """Oxygène sanguin (SpO2) et respiration d'une journée."""
    d = day(jour)
    data = await bundle(spo2=("get_spo2_data", d), respiration=("get_respiration_data", d))
    return text(data, None if detail else 40)


@tool
async def preparation_entrainement(debut: str | None = None, fin: str | None = None) -> str:
    """Score « Training Readiness » et ses facteurs sur une période."""
    return text(await get("get_training_readiness_range", *period(debut, fin)))


@tool
async def statut_entrainement(jour: str | None = None) -> str:
    """Statut d'entraînement, charge aiguë et chronique, répartition de la charge sur 4 semaines."""
    d = day(jour)
    return text(await bundle(
        statut=("get_training_status", d),
        equilibre_charge=("get_training_four_week_load_balance", d),
    ))


@tool
async def vo2max(debut: str | None = None, fin: str | None = None) -> str:
    """Évolution de la VO2max sur une période (28 derniers jours par défaut)."""
    return text(await get("get_max_metrics_range", *period(debut, fin, 28)))


@tool
async def performance_course() -> str:
    """Prédictions de course (5 km à marathon), seuil lactique et records personnels."""
    return text(await bundle(
        predictions=("get_race_predictions",),
        seuil_lactique=("get_lactate_threshold",),
        records=("get_personal_record",),
    ))


@tool
async def endurance_cotes(debut: str | None = None, fin: str | None = None) -> str:
    """Score d'endurance et score de côte sur une période."""
    p = period(debut, fin, 28)
    return text(await bundle(endurance=("get_endurance_score", *p), cotes=("get_hill_score", *p)))


@tool
async def composition_corporelle(debut: str | None = None, fin: str | None = None) -> str:
    """Poids et composition corporelle sur une période."""
    return text(await get("get_body_composition", *period(debut, fin, 28)))


ACTIVITY_FIELDS = (
    "activityId", "activityName", "startTimeLocal", "distance", "duration", "movingDuration",
    "elevationGain", "elevationLoss", "averageSpeed", "maxSpeed", "averageHR", "maxHR", "calories",
    "averageRunningCadenceInStepsPerMinute", "avgPower", "normPower", "aerobicTrainingEffect",
    "anaerobicTrainingEffect", "trainingEffectLabel", "activityTrainingLoad", "vO2MaxValue",
)


@tool
async def activites(
    debut: str | None = None, fin: str | None = None, sport: str | None = None
) -> str:
    """Liste des activités d'une période (28 derniers jours par défaut).

    sport filtre par type Garmin : running, cycling, swimming, walking, hiking, fitness_equipment...
    """
    rows = await get("get_activities_by_date", *period(debut, fin, 28), sport)
    slim = [
        {"type": (a.get("activityType") or {}).get("typeKey"), **{k: a.get(k) for k in ACTIVITY_FIELDS}}
        for a in rows or []
    ]
    return text(slim)


@tool
async def activite(activite_id: int) -> str:
    """Détail d'une activité : résumé, tours, temps par zone de FC, météo."""
    i = str(activite_id)
    return text(await bundle(
        resume=("get_activity", i),
        tours=("get_activity_splits", i),
        zones_fc=("get_activity_hr_in_timezones", i),
        meteo=("get_activity_weather", i),
    ))


@tool
async def activite_courbes(activite_id: int, points: int = 200) -> str:
    """Courbes d'une activité (FC, allure, cadence, altitude...), de 20 à 1000 points, sans trace GPS."""
    data = await get("get_activity_details", str(activite_id), max(20, min(points, 1000)), 0)
    metrics = data.get("metricDescriptors") or []
    keep = [m for m in metrics if m.get("key") not in ("directLatitude", "directLongitude")]
    rows = [
        [(r.get("metrics") or [])[m["metricsIndex"]] for m in keep]
        for r in data.get("activityDetailMetrics") or []
    ]
    cols = [f"{m['key']} ({(m.get('unit') or {}).get('key', '')})" for m in keep]
    return text({"colonnes": cols, "lignes": rows} if rows else None)


@tool
async def entrainements_planifies(debut: str | None = None, fin: str | None = None) -> str:
    """Entraînements planifiés dans le calendrier Garmin (14 prochains jours par défaut)."""
    start = day(debut)
    end = day(fin) if fin else (date.fromisoformat(start) + timedelta(days=13)).isoformat()
    return text(await get("get_scheduled_workouts_by_period", *period(start, end)))


# ---------- Objectif et séances ----------

ecriture = threading.Lock()  # une création à la fois : évite les doublons


@tool
async def objectif() -> str:
    """Objectif de course fixé dans l'écran Garmin de Home Assistant, et séances à venir créées par Claude.

    jours et jour_longue : 0 = lundi, 6 = dimanche. notes : texte libre de l'utilisateur.
    jours, jour_longue et seances_semaine sont des préférences : l'utilisateur peut demander un autre jour ou une séance de plus.
    """
    auj, o = date.today(), carnet.objectif()
    return text({
        "etat": plan.etat_objectif(o, auj), "objectif": o,
        "jours_restants": (date.fromisoformat(o["echeance"]) - auj).days if o else None,
        "seances_creees": carnet.seances(auj),
    })


def _creer(jour: str, nom: str, but: str, etapes: list, sport: str) -> dict[str, Any]:
    with ecriture:
        quand = date.fromisoformat(day(jour))
        remarques = carnet.verifier(quand, date.today(), sport, nom.strip())
        contenu = plan.construire(nom.strip(), but.strip(), etapes, sport)
        cree = session.write("upload_workout", contenu)
        wid = cree.get("workoutId") if isinstance(cree, dict) else None
        if not wid:
            raise ToolError("Garmin n'a pas confirmé la séance. Vérifie dans Garmin Connect avant de réessayer.")
        try:
            prevu = session.write("schedule_workout", wid, quand.isoformat())
        except ToolError:
            try:
                session.write("delete_workout", wid)
            except ToolError:
                raise ToolError(f"Séance {wid} créée mais non planifiée. Supprime-la dans Garmin Connect, rubrique Entraînements.") from None
            raise ToolError("Garmin a refusé la date. Rien n'a été gardé.") from None
        fiche = {"seance_id": wid, "calendrier_id": prevu.get("workoutScheduleId") if isinstance(prevu, dict) else None,
                 "jour": quand.isoformat(), "nom": contenu["workoutName"], "minutes": round(contenu["estimatedDurationInSecs"] / 60), "sport": sport}
        carnet.ajouter(fiche)
        log.info("Séance créée pour le %s", fiche["jour"])
        return {**fiche, "remarques": remarques} if remarques else fiche


def _supprimer(seance_id: int) -> str:
    with ecriture:
        fiche = next((s for s in carnet.seances() if s["seance_id"] == seance_id), None)
        if not fiche:
            raise ToolError("Cette séance n'a pas été créée par ce serveur : elle ne peut pas être supprimée d'ici.")
        if fiche["jour"] < date.today().isoformat():
            raise ToolError("Cette séance est passée : elle reste dans l'historique.")
        if fiche["calendrier_id"]:
            try:
                session.write("unschedule_workout", fiche["calendrier_id"])
            except ToolError:  # déjà retirée du calendrier : supprimer quand même la séance
                log.info("Séance absente du calendrier")
        session.write("delete_workout", seance_id)
        carnet.retirer(seance_id)
        return f"Séance du {fiche['jour']} supprimée."


def _enregistrer(sport: str, debut: str, duree_min: int, nom: str, distance_km: float, fuseau: str) -> dict[str, Any]:
    with ecriture:
        d = plan.valider_activite(debut, duree_min, fuseau)
        cle = plan.type_activite(sport, session.call("get_activity_types"))
        # write et non call : la liste doit être fraîche pour repérer une activité déjà enregistrée par la montre
        veille, fin = (d - timedelta(days=1)).date(), (d + timedelta(minutes=duree_min)).date()
        deja = plan.chevauchement(d, duree_min, session.write("get_activities_by_date", veille.isoformat(), fin.isoformat()))
        if deja:
            raise ToolError(f"Garmin contient déjà une activité à ce moment-là : « {deja} ». Rien n'a été ajouté.")
        titre = (plan.PREFIXE + nom.strip())[:80]
        cree = session.write("create_manual_activity", d.strftime("%Y-%m-%dT%H:%M:00.000"), fuseau, cle, distance_km, duree_min, titre)
        aid = cree.get("activityId") if isinstance(cree, dict) else None
        if not aid:
            raise ToolError("Garmin n'a pas confirmé l'activité. Vérifie dans Garmin Connect avant de réessayer.")
        fiche = {"activite_id": aid, "sport": sport, "debut": d.strftime("%Y-%m-%dT%H:%M"), "minutes": duree_min, "nom": titre}
        carnet.ajouter_activite(fiche)
        log.info("Activité enregistrée pour le %s", d.date())
        return fiche


def _supprimer_activite(activite_id: int) -> str:
    with ecriture:
        fiche = next((a for a in carnet.activites() if a["activite_id"] == activite_id), None)
        if not fiche:
            raise ToolError("Cette activité n'a pas été saisie par ce serveur : elle ne peut pas être supprimée d'ici.")
        session.write("delete_activity", str(activite_id))
        carnet.retirer_activite(activite_id)
        return f"Activité « {fiche['nom']} » du {fiche['debut'][:10]} supprimée."


async def ecrire(fn: Callable, *args: Any) -> Any:
    try:
        return await anyio.to_thread.run_sync(fn, *args)
    except plan.Refus as e:
        raise ToolError(str(e)) from None


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True),
          structured_output=False)
async def creer_seance(
    jour: str,
    nom: Annotated[str, Field(min_length=3, max_length=60)],
    but: Annotated[str, Field(min_length=3, max_length=400)],
    etapes: Annotated[list[plan.Etape | plan.Repetition | plan.Exercice], Field(min_length=1, max_length=20)],
    sport: plan.Sport = "course",
) -> str:
    """Crée une séance à venir et l'ajoute au calendrier Garmin. Demande l'accord de l'utilisateur avant.

    sport : course par défaut. Le ski et la randonnée sont planifiés sous le type « Autre » de Garmin : mettre le
    sport dans le nom. Garmin ne garde que la date : écrire l'heure dans le nom si elle compte. Renforcement :
    utiliser des étapes « exercice ». Pour une activité déjà faite, utiliser enregistrer_activite.
    Hors course : pas d'objectif requis, plusieurs séances par jour possibles avec des noms différents.
    Course : refusé sans objectif actif, au-delà de 14 jours ou de l'échéance, ou si une séance créée ici existe déjà ce jour-là.
    Hors des jours préférés ou au-delà du nombre de séances prévu, la séance est créée avec des remarques :
    ne s'en écarter que si l'utilisateur l'a demandé ou accepté.
    but : une phrase affichée dans la description. En cas d'erreur, relire objectif et
    entrainements_planifies avant tout nouvel essai, pour ne pas créer de doublon.
    """
    return text(await ecrire(_creer, jour, nom, but, etapes, sport))


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=True),
          structured_output=False)
async def supprimer_seance(seance_id: int) -> str:
    """Supprime une séance à venir créée par creer_seance. Les autres séances ne peuvent pas être touchées."""
    return await ecrire(_supprimer, seance_id)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True),
          structured_output=False)
async def enregistrer_activite(
    sport: plan.Sport,
    debut: str,
    duree_min: Annotated[int, Field(ge=1, le=1440)],
    nom: Annotated[str, Field(min_length=3, max_length=60)],
    distance_km: Annotated[float, Field(ge=0, le=500)] = 0,
    fuseau: str = os.getenv("TZ") or "Europe/Paris",
) -> str:
    """Ajoute à l'historique Garmin une activité déjà faite, sans la montre. Demande l'accord de l'utilisateur avant.

    debut : heure locale, 2026-12-24T14:00. Deux créneaux séparés sont deux activités. Refusé si l'activité n'est pas
    terminée, date de plus de 30 jours, ou en chevauche une autre. Sans fréquence cardiaque, elle compte peu ou pas
    dans la charge Garmin. Ne jamais inventer de durée ni de distance.
    Pour corriger une activité saisie ici : supprimer_activite, puis la saisir de nouveau.
    """
    return text(await ecrire(_enregistrer, sport, debut, duree_min, nom, distance_km, fuseau))


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=True),
          structured_output=False)
async def supprimer_activite(activite_id: int) -> str:
    """Supprime une activité saisie par enregistrer_activite. Celles de la montre ne peuvent pas être touchées."""
    return await ecrire(_supprimer_activite, activite_id)


# ---------- Page Home Assistant (Ingress) ----------

PAGE = (Path(__file__).parent / "page.html").read_text()


async def donnees() -> dict[str, Any]:
    auj = date.today()
    j = lambda n: (auj - timedelta(days=n)).isoformat()
    t = auj.isoformat()
    d = await bundle(
        activites=("get_activities_by_date", j(62), t, None), vfc=("get_hrv_data_range", j(27), t),
        fc_repos=("get_rhr_daily", j(34), t), sommeil=("get_sleep_daily", j(6), t),
        vo2max=("get_max_metrics_range", j(89), t), statut=("get_training_status", t),
        records=("get_personal_record",), predictions=("get_race_predictions",),
        calendrier=("get_scheduled_workouts_by_period", t, (auj + timedelta(days=13)).isoformat()))
    return {**resumer(d, carnet.objectif(), auj), "requetes": compteur.resume()}


def ingress_app(path: str) -> Starlette:
    def denied(request: Request) -> PlainTextResponse | None:
        if request.client and request.client.host == INGRESS_IP:
            return None
        return PlainTextResponse("Accès refusé", status_code=403)

    async def home(request: Request):
        if r := denied(request):
            return r
        o, auj = carnet.objectif(), date.today()
        init = {"jour": auj.isoformat(), "objectif": o, "etat": plan.etat_objectif(o, auj), "connexion": session.state,
                "message": session.message, "chemin": path, "seances": [x["seance_id"] for x in carnet.seances(auj)],
                "distances": [[k, v[0]] for k, v in plan.DISTANCES.items()]}
        brut = json.dumps(init, ensure_ascii=False).replace("<", "\\u003c")
        return HTMLResponse(PAGE.replace("__INIT__", brut), headers={"Cache-Control": "no-store"})

    async def lire_donnees(request: Request):
        if r := denied(request):
            return r
        origine.set("ecran")
        try:
            return JSONResponse(await donnees(), headers={"Cache-Control": "no-store"})
        except ToolError as e:
            return JSONResponse({"erreur": str(e)})
        except Exception as e:
            log.warning("Écran Garmin : %s", type(e).__name__)
            return JSONResponse({"erreur": "Garmin a renvoyé des données inattendues. Réessaie plus tard."})

    async def fixer(request: Request):
        if r := denied(request):
            return r
        form = await request.form()
        try:
            neuf = plan.valider_objectif(
                {k: form.get(k) for k in ("distance", "temps", "semaines", "date", "seances", "longue", "notes")},
                [str(x) for x in form.getlist("jours")], date.today())
            ancien = carnet.objectif()
            if plan.etat_objectif(ancien, date.today()) in ("actif", "en pause") and ancien["distance"] == neuf["distance"]:
                neuf["debut"] = ancien["debut"]  # une retouche ne remet pas l'avancement à zéro
            carnet.enregistrer(neuf)
        except plan.Refus as e:
            return JSONResponse({"erreur": str(e)}, status_code=400)
        return JSONResponse({"ok": True})

    async def pause(request: Request):
        if r := denied(request):
            return r
        if o := carnet.objectif():
            carnet.enregistrer({**o, "actif": not o.get("actif")})
        return JSONResponse({"ok": True})

    async def effacer(request: Request):
        if r := denied(request):
            return r
        carnet.enregistrer(None)
        return JSONResponse({"ok": True})

    async def code(request: Request):
        if r := denied(request):
            return r
        value = str((await request.form()).get("code", "")).replace(" ", "")
        if value.isdigit():
            await anyio.to_thread.run_sync(session.submit_code, value)
        return RedirectResponse("./", status_code=303)

    async def reconnect(request: Request):
        if r := denied(request):
            return r
        session.start(fresh=True)
        return RedirectResponse("./", status_code=303)

    return Starlette(routes=[
        Route("/", home),
        Route("/code", code, methods=["POST"]),
        Route("/reconnecter", reconnect, methods=["POST"]),
        Route("/donnees", lire_donnees),
        Route("/objectif", fixer, methods=["POST"]),
        Route("/pause", pause, methods=["POST"]),
        Route("/supprimer", effacer, methods=["POST"]),
    ])


def announce(path: str) -> None:
    """Annonce l'adresse interne à Home Assistant, pour l'intégration Garmin MCP Relay."""
    token = os.getenv("SUPERVISOR_TOKEN")
    if not token:
        return
    body = {"service": "garmin_mcp_relay",
            "config": {"host": socket.gethostname(), "port": MCP_PORT, "path": path}}
    request = urllib.request.Request(
        os.getenv("SUPERVISOR_URL", "http://supervisor") + "/discovery", json.dumps(body).encode(),
        {"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=15):
            log.info("Application annoncée à Home Assistant")
    except Exception as e:
        log.warning("Annonce à Home Assistant impossible : %s", e)


def main() -> None:
    global session
    session = Session()
    path = secret_path()
    session.start()
    threading.Thread(target=announce, args=(path,), daemon=True).start()
    ui = uvicorn.Server(uvicorn.Config(
        ingress_app(path), host="0.0.0.0", port=INGRESS_PORT,
        access_log=False, proxy_headers=False, log_level="warning"))
    threading.Thread(target=ui.run, daemon=True).start()
    app = mcp.streamable_http_app(
        streamable_http_path=path, stateless_http=True, json_response=True, host="0.0.0.0",
        # Le nom d'hôte public est inconnu ici ; le chemin secret protège l'accès et
        # les requêtes venant d'une page web (en-tête Origin) sont refusées.
        transport_security=TransportSecuritySettings(validate_host=False))
    log.info("Serveur MCP prêt sur le port %s", MCP_PORT)
    # access_log coupé : il écrirait le chemin secret dans les logs.
    uvicorn.run(app, host="0.0.0.0", port=MCP_PORT, access_log=False, log_level="warning")


if __name__ == "__main__":
    main()
