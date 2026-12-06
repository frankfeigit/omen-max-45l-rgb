#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
UDEV_DST="/etc/udev/rules.d/99-omen-max-45l-rgb.rules"
BIN_DST="/usr/local/bin/omen-rgb"
MODULES_DST="/etc/modules-load.d/omen-max-45l-rgb.conf"
ENABLE_RAM_SMBUS=0
UNINSTALL=0

for arg in "$@"; do
    case "$arg" in
        --enable-ram-smbus) ENABLE_RAM_SMBUS=1 ;;
        --uninstall) UNINSTALL=1 ;;
        -h|--help)
            cat <<'EOF'
Usage: sudo ./install.sh [OPTIONS]

Options:
  --enable-ram-smbus   Add acpi_enforce_resources=lax to GRUB and load i2c-dev/i2c-piix4
                       so Kingston FURY DDR5 RAM RGB becomes accessible after reboot.
  --uninstall          Remove installed CLI symlink, udev rules, desktop launcher, and service.
  -h, --help           Show this help message.
EOF
            exit 0
            ;;
        *)
            echo "Unknown option: $arg" >&2
            exit 2
            ;;
    esac
done

if [[ $EUID -ne 0 ]]; then
    echo "Please run with sudo: sudo $0 $*" >&2
    exit 1
fi

TARGET_USER="${SUDO_USER:-$USER}"
TARGET_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6)"

if [[ $UNINSTALL -eq 1 ]]; then
    echo "Removing OMEN MAX 45L RGB system files..."
    rm -f "$BIN_DST" "$UDEV_DST" "$MODULES_DST"
    rm -f "$TARGET_HOME/.local/share/applications/omen-max-45l-rgb.desktop"
    rm -f "$TARGET_HOME/.config/systemd/user/omen-max-45l-rgb.service"
    udevadm control --reload-rules
    udevadm trigger --subsystem-match=usb --subsystem-match=i2c-dev || true
    echo "Done. (Note: /etc/default/grub was left untouched if --enable-ram-smbus was previously used.)"
    exit 0
fi

echo "==> Installing CLI executable: $BIN_DST"
chmod +x "$SCRIPT_DIR/omen-rgb"
cat > "$BIN_DST" <<EOF
#!/usr/bin/env bash
export PYTHONPATH="$SCRIPT_DIR\${PYTHONPATH:+:\$PYTHONPATH}"
exec python3 -m omen_rgb.cli "\$@"
EOF
chmod 0755 "$BIN_DST"

echo "==> Ensuring i2c group exists and adding $TARGET_USER to plugdev & i2c"
getent group i2c >/dev/null || groupadd --system i2c
usermod -aG plugdev,i2c "$TARGET_USER" || true

echo "==> Installing udev rules: $UDEV_DST"
install -m 0644 "$SCRIPT_DIR/udev/99-omen-max-45l-rgb.rules" "$UDEV_DST"
udevadm control --reload-rules
udevadm trigger --attr-match=idVendor=0416 --attr-match=idProduct=5020 || true
udevadm trigger --subsystem-match=i2c-dev || true

echo "==> Installing desktop launcher for $TARGET_USER"
APP_DIR="$TARGET_HOME/.local/share/applications"
install -d -o "$TARGET_USER" -g "$TARGET_USER" "$APP_DIR"
install -m 0644 -o "$TARGET_USER" -g "$TARGET_USER" \
    "$SCRIPT_DIR/desktop/omen-max-45l-rgb.desktop" \
    "$APP_DIR/omen-max-45l-rgb.desktop"

echo "==> Installing systemd user service for $TARGET_USER"
UNIT_DIR="$TARGET_HOME/.config/systemd/user"
install -d -o "$TARGET_USER" -g "$TARGET_USER" "$UNIT_DIR"
install -m 0644 -o "$TARGET_USER" -g "$TARGET_USER" \
    "$SCRIPT_DIR/systemd/omen-max-45l-rgb.service" \
    "$UNIT_DIR/omen-max-45l-rgb.service"

if [[ $ENABLE_RAM_SMBUS -eq 1 ]]; then
    echo "==> Configuring kernel modules ($MODULES_DST)"
    printf "i2c-dev\ni2c-piix4\n" > "$MODULES_DST"

    GRUB_FILE="/etc/default/grub"
    if [[ -f "$GRUB_FILE" ]]; then
        if grep -q "acpi_enforce_resources=lax" "$GRUB_FILE"; then
            echo "    acpi_enforce_resources=lax is already present in $GRUB_FILE"
        else
            BACKUP="${GRUB_FILE}.bak.$(date +%Y%m%d%H%M%S)"
            cp "$GRUB_FILE" "$BACKUP"
            echo "    Backed up $GRUB_FILE -> $BACKUP"
            python3 - "$GRUB_FILE" <<'PY'
import pathlib, re, sys
p = pathlib.Path(sys.argv[1])
text = p.read_text(encoding="utf-8")
def repl(m):
    val = m.group(2).strip()
    new_val = (val + " acpi_enforce_resources=lax").strip()
    return f'{m.group(1)}"{new_val}"'
new_text, count = re.subn(
    r'^(GRUB_CMDLINE_LINUX_DEFAULT=)"([^"]*)"',
    repl,
    text,
    count=1,
    flags=re.MULTILINE,
)
if count != 1:
    raise SystemExit("Could not locate GRUB_CMDLINE_LINUX_DEFAULT in /etc/default/grub")
p.write_text(new_text, encoding="utf-8")
PY
            echo "==> Running update-grub"
            update-grub
            echo "    Reboot required for acpi_enforce_resources=lax to take effect!"
        fi
    fi
fi

cat <<EOF

Installation complete!

Next steps (run as $TARGET_USER):
  1. Test hardware detection (Fans work immediately, no reboot needed):
       omen-rgb probe

  2. Launch the Ubuntu desktop GUI:
       omen-rgb gui

  3. Or control from the terminal:
       omen-rgb set cyan --brightness 60
       omen-rgb off

  4. Enable automatic restore on login:
       systemctl --user daemon-reload
       systemctl --user enable --now omen-max-45l-rgb.service

EOF
if [[ $ENABLE_RAM_SMBUS -eq 0 ]]; then
    cat <<'EOF'
Note on DDR5 RAM RGB:
  HP's BIOS reserves the AMD SMBus I/O range (0x0B00-0x0B1F via \_SB.SBSN),
  which blocks Linux's i2c_piix4 driver by default. To also enable Kingston FURY
  DDR5 RAM RGB control, run:
       sudo ./install.sh --enable-ram-smbus
  and reboot once.
EOF
fi
