#!/bin/bash
# GitHub の作業ブランチの先が、テストの通った版 (ci-passed) と同じなら、tools/update.sh で更新する。
# サーバーで 5 分ごとに動かす (tools/install-auto-update.sh で入れる)。Claude Code や Cursor がマージした変更が、
# 誰も操作しなくてもサーバーに入る。
#
# - テストが通ったかは、GitHub の API ではなく ci-passed ブランチで見る。読む鍵だけで足りる
# - テストがまだ終わっていない版、失敗した版は、ci-passed が進まないので入れない
# - ~/SHOWROOM-log-in-System/.no-auto-update というファイルがあれば何もしない (一時的に止めたい時)
# - 結果は journalctl -u showroom-auto-update で見られる
# - テストが通った版の番号と日時は showroom_keeper/LATEST に書く (管理画面の「最新の版」用)
set -u
cd "$(dirname "$0")/.."
BRANCH=claude/showroom-login-persistence-gfdxzo
PASSED=ci-passed
# 変わったら作り直して起動し直すファイル (イメージに入るもの・docker の設定。Dockerfile の COPY と合わせる)
RESTART_FILES='^(showroom_keeper/|requirements\.txt$|Dockerfile$|docker-compose\.yml$|\.dockerignore$)'

if [ -e .no-auto-update ]; then
  exit 0
fi
git fetch -q origin "$BRANCH" || { echo "GitHub から取れませんでした (次の回にもう一度試します)"; exit 0; }
tip=$(git rev-parse "origin/$BRANCH")
# ci-passed は、作業ブランチのテストが初めて通った時にできる。それまでは取れない
if ! git fetch -q origin "$PASSED"; then
  echo "テストが通った版 (ci-passed) がまだ無いので、次の回まで待ちます"
  exit 0
fi
latest=$(git rev-parse "origin/$PASSED")
# 管理画面の「最新の版」。VERSION と同じ 1 行 (短い番号と日時)。中身が変わった時だけ書く
latest_line=$(git log -1 --format='%h %ci' "$latest")
if [ "$(cat showroom_keeper/LATEST 2>/dev/null)" != "$latest_line" ]; then
  printf '%s\n' "$latest_line" > showroom_keeper/LATEST
fi
if [ "$(cat .auto-update-latest-copied 2>/dev/null)" != "$latest_line" ]; then
  if sudo docker compose exec -T showroom-keeper sh -c 'cat > /app/showroom_keeper/LATEST' < showroom_keeper/LATEST 2>/dev/null; then
    printf '%s\n' "$latest_line" > .auto-update-latest-copied
  fi
fi
# 作業ブランチの先が、まだテストを通っていない (または失敗した) 時は入れない
if [ "$tip" != "$latest" ]; then
  short=$(git rev-parse --short "$tip")
  if [ "$(cat .auto-update-waiting 2>/dev/null)" != "$tip" ]; then
    echo "新しい版 $short は、まだテストが通った版ではないので、次の回まで待ちます"
    echo "$tip" > .auto-update-waiting
  fi
  exit 0
fi
rm -f .auto-update-waiting
# 比べるのは git の HEAD ではなく、動いている版 (tools/update.sh が作り直す時に書く VERSION)。
# git pull だけを先にした時も、作り直していなければ更新する。VERSION が無ければ (版が分からなければ) 更新する
running=$(cut -d' ' -f1 showroom_keeper/VERSION 2>/dev/null)
if [ -n "$running" ] && [ "$(git rev-parse -q --verify "$running^{commit}" 2>/dev/null)" = "$latest" ]; then
  exit 0
fi
short=$(git rev-parse --short "$latest")
# 作り直しに失敗した版は、5 分ごとにやり直さない (サーバーの CPU を使い続けないように)。新しい版が来たらまた試す
if [ "$(cat .auto-update-build-failed 2>/dev/null)" = "$latest" ]; then
  exit 0
fi
# 動いているプログラムに関わるファイル (イメージに入るもの・docker の設定) が変わっていなければ、起動し直さない。
# 起動し直すと視聴のアバターが 1 分半〜2 分ほどルームから抜ける (2026-10-19 は説明書だけの変更で 10 回ほど起動し直していた)。
# 説明書・テスト・tools/ は取り込むだけにして、版の番号を進める。次にプログラムが変わった時に、まとめて作り直す
if [ -n "$running" ] && changed=$(git -c core.quotepath=off diff --name-only "$running" "$latest" 2>/dev/null) && [ -n "$changed" ] \
   && ! printf '%s\n' "$changed" | grep -qE "$RESTART_FILES"; then
  if ! { git checkout -q "$BRANCH" && git pull -q --ff-only origin "$BRANCH"; }; then
    echo "新しい版 $short を取り込めませんでした (次の回にもう一度試します)"
    exit 0
  fi
  git log -1 --format='%h %ci' > showroom_keeper/VERSION
  # 管理画面の「動いている版」も進める (中のプログラムは同じなので、作り直さない)
  sudo docker compose exec -T showroom-keeper sh -c 'cat > /app/showroom_keeper/VERSION' < showroom_keeper/VERSION 2>/dev/null || true
  echo "新しい版 $short はプログラムの変わらない変更 (説明書・テストなど) だけなので、起動し直さずに取り込みました"
  exit 0
fi
echo "新しい版 $short の自動テストが通ったので、更新します"
if ! bash tools/update.sh; then
  echo "$latest" > .auto-update-build-failed
  echo "版 $short の更新に失敗しました。この版ではもうやり直しません (次の新しい版で、また試します)"
  exit 1
fi
rm -f .auto-update-build-failed
# 作り直したコンテナには、起動の時点の LATEST が入る。念のため、いまの中身をもう一度書く
if sudo docker compose exec -T showroom-keeper sh -c 'cat > /app/showroom_keeper/LATEST' < showroom_keeper/LATEST 2>/dev/null; then
  printf '%s\n' "$latest_line" > .auto-update-latest-copied
else
  rm -f .auto-update-latest-copied
fi
