#!/bin/sh
# Minimal in-guest root relay started alongside start-pr13-qemu-ui.sh.
# Keeps /dev/ttyS0 root-only while letting unprivileged 'user' trigger
# sailfish-exit via /tmp/medroid-ctl.fifo with an injected session token.
set -eu

FIFO=/tmp/medroid-ctl.fifo
TOK_FILE=/tmp/medroid-ctl.token
SERIAL=/dev/ttyS0

TOKEN=""
for arg in $(cat /proc/cmdline 2>/dev/null || true); do
    case "$arg" in
        medroid_token=*) TOKEN=${arg#medroid_token=} ;;
    esac
done

rm -f "$FIFO" "$TOK_FILE"
mkfifo -m 0622 "$FIFO"
if [ -n "$TOKEN" ]; then
    printf '%s\n' "$TOKEN" > "$TOK_FILE"
    chown user "$TOK_FILE" 2>/dev/null || true
    chmod 0600 "$TOK_FILE"
fi

# Keep an extra read-write descriptor open so writers never block with EOF churn.
exec 3<>"$FIFO"
while IFS= read -r line <&3; do
    case "$line" in
        '@@MEDROID:'*':exit:suspend@@'|'@@MEDROID:'*':exit:shutdown@@'|'@@MEDROID:'*':exit:menu@@')
            printf '\n%s\n' "$line" > "$SERIAL" 2>/dev/null || true
            ;;
    esac
done
