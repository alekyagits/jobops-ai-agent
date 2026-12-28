#!/bin/sh
# Sets up the tailor helper on a server (JOB-146). Run it as root, from anywhere:
#
#   sudo scripts/server/helper.sh install    the system user, the folder and the agent's program
#   sudo scripts/server/helper.sh token      store the sign-in token (asked for, not shown)
#   sudo scripts/server/helper.sh key usa    store the agent key of the account usa
#   sudo scripts/server/helper.sh check      is everything there? Changes nothing
#
# Everything is in /etc/jobops-helper, which only root and the helper can read. Running a command
# again replaces what it stored. docs/runbooks/helper-on-server.md has the whole setup.
set -eu

DIR=/etc/jobops-helper
USER_NAME=jobops-helper
ID=10002 # also in compose.helper.yaml

# To update: a newer version, and its checksums from
# https://downloads.claude.ai/claude-code-releases/VERSION/manifest.json
VERSION=2.1.353
SHA256_X64=6c8bbf41f69362e84ab62bfc261cd6d191de8c8c004fe4c4a93774e4c08df399
SHA256_ARM64=c0a351036fc325af165946ea617f801764388bfa24adf211f778fcbcefb5b75c

TOKEN_DAYS=365
WARN_DAYS=30

fail() {
  echo "helper.sh: $1" >&2
  exit 1
}

# ask PROMPT: reads one line into $answer. Hidden on a terminal; a pipe works too
ask() {
  answer=
  if [ -t 0 ]; then
    printf '%s' "$1" >&2
    trap 'stty echo; exit 130' INT TERM
    stty -echo
    read -r answer || true
    stty echo
    trap - INT TERM
    echo >&2
  else
    read -r answer || true
  fi
  answer=$(printf '%s' "$answer" | tr -d '[:space:]')
}

# store FILE: writes $answer. The file is never readable by others, not even for a moment
store() {
  [ -d "$DIR" ] || fail "run this first: helper.sh install"
  printf '%s\n' "$answer" > "$DIR/.new"
  chown "root:$ID" "$DIR/.new"
  chmod 0440 "$DIR/.new"
  mv -f "$DIR/.new" "$DIR/$1"
}

install_agent() {
  case "$(uname -m)" in
    x86_64) platform=linux-x64 sha256=$SHA256_X64 ;;
    aarch64) platform=linux-arm64 sha256=$SHA256_ARM64 ;;
    *) fail "no program for $(uname -m)" ;;
  esac
  owner=$(getent passwd "$ID" | cut -d: -f1)
  if [ -z "$owner" ]; then
    getent group "$USER_NAME" > /dev/null || groupadd --gid "$ID" "$USER_NAME"
    # Not --system: that is only for ids below 1000
    useradd --uid "$ID" --gid "$ID" --no-create-home --home-dir /nonexistent \
      --shell /usr/sbin/nologin "$USER_NAME"
  elif [ "$owner" != "$USER_NAME" ]; then
    fail "the user id $ID belongs to $owner"
  fi
  [ "$(id -g "$USER_NAME")" = "$ID" ] || fail "the group of $USER_NAME is not $ID"
  install -d -m 0750 -o root -g "$ID" "$DIR" "$DIR/bin"

  if echo "$sha256  $DIR/bin/claude" | sha256sum --check --status 2> /dev/null; then
    echo "version $VERSION is already there"
    return
  fi
  curl --retry 5 -fsSL -o "$DIR/bin/.new" \
    "https://downloads.claude.ai/claude-code-releases/$VERSION/$platform/claude"
  echo "$sha256  $DIR/bin/.new" | sha256sum --check --status ||
    fail "the download has the wrong checksum, so it is not used"
  chown "root:$ID" "$DIR/bin/.new"
  chmod 0550 "$DIR/bin/.new"
  mv -f "$DIR/bin/.new" "$DIR/bin/claude"
  echo "installed version $VERSION"
}

store_token() {
  ask "Sign-in token (it stays hidden while you paste it): "
  case "$answer" in
    sk-ant-oat*) ;;
    *) fail "that is not a token made by: claude setup-token" ;;
  esac
  store token
  answer=$(date +%F)
  store token-made
  echo "stored. It ends about $(date -d "+$TOKEN_DAYS days" +%F): note the date in your calendar"
}

store_key() {
  echo "$1" | grep -Eqx '[a-z0-9][a-z0-9-]{0,63}' || fail "give the account's name: helper.sh key usa"
  ask "Agent key of $1 (it stays hidden while you paste it): "
  echo "$answer" | grep -Eqx '[A-Za-z0-9_-]{32,256}' || fail "that is not a key from Agent access"
  store "key-$1"
  echo "stored"
}

failed=0

# say STATUS TEXT
say() {
  if [ "$1" = 0 ]; then
    echo "ok      $2"
  else
    echo "FAILED  $2"
    failed=1
  fi
}

# Runs a test as the helper itself, so it also shows whether the helper may read the files
as_helper() {
  setpriv --reuid "$ID" --regid "$ID" --clear-groups "$@" > /dev/null 2>&1
}

check() {
  as_helper test -x "$DIR/bin/claude" && s=0 || s=1
  say $s "the agent's program is installed"
  for file in token key-usa; do
    as_helper test -s "$DIR/$file" && s=0 || s=1
    say $s "the helper can read $file"
  done
  open=$(find "$DIR" -perm /007 2> /dev/null || echo "$DIR")
  [ -z "$open" ] && s=0 || s=1
  say $s "nobody else can read $DIR"
  if made=$(cat "$DIR/token-made" 2> /dev/null); then
    age=$((($(date +%s) - $(date -d "$made" +%s)) / 86400))
    left=$((TOKEN_DAYS - age))
    [ "$left" -gt "$WARN_DAYS" ] && s=0 || s=1
    say $s "the token was made on $made and lasts about $left more days"
  fi
  exit $failed
}

[ "$(id -u)" = 0 ] || fail "run it with sudo"
umask 077
case "${1:-}" in
  install) install_agent ;;
  token) store_token ;;
  key) store_key "${2:-}" ;;
  check) check ;;
  *) fail "use: helper.sh install | token | key NAME | check" ;;
esac
