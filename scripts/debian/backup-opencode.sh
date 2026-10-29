#!/bin/bash
# Respaldo de la configuracion de OpenCode. Lo dispara backup-opencode.timer.
#
# QUE PROBLEMA RESUELVE
#   El respaldo de la maquina (backup-datos.sh) dice en su primera linea "los datos
#   de /opt/docker, y nada mas", y su STACKS_DIR es /opt/docker. No mira /home. Asi
#   que hoy, formatear el servidor se lleva por delante TODO lo de opencode:
#   agentes, skills, el AGENTS.md global, el plugin de Telegram, las credenciales y
#   el historial de sesiones. El codigo de vibecode sobrevive en GitHub; esto no
#   esta en ningun sitio.
#
# POR QUE VIVE APARTE Y NO DENTRO DE backup-datos.sh
#   - No son datos de docker ni viven bajo /opt/docker.
#   - Va a otro sitio en Drive (google:rclone/opencode/).
#   - Si falla, no debe parecer que fallo el respaldo de datos (misma razon por la
#     que la musica se separo; ver backup-musica.sh).
#
# POR QUE CORRE COMO ROOT
#   El remoto `google:` de rclone solo existe en la config de root
#   (/home/jaime/.config/rclone/ esta vacio), y ademas /etc/ciber/backup.env es 600
#   root. Un timer de usuario obligaria a duplicar el token de Drive.
#   Consecuencia a tener en cuenta al restaurar: el tar guarda uid 1000 dentro, y
#   devolverlo a su dueno NECESITA root (ver RESTORE mas abajo).
#
# QUE ENTRA (denylist: lo nuevo se respalda solo, sin que nadie lo apunte)
#   ~/.config/opencode/            todo menos node_modules
#   ~/.gemini/config/              el almacen REAL de las skills (32 KB). Ver abajo.
#   ~/.local/share/opencode/auth.json
#   ~/.local/share/opencode/credentials.json   volcado de la tabla `credential`
#   ~/.local/share/opencode/opencode.db        solo con --with-history
#   ~/.opencode/plan              todo menos node_modules y bin
#
# LAS SKILLS NO ESTAN DONDE PARECEN
#   ~/.config/opencode/skills/obscura-browser/SKILL.md es un SYMLINK a
#   ~/.gemini/config/skills/obscura-browser/SKILL.md (las skills se comparten con
#   el CLI de Gemini). Respaldar solo ~/.config/opencode guardaria el enlace, no el
#   contenido: al restaurar quedaria un symlink roto y una skill invisible, sin
#   ningun error. Por eso entra tambien ~/.gemini/config, y el symlink se conserva
#   como symlink (no se sigue) para que editar en cualquiera de los dos siga
#   afectando al mismo fichero.
#
# QUE NO ENTRA, Y POR QUE
#   node_modules          58 MB en config y 294 MB en ~/.opencode -> `npm ci`
#   bin/opencode          246 MB, el binario -> se reinstala
#   log/ snapshot/ shell/ tool-output/   efimeros
#   opencode.db-wal/-shm  la DB se copia con VACUUM INTO, no con cp
#   service.json          solo tiene una password que se regenera
#
# EL HISTORIAL ES OPCIONAL A PROPOSITO
#   opencode.db ocupa 2.3 GB de archivo pero solo ~361 MB son datos: 1.9 GB son
#   paginas libres (freelist_count). Compactada baja a ~360 MB, y comprimida son
#   decenas de MB. Por eso el modo por defecto respalda config + credenciales
#   (<100 KB, y con --checksum la mayoria de los dias ni sube) y el historial se
#   pide a mano o con un timer aparte. OJO: las credenciales de integracion viven
#   en la tabla `credential`, NO en auth.json; sin ese volcado un restore pierde
#   las conexiones, aunque tenga la config.
#
# ESTE TARBALL LLEVA SECRETOS (igual que el .env que metia el backup viejo)
#   auth.json (claves de proveedor), credentials.json (valores de OAuth) y
#   opencode.json (token Bearer del MCP de obscura). O sea: el respaldo sirve para
#   restaurar precisamente porque los lleva. La copia local queda en 600 y la
#   carpeta de Drive deberia estar restringida. No lo subas a un repo publico.
#
# RESTORE (despues de formatear, con el tar y el MANIFEST bajados de Drive)
#   1. Verificar:  awk -F': *' '/^tarball:/{f=$2} /^sha256:/{print $2"  "f}' \
#                    MANIFEST.txt | sha256sum -c -
#      El sha256 del MANIFEST es lo unico que distingue una subida a medias de una
#      buena; el historial de versiones de Drive no lo hace.
#   2. sudo tar -xzf opencode-config.tar.gz -C /     # el tar lleva home/jaime/...
#   3. sudo chown -R jaime:jaime /home/jaime/.config/opencode \
#                                 /home/jaime/.local/share/opencode \
#                                 /home/jaime/.gemini/config \
#                                 /home/jaime/.opencode
#   4. (cd ~/.config/opencode && npm ci)             # devuelve node_modules
#   5. Reinstalar el binario de opencode (no se respalda: 246 MB regenerables).
#   6. Si el historial no venia en el tar, copiar opencode.db a
#      ~/.local/share/opencode/ SIN el -wal ni el -shm al lado.
#
# Uso:
#   backup-opencode.sh                    # config + credenciales, sube a Drive
#   backup-opencode.sh --dry-run          # dice que entraria; no escribe nada
#   backup-opencode.sh --no-upload        # solo tarball local
#   backup-opencode.sh --with-history     # incluye opencode.db compactada
#
# Variables de entorno, con default para que se pueda probar a mano:
#   OPENCODE_HOME    home del usuario     (/home/jaime)
#   BACKUP_OUT_DIR   copia local          (/var/tmp)
#   RCLONE_DEST      carpeta en Drive     (google:rclone/opencode/)
#   BACKUP_ENV_FILE  credenciales bot     (/etc/ciber/backup.env)
#   LOCK_FILE        lock de no solape    (/var/tmp/backup-opencode.lock)
#
# Topic de Telegram: usa TELEGRAM_THREAD_OPENCODE si esta en backup.env, si no
# TELEGRAM_THREAD_BACKUP, y si no va a General. Es el mismo topic al que ya
# escriben los avisos de turno del plugin lib/telegram-notify.ts.

