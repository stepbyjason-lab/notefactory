#!/usr/bin/env bash
# NoteFactory public setup (POSIX shell)
set -euo pipefail

CALLER_DIR="$PWD"
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

PYTHON=""
for candidate in python3 python; do
  if command -v "$candidate" >/dev/null 2>&1; then
    PYTHON="$candidate"
    break
  fi
done
if [[ -z "$PYTHON" ]]; then
  echo "Python 3.10+ was not found." >&2
  exit 1
fi

[[ -d .venv ]] || "$PYTHON" -m venv .venv
VENV_PY=".venv/bin/python"
if [[ ! -x "$VENV_PY" ]]; then
  echo "Could not find Python inside .venv." >&2
  exit 1
fi

"$VENV_PY" -m pip install --upgrade pip
"$VENV_PY" -m pip install -r requirements.txt

RAW_NF_HOME="${NOTEFACTORY_HOME:-}"
RAW_NF_HOME="${RAW_NF_HOME#"${RAW_NF_HOME%%[![:space:]]*}"}"
RAW_NF_HOME="${RAW_NF_HOME%"${RAW_NF_HOME##*[![:space:]]}"}"
USER_HOME="${HOME:-}"
USER_HOME="${USER_HOME#"${USER_HOME%%[![:space:]]*}"}"
USER_HOME="${USER_HOME%"${USER_HOME##*[![:space:]]}"}"
if [[ -z "$RAW_NF_HOME" ]]; then
  if [[ -z "$USER_HOME" ]]; then
    echo "HOME is not set; set HOME or NOTEFACTORY_HOME before running setup.sh." >&2
    exit 1
  fi
  NF_HOME="$USER_HOME/.notefactory"
elif [[ "$RAW_NF_HOME" == "~" ]]; then
  if [[ -z "$USER_HOME" ]]; then
    echo "HOME is not set; cannot expand '~' in NOTEFACTORY_HOME." >&2
    exit 1
  fi
  NF_HOME="$USER_HOME"
elif [[ "$RAW_NF_HOME" == "~/"* ]]; then
  if [[ -z "$USER_HOME" ]]; then
    echo "HOME is not set; cannot expand '~/' in NOTEFACTORY_HOME." >&2
    exit 1
  fi
  NF_HOME="$USER_HOME/${RAW_NF_HOME#~/}"
elif [[ "$RAW_NF_HOME" == /* || "$RAW_NF_HOME" == [A-Za-z]:/* || "$RAW_NF_HOME" == [A-Za-z]:'\'* ]]; then
  NF_HOME="$RAW_NF_HOME"
else
  NF_HOME="${CALLER_DIR:-$PWD}/$RAW_NF_HOME"
fi
HOME_ENV_FILE="$NF_HOME/.env.local"

if [[ -f "$HOME_ENV_FILE" ]]; then
  if [[ -f .env.local ]]; then
    echo "Kept existing persistent config at $HOME_ENV_FILE and legacy .env.local in plugin folder (legacy .env.local currently takes precedence; compare both files manually, copy any needed keys into $HOME_ENV_FILE, then remove the legacy file to use $HOME_ENV_FILE)."
  else
    echo "Reusing persistent config at $HOME_ENV_FILE (skipped copying .env.local into plugin folder)."
  fi
elif [[ -f .env.local ]]; then
  echo "Kept existing legacy .env.local in plugin folder. Migrate it to $HOME_ENV_FILE with: python scripts/migrate_to_home.py --source . --execute"
else
  mkdir -p "$NF_HOME"
  cp .env.example "$HOME_ENV_FILE"
  echo "Created $HOME_ENV_FILE from .env.example. Add GEMINI_API_KEY there so settings persist across plugin updates."
fi

echo "Setup complete. Run: .venv/bin/python note_pipe.py <sipher.json> --out notes_out"
