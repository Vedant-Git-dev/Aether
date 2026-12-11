#!/usr/bin/env bash
#
# Aether deploy engine (Linux) - the Render/UptimeRobot step behind the wizard.
#
# The interactive setup is scripts/setup.sh, which runs the keyboard-driven
# wizard (src/aether/setup) and writes its answers to
# ~/.aether-setup/answers.env and its secrets to ~/.aether-setup/deployment.env.
# This engine takes those files and does the deployment non-interactively:
#
#   ./scripts/deploy.sh --answers ~/.aether-setup/answers.env
#
# It reads the secrets from ~/.aether-setup/deployment.env automatically. Run it
# without --answers only if you want the legacy terminal prompts; the wizard is
# the supported way to answer the questions.
#
# Deploys only the infrastructure bootstrap, then checks service health.
# A legacy instance requires the migration and rollback steps in DEPLOYMENT.md.
#
# Usage:
#   ./scripts/deploy.sh [--dry-run] [--answers FILE] [--secrets FILE]
#                      [--non-interactive] [--help]
#
# See docs/start/setup-wizard.md for the shared answers-file format and the full
# question list. scripts/setup.bat asks the same questions in the same order and
# reads the same answers file.

set -u

SCRIPT_PATH=$(readlink -f "$0" 2>/dev/null || echo "$0")
SCRIPT_DIR=$(cd "$(dirname "$SCRIPT_PATH")" && pwd)
REPO_ROOT=$(cd "$SCRIPT_DIR/.." && pwd)

RENDER_API="${AETHER_RENDER_API:-https://api.render.com/v1}"
UPTIMEROBOT_API="https://api.uptimerobot.com/v2"
UPTIMEROBOT_AGENTIC="https://api.uptimerobot.com/agentic/agent-monitor"

STATE_DIR="${AETHER_SETUP_DIR:-${HOME:-.}/.aether-setup}"
STATE_FILE="$STATE_DIR/deployment-state.env"
SECRETS_FILE="$STATE_DIR/deployment.env"
ANSWERS_FILE=""
SECRETS_INPUT=""
DRY_RUN=0
NON_INTERACTIVE=0
FORCE=0

# Answers, filled by the questions or the answers file.
DATABASE_MODE=""
: "${DATABASE_URL:=}"
: "${AETHER_SETUP_EMBEDDING_MODEL:=}"
: "${AETHER_SETUP_EMBEDDING_CUSTOM_MODEL:=}"
: "${AETHER_EMBEDDING_CUSTOM_URL:=}"
PLAN=""
SERVICE_NAME=""
REGION=""
DEPLOY_SOURCE=""
REPO_URL=""
UPTIME_MODE=""
ALERT_EMAIL=""
LOCAL_COPY=""
: "${AETHER_VAULT_REQUEST_SIGNING_KEY:=}"
: "${AETHER_VAULT_DELEGATE_ORIGIN:=}"
: "${AETHER_VAULT_DELEGATE_SIGNER:=}"
: "${AETHER_VAULT_DELEGATE_RECIPIENT:=}"
: "${AETHER_VAULT_PENDING_WAIT_SECONDS:=}"
: "${AETHER_VAULT_FCM_SERVICE_ACCOUNT:=}"
: "${AETHER_VAULT_INGRESS_QUOTA_BYTES:=}"
: "${AETHER_VAULT_INGRESS_IDENTITY_KEY:=}"
: "${TELEGRAM_BOT_TOKEN:=}"
: "${TELEGRAM_INGRESS_OWNERS:=}"
: "${DISCORD_BOT_TOKEN:=}"
: "${DISCORD_INGRESS_OWNERS:=}"
: "${RENDER_API_KEY:=}"
: "${UPTIME_API_KEY:=}"

# Results.
SERVICE_ID=""
SERVICE_URL=""
DEPLOY_ID=""
MONITOR_ID=""

# ---------------------------------------------------------------------------
# Output helpers
# ---------------------------------------------------------------------------

hr() { printf '%s\n' "------------------------------------------------------------"; }

say()  { printf '%s\n' "$*"; }
ok()   { printf '[ ok ] %s\n' "$*"; }
warn() { printf '[warn] %s\n' "$*"; }
die()  { printf '[stop] %s\n' "$*" >&2; exit 1; }

# Question-time text. The wizard (scripts/setup.sh) already showed every
# question, so a non-interactive run does not repeat it.
hint()    { [ "$NON_INTERACTIVE" -eq 0 ] && say "$*"; return 0; }
hint_hr() { [ "$NON_INTERACTIVE" -eq 0 ] && hr; return 0; }

urlencode() {
  # Minimal percent-encoding for query values (curl --data-urlencode is used
  # where possible; this is for URLs printed to the user).
  local s="$1"
  local out="" c
  local i=0
  while [ "$i" -lt "${#s}" ]; do
    c="${s:$i:1}"
    case "$c" in
      [a-zA-Z0-9.~_-]) out="$out$c" ;;
      *) out="$out$(printf '%%%02X' "'$c")" ;;
    esac
    i=$((i + 1))
  done
  printf '%s' "$out"
}

open_url() {
  # Open a URL in the user's browser, falling back to printing it.
  #
  # The launcher is detached on purpose. xdg-open and gio open run the browser
  # in the foreground, and the browser inherits this script's stdin. When the
  # browser does not fork (or there is no running instance to hand off to),
  # open_url blocks until the browser exits and the terminal's keyboard input
  # goes to the browser instead of this script, which looks like a frozen
  # script that ignores what you type. Backgrounding the launcher and giving it
  # /dev/null for stdin keeps the script's own reads working.
  local url="$1"
  if [ "$DRY_RUN" -eq 1 ]; then
    say "  [dry-run] would open: $url"
    return 0
  fi
  if [ "$NON_INTERACTIVE" -eq 1 ]; then
    return 0
  fi
  say "  Opening: $url"
  if command -v xdg-open >/dev/null 2>&1; then
    ( xdg-open "$url" >/dev/null 2>&1 ) </dev/null &
    disown 2>/dev/null || true
  elif command -v gio >/dev/null 2>&1; then
    ( gio open "$url" >/dev/null 2>&1 ) </dev/null &
    disown 2>/dev/null || true
  else
    warn "no xdg-open or gio found; open this link yourself:"
    say "  $url"
  fi
}

