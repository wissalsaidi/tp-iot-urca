# Sécurité — ce qui est protégé, ce qui ne l'est pas

## Mesures prises

| Exigence du sujet | Mise en œuvre |
|---|---|
| Aucun secret dans le dépôt Git | Tous les secrets (mots de passe MQTT, certificats TLS, PostgreSQL, secret de l'API ChirpStack, install codes Zigbee, PSKd Thread, clés LoRaWAN) sont **générés au premier démarrage** par `secrets-init` (`infra/secrets/gen-secrets.sh`) dans le volume Docker `secrets`. Le dépôt ne contient que le script. |
| Modification des comptes et mots de passe par défaut | ChirpStack : `admin/admin` remplacé automatiquement via l'API par un mot de passe généré (`lorawan-provision`). PostgreSQL : mot de passe généré (pas de `chirpstack/chirpstack`). Mosquitto : `allow_anonymous false`, un compte par composant. |
| Clés LoRaWAN propres à chaque nœud | Une AppKey aléatoire (128 bits) par objet ; activation OTAA, clés de session dérivées à chaque join ; DevNonce jamais réutilisé. |
| Validation des données avant stockage et affichage | Types numériques, valeurs finies, plages du sujet, identifiants et noms filtrés par expression régulière ; requêtes SQL paramétrées ; React échappe tout texte affiché. Rejets journalisés et comptés. |
| Broker : authentification et droits par topic | `infra/mosquitto/acl` : chaque composant n'écrit que sous son préfixe (ex. `thread-gw` → `iot/thread/#`), la plateforme seule peut envoyer des commandes. |
| MQTT chiffré (TLS) | **Port 8883 uniquement, aucun port en clair.** `secrets-init` crée une autorité de certification privée et le certificat du broker (`CN=mosquitto`, clé ECDSA P-256), puis **détruit la clé privée de la CA** : personne ne peut émettre un autre certificat. Les 6 clients (plateforme, passerelle Thread, coordinateur Zigbee, ChirpStack ×2, Gateway Bridge) vérifient le certificat et le nom du broker ; TLS 1.2 minimum. Le *healthcheck* ouvre lui-même une vraie session MQTT sur TLS. |

Autres protections :

* **Chiffrement radio** : Thread (AES-128-CCM au niveau MAC, mise en service DTLS avec PSKd), Zigbee (AES-128-CCM\*, MIC 32 bits, **Zigbee 3.0** : install code par équipement, clé réseau envoyée chiffrée par le Trust Center, clé de lien unique par équipement ; détail dans [zigbee.md](zigbee.md)), LoRaWAN (AES-128 + MIC AES-CMAC).
* **Anti-rejeu** testé : Zigbee (compteurs de trames NWK vérifiés dans les deux sens et persistants ; `zigbee-sniffer replay` : trame rejouée rejetée, trame modifiée rejetée par le MIC) et LoRaWAN (ChirpStack : `UPLINK_F_CNT_RETRANSMISSION`).
* Conteneurs non privilégiés : ChirpStack et Gateway Bridge en `nobody`, plateforme en utilisateur dédié (uid 10001).
* Réseaux Docker séparés ; bases de données sur des réseaux `internal` (aucun accès extérieur).
* Ports publiés uniquement sur `127.0.0.1` (tableau de bord 8070, interface ChirpStack 8085) : rien n'est accessible depuis le réseau local.

## Ce qui n'est pas protégé

| Élément | Risque | Ce qu'il faudrait en production |
|---|---|---|
| **API et tableau de bord sans authentification** | Toute personne ayant accès à la machine peut lire les données et lancer des interrogations | Authentification (OIDC / sessions), rôles lecture / opérateur |
| **MQTT : TLS sans certificat client** | Les clients s'authentifient par mot de passe (dans le tunnel TLS), pas par certificat | TLS mutuel (un certificat par composant), mots de passe supprimés |
| **Passerelle LoRaWAN → Gateway Bridge en UDP Semtech** | Protocole non authentifié et non chiffré : un faux paquet UDP peut se présenter comme une passerelle | LoRa Basics Station avec TLS et certificats par passerelle |
| **Interface ChirpStack en HTTP** | Mot de passe admin transmis en clair (en local) | Reverse proxy HTTPS |
| **Secrets stockés en clair dans un volume Docker** | Qui contrôle Docker sur la machine lit tous les secrets | Gestionnaire de secrets (Vault, Docker secrets avec Swarm), chiffrement au repos |
| **Clé réseau commune** (Thread, Zigbee) | Un seul objet compromis permet de déchiffrer tout le trafic de son réseau (le *join* Zigbee, lui, est protégé par l'install code propre à chaque objet) | Rotation de la clé réseau (*Switch Key* Zigbee, changement de *Active Dataset* Thread) |
| **PSKd Thread commun et joker `*`** | Tout objet connaissant le PSKd peut rejoindre le réseau | Un PSKd par objet, enregistré par son EUI-64 |
| **CoAP sans DTLS au niveau application** (Thread) | Protection uniquement par la clé du maillage | CoAPS (DTLS) ou OSCORE de bout en bout |
| **Adminer avec connexion automatique** (profil `tools`, optionnel) | Sur la machine, l'ouverture de http://localhost:8090 donne accès aux deux bases sans mot de passe | Ne pas lancer en production ; sinon authentification devant l'outil |
| **Compte MQTT `admin` en lecture de tout** | Utile pour la démonstration, trop large en production | À supprimer ou restreindre |
| **Réseaux radio simulés non `internal`** | Docker bloque le multicast sur les réseaux `internal` : un conteneur ajouté à ces réseaux pourrait écouter (les trames restent chiffrées) | Sans objet en vrai (radio physique) |
| **Pas de limitation de débit** (API, MQTT) | Saturation possible par un client malveillant | Rate limiting, quotas Mosquitto |
| **Base de données non chiffrée, pas de sauvegarde** | Perte ou lecture des mesures si la machine est compromise | Chiffrement, sauvegardes |
| **Chaîne d'approvisionnement** | Le premier build télécharge images Docker, paquets et OpenThread (versions fixées, mais pas par empreinte) | Images épinglées par digest, miroir interne |
