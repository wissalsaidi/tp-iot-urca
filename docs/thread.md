# Réseau Thread — choix et justification

## Ce qui est réel / simulé

| Élément | Réel | Simulé |
|---|---|---|
| Pile Thread (MLE, routage, 6LoWPAN, sécurité MAC AES-CCM) | OpenThread `thread-reference-20250612`, binaires `ot-cli-ftd` / `ot-cli-mtd` | — |
| Radio IEEE 802.15.4 | — | Plateforme `simulation` d'OpenThread : trames émises en UDP multicast (224.0.0.116) sur le réseau Docker isolé `thread-radio` (option `-L <ip>`) |
| CoAP sur IPv6 | Client/serveur CoAP d'OpenThread | — |
| Mesures | — | Marche aléatoire (température, humidité, pression, batterie) + valeurs hors plage injectées (3 %) |

Un conteneur = un nœud Thread. Arrêter un nœud = `docker stop thread-sed-1`.

**Rôles dynamiques** : le rôle indiqué ci-dessous est celui visé ; le rôle réel dépend de l'ordre de démarrage. Si `thread-router-1` démarre avant `thread-br`, c'est lui qui crée la partition et devient Leader, `thread-br` devient routeur (observé le 17/11/2026, puis inversé au redémarrage suivant). L'exigence « au moins un Leader, un routeur et deux objets terminaux » reste remplie. Chaque nœud transmet son rôle courant avec chaque mesure (`"m": "L" | "R" | "C"`) et le tableau de bord affiche le rôle réel.

## Topologie

| Conteneur | Binaire | Rôle Thread | Rôle applicatif |
|---|---|---|---|
| `thread-br` | FTD | Leader, Commissioner | Nœud de bordure : passerelle CoAP ⇄ MQTT, ressource `/telemetry` |
| `thread-router-1` | FTD | Router (REED promu) | Capteur, ressource `/sensor` |
| `thread-med-1` | MTD | MED (`mode rn`) | Capteur, ressource `/sensor` |
| `thread-sed-1` | MTD | SED (`mode -`, `pollperiod 15 s`) | Capteur, ressource `/sensor` |

## Mise en service (commissioning)

1. `thread-br` crée le réseau (`dataset init new` : clé réseau aléatoire, jamais dans Git) et devient Leader.
2. Il démarre un Commissioner sur le maillage et accepte les Joiners qui connaissent le PSKd (`commissioner joiner add * <PSKd>`).
3. Chaque capteur sans identifiants lance `joiner start <PSKd>` : authentification DTLS, réception de la clé réseau.
4. Les identifiants sont conservés dans le volume du nœud (`/data/tmp/*.flash`) : après redémarrage, pas de nouvel appairage, et **l'ML-EID reste identique**.

PSKd généré au premier démarrage par `secrets-init` (volume `secrets`).

## Flux de données

* **Émission périodique** : chaque capteur fait `coap set <json>` (la ressource `/sensor` renvoie toujours la dernière mesure) puis un `POST` CoAP **NON** vers `/telemetry` du nœud de bordure.
* **Découverte du nœud de bordure** : il publie un *service* Thread dans les Network Data (`service add 44970 …`). Les capteurs envoient à l'**ALOC de service** `<préfixe ML>::ff:fe00:fc10`, une adresse anycast : aucune adresse codée en dur.
* **Interrogation** : la plateforme publie `cmd/thread/<eui64>/poll` ; le nœud de bordure envoie `GET coap://[ML-EID]/sensor` en **CON** sur l'**ML-EID** (adresse stable, pas la RLOC qui change avec la topologie). Il publie l'état : `sent` → `pending` (pas de réponse après 3 s : SED endormi ou retransmission) → `success` / `expired`.
* Paramètres CoAP : ACK_TIMEOUT 2 s, facteur 1,5, MAX_RETRANSMIT 2 → ≈ 21 s au pire, supérieur à la période d'interrogation du SED (15 s).

Format du message CoAP (JSON compact, < 120 octets) :

```json
{"id":"<EUI-64>","a":"<IID de l'ML-EID>","s":42,"t":21.3,"h":45.2,"p":1013.1,"b":87,"q":3}
```

`id` = EUI-64 (identifiant fixe), `s` = numéro de séquence (dédoublonnage), `q` = RSSI moyen (dBm) vers le meilleur routeur voisin (le parent pour un enfant).

## Limites / écarts

* Le serveur CoAP du CLI OpenThread limite la ressource à 16 octets : tampon agrandi à 128 octets (patch d'une ligne dans le Dockerfile).
* Le CLI n'indique pas l'adresse d'une requête en échec : une seule requête en cours par nœud, et un échec est attribué à la plus ancienne requête en cours (même paramètres CoAP pour toutes).
* Tous les nœuds s'entendent (pas de modèle de propagation) : la topologie multi-saut n'est pas imposée.
* CoAP sans DTLS au niveau applicatif : la confidentialité repose sur le chiffrement MAC Thread (clé réseau commune).
* Joiner accepté par joker `*` avec un PSKd commun (pas un PSKd par objet).
