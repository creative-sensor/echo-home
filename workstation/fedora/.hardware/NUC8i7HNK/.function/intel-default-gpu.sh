#!/bin/bash
# Fedora (NUC8 Hades Canyon, Fedora 43 / GNOME 49):
# make the Intel HD 630 the primary GPU, stop automatic offload to the Radeon RX Vega M.
#
# All physical display ports on this NUC are wired to the Radeon, so it stays
# loaded and scans out the monitors. With this change GNOME Shell composites on
# Intel, and Wayland/Xwayland/Flatpak clients default to Intel; the Radeon only
# displays the finished frames.
#
# Run as:  sudo bash ~/intel-default-gpu.sh      (reboot afterwards)
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "run with sudo" >&2; exit 1; }

ts=$(date -u +%Y-%m-%dT%H%M%SZ)
bk=/root/gpu-config-backup-$ts
mkdir -p "$bk"
cp -a /etc/environment /etc/profile.d/default-gpu.sh "$bk"/ 2>/dev/null || true
echo "backup: $bk"

# 1. mutter primary GPU = Intel (overrides "Boot VGA GPU card1 selected as primary")
cat > /etc/udev/rules.d/61-mutter-primary-gpu.rules <<'EOF'
# Intel HD 630 (PCI 0000:00:02.0) is mutter's primary GPU: GNOME Shell, Xwayland
# and Wayland clients render on it. The Radeon RX Vega M (0000:01:00.0) only
# scans out, because every physical port on this NUC is wired to it.
SUBSYSTEM=="drm", KERNEL=="card[0-9]*", KERNELS=="0000:00:02.0", TAG+="mutter-device-preferred-primary"
EOF
udevadm control --reload
intel_card=$(basename "$(readlink -f /dev/dri/by-path/pci-0000:00:02.0-card)")
udevadm trigger --action=change "/sys/class/drm/$intel_card"
udevadm settle
udevadm info -q property "/dev/dri/$intel_card" | grep -q mutter-device-preferred-primary \
  && echo "ok: /dev/dri/$intel_card tagged mutter-device-preferred-primary" \
  || { echo "FAIL: tag not applied to /dev/dri/$intel_card" >&2; exit 1; }

# 2. no automatic offload: GNOME Shell needs switcheroo-control for
#    PrefersNonDefaultGPU=true apps and "Launch using Discrete Graphics Card"
systemctl mask --now switcheroo-control.service
echo "ok: switcheroo-control $(systemctl is-enabled switcheroo-control.service 2>/dev/null || true)"

# 3. remove dead vars from an earlier attempt (mutter does not read
#    MUTTER_DEBUG_PRIMARY_DEVICE / SHED_DRM_DEVICE; DRI_PRIME=0 contradicted
#    the Intel pin in /etc/profile.d/default-gpu.sh)
sed -i -E '/^(MUTTER_DEBUG_PRIMARY_DEVICE|SHED_DRM_DEVICE|DRI_PRIME)=/d; /^[[:space:]]*$/d' /etc/environment
echo "ok: /etc/environment now:"; sed 's/^/    /' /etc/environment

# /etc/profile.d/default-gpu.sh is kept: it pins GL (DRI_PRIME) and Vulkan
# (MESA_VK_DEVICE_SELECT) to Intel for apps that start from the session environment.
echo
echo "done. Reboot to apply (GDM and GNOME Shell pick the primary GPU when they start)."
