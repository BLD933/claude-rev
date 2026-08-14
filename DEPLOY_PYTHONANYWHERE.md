# Déployer claude-rev sur PythonAnywhere (plan gratuit)

Guide pour héberger le serveur claude-rev sur le plan **free** de PythonAnywhere :
aucune carte bancaire, serveur web **toujours actif**, stockage persistant dans `/home/<user>`.

> **Points à connaître avant de commencer**
> - PythonAnywhere ne supporte FastAPI/ASGI qu'avec son **système de sites expérimental** (via l'outil `pa` en ligne de commande, pas via la page Web classique qui est WSGI-only).
> - Le streaming SSE **peut être bufferisé sur HTTPS** (l'output arrive par paquets) : opencode peut afficher la réponse avec un peu de latence mais ça fonctionne.
> - Les requêtes vers claude.ai partent de l'IP de PythonAnywhere (US/EU) : **Cloudflare peut challenger ta session**. À tester rapidement ; si 403 Cloudflare en boucle, il faudra garder le serveur chez toi ou utiliser un tunnel résidentiel.

---

## 1. Créer le compte

1. Va sur [pythonanywhere.com](https://www.pythonanywhere.com/) → **Pricing** → **Create a Free account**.
2. Choisis un nom d'utilisateur (ex. `korbix`). Ton URL sera `https://korbix.pythonanywhere.com`.
3. **Vérifie ton e-mail** (obligatoire pour l'accès sortant vers des sites arbitraires comme claude.ai).
4. Connecte-toi.

## 2. Ouvrir une console Bash

Dans le dashboard PythonAnywhere : **Consoles** → **Bash**. Tu es dans `/home/<user>`.

## 3. Récupérer le code + installer les dépendances

```bash
git clone https://github.com/BLD933/claude-rev.git
cd claude-rev

python3 -m venv ~/.virtualenvs/claude-rev
~/.virtualenvs/claude-rev/bin/pip install --upgrade pip
~/.virtualenvs/claude-rev/bin/pip install fastapi uvicorn
```

## 4. Créer le site ASGI avec `pa`

```bash
pa website create \
  --domain korbix.pythonanywhere.com \
  --command 'env CLAUDE_REV_ADMIN_TOKEN=TON_SECRET CLAUDE_REV_JAR_DIR=/home/korbix/claude-rev-jars /home/korbix/.virtualenvs/claude-rev/bin/uvicorn --uds ${DOMAIN_SOCKET} --app-dir /home/korbix/claude-rev server:app'
```

- Remplace `korbix`, `TON_SECRET` et les chemins par les tiens.
- `CLAUDE_REV_JAR_DIR` pointe vers un dossier persistant pour les cookies.
- Crée-le : `mkdir -p ~/claude-rev-jars`.

Vérification :
```bash
pa website list
# puis depuis chez toi :
curl https://korbix.pythonanywhere.com/v1/models
```

## 5. Pousser la session claude.ai depuis ta machine

Sur ta machine (là où le navigateur connecté à claude.ai se trouve) :

```bash
cd /home/korbix/claude-rev

CLAUDE_REV_SERVER=https://korbix.pythonanywhere.com \
CLAUDE_REV_ADMIN_TOKEN='TON_SECRET' \
CLAUDE_REV_WATCH=3600 \
./push_jar.sh
```

Vérif :
```bash
curl -H "Authorization: Bearer TON_SECRET" \
     https://korbix.pythonanywhere.com/admin/health
```

## 6. Brancher opencode

Dans `~/.config/opencode/opencode.json`, change `baseURL` du provider `claude-rev` :

```json
"options": { "baseURL": "https://korbix.pythonanywhere.com/v1" }
```

Redémarre opencode, choisis **Claude Rev** et teste un prompt.

## 7. Pool multi-comptes

Pousse d'autres jars nommés :
```bash
CLAUDE_REV_JAR_NAME=acct-2.json CLAUDE_REV_SERVER=https://korbix.pythonanywhere.com \
CLAUDE_REV_ADMIN_TOKEN='TON_SECRET' ./push_jar.sh
```
Le serveur fait du round-robin et marque *unhealthy* les comptes en 403/429.

## 8. Redémarrage / mises à jour

```bash
pa website restart --domain korbix.pythonanywhere.com
```
Pour mettre à jour le code : `cd ~/claude-rev && git pull` puis redémarre le site.

## 9. Logs et dépannage

```bash
# logs du site (dans une console Bash sur PythonAnywhere)
~/.virtualenvs/claude-rev/bin/uvicorn ...  # n/a — utilisez :
tail -f ~/claude-rev/error.log    # selon la config site, voir la page Web
```

| Symptôme | Cause probable | Remède |
|---|---|---|
| `403 Cloudflare` | `cf_clearance` invalide depuis l'IP PA | `./push_jar.sh` (re-mint `__cf_bm`), réessayer |
| `403 account_session_invalid` | session expirée | reconnecte-toi dans le navigateur puis `push_jar.sh` |
| `429 rate limited` | quota du compte claude.ai | attendre, ou ajouter des comptes au pool |
| Réponse en retard / par paquets | buffer HTTPS sur le streaming SSE | normal en beta ASGI ; baisser les prompts |
| Site 404 | site pas encore créé/actif | `pa website list`, revérifier la commande `pa website create` |

## Rappel

- Usage perso : contourner l'API web de claude.ai peut violer les CGU d'Anthropic.
- Le plan free PythonAnywhere a 512 Mo de stockage et 3 consoles : suffisant pour ce projet.
- `TON_SECRET` apparaît dans la ligne de commande du site (visible dans `pa website list`) — acceptable en perso, à protéger en prod avec des secrets gérés côté PythonAnywhere si dispo.