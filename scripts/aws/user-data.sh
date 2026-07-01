#!/usr/bin/env bash
# EC2 user-data: mount the instance-store NVMe at /mnt/nvme (RAID0 if >1).
set -euxo pipefail
exec > /var/log/bench-userdata.log 2>&1

# Instance-store NVMe devices are nvme*n1 that are NOT the root EBS volume.
mapfile -t DEVS < <(lsblk -dpno NAME,MODEL | awk '/Instance Storage/ {print $1}')
if [ "${#DEVS[@]}" -eq 0 ]; then
  # fallback: ephemeral devices typically lack a partition + aren't mounted
  mapfile -t DEVS < <(lsblk -dpno NAME,TYPE | awk '$2=="disk"{print $1}' | grep -v nvme0n1 || true)
fi

mkdir -p /mnt/nvme
if [ "${#DEVS[@]}" -eq 1 ]; then
  mkfs.ext4 -F "${DEVS[0]}"
  mount "${DEVS[0]}" /mnt/nvme
elif [ "${#DEVS[@]}" -ge 2 ]; then
  mdadm --create /dev/md0 --level=0 --raid-devices="${#DEVS[@]}" "${DEVS[@]}" --force
  mkfs.ext4 -F /dev/md0
  mount /dev/md0 /mnt/nvme
fi
chmod 777 /mnt/nvme
df -h /mnt/nvme
