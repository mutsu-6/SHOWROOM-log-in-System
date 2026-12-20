# 全ルームの入室だけの入れ物 (showroom_keeper.entrance_service)。くわしくは docs/入室だけで動かす.md
# Python の標準のライブラリだけで動くので、ブラウザもほかの部品も入れない (メモリは数十 MB の見込み)。
# 入れるのは下の 4 ファイルだけ。ほかのファイル (分析・画面など) を直しても、この入れ物の中身は変わらない
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    SHOWROOM_ENTRANCE_DIR=/data

WORKDIR /app
COPY showroom_keeper/__init__.py showroom_keeper/api.py showroom_keeper/entrance.py showroom_keeper/entrance_service.py \
     ./showroom_keeper/
VOLUME ["/data"]

# 動いている印 (entrance_status.json) が 5 分より古ければ unhealthy と出る (docker ps で見える)
HEALTHCHECK --interval=2m --timeout=10s --start-period=3m \
    CMD ["python", "-m", "showroom_keeper.entrance_service", "--check"]

ENTRYPOINT ["python", "-m", "showroom_keeper.entrance_service"]
