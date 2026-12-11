# Scénarios de robustesse

Les cinq scénarios demandés par le sujet, avec la commande qui les déclenche, le mécanisme qui produit le comportement attendu et le résultat mesuré sur la plateforme en fonctionnement.

Mesures du **25/11/2026** (scénarios 1 à 4), complétées le **11/12/2026** après le passage de MQTT en TLS et du Zigbee au format réel Zigbee 3.0 (scénarios 2, 4 et 5). Pile complète lancée par `docker compose up -d --build`, résultats lus par l'API de la plateforme (`/api/nodes`, `/api/stats`, `/api/polls`, `/api/rejections`) et dans sa base PostgreSQL.

| # | Scénario | Comportement attendu | Résultat mesuré |
|---|---|---|---|
| 1 | Arrêt d'un nœud | État perdu, puis retour en ligne | En retard à 29 s, perdu à 53 s, en ligne **2 s** après le redémarrage |
| 2 | Redémarrage du broker | Reprise sans intervention | Tous les clients reconnectés seuls (TLS compris) en 1 à 4 s, mesures des 3 réseaux à nouveau stockées après 7 à 10 s |
| 3 | Message reçu par deux passerelles LoRaWAN | Une seule mesure conservée | Uplinks reçus par 2 passerelles, **0 doublon** stocké sur 24 h |
| 4 | Rejeu d'une trame LoRaWAN | Trame rejetée | Rejet `UPLINK_F_CNT_RETRANSMISSION` par ChirpStack, journalisé et compté ; même test en Zigbee : trame rejouée et trame modifiée rejetées |
| 5 | Interrogation d'un nœud endormi | Attente ou expiration signalée | `en attente` puis `réussie` (Thread, Zigbee, LoRaWAN) ; `expirée` pour `zigbee-sed-2` ; coordinateur redémarré pendant l'attente : demande renvoyée, `réussie` |

---

## 1. Arrêt d'un nœud

**Commande**

```bash
docker compose stop thread-router-1
# attendre que le nœud passe « Perdu » sur le tableau de bord
docker compose start thread-router-1
```

**Mécanisme.** La plateforme ne reçoit aucun message « je suis mort » d'un capteur : un nœud arrêté se tait, simplement. L'état est donc déduit de l'**âge du dernier message entendu** (même rejeté), comparé au rythme d'émission propre à chaque nœud :

* la période `p` de chaque nœud est estimée en continu (moyenne mobile exponentielle des intervalles entre deux mesures, `0,7 × ancienne + 0,3 × nouvel intervalle`) ; une valeur par défaut par réseau sert tant qu'elle n'est pas connue (Thread 10 s, Zigbee 20 s, LoRaWAN 30 s) ;
* **en ligne** si l'âge ≤ `2p + 5 s`, **en retard** jusqu'à `4p + 10 s`, **perdu** au-delà.

Un seuil par nœud évite deux erreurs : déclarer perdu un objet LoRaWAN qui émet lentement, ou mettre une minute à voir qu'un routeur Thread (10 s) ne répond plus. Le seuil « en retard » tolère un message manqué sans fausse alerte.

Au redémarrage, le conteneur relance OpenThread, le nœud rejoint le réseau Thread (rôle reconstruit, même EUI-64) et reprend ses envois CoAP ; le premier message reçu le remet **en ligne**. Aucune action n'est nécessaire côté plateforme. La politique `restart: unless-stopped` relance aussi automatiquement un conteneur qui plante (le `stop` manuel, lui, est respecté).

**Mesure** (`thread-router-1`, période estimée ≈ 10 s, seuils 25 s / 49 s) :

| Temps | Événement |
|---|---|
| 0 s | en ligne |
| 5 s | conteneur arrêté |
| 29 s | **en retard** |
| 53 s | **perdu** |
| 56 s | conteneur redémarré |
| 58 s | **en ligne** (+2 s) |

Les instants observés sont les seuils plus le temps écoulé depuis le dernier message avant l'arrêt et la granularité de lecture (2 s). Chaque transition apparaît en direct dans le panneau **Activité** et en notification.