json_escape() {
  # Escape a string for embedding inside a JSON double-quoted value.
  # The only characters that matter for our values are backslash and quote.
  local s="$1"
  s=${s//\\/\\\\}
  s=${s//\"/\\\"}
  printf '%s' "$s"
}

json_field() {
  # Print the first string value for a key, tolerating whitespace around ':'
  # and newlines in the response.
  local key="$1" body="$2"
  printf '%s' "$body" | tr -d '\n' \
    | grep -oE "\"$key\"[[:space:]]*:[[:space:]]*\"[^\"]*\"" | head -n 1 \
    | sed -E "s/\"$key\"[[:space:]]*:[[:space:]]*\"//; s/\"$//"
}

json_id() {
  # json_id srv "$body" -> the first srv-... id. Reads stdin when no body arg.
  local prefix="$1" body="${2:-}"
  [ -n "$body" ] || body=$(cat)
  printf '%s' "$body" | tr -d '\n' \
    | grep -oE "\"id\"[[:space:]]*:[[:space:]]*\"$prefix-[^\"]*\"" | head -n 1 \
    | sed -E "s/.*\"($prefix-[^\"]*)\"/\1/"
}

# ---------------------------------------------------------------------------
# Arguments
# ---------------------------------------------------------------------------

usage() {
  cat <<'USAGE'
Aether deploy engine (Linux)

Usage:
  ./scripts/deploy.sh [options]

Run the interactive setup first (scripts/setup.sh). It writes the answers to
~/.aether-setup/answers.env and the secrets to ~/.aether-setup/deployment.env.
Then deploy with:

  ./scripts/deploy.sh --answers ~/.aether-setup/answers.env

Options:
  --dry-run            Ask the questions, show every action, change nothing.
  --answers FILE       Read answers from FILE (KEY=value lines). Implies
                       --non-interactive.
  --secrets FILE       Read secrets from FILE (KEY=value, chmod 600).
  --set KEY=VALUE      Set one answer or secret (repeatable). Implies
                       --non-interactive.
  --non-interactive    Never prompt; use answers, secrets, and defaults.
  --force              Run even when this machine already has setup state.
                       Without it, a second run exits without changing anything.
  --state-dir DIR      Where to keep resume state (default ~/.aether-setup).
  -h, --help           Show this help.

Environment:
  AETHER_SETUP_DIR     Same as --state-dir.
  RENDER_API_KEY, UPTIME_API_KEY, and the Aether secrets can also be passed
  through the environment for unattended runs.

The Windows engine scripts/deploy.bat takes the same options and reads the same
answers file. The interactive wizard is scripts/setup.sh / setup.bat.
USAGE
}

deployment_input() {
  case "$1" in
    DATABASE_MODE|PLAN|SERVICE_NAME|REGION|DEPLOY_SOURCE|REPO_URL|UPTIME_MODE|ALERT_EMAIL) return 0 ;;
    LOCAL_COPY|RENDER_API_KEY|UPTIME_API_KEY|SERVICE_ID|SERVICE_URL|MONITOR_ID) return 0 ;;
    DATABASE_URL|AETHER_SETUP_EMBEDDING_MODEL|AETHER_SETUP_EMBEDDING_CUSTOM_MODEL|AETHER_EMBEDDING_CUSTOM_URL|AETHER_VAULT_REQUEST_SIGNING_KEY|AETHER_VAULT_PENDING_WAIT_SECONDS|AETHER_VAULT_FCM_SERVICE_ACCOUNT|AETHER_VAULT_INGRESS_QUOTA_BYTES) return 0 ;;
    AETHER_VAULT_DELEGATE_ORIGIN|AETHER_VAULT_DELEGATE_SIGNER|AETHER_VAULT_DELEGATE_RECIPIENT) return 0 ;;
    AETHER_VAULT_INGRESS_IDENTITY_KEY|TELEGRAM_BOT_TOKEN|TELEGRAM_INGRESS_OWNERS|DISCORD_BOT_TOKEN|DISCORD_INGRESS_OWNERS) return 0 ;;
  esac
  return 1
}

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY_RUN=1 ;;
    --non-interactive) NON_INTERACTIVE=1 ;;
    --force) FORCE=1 ;;
    --answers) shift; ANSWERS_FILE="${1:-}" ;;
    --secrets) shift; SECRETS_INPUT="${1:-}" ;;
    --set)
      shift
      _kv="${1:-}"
      _k="${_kv%%=*}"
      _v="${_kv#*=}"
      deployment_input "$_k" || die "unsupported deployment input"
      printf -v "$_k" '%s' "$_v"
      NON_INTERACTIVE=1
      ;;
    --state-dir) shift; STATE_DIR="${1:-}"; STATE_FILE="$STATE_DIR/deployment-state.env"; SECRETS_FILE="$STATE_DIR/deployment.env" ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown option: $1 (try --help)" ;;
  esac
  shift
done

if [ -n "$ANSWERS_FILE" ]; then NON_INTERACTIVE=1; fi

# A machine that already has setup state is not set up again by accident.
# A dry-run is allowed because it changes nothing; everything else needs the
# explicit --force.
if [ -s "$STATE_FILE" ] && [ "$FORCE" -eq 0 ] && [ "$DRY_RUN" -eq 0 ]; then
  say "Aether setup has already run on this machine."
  say "  state: $STATE_FILE"
  say "Nothing was changed. Re-run with --force to update the deployment."
  exit 0
fi

# ---------------------------------------------------------------------------
# Deploy requirements
# ---------------------------------------------------------------------------

[ -f "$REPO_ROOT/pyproject.toml" ] || die "run this from inside the Aether repo"
DEPLOY_PYTHON="${AETHER_SETUP_PYTHON:-${PYTHON:-python3}}"
command -v "$DEPLOY_PYTHON" >/dev/null 2>&1 || die "Python is required"
command -v curl >/dev/null 2>&1 || die "curl is required"

# ---------------------------------------------------------------------------
# Resume state and owner-only secrets
# ---------------------------------------------------------------------------

if [ "$DRY_RUN" -eq 0 ]; then mkdir -p "$STATE_DIR" || die "could not create deployment state directory"; fi

load_kv() {
  # Read KEY=value lines into the shell, without sourcing (no code execution).
  local file="$1"
  [ -f "$file" ] || return 0
  local line key value
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line#$'\xEF\xBB\xBF'}"
    case "$line" in \#*|"") continue ;; esac
    key="${line%%=*}"
    value="${line#*=}"
    value="${value%$'\r'}"
    deployment_input "$key" || continue
    printf -v "$key" '%s' "$value" 2>/dev/null || true
  done < "$file"
}

