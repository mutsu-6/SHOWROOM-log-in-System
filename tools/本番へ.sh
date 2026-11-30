#!/bin/bash
# コードはリポジトリ、記録は本番サーバー。両方へ届く入口。
#
# Mac のように gcloud でログイン済みの場所は、そのインスタンスだけへ ssh する。
# クラウドは、Tailscale の一時的な参加鍵と、このサーバー専用の ssh 秘密鍵が
# 環境変数にある時だけ、tailnet の中から入る。
#
# GCP のアカウントはサーバーに付け直さない。ファイアウォールは開けない。Funnel は使わない。
# 秘密鍵の中身は表示しない。引数なしは、research.db が読めるかの確認だけ。
set -euo pipefail

INSTANCE=instance-20261014-163017
ZONE=asia-northeast1-c
PROJECT=officea-prod
SERVER_USER=mutsukuchiki
TAILSCALE_NODE=showroom-analytics

if [[ $# -eq 0 ]]; then
  remote='test -r "$HOME/SHOWROOM-log-in-System/data/research.db" && echo reachable'
else
  remote="$*"
fi

gcloud_account=""
if command -v gcloud >/dev/null 2>&1; then
  gcloud_account=$(gcloud auth list --filter=status:ACTIVE --format='value(account)' 2>/dev/null | head -n 1 || true)
fi
if [[ -n "$gcloud_account" ]]; then
  exec gcloud compute ssh "${SERVER_USER}@${INSTANCE}" \
    --zone "$ZONE" --project "$PROJECT" --command "$remote"
fi

key=${SHOWROOM_SSH_PRIVATE_KEY:-}
authkey=${TAILSCALE_AUTHKEY:-}
if [[ -z "$key" || -z "$authkey" ]]; then
  echo "この場所からは本番へ届かない。gcloud のログインが無く、TAILSCALE_AUTHKEY と SHOWROOM_SSH_PRIVATE_KEY も無い。" >&2
  exit 2
fi

if ! command -v tailscale >/dev/null 2>&1; then
  curl -fsSL https://tailscale.com/install.sh | sudo sh
fi
if ! tailscale status >/dev/null 2>&1; then
  sudo tailscale up \
    --auth-key="$authkey" \
    --hostname="cursor-showroom-${HOSTNAME:-cloud}" \
    --accept-dns=false \
    --reset \
    --timeout=25s \
    --ssh=false
fi

ip=$(tailscale ip -4 "$TAILSCALE_NODE" | head -n 1)
if [[ -z "$ip" ]]; then
  echo "tailnet の中に ${TAILSCALE_NODE} が見つからない。" >&2
  exit 3
fi

umask 077
tmp=$(mktemp)
chmod 600 "$tmp"
cleanup() { rm -f "$tmp"; }
trap cleanup EXIT
printf '%s\n' "$key" > "$tmp"

ssh -i "$tmp" \
  -o IdentitiesOnly=yes \
  -o BatchMode=yes \
  -o StrictHostKeyChecking=accept-new \
  -o ConnectTimeout=15 \
  "${SERVER_USER}@${ip}" \
  "$remote"