set -uo pipefail

HOME_DIR="${OPENCODE_HOME:-/home/jaime}"
SRC_CONFIG="$HOME_DIR/.config/opencode"
SRC_DATA="$HOME_DIR/.local/share/opencode"
SRC_OTHER="$HOME_DIR/.opencode"
OUT_DIR="${BACKUP_OUT_DIR:-/var/tmp}"
RCLONE_DIR="${RCLONE_DEST:-google:rclone/opencode/}"
ENV_FILE="${BACKUP_ENV_FILE:-/etc/ciber/backup.env}"
LOCK_FILE="${LOCK_FILE:-/var/tmp/backup-opencode.lock}"
DEST_NAME="opencode-config.tar.gz"
MANIFEST_NAME="MANIFEST.txt"
# El destino de rclone es el DIRECTORIO, no el nombre del archivo: en `rclone copy`
# el destino es una carpeta, y poner ahi el nombre crea una carpeta con ese nombre
# (el bug que ya se comio una vez el backup de datos).

DRY=0
UPLOAD=1
HISTORY=0

usage() {
  sed -n '/^# Uso:/,/^#$/p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
  exit 0
}

# while-case y no for: el for itera sobre una copia de "$@", asi que un shift
# dentro no surte efecto (leccion de backup-datos.sh).
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run)      DRY=1 ;;
    --no-upload)    UPLOAD=0 ;;
    --with-history) HISTORY=1 ;;
    -h|--help)      usage ;;
    *) echo "uso: $(basename "$0") [--dry-run] [--no-upload] [--with-history]" >&2; exit 2 ;;
  esac
  shift
done

STAGE="$(mktemp -d "${TMPDIR:-/var/tmp}/backup-opencode.XXXXXX")" || { echo "ERROR no pude crear staging" >&2; exit 1; }
cleanup() { rm -rf "$STAGE"; }
trap cleanup EXIT

log()  { printf '%s\n' "$*"; }
warn() { printf 'AVISO  %s\n' "$*" >&2; }

# ─── Avisos ───────────────────────────────────────────────────────────────────
# Diferencia deliberada con backup-datos.sh: ahi falta de token ABORTA (`:?`). Aqui
# no. Motivo: notificar no es requisito para respaldar, y con `:?` el script no se
# puede probar como usuario normal (backup.env es 600 root) ni en una maquina con
# el .env a medio rellenar. Se avisa y se sigue.
[ -r "$ENV_FILE" ] && . "$ENV_FILE"
TG_TOKEN="${TELEGRAM_TOKEN:-}"
TG_CHAT="${TELEGRAM_CHAT_ID:-}"
NOTIFY=1
if [ -z "$TG_TOKEN" ] || [ -z "$TG_CHAT" ]; then
  NOTIFY=0
  warn "sin TELEGRAM_TOKEN/TELEGRAM_CHAT_ID en $ENV_FILE: sigo sin notificar"
