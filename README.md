# TP IoT : supervision de capteurs sur trois réseaux

Master 2 DAS, Université de Reims Champagne-Ardenne. Projet réalisé à deux, Wissal et Assia.

On supervise 9 capteurs répartis sur **Thread**, **Zigbee** et **LoRaWAN**, sans aucun matériel : les radios, les nœuds et les passerelles sont simulés dans des conteneurs Docker. Les mesures remontent par MQTT (en TLS) jusqu'à une plateforme qui les valide, enlève les doublons, les stocke et les affiche en temps réel. On peut aussi interroger n'importe quel nœud à la demande, avec la même requête pour les trois réseaux.

![Tableau de bord](docs/img/tableau-de-bord.png)

## Lancer le projet

Il faut seulement Docker (Docker Desktop sous Windows ou macOS).

```bash
docker compose up -d --build
```

C'est tout, il n'y a rien à configurer à la main. Le premier lancement prend 5 à 10 minutes, parce qu'il télécharge les images et compile OpenThread (Internet est nécessaire pour ce build). Ensuite tout tourne en local, et les 9 capteurs sont en ligne au bout de 3 minutes environ.

| Adresse | Ce qu'on y trouve |
|---|---|
| http://localhost:8070 | le tableau de bord |
| http://localhost:8070/docs | la documentation de l'API (OpenAPI) |
| http://localhost:8085 | l'interface ChirpStack (utilisateur `admin`, mot de passe : `docker compose exec mosquitto cat /secrets/chirpstack_admin.pw`) |

Pour arrêter : `docker compose down` (les données sont gardées). Pour tout remettre à zéro : `docker compose down -v`.

Si vous voulez regarder les bases de données : `docker compose --profile tools up -d adminer`, puis http://localhost:8090 (connexion automatique, publié sur `127.0.0.1` seulement).

### Vérifier que tout marche

```bash
docker compose --profile test run --rm selftest
```

Ce test passe uniquement par le broker MQTT. Il vérifie que les passerelles sont en ligne, que les 9 nœuds envoient des mesures et qu'une interrogation fonctionne sur chacun. Il dure environ 2 minutes (à cause de la classe A en LoRaWAN) et doit finir par `ALL CHECKS PASSED`.

## Architecture

```mermaid
flowchart LR
  subgraph Thread
    T1[thread-router-1] & T2[thread-med-1] & T3[thread-sed-1]
  end
  subgraph Zigbee
    Z1[zigbee-router-1] & Z2[zigbee-sed-1] & Z3[zigbee-sed-2]
  end
  subgraph LoRaWAN
    L1[lorawan-node-1] & L2[lorawan-node-2] & L3[lorawan-node-3]
  end
  T1 & T2 & T3 -- CoAP / IPv6 --> BR[thread-br]
  Z1 & Z2 & Z3 -- 802.15.4 --> CO[zigbee-coordinator]
  L1 & L2 & L3 -- LoRa --> GW[lorawan-gw-1 et gw-2] -- UDP Semtech --> CS[ChirpStack]
  BR & CO & CS -- MQTT TLS --> MQ[(Mosquitto)]
  MQ --> PF[Plateforme FastAPI] --> DB[(PostgreSQL)]
  PF -- SSE --> UI[Tableau de bord React]
```

Chaque nœud est un conteneur, ce qui permet de provoquer une panne simplement en arrêtant le conteneur. Chaque réseau garde le format de son écosystème (JSON pour Thread, format Zigbee2MQTT, format ChirpStack), et c'est la plateforme qui traduit tout vers un modèle commun.

| Conteneur(s) | Rôle |
|---|---|
| `secrets-init` | génère tous les secrets au premier démarrage : mots de passe, certificats TLS, install codes Zigbee, clés LoRaWAN. Rien de secret n'est dans Git |
| `mosquitto` | broker MQTT, en TLS uniquement (port 8883), un compte par composant et des droits par topic |
| `thread-br`, `thread-router-1`, `thread-med-1`, `thread-sed-1` | réseau Thread avec la vraie pile OpenThread (mode simulation), un conteneur par nœud |
| `zigbee-coordinator`, `zigbee-router-1`, `zigbee-sed-1`, `zigbee-sed-2` | réseau Zigbee 3.0 : trames conformes à la norme, Trust Center avec install codes, transmission indirecte vers les objets endormis, passerelle au format Zigbee2MQTT |
| `chirpstack`, `chirpstack-gateway-bridge`, `postgres`, `redis` | serveur réseau LoRaWAN ChirpStack v4 |
| `lorawan-provision` | configure ChirpStack par son API au démarrage, puis s'arrête |
| `lorawan-gw-1`, `lorawan-gw-2`, `lorawan-node-1..3` | deux passerelles (Semtech UDP) et trois objets en classe A |
| `platform`, `platform-db` | la plateforme (FastAPI + React) et sa base PostgreSQL |

## Interroger un nœud

C'est la même requête pour les trois réseaux :

