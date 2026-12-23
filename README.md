# Garmin MCP

Add-on Home Assistant qui expose tes données Garmin Connect à Claude, en lecture seule.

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

## Sécurité

- Le chemin secret est la seule protection du serveur MCP. Ne le partage pas.
- Pour le changer, désinstalle l'add-on avec ses données, puis réinstalle-le.
- Le mot de passe et la session Garmin restent dans les données de l'add-on. Ils sont donc
  aussi dans les sauvegardes Home Assistant : chiffre-les.
- Aucun outil ne modifie ton compte Garmin.

## Limites

L'add-on utilise l'API privée de Garmin Connect, via `python-garminconnect`. Garmin peut la
modifier ou bloquer des connexions. En cas de limitation, attends au moins une heure : des
essais répétés prolongent le blocage.
