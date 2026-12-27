#!/usr/bin/env bash
# Mac only. No QMT connections. Reuse the private secrets and data on container replacement.
set -euo pipefail
export PATH="$HOME/.kiri/bin:/opt/homebrew/bin:$PATH"
BASE="$HOME/.local/share/sbw-drill"
IMAGE="valkey/valkey@sha256:082126f460d612af52b7266ca1b20e870a2f03487c680fabd1d6c053f6d2d6b1"
NETWORK="sbw-drill"
NAME="sbw-valkey"
UID_GID="$(id -u):$(id -g)"
umask 077
[[ $# = 0 ]]
if ! docker network inspect "$NETWORK" >/dev/null 2>&1; then
    docker network create --internal --label sbw.drill=1 --label sbw.role=valkey-network "$NETWORK" >/dev/null
fi
[[ $(docker network inspect -f '{{.Internal}}' "$NETWORK") = true ]]
members=$(docker network inspect -f '{{range .Containers}}{{.Name}} {{end}}' "$NETWORK")
[[ -z $members || $members = "$NAME " || $members = "$NAME" ]]
if docker container inspect "$NAME" >/dev/null 2>&1; then
    [[ $(docker inspect -f '{{index .Config.Labels "sbw.role"}} {{.HostConfig.NetworkMode}}' "$NAME") = 'valkey-server sbw-drill' ]]
    docker inspect -f '{{.Name}} {{.State.Status}} {{.State.Health.Status}}' "$NAME"
    [[ $(docker inspect -f '{{.State.Health.Status}}' "$NAME") = healthy ]]
    exit
fi
mkdir -p "$BASE/secrets" "$BASE/conf" "$BASE/data"
chmod 700 "$BASE" "$BASE/secrets" "$BASE/conf" "$BASE/data"

gen_secret() {
  local f="$BASE/secrets/$1"
  if [ ! -s "$f" ]; then
    python3 -c 'import secrets;print(secrets.token_urlsafe(24))' > "$f"
  fi
  chmod 600 "$f"
}
gen_secret app.pass
gen_secret ro.pass
gen_secret health.pass

hash_pw() { printf '%s' "$1" | shasum -a 256 | cut -d' ' -f1; }
APP_HASH="$(hash_pw "$(cat "$BASE/secrets/app.pass")")"
RO_HASH="$(hash_pw "$(cat "$BASE/secrets/ro.pass")")"
HEALTH_HASH="$(hash_pw "$(cat "$BASE/secrets/health.pass")")"

cat > "$BASE/conf/users.acl" <<EOF
user default off resetkeys resetchannels -@all
user sbw-app on #${APP_HASH} ~* &* +@all
user sbw-ro on #${RO_HASH} ~* &* -@all +@read +@connection +@pubsub +ping +info +dbsize +scan +ttl +type +select +exists
user sbw-health on #${HEALTH_HASH} resetkeys resetchannels -@all +ping
EOF
chmod 600 "$BASE/conf/users.acl"

cat > "$BASE/conf/valkey.conf" <<'EOF'
# sbw-drill 隔离演练 Valkey 配置（仅合成数据。无宿主端口。无外连）
bind 0.0.0.0
port 6379
protected-mode no
aclfile /etc/valkey/users.acl
dir /data
appendonly yes
appendfsync everysec
save 900 1
save 300 10
save 60 1
maxmemory 256mb
maxmemory-policy noeviction
databases 16
tcp-keepalive 60
timeout 0
daemonize no
supervised no
logfile ""
EOF
chmod 600 "$BASE/conf/valkey.conf"

docker run -d --name "$NAME" \
  --restart unless-stopped \
  --network "$NETWORK" --network-alias "$NAME" \
  --hostname "$NAME" \
  --user "$UID_GID" \
  --read-only --tmpfs /tmp \
  --label sbw.drill=1 --label sbw.role=valkey-server \
  -v "$BASE/conf/valkey.conf:/etc/valkey/valkey.conf:ro" \
  -v "$BASE/conf/users.acl:/etc/valkey/users.acl:ro" \
  -v "$BASE/secrets/health.pass:/run/sbw-secrets/health.pass:ro" \
  -v "$BASE/data:/data" \
  --health-cmd 'valkey-cli --user sbw-health --pass "$(cat /run/sbw-secrets/health.pass)" --no-auth-warning -h 127.0.0.1 -p 6379 ping | grep -q PONG' \
  --health-interval 10s --health-timeout 3s --health-retries 5 --health-start-period 5s \
  --entrypoint valkey-server "$IMAGE" /etc/valkey/valkey.conf >/dev/null

# 等待 healthy (最多 40s)
for i in $(seq 1 20); do
  st="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$NAME" 2>/dev/null || echo missing)"
  [ "$st" = "healthy" ] && break
  sleep 2
done
echo "container=$NAME status=$(docker inspect -f '{{.State.Status}}' "$NAME") health=$st"
docker inspect -f 'restart_policy={{.HostConfig.RestartPolicy.Name}} network={{range $k,$v := .NetworkSettings.Networks}}{{$k}} {{end}}ports={{json .NetworkSettings.Ports}} user={{.Config.User}}' "$NAME"
[[ $st = healthy ]]
