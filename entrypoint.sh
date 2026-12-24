#!/bin/bash
set -u

# OpenD's documented control command lets it flush its state before exiting.
# Keep its console available and let Docker's init process reap descendants.
child=
shutdown() {
    trap '' TERM INT
    if [[ -z "$child" ]]; then
        exit 0
    fi
    echo "OpenD shutdown requested"
    if kill -0 "$child" 2>/dev/null; then
        if timeout 3 bash -c 'printf "exit\r\n" > /dev/tcp/127.0.0.1/22222'; then
            # Allow a bounded window for the vendor's native shutdown.
            for ((i=0; i<15; i++)); do
                kill -0 "$child" 2>/dev/null || break
                sleep 1
            done
        else
            echo "OpenD control listener unavailable during shutdown" >&2
        fi
        if kill -0 "$child" 2>/dev/null; then
            echo "OpenD has not exited; forwarding SIGTERM" >&2
            kill -TERM "$child" 2>/dev/null || true
        fi
    fi
    # Preserve the actual child status; Docker enforces the final deadline.
    wait "$child"
    exit "$?"
}

trap shutdown TERM INT
./OpenD -api_ip=127.0.0.1 -api_port=11111 <&0 &
child=$!
wait "$child"
exit "$?"