**Défaut trouvé pendant ce test, puis corrigé.** Avant le test, 5 nœuds sur 9 restaient affichés « perdu » alors qu'ils émettaient normalement : leur période estimée était **négative** (jusqu'à −20 000 s), donc leurs seuils aussi. Cause : des messages QoS 1 mis en file par le broker pendant une mise en veille du PC hôte (sessions persistantes, jusqu'à 10 000 messages en file) ont été livrés **jusqu'à 8 h plus tard**, avec leur horodatage d'origine. Un message plus ancien que le précédent donnait un intervalle négatif, qui entrait dans la moyenne ; une fois la période négative, la règle « un trou de plus de 2 périodes est une panne » ne pouvait plus la corriger. Correction : un message plus ancien que la dernière mesure n'est plus un échantillon de rythme (il est stocké, mais ignoré pour la période), une période ≤ 0 n'est jamais utilisée, et les valeurs corrompues sont réparées au démarrage de la plateforme.

---

## 2. Redémarrage du broker

**Commande**

```bash
docker compose restart mosquitto
```

**Mécanisme.** Tous les composants (passerelle Thread, coordinateur Zigbee, ChirpStack, Gateway Bridge, plateforme) sont des clients MQTT **sur TLS** conçus pour survivre à une coupure :

* **reconnexion automatique** avec attente progressive (1 s, puis jusqu'à 30 s) ;
* **sessions persistantes** (`clean_session = false`) : le broker garde les abonnements et les messages QoS 1 destinés à un client absent ;
* **persistance du broker** (`persistence true`, sauvegarde toutes les 30 s) : sessions et messages retenus survivent au redémarrage de Mosquitto lui-même ;
* **QoS 1** pour les mesures et les interrogations : un message non acquitté est renvoyé après la reconnexion ;
* **testament MQTT (LWT)** sur les topics d'état des passerelles : si une passerelle disparaît, le broker publie `offline` à sa place et le tableau de bord l'affiche en rouge.

Les messages qui arrivent pendant la coupure sont soit renvoyés par l'émetteur (QoS 1), soit perdus si l'émetteur ne les avait pas encore remis au broker. Une mesure perdue n'est pas grave : la suivante arrive à la période suivante, et l'état du nœud n'a pas le temps de passer « en retard ».

**Mesure**

| Temps | Événement |
|---|---|
| 0 s | `docker compose restart mosquitto` |
| 1,8 s | broker redémarré |
| < 1 s après | `MQTT connected` dans les journaux du coordinateur Zigbee, de la passerelle Thread et de la plateforme (même seconde) |
| 7,0 s | première nouvelle mesure Zigbee stockée |
| 8,0 s | première nouvelle mesure Thread stockée |
| 10,0 s | première nouvelle mesure LoRaWAN stockée |

Refait le 11/12/2026 avec TLS : Gateway Bridge, ChirpStack, plateforme, passerelle Thread et coordinateur Zigbee reconnectés entre 1 et 4 s après le redémarrage (`MQTT connected over TLS`), sans intervention.

Le délai avant les premières mesures correspond à la période d'émission des nœuds, pas à la reconnexion. Aucun nœud n'est passé « en retard ».

---

## 3. Message reçu par deux passerelles LoRaWAN

**Commande** : aucune, le scénario est permanent. Les deux passerelles simulées (`lorawan-gw-1`, `lorawan-gw-2`) reçoivent chaque trame émise par les objets, avec des RSSI/SNR différents, et la transmettent chacune à ChirpStack.

**Mécanisme**, en deux étages :

1. **ChirpStack** regroupe les copies d'une même trame reçues pendant sa fenêtre de dédoublonnage (`deduplication_delay = 200 ms`) et ne publie **qu'un seul** événement `up`, dont `rxInfo` liste les passerelles qui l'ont reçue (exemple : `gw-1 −89 dBm / 6,9 dB`, `gw-2 −98 dBm / 2,6 dB`). Le nombre de passerelles est conservé avec la mesure (colonne **Liaison** : « 2 passerelles »).
2. **La plateforme** applique ensuite son propre dédoublonnage, commun aux trois réseaux : chaque mesure porte une clé (`fcnt:<DevAddr>:<FCnt>` en LoRaWAN, compteur de trame NWK en Zigbee, numéro de séquence en Thread) ; une clé déjà vue pour ce nœud dans les 10 dernières minutes est écartée et comptée dans « doublons ». C'est un filet de sécurité contre une livraison MQTT en double (QoS 1 = « au moins une fois »). Une fenêtre de temps plutôt qu'une clé unique définitive, car les compteurs repartent légitimement de 0 après un redémarrage ou un nouveau *join*.

**Mesure** (base de la plateforme)

| DevEUI | Passerelles | Mesures (dernière heure) |
|---|---|---|
| `2451a2e65aff7631` | 2 | 65 |
| `f2c0d73009955f3a` | 2 | 63 |
| `49e9cd97ce454ab2` | 2 | 32 |
| `49e9cd97ce454ab2` | 1 | 1 (07:27 UTC) |

Sur 24 h : **0** clé `(nœud, FCnt)` présente deux fois. Sur les 3 dernières heures, 2 uplinks seulement n'ont été vus que par une passerelle. Cause non établie ; hypothèse : la copie de l'autre passerelle a été perdue en UDP ou est arrivée après la fenêtre de 200 ms. La mesure est alors stockée normalement, avec « 1 passerelle ».

---

## 4. Rejeu d'une trame LoRaWAN

**Commande**

```bash
docker compose --profile test run --rm lorawan-replay lorawan-node-2 8
```

L'outil joue un attaquant placé sur la radio : il capture un uplink réel de `lorawan-node-2`, sans connaître ses clés, et le réémet tel quel 8 s plus tard.

**Mécanisme.** La trame rejouée est authentique : son MIC est valide, puisqu'elle a été calculée par le vrai nœud. Ce qui la trahit est son **compteur de trame (FCnt)**. ChirpStack mémorise le dernier FCnt accepté pour chaque session et refuse toute trame dont le compteur n'augmente pas. Il publie alors un événement `log` de niveau WARNING. La plateforme est abonnée à ces événements : le rejet apparaît dans l'onglet **Journal** et le compteur « rejetés » LoRaWAN augmente. Aucune mesure n'est créée.

**Mesure**

```
[attacker] captured uplink DevAddr 002cb2dc FCnt 2890 (20 bytes): 40dcb22c00004a0b02abafa1d520bd9d91e573ad
[attacker] replaying the same frame in 8 s
[attacker] replayed. ChirpStack should reject it (FCnt not increasing).
```

Journal de la plateforme :
`rejeté par ChirpStack (UPLINK_F_CNT_RETRANSMISSION, FCnt 2890) : Uplink was flagged as re-transmission / frame-counter did not increment`

Compteur « rejetés » LoRaWAN : 592 → **593**.

**Même attaque en Zigbee** (11/12/2026) :

```bash
docker compose --profile test run --rm zigbee-sniffer replay zigbee-router-1
```

```
frame from zigbee-router-1 dropped: frame counter 154 <= 157 (replay or duplicate)
frame dropped: MIC check failed
```

La copie exacte est rejetée par le compteur de trames NWK ; la copie avec un octet chiffré modifié, par le MIC (AES-CCM\*).

**Limite.** La protection repose sur la session ChirpStack. Les objets simulés refont un *join* à chaque redémarrage (session non persistée), ce qui remet FCnt à 0 avec de nouvelles clés de session : une trame capturée dans une **ancienne** session reste rejetée, car son MIC ne correspond plus aux nouvelles clés.

---

## 5. Interrogation d'un nœud endormi

**Commande** : bouton **Interroger** du tableau de bord, ou la même requête pour les trois réseaux :

```bash
curl -X POST http://localhost:8070/api/nodes/{réseau}/{identifiant}/poll
curl http://localhost:8070/api/polls/{id}
```

**Mécanisme.** Une interrogation passe par les états `envoyée → en attente → réussie | expirée`. Le délai d'expiration dépend du réseau, car chaque technologie gère le sommeil à sa façon :

| Réseau | Nœud endormi | Comment la requête l'atteint | Expiration |
|---|---|---|---|
| Thread | `thread-sed-1`, Sleepy End Device, interroge son parent toutes les 15 s | le parent garde le GET CoAP en mémoire et le livre au prochain réveil | 30 s |
| Zigbee | `zigbee-sed-1` (*Data Request* toutes les 5 s), `zigbee-sed-2` (réveil toutes les 60 s) | **transmission indirecte** : le parent garde la lecture ZCL 7,68 s et la livre au *Data Request* de l'objet ; acquittement APS, 3 réessais | 35 s |
| LoRaWAN | tous les objets (classe A) | la commande descendante attend le prochain uplink de l'objet, puis part dans la fenêtre RX1/RX2 | `2 × période + 15 s` |

Les délais sont choisis pour que la requête réussisse quand le réseau peut la livrer, et qu'elle expire sinon. Le cas `zigbee-sed-2` montre volontairement les deux issues : il ne se réveille qu'une fois par minute, alors que son parent garde la demande au plus 4 × 7,68 s ≈ 31 s ; elle réussit seulement s'il se réveille dans cet intervalle.

**Mesure** (4 interrogations lancées en même temps)

| Temps | Nœud | État |
|---|---|---|
| 0 s | `thread-sed-1`, `zigbee-sed-1`, `zigbee-sed-2` | envoyée |
| 0 s | `lorawan-node-1` | en attente (commande en file chez ChirpStack) |
| 2 s | `zigbee-sed-1` | **réussie** (réveillé à ce moment-là) |
| 4 s | `zigbee-sed-2`, `thread-sed-1` | en attente (pas de réponse : nœud endormi) |
| 11 s | `thread-sed-1` | **réussie** (livrée au réveil suivant) |
| 23 s | `lorawan-node-1` | **réussie** (après son uplink suivant) |
| 27 s | `zigbee-sed-2` | **expirée** (endormi pendant toute la fenêtre de 25 s) |

Refait le 11/12/2026 avec la transmission indirecte Zigbee : `zigbee-sed-1` `envoyée → en attente → réussie` en 5 s ; `zigbee-sed-2` `envoyée → en attente` → 3 réessais APS → `expirée` (auto-test).

Chaque changement d'état est poussé au tableau de bord en temps réel (onglet **Interrogations**, panneau **Activité**, notification).

### Coordinateur redémarré pendant une interrogation

Un vrai coordinateur perd les demandes en cours à son redémarrage : elles sont dans sa mémoire vive (file indirecte). Les clés, le PAN ID, la table des équipements et les compteurs sont en mémoire non volatile : les équipements ne refont pas de *join*. La plateforme voit la coupure par le LWT et renvoie la demande au retour du coordinateur ; une demande faite pendant la coupure est gardée par le broker (session persistante, QoS 1).

```bash
curl -X POST http://localhost:8070/api/nodes/zigbee/<IEEE de zigbee-sed-2>/poll ; docker compose restart zigbee-coordinator
```

| Heure | État | Raison affichée |
|---|---|---|
| 18:56:54.8 | envoyée | |
| 18:56:54.9 | en attente | gardée par le parent jusqu'au prochain *Data Request* |
| 18:57:01.5 | en attente | coordinateur hors ligne : la demande en cours est perdue, elle sera renvoyée |
| 18:57:05.3 | en attente | coordinateur de retour : demande renvoyée |
| 18:57:27.8 | **réussie** | après 2 réessais APS, au réveil de l'objet |

Aucun équipement n'a perdu son parent pendant les 10 s de coupure.

---

## Rejouer les scénarios pour la vidéo

| Scénario | À lancer | À montrer à l'écran |
|---|---|---|
| 1 | `docker compose stop thread-router-1`, attendre ≈ 50 s, puis `docker compose start thread-router-1` | la ligne du nœud dans le tableau : en ligne → en retard → perdu → en ligne ; le nœud grisé sur le schéma ; le panneau Activité |
| 2 | `docker compose restart mosquitto` | les pastilles `thread-br` / `zigbee-coordinator` en haut à droite, puis les mesures qui reprennent ; `docker compose logs --since 1m platform` (`MQTT connected`) |
| 3 | rien | colonne Liaison « 2 passerelles » sur les nœuds LoRaWAN ; dans ChirpStack (http://localhost:8085), les *LoRaWAN frames* d'un objet avec deux passerelles dans `rxInfo` |
| 4 | `docker compose --profile test run --rm lorawan-replay lorawan-node-2 8` (et `zigbee-sniffer replay zigbee-router-1`) | la sortie de l'attaquant, puis l'onglet Journal et le compteur « rejetés » LoRaWAN ; `docker compose logs --since 1m zigbee-coordinator` |
| 5 | bouton **Interroger** sur `zigbee-sed-2`, `thread-sed-1` et un nœud LoRaWAN ; puis **Interroger** `zigbee-sed-2` et `docker compose restart zigbee-coordinator` | l'onglet Interrogations : envoyée → en attente → réussie / expirée ; la demande renvoyée après le redémarrage |
