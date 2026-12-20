#!/usr/bin/env bash
# Ubuntu 22.04 x86-64 host. Boot a throwaway, offline Linux 5.15 initramfs.
# Nothing is installed on the host and the guest has no host drives.
set -euo pipefail
if [[ $# != 3 ]]; then
  echo "usage: $0 signed-kernel.deb retail-cache new-output-directory" >&2
  exit 2
fi
pkg=$(realpath "$1")
cache=$(realpath "$2")
out=$(realpath -m "$3")
digest=4dbcb9e55958b17d9910a0d26288d61f5b08e9857025e297ee0ebf2d93c932cb
echo "$digest  $pkg" | sha256sum --check
python3 -B -c 'from benchmarks.retail_data import ensure_sources; from pathlib import Path; import sys; ensure_sources(Path(sys.argv[1]))' "$cache"
mkdir "$out"
tmp=$(mktemp -d)
tree=$tmp/initramfs
mkdir -p "$tree"/{usr/bin,usr/lib,dev,proc,sys,tmp,root,run,etc,bin,project/agentos,project/benchmarks,project/cache/tau-bench}
dpkg-deb -x "$pkg" "$tmp/image"
cp /bin/busybox "$tree/bin/"
ln -s busybox "$tree/bin/sh"
cp -L /usr/bin/python3 /usr/bin/bwrap "$tree/usr/bin/"
cp -r /usr/lib/python3.10 "$tree/usr/lib/"
ldd /usr/bin/python3 /usr/bin/bwrap /usr/lib/python3.10/lib-dynload/*.so | \
  awk '$2 == "=>" && $3 ~ /^\// {print $3} $1 ~ /^\// && $1 !~ /:$/ {print $1}' | sort -u | \
  xargs cp --parents -L -t "$tree"
cp agentos/*.py "$tree/project/agentos/"
cp benchmarks/*.py "$tree/project/benchmarks/"
cp -r "$cache/tau-bench/tau_bench" "$tree/project/cache/tau-bench/"
mkdir "$tree/project/cache/tau-bench/historical_trajectories"
cp "$cache/tau-bench/historical_trajectories/gpt-4o-retail.json" "$tree/project/cache/tau-bench/historical_trajectories/"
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
export PATH=/bin:/usr/bin HOME=/root LANG=C.UTF-8 PYTHONUTF8=1 PYTHONDONTWRITEBYTECODE=1 PYTHONHASHSEED=0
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
for cell in linux agentos; do
  export AGENTOS_CGROUP_ROOT=/sys/fs/cgroup/$cell.scope
  mkdir -p "$AGENTOS_CGROUP_ROOT/launcher"
  echo '+cpu +memory +pids' > "$AGENTOS_CGROUP_ROOT/cgroup.subtree_control"
  sh -c 'echo $$ > "$AGENTOS_CGROUP_ROOT/launcher/cgroup.procs"; exec python3 -B -m benchmarks.retail --cache cache --cell "$1" --out "$1.json" --slots 2' run "$cell" || {
    test ! -e "$cell.jsonl" || head -2 "$cell.jsonl"
    exit 1
  }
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
for name in linux agentos; do
  awk "/^BEGIN_$name$/{active=1;next}/^END_$name$/{active=0} active" "$tmp/log" > "$out/$name.json"
done
python3 -B - "$out" <<'PY'
from pathlib import Path
import json
import sys
root = Path(sys.argv[1])
a, b = [json.loads((root / f"{name}.json").read_bytes()) for name in ("linux", "agentos")]
assert a["limits"] == b["limits"] and a["kernel"] == b["kernel"] == "5.15.0-208-generic"
assert a["sched_other"] and b["sched_other"] and a["delivered"] == b["delivered"] == 115
assert [(r["id"], r["digest"]) for r in a["rows"]] == [(r["id"], r["digest"]) for r in b["rows"]]
for result in (a, b):
    print(result["engine"], result["throughput"], result["p95_ms"], result["memory_events"])
PY
