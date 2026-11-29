#!/usr/bin/env bash
set -euo pipefail

echo "=== Przygotowanie hosta Orange Pi 5 (Ubuntu 24.04) pod Barcode Verifier ==="
echo "Architektura: $(uname -m)"

mkdir -p data captures

echo "[1/5] Instalacja reguł udev dla kamer Luxonis OAK (idVendor=03e7)..."
echo 'SUBSYSTEM=="usb", ATTRS{idVendor}=="03e7", MODE="0666"' | sudo tee /etc/udev/rules.d/80-movidius.rules >/dev/null
sudo udevadm control --reload-rules
sudo udevadm trigger

echo "[2/5] Wykryte urządzenia USB (szukanie Logitech / Movidius Luxonis):"
if command -v lsusb >/dev/null 2>&1; then
    lsusb || true
else
    echo "Brak lsusb (opcjonalnie: sudo apt install usbutils)"
fi

echo "[3/5] Wykryte węzły wideo V4L2:"
ls -l /dev/video* 2>/dev/null || echo "Brak węzłów /dev/video* (czy kamera USB jest podłączona?)"

echo "[4/5] Interfejsy sieciowe (sprawdzenie 192.168.50.10 dla VNC/noVNC i 192.168.4.25 dla OPC UA):"
if command -v ip >/dev/null 2>&1; then
    ip -4 -brief addr || true
    if ip -4 -o addr show | grep -qE "192\.168\.50\.10(/| )"; then
        echo "[OK] Wykryto adres 192.168.50.10 dla VNC (:5900) i noVNC (:6080)."
    else
        echo "[UWAGA] Nie wykryto jeszcze adresu 192.168.50.10 na pierwszym porcie Ethernet."
        echo "        Upewnij się, że pierwszy port ma IP 192.168.50.10 (lub zmień NOVNC_HOST / VNC_LISTEN w docker-compose.yml)."
    fi
    if ip -4 -o addr show | grep -qE "192\.168\.4\.25(/| )"; then
        echo "[OK] Wykryto adres 192.168.4.25 dla serwera OPC UA (:4840)."
    else
        echo "[UWAGA] Nie wykryto jeszcze adresu 192.168.4.25 na drugim porcie Ethernet."
        echo "        Upewnij się, że drugi port Ethernet ma przypisane IP 192.168.4.25 (lub zmień OPC_UA_HOST w docker-compose.yml)."
    fi
fi

echo "[5/5] Sprawdzanie Dockera..."
if ! command -v docker >/dev/null 2>&1; then
    echo "[UWAGA] Docker nie jest zainstalowany."
    echo "Zainstaluj Docker Engine + Compose plugin:"
    echo "  curl -fsSL https://get.docker.com | sh"
    echo "  sudo usermod -aG docker \$USER"
    exit 1
fi

docker --version
docker compose version

echo ""
echo "Gotowe! Uruchom system poleceniem:"
echo "  docker compose up -d --build"
echo "A następnie otwórz podgląd GUI w przeglądarce lub kliencie VNC (pierwszy port Ethernet):"
echo "  noVNC: http://192.168.50.10:6080/vnc.html?autoconnect=true&resize=scale"
echo "  VNC:   192.168.50.10:5900"
echo "Endpoint OPC UA dla Ignition 8.3 (wyłącznie drugi port Ethernet):"
echo "  opc.tcp://192.168.4.25:4840/barcode/server"
echo ""
echo "Opcjonalnie (izolacja usług systemowych Ubuntu, np. SSH, na porcie 192.168.4.25):"
echo "  sudo ufw allow 22/tcp"
echo "  sudo ufw allow proto tcp to 192.168.50.10 port 5900 && sudo ufw allow proto tcp to 192.168.50.10 port 6080"
echo "  sudo ufw insert 1 allow proto tcp to 192.168.4.25 port 4840"
echo "  sudo ufw insert 2 deny to 192.168.4.25 && sudo ufw enable"
