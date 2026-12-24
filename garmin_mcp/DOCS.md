# Garmin MCP

Application Home Assistant qui relie Garmin Connect à Claude : lecture de tes données, objectif de course et
création de tes séances.

## Installation

1. Dans la boutique d'add-ons, menu **Dépôts**, ajoute `https://github.com/ijdan/garmin-mcp-ha`.
2. Installe **Garmin MCP**. Home Assistant construit l'image sur place : compte quelques minutes.
3. Dans **Configuration**, saisis ton e-mail et ton mot de passe Garmin, puis démarre l'add-on.
4. Ouvre l'interface web de l'add-on. Si Garmin demande un code, saisis-le sur cette page.

## Connexion à Claude avec Nabu Casa

1. Dans le Marketplace (ex-HACS), ajoute `https://github.com/ijdan/garmin-mcp-ha` comme dépôt
   personnalisé de type intégration, installe **Garmin MCP Relay**, puis redémarre Home Assistant.
2. Dans **Appareils et services**, ajoute **Garmin MCP Relay**, qui apparaît dans les éléments découverts.
3. Copie l'adresse affichée et ajoute-la dans Claude comme connecteur personnalisé.

Sans Nabu Casa, il faut une adresse HTTPS publique qui mène au port 8765, par exemple un tunnel
Cloudflare, suivie du chemin affiché sur la page de l'application. N'ouvre pas ce port directement
sur ta box : le trafic ne serait pas chiffré.

## Écran Garmin et objectif

Active **Afficher dans la barre latérale** sur la page de l'application : l'écran **Garmin** apparaît dans le menu.
Tu y fixes une distance, un temps visé, une durée ou une date de course, ton nombre de séances et tes jours
préférés. L'écran montre aussi ta récupération, tes séances à venir, ton volume, ta VO2max et ta VFC.

Claude peut alors créer des séances de course dans ton calendrier Garmin, dans ces limites :

- objectif actif, ni en pause ni dépassé ;
- 14 jours à l'avance au plus, sans dépasser l'échéance ;
- une séance de course créée par Claude par jour.

Les jours cochés et le nombre de séances sont des préférences. Tu peux demander à Claude un autre jour ou une
séance de plus : il la crée et signale l'écart.

Les autres sports ne demandent pas d'objectif : renforcement, ski, vélo, randonnée, natation, yoga. Claude peut les
planifier, ou ajouter à ton historique une activité déjà faite sans la montre. Le ski et la randonnée sont planifiés
sous le type « Autre », car Garmin n'a pas de séance pour eux.

## Requêtes envoyées à Garmin

L'écran **Garmin** affiche le nombre de requêtes par jour, sur 14 jours : celles de Claude, de l'écran et de la
connexion. Le compte commence à l'installation de la version 1.5.0. Une même demande répétée dans les 5 minutes
est servie par le cache, sans nouvelle requête. La connexion par e-mail et mot de passe n'est pas comptée.

## Sécurité

- L'adresse du relais et le chemin secret sont les seules protections du serveur MCP. Ne les partage pas.
- Pour le changer, désinstalle l'add-on avec ses données, puis réinstalle-le.
- Le mot de passe et la session Garmin restent dans les données de l'add-on. Ils sont donc
  aussi dans les sauvegardes Home Assistant : chiffre-les.
- Quatre outils seulement écrivent dans ton compte Garmin : `creer_seance`, `supprimer_seance`,
  `enregistrer_activite` et `supprimer_activite`. Les suppressions ne concernent que ce que ce serveur a créé.

## Limites

L'add-on utilise l'API privée de Garmin Connect, via `python-garminconnect`. Garmin peut la
modifier ou bloquer des connexions. En cas de limitation, attends au moins une heure : des
essais répétés prolongent le blocage.
