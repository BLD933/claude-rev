# Déployer claude-rev sur Oracle Cloud Free Tier

Guide complet pour héberger le serveur claude-rev sur une VM **Always Free** d'Oracle Cloud, et l'utiliser depuis opencode (ou n'importe quel client OpenAI) sans rien exécuter en local.

> **À lire avant** : ta session claude.ai est liée à l'IP de ton domicile (`cf_clearance`). Depuis un datacenter, Cloudflare peut challenger les requêtes. Le guide intègre les checks pour détecter ce cas et la parade (`push_jar.sh`).

---

## 1. Créer la VM (console Oracle Cloud)

1. Va sur [cloud.oracle.com](https://cloud.oracle.com) → console.
2. Menu **Compute** → **Instances** → **Create instance**.
3. Remplis :
   - **Name** : `claude-rev`
   - **Placement** : garder les valeurs par défaut.
   - **Image** : `Ubuntu 24.04` (ou 22.04).
   - **Shape** :
     - préfère `VM.Standard.A1.Flex` (ARM, **Always Free**, jusqu'à 4 OCPU / 24 GB) ;
     - sinon `VM.Standard.E2.1.Micro` (AMD, 1 OCPU / 1 GB) — suffisant.
   - **SSH keys** : colle ta clé publique (`cat ~/.ssh/id_ed25519.pub`).
4. **Create instance**, puis note l'**IP publique** (section *Instance access*).

## 2. Ouvrir le port 8000

1. Menu **Networking** → **Virtual Cloud Networks** → ta VCN.
2. Ta **Subnet** → onglet **Security Lists** → *Default Security List* → **Add Ingress Rules** :
   - Source : `0.0.0.0/0`
   - IP Protocol : `TCP`
   - Destination Port Range : `8000`

## 3. Se connecter et installer Docker

```bash
ssh ubuntu@<IP_VM>
sudo apt update && sudo apt install -y docker.io docker-compose-v2
sudo usermod -aG docker $USER
exit   # puis reconnecte-toi pour que le groupe docker s'applique
ssh ubuntu@<IP_VM>
docker --version   # doit répondre
```

## 4. Déployer le serveur

```bash
git clone https://github.com/BLD933/claude-rev.git
cd claude-rev

docker build -t claude-rev .

docker run -d --name claude-rev --restart unless-stopped \
  -p 8000:8000 \
  -e CLAUDE_REV_ADMIN_TOKEN='CHOISIS_UN_SECRET' \
  -e CLAUDE_REV_JAR_DIR=/data/jars \
  -v claude-rev-jars:/data/jars \
  claude-rev
```

Vérifications :

```bash
curl http://localhost:8000/v1/models                 # sur la VM
curl http://<IP_VM>:8000/v1/models                   # depuis ta machine
```

## 5. Pousser la session claude.ai depuis ta machine

Sur ta machine (où le navigateur connecté à claude.ai se trouve) :

```bash
cd /home/korbix/claude-rev

CLAUDE_REV_SERVER=http://<IP_VM>:8000 \
CLAUDE_REV_ADMIN_TOKEN='CHOISIS_UN_SECRET' \
CLAUDE_REV_WATCH=3600 \
./push_jar.sh
```

- `CLAUDE_REV_WATCH=3600` : refresh + push toutes les heures (re-mint `__cf_bm`).
- Pour lancer en arrière-plan : `nohup ... ./push_jar.sh &`.

Vérification de l'état du pool :

```bash
curl -H "Authorization: Bearer CHOISIS_UN_SECRET" http://<IP_VM>:8000/admin/health
```

## 6. Brancher opencode

Dans `~/.config/opencode/opencode.json`, le provider `claude-rev` est déjà présent — change `baseURL` :

```json
"claude-rev": {
  "npm": "@ai-sdk/openai-compatible",
  "name": "Claude Rev",
  "options": { "baseURL": "http://<IP_VM>:8000/v1" },
  "models": {
    "sonnet": { "name": "Claude Sonnet 4.6 (claude.ai)" },
    "haiku":  { "name": "Claude Haiku 4.5 (claude.ai)" },
    "opus":   { "name": "Claude Opus 4.7 (claude.ai)" }
  }
}
```

Redémarre opencode, choisis le modèle **Claude Rev** et teste.

## 7. Multi-comptes (pool)

Ajoute d'autres comptes claude.ai en poussant des jars nommés :

```bash
CLAUDE_REV_JAR_NAME=acct-2.json CLAUDE_REV_SERVER=http://<IP_VM>:8000 \
CLAUDE_REV_ADMIN_TOKEN='CHOISIS_UN_SECRET' ./push_jar.sh
```

Le serveur fait du round-robin et marque *unhealthy* tout compte en 403/429 (rotation automatique). `GET /admin/health` montre l'état.

## 8. HTTPS (optionnel, recommandé pour du partage public)

Le serveur parle HTTP brut. Pour du HTTPS, le plus simple est un reverse proxy Caddy :

```bash
sudo apt install -y caddy
# /etc/caddy/Caddyfile :
# claude.example.com {
#     reverse_proxy localhost:8000
# }
```

Ou utilise un tunnel gratuit (Cloudflare Tunnel) si tu n'as pas de domaine.

## Dépannage

| Symptôme | Cause probable | Remède |
|---|---|---|
| `403 Cloudflare` au 1er prompt | `cf_clearance` pas valide depuis l'IP du datacenter | `./push_jar.sh` (re-mint `__cf_bm`), réessayer |
| `403 account_session_invalid` | session claude.ai expirée | reconnecte-toi dans le navigateur puis `./push_jar.sh` |
| `429 rate limited` | quota du compte atteint | attendre, ou ajouter des comptes au pool |
| Port 8000 injoignable | règle d'ingress manquante | refaire l'étape 2 |
| serveur down après reboot | — | `--restart unless-stopped` déjà posé ; sinon `docker start claude-rev` |

## Rappel

- Usage perso/privé : contourner l'API web de claude.ai peut violer les CGU d'Anthropic. Un pool de comptes partagé est à vos risques.
- Le serveur ne supprime pas les conversations créées (contrairement au mode CLI « stealth ») — garde ton historique claude.ai propre de temps en temps si besoin.