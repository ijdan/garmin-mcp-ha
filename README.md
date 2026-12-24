# Garmin MCP

Application Home Assistant qui relie Garmin Connect à Claude : lecture de tes données, objectif de course et
création de tes séances.

## Installation

1. Dans la boutique d'add-ons, menu **Dépôts**, ajoute `https://github.com/ijdan/garmin-mcp-ha`.
2. Installe **Garmin MCP**. Home Assistant construit l'image sur place : compte quelques minutes.
3. Dans **Configuration**, saisis ton e-mail et ton mot de passe Garmin, puis démarre l'add-on.
4. Ouvre l'interface web de l'add-on. Si Garmin demande un code, saisis-le sur cette page.

## Connexion à Claude

La page de l'add-on affiche un chemin secret `/…/mcp`. Claude se connecte depuis Internet :
il faut une adresse HTTPS publique qui mène au port 8765 de Home Assistant, par exemple un
tunnel Cloudflare. Ajoute ensuite `https://ton-adresse/…/mcp` comme connecteur personnalisé.

N'ouvre pas le port 8765 directement sur ta box : le trafic ne serait pas chiffré.

## Écran Garmin et objectif

Active **Afficher dans la barre latérale** sur la page de l'application : l'écran **Garmin** apparaît dans le menu.
Tu y fixes une distance, un temps visé, une durée ou une date de course, ton nombre de séances et tes jours
préférés. L'écran montre aussi ta récupération, tes séances à venir, ton volume, ta VO2max et ta VFC.

Claude peut alors créer des séances de course dans ton calendrier Garmin, dans ces limites :

- objectif actif, ni en pause ni dépassé ;
- 14 jours à l'avance au plus, sans dépasser l'échéance ;
- une séance créée par Claude par jour.

Les jours cochés et le nombre de séances sont des préférences. Tu peux demander à Claude un autre jour ou une
séance de plus : il la crée et signale l'écart.

## Sécurité

- Le chemin secret est la seule protection du serveur MCP. Ne le partage pas.
- Pour le changer, désinstalle l'add-on avec ses données, puis réinstalle-le.
- Le mot de passe et la session Garmin restent dans les données de l'add-on. Ils sont donc
  aussi dans les sauvegardes Home Assistant : chiffre-les.
- Deux outils seulement écrivent dans ton compte Garmin : `creer_seance` et `supprimer_seance`. Ils sont
  refusés sans objectif actif. La suppression ne concerne que les séances créées par ce serveur.

## Limites

L'add-on utilise l'API privée de Garmin Connect, via `python-garminconnect`. Garmin peut la
modifier ou bloquer des connexions. En cas de limitation, attends au moins une heure : des
essais répétés prolongent le blocage.
