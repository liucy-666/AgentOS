#!/usr/bin/env bash
# Download data only. Verify each input against its pinned upstream Git object.
set -euo pipefail
dest=${1:-build/data}
mkdir -p "$dest"
fetch() {
    local file="$dest/$1.json" url="$2" oid="$3" part
    if [[ -e "$file" ]]; then
        [[ $(git hash-object --no-filters "$file") == "$oid" ]] || { echo "modified input: $file" >&2; exit 1; }
        return
    fi
    part=$(mktemp "$dest/.input-XXXXXXXX")
    if curl -fsSL --proto '=https' --retry 2 --max-time 120 "$url" -o "$part" &&
       [[ $(git hash-object --no-filters "$part") == "$oid" ]]; then
        mv -n "$part" "$file"
    else
        rm -f -- "$part"
        echo "download or identity check failed: $file" >&2
        exit 1
    fi
}
base=https://raw.githubusercontent.com/sierra-research
fetch telecom "$base/tau2-bench/9daa383b5fe51615248e320759c86a9e100ba5fa/data/tau2/multilingual/en/telecom_tasks_en.json" bd047b51ce4629b7393c267de886ec2049937826
retail="$base/tau-bench/59a200c6d575d595120f1cb70fea53cef0632f6b"
fetch retail "$retail/historical_trajectories/gpt-4o-retail.json" 27f588d9157513c3ad11de3db9e824021152d580
fetch orders "$retail/tau_bench/envs/retail/data/orders.json" 77e34535e4cde09c21be706452947d267e74448f
fetch products "$retail/tau_bench/envs/retail/data/products.json" dcde9b1beeea329cee6ce28d6b1e414a5284db3a
fetch users "$retail/tau_bench/envs/retail/data/users.json" 47ce9b4231a2881951a451d9bafc67c0c45f4403
