#!/data/data/com.termux/files/usr/bin/sh
# Proxy SOCKS5 para que AWS descargue usando la IP de casa.
#
# Instalación en la tablet/celular:
#   pkg update && pkg install microsocks termux-api
#   termux-wake-lock
#   microsocks -i 0.0.0.0 -p 1080
#
# Para que arranque al encender, instala Termux:Boot y copia este archivo a:
#   ~/.termux/boot/start-proxy.sh
#   chmod +x ~/.termux/boot/start-proxy.sh
#
# Seguridad: microsocks no tiene autenticación. No abras el puerto 1080 en el
# router; limita el acceso con las ACLs de Tailscale. Si puedes, cambia
# 0.0.0.0 por la IP 100.x.y.z de Tailscale de la tablet.

if ! command -v microsocks >/dev/null 2>&1; then
    echo "Falta microsocks. Ejecuta: pkg install microsocks"
    exit 1
fi

termux-wake-lock 2>/dev/null || true

while true; do
    microsocks -i 0.0.0.0 -p 1080
    sleep 5
done
