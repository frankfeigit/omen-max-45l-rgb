# HP OMEN MAX 45L (GT23-0xxx) RGB LED Controller for Ubuntu Linux

Native Ubuntu Linux RGB lighting controller (CLI + GNOME/GTK4 GUI + systemd auto-restore) built specifically for the **HP OMEN MAX 45L Gaming Desktop (GT23-0xxx, HP 8E55 motherboard, AMD Ryzen 7 9800X3D)**.

Zero external Python packages required — uses Python 3 standard library, system `libusb-1.0`, Linux `i2c-dev` ioctls, and Ubuntu's native GTK4 + Libadwaita bindings.

---

## Hardware Architecture on OMEN MAX 45L (GT23-0xxx)

1. **Fans & Case Lighting — Nuvoton `0416:5020` (`LED Lighting`)**
   - Connected on internal USB with a 7-interface HID topology:
     - **Interface 0**: Interrupt IN/OUT (`hidraw`), kept untouched under Linux `usbhid`.
     - **Interfaces 1–6**: Six unbound, feature-only **Microsoft HID LampArray** (Usage Page `0x59`) interfaces controlling the chassis/radiator/front/rear ARGB zones.
   - Because Linux's `usbhid` driver skips HID interfaces without an interrupt IN endpoint, this tool communicates directly with Interfaces 1–6 using standard HID `GET_REPORT` / `SET_REPORT` Feature control transfers via `libusb-1.0`.
   - Strict identity & descriptor checks prevent ever touching unrelated `0416:5020` devices (such as the ViewSonic XG270QG monitor).

2. **Memory Modules (DDR5 RAM) — Kingston FURY RGB over AMD FCH SMBus**
   - Communicates via the AMD FCH SMBus controller (`1022:790b`, `i2c_piix4`) at DDR5 RGB addresses `0x60–0x67` using the verified OpenRGB `KingstonFuryDRAMController` protocol.
   - **Important HP BIOS detail**: On the HP 8E55 motherboard, ACPI defines `\_SB.SBSN` (`0x0B00–0x0B1F`), causing Linux's default `acpi_enforce_resources=strict` to block `i2c_piix4`. Passing `acpi_enforce_resources=lax` (via `./install.sh --enable-ram-smbus`) exposes `/dev/i2c-*` for the AMD SMBus after one reboot.
   - **Safety guards**: Never scans NVIDIA/AMDGPU I2C buses, never uses `I2C_SLAVE_FORCE`, never writes to SPD EEPROM addresses (`0x50–0x57`), and requires an exact `"FURY"` ASCII signature plus known DDR5 model code (`0x10`, `0x11`, `0x12`, `0x13`, `0x15`) before sending any RGB commands.

---

## Installation

### 1. Install CLI, GUI launcher, udev rules, and systemd service (Fans work immediately!)
```bash
cd /home/fei/Projects/omen-max-45l-rgb
sudo bash install.sh
```

### 2. Optional: Also unlock DDR5 RAM RGB (AMD FCH SMBus)
```bash
sudo bash install.sh --enable-ram-smbus
sudo reboot
```
*(This backs up `/etc/default/grub`, adds `acpi_enforce_resources=lax`, enables `i2c-dev` and `i2c-piix4`, and updates GRUB.)*

### 3. Enable automatic restore on login
```bash
systemctl --user daemon-reload
systemctl --user enable --now omen-max-45l-rgb.service
```

---

## Usage

### Desktop GUI (GNOME 50 / Wayland)
Open **OMEN MAX 45L RGB Control** from Ubuntu Applications, or run:
```bash
omen-rgb gui
```

### Command Line (`omen-rgb`)
```bash
# Read-only hardware discovery & diagnostics
omen-rgb probe

# Set Fans + RAM to OMEN Red at 70% brightness
omen-rgb set omen --brightness 70

# Set Fans + RAM to a custom hex color
omen-rgb set 00E5FF --brightness 60

# Control Fans or RAM independently
omen-rgb set FF6600 --target fans --brightness 50
omen-rgb mode rainbow --target ram --brightness 80 --speed 60

# Identify which physical fan maps to LampArray Interface 1..6
omen-rgb identify 1

# Set individual fan zones
omen-rgb set FF0000 --target zone1
omen-rgb set 0066FF --target zone2

# Animated fan effects (keep running via `omen-rgb daemon` or the GUI/systemd service)
omen-rgb mode breathing --target fans --color 00E5FF --speed 50
omen-rgb mode rainbow --target fans --brightness 70 --speed 40

# Turn everything off
omen-rgb off

# Restore Nuvoton hardware autonomous default on fans
omen-rgb autonomous
```

---

## Safety Notes
- **Nuvoton LampArray**: Only standard HID Usage Page `0x59` Feature reports are sent on Interfaces 1–6. Interface 0 is never detached or written to.
- **DDR5 SMBus**: Direct SMBus writes to DDR5 memory controllers should only be used with verified Kingston FURY modules. Do not run arbitrary `i2cdetect` / `i2cset` probes against unknown DDR5 addresses (`0x50–0x57`).