load_kv "$STATE_DIR/state.env"
load_kv "$STATE_FILE"
if [ -f "$SECRETS_FILE" ]; then load_kv "$SECRETS_FILE"; fi
if [ -n "$SECRETS_INPUT" ] && [ -f "$SECRETS_INPUT" ]; then load_kv "$SECRETS_INPUT"; fi
if [ -n "$ANSWERS_FILE" ] && [ -f "$ANSWERS_FILE" ]; then load_kv "$ANSWERS_FILE"; fi

save_state() {
  local key="$1" value="$2"
  [ -n "$value" ] || return 0
  if [ "$DRY_RUN" -eq 1 ]; then return 0; fi
  touch "$STATE_FILE"
  local tmp
  tmp="$STATE_FILE.tmp"
  grep -v "^$key=" "$STATE_FILE" > "$tmp" 2>/dev/null || true
  printf '%s=%s\n' "$key" "$value" >> "$tmp"
  mv "$tmp" "$STATE_FILE"
}

# ---------------------------------------------------------------------------
# Prompt helpers
# ---------------------------------------------------------------------------

ask_line() {
  # ask_line VARNAME "Question" "default"
  local var="$1" question="$2" default="${3:-}" current answer
  eval current="\${$var:-}"
  if [ -n "$current" ]; then return 0; fi
  if [ "$NON_INTERACTIVE" -eq 1 ]; then
    printf -v "$var" '%s' "$default"
    return 0
  fi
  if [ -n "$default" ]; then
    printf '%s [%s]: ' "$question" "$default"
  else
    printf '%s: ' "$question"
  fi
  IFS= read -r answer || true
  [ -n "$answer" ] || answer="$default"
  printf -v "$var" '%s' "$answer"
}

ask_secret() {
  # ask_secret VARNAME "Question" - reads without echoing, keeps in memory.
  local var="$1" question="$2" current answer
  eval current="\${$var:-}"
  if [ -n "$current" ]; then
    [ "$NON_INTERACTIVE" -eq 0 ] && ok "credential is set"
    return 0
  fi
  if [ "$NON_INTERACTIVE" -eq 1 ]; then
    eval answer="\${$var:-}"
    if [ -z "$answer" ]; then
      warn "no value supplied for $var (non-interactive)"
    fi
    return 0
  fi
  printf '%s: ' "$question"
  stty -echo 2>/dev/null || true
  IFS= read -r answer || true
  stty echo 2>/dev/null || true
  printf '\n'
  printf -v "$var" '%s' "$answer"
}

menu_single() {
  # menu_single VARNAME "Title" default_index option1 "option2" ...
  local var="$1" title="$2" default="$3"
  shift 3
  local options=("$@")
  local current i choice
  eval current="\${$var:-}"
  if [ -n "$current" ]; then
    # Validate against the option labels used as values.
    for i in "${!options[@]}"; do
      if [ "${options[$i]}" = "$current" ]; then return 0; fi
    done
    # Accept a 1-based index in the answers file too.
    case "$current" in
      ''|*[!0-9]*) ;;
      *) if [ "$current" -ge 1 ] && [ "$current" -le "${#options[@]}" ]; then
           printf -v "$var" '%s' "${options[$((current - 1))]}"; return 0
         fi ;;
    esac
    return 0
  fi
  if [ "$NON_INTERACTIVE" -eq 1 ]; then
    printf -v "$var" '%s' "${options[$((default - 1))]}"
    return 0
  fi
  say ""
  say "$title"
  for i in "${!options[@]}"; do
    if [ "$((i + 1))" -eq "$default" ]; then
      printf '  %d) %s (default)\n' "$((i + 1))" "${options[$i]}"
    else
      printf '  %d) %s\n' "$((i + 1))" "${options[$i]}"
    fi
  done
  printf 'Choose [%d]: ' "$default"
  IFS= read -r choice || true
  [ -n "$choice" ] || choice="$default"
  case "$choice" in
    ''|*[!0-9]*) choice="$default" ;;
  esac
  if [ "$choice" -lt 1 ] || [ "$choice" -gt "${#options[@]}" ]; then choice="$default"; fi
  printf -v "$var" '%s' "${options[$((choice - 1))]}"
}

ask_questions() {
  hint ""
  hint_hr
  hint "Aether hosted setup"
  hint_hr
  hint ""

  # 1. Database
  menu_single DATABASE_MODE "1. Database" 1 \
    "neon" \
    "existing" \
    "render"
  case "$DATABASE_MODE" in
    neon) hint "  Neon free tier: 0.5 GB, 100 compute-hours/month, does not expire." ;;
    render) warn "Render's free Postgres expires 30 days after creation (14-day grace), 1 GB, no backups. Neon is recommended." ;;
    existing) hint "  You will paste a Postgres connection string (keep sslmode=require)." ;;
  esac

  # 6. Render plan
  hint ""
  menu_single PLAN "6. Render plan" 1 \
    "free" \
    "starter"

  # 7. Render details
  ask_line SERVICE_NAME "7a. Render service name" "aether"
  if [ "$NON_INTERACTIVE" -eq 0 ] && [ "$DRY_RUN" -eq 0 ]; then
    while :; do
      _code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 8 "https://$SERVICE_NAME.onrender.com" 2>/dev/null || echo 000)
      case "$_code" in
        200|301|302|403|503)
          warn "https://$SERVICE_NAME.onrender.com already answers (HTTP $_code)."
          say "  Render would append a suffix and need one extra redeploy."
          printf '  Service name [%s]: ' "$SERVICE_NAME"
          IFS= read -r _newname || true
          [ -n "$_newname" ] || break
          SERVICE_NAME="$_newname"
          ;;
        *) break ;;
      esac
    done
  fi
  menu_single REGION "7b. Render region" 1 oregon ohio virginia frankfurt singapore
  hint ""
  hint "  7c. Deploy source"
  hint "    public - deploy the upstream repo (https://github.com/Vedant-Git-dev/Aether)"
  hint "    fork   - deploy your own fork (required for full API automation and commits)"
  menu_single DEPLOY_SOURCE "  Deploy source" 1 "public" "fork"
  if [ "$DEPLOY_SOURCE" = "fork" ]; then
    ask_line REPO_URL "  Your fork URL" "https://github.com/CHANGE_ME/Aether"
    hint "  Dashboard: New, Blueprint, connect GitHub, pick the fork."
  else
    REPO_URL="https://github.com/Vedant-Git-dev/Aether"
  fi
  REPO_URL="${REPO_URL%.git}"
  REPO_URL=$(printf '%s' "$REPO_URL" | sed 's#^git@github.com:#https://github.com/#')

  # 8. Uptime monitoring
  hint ""
  hint "  8. Uptime monitoring (keeps the free instance awake and alerts you)"
  hint "    api     - create a keyword monitor with your UptimeRobot API key"
  hint "    email   - no API key: UptimeRobot emails you a one-click confirm link"
  hint "    manual  - print the exact steps and open the page"
  hint "    skip    - do nothing"
  menu_single UPTIME_MODE "  Uptime monitoring" 1 "api" "email" "manual" "skip"
  if [ "$UPTIME_MODE" = "api" ] || [ "$UPTIME_MODE" = "email" ]; then
    ask_line ALERT_EMAIL "  Alert email address" ""
  fi

  # 9. Local copy
  menu_single LOCAL_COPY "9. Also set up a local copy for testing?" 1 "no" "yes"

  hint ""
  hint_hr
  hint "Choices"
  hint_hr
  hint "  database:        $DATABASE_MODE"
  hint "  plan:            $PLAN"
  hint "  service name:    $SERVICE_NAME"
  hint "  region:          $REGION"
  hint "  deploy source:   $DEPLOY_SOURCE ($REPO_URL)"
  hint "  uptime:          $UPTIME_MODE"
  hint "  local copy:      $LOCAL_COPY"
  if [ "$NON_INTERACTIVE" -eq 0 ] && [ "$DRY_RUN" -eq 0 ]; then
    local go
    printf 'Proceed? [Y/n]: '
    IFS= read -r go || true
    case "$go" in
      [Nn]*) die "stopped at your request; nothing was changed" ;;
    esac
  fi
}

