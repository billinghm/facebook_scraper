#!/usr/bin/env bash
# One-shot, idempotent server setup for facebook_scraper on Ubuntu.
#
#   deploy/server_setup.sh [--dry-run] [--user NAME] [--venv PATH] [--with-deps]
#
# Run it as the service user (it calls sudo only for /etc/systemd and apt-style
# system steps), or as root with --user. Safe to re-run: every step checks first.
#
# It contains no secrets and asks for none. It creates .env from the template and
# STOPS so you can fill it in; the Claude login is a separate interactive step.
#
#   --dry-run     print every action that would change something; change nothing
#   --user NAME   the account the timers run as (default: the sudo caller, else
#                 the current user, else the owner of the repo)
#   --venv PATH   python venv (default: first of ../../venv, ../../.venv,
#                 ./.venv found next to this repo)
#   --with-deps   also run `playwright install-deps chromium` (apt packages, needs sudo)
set -euo pipefail

DRY=0
WITH_DEPS=0
SERVICE_USER=""
VENV=""
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run)   DRY=1 ;;
    --with-deps) WITH_DEPS=1 ;;
    --user)      SERVICE_USER="${2:?--user needs a name}"; shift ;;
    --venv)      VENV="${2:?--venv needs a path}"; shift ;;
    -h|--help)   sed -n '2,17p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "Unknown option: $1 (try --help)" >&2; exit 2 ;;
  esac
  shift
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
SYSTEMD_DIR="/etc/systemd/system"

# What the committed units were written with. They are templates: this script
# rewrites these to the real user and paths when installing, so the repo copies
# never need editing.
TPL_USER="billinghm"
TPL_HOME="/home/billinghm"
TPL_APP="/home/billinghm/Documents/projects/portal/apps/facebook_scraper"
TPL_VENV="/home/billinghm/Documents/projects/portal/venv"

say()  { printf '%s\n' "$*"; }
step() { printf '\n== %s\n' "$*"; }
warn() { printf 'WARN: %s\n' "$*" >&2; }
die()  { printf 'FAIL: %s\n' "$*" >&2; exit 1; }
# Run a state-changing command, or just print it under --dry-run.
act() {
  if [ "$DRY" = 1 ]; then printf '[dry-run] %s\n' "$*"; else "$@"; fi
}

# ── Who and where ───────────────────────────────────────────────────────────
if [ -z "$SERVICE_USER" ]; then
  if [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != root ]; then SERVICE_USER="$SUDO_USER"
  elif [ "$(id -un)" != root ]; then SERVICE_USER="$(id -un)"
  else SERVICE_USER="$(stat -c %U "$APP_DIR")"
  fi
fi
[ "$SERVICE_USER" != root ] || die "refusing to run the timers as root; pass --user NAME"
id "$SERVICE_USER" >/dev/null 2>&1 || die "no such user: $SERVICE_USER"
SERVICE_HOME="$(getent passwd "$SERVICE_USER" | cut -d: -f6)"

if [ -z "$VENV" ]; then
  for cand in "$APP_DIR/../../venv" "$APP_DIR/../../.venv" "$APP_DIR/.venv"; do
    if [ -x "$cand/bin/python" ]; then VENV="$(cd "$cand" && pwd)"; break; fi
  done
fi

# Commands as the service user, whoever is running this script.
as_svc() {
  if [ "$(id -un)" = "$SERVICE_USER" ]; then "$@"
  else sudo -u "$SERVICE_USER" -H "$@"; fi
}
# Same, through a login shell so ~/.profile PATH additions apply.
as_svc_login() { as_svc bash -lc "$1"; }

say "repo:          $APP_DIR"
say "service user:  $SERVICE_USER ($SERVICE_HOME)"
say "venv:          ${VENV:-<none found>}"
[ "$DRY" = 1 ] && say "mode:          DRY RUN (nothing will be changed)"

PENDING=()

