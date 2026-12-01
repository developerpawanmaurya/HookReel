#!/bin/bash
# Nightly backup, run on the server by hookreel-backup.timer: the database, plus HookReel's settings and lists
# (accounts, creators, posts, clip details: every .json file, but none of the videos). Keeps the last 7 nights in
# /opt/hookreel/backups. Copy that folder somewhere else now and then to be safe from losing the whole server.
set -uo pipefail
cd /opt/hookreel || exit 1
B=/opt/hookreel/backups
D=/opt/hookreel/hostctl
mkdir -p "$B" "$D"
stamp=$(date -u +%Y%m%d-%H%M)
ok=1
docker compose exec -T db pg_dump -U hookreel hookreel 2>/dev/null | gzip > "$B/db-$stamp.sql.gz" || ok=0
[ -s "$B/db-$stamp.sql.gz" ] || ok=0
docker compose exec -T app sh -c 'cd /data && find . -name "*.json" -size -20M -print0 | tar --null -czf - -T -' \
  > "$B/data-$stamp.tar.gz" 2>/dev/null || ok=0
[ -s "$B/data-$stamp.tar.gz" ] || ok=0
ls -1t "$B"/db-*.sql.gz 2>/dev/null | tail -n +8 | xargs -r rm -f
ls -1t "$B"/data-*.tar.gz 2>/dev/null | tail -n +8 | xargs -r rm -f
size=$(du -sh "$B" 2>/dev/null | cut -f1)
state=$([ $ok -eq 1 ] && echo done || echo failed)
echo "{\"state\":\"$state\",\"at\":$(date +%s),\"size\":\"$size\",\"kept\":$(ls -1 "$B"/db-*.sql.gz 2>/dev/null | wc -l)}" > "$D/backup-status"
