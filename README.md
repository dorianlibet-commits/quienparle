# Qui en parle ?

Outil de veille (non commercial) : comment les médias français traitent un même sujet — qui en a parlé, dans quel ordre, avec quelle intensité. Les titres et liens viennent de flux RSS publics ; chaque titre renvoie vers le média.

Site : https://dorianlibet-commits.github.io/quienparle/

## Comment ça marche
Toutes les 30 minutes, GitHub exécute `collect.py` : il lit les flux de `feeds.csv`, rattache les articles aux sujets définis dans `sujets.yml`, puis régénère le site (dossier `docs/`).

## Ce que vous modifiez (directement dans GitHub : ouvrir le fichier, icône crayon, puis « Commit changes »)
- `sujets.yml` : les sujets suivis, avec leurs mots-clés (le mode d'emploi est en tête du fichier).
- `feeds.csv` : les flux RSS suivis. La page « État des flux » du site indique ceux qui sont en erreur.
- `medias.csv` : nom, groupe et propriétaire de chaque média. Rien ne s'affiche tant que la colonne `verifie_le` est vide : renseignez la source (lien) et la date de vérification.

Un changement de ces fichiers relance automatiquement la mise à jour du site.

## Ne pas toucher
`data/` et `docs/` sont écrits automatiquement.
