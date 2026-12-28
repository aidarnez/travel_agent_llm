#!/usr/bin/env bash
# Обновление сервера после git pull: пересборка контейнеров и проверка, что API отвечает.
# Запускается GitHub Actions (через ограниченный SSH-ключ) или вручную: bash scripts/deploy.sh
set -euo pipefail
cd "$(dirname "$0")/.."

echo "==> $(git log -1 --format='%h %s')"
# Коммит попадает в контейнер (docker-compose.yml → GIT_SHA) и в события llm_call_completed
export GIT_SHA="$(git rev-parse --short HEAD)"
docker compose up -d --build --remove-orphans

echo "==> Проверяю API…"
for i in $(seq 1 30); do
  if curl -fsS http://localhost:8000/health > /dev/null 2>&1; then
    echo "==> API работает"
    docker image prune -f > /dev/null 2>&1 || true
    exit 0
  fi
  sleep 2
done

echo "!!! API не ответил за 60 секунд. Последние логи:"
docker compose logs api --tail 40
exit 1
