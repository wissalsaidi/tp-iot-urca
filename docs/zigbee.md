# Réseau Zigbee — choix et justification

## Ce qui est réel / simulé

| Élément | Implémentation |
|---|---|
| Radio IEEE 802.15.4 | Simulée : UDP multicast (224.0.0.117:9100) sur le réseau Docker `zigbee-radio`, 1 octet de « bilan de liaison » simule le LQI |
| Couche NWK | Simplifiée : en-tête 17 octets (type, adresse NWK destination/source 16 bits, adresse IEEE source 64 bits, compteur de trames 32 bits) |
| Sécurité NWK | **AES-128-CCM, MIC de 32 bits** (niveau de sécurité Zigbee 5). Nonce = IEEE source + compteur + contrôle de sécurité, en-tête authentifié |
| APS | endpoint (1) + cluster (2) + profil Home Automation 0x0104 |
| ZCL | **Encodage binaire réel** : en-tête ZCL, commandes *Read Attributes* (0x00), *Read Attributes Response* (0x01), *Report Attributes* (0x0A), types ZCL `uint8` 0x20, `uint16` 0x21, `int16` 0x29 |
| Passerelle MQTT | Format **Zigbee2MQTT** (cours, diapo 23) |

Un conteneur = un équipement Zigbee.

## Équipements

| Conteneur | Type | Alimentation | Sommeil |
|---|---|---|---|
| `zigbee-coordinator` | Coordinateur (Trust Center) | Secteur | Non |
| `zigbee-router-1` | Routeur | Secteur | Non, rapport toutes les 10 s |
| `zigbee-sed-1` | Objet terminal | Pile | Oui : réveil toutes les 20 s, radio allumée 5 s |
| `zigbee-sed-2` | Objet terminal | Pile | Oui : réveil toutes les 60 s, radio allumée 5 s |

Adresses : IEEE 64 bits tirée au premier démarrage puis conservée (équivalent de l'EUI-64 gravée en usine) ; adresse NWK 16 bits attribuée par le coordinateur à l'entrée dans le réseau.

## Modèle clusters / attributs (endpoint 1, profil HA 0x0104)

| Cluster | ID | Attribut | ID | Type ZCL | Unité brute | Conversion |
|---|---|---|---|---|---|---|
| Basic (`genBasic`) | 0x0000 | — | — | — | — | identification |
| Power Configuration (`genPowerCfg`) | 0x0001 | BatteryPercentageRemaining | 0x0021 | uint8 | 0,5 % | `% = brut / 2` |
| Temperature Measurement (`msTemperatureMeasurement`) | 0x0402 | MeasuredValue | 0x0000 | int16 | 0,01 °C | `°C = brut / 100` |
| Pressure Measurement (`msPressureMeasurement`) | 0x0403 | MeasuredValue | 0x0000 | int16 | 0,1 kPa | `hPa = brut` |
| Relative Humidity (`msRelativeHumidity`) | 0x0405 | MeasuredValue | 0x0000 | uint16 | 0,01 % | `% = brut / 100` |

Unités et identifiants conformes à la *Zigbee Cluster Library*. Un équipement envoie un *Report Attributes* par cluster ; le coordinateur regroupe la rafale (fenêtre de 0,4 s) en un seul message d'état.

## Entrée dans le réseau

1. L'équipement émet une *Join Request* (adresse NWK 0xFFFE) avec ses capacités MAC et son nom.
2. Le coordinateur attribue une adresse NWK 16 bits (table IEEE → NWK persistée) et répond par une *Join Response*.
3. L'équipement se réannonce toutes les 5 min (équivalent du *device announce*).

Clé réseau : générée au premier démarrage par `secrets-init`, **pré-installée** dans chaque équipement (rôle des *install codes* de Zigbee 3.0 ; elle n'est jamais transmise en clair, contrairement à l'arrivée d'un objet avec la clé publique `ZigBeeAlliance09`).

## Topics MQTT (format Zigbee2MQTT)

| Topic | Sens | Contenu |
|---|---|---|
| `zigbee2mqtt/bridge/state` | coordinateur → | `online` / `offline` (retenu, LWT) |
| `zigbee2mqtt/bridge/devices` | coordinateur → | liste des équipements, adresses IEEE/NWK, clusters (retenu) |
| `zigbee2mqtt/<nom>` | coordinateur → | état : `temperature`, `humidity`, `pressure`, `battery`, `linkquality`, `last_seen`, `frame_counter`, `source` (`report` ou `read`) |
| `zigbee2mqtt/<nom>/get` | → coordinateur | demande de lecture `{"transaction": "<id>"}` |
| `zigbee2mqtt/<nom>/get/status` | coordinateur → | `sent` → `pending` → `success` / `expired` |

## Interrogation = lecture d'attributs

Le coordinateur envoie un *Read Attributes* pour chacun des 4 clusters et répète toutes les 2 s les lectures sans réponse. Un objet endormi a la radio coupée : **la lecture échoue tant qu'il dort** (trame perdue), d'où l'état `pending`. Si l'objet se réveille avant 25 s → `success`, sinon `expired`.

Mesures (test du 16/11/2026) :

| Équipement | Résultat |
|---|---|
| `zigbee-router-1` | `sent` → `success` en 0,01 s |
| `zigbee-sed-1` | `sent` → `pending` → `success` en 10 s (au réveil) |
| `zigbee-sed-2` arrêté | `sent` → `pending` → `expired` après 25 s |

## Protection contre le rejeu

Le compteur de trames NWK de chaque équipement doit croître strictement. Il est **réservé par blocs de 1000 et persisté** dans le volume de l'équipement : un redémarrage ne réutilise jamais une valeur. Test : capture d'une trame sur la radio puis réémission → `dropped: frame counter 49 <= 52 (replay or duplicate)` ; copie modifiée d'un octet → `MIC check failed`.

`frame_counter` est aussi transmis à la plateforme comme clé de dédoublonnage.

## Limites

* Pas de maillage ni de routage multi-saut : tous les équipements entendent le coordinateur.
* Pas de mise en mémoire des trames par un parent pour les objets endormis (en Zigbee réel, le parent garde la trame ~7,7 s) : la lecture est répétée par le coordinateur.
* La clé réseau est commune à tous les équipements (comme en Zigbee) : un équipement compromis permet de déchiffrer tout le trafic.
* Les équipements ne vérifient pas le compteur des trames du coordinateur.
