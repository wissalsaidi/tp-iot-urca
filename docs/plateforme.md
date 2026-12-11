# Plateforme — collecte, modèle commun, interrogation, tableau de bord

Tableau de bord : **http://localhost:8070** · documentation de l'API générée automatiquement : **http://localhost:8070/docs**

## Technologies

| Couche | Choix | Justification |
|---|---|---|
| Ingestion MQTT | Python, `paho-mqtt` | même langage que les simulateurs |
| API REST + temps réel | **FastAPI** + **Server-Sent Events** | API typée, documentation OpenAPI automatique ; SSE = flux serveur → navigateur avec reconnexion native (diapo 77) |
| Stockage | **PostgreSQL 16** (conteneur `platform-db`, séparé de celui de ChirpStack) | requêtes d'historique, contraintes, transactions ; isolation des données de la plateforme |
| Tableau de bord | **React 18 + Vite + Recharts** | composants, graphiques ; **compilé dans l'image Docker** (étape Node.js), la machine cible n'a besoin que de Docker. Interface sobre : un tableau par réseau, mini-courbe de température, panneau latéral avec l'historique des 4 mesures, fil d'activité (changements d'état, interrogations, rejets) |

Mode de comparaison : `http://localhost:8070/?mode=polling` remplace SSE par des requêtes HTTP toutes les 3 s.

## Hiérarchie de topics MQTT et QoS

| Topic | Émetteur → récepteur | QoS | Retenu |
|---|---|---|---|
| `iot/thread/<eui64>/telemetry` | nœud de bordure Thread → plateforme | 1 | non |
| `iot/thread/<eui64>/info` | nœud de bordure → plateforme | 1 | **oui** (annuaire : nom, rôle, ML-EID) |
| `cmd/thread/<eui64>/poll` | plateforme → nœud de bordure | 1 | non |
| `iot/thread/<eui64>/poll/status` | nœud de bordure → plateforme | 1 | non |
| `status/gateway/<nom>` | passerelle → tous | 1 | **oui** + LWT « offline » |
| `zigbee2mqtt/<nom>` | coordinateur → plateforme | 1 | non |
| `zigbee2mqtt/<nom>/get` (+ `/get/status`) | plateforme ⇄ coordinateur | 1 | non |
| `zigbee2mqtt/bridge/devices`, `bridge/state` | coordinateur → plateforme | 1 | **oui** (+ LWT) |
| `eu868/gateway/<id>/event/up`, `command/down` | Gateway Bridge ⇄ ChirpStack | 0 | non |
| `application/<app>/device/<devEui>/event/up` (`join`, `txack`, `log`) | ChirpStack → plateforme | 1 | non |
| `application/<app>/device/<devEui>/command/down` | plateforme → ChirpStack | 1 | non |

Tous les échanges MQTT passent par **TLS (port 8883)** : certificat du broker signé par une CA privée générée au démarrage, vérifié par chaque client (voir [securite.md](securite.md)).

Principes : un préfixe par réseau (les formats propres à chaque écosystème sont gardés : Zigbee2MQTT, ChirpStack), identifiant stable de l'objet dans le topic, pas de `/` initial, pas de donnée personnelle (diapo 64).

**QoS 1 pour les mesures et les commandes** : « au moins une fois » → pas de perte si un client ou le broker redémarre (sessions persistantes `clean_session=false`, persistance Mosquitto) ; les doublons possibles sont éliminés par la plateforme (ci-dessous). QoS 2 (4 messages par publication) n'apporte rien de plus puisque le dédoublonnage est fait de toute façon. **QoS 0** entre Gateway Bridge et ChirpStack : réglage d'origine de ChirpStack, une trame radio perdue est de toute façon possible, et le serveur gère les répétitions.

## Modèle de données commun

Table `measurements` (une ligne par mesure valide) :

| Champ | Thread | Zigbee | LoRaWAN |
|---|---|---|---|
| `network`, `node_id` | `thread`, EUI-64 | `zigbee`, adresse IEEE | `lorawan`, DevEUI |
| `ts` (horodatage) | réception par le nœud de bordure | réception par le coordinateur (`last_seen`) | réception par ChirpStack (`time`) |
| `temperature`, `humidity`, `pressure`, `battery` | CoAP JSON | attributs ZCL convertis | codec ChirpStack |
| qualité de liaison | `rssi` (routeur) / `lqi` 0-3 (enfant) | `lqi` 0-255 | `rssi`, `snr` meilleure passerelle, `gateways` = nombre de passerelles |
| `source` | push / poll | report / read | FPort 2 / FPort 3 |
| `dedup_key` | numéro de séquence `seq` | compteur de trames NWK | `DevAddr:FCnt` |

Autres tables : `nodes` (annuaire, dernière valeur, période estimée), `rejections`, `counters`, `polls`.

## Validation, rejets, dédoublonnage

Chaque message de mesure est **compté (reçu)**, puis :

1. **Validation** avant stockage et affichage : identifiant et nom (expression régulière, anti-injection), présence et type numérique des 4 mesures (`NaN`/`inf` refusés), plages du sujet : température −40…60 °C, humidité 0…100 %, pression 900…1100 hPa, batterie 0…100 %. Hors plage → **rejet journalisé** (table `rejections`, journal du conteneur, panneau « Messages rejetés ») et **compté**.
2. **Dédoublonnage** : même nœud + même `dedup_key` reçus dans les 10 dernières minutes → écarté et **compté**. Fenêtre plutôt que contrainte d'unicité définitive : les compteurs repartent légitimement de 0 (redémarrage Thread, nouveau join LoRaWAN). Exemple observé : une interrogation Thread renvoie la dernière mesure déjà reçue (même `seq`) → dédoublonnée.
3. **Stockage** horodaté puis diffusion SSE au tableau de bord.

Les requêtes SQL sont toutes paramétrées (pas d'injection), React échappe le texte affiché (pas de XSS).

## État des nœuds

Chaque nœud a son rythme : la plateforme **estime sa période d'émission** (moyenne glissante des intervalles entre mesures périodiques ; un intervalle > 2 périodes est une panne et n'est pas pris en compte).

L'état se calcule sur le **dernier message reçu du nœud, même rejeté** (colonne « Vu il y a ») : un nœud qui envoie une valeur hors plage est vivant. L'âge des valeurs affichées, lui, est celui de la dernière mesure valide.

* **en ligne** : dernier message il y a moins de 2 × période + 5 s
* **en retard** : moins de 4 × période + 10 s
* **perdu** : au-delà

Test du 17/11/2026 (thread-router-1, période 10 s) : arrêt à 11:04:11 → en retard à 11:04:28 → perdu à 11:04:55 → redémarrage à 11:05:00 → en ligne à 11:05:07.

## Interrogation (API identique pour tous les réseaux)

```
POST /api/nodes/{network}/{node_id}/poll   -> 202 {"id": "...", "state": "sent", ...}
GET  /api/polls/{id}                        -> état + historique horodaté + résultat
```

| État | Signification |
|---|---|
| `sent` (envoyée) | commande transmise à la passerelle / au serveur réseau |
| `pending` (en attente) | pas encore de réponse : objet endormi, retransmissions, ou attente du prochain uplink (LoRaWAN classe A) |
| `success` (réussie) | mesure reçue en réponse |
| `expired` (expirée) | délai dépassé |

| Réseau | Mécanisme | Délai d'expiration |
|---|---|---|
| Thread | GET CoAP confirmable sur l'ML-EID | 30 s (retransmissions CoAP ≈ 21 s, SED interroge son parent toutes les 15 s) |
| Zigbee | Read Attributes ZCL avec acquittement APS ; objet endormi : gardé par son parent jusqu'à son *Data Request* (7,68 s), 3 réessais APS | 35 s (4 × 7,68 s ≈ 31 s côté coordinateur) |
| LoRaWAN | downlink FPort 10 en file chez ChirpStack, réponse FPort 3 avec jeton | 2 × période estimée + 15 s |

La plateforme a le dernier mot : un chien de garde passe en `expired` toute demande dont l'échéance est dépassée, même si la passerelle ne répond plus.

**Redémarrage d'une passerelle** (coordinateur Zigbee, nœud de bordure Thread) : comme un vrai équipement, elle perd les requêtes qu'elle traitait (mémoire vive). La plateforme le voit par le LWT (`offline` puis `online`) :

* `offline` : les interrogations ouvertes restent `pending`, avec la raison affichée ;
* `online` : celles envoyées **avant** la coupure sont **renvoyées** avec un nouveau délai complet ; celles envoyées **pendant** la coupure ont été gardées par le broker (session persistante, QoS 1) et sont livrées à la reconnexion, sans doublon (le coordinateur ignore un identifiant de transaction déjà reçu).

Mesure : voir [zigbee.md](zigbee.md#redémarrage-du-coordinateur-pendant-une-interrogation).

## API

| Méthode | Chemin | Rôle |
|---|---|---|
| GET | `/api/nodes` | nœuds, état, âge, dernières valeurs, liaison |
| GET | `/api/nodes/{network}/{id}/history?limit=` | historique |
| POST | `/api/nodes/{network}/{id}/poll` | interrogation |
| GET | `/api/polls`, `/api/polls/{id}` | suivi des interrogations |
| GET | `/api/stats` | compteurs reçus / rejetés / dédoublonnés par réseau, état des passerelles |
| GET | `/api/rejections` | derniers rejets |
| GET | `/api/events` | flux SSE : `measurement`, `rejection`, `poll`, `nodes`, `stats`, `gateways` |

## Ce qui n'est pas protégé

* L'API et le tableau de bord n'ont **pas d'authentification** : ils sont publiés sur `127.0.0.1` uniquement (pas accessibles depuis le réseau).
* MQTT : TLS avec authentification des clients par mot de passe, pas par certificat client (TLS mutuel).
