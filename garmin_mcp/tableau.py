"""Résumé pour l'écran Garmin de Home Assistant, calculé à partir des réponses de Garmin."""

from datetime import date, timedelta
from statistics import mean
from typing import Any

RECORDS = {"5k": 3, "10k": 4, "semi": 5, "marathon": 6}
PREDICTIONS = {"5k": "time5K", "10k": "time10K", "semi": "timeHalfMarathon", "marathon": "timeMarathon"}


def _moy(v: list, k: int = 1) -> float | None:
    v = [x for x in v if x is not None]
    return round(mean(v), k) if v else None


def _liste(x: Any) -> list:
    return x if isinstance(x, list) else []


def _dico(x: Any) -> dict:
    return x if isinstance(x, dict) and "indisponible" not in x else {}


def resumer(d: dict[str, Any], objectif: dict[str, Any] | None, auj: date) -> dict[str, Any]:
    il_y_a = lambda n: (auj - timedelta(days=n)).isoformat()
    o: dict[str, Any] = {"signaux": []}
    # Course
    courses = [(a["startTimeLocal"][:10], (a.get("distance") or 0) / 1000) for a in _liste(d.get("activites"))
               if a.get("startTimeLocal") and "running" in ((a.get("activityType") or {}).get("typeKey") or "") and (a.get("distance") or 0) >= 1000]
    if isinstance(d.get("activites"), list):
        lundi = auj - timedelta(days=auj.weekday())
        o["semaines"] = []
        for i in range(7, -1, -1):
            a, b = lundi - timedelta(weeks=i), lundi - timedelta(weeks=i) + timedelta(days=6)
            km = [k for j, k in courses if a.isoformat() <= j <= b.isoformat()]
            o["semaines"].append({"debut": a.isoformat(), "km": round(sum(km), 1), "n": len(km)})
        o["longue"] = round(max((k for j, k in courses if j > il_y_a(28)), default=0), 1)
    # Récupération
    h = [x for x in _dico(d.get("vfc")).get("hrvSummaries") or [] if x.get("calendarDate")]
    h.sort(key=lambda x: x["calendarDate"])
    if h:
        o["vfc"] = [[x["calendarDate"], x.get("lastNightAvg"), x.get("weeklyAvg"), (x.get("baseline") or {}).get("balancedLow"),
                     (x.get("baseline") or {}).get("balancedUpper")] for x in h]
        x = h[-1]; bas, haut, v = (x.get("baseline") or {}).get("balancedLow"), (x.get("baseline") or {}).get("balancedUpper"), x.get("weeklyAvg")
        if None not in (bas, haut, v) and x["calendarDate"] >= il_y_a(3):
            o["signaux"].append({"nom": "VFC", "valeur": f"{round(v)} ms", "ok": bas <= v <= haut, "detail": f"moyenne sur 7 jours, ta plage : {bas} à {haut}"})
    f = sorted((x["calendarDate"], x["value"]) for x in _liste(d.get("fc_repos")) if x.get("value"))
    if f:
        o["fc_repos"] = [list(x) for x in f]
        r, a = _moy([v for j, v in f if j > il_y_a(7)], 0), _moy([v for j, v in f if il_y_a(35) < j <= il_y_a(7)], 0)
        if r and a:
            o["signaux"].append({"nom": "FC de repos", "valeur": f"{round(r)} bpm", "ok": r - a < 4, "detail": f"moyenne sur 7 jours, {round(a)} les 4 semaines d'avant"})
    s = sorted((x["calendarDate"], (x.get("values") or {}).get("totalSleepTimeInSeconds")) for x in _liste(d.get("sommeil")))
    s = [(j, v / 3600) for j, v in s if v]
    if s and s[-1][0] >= il_y_a(1):
        m, n = _moy([v for _, v in s], 2), s[-1][1]
        hm = lambda v: f"{int(v * 60 + .5) // 60} h {int(v * 60 + .5) % 60:02d}"
        o["signaux"].append({"nom": "Sommeil", "valeur": hm(n), "ok": n >= 6 and m >= 7, "detail": f"dernière nuit, {hm(m)} en moyenne sur 7 jours"})
    recentes = [a for a in _liste(d.get("activites")) if "running" in ((a.get("activityType") or {}).get("typeKey") or "")
                and (a.get("startTimeLocal") or "")[:10] > il_y_a(2) and a.get("activityTrainingLoad")]
    if recentes:
        a = max(recentes, key=lambda x: x["activityTrainingLoad"])
        quand = "aujourd'hui" if a["startTimeLocal"][:10] == auj.isoformat() else "hier"
        o["signaux"].append({"nom": "Effort", "valeur": f"charge {round(a['activityTrainingLoad'])}", "ok": a["activityTrainingLoad"] < 150,
                             "detail": f"dernière grosse course : {quand}. À partir de 150, laisse au moins un jour facile"})
    mauvais = sum(not x["ok"] for x in o["signaux"])
    o["feu"] = None if len(o["signaux"]) < 2 else ("vert", "orange", "rouge")[min(mauvais, 2)]
    # Forme
    v = sorted((g["calendarDate"], g["vo2MaxPreciseValue"]) for g in ((x.get("generic") or {}) for x in _liste(d.get("vo2max"))) if g.get("vo2MaxPreciseValue"))
    if v:
        o["vo2max"] = [list(x) for x in v]
    try:
        t = next(iter(d["statut"]["mostRecentTrainingStatus"]["latestTrainingStatusData"].values()))["acuteTrainingLoadDTO"]
        o["charge"] = {"aigue": round(t["dailyTrainingLoadAcute"]), "chronique": round(t["dailyTrainingLoadChronic"])}
    except (KeyError, TypeError, StopIteration, AttributeError):
        pass
    # Écart à l'objectif
    if objectif:
        k, e = objectif["distance"], []
        r = next((x for x in _liste(d.get("records")) if x.get("typeId") == RECORDS[k] and x.get("value")), None)
        if r:
            e.append({"nom": "Ton record Garmin", "s": round(r["value"]), "date": (r.get("prStartTimeGmtFormatted") or "")[:10]})
        p = _dico(d.get("predictions")).get(PREDICTIONS[k])
        if p:
            e.append({"nom": "Prédiction Garmin", "s": round(p), "date": auj.isoformat()})
        o["ecarts"] = e
    # Calendrier
    if isinstance(d.get("calendrier"), list):
        o["calendrier"] = sorted(({"jour": x["calendarDate"], "nom": (x.get("workout") or {}).get("workoutName") or "Séance",
                                   "id": (x.get("workout") or {}).get("workoutId")} for x in d["calendrier"] if x.get("calendarDate")), key=lambda x: x["jour"])
    return o
