#!/usr/bin/env bash
set -e

curPath=$(readlink -f "$(dirname "$0")")
mkdir -p "${HOME}/.config/autostart"

sed -i "s|^Exec=.*|Exec=${curPath}/battery.sh|" "${curPath}/battery.desktop"
sed -i "s|^Icon=.*|Icon=${curPath}/images/battery.1.png|" "${curPath}/battery.desktop"
cp "${curPath}/battery.desktop" "${HOME}/.config/autostart/battery.desktop"

cat > "${curPath}/battery.sh" <<EOF
#!/usr/bin/env bash
sleep 5
cd "${curPath}"
DISPLAY=':0.0' python3 battery_tray.py
EOF

chmod 755 "${curPath}/battery.sh"
