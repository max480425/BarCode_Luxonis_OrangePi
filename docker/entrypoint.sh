#!/usr/bin/env bash
set -euo pipefail

mkdir -p /app/data /app/captures

# Jeśli przekazano własną komendę (np. python verify_oak.py / pytest), uruchom ją bezpośrednio
if [ "$#" -gt 0 ]; then
    exec "$@"
fi

GUI_MODE="${GUI_MODE:-novnc}"
DISPLAY_NUM="${DISPLAY_NUM:-99}"
NOVNC_RES="${NOVNC_RES:-1600x960x24}"
NOVNC_PORT="${NOVNC_PORT:-6080}"
NOVNC_HOST="${NOVNC_HOST:-auto}"
VNC_PORT="${VNC_PORT:-5900}"
VNC_LISTEN="${VNC_LISTEN:-127.0.0.1}"
VNC_PASSWORD="${VNC_PASSWORD:-}"
OPC_UA_HOST="${OPC_UA_HOST:-192.168.4.25}"

PIDS=()
APP_PID=""

cleanup() {
    echo "[entrypoint] Zatrzymywanie usług..."
    if [ -n "${APP_PID}" ] && kill -0 "${APP_PID}" 2>/dev/null; then
        kill -TERM "${APP_PID}" 2>/dev/null || true
        wait "${APP_PID}" 2>/dev/null || true
    fi
    for pid in "${PIDS[@]:-}"; do
        if [ -n "${pid}" ] && kill -0 "${pid}" 2>/dev/null; then
            kill -TERM "${pid}" 2>/dev/null || true
        fi
    done
    wait 2>/dev/null || true
}

trap cleanup SIGTERM SIGINT EXIT

case "${GUI_MODE}" in
    novnc)
        export DISPLAY=":${DISPLAY_NUM}"
        export QT_QPA_PLATFORM="${QT_QPA_PLATFORM:-xcb}"

        rm -f "/tmp/.X${DISPLAY_NUM}-lock" "/tmp/.X11-unix/X${DISPLAY_NUM}" || true

        echo "[entrypoint] Uruchamianie Xvfb na DISPLAY=${DISPLAY} (${NOVNC_RES})..."
        Xvfb "${DISPLAY}" -screen 0 "${NOVNC_RES}" -ac +extension GLX +render -noreset &
        PIDS+=($!)

        for _ in $(seq 1 50); do
            if [ -S "/tmp/.X11-unix/X${DISPLAY_NUM}" ]; then
                break
            fi
            sleep 0.1
        done

        echo "[entrypoint] Uruchamianie menedżera okien fluxbox..."
        fluxbox -display "${DISPLAY}" >/tmp/fluxbox.log 2>&1 &
        PIDS+=($!)

        start_vnc_and_novnc() {
            local vnc_bind="${VNC_LISTEN}"
            local vnc_target="127.0.0.1"
            local wait_pid=""
            local x11vnc_pid=""
            local novnc_pid=""

            trap 'kill -TERM ${wait_pid:-} ${x11vnc_pid:-} ${novnc_pid:-} 2>/dev/null || true; exit 0' SIGTERM SIGINT

            if [ -n "${vnc_bind}" ] && [ "${vnc_bind}" != "0.0.0.0" ] && [ "${vnc_bind}" != "::" ]; then
                python -m src.network_utils --wait-bind "${vnc_bind}" --port "${VNC_PORT}" &
                wait_pid=$!
                wait "${wait_pid}" || exit 0
                wait_pid=""
                vnc_target="${vnc_bind}"
            fi

            local vnc_args=(-display "${DISPLAY}" -forever -shared -rfbport "${VNC_PORT}" -noxdamage)
            if [ -n "${vnc_bind}" ] && [ "${vnc_bind}" != "0.0.0.0" ] && [ "${vnc_bind}" != "::" ]; then
                vnc_args+=(-listen "${vnc_bind}")
            fi
            if [ -n "${VNC_PASSWORD}" ]; then
                vnc_args+=(-passwd "${VNC_PASSWORD}")
            else
                vnc_args+=(-nopw)
            fi

            echo "[entrypoint] Uruchamianie x11vnc na ${vnc_bind:-0.0.0.0}:${VNC_PORT}..."
            x11vnc "${vnc_args[@]}" >/tmp/x11vnc.log 2>&1 &
            x11vnc_pid=$!
            sleep 0.3
            if ! kill -0 "${x11vnc_pid}" 2>/dev/null; then
                echo "[entrypoint] BŁĄD: x11vnc nie uruchomił się poprawnie:" >&2
                tail -n 15 /tmp/x11vnc.log >&2 || true
            fi

            local resolved_novnc_host
            resolved_novnc_host="$(python -m src.network_utils --requested-host "${NOVNC_HOST}" --exclude "${OPC_UA_HOST}" --wait 10)"
            local novnc_listen_arg="${NOVNC_PORT}"
            local novnc_url_host="<IP_ORANGE_PI>"
            if [ -n "${resolved_novnc_host}" ]; then
                python -m src.network_utils --wait-bind "${resolved_novnc_host}" --port "${NOVNC_PORT}" &
                wait_pid=$!
                wait "${wait_pid}" || {
                    kill -TERM "${x11vnc_pid}" 2>/dev/null || true
                    exit 0
                }
                wait_pid=""
                novnc_listen_arg="${resolved_novnc_host}:${NOVNC_PORT}"
                novnc_url_host="${resolved_novnc_host}"
            fi

            echo "[entrypoint] Uruchamianie noVNC na http://${novnc_url_host}:${NOVNC_PORT}/vnc.html?autoconnect=true&resize=scale..."
            websockify --web=/usr/share/novnc "${novnc_listen_arg}" "${vnc_target}:${VNC_PORT}" >/tmp/novnc.log 2>&1 &
            novnc_pid=$!
            sleep 0.3
            if ! kill -0 "${novnc_pid}" 2>/dev/null; then
                echo "[entrypoint] BŁĄD: websockify (noVNC) nie uruchomił się poprawnie:" >&2
                tail -n 15 /tmp/novnc.log >&2 || true
            fi

            wait "${x11vnc_pid}" "${novnc_pid}" 2>/dev/null || true
        }

        start_vnc_and_novnc &
        PIDS+=($!)
        ;;
    x11)
        export QT_QPA_PLATFORM="${QT_QPA_PLATFORM:-xcb}"
        echo "[entrypoint] Tryb X11 hosta (DISPLAY=${DISPLAY:-nieustawione})..."
        ;;
    offscreen)
        export QT_QPA_PLATFORM="offscreen"
        export START_MAXIMIZED="0"
        echo "[entrypoint] Tryb headless offscreen (bez serwera X)..."
        ;;
    *)
        echo "[entrypoint] Nieznany GUI_MODE='${GUI_MODE}' (dozwolone: novnc, x11, offscreen)" >&2
        exit 1
        ;;
esac

echo "[entrypoint] Uruchamianie aplikacji Python (python -m src.app)..."
python -m src.app &
APP_PID=$!

set +e
wait "${APP_PID}"
EXIT_CODE=$?
set -e
APP_PID=""
exit "${EXIT_CODE}"
