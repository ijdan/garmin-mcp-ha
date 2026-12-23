"""Serveur MCP (lecture seule) pour Garmin Connect, sous forme d'add-on Home Assistant."""

import hashlib
import html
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
from typing import Any, Callable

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
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from starlette.routing import Route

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
        with self.lock:
            self._set("connexion", "Connexion à Garmin en cours.")
            account = DATA / "account"
            same = account.exists() and account.read_text() == self._account()
            if same and not fresh and TOKENS.exists():
                try:
                    self.api = Garmin()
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
                raise ToolError(f"{self.message} Ouvre la page Garmin MCP dans Home Assistant.")
            hit = self.cache.get(key)
            if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
                return hit[1]
            try:
                result = getattr(self.api, method)(*args, **kw)
            except GarminConnectTooManyRequestsError:
                raise ToolError("Garmin limite les requêtes. Réessaie plus tard.") from None
            except GarminConnectAuthenticationError:
                raise ToolError(
                    "Garmin a refusé la session. Ouvre la page Garmin MCP dans "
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


session: Session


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
        "Données Garmin Connect du propriétaire, en lecture seule. Dates au format AAAA-MM-JJ, "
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
    """Indique si le serveur est connecté à Garmin."""
    return f"{session.state} : {session.message}"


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


# ---------- Page Home Assistant (Ingress) ----------

PAGE = """<!doctype html><html lang="fr"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">{refresh}<title>Garmin MCP</title>
<style>:root{{color-scheme:light dark}}body{{font:16px/1.5 system-ui,sans-serif;max-width:36rem;
margin:0 auto;padding:24px 16px}}input,button{{font:inherit;padding:10px 14px;box-sizing:border-box}}
input{{width:100%;margin:6px 0 12px}}code{{word-break:break-all}}section{{margin-top:32px}}</style>
<h1>Garmin MCP</h1><p role="status"><strong>{message}</strong></p>{body}
<section><h2>Adresse MCP</h2><p>Sur ton réseau local :</p>
<p><code>http://ADRESSE_DE_TON_HA:{port}{path}</code></p>
<p>Depuis Claude, remplace le début par ton adresse HTTPS publique et garde le chemin :</p>
<p><code>{path}</code></p>
<p>Ce chemin donne accès à tes données de santé. Garde-le comme un mot de passe.</p></section></html>"""

CODE_FORM = """<form method="post" action="code"><label>Code reçu de Garmin
<input name="code" inputmode="numeric" autocomplete="one-time-code" pattern="[0-9 ]{4,10}" required></label>
<button>Valider</button></form>"""
RETRY_FORM = '<form method="post" action="reconnecter"><button>Reconnecter</button></form>'


def ingress_app(path: str) -> Starlette:
    def denied(request: Request) -> PlainTextResponse | None:
        if request.client and request.client.host == INGRESS_IP:
            return None
        return PlainTextResponse("Accès refusé", status_code=403)

    async def home(request: Request):
        if r := denied(request):
            return r
        waiting = session.state == "connexion"
        body = {"code": CODE_FORM + RETRY_FORM, "connexion": ""}.get(session.state, RETRY_FORM)
        return HTMLResponse(PAGE.format(
            refresh='<meta http-equiv="refresh" content="3">' if waiting else "",
            message=html.escape(session.message), body=body, port=MCP_PORT, path=html.escape(path),
        ), headers={"Cache-Control": "no-store"})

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