# ---------------------------------------------------------------------------
# Credentials and generated secrets
# ---------------------------------------------------------------------------

gather_credentials() {
  hint ""
  hint_hr
  hint "Credentials"
  hint_hr
  hint ""

  # --- Render account and API key ---------------------------------------
  # Only one browser tab is opened. The API key is what the next prompt needs,
  # so the API-keys page is opened and the sign-up link is printed instead of
  # also opening it (two Render tabs in a row was noise).
  hint "A Render account is required. If you do not have one, create it first:"
  hint "  https://dashboard.render.com/register"
  hint "  Render dashboard: https://dashboard.render.com"
  hint ""
  hint "A Render API key lets this script create and configure everything."
  hint "Without one, the script writes a Blueprint and walks you through the"
  hint "dashboard instead."
  open_url "https://dashboard.render.com/u/settings#api-keys"
  hint "  Render Dashboard, top right, Account Settings, API Keys, Create API Key."
  ask_secret RENDER_API_KEY "Render API key (or press Enter to skip and use the dashboard)"
  if [ -n "$RENDER_API_KEY" ]; then
    hint "  Render API key is set."
  else
    hint "  No Render API key: the dashboard walkthrough will be used."
  fi

  # --- Database ----------------------------------------------------------
  case "$DATABASE_MODE" in
    neon)
      hint ""
      hint "Neon free Postgres (recommended). Steps:"
      hint "  1. Create a project at https://console.neon.tech"
      hint "  2. Open the project, copy the connection string"
      hint "  3. Keep sslmode=require"
      open_url "https://console.neon.tech"
      ask_secret DATABASE_URL "Paste the Neon connection string (postgresql://...?sslmode=require)"
      ;;
    existing)
      ask_secret DATABASE_URL "Paste your Postgres connection string (keep sslmode=require)"
      ;;
    render)
      warn "Render's free Postgres expires 30 days after creation; Neon is recommended."
      hint "Create it in the dashboard: New, Postgres. Then copy its External"
      hint "Connection String here."
      open_url "https://dashboard.render.com/new/database"
      ask_secret DATABASE_URL "Paste the Render Postgres external connection string"
      ;;
  esac
  ask_secret AETHER_VAULT_REQUEST_SIGNING_KEY "Vault request signing key from your operator workstation"
  if [ "$UPTIME_MODE" = "api" ]; then
    ask_secret UPTIME_API_KEY "UptimeRobot API key"
  fi
}

# ---------------------------------------------------------------------------
# Render
# ---------------------------------------------------------------------------

HEALTH_PATH='/healthz'
ENV_JSON=""
ENV_KEYS=()
ENV_VALS=()

add_env() {
  local k="$1" v="$2"
  [ -n "$v" ] || return 0
  local e
  e="{\"key\":\"$(json_escape "$k")\",\"value\":\"$(json_escape "$v")\"}"
  if [ -n "$ENV_JSON" ]; then ENV_JSON="$ENV_JSON,$e"; else ENV_JSON="$e"; fi
  ENV_KEYS+=("$k")
  ENV_VALS+=("$v")
}

build_env_vars() {
  ENV_JSON=""
  ENV_KEYS=()
  ENV_VALS=()
  add_env DATABASE_URL "$DATABASE_URL"
  case "$AETHER_SETUP_EMBEDDING_MODEL" in
    "") ;;
    off|custom|gemini-embedding-001|gemini-embedding-2|openai/text-embedding-3-small|openai/text-embedding-3-large)
      add_env AETHER_SETUP_EMBEDDING_MODEL "$AETHER_SETUP_EMBEDDING_MODEL"
      ;;
    *) die "choose an embedding model, custom, or off" ;;
  esac
  if [ "$AETHER_SETUP_EMBEDDING_MODEL" = custom ]; then
    [[ "$AETHER_SETUP_EMBEDDING_CUSTOM_MODEL" =~ ^[a-zA-Z0-9][a-zA-Z0-9_.:/-]{0,159}$ ]] ||
      die "enter the other embedding model name"
    add_env AETHER_SETUP_EMBEDDING_CUSTOM_MODEL "$AETHER_SETUP_EMBEDDING_CUSTOM_MODEL"
    add_env AETHER_EMBEDDING_CUSTOM_URL "$AETHER_EMBEDDING_CUSTOM_URL"
  fi
  add_env AETHER_VAULT_REQUEST_SIGNING_KEY "$AETHER_VAULT_REQUEST_SIGNING_KEY"
  add_env AETHER_VAULT_DELEGATE_ORIGIN "$AETHER_VAULT_DELEGATE_ORIGIN"
  add_env AETHER_VAULT_DELEGATE_SIGNER "$AETHER_VAULT_DELEGATE_SIGNER"
  add_env AETHER_VAULT_DELEGATE_RECIPIENT "$AETHER_VAULT_DELEGATE_RECIPIENT"
  add_env AETHER_VAULT_PENDING_WAIT_SECONDS "$AETHER_VAULT_PENDING_WAIT_SECONDS"
  add_env AETHER_VAULT_FCM_SERVICE_ACCOUNT "$AETHER_VAULT_FCM_SERVICE_ACCOUNT"
  add_env AETHER_VAULT_INGRESS_QUOTA_BYTES "$AETHER_VAULT_INGRESS_QUOTA_BYTES"
  add_env AETHER_VAULT_INGRESS_IDENTITY_KEY "$AETHER_VAULT_INGRESS_IDENTITY_KEY"
  add_env TELEGRAM_BOT_TOKEN "$TELEGRAM_BOT_TOKEN"
  add_env TELEGRAM_INGRESS_OWNERS "$TELEGRAM_INGRESS_OWNERS"
  add_env DISCORD_BOT_TOKEN "$DISCORD_BOT_TOKEN"
  add_env DISCORD_INGRESS_OWNERS "$DISCORD_INGRESS_OWNERS"
  [ -z "$SERVICE_URL" ] || add_env AETHER_PUBLIC_URL "$SERVICE_URL"
}

