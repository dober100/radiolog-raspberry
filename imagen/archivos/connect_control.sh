#!/bin/sh
# RadioLog Connect: enciende o apaga el nodo según connect_nodo.json (lo escribe la página http://radiolog.local o primer_arranque.sh).
if grep -q '"activo": *true' /var/lib/radiolog/connect_nodo.json 2>/dev/null; then
  systemctl enable --now radiolog-connect-nodo.service
else
  systemctl disable --now radiolog-connect-nodo.service
fi
