#!/usr/bin/env bash
# Ubuntu 22.04 x86-64 host. Boot a throwaway, offline Linux 5.15 initramfs.
# Nothing is installed on the host and the guest has no host drives.
set -euo pipefail
if [[ $# != 3 ]]; then
  echo "usage: $0 signed-kernel.deb trace-cache new-output-directory" >&2
  exit 2
fi
pkg=$(realpath "$1")
cache=$(realpath "$2")
out=$(realpath -m "$3")
digest=4dbcb9e55958b17d9910a0d26288d61f5b08e9857025e297ee0ebf2d93c932cb
echo "$digest  $pkg" | sha256sum --check
make -s all
bash scripts/fetch-traces.sh "$cache"
mkdir "$out"
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
tree=$tmp/initramfs
mkdir -p "$tree"/{usr/bin,usr/lib,dev,proc,sys,tmp,root,run,etc,bin,project/data}
dpkg-deb -x "$pkg" "$tmp/image"
cp /bin/busybox "$tree/bin/"
ln -s busybox "$tree/bin/sh"
cp build/relaybench "$tree/usr/bin/"
ldd build/relaybench | awk '$2 == "=>" && $3 ~ /^\// {print $3} $1 ~ /^\// {print $1}' | sort -u |
  xargs cp --parents -L -t "$tree"
cp "$cache"/{retail,orders,users,products}.json "$tree/project/data/"
cat > "$tree/init" <<'GUEST'
#!/bin/sh
# bubblewrap requires a pivotable root. The initial kernel rootfs cannot
# serve this role, so boot into a second, private tmpfs inside the guest.
set -e
/bin/busybox mkdir /guest
/bin/busybox mount -t tmpfs tmpfs /guest
/bin/busybox cp -a /bin /lib /lib64 /usr /etc /dev /sys /proc /tmp /root /run /project /run-tests /guest/
exec /bin/busybox switch_root /guest /run-tests
GUEST
cat > "$tree/run-tests" <<'GUEST'
#!/bin/sh
export PATH=/bin:/usr/bin HOME=/root LANG=C.UTF-8
/bin/busybox --install -s /bin
mount -t proc proc /proc
mount -t sysfs sys /sys
mount -t devtmpfs devtmpfs /dev
exec </dev/console >/dev/console 2>&1
set -e
trap 'echo GUEST_EXIT; poweroff -f' EXIT
uname -a
mount -t cgroup2 none /sys/fs/cgroup
cd /sys/fs/cgroup
echo '+cpu +memory +pids' > cgroup.subtree_control
cd /project
for cell in fifo adaptive; do
  export AGENTOS_CGROUP_ROOT=/sys/fs/cgroup/$cell.scope
  mkdir -p "$AGENTOS_CGROUP_ROOT/launcher"
  echo '+cpu +memory +pids' > "$AGENTOS_CGROUP_ROOT/cgroup.subtree_control"
  sh -c 'echo $$ > "$AGENTOS_CGROUP_ROOT/launcher/cgroup.procs"; exec relaybench retail --data data --policy "$1" --peer-wait on-demand --workers 2 --concurrency 2' run "$cell" > "$cell.json"
  echo "BEGIN_$cell"
  cat "$cell.json"
  echo "END_$cell"
done
echo DONE
GUEST
chmod 755 "$tree/init" "$tree/run-tests"
(cd "$tree"; find . -print0 | cpio --quiet --null -o --format=newc | gzip -1 > "$tmp/initrd.gz")
timeout -k 5 240 qemu-system-x86_64 -machine q35,accel=kvm -cpu host -smp 3 -m 2048 \
  -nodefaults -no-reboot -nic none -display none -serial stdio -monitor none \
  -kernel "$tmp/image/boot/vmlinuz-5.15.0-208-generic" -initrd "$tmp/initrd.gz" \
  -append "console=ttyS0 quiet panic=1 cgroup_no_v1=all swapaccount=1 psi=1" > "$out/serial.log" 2>&1
tr -d '\r' < "$out/serial.log" > "$tmp/log"
grep -x DONE "$tmp/log"
for name in fifo adaptive; do
  awk "/^BEGIN_$name$/{active=1;next}/^END_$name$/{active=0} active" "$tmp/log" > "$out/$name.json"
done
jq -es 'length == 2 and all(.[]; .completed==115 and .failed==0 and .matching_states==66 and .slots==2)' "$out/fifo.json" "$out/adaptive.json"