```bash
curl -X POST http://localhost:8070/api/nodes/{réseau}/{identifiant}/poll
curl http://localhost:8070/api/polls/{id}
```

La demande passe par les états `envoyée`, `en attente`, puis `réussie` ou `expirée`. Le délai dépend du réseau : un nœud Thread endormi reçoit la requête par son parent, un objet Zigbee endormi la récupère quand il se réveille, et en LoRaWAN il faut attendre le prochain message montant de l'objet. Si le coordinateur Zigbee ou le routeur de bordure Thread redémarre pendant l'attente, la plateforme renvoie la demande dès qu'il revient.

![Onglet Interrogations](docs/img/interrogations.png)

## Scénarios de robustesse

| Scénario | Commande | Ce qu'on observe |
|---|---|---|
| Arrêt d'un nœud | `docker compose stop thread-router-1`, puis `start` | le nœud passe en retard (≈ 25 s), puis perdu (≈ 50 s), et revient en ligne quelques secondes après le redémarrage |
| Redémarrage du broker | `docker compose restart mosquitto` | les passerelles et la plateforme se reconnectent seules (TLS compris) en quelques secondes |
| Message reçu par deux passerelles | rien à lancer, c'est permanent | chaque trame LoRaWAN est reçue par les deux passerelles, mais une seule mesure est gardée (colonne Liaison : « 2 passerelles ») |
| Rejeu d'une trame LoRaWAN | `docker compose --profile test run --rm lorawan-replay lorawan-node-2 8` | ChirpStack rejette la trame (`UPLINK_F_CNT_RETRANSMISSION`), le rejet apparaît dans l'onglet Journal |
| Rejeu d'une trame Zigbee | `docker compose --profile test run --rm zigbee-sniffer replay zigbee-router-1` | la copie est rejetée (compteur de trames) et la copie modifiée aussi (MIC) : `docker compose logs zigbee-coordinator` |
| Interrogation d'un nœud endormi | bouton « Interroger » sur `thread-sed-1`, `zigbee-sed-1/2` ou un nœud LoRaWAN | `envoyée → en attente → réussie`, ou `expirée` si le nœud dort plus longtemps que le délai |

Les mesures détaillées de chaque scénario sont dans [docs/scenarios.md](docs/scenarios.md).

Les valeurs hors plage (par exemple une température de 85 °C) sont rejetées, comptées et listées dans l'onglet Journal :

![Onglet Journal](docs/img/journal.png)

## Voir les trames Zigbee dans Wireshark

On peut capturer la radio Zigbee et ouvrir la capture dans Wireshark :

```bash
docker compose --profile test run --rm zigbee-sniffer 60                            # écrit captures/zigbee.pcap
docker compose exec zigbee-coordinator python /app/coordinator.py --wireshark-keys  # affiche les clés
```

Il faut ensuite ajouter les clés dans *Edit › Preferences › Protocols › ZigBee › Pre-configured Keys*. Wireshark reconnaît alors toutes les couches et déchiffre les trames. Extrait de ce qu'il affiche pendant l'arrivée d'un nouvel objet dans le réseau :

```
Association Request, RFD
Association Response, PAN: 0x0433 Addr: 0x3a7d
Transport Key                     (clé réseau, chiffrée avec la clé issue de l'install code)
Device Announcement, Nwk Addr: 0x3a7d
Request Key
Transport Key                     (nouvelle clé de lien, propre à cet objet)
Verify Key
Confirm Key, SUCCESS
ZCL: Read Attributes Response     Measured Value: 18.73 [°C]
```

## Documentation

| Fichier | Contenu |
|---|---|
| [docs/scenarios.md](docs/scenarios.md) | les 5 scénarios de robustesse : comment ça marche et ce qu'on a mesuré |
| [docs/thread.md](docs/thread.md) | Thread : rôles, mise en service, CoAP, adresse stable, limites |
| [docs/zigbee.md](docs/zigbee.md) | Zigbee 3.0 : couches, sécurité (Trust Center, install codes, clés), objets endormis, clusters et attributs, vérification avec Wireshark |
| [docs/lorawan.md](docs/lorawan.md) | LoRaWAN : ChirpStack, provisionnement, OTAA, codec, classe A |
| [docs/plateforme.md](docs/plateforme.md) | topics et QoS, modèle de données commun, validation, dédoublonnage, états, API |
| [docs/securite.md](docs/securite.md) | ce qui est protégé (dont MQTT en TLS) et ce qui ne l'est pas |

## Organisation du dépôt

```
compose.yaml           tout le système
infra/                 secrets, Mosquitto, ChirpStack, Gateway Bridge
services/thread/       image OpenThread (simulation) et agent Python
services/zigbee/       pile Zigbee : coordinateur et équipements
services/lorawan/      nœuds, passerelles, provisionnement ChirpStack
services/platform/     backend FastAPI (backend/) et tableau de bord React (frontend/)
tools/                 selftest.py, lorawan_replay.py, zigbee_sniffer.py
docs/                  choix techniques et résultats des tests
```