fi
TG_THREAD="${TELEGRAM_THREAD_OPENCODE:-${TELEGRAM_THREAD_BACKUP:-}}"
case "$TG_THREAD" in ''|*[!0-9]*) TG_THREAD='' ;; esac

aviso() {
  [ "$NOTIFY" = "1" ] || return 0
  local extra=()
  [ -n "$TG_THREAD" ] && extra=(--data-urlencode "message_thread_id=$TG_THREAD")
  curl -s -m 20 -X POST "https://api.telegram.org/bot${TG_TOKEN}/sendMessage" \
    --data-urlencode "chat_id=$TG_CHAT" --data-urlencode "text=$1" \
    ${extra[@]+"${extra[@]}"} >/dev/null 2>&1
  return 0
}

# ─── Comprobaciones ───────────────────────────────────────────────────────────
# Sin esto, un $HOME mal puesto empaquetaria nada y diria "listo" (mismo fallo que
# el backup de stacks cuando no encuentra el repo).
[ -d "$SRC_CONFIG" ] || { echo "ERROR no existe $SRC_CONFIG" >&2; exit 1; }
[ -d "$SRC_DATA" ]   || { echo "ERROR no existe $SRC_DATA" >&2; exit 1; }
for bin in tar gzip sqlite3 sha256sum; do
  command -v "$bin" >/dev/null 2>&1 || { echo "ERROR falta $bin" >&2; exit 1; }
done

# No solapar: el timer y un `systemctl start` manual pueden coincidir. Si no se
# puede abrir el lock (p.ej. lo creo root en 644 y estamos probando como usuario),
# se sigue: es preferible un respaldo duplicado a ninguno.
#
# La prueba de escritura va en un subshell y sin `exec`: un fallo de redireccion
# con `exec` en un shell no interactivo MATA el shell, aunque este dentro de un
# `if`. Se comprueba primero que se pueda escribir, y solo entonces se abre el fd.
if ( : >> "$LOCK_FILE" ) 2>/dev/null; then
  exec 9>> "$LOCK_FILE"
  if ! flock -n 9; then
    warn "ya hay otro respaldo de opencode en curso ($LOCK_FILE); salgo"
    exit 0
  fi
else
  warn "no pude escribir el lock $LOCK_FILE; sigo sin proteccion de solape"
fi

ROOT="$STAGE/home/$(basename "$HOME_DIR")"
mkdir -p "$ROOT/.config/opencode" "$ROOT/.local/share/opencode" "$ROOT/.opencode"

# ─── Que entra ────────────────────────────────────────────────────────────────
# Denylist (no allowlist) a proposito: en data-map.conf la lista de --exclude se
# pudrio y un stack nuevo no se respaldaba hasta que alguien se acordaba. Aqui se
# excluye solo lo que se sabe regenerable, asi que anadir un agent/, un command/ o
# un theme/ nuevo entra solo.
#
# Los --exclude van sin barra final: `--exclude='node_modules/'` no excluiria nada
# porque el nombre que tar guarda para un directorio no la lleva.
copia_arbol() {
  local src="$1" dst="$2"; shift 2
  tar -C "$src" -cf - "$@" . 2>"$STAGE/tar-fase1.log" | tar -C "$dst" -xf - 2>>"$STAGE/tar-fase1.log"
}

log "empaqueta config"
copia_arbol "$SRC_CONFIG" "$ROOT/.config/opencode" --exclude='node_modules'

# El contenido real de las skills (ver la cabecera: son symlinks a .gemini). Sin
# esto el tar se lleva el enlace y deja un symlink roto al restaurar.
if [ -d "$HOME_DIR/.gemini/config" ]; then
  log "empaqueta skills compartidas (~/.gemini/config)"
  mkdir -p "$ROOT/.gemini/config"
  copia_arbol "$HOME_DIR/.gemini/config" "$ROOT/.gemini/config"
fi