render_api() {
  local method="$1" path="$2" data="${3:-}"
  if [ "$DRY_RUN" -eq 1 ]; then
    say "  [dry-run] Render API $method $path"
    return 0
  fi
  if [ -n "$data" ]; then
    curl -fsS --connect-timeout 10 --max-time 60 \
      -X "$method" "$RENDER_API$path" \
      -H "Authorization: Bearer $RENDER_API_KEY" \
      -H "Accept: application/json" \
      -H "Content-Type: application/json" \
      --data-binary "$data"
  else
    curl -fsS --connect-timeout 10 --max-time 60 \
      -X "$method" "$RENDER_API$path" \
      -H "Authorization: Bearer $RENDER_API_KEY" \
      -H "Accept: application/json"
  fi
}

find_render_service() {
  # Print the service id for SERVICE_NAME, or nothing.
  local body
  body=$(render_api GET "/services?name=$SERVICE_NAME&limit=20")
  printf '%s' "$body" | tr '}' '\n' | grep -E "\"name\"[[:space:]]*:[[:space:]]*\"$SERVICE_NAME\"" | head -n 1 \
    | json_id srv
}

render_service_url() {
  local body
  body=$(render_api GET "/services/$SERVICE_ID")
  json_field "url" "$body"
}

create_render_service() {
  local owner body
  if [ "$DRY_RUN" -eq 1 ]; then
    say "  [dry-run] would look up the workspace id via GET /owners"
    owner="tea-dryrun"
  else
    body=$(render_api GET "/owners?limit=1")
    owner=$(json_id tea "$body")
  fi
  [ -n "$owner" ] || die "could not read your Render workspace id; check the API key"

  [ -n "$SERVICE_URL" ] || SERVICE_URL="https://$SERVICE_NAME.onrender.com"
  build_env_vars
  local details
  details="{\"runtime\":\"docker\",\"plan\":\"$PLAN\",\"region\":\"$REGION\",\"healthCheckPath\":\"$HEALTH_PATH\",\"envSpecificDetails\":{\"dockerfilePath\":\"./Dockerfile\",\"dockerContext\":\".\"}"
  details="$details}"
  local payload
  payload="{\"type\":\"web_service\",\"name\":\"$(json_escape "$SERVICE_NAME")\",\"ownerId\":\"$owner\",\"repo\":\"$(json_escape "$REPO_URL")\",\"autoDeploy\":\"yes\",\"envVars\":[$ENV_JSON],\"serviceDetails\":$details}"

  if [ "$DRY_RUN" -eq 1 ]; then
    say "  [dry-run] would POST /services to create '$SERVICE_NAME' on plan '$PLAN' in $REGION"
    SERVICE_ID="srv-dryrun"
    SERVICE_URL="https://$SERVICE_NAME.onrender.com"
    return 0
  fi
  say "  Creating Render service '$SERVICE_NAME'..."
  body=$(render_api POST "/services" "$payload")
  SERVICE_ID=$(json_id srv "$body")
  if [ -z "$SERVICE_ID" ]; then
    die "service creation failed. Check the Render dashboard."
  fi
  ok "created service $SERVICE_ID"
  save_state SERVICE_ID "$SERVICE_ID"
  open_url "https://dashboard.render.com/web/$SERVICE_ID"
}

update_render_public_url() {
  [ -n "$SERVICE_URL" ] || return 0
  say "  Updating AETHER_PUBLIC_URL to $SERVICE_URL"
  if [ "$DRY_RUN" -eq 1 ]; then
    say "  [dry-run] would PUT /services/$SERVICE_ID/env-vars/AETHER_PUBLIC_URL"
    return 0
  fi
  render_api PUT "/services/$SERVICE_ID/env-vars/AETHER_PUBLIC_URL" \
    "{\"value\":\"$(json_escape "$SERVICE_URL")\"}" >/dev/null
  say "  Public URL updated."
}

trigger_render_deploy() {
  local body
  if [ "$DRY_RUN" -eq 1 ]; then
    say "  [dry-run] would POST /services/$SERVICE_ID/deploys"
    DEPLOY_ID="dep-dryrun"
    return 0
  fi
  say "  Triggering a deploy..."
  body=$(render_api POST "/services/$SERVICE_ID/deploys" "{\"clearCache\":\"clear\"}") || die "could not queue the deploy"
  DEPLOY_ID=$(json_id dep "$body")
  if [ -n "$DEPLOY_ID" ]; then say "  Deploy $DEPLOY_ID queued."; fi
  [ -n "$DEPLOY_ID" ] || warn "could not read the deploy id; using the latest deploy instead"
}

