# Réseau LoRaWAN — choix et justification

## Ce qui est réel / simulé

| Élément | Implémentation |
|---|---|
| Serveur réseau | **ChirpStack v4.19.2** réel (+ PostgreSQL 16, Redis 7), dans Docker |
| Gateway Bridge | **ChirpStack Gateway Bridge 4.1.2** réel : protocole UDP Semtech ⇄ MQTT |
| Passerelles | 2 passerelles simulées (Python) parlant le **vrai protocole Semtech UDP** (PUSH_DATA, PULL_DATA, PULL_RESP, TX_ACK) |
| Trames LoRaWAN | **Réelles**, LoRaWAN 1.0.3 : OTAA, chiffrement AES-128 (AppSKey), MIC AES-CMAC (NwkSKey), compteurs FCnt |
| Radio LoRa | Simulée : UDP multicast sur le réseau Docker `lorawan-radio` (fréquence, data rate, PHYPayload) ; RSSI/SNR calculés par passerelle |
| Mesures | Marche aléatoire + valeurs hors plage injectées (3 %) |

## Composants (conteneurs)

| Conteneur | Rôle |
|---|---|
| `postgres`, `redis` | base et cache de ChirpStack (réseau Docker `lorawan-core`, interne) |
| `chirpstack` | serveur réseau + serveur d'application, interface web sur http://localhost:8085 |
| `chirpstack-gateway-bridge` | reçoit l'UDP Semtech des passerelles (port 1700), publie sur MQTT `eu868/gateway/...` |
| `lorawan-provision` | configure ChirpStack par l'**API gRPC** au démarrage, puis s'arrête |
| `lorawan-gw-1`, `lorawan-gw-2` | passerelles simulées (EUI `0016c001ff100001` / `...02`) |
| `lorawan-node-1..3` | objets classe A ; période 30 s (1, 2) et 60 s (3) |

## Provisionnement automatique (API ChirpStack)

À chaque démarrage, `lorawan-provision` (idempotent) :

1. se connecte en `admin/admin` au premier lancement et **remplace ce mot de passe par défaut** par un mot de passe généré (`/secrets/chirpstack_admin.pw`) ;
2. crée le tenant, les **2 passerelles**, le **profil d'objet** (EU868, LoRaWAN 1.0.3, OTAA, classe A, ADR désactivé, **codec JavaScript**), l'application, les 3 objets ;
3. enregistre la **clé AppKey propre à chaque objet** (générée par `secrets-init`, jamais dans Git) ;
4. écrit l'identifiant d'application dans le volume des secrets (utilisé pour le topic de downlink).

Connexion à l'interface web : utilisateur `admin`, mot de passe affiché par
`docker compose exec mosquitto cat /secrets/chirpstack_admin.pw`.

## Activation OTAA

Join Request (DevEUI, JoinEUI, DevNonce, MIC calculé avec l'AppKey) → ChirpStack vérifie le MIC et que le **DevNonce n'a jamais servi** → Join Accept chiffré, reçu dans la fenêtre RX1 (+5 s) → l'objet vérifie le MIC et dérive NwkSKey / AppSKey. Le DevNonce est persisté dans le volume de l'objet : après un redémarrage, l'objet refait un join avec un DevNonce supérieur.

## Charge utile et codec

FPort 2 (mesure périodique), 7 octets, big-endian (comme l'exemple du cours, diapo 47) :

| Octets | Champ | Type | Unité |
|---|---|---|---|
| 0-1 | température | int16 | 0,01 °C |
| 2-3 | humidité | uint16 | 0,01 % |
| 4-5 | pression | uint16 | 0,1 hPa |
| 6 | batterie | uint8 | % |

FPort 3 (réponse à une interrogation) : jeton de 2 octets puis les 7 octets ci-dessus.
Le codec JavaScript installé dans le profil (`services/lorawan/app/provision.py`) produit `{temperature, humidity, pressure, battery[, poll_token]}`.

## Interrogation (classe A)

1. La plateforme publie sur `application/<app>/device/<devEui>/command/down` : FPort 10, charge `01` + jeton 16 bits.
2. ChirpStack met le message **en file d'attente** : l'objet a la radio coupée.
3. Au **prochain uplink** de l'objet, ChirpStack programme le downlink à `tmst + 1 s` (RX1) ; la passerelle choisie l'émet exactement à cet instant (événement `txack`).
4. L'objet, qui n'écoute que dans RX1/RX2, reçoit la commande et répond par un uplink FPort 3 portant le jeton.

Mesure du 17/11/2026 : commande en file à 09:17:59, uplink de l'objet à 09:18:16, downlink en RX1, réponse (jeton 4242) à 09:18:20. Délai = jusqu'à une période d'émission + ~4 s → expiration conseillée : **2 × période + 15 s**.

## Topics MQTT

| Topic | Producteur | Contenu |
|---|---|---|
| `eu868/gateway/<gwId>/event/up` | Gateway Bridge | trame brute reçue par une passerelle (protobuf) |
| `eu868/gateway/<gwId>/command/down` | ChirpStack | downlink à émettre |
| `application/<app>/device/<devEui>/event/up` | ChirpStack | uplink **dédoublonné**, déchiffré, décodé (`object`), liste des passerelles (`rxInfo` avec RSSI/SNR) |
| `application/<app>/device/<devEui>/event/join`, `txack`, `log` | ChirpStack | activation, downlink émis, erreurs |
| `application/<app>/device/<devEui>/command/down` | plateforme | interrogation |

## Scénarios du sujet

**Message reçu par deux passerelles → une seule mesure.** Chaque uplink est reçu par les 2 passerelles (RSSI différents). ChirpStack regroupe les copies reçues dans la fenêtre de dédoublonnage (200 ms) : un seul événement `up`, dont `rxInfo` liste les 2 passerelles. Exemple : `rxInfo = [(gw-1, -89 dBm, 6,9 dB), (gw-2, -98 dBm, 2,6 dB)]`.

**Rejeu d'une trame → rejetée.** `docker compose --profile test run --rm lorawan-replay lorawan-node-2 8` capture un uplink sur la radio et le réémet 8 s plus tard. ChirpStack le rejette et publie l'événement :
`log WARNING UPLINK_F_CNT_RETRANSMISSION « Uplink was flagged as re-transmission / frame-counter did not increment » (f_cnt_up 8)`. Aucune mesure n'est créée. La plateforme s'abonne aux événements `log` de ChirpStack : le rejet apparaît dans l'onglet **Journal** du tableau de bord et dans le compteur « rejetés » LoRaWAN (ChirpStack ne l'écrit pas dans son journal au niveau `info`).

Note : sur 176 mesures LoRaWAN observées, 173 ont été reçues par les 2 passerelles ; les 3 autres datent du démarrage (seconde passerelle pas encore lancée) et d'un redémarrage volontaire de ChirpStack.

## Sécurité / limites

* Clés propres à chaque objet (AppKey), générées au démarrage ; mot de passe `admin` de ChirpStack remplacé ; secret de signature des jetons de l'API généré.
* ChirpStack et le Gateway Bridge tournent en utilisateur non privilégié (`nobody`).
* Interface web publiée sur `127.0.0.1` uniquement.
* Lien passerelle → Gateway Bridge en UDP Semtech **non authentifié, non chiffré** (limite connue du protocole ; Basics Station + TLS serait la version sûre).
* Pas de modèle de propagation : toutes les passerelles reçoivent tous les objets ; temps d'antenne et duty cycle non simulés ; ADR désactivé.
* Les objets refont un join à chaque redémarrage (session non persistée), ce qui remet FCnt à 0 de façon légitime.
