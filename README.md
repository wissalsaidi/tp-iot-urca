# TP IoT : supervision de capteurs sur trois réseaux simulés

Master 2 DAS · Université de Reims Champagne-Ardenne · binôme Wissal / Assia

Plateforme qui supervise des capteurs **LoRaWAN**, **Zigbee** et **Thread** entièrement simulés dans Docker : collecte via MQTT sur TLS, validation, dédoublonnage, stockage, interrogation des nœuds à la demande et tableau de bord en temps réel.

## Démarrage

Prérequis : **Docker** uniquement (Docker Desktop sous Windows / macOS).

```bash
docker compose up -d --build
```

Aucune autre action. Le premier lancement télécharge les images et compile OpenThread (5 à 10 min, Internet nécessaire pour ce build uniquement) ; ensuite tout s'exécute en local. Environ 3 min après le démarrage, les 9 capteurs sont en ligne.

| Adresse | Contenu |
|---|---|
| http://localhost:8070 | **Tableau de bord** (architecture en direct, nœuds, interrogations, journal) |
| http://localhost:8070/docs | Documentation interactive de l'API (OpenAPI) |
| http://localhost:8085 | Interface ChirpStack — utilisateur `admin`, mot de passe : `docker compose exec mosquitto cat /secrets/chirpstack_admin.pw` |

**Bases de données (optionnel)** : `docker compose --profile tools up -d adminer`, puis

* http://localhost:8090 : base de la **plateforme** (mesures, nœuds, rejets, compteurs, interrogations)
* http://localhost:8090/?pgsql=postgres&username=chirpstack&db=chirpstack&ns=public : base de **ChirpStack**

Connexion automatique (extension `infra/adminer/tp-autologin.php` qui lit les mots de passe générés) ; outil de développement publié sur `127.0.0.1` uniquement, absent d'un `docker compose up` normal.

Arrêt : `docker compose down` (les données sont conservées) · remise à zéro complète : `docker compose down -v`.

## Vérification automatique

```bash
docker compose --profile test run --rm selftest
```

Vérifie, en passant uniquement par le broker MQTT : passerelles en ligne, mesures reçues des 9 nœuds, interrogation réussie sur chaque nœud. Doit se terminer par `ALL CHECKS PASSED` (≈ 2 min, à cause de la classe A LoRaWAN).

## Architecture

```
 Thread (OpenThread réel)    thread-router-1, thread-med-1, thread-sed-1 ─CoAP/IPv6─► thread-br ──────────────┐
 Zigbee 3.0 (trames réelles) zigbee-router-1, zigbee-sed-1, zigbee-sed-2 ─radio─────► zigbee-coordinator ─────┤
 LoRaWAN (trames réelles)    lorawan-node-1..3 ─radio─► lorawan-gw-1, -gw-2 ─UDP Semtech─► Gateway Bridge ─► ChirpStack ─┤
                                                                                              Mosquitto (TLS 8883, auth + ACL)
                                                                                                             │
                                                     platform : ingestion → validation → dédoublonnage → PostgreSQL
                                                                API REST + SSE → tableau de bord React
```

| Conteneur(s) | Rôle |
|---|---|
| `secrets-init` | génère tous les secrets au premier démarrage (rien dans Git) : mots de passe, certificats TLS du broker, install codes Zigbee, clés LoRaWAN |
| `mosquitto` | broker MQTT **sur TLS uniquement** (8883), un compte par composant, droits par topic |
| `thread-br`, `thread-router-1`, `thread-med-1`, `thread-sed-1` | réseau Thread : OpenThread en simulation, un conteneur par nœud |
| `zigbee-coordinator`, `zigbee-router-1`, `zigbee-sed-1`, `zigbee-sed-2` | réseau Zigbee 3.0 : trames 802.15.4 / NWK / APS / ZCL réelles (lisibles dans Wireshark), Trust Center avec install codes, transmission indirecte vers les objets endormis ; passerelle au format Zigbee2MQTT |
| `chirpstack`, `chirpstack-gateway-bridge`, `postgres`, `redis` | serveur réseau LoRaWAN ChirpStack v4 |
| `lorawan-provision` | configure ChirpStack par son API puis s'arrête |
| `lorawan-gw-1`, `lorawan-gw-2`, `lorawan-node-1..3` | passerelles (Semtech UDP) et objets classe A |
| `platform`, `platform-db` | plateforme FastAPI + React, base PostgreSQL |