# ── 1. Python environment ───────────────────────────────────────────────────
step "Python environment"
if [ -z "$VENV" ] || [ ! -x "$VENV/bin/python" ]; then
  die "no venv found. Create one (python3 -m venv ~/venv) or pass --venv PATH, then re-run."
fi
act as_svc "$VENV/bin/pip" install -r "$APP_DIR/requirements.txt"
# Chromium serves two jobs: capturing Facebook GraphQL credentials, and the Grays
# auction adapter. ~400MB, one-off, per user (lives in ~/.cache/ms-playwright).
act as_svc "$VENV/bin/playwright" install chromium
if [ "$WITH_DEPS" = 1 ]; then
  act sudo "$VENV/bin/playwright" install-deps chromium
else
  say "If Chromium fails to start on a bare server, re-run with --with-deps"
  say "(or: sudo $VENV/bin/playwright install-deps chromium)."
fi

# ── 2. .env ─────────────────────────────────────────────────────────────────
step "Settings file (.env)"
ENV_FILE="$APP_DIR/.env"
if [ ! -f "$ENV_FILE" ]; then
  act install -m 600 -o "$SERVICE_USER" "$SCRIPT_DIR/facebook_scraper.env.example" "$ENV_FILE"
  say "Created $ENV_FILE from the template (mode 600)."
  say
  say "STOP: fill it in, then re-run this script. Set at least SMTP_HOST, SMTP_USER,"
  say "SMTP_PASSWORD, MAIL_FROM, MAIL_TO. Leave ANTHROPIC_API_KEY unset."
  say "    \$EDITOR $ENV_FILE"
  [ "$DRY" = 1 ] && say "(dry run: continuing to show the remaining checks)" || exit 0
else
  mode="$(stat -c %a "$ENV_FILE")"
  if [ "$mode" != 600 ]; then
    say ".env is mode $mode; tightening to 600."
    act chmod 600 "$ENV_FILE"
  fi
  if [ "$(stat -c %U "$ENV_FILE")" != "$SERVICE_USER" ]; then
    say ".env is not owned by $SERVICE_USER; fixing."
    act sudo chown "$SERVICE_USER" "$ENV_FILE"
  fi
  say ".env present."
fi
if [ -f "$ENV_FILE" ]; then
  if grep -Eq '^[[:space:]]*(export[[:space:]]+)?ANTHROPIC_(API_KEY|AUTH_TOKEN)[[:space:]]*=[[:space:]]*[^[:space:]#]' "$ENV_FILE"; then
    die "ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN is set in $ENV_FILE. It would bill the API instead of your subscription. Delete the line."
  fi
  for key in SMTP_HOST MAIL_FROM MAIL_TO; do
    grep -Eq "^[[:space:]]*$key[[:space:]]*=[[:space:]]*[^[:space:]#]" "$ENV_FILE" \
      || { warn "$key is empty in .env: mail will be a dry run (written to instance/outbox/)."; PENDING+=("fill $key in .env"); }
  done
fi

# ── 3. Claude CLI ───────────────────────────────────────────────────────────
step "Claude CLI (subscription, never the API)"
if as_svc_login 'test -n "${ANTHROPIC_API_KEY:-}${ANTHROPIC_AUTH_TOKEN:-}"'; then
  die "ANTHROPIC_API_KEY or ANTHROPIC_AUTH_TOKEN is set in $SERVICE_USER's login environment (~/.profile, ~/.bashrc, /etc/environment). Remove it."
fi
if [ -n "${ANTHROPIC_API_KEY:-}${ANTHROPIC_AUTH_TOKEN:-}" ]; then
  die "ANTHROPIC_API_KEY or ANTHROPIC_AUTH_TOKEN is set in this shell. Unset it."
