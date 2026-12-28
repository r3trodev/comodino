#!/bin/sh
# Da root, UNA volta sola (la ISO lo fa già in fase di build):
#   sh /home/comodino/.local/share/comodino/attuale/system/installa-rete.sh
# 1. Wi-Fi: risparmio energetico spento, NetworkManager non si arrende, servizio che ricarica
#    il driver bloccato; 2. log conservati dopo un riavvio; 3. aggiornamenti di sicurezza
#    automatici di Debian. Si può rilanciare senza problemi.
set -e
[ "$(id -u)" -eq 0 ] || { echo "Va eseguito come root (su -)."; exit 1; }
QUI=$(cd "$(dirname "$0")" && pwd)
ISO=""; [ "${1:-}" = "--iso" ] && ISO=1

install -D -m 644 "$QUI/rete/90-comodino.conf" /etc/NetworkManager/conf.d/90-comodino.conf
install -D -m 644 "$QUI/rete/comodino-r8723bs.conf" /etc/modprobe.d/comodino-r8723bs.conf
install -D -m 755 "$QUI/rete/comodino-wifi-reset" /usr/local/sbin/comodino-wifi-reset
install -D -m 644 "$QUI/rete/comodino-wifi-reset.service" /etc/systemd/system/comodino-wifi-reset.service
install -D -m 644 "$QUI/50-comodino.rules" /etc/polkit-1/rules.d/50-comodino.rules
mkdir -p /etc/systemd/journald.conf.d /var/log/journal
printf '[Journal]\nStorage=persistent\nSystemMaxUse=100M\n' > /etc/systemd/journald.conf.d/comodino.conf
echo ">> Wi-Fi: configurazione installata"

if [ -z "$ISO" ]; then
    systemctl daemon-reload
    systemctl restart systemd-journald || true
    if ! dpkg -s unattended-upgrades >/dev/null 2>&1; then
        { apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y unattended-upgrades; } || \
            echo "!! unattended-upgrades non installato (rete o server Debian): rilancia questo script più tardi"
    fi
fi
if [ -n "$ISO" ] || dpkg -s unattended-upgrades >/dev/null 2>&1; then
    printf 'APT::Periodic::Update-Package-Lists "1";\nAPT::Periodic::Unattended-Upgrade "1";\n' \
        > /etc/apt/apt.conf.d/20auto-upgrades
    echo ">> Aggiornamenti di sicurezza automatici: attivi"
fi
[ -n "$ISO" ] || echo ">> Fatto. Riavvia il tablet per applicare tutto:  reboot"