## Scénarios de robustesse

| Scénario | Commande | Résultat attendu |
|---|---|---|
| Arrêt d'un nœud | `docker compose stop thread-router-1` puis `start` | En retard (≈ 25 s), perdu (≈ 50 s), puis en ligne quelques secondes après le redémarrage |
| Redémarrage du broker | `docker compose restart mosquitto` | Passerelles et plateforme reconnectées seules en ≈ 1 s |
| Message reçu par deux passerelles | (permanent) | Chaque uplink est reçu par `lorawan-gw-1` et `-gw-2`, une seule mesure : colonne Liaison « 2 passerelles » |
| Rejeu d'une trame LoRaWAN | `docker compose --profile test run --rm lorawan-replay lorawan-node-2 8` | Trame rejetée par ChirpStack (`UPLINK_F_CNT_RETRANSMISSION`) : visible dans l'onglet **Journal** du tableau de bord, aucune mesure enregistrée en double |
| Rejeu d'une trame Zigbee | `docker compose --profile test run --rm zigbee-sniffer replay zigbee-router-1` | Copie rejetée (compteur de trames), copie modifiée rejetée (MIC) : `docker compose logs zigbee-coordinator` |
| Interrogation d'un nœud endormi | bouton « Interroger » sur `thread-sed-1`, `zigbee-sed-1/2` ou un nœud LoRaWAN | `envoyée → en attente → réussie`, ou `expirée` si le nœud dort plus longtemps que le délai ; si le coordinateur redémarre pendant l'attente, la demande est renvoyée à son retour |

**Capture Zigbee pour Wireshark** : `docker compose --profile test run --rm zigbee-sniffer 60` → `captures/zigbee.pcap` ; clés à saisir dans Wireshark : `docker compose exec zigbee-coordinator python /app/coordinator.py --wireshark-keys`.

## Interrogation d'un nœud (API)

```bash
curl -X POST http://localhost:8070/api/nodes/{réseau}/{identifiant}/poll   # même requête pour les 3 réseaux
curl http://localhost:8070/api/polls/{id}                                  # sent → pending → success | expired
```

## Documentation

| Fichier | Contenu |
|---|---|
| [docs/scenarios.md](docs/scenarios.md) | Les 5 scénarios de robustesse : mécanisme, résultats mesurés, déroulé pour la vidéo |
| [docs/thread.md](docs/thread.md) | Thread : rôles, mise en service, CoAP, adresse stable, limites |
| [docs/zigbee.md](docs/zigbee.md) | Zigbee 3.0 : couches, **sécurité (Trust Center, install codes, clés)**, transmission indirecte, **modèle clusters / attributs**, topics, anti-rejeu, vérification Wireshark |
| [docs/lorawan.md](docs/lorawan.md) | LoRaWAN : ChirpStack, provisionnement, OTAA, codec, classe A, scénarios |
| [docs/plateforme.md](docs/plateforme.md) | **Topics et QoS justifiés**, modèle de données commun, validation, dédoublonnage, états, délais, API |
| [docs/securite.md](docs/securite.md) | Mesures de sécurité (dont **MQTT sur TLS**) et **liste de ce qui n'est pas protégé** |

## Arborescence

```
compose.yaml               tout le système
infra/                     secrets, Mosquitto, ChirpStack, Gateway Bridge
services/thread/           image OpenThread (simulation) + agent Python
services/zigbee/           pile Zigbee simplifiée : coordinateur et équipements
services/lorawan/          nœuds, passerelles, provisionnement ChirpStack
services/platform/         backend FastAPI (backend/) et tableau de bord React (frontend/)
tools/                     selftest.py, lorawan_replay.py, zigbee_sniffer.py (capture pcap, rejeu)
docs/                      choix et justifications
```