# Un symlink que apunte FUERA del home no se puede restaurar solo. Se avisa en vez
# de que aparezca despues como una skill invisible.
while IFS= read -r enlace; do
  destino="$(readlink "$enlace" 2>/dev/null)"
  case "$destino" in
    ''|"$HOME_DIR"/*) : ;;
    *) warn "symlink fuera de $HOME_DIR (no se restaura solo): $enlace -> $destino" ;;
  esac
done < <(find "$SRC_CONFIG" -type l -not -path '*/node_modules/*' 2>/dev/null)

log "empaqueta datos"
[ -f "$SRC_DATA/auth.json" ] && cp -p "$SRC_DATA/auth.json" "$ROOT/.local/share/opencode/"

if [ -d "$SRC_OTHER" ]; then
  log "empaqueta ~/.opencode"
  copia_arbol "$SRC_OTHER" "$ROOT/.opencode" --exclude='node_modules' --exclude='bin'
fi

# ─── Credenciales de integracion ──────────────────────────────────────────────
# La tabla `credential` NO esta en auth.json. Un respaldo que solo se lleve
# auth.json restaura los proveedores pero pierde las conexiones (OAuth y demas).
# Se lee la base viva: en WAL una lectura es consistente sin parar opencode.
DB="$SRC_DATA/opencode.db"
if [ -f "$DB" ]; then
  log "volcado credenciales"
  if ! sqlite3 -json "$DB" \
      "select id, integration_id, label, value, connector_id, method_id, active,
              time_created, time_updated from credential order by id" \
      > "$STAGE/credentials.json" 2>"$STAGE/sqlite.log"; then
    warn "no pude volcar la tabla credential: $(tail -1 "$STAGE/sqlite.log" 2>/dev/null)"
  else
    # 600: lleva los valores de las credenciales en claro.
    install -m 600 "$STAGE/credentials.json" "$ROOT/.local/share/opencode/credentials.json"
    log "  $(sqlite3 "$DB" 'select count(*) from credential' 2>/dev/null || echo '?') credencial(es)"
  fi
else
  warn "no existe $DB; el respaldo va sin historial NI credenciales de integracion"
fi

# ─── Historial (opcional) ─────────────────────────────────────────────────────
# VACUUM INTO y no cp: una SQLite en WAL no es un archivo, es el .db mas el -wal, y
# copiar el .db a mitad de escritura deja algo inconsistente. VACUUM INTO escribe
# un .db unico, checkpointeado, y de paso compacta las 1.9 GB de paginas libres.
# Necesita que el destino NO exista, de ahi el directorio temporal.
if [ "$HISTORY" = "1" ] && [ -f "$DB" ]; then
  log "historial: VACUUM INTO (la base tiene $(du -h "$DB" | cut -f1))"
  mkdir -p "$STAGE/db"
  if sqlite3 "$DB" "VACUUM INTO '$STAGE/db/opencode.db'" 2>"$STAGE/vacuum.log"; then
    mv -f "$STAGE/db/opencode.db" "$ROOT/.local/share/opencode/opencode.db"
    log "  compactada a $(du -h "$ROOT/.local/share/opencode/opencode.db" | cut -f1)"
  else
    warn "VACUUM INTO fallo: $(tail -1 "$STAGE/vacuum.log" 2>/dev/null)"
  fi
  rm -rf "$STAGE/db"
fi

# Red de seguridad: si algo gordo se colo (un node_modules con otro nombre), mejor
# enterarse aqui que subiendo 200 MB a Drive todas las noches.
PESO_CFG="$(du -sm "$ROOT/.config/opencode" 2>/dev/null | cut -f1)"
[ "${PESO_CFG:-0}" -gt 20 ] && warn "la config empaquetada pesa ${PESO_CFG} MB; revisa que no se haya colado node_modules"

if [ "$DRY" = "1" ]; then
  log ""
  log "dry-run: esto entraria en el tarball (no se escribe nada)"
  ( cd "$STAGE" && find home -type f -printf '%10s  %p\n' 2>/dev/null | sort -k2 ) | sed 's/^/  /'
  log ""
  log "modo  $([ "$HISTORY" = "1" ] && echo 'config + credenciales + historial' || echo 'config + credenciales')"
  exit 0
fi

# ─── Tarball ──────────────────────────────────────────────────────────────────
log "comprime"
TAR="$STAGE/$DEST_NAME"
# El tar va con prefijo home/<usuario>/ para que el restore sea `-C /`.
tar -C "$STAGE" -czf "$TAR" home 2>"$STAGE/tar.log" || { warn "fallo tar: $(tail -1 "$STAGE/tar.log")"; exit 1; }
[ -s "$TAR" ] || { warn "el tarball salio vacio"; exit 1; }

# ─── MANIFEST ─────────────────────────────────────────────────────────────────
MANIFEST="$STAGE/$MANIFEST_NAME"
TOTAL_SHA="$(sha256sum "$TAR" | cut -d' ' -f1)"
SIZE_BYTES="$(stat -c %s "$TAR")"
SIZE_H="$(du -h "$TAR" | cut -f1)"
MODO="$([ "$HISTORY" = "1" ] && echo 'config + credenciales + historial' || echo 'config + credenciales')"

{
  echo "# MANIFEST del respaldo de OpenCode"
  echo "generado:  $(date -u +%FT%TZ)"
  echo "host:      $(hostname)"
  echo "origen:    $HOME_DIR"
  echo "modo:      $MODO"
  echo "tarball:   $DEST_NAME"
  echo "bytes:     $SIZE_BYTES"
  echo "sha256:    $TOTAL_SHA"
  echo
  echo "# Verificar antes de restaurar:"
  echo "#   awk -F': *' '/^tarball:/{f=\$2} /^sha256:/{print \$2\"  \"f}' MANIFEST.txt | sha256sum -c -"
  echo
  echo "# AVISO: este tarball CONTIENE SECRETOS (auth.json, credentials.json y el"
  echo "# token del MCP en opencode.json). No lo subas a un repo publico."
  echo
  echo "# Contenido (entradas del tar, agrupadas por rama):"
  # Agrupa por home/<usuario>/<rama>: $3 a secas, y $3/$4 cuando existe. Con
  # 'NF>=4 {c[$3"/"$4]}' a secas, un fichero suelto como ~/.opencode/plan (NF=4)
  # se contaba como rama propia y el inventario salia con ruido.
  tar -tzf "$TAR" 2>/dev/null | awk -F/ 'NF >= 4 { k = $3; if (NF >= 5) k = k"/"$4; c[k]++ } END { for (s in c) print "#   " s "  " c[s] }' | sort
} > "$MANIFEST"

log ""
log "tarball  $SIZE_H"
log "sha256   $TOTAL_SHA"

# ─── Copia local ──────────────────────────────────────────────────────────────
mkdir -p "$OUT_DIR" 2>/dev/null
LOCAL="$OUT_DIR/$DEST_NAME"
if cp -f "$TAR" "$LOCAL" 2>/dev/null; then
  chmod 600 "$LOCAL" 2>/dev/null
else
  warn "no pude copiar a $OUT_DIR (permisos); queda solo en el staging"
  LOCAL="$TAR"
fi
cp -f "$MANIFEST" "$OUT_DIR/$MANIFEST_NAME" 2>/dev/null

# ─── Subida ───────────────────────────────────────────────────────────────────
if [ "$UPLOAD" = "1" ]; then
  if ! command -v rclone >/dev/null 2>&1; then
    warn "rclone no esta instalado: el tarball queda solo en $LOCAL"
    aviso "⚠️ Backup opencode: no hay rclone, el tarball quedo solo en $LOCAL"
    exit 1
  fi
  log "sube     $RCLONE_DIR"
  # SIN PIPE para comprobar el resultado: el estado de salida de un pipeline es el
  # del ultimo comando, y con '| sed' ese ultimo es sed, que siempre sale 0. Un
  # rclone fallido se daba por bueno y no saltaba ni un aviso (medido el 2026-09-28
  # en backup-datos.sh).
  if ! rclone copy "$TAR" "$RCLONE_DIR" --checksum -v > "$STAGE/rclone.log" 2>&1; then
    warn "rclone fallo al subir. El tarball esta en $LOCAL."
    sed 's/^/    /' "$STAGE/rclone.log" | tail -3
    aviso "❌ Backup opencode: fallo la subida a Drive. El tarball quedo en $LOCAL
sha256 $TOTAL_SHA"
    echo "$STAGE" > "${TMPDIR:-/var/tmp}/backup-opencode-pendiente"
    trap - EXIT
    exit 1
  fi
  sed -ne '/Transferred:/,$ p' "$STAGE/rclone.log"

  # El MANIFEST es lo que permite verificar al restaurar; sin el, el tar de Drive es
  # medio respaldo, asi que su fallo ES un fallo. Y el destino es el DIRECTORIO:
  # 'google:rclone/opencode/MANIFEST.txt' haria que rclone creara una carpeta.
  if ! rclone copy "$MANIFEST" "$RCLONE_DIR" --checksum >> "$STAGE/rclone.log" 2>&1; then
    warn "el tarball subio pero el MANIFEST no. En Drive NO se podra verificar."
    aviso "❌ Backup opencode: subio el tarball pero no el MANIFEST, el respaldo de
Drive no se puede verificar. El local si: $LOCAL"
    exit 1
  fi
fi

log "listo    $LOCAL"
log "sha256   $TOTAL_SHA"

aviso "✅ Backup opencode: $SIZE_H ($MODO)
sha256 $TOTAL_SHA"

exit 0