poll_render_deploy() {
  if [ "$DRY_RUN" -eq 1 ]; then
    say "  [dry-run] would poll the deploy until live"
    return 0
  fi
  say "  Waiting for the deploy (this is the slow part; first build is a few minutes)."
  local body status tries=0
  while [ "$tries" -lt 120 ]; do
    if [ -n "$DEPLOY_ID" ]; then
      body=$(render_api GET "/services/$SERVICE_ID/deploys/$DEPLOY_ID")
    else
      body=$(render_api GET "/services/$SERVICE_ID/deploys?limit=1")
    fi
    status=$(json_field "status" "$body")
    case "$status" in
      live)
        ok "deploy is live"
        return 0 ;;
      build_failed|update_failed|pre_deploy_failed|canceled|deactivated)
        warn "deploy ended with status: $status"
        show_deploy_logs
        return 1 ;;
      "")
        if [ $((tries % 6)) -eq 0 ]; then printf '  ... waiting for the deploy\n'; fi ;;
      created|build_in_progress|update_in_progress|pre_deploy_in_progress)
        printf '  ... %s\n' "$status" ;;
    esac
    tries=$((tries + 1))
    sleep 10
  done
  warn "timed out waiting for the deploy; check the Render dashboard"
  return 1
}

show_deploy_logs() {
  [ "$DRY_RUN" -eq 1 ] && return 0
  say "  Full build log: https://dashboard.render.com/web/$SERVICE_ID/deploys"
}

# --- Blueprint (no API key) -------------------------------------------

write_blueprint() {
  build_env_vars
  local path="$STATE_DIR/render.yaml"
  local envlines k
  local keys="DATABASE_URL AETHER_VAULT_REQUEST_SIGNING_KEY"
  if [ -n "$AETHER_VAULT_DELEGATE_ORIGIN" ]; then
    keys="$keys AETHER_VAULT_DELEGATE_ORIGIN AETHER_VAULT_DELEGATE_SIGNER AETHER_VAULT_DELEGATE_RECIPIENT"
  fi
  envlines=""
  for k in $keys; do
    envlines="$envlines      - key: $k
        sync: false
"
  done
  case "$AETHER_SETUP_EMBEDDING_MODEL" in
    off|custom|gemini-embedding-001|gemini-embedding-2|openai/text-embedding-3-small|openai/text-embedding-3-large)
      envlines="$envlines      - key: AETHER_SETUP_EMBEDDING_MODEL
        value: '$AETHER_SETUP_EMBEDDING_MODEL'
"
      ;;
  esac
  if [ "$AETHER_SETUP_EMBEDDING_MODEL" = custom ]; then
    envlines="$envlines      - key: AETHER_SETUP_EMBEDDING_CUSTOM_MODEL
        value: '$AETHER_SETUP_EMBEDDING_CUSTOM_MODEL'
      - key: AETHER_EMBEDDING_CUSTOM_URL
        sync: false
"
  fi
  {
    printf '%s\n' \
      "# Generated by scripts/setup.sh for Aether. No secrets live here." \
      "# Commit this as render.yaml in your fork, or create a Blueprint from" \
      "# the repo. Values marked sync: false are entered in the Render" \
      "# Dashboard and stored there." \
      "services:" \
      "  - type: web" \
      "    name: $SERVICE_NAME" \
      "    runtime: docker" \
      "    plan: $PLAN" \
      "    region: $REGION"
    printf '    dockerfilePath: ./Dockerfile\n    dockerContext: .\n'
    printf '    healthCheckPath: %s\n' "$HEALTH_PATH"
    printf '    envVars:\n'
    printf '%s' "$envlines"
    printf '      - key: AETHER_PUBLIC_URL\n        fromService:\n          name: %s\n          type: web\n          envVarKey: RENDER_EXTERNAL_URL\n' "$SERVICE_NAME"
  } > "$path"
  ok "Blueprint written to $path"
  say ""
  say "Dashboard route:"
  say "  1. Push $path as render.yaml to the repo ($REPO_URL)."
  say "  2. Open https://dashboard.render.com/blueprints and connect it."
  say "  3. Render prompts only for the variables this plan uses."
  say "     Enter the database connection and request signer from your operator workstation."
  open_url "https://dashboard.render.com/blueprints"
  say ""
  SERVICE_URL="https://$SERVICE_NAME.onrender.com"
  save_state SERVICE_URL "$SERVICE_URL"
}

deploy_dashboard_route() {
  # When there is no API key, we cannot create or poll the service. Walk through
  # the dashboard, then continue with verification against the predicted URL.
  warn "No Render API key: creating the service in the dashboard."
  if [ "$DRY_RUN" -eq 1 ]; then
    SERVICE_URL="https://$SERVICE_NAME.onrender.com"
    say "  [dry-run] would write a bootstrap-only Render blueprint"
    return 0
  fi
  write_blueprint
  say ""
  say "After the dashboard deploy finishes, this script will verify the URL:"
  say "  $SERVICE_URL"
}

check_existing_service() {
  [ "$DRY_RUN" -eq 0 ] || return 0
  RENDER_API_KEY="$RENDER_API_KEY" AETHER_RENDER_API="$RENDER_API" \
    DATABASE_URL="$DATABASE_URL" AETHER_VAULT_REQUEST_SIGNING_KEY="$AETHER_VAULT_REQUEST_SIGNING_KEY" \
    PYTHONPATH="$REPO_ROOT/src${PYTHONPATH:+:$PYTHONPATH}" \
    "$DEPLOY_PYTHON" -m aether.setup.deploy "$SERVICE_ID" ||
    die "existing service needs operator review. Follow DEPLOYMENT.md before updating."
}

update_existing_env() {
  local i
  for i in "${!ENV_KEYS[@]}"; do
    [ "$DRY_RUN" -eq 1 ] && continue
    render_api PUT "/services/$SERVICE_ID/env-vars/${ENV_KEYS[$i]}" \
      "{\"value\":\"$(json_escape "${ENV_VALS[$i]}")\"}" >/dev/null || die "could not update the serving environment"
  done
  ok "updated environment variables on the existing service"
}

# ---------------------------------------------------------------------------
# UptimeRobot
# ---------------------------------------------------------------------------

ur_call() {
  local endpoint="$1"; shift
  curl -sS -X POST "$UPTIMEROBOT_API/$endpoint" \
    -H "cache-control: no-cache" \
    --data-urlencode "api_key=$UPTIME_API_KEY" \
    --data-urlencode "format=json" \
    "$@"
}

ur_find_monitor() {
  local body
  body=$(ur_call getMonitors --data-urlencode "limit=50")
  printf '%s' "$body" | tr '{' '\n' \
    | grep -F "$SERVICE_URL/healthz" \
    | head -n 1 \
    | grep -oE '"id"[[:space:]]*:[[:space:]]*[0-9]+' | head -n 1 | sed 's/.*:[[:space:]]*//'
}

