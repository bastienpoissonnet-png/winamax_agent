# 🎯 Winamax Betting Agent : Outil d'Aide à la Décision Quantitative

Agent autonome conçu pour l'analyse quantitative et l'identification quotidienne des meilleures opportunités de **Value Betting** sur **Winamax** (Ligue 1, Premier League, Ligue des Champions), avec dimensionnement mathématique du capital via le critère de **Kelly fractionnaire**.

---

## 📐 1. Architecture Quantitative & Mathématique

### A. Suppression de la Marge Bookmaker (Vig / Overround)
Winamax prélève une commission sur chaque marché. Pour un marché 1X2 avec des cotes $O_1, O_2, O_3$ :
$$\text{Overround} = \sum_{i=1}^{3} \frac{1}{O_i} - 1$$

Pour retrouver la probabilité implicite non biaisée du marché (*Fair Implied Probability*), l'agent applique la normalisation multiplicative :
$$P_{i}^{\text{fair}} = \frac{1 / O_i}{\sum_{k} 1 / O_k}$$
*(L'agent inclut également la méthode exponentielle Power/Shin pour corriger le biais favori-outsider).*

### B. Modèle Prédictif Bivarié Poisson & Dixon-Coles (xG)
Les probabilités réelles ($P_{\text{true}}$) sont calculées via les métriques avancées d'**Expected Goals (xG)** :
- Force offensive ($\alpha_i$) et faiblesse défensive ($\beta_j$) normalisées par rapport aux moyennes de ligue.
- Avantage du terrain ($\gamma \approx 1.18$) et ajustements contextuels (fatigue, absences majeures).
- Modélisation de la matrice de scores avec correction de Dixon-Coles ($\rho$) pour les faibles scores (0-0, 1-0, 0-1, 1-1) :
$$P(X=x, Y=y) = \frac{\lambda^x e^{-\lambda}}{x!} \times \frac{\mu^y e^{-\mu}}{y!} \times \tau(x, y)$$

Les probabilités de marché (1X2, Plus/Moins de 2.5 buts, BTTS) sont obtenues par agrégation de la grille de scores.

### C. Espérance de Gain (Expected Value - EV)
Une opportunité n'est sélectionnée que si son espérance mathématique est **strictement positive** :
$$\text{EV} = (P_{\text{true}} \times \text{Cote}_{\text{Winamax}}) - 1.0 > 0$$
$$\text{Edge} = P_{\text{true}} - P^{\text{fair}}$$

### D. Dimensionnement de Mise : Critère de Kelly Fractionnaire (50%)
Pour maximiser le taux de croissance du capital à long terme tout en divisant les *drawdowns* par deux :
$$f^* = \frac{\text{EV}}{\text{Cote} - 1}$$
$$f_{\text{Demi-Kelly}} = 0.50 \times f^*$$
$$\text{Mise brute} = f_{\text{Demi-Kelly}} \times \text{Bankroll}$$

**Règles strictes de gestion :**
- Si $\text{EV} \le 0 \implies \text{Mise} = 0.00\text{ €}$ (Refus catégorique de parier).
- Plancher de mise : **1.00 €** (si $\text{EV} > 0$).
- Plafond absolu strict : **20.00 €**.

---

## 📁 2. Structure du Projet

```text
winamax_agent/
├── Dockerfile                      # Image python:3.11-slim, TZ=Europe/Paris, user non-root appuser
├── docker-compose.yml              # Déploiement NAS UGREEN (volume nommé winamax_data:/app/data)
├── .dockerignore
├── .env.example                    # Modèle des variables d'environnement
├── pyproject.toml
├── requirements.txt                # discord.py, google-genai, python-dotenv, requests, pytest
├── winamax_agent/
│   ├── bot.py                      # Bot Discord 24/7 (slash commands, boutons persistants, tâches)
│   ├── assistant.py                # Assistant Gemini (gemini-2.5-flash) avec tool-calling SQLite
│   ├── database.py                 # Persistance SQLite thread-safe (/app/data/agent.db)
│   ├── settlement.py               # Auto-règlement via Football-Data & FotMob (0 req Odds API)
│   ├── config.py                   # Configuration (.env / CLI)
│   ├── agent.py                    # Orchestrateur central du pipeline quantitatif
│   ├── scheduler.py                # Planificateur CLI optionnel
│   ├── cli.py                      # Interface en ligne de commande
│   ├── bankroll.py                 # Module legacy JSON (conservé pour compatibilité CLI/tests)
│   ├── ingestion/                  # The Odds API (+ cache SQLite), FotMob, Football-Data, Understat
│   ├── models/                     # Marge, Poisson/Dixon-Coles, Value Bet, Combinés
│   ├── staking/                    # Kelly fractionnaire, Micro-Kelly & mise de secours
│   └── reporting/                  # Formateurs console, embeds et exporteurs MD/JSON
└── tests/                          # Tests unitaires et d'intégration
```

---

## 🤖 3. Bot Discord & Assistant Gemini

### Configuration du portail Discord
1. Créer une application dédiée sur [discord.com/developers/applications](https://discord.com/developers/applications).
2. Onglet **Bot** : copier le token (`DISCORD_TOKEN`) et activer **Message Content Intent**.
3. Inviter le bot avec les scopes `bot` et `applications.commands`.
4. Renseigner `DISCORD_CHANNEL_ID` (salon dédié : le bot ignore les autres salons).

### Slash Commands (synchronisées automatiquement au démarrage)
| Commande | Description |
| :--- | :--- |
| `/analyse [force]` | Lance l'analyse complète (cache SQLite 2h par défaut ; `force=True` rafraîchit The Odds API) |
| `/bankroll` | Solde, profit net, ROI, winrate, exposition en cours et quota The Odds API |
| `/paris` | Liste des paris actuellement en cours (`pending`) |
| `/historique [limite]` | Derniers paris enregistrés |
| `/parier <match> <selection> <mise> <cote>` | Enregistre manuellement un pari libre |
| `/resultat <bet_id> <win\|loss\|void> [note]` | Règlement manuel de secours |
| `/reglement` | Force immédiatement une vérification des scores finaux |

### Boutons persistants & Chat libre Gemini
- Chaque carte jouable (**Match du Jour**, **Pari Simple**, **Combiné**, **Cote Osée**) dispose d'un bouton persistant **`✅ Pari pris`** (`discord.ui.DynamicItem`) qui survit aux redémarrages du conteneur et ouvre un **Modal pré-rempli** (mise Kelly + cote Winamax) avant insertion en SQLite.
- Tout message libre dans le salon dédié est traité par **Gemini (`gemini-2.5-flash`)** avec accès en tool-calling à la bankroll, au dernier rapport, aux paris, à l'enregistrement/règlement et au lancement d'analyse.

### Tâches automatiques 24/7 (`Europe/Paris`)
- **Digest quotidien** : automatique à **10h00** (`DIGEST_HOUR` / `DIGEST_MINUTE`).
- **Auto-règlement** : toutes les **2 heures** (`SETTLEMENT_INTERVAL_HOURS`) via **Football-Data.org** et **FotMob** (**0 requête The Odds API**). Les paris simples et combinés sont soldés dès que le score final est confirmé ; les paris dépassés (> 24h) non résolus déclenchent une alerte unique invitant à utiliser `/resultat`.

---

## ⚙️ 4. Configuration (`.env`)

```bash
cp .env.example .env
```

Variables principales : `DISCORD_TOKEN`, `DISCORD_CHANNEL_ID`, `GEMINI_API_KEY`, `ODDS_API_KEY`, `FOOTBALL_DATA_API_KEY`, `TOTAL_BANKROLL`, `DB_PATH=/app/data/agent.db`, `OUTPUT_DIR=/app/data`, `ODDS_CACHE_TTL_SECONDS=7200`, `DIGEST_HOUR=10`, `DIGEST_MINUTE=0`, `SETTLEMENT_INTERVAL_HOURS=2`.

> **Note :** Au premier démarrage sur une base SQLite vide, la bankroll est initialisée vierge depuis `TOTAL_BANKROLL` (sans importer l'ancien `reports/bankroll.json`).

---

## 🐳 5. Déploiement 24/7 sur NAS UGREEN (UGOS Pro)

Dossier cible : `/volume1/docker/winamax_agent` (volume Docker nommé `winamax_data:/app/data`, utilisateur non-root `appuser`, `TZ=Europe/Paris`).

### Premier déploiement
```bash
ssh Bastien@100.90.178.48
sudo mkdir -p /volume1/docker/winamax_agent && cd /volume1/docker/winamax_agent
curl -L https://github.com/bastienpoissonnet-png/winamax_agent/archive/refs/heads/main.tar.gz | tar -xz --strip-components=1
cp .env.example .env
nano .env
sudo docker compose up -d --build
sudo docker compose logs -f
```

### Mise à jour (sans écraser `.env` ni le volume SQLite `winamax_data`)
```bash
cd /volume1/docker/winamax_agent
cp .env /tmp/winamax_agent.env.bak
curl -L https://github.com/bastienpoissonnet-png/winamax_agent/archive/refs/heads/main.tar.gz | tar -xz --strip-components=1
cp /tmp/winamax_agent.env.bak .env && rm /tmp/winamax_agent.env.bak
sudo docker compose up -d --build
```

---

## 💻 6. Utilisation CLI & Tests

```bash
# Exécution CLI unique (mode simulation hors-ligne)
python3 -m winamax_agent.cli --demo

# Lancer le bot Discord localement
python3 -m winamax_agent.bot

# Tests unitaires et d'intégration
PYTHONPATH=. python3 -m unittest discover -s tests -p "test_*.py" -v
```



