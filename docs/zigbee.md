# Réseau Zigbee — choix et justification

Le protocole est respecté à l'octet près : une capture de la radio simulée s'ouvre dans **Wireshark**, qui reconnaît et déchiffre toutes les couches (voir « Vérification avec Wireshark »). Seule la couche physique est simulée.

## Couches

| Couche | Implémentation |
|---|---|
| PHY 802.15.4 | **Simulée** : UDP multicast (224.0.0.117:9100) sur le réseau Docker `zigbee-radio` ; 1 octet de « bilan de liaison » avant chaque trame simule le LQI |
| MAC IEEE 802.15.4-2006 | Format réel : *frame control*, numéro de séquence, PAN ID, adresses courtes / étendues, **FCS CRC-16**. **ACK** avec bit *frame pending*, 3 retransmissions. Commandes *Beacon Request*, *Beacon*, *Association Request / Response*, ***Data Request*** |
| NWK Zigbee PRO | En-tête réel (version 2, rayon, séquence, adresse IEEE source), **en-tête auxiliaire de sécurité** (compteur de trames, adresse source, numéro de clé), **AES-128-CCM\*, MIC 32 bits** (niveau 5, non transmis sur l'air, comme le prévoit la norme) |
| APS | Trames données / commande / **acquittement de bout en bout** ; **sécurité APS** pour les commandes de clé (*Transport Key*, *Request Key*, *Verify Key*, *Confirm Key*) |
| ZDO | *Device Announce* (cluster 0x0013) |
| ZCL | *Read Attributes* (0x00), *Read Attributes Response* (0x01), *Report Attributes* (0x0A) ; types `uint8` 0x20, `uint16` 0x21, `int16` 0x29, `enum8` 0x30, `char string` 0x42 |
| Passerelle MQTT | Format **Zigbee2MQTT** (cours, diapo 23), MQTT sur **TLS** |

Un conteneur = un équipement Zigbee.

## Équipements

| Conteneur | Type (capacités MAC) | Alimentation | Radio |
|---|---|---|---|
| `zigbee-coordinator` | Coordinateur + **Trust Center** | Secteur | Toujours allumée ; parent des objets endormis |
| `zigbee-router-1` | Routeur (FFD) | Secteur | Toujours allumée, rapport toutes les 10 s |
| `zigbee-sed-1` | Objet terminal endormi (RFD, *rx-on-when-idle* = 0) | Pile | *Data Request* toutes les 5 s, rapport toutes les 20 s |
| `zigbee-sed-2` | Objet terminal endormi | Pile | Réveil toutes les 60 s seulement (rapport + *Data Request*) |

Identité de chaque équipement : adresse **IEEE (EUI-64)** et **install code** de 128 bits, générés au premier démarrage par `secrets-init` (`/secrets/zigbee_<nom>.dev`), l'équivalent de l'étiquette imprimée sur un vrai produit. Adresse NWK 16 bits attribuée par le coordinateur (adressage stochastique de Zigbee PRO).

## Sécurité : Zigbee 3.0 avec install codes

Réseau **centralisé** : le coordinateur est le **Trust Center**.

| Clé | Origine | Usage |
|---|---|---|
| Clé réseau (128 bits) | Tirée au hasard par le Trust Center à la formation du réseau, gardée dans sa mémoire non volatile (`/data`). **N'est pas dans les secrets partagés** : les équipements ne la reçoivent que chiffrée | Chiffrement NWK de toutes les trames (AES-CCM\*, MIC 32 bits) |
| Clé de lien *install code* | `MMO-hash(install code ‖ CRC-16)` (hachage Matyas-Meyer-Oseas, AES-128). Connue de l'équipement et du Trust Center (l'installateur saisit l'install code) | Protéger l'envoi de la clé réseau au premier *join* |
| Clé de lien TC unique | Tirée au hasard par le Trust Center pour chaque équipement | Remplace la clé *install code* après le *join* (Zigbee 3.0) |
| Clés dérivées | *key-transport key* = HMAC-MMO(clé de lien, 0x00), *key-load key* = HMAC-MMO(clé de lien, 0x02) | Chiffrer une clé réseau / une clé de lien transportée |

Le calcul de la clé *install code* est vérifié avec le vecteur de test de la spécification : `83FED340…D505` + CRC `C3B5` → `66B69009 81E1EE3C A4206B6B 861C02BB`.

### Entrée dans le réseau (mesurée, journaux du coordinateur)

```
association of zigbee-sed-1 (0x00124b1f0708b33c, EndDevice) -> NWK 0x3a7d
Transport Key (network key) to zigbee-sed-1, encrypted with its install code link key
Device Announce from zigbee-sed-1 (NWK 0x3a7d): interview
Request Key from zigbee-sed-1: new unique TC link key sent (Transport Key, key-load key)
Verify Key from zigbee-sed-1: hash correct, unique TC link key in use
interview of zigbee-sed-1 done: URCA TP TP-THP-01
```

1. *Beacon Request* → *Beacon* (PAN ID, PAN ID étendu, association permise).
2. *Association Request* (capacités MAC) ; la réponse est toujours **indirecte** : l'équipement la récupère par un *Data Request*. Un équipement sans install code dans le Trust Center reçoit le statut `0x02` (*PAN access denied*).
3. **Transport Key** : clé réseau dans une commande APS chiffrée avec la *key-transport key* dérivée de la clé *install code*. La clé réseau ne passe jamais en clair (contrairement à un *join* avec la clé publique `ZigBeeAlliance09`, refusée ici).
4. *Device Announce* (diffusion, chiffrée avec la clé réseau).
5. **Mise à jour de la clé de lien** (Zigbee 3.0) : *Request Key* → *Transport Key* (nouvelle clé, chiffrée avec la *key-load key*) → *Verify Key* (empreinte HMAC-MMO(clé, 0x03)) → *Confirm Key*.
6. **Interview** (comme Zigbee2MQTT) : lecture du cluster Basic (fabricant, modèle, source d'alimentation).

Un équipement réinitialisé (volume effacé) ne connaît plus que son install code : le Trust Center, faute de *Device Announce*, retente avec la clé *install code* ; testé : le nœud rejoint seul et reçoit une nouvelle clé unique.

## Objets endormis : transmission indirecte

Un objet endormi garde sa radio coupée. Son **parent** (ici le coordinateur) garde les trames qui lui sont destinées dans une file **indirecte** ; l'objet, à chaque réveil, envoie un **MAC Data Request**. L'ACK porte le bit *frame pending* s'il y a des trames : l'objet laisse alors sa radio allumée et les récupère une par une.

* Une trame non récupérée dans **7,68 s** (`macTransactionPersistenceTime`) est supprimée par le parent.
* La couche APS demande un **acquittement de bout en bout** et réessaie (**3 réessais**, `apscMaxFrameRetries`).

Une interrogation d'un objet endormi dure donc au plus 4 × 7,68 s ≈ 31 s.

## Modèle clusters / attributs (endpoint 1, profil HA 0x0104)

| Cluster | ID | Attribut | ID | Type ZCL | Unité brute | Conversion |
|---|---|---|---|---|---|---|
| Basic (`genBasic`) | 0x0000 | ManufacturerName, ModelIdentifier, PowerSource | 0x0004, 0x0005, 0x0007 | string, string, enum8 | — | interview |
| Power Configuration (`genPowerCfg`) | 0x0001 | BatteryPercentageRemaining | 0x0021 | uint8 | 0,5 % | `% = brut / 2` |
| Temperature Measurement (`msTemperatureMeasurement`) | 0x0402 | MeasuredValue | 0x0000 | int16 | 0,01 °C | `°C = brut / 100` |
| Pressure Measurement (`msPressureMeasurement`) | 0x0403 | MeasuredValue | 0x0000 | int16 | 0,1 kPa | `hPa = brut` |
| Relative Humidity (`msRelativeHumidity`) | 0x0405 | MeasuredValue | 0x0000 | uint16 | 0,01 % | `% = brut / 100` |

Un équipement envoie un *Report Attributes* par cluster ; le coordinateur regroupe la rafale (fenêtre de 0,4 s) en un seul message d'état.

## Topics MQTT (format Zigbee2MQTT)

| Topic | Sens | Contenu |
|---|---|---|
| `zigbee2mqtt/bridge/state` | coordinateur → | `online` / `offline` (retenu, LWT) |
| `zigbee2mqtt/bridge/devices` | coordinateur → | équipements, adresses IEEE/NWK, type, fabricant, modèle, `interview_completed`, clusters (retenu) |
| `zigbee2mqtt/<nom>` | coordinateur → | état : `temperature`, `humidity`, `pressure`, `battery`, `linkquality`, `last_seen`, `frame_counter`, `source` (`report` ou `read`) |
| `zigbee2mqtt/<nom>/get` | → coordinateur | demande de lecture `{"transaction": "<id>"}` |
| `zigbee2mqtt/<nom>/get/status` | coordinateur → | `sent` → `pending` → `success` / `expired` |

## Interrogation = lecture d'attributs

Un *Read Attributes* par cluster de mesure, avec acquittement APS. Objet au radio allumée : remis directement (ACK MAC). Objet endormi : mis dans la file indirecte du parent → `pending`, puis `success` au prochain *Data Request*, ou `expired` après 4 tentatives sans réveil.

Mesures (11/12/2026) :

| Équipement | Résultat |
|---|---|
| `zigbee-router-1` | `sent` → `success` immédiat |
| `zigbee-sed-1` | `sent` → `pending` → `success` en 5 s (*Data Request* suivant) |
| `zigbee-sed-2` | `sent` → `pending` → 3 réessais APS → `expired` (dort 60 s), ou `success` s'il se réveille dans les 31 s |

## Redémarrage du coordinateur pendant une interrogation

Comme un vrai coordinateur, la file indirecte et les requêtes en cours sont en mémoire vive : **elles sont perdues** au redémarrage. La configuration du réseau (clés, PAN ID, table des équipements, compteurs de trames) est en mémoire non volatile : les équipements ne refont pas de *join*.

La plateforme voit la coupure par le LWT (`zigbee2mqtt/bridge/state` = `offline`) et **renvoie la demande** quand le coordinateur revient (`online`), avec un nouveau délai complet. Les demandes faites pendant la coupure n'ont pas besoin d'être renvoyées : le broker les garde (session persistante, QoS 1). Une réponse qui arrive après le redémarrage sans demande en cours est quand même publiée, comme le fait Zigbee2MQTT.

Mesure (11/12/2026, `zigbee-sed-2`, coordinateur redémarré 3 s après la demande) :

```
18:56:54.850  sent
18:56:54.921  pending  sleepy device: request kept by its parent (indirect transmission)
18:57:01.565  pending  zigbee-coordinator offline: a request it was handling is lost; it will be sent again
18:57:05.318  pending  zigbee-coordinator back online: request sent again
18:57:27.866  success
```

## Protection contre le rejeu et la falsification

Le compteur de trames NWK de chaque émetteur doit croître strictement, **dans les deux sens** : le coordinateur vérifie celui des équipements, les équipements celui du coordinateur. Les compteurs (NWK et APS) sont **réservés par blocs de 1000 et persistés** : un redémarrage ne réutilise jamais une valeur.

Test reproductible (un attaquant à portée radio capture une trame et la réémet) :

```
docker compose --profile test run --rm zigbee-sniffer replay zigbee-router-1
```

```
frame from zigbee-router-1 dropped: frame counter 154 <= 157 (replay or duplicate)
frame dropped: MIC check failed          (copie avec un octet chiffré modifié)
```

`frame_counter` est aussi transmis à la plateforme comme clé de dédoublonnage.

## Vérification avec Wireshark

```
docker compose --profile test run --rm zigbee-sniffer 60                       # -> captures/zigbee.pcap
docker compose exec zigbee-coordinator python /app/coordinator.py --wireshark-keys
```

Ouvrir `captures/zigbee.pcap` dans Wireshark, saisir les clés dans *Edit › Preferences › Protocols › ZigBee › Pre-configured Keys* (ordre `Normal`). Sans clé, le sniffer ne voit que l'en-tête et le compteur : la charge utile est illisible.

Résultat (capture du 11/12/2026, 189 trames, analysée par `tshark`) : `IEEE 802.15.4 → ZigBee NWK → APS → ZCL / ZDP`, FCS correct, toutes les trames déchiffrées ; Wireshark reconnaît *Transport Key* (clé réseau, *key-transport key*), *Request Key*, *Transport Key* (clé de lien, *key-load key*), *Verify Key*, *Confirm Key SUCCESS*, *Device Announcement*, *Read Attributes Response* avec `Measured Value: 18.73 °C`.

## Limites

* PHY simulée : pas de perte radio, pas de CSMA-CA ; le LQI est simulé.
* Pas de maillage ni de routage multi-saut : tous les équipements ont le coordinateur pour parent (pas de table de routage, pas de *Link Status*).
* Pas de *Configure Reporting* : la période de rapport est fixée dans l'équipement.
* Pas de rotation de la clé réseau (*Switch Key*) : un équipement compromis permet de déchiffrer le trafic jusqu'au changement de clé.
* Les fichiers d'install codes sont dans le volume de secrets commun : un conteneur compromis peut lire ceux des autres (sur un vrai produit, chaque install code est dans son équipement).