ur_monitor_status() {
  local id="$1" body
  body=$(ur_call getMonitors --data-urlencode "monitors=$id")
  printf '%s' "$body" | tr '{' '\n' | grep -E "\"id\"[[:space:]]*:[[:space:]]*$id([^0-9]|$)" | head -n 1 \
    | grep -oE '"status"[[:space:]]*:[[:space:]]*[0-9]+' | head -n 1 | sed 's/.*:[[:space:]]*//'
}

uptime_ensure_monitor() {
  local target="$SERVICE_URL/healthz" body existing
  if [ "$DRY_RUN" -eq 1 ]; then
    say "  [dry-run] would create or update an UptimeRobot keyword monitor on $target"
    MONITOR_ID="dryrun"
    return 0
  fi
  [ -n "$UPTIME_API_KEY" ] || return 0
  existing=$(ur_find_monitor)
  say "  Alerts go to the email on your UptimeRobot account; make sure it is the address you want."
  if [ -n "$existing" ]; then
    MONITOR_ID="$existing"
    say "  Updating existing monitor $MONITOR_ID"
    body=$(ur_call editMonitor \
      --data-urlencode "id=$MONITOR_ID" \
      --data-urlencode "friendly_name=aether $SERVICE_NAME" \
      --data-urlencode "url=$target" \
      --data-urlencode "interval=300")
  else
    say "  Creating keyword monitor on $target"
    body=$(ur_call newMonitor \
      --data-urlencode "friendly_name=aether $SERVICE_NAME" \
      --data-urlencode "url=$target" \
      --data-urlencode "type=2" \
      --data-urlencode "keyword_type=1" \
      --data-urlencode "keyword_value=ok" \
      --data-urlencode "interval=300")
    MONITOR_ID=$(printf '%s' "$body" | grep -oE '"id"[[:space:]]*:[[:space:]]*[0-9]+' | head -n 1 | sed 's/.*:[[:space:]]*//')
  fi
  if printf '%s' "$body" | grep -q '"stat":"ok"'; then
    ok "monitor ready (id ${MONITOR_ID:-unknown})"
    save_state MONITOR_ID "$MONITOR_ID"
  else
    warn "UptimeRobot said: $(printf '%s' "$body" | head -c 300)"
    warn "Falling back to the manual steps."
    uptime_manual
  fi
}

uptime_email_flow() {
  local target="$SERVICE_URL/healthz"
  if [ "$DRY_RUN" -eq 1 ]; then
    say "  [dry-run] would submit the UptimeRobot no-API-key monitor request"
    return 0
  fi
  if command -v python3 >/dev/null 2>&1; then
    say "  Submitting the no-API-key monitor request (proof of work)..."
    if python3 - "$target" "$ALERT_EMAIL" <<'PY'
import hashlib, json, sys, urllib.parse, urllib.request
url, email = sys.argv[1], sys.argv[2]
base = "https://api.uptimerobot.com/agentic/agent-monitor"
q = urllib.parse.urlencode({"email": email, "url": url})
with urllib.request.urlopen(base + "/challenge?" + q, timeout=30) as r:
    ch = json.load(r)
nonce, ts, diff, sig = ch["nonce"], ch["timestamp"], ch["difficulty"], ch["signature"]
counter = 0
while True:
    h = hashlib.sha256(f"{nonce}|{counter}".encode()).digest()
    z = 0
    for b in h:
        if b == 0:
            z += 8
        else:
            z += 8 - b.bit_length()
            break
    if z >= diff:
        break
    counter += 1
body = json.dumps({"email": email, "url": url, "nonce": nonce,
                   "timestamp": ts, "counter": counter, "signature": sig}).encode()
req = urllib.request.Request(base, data=body, headers={"Content-Type": "application/json"})
with urllib.request.urlopen(req, timeout=30) as r:
    print(r.read().decode())
PY
    then
      ok "request accepted; check $ALERT_EMAIL for the UptimeRobot activation link"
    else
      warn "the request failed; opening the browser flow instead"
      open_url "https://uptimerobot.com/quick-start?url=$(urlencode "$target")&email=$(urlencode "$ALERT_EMAIL")"
    fi
  else
    say "  Opening the UptimeRobot browser flow (no API key needed)."
    open_url "https://uptimerobot.com/quick-start?url=$(urlencode "$target")&email=$(urlencode "$ALERT_EMAIL")"
  fi
  say "  Your inbox: click Activate in the email from UptimeRobot (link expires in 24h)."
}

uptime_manual() {
  say "  Manual monitoring steps:"
  say "    1. Open https://uptimerobot.com and create a free account."
  say "    2. Add a New Monitor, monitor type Keyword."
  say "    3. URL: $SERVICE_URL/healthz"
  say "    4. Keyword type: exists; keyword: ok"
  say "    5. Interval: 5 minutes (free plan minimum)."
  say "    6. Save. The 5-minute check keeps the free instance from spinning down."
  open_url "https://dashboard.uptimerobot.com/integrations"
}

run_uptime() {
  case "$UPTIME_MODE" in
    api) uptime_ensure_monitor ;;
    email)
      if [ "${AETHER_SETUP_MANAGES_UPTIME_EMAIL:-0}" != "1" ]; then
        uptime_email_flow
      fi
      ;;
    manual) uptime_manual ;;
    skip) say "  Uptime monitoring skipped at your request." ;;
  esac
}

verify_monitor() {
  [ -n "$UPTIME_API_KEY" ] || return 0
  [ "$UPTIME_MODE" = "api" ] || return 0
  [ "$DRY_RUN" -eq 1 ] && return 0
  [ -n "$MONITOR_ID" ] || return 0
  local status tries=0
  while [ "$tries" -lt 12 ]; do
    status=$(ur_monitor_status "$MONITOR_ID")
    case "$status" in
      2) ok "monitor reports UP"; return 0 ;;
      8|9) warn "monitor reports DOWN; the service may still be starting"; return 0 ;;
      *) : ;;
    esac
    tries=$((tries + 1))
    sleep 10
  done
  say "  Monitor created; its first check (up to 5 minutes) is still pending."
}

# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------