fi
CLAUDE_PATH="$(as_svc_login 'command -v claude' 2>/dev/null || true)"
[ -n "$CLAUDE_PATH" ] || { [ -x "$SERVICE_HOME/.local/bin/claude" ] && CLAUDE_PATH="$SERVICE_HOME/.local/bin/claude"; } || true
if [ -z "$CLAUDE_PATH" ]; then
  warn "claude CLI not found for $SERVICE_USER."
  say "Install it as $SERVICE_USER (see https://docs.claude.com/en/docs/claude-code), e.g."
  say "    curl -fsSL https://claude.ai/install.sh | bash"
  PENDING+=("install the claude CLI")
else
  say "claude: $CLAUDE_PATH"
  case "$CLAUDE_PATH" in
    "$SERVICE_HOME/.local/bin/"*|/usr/local/bin/*|/usr/bin/*|/bin/*) ;;
    *) warn "the units' PATH only covers ~/.local/bin, /usr/local/bin, /usr/bin and /bin. Set CLAUDE_BIN=$CLAUDE_PATH in .env.";;
  esac
  # `claude auth status` reads the stored login only; it makes no model call, so
  # it spends no usage.
  if as_svc "$CLAUDE_PATH" auth status --json 2>/dev/null | grep -Eq '"loggedIn"[[:space:]]*:[[:space:]]*true'; then
    say "claude is logged in."
  else
    warn "claude is NOT logged in for $SERVICE_USER."
    say "Log in once, interactively, as that user:"
    say "    sudo -iu $SERVICE_USER   (or just be that user)"
    say "    claude                    then type /login and choose the subscription account"
    PENDING+=("log in to the claude CLI as $SERVICE_USER")
  fi
fi

# ── 4. systemd units ────────────────────────────────────────────────────────
step "systemd units -> $SYSTEMD_DIR"
command -v systemctl >/dev/null 2>&1 || die "systemctl not found; this script is for the Ubuntu server."
RENDER_DIR="$(mktemp -d)"
trap 'rm -rf "$RENDER_DIR"' EXIT

esc() { printf '%s' "$1" | sed -e 's/[\\|&]/\\&/g'; }
TIMERS=()
for unit in "$SCRIPT_DIR"/fb-*.service "$SCRIPT_DIR"/fb-*.timer; do
  name="$(basename "$unit")"
  # Longest path first, then the bare home, then the User= line.
  sed -e "s|$(esc "$TPL_APP")|$(esc "$APP_DIR")|g" \
      -e "s|$(esc "$TPL_VENV")|$(esc "$VENV")|g" \
      -e "s|$(esc "$TPL_HOME")|$(esc "$SERVICE_HOME")|g" \
      -e "s|^User=.*|User=$(esc "$SERVICE_USER")|" \
      "$unit" > "$RENDER_DIR/$name"
  if [ -f "$SYSTEMD_DIR/$name" ] && cmp -s "$RENDER_DIR/$name" "$SYSTEMD_DIR/$name"; then
    say "unchanged  $name"
  else
    say "install    $name"
    act sudo install -m 644 "$RENDER_DIR/$name" "$SYSTEMD_DIR/$name"
  fi
  case "$name" in *.timer) TIMERS+=("$name");; esac
done
act sudo systemctl daemon-reload
# Enable the TIMERS, never the oneshot services (that would run them at boot).
for t in "${TIMERS[@]}"; do act sudo systemctl enable --now "$t"; done

# ── 5. Summary ──────────────────────────────────────────────────────────────
step "Timers"
if [ "$DRY" = 1 ]; then
  say "[dry-run] systemctl list-timers 'fb-*' --all"
else
  systemctl list-timers 'fb-*' --all --no-pager || true
fi

step "Done"
if [ "${#PENDING[@]}" -gt 0 ]; then
  say "Still to do:"
  for p in "${PENDING[@]}"; do say "  - $p"; done
fi
say "Next, as $SERVICE_USER in $APP_DIR:"
say "  $VENV/bin/python tasks.py check-config    # read-only report"
say "  $VENV/bin/python tasks.py test-email      # proves SMTP"
say "  Facebook session: see 'Server setup checklist' in deploy/deploy.md"
