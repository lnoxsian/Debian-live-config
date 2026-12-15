# Debian Live XFCE Config

`live-build` configuration for a Debian Live XFCE (`amd64`) ISO with a live desktop session, GRUB Debian Installer, and in-live Calamares GUI installer.

## Requirements

- A Debian container (e.g., `distboxdeb` via `distrobox`) or host with `live-build` installed.

## Usage

Use [`build.sh`](build.sh) to configure, build, or clean the ISO (logs are written to `logs/`):

```bash
# Build Debian Stable (default)
./build.sh build stable

# Build another release or codename (oldstable, testing, unstable, sid, bookworm, trixie, ...)
./build.sh build trixie

# Specify a custom Debian mirror (and optionally a security mirror)
./build.sh build stable --mirror https://ftp.us.debian.org/debian/

# Specify a custom output ISO path
./build.sh build stable -o debian-live-xfce.iso

# Clean build directories (add --purge to also clear apt cache)
./build.sh clean
./build.sh clean --purge

# Clean and build in one step
./build.sh rebuild trixie
```

## Structure

- [`auto/`](auto/) — `live-build` `config`, `build`, and `clean` wrapper scripts (`grub-pc,grub-efi`, `--debian-installer live`).
- [`config/package-lists/desktop.list.chroot`](config/package-lists/desktop.list.chroot) — XFCE desktop, LightDM, Calamares, `papirus-icon-theme`, `vlc`, `geany`, `tmux`, and basic Python dev tools.
- [`config/hooks/normal/`](config/hooks/normal/) — Chroot hooks to enforce `sudo` `pwfeedback` permissions and configure third-party APT repositories (VS Code, GitHub CLI, OnlyOffice, LibreWolf, NVIDIA), Flatpak/Flathub, and themes.
- [`config/includes.chroot/`](config/includes.chroot/) — Custom XFCE (`etc/skel` & `etc/xdg`), LightDM, `sudoers.d/pwfeedback`, and `/usr/share/backgrounds/nordic-wallpaper/` assets.