verify_health() {
  local body tries=0
  if [ "$DRY_RUN" -eq 1 ]; then say "  [dry-run] would verify $SERVICE_URL/healthz"; return 0; fi
  say "  Checking $SERVICE_URL/healthz ..."
  while [ "$tries" -lt 40 ]; do
    body=$(curl -fsS --max-time 25 "$SERVICE_URL/healthz" 2>/dev/null || true)
    if printf '%s' "$body" | tr -d ' \n\r\t' | grep -q '"ok":true'; then
      ok "healthz returned {\"ok\":true}"; return 0
    fi
    tries=$((tries + 1))
    sleep 10
  done
  warn "healthz did not return ok in time"
  if [ -n "$SERVICE_ID" ] && [ -n "$RENDER_API_KEY" ]; then
    local events
    events=$(render_api GET "/services/$SERVICE_ID/events?limit=40")
    if printf '%s' "$events" | grep -q 'DATABASE_URL is not set'; then
      warn "The app is failing because DATABASE_URL is not set on the Render service."
      say "  Fix: Render Dashboard, the service, Environment: add DATABASE_URL,"
      say "  AETHER_VAULT_REQUEST_SIGNING_KEY, then Save and deploy. Or re-run this script."
    fi
  fi
  return 1
}

verify_panel() {
  if [ "$DRY_RUN" -eq 1 ]; then say "  [dry-run] would verify the panel at $SERVICE_URL/"; return 0; fi
  local code
  code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 25 "$SERVICE_URL/" || true)
  case "$code" in
    200) ok "panel is served (HTTP 200)" ;;
    503) warn "panel build is missing (HTTP 503); check the Docker build log" ;;
    *) warn "panel returned HTTP $code" ;;
  esac
}

verify_migrations() {
  [ "$DRY_RUN" -eq 1 ] && return 0
  [ -n "$SERVICE_ID" ] || return 0
  local body
  body=$(render_api GET "/services/$SERVICE_ID/events?limit=40")
  if printf '%s' "$body" | grep -qi 'database ready' || printf '%s' "$body" | grep -qi 'migrations applied'; then
    ok "migrations ran (the boot log shows the database ready line)"
  else
    say "  Migrations run on boot; confirm in the Render logs:"
    say "  https://dashboard.render.com/web/$SERVICE_ID/logs"
  fi
}

local_copy_steps() {
  [ "$LOCAL_COPY" = "yes" ] || return 0
  say ""
  hr
  say "Local copy for testing"
  hr
  say "  git clone $REPO_URL && cd Aether"
  say "  python -m venv .venv && source .venv/bin/activate"
  say "  pip install -e \".[dev]\""
  say "  cd webapp && npm ci && npm run build && cd .."
  say "  Use a separate database and request signer for the local instance."
}

summary() {
  say ""
  hr
  say "Done"
  hr
  say "  Live URL:   $SERVICE_URL"
  say "  Panel:      $SERVICE_URL"
  say "  Health:     $SERVICE_URL/healthz"
  say "  Enroll the phone and approve panel sign-in there."
  say "  Configure processors in the paired panel."
}


on_interrupt() {
  say ""
  warn "Interrupted. Nothing was deleted."
  if [ -s "$STATE_FILE" ]; then
    say "  Resume with: $0 --force"
  else
    say "  Resume with: $0"
  fi
  if [ -n "$SERVICE_ID" ]; then say "  Render service: $SERVICE_ID ($SERVICE_NAME)"; fi
  if [ -n "$SERVICE_URL" ]; then say "  URL: $SERVICE_URL"; fi
  say "  State: $STATE_FILE"
  exit 130
}
trap on_interrupt INT

main() {
  ask_questions
  gather_credentials
  if [ "$DRY_RUN" -eq 0 ] && [ -z "$AETHER_VAULT_REQUEST_SIGNING_KEY" ]; then
    die "AETHER_VAULT_REQUEST_SIGNING_KEY is required. See DEPLOYMENT.md."
  fi
  if [ -z "$DATABASE_URL" ]; then
    if [ "$DRY_RUN" -eq 1 ]; then
      warn "DATABASE_URL is empty; a real run would stop here."
    else
      die "DATABASE_URL is required. Re-run and paste the Neon, existing, or Render Postgres connection string."
    fi
  fi

  say ""
  hr
  if [ -n "${AETHER_UPGRADE_SERVICE:-}" ] && { [ "$SERVICE_ID" != "$AETHER_UPGRADE_SERVICE" ] || [ -z "$RENDER_API_KEY" ]; }; then
    die "Could not identify the saved Render service for upgrade."
  fi
  say "Deploying to Render"
  hr
  if [ -n "$RENDER_API_KEY" ]; then
    say "  Using the Render API."
    # Reuse the id from a previous run when it still exists. Render may append
    # a suffix to the onrender.com subdomain, so name lookup can miss it.
    if [ -n "$SERVICE_ID" ] && [ "$DRY_RUN" -eq 0 ]; then
      if ! render_api GET "/services/$SERVICE_ID" | grep -q '"id"'; then
        [ -z "${AETHER_UPGRADE_SERVICE:-}" ] || die "Could not access the saved Render service."
        SERVICE_ID=""
      fi
    fi
    [ -n "$SERVICE_ID" ] || SERVICE_ID=$(find_render_service)
    if [ -n "$SERVICE_ID" ]; then
      ok "found existing service $SERVICE_ID (updating, not creating)"
      check_existing_service
      SERVICE_URL=$(render_service_url)
      save_state SERVICE_URL "$SERVICE_URL"
      build_env_vars
      update_existing_env
      trigger_render_deploy
    else
      create_render_service
      local real_url
      real_url=$(render_service_url)
      if [ -n "$real_url" ] && [ "$real_url" != "$SERVICE_URL" ]; then
        SERVICE_URL="$real_url"
        update_render_public_url
      elif [ -n "$real_url" ]; then
        SERVICE_URL="$real_url"
      fi
      save_state SERVICE_URL "$SERVICE_URL"
    fi
    poll_render_deploy || die "deployment failed"
  else
    deploy_dashboard_route
    say ""
    if [ "$NON_INTERACTIVE" -eq 0 ]; then
      say "Once the dashboard deploy is live, press Enter to continue to verification."
      IFS= read -r _ || true
    else
      say "After the dashboard deploy finishes, verification uses: $SERVICE_URL"
    fi
  fi

  say ""
  hr
  say "Uptime monitoring"
  hr
  run_uptime

  say ""
  hr
  say "Verification"
  hr
  verify_health || die "deployment health check failed"
  verify_panel || true
  verify_migrations || true
  verify_monitor || true

  local_copy_steps
  summary
}

main "$@"
