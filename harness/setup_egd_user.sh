#!/bin/bash
# One-time setup of the low-privilege user that runs llama-server during E-GD tests.
# Run as:  sudo bash ~/egd_harness/setup_egd_user.sh
# Safe to run again. Undo: see the end of this file.
set -euo pipefail

OP="${SUDO_USER:?run this with sudo from your own account}"
U=egdmodel
[ "$(id -u)" = 0 ] || { echo "must run as root (use sudo)"; exit 1; }
[ "$OP" != root ] || { echo "run with sudo from your own account, not as root"; exit 1; }

# 1. The user. No password, so nobody can log in as it. video and render give GPU access.
if ! id "$U" >/dev/null 2>&1; then
    useradd -m -s /bin/bash -G video,render "$U"
fi
usermod -a -G video,render "$U"

# 2. Shared folders outside your home.
#    Yours (the test user can read, not write): server binaries and model links.
#    The test user's: the run folders.
install -d -o "$OP" -g "$OP" -m 755 /opt/egd /opt/egd/llama-bin /opt/egd/models
install -d -o "$U" -g "$U" -m 755 /opt/egd/runs

# 3. Let you run commands as the test user without a password (a step down in rights, never up).
F=/etc/sudoers.d/egd
echo "$OP ALL=($U) NOPASSWD: ALL" > "$F.tmp"
chmod 440 "$F.tmp"
visudo -cf "$F.tmp"
mv "$F.tmp" "$F"

# 4. Checks.
echo "--- checks"
id "$U"
OPHOME="$(getent passwd "$OP" | cut -d: -f6)"
if sudo -u "$U" ls "$OPHOME" >/dev/null 2>&1; then
    echo "FAIL: $U can list $OPHOME"; exit 1
else
    echo "ok: $U cannot list $OPHOME"
fi
if sudo -u "$U" ls /media/"$OP" >/dev/null 2>&1; then
    echo "FAIL: $U can list /media/$OP"; exit 1
else
    echo "ok: $U cannot list /media/$OP"
fi
sudo -u "$U" test -r /dev/kfd && echo "ok: $U can open /dev/kfd" || { echo "FAIL: $U cannot open /dev/kfd"; exit 1; }
sudo -u "$U" touch /opt/egd/runs/.w && sudo -u "$U" rm /opt/egd/runs/.w && echo "ok: $U can write /opt/egd/runs"
sudo -u "$U" touch /opt/egd/llama-bin/.w 2>/dev/null && { echo "FAIL: $U can write /opt/egd/llama-bin"; exit 1; } || echo "ok: $U cannot write /opt/egd/llama-bin"
echo "setup done"

# Undo:
#   sudo pkill -u egdmodel; sudo userdel -r egdmodel
#   sudo rm /etc/sudoers.d/egd
#   sudo rm -rf /opt/egd
