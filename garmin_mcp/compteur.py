"""Compteur quotidien des requêtes HTTP envoyées à Garmin. Ni adresse ni contenu : seulement des nombres."""

import logging
import threading
from contextvars import ContextVar
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from plan import ecrire, lire

log = logging.getLogger("garmin_mcp")
GARDE = 90  # jours conservés
ORIGINES = ("claude", "ecran", "connexion")
origine: ContextVar[str] = ContextVar("origine", default="claude")


class Compteur:
    """envois : requêtes parties, réponses en erreur comprises. evitees : réponses servies par le cache."""

    def __init__(self, dossier: Path) -> None:
        self.fichier, self.verrou = dossier / "requetes.json", threading.Lock()
        lu = lire(self.fichier, {})
        self.jours: dict[str, dict[str, int]] = lu if isinstance(lu, dict) else {}

    def noter(self, cle: str, sauver: bool = True) -> None:
        with self.verrou:
            auj = date.today()
            j = self.jours.setdefault(auj.isoformat(), {})
            j[cle] = j.get(cle, 0) + 1
            if not sauver:
                return
            limite = (auj - timedelta(days=GARDE)).isoformat()
            self.jours = {k: v for k, v in self.jours.items() if k > limite}
            try:
                ecrire(self.fichier, self.jours)
            except OSError as e:  # un disque plein ne doit pas bloquer Garmin
                log.warning("Compteur non enregistré : %s", type(e).__name__)

    def brancher(self, client: Any) -> None:
        """Compte au plus près du réseau : pages successives et nouveaux essais compris."""
        def suivre(objet: Any, nom: str, cle: str | None) -> None:
            envoyer = getattr(objet, nom, None)
            if not callable(envoyer):  # la bibliothèque a changé : mieux vaut un compteur vide qu'une panne
                log.warning("Compteur de requêtes indisponible (%s)", nom)
                return

            def compte(*a: Any, **k: Any) -> Any:
                self.noter(cle or origine.get())
                r = envoyer(*a, **k)
                if getattr(r, "status_code", None) == 429:
                    self.noter("limitees")
                return r
            setattr(objet, nom, compte)

        suivre(getattr(client, "_api_session", None), "request", None)
        suivre(client, "_http_post", "connexion")  # renouvellement du jeton d'accès

    def resume(self, n: int = 14) -> list[dict[str, Any]]:
        """Les n derniers jours, sans remonter avant le premier jour compté."""
        with self.verrou:
            auj, jours = date.today(), {k: dict(v) for k, v in self.jours.items()}
        debut = min(jours, default=auj.isoformat())
        out = []
        for i in range(n - 1, -1, -1):
            k = (auj - timedelta(days=i)).isoformat()
            if k >= debut:
                v = jours.get(k, {})
                out.append({"jour": k, "total": sum(v.get(o, 0) for o in ORIGINES),
                            **{c: v.get(c, 0) for c in (*ORIGINES, "evitees", "limitees")}})
        return out
