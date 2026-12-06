#!/bin/sh
set -eu
umask 077
python -c 'import secrets; print(secrets.token_hex(4))' > /tmp/qa-vnc-password
openbox >/tmp/openbox.log 2>&1 &
x11vnc -display "$DISPLAY" -localhost -rfbport 5900 -forever -shared \
    -passwdfile /tmp/qa-vnc-password -o /tmp/x11vnc.log &
websockify --web /usr/share/novnc 6080 127.0.0.1:5900 &
exec python -m uvicorn qa_app.main:app --host 0.0.0.0 --port 8765 --no-proxy-headers
