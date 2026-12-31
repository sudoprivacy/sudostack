#!/bin/bash
# Install, upgrade, reboot and remove one node beside a real founder.
# Needs Docker and the published Nexus releases; both hosts are disposable
# systemd containers on a private network.
set -euo pipefail
export LC_ALL=C
FOUNDER=v0.8.29-rc.23
PREVIOUS=v0.8.29-rc.24
CURRENT=v0.8.29-rc.26
NAME=nexus-node-e2e-$$
BASE=https://github.com/nexi-lab/nexus-vfs/releases/download
tools=$(cd "$(dirname "$0")" && pwd)
case $(docker version --format '{{.Server.Arch}}') in
    amd64) ASSET=nexusd-cluster-linux-x86_64.tar.gz ;;
    arm64) ASSET=nexusd-cluster-linux-aarch64.tar.gz ;;
    *) echo 'Unsupported architecture' >&2; exit 1 ;;
esac

step() { printf '\n=== %s\n' "$*"; }
fail() { echo "FAILED: $*" >&2; exit 1; }
founder() { docker exec -i "$NAME-founder" "$@"; }
node() { docker exec -i "$NAME-node" "$@"; }
tool() { node python3 /tools/nexus_node.py "$@"; }
address() { docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$NAME-$1"; }
archive_sha256() {
    curl -fsSL --retry 3 "$BASE/$1/SHA256SUMS.txt" | awk -v name="$ASSET" '$2 == name {print $1}'
}
node_file() { # release, archive digest, advertised address
    printf '{"schemaVersion":1,"archive":"%s","sha256":"%s","advertise":"%s","peers":["%s"]}' \
        "$BASE/$1/$ASSET" "$2" "$3" "$founder_address" | node tee /root/node.json >/dev/null
}
pid() { node systemctl show nexus-node -p MainPID --value; }
node_id() { # stored as eight big-endian bytes, printed in decimal elsewhere
    node python3 -c 'print(int.from_bytes(open("/var/lib/nexus-node/data/.node_id", "rb").read(), "big"))'
}
finish() {
    local code=$?
    if [ "$code" != 0 ]; then
        node journalctl -u nexus-node --no-pager -n 60 || true
        founder tail -n 40 /founder.log || true
    fi
    docker rm -f "$NAME-founder" "$NAME-node" >/dev/null 2>&1 || true
    docker network rm "$NAME" >/dev/null 2>&1 || true
    docker image rm "$NAME" >/dev/null 2>&1 || true
    exit "$code"
}
trap finish EXIT

docker build -q -t "$NAME" - >/dev/null <<'IMAGE'
FROM debian:13
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl dbus iproute2 procps python3 systemd systemd-sysv
CMD ["/sbin/init"]
IMAGE
docker network create "$NAME" >/dev/null
for host in founder node; do
    docker run -d --privileged --cgroupns=private --tmpfs /run --network "$NAME" \
        --name "$NAME-$host" --hostname "$host" "$NAME" >/dev/null
done
founder_address=$(address founder):2126
node_address=$(address node):2126
founder_sha256=$(archive_sha256 "$FOUNDER")
previous_sha256=$(archive_sha256 "$PREVIOUS")
current_sha256=$(archive_sha256 "$CURRENT")

step "found a cluster on $FOUNDER"
founder bash -c "mkdir /release && curl -fsSL --retry 3 $BASE/$FOUNDER/$ASSET | tar -xz -C /release --strip-components=1"
docker exec -d -e NO_COLOR=1 -e NEXUSD_BIN=/release/nexusd-cluster -e NEXUS_DATA_DIR=/data \
    -e NEXUS_IDENTITY_DIR=/identity -e "NEXUS_ADVERTISE_ADDR=$founder_address" \
    -e NEXUS_CLUSTER_INIT=sharedzone -e NEXUS_CLUSTER_INIT_MOUNTS=/agents=sharedzone \
    -e NEXUS_ACCEPT_ENROLLMENTS=true "$NAME-founder" \
    bash -c 'exec bash /release/scripts/cluster/start-founder.sh >/founder.log 2>&1'
for _ in $(seq 60); do founder test -s /data/tls/join-token && break; sleep 1; done
docker cp "$tools" "$NAME-node:/tools" >/dev/null
founder cat /data/tls/join-token | node bash -c 'umask 077; cat >/root/token'

step 'refuse an unenrolled node without a token'
node_file "$PREVIOUS" "$previous_sha256" "$node_address"
if tool apply /root/node.json; then fail 'installed without a token'; fi
node test ! -e /etc/systemd/system/nexus-node.service || fail 'left a unit behind'

step "refuse $FOUNDER, which would join with a vote"
node_file "$FOUNDER" "$founder_sha256" "$node_address"
if tool apply /root/node.json --join-token-file /root/token; then fail 'installed a voting release'; fi
node test ! -e /etc/systemd/system/nexus-node.service || fail 'left a unit behind'

step "install $PREVIOUS"
node_file "$PREVIOUS" "$previous_sha256" "$node_address"
tool apply /root/node.json --join-token-file /root/token
node test ! -e /run/nexus-node-join.env || fail 'the join token stayed on the host'
if node bash -c "tr '\\0' '\\n' </proc/$(pid)/environ" | grep -q '^NEXUS_JOIN_TOKEN='; then
    fail 'the join token stayed in the service'
fi
[ "$(node stat -c '%U %a' /var/lib/nexus-node)" = 'nexus-node 700' ] || fail 'state is not private'
[ "$(node ps -o user:20= -p "$(pid)" | tr -d ' ')" = nexus-node ] || fail 'wrong service account'
identity=$(node_id)

learner() { # the founder's present membership, and its whole history
    local view
    view=$(docker exec -e "NEXUS_ADVERTISE_ADDR=$founder_address" -e NEXUS_DATA_DIR=/data \
        -e NEXUS_IDENTITY_DIR=/identity "$NAME-founder" /release/nexusd-cluster doctor --live --data-dir /data)
    [ "$(grep -c "peer $identity (learner)" <<<"$view")" = 2 ] || fail "membership: $view"
    if founder grep "change_type=AddNode peer_node_id=$identity " /founder.log; then
        fail 'the node was given a vote'
    fi
    founder grep -q "change_type=AddLearnerNode peer_node_id=$identity " /founder.log || fail 'unreadable founder log'
}
step 'the founder counts the node as a learner of both shared zones'
learner

step 'applying the same file keeps the process'
before=$(pid)
tool apply /root/node.json >/dev/null
[ "$(pid)" = "$before" ] || fail 'restarted without a change'

step 'refused changes keep the running node'
node_file "$CURRENT" "$(printf '0%.0s' $(seq 64))" "$node_address"
if tool apply /root/node.json; then fail 'accepted an archive with another digest'; fi
node_file "$PREVIOUS" "$previous_sha256" "${node_address%:*}:2127"
if tool apply /root/node.json; then fail 'accepted another address'; fi
[ "$(pid)" = "$before" ] || fail 'a refused change restarted the node'
tool status >/dev/null

step "upgrade to $CURRENT"
node_file "$CURRENT" "$current_sha256" "$node_address"
tool apply /root/node.json

step 'the node returns by itself after a reboot and after a crash'
docker restart "$NAME-node" >/dev/null
[ "$(address node):2126" = "$node_address" ] || fail 'Docker moved the node'
for _ in $(seq 60); do tool status >/dev/null 2>&1 && break; sleep 1; done
tool status >/dev/null
before=$(pid)
node kill -9 "$before"
for _ in $(seq 60); do
    if [ "$(pid)" != "$before" ] && tool status >/dev/null 2>&1; then break; fi
    sleep 1
done
tool status >/dev/null
[ "$(pid)" != "$before" ] || fail 'the crash did not happen'

step "return to $PREVIOUS"
node_file "$PREVIOUS" "$previous_sha256" "$node_address"
tool apply /root/node.json >/dev/null
[ "$(node_id)" = "$identity" ] || fail 'the node changed identity'

step 'the node never held a vote'
learner

step 'remove the service and keep the node state'
tool remove
if node pgrep -x nexusd-cluster; then fail 'the node still runs'; fi
node test -s /var/lib/nexus-node/data/tls/node.pem || fail 'the node state is gone'
echo PASSED
