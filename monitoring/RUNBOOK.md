# Runbook: наблюдаемость InventoryAccountment

## Компоненты

- Prometheus: http://192.168.56.111:9090
- Grafana: http://192.168.56.111:3000
- Node Exporter: адрес Docker bridge на VM, порт 9100
- Loki: `http://loki:3100` в сети мониторинга, источник Loki в Grafana Explore
- Alloy: журналы ВМ из journald, позиции чтения в томе `alloy_data`
- Backend: /metrics, /health/live, /health/ready
- Dashboard Grafana: InventoryAccountment — наблюдаемость
- Правило Prometheus: BackendUnavailable

Мониторинг запускается отдельным Docker Compose-проектом
inventory-monitoring. Grafana и Prometheus опубликованы на 0.0.0.0
(3000 и 9090). При изменении firewall согласуйте доверенные источники доступа;
опубликованные Docker-порты могут обходить UFW. Реальную внешнюю доступность
нужно проверять с нужного клиентского узла.

## Первоначальный запуск и выбор окружения

Все команды — Bash на VM 192.168.56.111 из корня этой рабочей копии.
Dev использует docker-compose.yml, Production — deploy/docker-compose.staging.yml.
Сначала запустите monitoring: он создаёт внешнюю сеть inventory-observability.
К ней подключены backend приложения, Prometheus, Grafana, Loki и Alloy.
БД и Nginx остаются в сети своего приложения. При штатном deploy/откате
используется текущий Compose с постоянными DNS aliases backend-dev/backend-production.
Старый checkout без этих настроек не обеспечивает мониторинг автоматически.

1. Проверьте драйвер существующих контейнеров, журнал и службу runner.
Следующие команды читают только метаданные и пишут одну безопасную запись в журнал.

```bash
docker info --format 'driver={{.LoggingDriver}} root={{.DockerRootDir}}'
for project in inventory-compose inventory-staging; do
  docker ps -q --filter "label=com.docker.compose.project=$project" |
    xargs -r docker inspect --format '{{.Name}} {{.HostConfig.LogConfig.Type}}'
done
export RUNNER_UNIT=$(sudo cat /opt/actions-runner/.service)
systemctl show "$RUNNER_UNIT" -p Id -p User -p WorkingDirectory -p ActiveState
export JOURNAL_GID=$(getent group systemd-journal | cut -d: -f3)
machine_id=$(cat /etc/machine-id)
marker="inventory-journal-$(date +%s)-$$"
logger -t inventory-observability "$marker"
sudo journalctl --sync
unset JOURNAL_DIRECTORY
for root in /var/log/journal /run/log/journal; do
  path="$root/$machine_id"
  if sudo test -f "$path/system.journal" &&
    sudo journalctl --directory "$path" --since '-1 minute' -o cat +      SYSLOG_IDENTIFIER=inventory-observability | grep -Fxq "$marker"; then
    export JOURNAL_DIRECTORY="$path"
    break
  fi
done
test -n "${JOURNAL_DIRECTORY:-}" && test -n "$JOURNAL_GID"
sudo stat -c '%n %U:%G %a' "$JOURNAL_DIRECTORY" "$JOURNAL_DIRECTORY/system.journal"
sudo journalctl --disk-usage
sudo df -h / "$(docker info --format '{{.DockerRootDir}}')" "$JOURNAL_DIRECTORY"
```

Ожидаются активная служба `actions.runner.*.service` пользователя `gha-runner`,
каталог `/opt/actions-runner` и журнал, читаемый группой `systemd-journal`.
`/var/log/journal` означает постоянное хранение, `/run/log/journal` — хранение
до перезагрузки. Если служба или доступ отличаются, выясните фактическую
конфигурацию до запуска. При смене режима journald повторите выбор каталога
и пересоздайте Alloy. В пределах Docker Root Dir нужно место на образы,
ожидаемый объём журналов за 72 часа и временные данные compactor.
Loki удаляет данные асинхронно по истечении 72 часов. Compactor запускает
обработку каждые 10 минут и удаляет уже помеченные файлы с задержкой 1 час.
Контролируйте фактический расход места через `df` и
`sudo du -sh "$(docker volume inspect -f '{{.Mountpoint}}' inventory-monitoring_loki_data)"`.
Loki не освобождает место по
порогу заполнения диска. У Alloy есть ограничение размера пакета и числа
повторов отправки, у приложения — буфер Docker 1 МБ на контейнер. При
переполнении буфера или исчерпании повторов возможны потери; позиции чтения
помогают при штатном перезапуске, но не гарантируют доставку каждой строки.

Запуск registry по README:

```bash
docker compose -f docker-compose.registry.yml up -d
curl -fsS http://192.168.56.111:5000/v2/
```

2. Скопируйте все платформы с сохранением проверенного digest (нужен Skopeo).
При любой ошибке остановитесь.

```bash
set -euo pipefail
while read -r source destination; do
  skopeo copy --all --preserve-digests --dest-tls-verify=false \
    "docker://$source" "docker://192.168.56.111:5000/$destination"
done <<'EOF'
docker.io/prom/prometheus@sha256:49214755b6153f90a597adcbff0252cc61069f8ab69ce8411285cd4a560e8038 prom/prometheus:v3.7.3
docker.io/grafana/grafana@sha256:70d9599b186ce287be0d2c5ba9a78acb2e86c1a68c9c41449454d0fc3eeb84e8 grafana/grafana:12.3.0
docker.io/prom/node-exporter@sha256:3ac34ce007accad95afed72149e0d2b927b7e42fd1c866149b945b84737c62c3 prom/node-exporter:v1.10.2
docker.io/grafana/loki@sha256:b43c257ccfc925d4a50b8717cac61a3b51df8c48d01847936057e5c4075a24a7 grafana/loki:3.7.10
docker.io/grafana/alloy@sha256:9acc2529bc1edb7f5b2bd801dd8334ebc80c158e3a9e5526ecd7c9a273d43189 grafana/alloy:v1.22.0
EOF
```

Сверьте исходный и локальный манифест через `skopeo inspect --raw` и
`sha256sum` согласно README. Compose закреплён по этим digest.

3. Сохраните пароль вне Git, не перезаписывая существующий файл.
Задайте `MONITORING_ENV=dev` или `MONITORING_ENV=production` для уже
работающего окружения и экспортируйте переменную. Сохраните значения
`JOURNAL_DIRECTORY`, `JOURNAL_GID` и `RUNNER_UNIT` из шага 1
в окружении этой оболочки.

```bash
: "${MONITORING_ENV:?Export MONITORING_ENV=dev or MONITORING_ENV=production}"
export NODE_EXPORTER_LISTEN_ADDRESS=$(docker network inspect bridge --format '{{(index .IPAM.Config 0).Gateway}}')
mkdir -p "$HOME/.config/inventory-monitoring"
chmod 700 "$HOME/.config/inventory-monitoring"
if [ ! -e "$HOME/.config/inventory-monitoring/grafana.env" ]; then
  (umask 077; printf 'GRAFANA_ADMIN_PASSWORD=%s\n' "$(openssl rand -hex 24)" > "$HOME/.config/inventory-monitoring/grafana.env")
fi
chmod 600 "$HOME/.config/inventory-monitoring/grafana.env"
mon() {
  docker compose --env-file "$HOME/.config/inventory-monitoring/grafana.env" \
    -f monitoring/docker-compose.yml "$@"
}
mon config --quiet
mon pull loki alloy
mon run --rm --no-deps loki -config.file=/etc/loki/config.yml -verify-config=true
mon run --rm --no-deps alloy validate /etc/alloy/config.alloy
mon up -d
```

Node Exporter использует host PID/network и корень VM. Он слушает только
адрес Docker bridge, доступный Prometheus через host-gateway; порт 9100
не публикуется на внешнем адресе VM. Сравните MemTotal с `/proc/meminfo`,
число CPU с `getconf _NPROCESSORS_ONLN`, корневую ФС с `df -B1 /`.
Панель использует CPU/RAM/корневую ФС VM.

4. Dev поднимайте штатно: `make setup`, `make build`, `make migrate`, `make up`.
Для Production используйте существующий `deploy/staging-request.sh` от gha-runner
и только реально зарегистрированный успешный выпуск, как описано в README.
Не создавайте запись выпуска ради проверки мониторинга.
При применении новой конфигурации штатное пересоздание контейнеров активирует
`journald` только для backend, Nginx и PostgreSQL. Драйвер Docker по умолчанию
сохраняется, старые журналы другого драйвера в Loki не переносятся.

5. При переключении остановите предыдущее приложение штатно, сохранив тома,
затем выберите `export MONITORING_ENV=production` (или `dev`) и повторите
команду monitoring `up -d` выше. Поднимите выбранное приложение его штатным путём.
Допустимы только dev/production; неверное значение завершает Prometheus ошибкой.
Том Prometheus сохраняется; label environment различает исторические данные.
В Grafana выберите то же окружение. Отсутствие невыбранного окружения не вызывает alert.
Выбранное окружение без двух реплик вызывает BackendUnavailable спустя минуту.

## Ручная приёмка этапа 1

На ВМ из корня рабочей копии, в оболочке с функцией `mon` и переменными
из первоначального запуска, после разрешённого применения конфигурации:

```bash
case "$MONITORING_ENV" in
  dev) project=inventory-compose; app=http://127.0.0.1:8080 ;;
  production) project=inventory-staging; app=http://192.168.56.111:8081 ;;
esac
docker ps -q --filter "label=com.docker.compose.project=$project" |
  xargs -r docker inspect --format '{{.Name}} {{.HostConfig.LogConfig.Type}} {{index .HostConfig.LogConfig.Config "tag"}}'
sudo journalctl --since '-1 hour' "CONTAINER_TAG=inventory-$MONITORING_ENV" -F COM_DOCKER_COMPOSE_SERVICE
mon exec grafana wget -qO- http://loki:3100/ready
mon exec grafana wget -qO- http://loki:3100/services
mon exec alloy id
mon exec alloy test -r /journal/system.journal
mon exec alloy find /var/lib/alloy/data -name positions.yml
marker="inventory-logs-$(date +%s)-$$"
logger -t inventory-observability "$marker password=fake-password token=fake-token"
curl -fsS -D - -o /dev/null "$app/version?token=$marker"
db=$(docker ps -q --filter "label=com.docker.compose.project=$project" \
  --filter label=com.docker.compose.service=db)
printf "DO \$\$ BEGIN RAISE LOG '%s'; END \$\$;\n" "$marker" |
  docker exec -i "$db" sh -ec 'PGPASSWORD="$POSTGRES_PASSWORD" psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
for unit in docker.service "$RUNNER_UNIT"; do
  sudo journalctl --since '-1 hour' "_SYSTEMD_UNIT=$unit" --no-pager -o json |
    jq -r 'select(has("CONTAINER_ID_FULL") | not) | .MESSAGE' | tail -n 1
done
```

Ожидаются четыре контейнера приложения с драйвером `journald` и тегом
`inventory-dev` или `inventory-production`, имена `backend`, `nginx`, `db`
в метаданных journald, ответ `ready` от Loki, `compactor` в состоянии
`Running` и файл позиций Alloy после чтения журнала. Запрос `/version`
должен вернуть HTTP 200.
Сравните последние безопасные сообщения Docker и runner с Grafana локально,
без копирования содержимого в отчёт. Если свежей записи службы нет, дождитесь
её штатной активности. Для команд сравнения нужен `jq`.

В Grafana Explore выберите Loki, диапазон «Последний час» и следующие LogQL.
Подставьте окружение, маркер и `X-Request-ID` из ответа `/version`.

| Источник | Запрос и ожидаемое совпадение |
| --- | --- |
| Backend | `{source="backend",environment="dev"} \|= "<X-Request-ID>"` — запись HTTP |
| Nginx | `{source="nginx",environment="dev"} \|= "/version?[REDACTED]"` — свежий HTTP 200 |
| PostgreSQL | `{source="db",environment="dev"} \|= "<marker>"` — запись RAISE LOG |
| Docker | `{source="docker",environment="shared"}` — свежая строка `docker.service` |
| Ubuntu | `{source="ubuntu",environment="shared"} \|= "<marker>"` — одна строка, `fake-password` и `fake-token` заменены на `[REDACTED]` |
| Runner | `{source="runner",environment="shared"}` — свежая строка выбранной службы |

Сопоставьте время этих записей с CPU, RAM и корневой ФС на панели Inventory.
Проверьте показания того же экспортера запросами к Prometheus:

```bash
for query in 'count(rate(node_cpu_seconds_total{job="node",mode="idle"}[5m]))' \
  'node_memory_MemAvailable_bytes{job="node"}' \
  'node_filesystem_avail_bytes{job="node",mountpoint="/",fstype!~"tmpfs|overlay"}'; do
  curl -fsSG http://127.0.0.1:9090/api/v1/query --data-urlencode "query=$query"
done
```

Ожидаются непустые результаты для числа CPU и доступных байт RAM и диска.
После разрешённого пересоздания `mon up -d --no-deps --force-recreate loki alloy grafana`
дождитесь `ready` и повторите запросы в том же абсолютном диапазоне. Старые
строки и метрики доступны, а уникальный маркер Ubuntu по-прежнему найден один
раз. Для отката выполните `mon stop alloy loki`, верните прежнюю конфигурацию
мониторинга и штатно запустите её с тем же именем Compose-проекта. При откате
драйвера используйте предыдущий Compose приложения и штатное пересоздание
его контейнеров. Существующие и новые тома сохраняйте.

После запуска приложения подождите два scrape-интервала (30 секунд).

```bash
curl -fsS http://192.168.56.111:9090/-/ready
curl -fsS http://192.168.56.111:3000/api/health
curl -fsS http://192.168.56.111:9090/api/v1/targets
curl -fsSG http://192.168.56.111:9090/api/v1/query \
  --data-urlencode "query=up{job=\"backend\",environment=\"$MONITORING_ENV\"}"
curl -fsSG http://192.168.56.111:9090/api/v1/query \
  --data-urlencode "query=app_readiness{environment=\"$MONITORING_ENV\"}"
curl -fsS http://192.168.56.111:9090/api/v1/alerts
```

Ожидаются готовность Prometheus, Grafana database=ok, две backend-цели
с разными IP/instance, up=1 и app_readiness=1 обеих реплик, node up=1.
BackendUnavailable не должен быть pending/firing при здоровом приложении.
При каждом scrape app_readiness заново проверяет БД; доступный /metrics
с app_readiness=0 вызывает alert независимо от HTTP healthcheck.
Таймаут соединения с БД и ожидания пула ограничен тремя секундами каждый.

Откройте Grafana, выберите environment; проверьте существующие восемь панелей
и добавленную корневую ФС VM. При отсутствии трафика p95 может не иметь данных.
Для предметной метрики в изолированном Dev через реальный API создайте
поступление (201), затем повторите с пустыми items (422). До и после каждой
операции сравните сумму inventory_receipts_created_total по обеим репликам:
успех увеличивает сумму на 1, отказ — на 0. Не используйте рабочую БД.
Не выдавайте unit-тест с подставным роутером за эту проверку.

Повторяемая API-проверка на созданном тестовом стенде (добавляет черновик).
Реквизиты тестового администратора находятся вне Git в файле 0600;
не печатайте его содержимое. Команда выполняется от inv_acc на VM.

```bash
python3 - <<'PY'
import http.cookiejar, json, secrets, subprocess, urllib.request, urllib.error
from pathlib import Path
op = urllib.request.build_opener(urllib.request.ProxyHandler({}),
    urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
base = 'http://127.0.0.1:8080/api/v1'
csrf = ''
def post(path, body, expected):
    req = urllib.request.Request(base + path, json.dumps(body).encode(),
        {'Content-Type': 'application/json', 'X-CSRF-Token': csrf})
    try:
        r = op.open(req, timeout=10)
    except urllib.error.HTTPError as error:
        r = error
    assert r.code == expected, (path, r.code)
    return json.load(r)
credentials = json.loads((Path.home() / '.config/inventory-monitoring/dev-api.json').read_text())
csrf = post('/auth/login', credentials, 200)['csrf_token']
def first(path):
    return json.load(op.open(base + path))['items'][0]['id']
def count():
    total = 0
    for i in (1, 2):
        text = subprocess.check_output(['docker', 'exec',
            f'inventory-monitoring-apicheck-backend-{i}',
            '/opt/app-root/src/.venv/bin/python', '-c',
            "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8000/metrics', timeout=10).read().decode())"]).decode()
        total += float(next(x.split()[1] for x in text.splitlines()
            if x.startswith('inventory_receipts_created_total ')))
    return total
body = {'supplier_id': first('/suppliers/'),
    'document_number': 'MON-' + secrets.token_hex(6),
    'received_at': '2026-11-18T20:00:00+00:00',
    'items': [{'material_id': first('/materials/'), 'quantity': '1.000'}]}
before = count()
post('/receipts/', body, 201)
after = count()
body['items'] = []
post('/receipts/', body, 422)
failed = count()
assert after == before + 1 and failed == after
print(before, after, failed, 'OK: 201 -> +1; 422 -> +0')
PY
```

Валидация Prometheus после запуска monitoring:

```bash
docker compose --env-file "$HOME/.config/inventory-monitoring/grafana.env" \
  -f monitoring/docker-compose.yml exec prometheus \
  promtool check config /prometheus/active.yml
docker compose --env-file "$HOME/.config/inventory-monitoring/grafana.env" \
  -f monitoring/docker-compose.yml exec prometheus \
  promtool check rules /prometheus/alerts.yml
```

Ожидается SUCCESS без ошибок. Запуск и проверка конфигурации не подтверждают
сквозной выпуск или учебный инцидент этапа 3.

## Какую версию проверяет GitHub Actions

На ВМ из корня рабочей копии, в Bash с функцией `mon` и переменными
мониторинга из раздела первоначального запуска, подготовьте fine-grained
токен только для этого репозитория с правами чтения Actions и Pull requests.
Для контейнера используйте существующий закреплённый Python-образ из registry.

```bash
export CI_METADATA_UID="$(id -u)" CI_METADATA_GID="$(id -g)"
export GITHUB_METADATA_TOKEN_FILE="$HOME/.config/inventory-monitoring/github-token"
export CI_METADATA_STATE_DIR="$HOME/.config/inventory-monitoring/ci-state"
install -d -m 700 "$CI_METADATA_STATE_DIR"
if [ ! -e "$GITHUB_METADATA_TOKEN_FILE" ]; then
  read -rsp 'GitHub token: ' ci_read_token && printf '\n' &&
    (umask 077; printf '%s\n' "$ci_read_token" > "$GITHUB_METADATA_TOKEN_FILE")
  unset ci_read_token
fi
chmod 600 "$GITHUB_METADATA_TOKEN_FILE"
test -s "$GITHUB_METADATA_TOKEN_FILE" &&
  mon --profile ci-metadata config --quiet &&
  mon --profile ci-metadata up -d --no-deps ci-metadata &&
  mon up -d --no-deps --force-recreate prometheus
```

Сборщик опрашивает API вне runner примерно раз в минуту. Он публикует
попытки последних 20 запусков каждого из двух workflow. При временной
ошибке остаётся последняя успешная выборка до восстановления связи или
перезапуска сборщика. Токен используется только внутри контейнера.

```bash
curl -fsSG http://127.0.0.1:9090/api/v1/query \
  --data-urlencode 'query=inventory_ci_metadata_last_success_timestamp_seconds'
curl -fsSG http://127.0.0.1:9090/api/v1/query \
  --data-urlencode 'query=inventory_ci_run_info{job="ci-metadata"}'
```

Ожидаются ненулевое время последнего успешного чтения и строки с workflow,
ID запуска и номером попытки. В панели Inventory откройте таблицу «Версия в
GitHub Actions» с диапазоном, заканчивающимся текущим временем.

1. Откройте свежий PR-запуск Ansible Infrastructure с новым именем. Сверьте
   ссылку и номер PR, первые семь знаков head SHA и полный SHA запуска с
   именем запуска в GitHub Actions. Для PR merge SHA может отличаться от
   head SHA. У старых PR-запусков без такого имени SHA запуска обозначен
   как «Не подтверждён».
2. Откройте существующий push CI без однозначной связи с PR. Сверьте ветку
   и SHA с запуском, а связь — с ответом API. В таблице ожидается пометка
   «Нет однозначной связи с PR».
3. Для существующего запуска с повторной попыткой сверяйте каждую строку
   с соответствующим URL в Actions. Ожидается один и тот же ID, разные
   номера попыток и совпадение проверяемого SHA.

На машине оператора с `gh` выполните запросы с ID запуска из таблицы:

```bash
repo=DevSecArs/InventoryAccountment
read -rp 'ID запуска: ' run_id
gh api "repos/$repo/actions/runs/$run_id" --jq '{id,event,head_branch,head_sha,run_attempt,display_title}'
read -rp 'Номер попытки: ' attempt
gh api "repos/$repo/actions/runs/$run_id/attempts/$attempt" --jq '{id,run_attempt,head_sha,display_title}'
# Для push используйте head_sha из ответа о запуске.
read -rp 'SHA push: ' push_sha
gh api --paginate "repos/$repo/commits/$push_sha/pulls" --jq '.[] | {number,base:.base.ref,head:.head.sha,html_url}'
```

Для отката источника версий остановите его командой
`mon --profile ci-metadata stop ci-metadata` и верните прежние конфигурации
панели и Prometheus. Пересоздайте Prometheus с тем же Compose-проектом и томом.

### Текущий этап CI/CD

После обновления рабочей копии пересоздайте сборщик и Prometheus командами
из этого раздела. В общем виде Inventory выберите автообновление 15 секунд
и диапазон до текущего времени. Сборщик вне runner опрашивает статусы каждые 15 секунд,
Prometheus читает их каждые 10 секунд.

1. На машине оператора запустите разрешённый ручной CI на `dev` или `main`
   через Actions, либо используйте уже идущий запуск. Ручной CI не публикует
   образы и не развёртывает приложение. По возможности сверяйте одновременно
   работающий Ansible Infrastructure. Возьмите ID и номер текущей попытки из
   Actions и сравните задания в таблице «Текущий этап CI/CD»:

   ```bash
   repo=DevSecArs/InventoryAccountment
   read -rp 'ID запуска: ' run_id
   read -rp 'Номер попытки: ' attempt
   while :; do
     date -u +%T
     gh api --paginate "repos/$repo/actions/runs/$run_id/attempts/$attempt/jobs?per_page=100" \
       --jq '.jobs[] | [.id, .name, .status, (.conclusion // "")] | @tsv'
     sleep 5
   done
   ```

   Ожидаются фактические имена параллельных и матричных заданий, отдельные
   `queued`, `in_progress` и результаты завершения. Сравните время первого
   изменения в выводе API и в Grafana. Допустимо до 60 секунд. Остановите
   опрос через Ctrl+C.
2. Дождитесь завершения всех запусков двух workflow. В таблице останутся
   задания последнего завершённого запуска с исходами и временем GitHub
   (`updated_at` завершённой попытки). Ссылка ведёт на эту попытку.
3. На отдельном стенде с разрешением на остановку выполните
   `mon --profile ci-metadata stop ci-metadata`. В течение двух обновлений
   панели должна появиться отметка «Данные устарели или недоступны».
   Выполните `mon --profile ci-metadata start ci-metadata` и убедитесь, что
   после успешного опроса отметка сменилась на «Данные актуальны». При
   недоступности только GitHub последняя выборка остаётся в памяти сборщика
   и помечается устаревшей через 60 секунд с последнего успешного опроса.

Для отката только статусов верните сборщик и конфигурации панели и Prometheus
к версии предыдущего этапа. Выполните
`mon --profile ci-metadata up -d --no-deps --force-recreate ci-metadata prometheus`
с тем же Compose-проектом и томами.

### Какая проверка упала

На ВМ из корня рабочей копии с переменными и функцией `mon` выше выполните:

```bash
export CI_METADATA_STATE_DIR="$HOME/.config/inventory-monitoring/ci-state"
install -d -m 700 "$CI_METADATA_STATE_DIR"
mon --profile ci-metadata config --quiet &&
  mon --profile ci-metadata up -d --no-deps --force-recreate ci-metadata grafana
curl -fsSG http://127.0.0.1:9090/api/v1/query \
  --data-urlencode 'query=inventory_ci_alert_last_success_timestamp_seconds'
```

Ожидаются ненулевое время последней синхронизации и правило «GitHub Actions —
сбой задания» в Grafana **Alerting → Alert rules → Inventory**. При первом запуске
сборщик начинает наблюдение с текущего времени. Уже завершённые к этому
моменту попытки не поднимают тревоги. Состояние и номера обработанных попыток
хранятся в `$CI_METADATA_STATE_DIR/alerts.sqlite3`. Сохраняйте каталог при
перезапусках и откате. Потеря данных Prometheus или истечение срока хранения
Loki не сбрасывают состояние в SQLite.

Контрольные события подавайте только на изолированном стенде с отдельным
каталогом состояния и отдельной Grafana. В Bash на этом стенде задайте
ID архивного CI-запуска с известной попыткой 2, чтобы сверить ссылку правила:

```bash
export CHECK_RUN_ID=43247894315
ci_case() {
  mon --profile ci-metadata exec -T -w /opt ci-metadata python -B - "$CHECK_RUN_ID" "$1" <<'PY'
import sqlite3
import sys
from contextlib import closing
from datetime import UTC, datetime
from ci_metadata import ALERT_DB, reconcile_run

run_id, name = int(sys.argv[1]), sys.argv[2]
attempt, status, result = {
    'running': (1, 'in_progress', None),
    'timed_out': (1, 'completed', 'timed_out'),
    'failure': (2, 'completed', 'failure'),
    'cancelled': (3, 'completed', 'cancelled'),
    'success': (4, 'completed', 'success'),
    'replay': (2, 'completed', 'failure'),
}[name]
now = datetime.now(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')

class Fixture:
    def jobs(self, run_id, attempt):
        return [{'id': attempt, 'name': 'Проверка оповещения',
                 'status': status, 'conclusion': result,
                 'started_at': '2020-01-01T00:00:00Z'}]

with closing(sqlite3.connect(ALERT_DB)) as db:
    latest = {'id': run_id, 'run_attempt': attempt, 'status': status,
              'conclusion': result, 'updated_at': now}
    reconcile_run(db, Fixture(), 'CI', latest, now)
PY
}
```

1. Выполните `ci_case running`, дождитесь двух циклов оценки, затем выполните
   `ci_case timed_out`. Ожидается Normal в обоих случаях.
2. Выполните `ci_case failure`. Ожидается Firing с именем задания и ссылкой
   на попытку 2. Сверьте номер в адресе Actions.
3. Выполните `ci_case cancelled`. Тревога попытки 2 остаётся Firing.
   Остановите и снова запустите `ci-metadata` теми же командами из проверки
   этапа 2. После возобновления сбора ожидается прежняя активная тревога.
4. Выполните `ci_case success`. Ожидается Normal. Выполните `ci_case replay`
   и убедитесь, что тревога не открылась повторно.

При согласованном откате временно замените содержимое
`monitoring/grafana/provisioning/alerting/ci.yml` следующим:

```yaml
apiVersion: 1
deleteRules:
  - orgId: 1
    uid: inventory-ci-job-failed
```

Выполните `mon up -d --no-deps --force-recreate grafana` и проверьте, что
правило исчезло. Затем верните файлы этапа к предыдущей версии и пересоздайте
сборщик с тем же Compose-проектом. Каталог SQLite сохраните.

## Проверка мониторинга

Выполнить из корня репозитория:

    docker compose --env-file "$HOME/.config/inventory-monitoring/grafana.env" \
      -f monitoring/docker-compose.yml ps

    curl -fsS http://192.168.56.111:9090/-/ready
    curl -fsS http://192.168.56.111:3000/api/health
    curl -fsS http://192.168.56.111:9090/api/v1/targets
    curl -fsS http://192.168.56.111:9090/api/v1/alerts

## Диагностика BackendUnavailable

1. Проверить alert и targets в Prometheus.
2. Проверить наличие контейнеров staging:

       docker ps -a --filter label=com.docker.compose.project=inventory-staging

3. Проверить endpoint готовности:

       curl -i --max-time 5 http://192.168.56.111:8081/health/ready

4. Если контейнеры есть, изучить их состояние и журналы.
5. Проверить доступность PostgreSQL и сети Docker.
6. Сопоставить время ошибок с request_id в JSON-журналах.
7. Проверить изменения после последнего развёртывания.

Отсутствие выбранного окружения является проблемой и должно давать alert.
Отсутствие невыбранного окружения игнорируется.

## Восстановление

- Если staging отсутствует, проверить существование
  /opt/actions-runner/staging и сохранённых релизных образов.
- Восстанавливать staging только через штатный проверенный
  механизм CD и с корректными образами.
- Не создавать фиктивные записи о релизе.
- Не удалять Docker volumes, не выполнять docker system prune.
- После восстановления проверить /health/ready, обе реплики
  backend в Prometheus и прекращение срабатывания alert.

## Диагностика производительности

- Трафик: rate(http_requests_total[5m])
- Ошибки: rate(http_requests_total{status_code=~"5.."}[5m])
- p95: histogram_quantile(0.95,
  sum by (le) (rate(http_request_duration_seconds_bucket[5m])))
- Доступность реплик: up{job="backend"}
- Готовность приложения: app_readiness
- Поступления: inventory_receipts_created_total
- Ресурсы: node_cpu_seconds_total,
  node_memory_MemAvailable_bytes, node_filesystem_avail_bytes

При расследовании фиксировать время, симптомы, гипотезу,
использованные метрики и журналы, действия, результат и
предложение по улучшению процесса.

## Безопасность

- Не записывать в логи пароли, токены, тела запросов и query string.
- Не публиковать /metrics через публичный Nginx.
- Пароль Grafana хранить вне Git:
  ~/.config/inventory-monitoring/grafana.env (режим 0600).
- Отключить стандартные access logs Uvicorn.
- Не копировать секреты и содержимое staging.env в отчёт.

## Подтверждённые результаты этапа 1

Проверка после перезапуска VM пользователем, подключение от inv_acc.
Стенд: /home/inv_acc/inventory-monitoring-stage1, отдельный Compose-проект
inventory-monitoring-apicheck и тестовая БД. Существующие Dev/staging-тома
не изменялись. Первоначальный пробный проект inventory-monitoring-devcheck
остановлен штатным make down; его том сохранён.

- Мониторинг Dev и приложение восстановлены штатными Compose up/make up.
  Обе backend-цели backend-dev healthy, up=1, app_readiness=1; node up=1.
  После переключения обратно на Dev активных alerts нет.
- Переключение Dev -> Production -> Dev после перезапуска VM прошло штатно.
  Для выбранного Production без подключённых целей подтверждён firing
  BackendUnavailable с environment=production. История Dev сохранена в томе;
  метки environment и выбор окружения панели разделяют данные.
  Реальный выпуск и откат приложения Production не выполнялись.
- Реальный API через Nginx: повторная команда ручной проверки дала
  0 -> 1 -> 1; успешный POST поступления 201 увеличил счётчик на 1,
  неуспешный POST с пустыми items 422 не изменил его.
- Все три манифеста локального registry сверены по SHA256 с исходными digest.
- Promtool check config/check rules прошли повторно. Шесть синтетических
  сценариев (здоровые реплики, отсутствие целей, одна реплика, scrape down,
  неготовая БД, недоступное невыбранное окружение) прошли повторно.
- Grafana provisioning: девять панелей, запрос каждой возвращает данные.
  CPU=6, RAM=5537943552 байт, корневая ФС=46715187200 байт совпали с VM.
  До перезапуска VM ресурсы были другими; старые значения не выдаются за текущие.
- Prometheus 9090 и Grafana 3000 доступны с клиентского компьютера: HTTP 200,
  Grafana database=ok. Оба сервиса слушают 0.0.0.0. Firewall не менялся;
  при его изменении нужно согласовать доверенные источники доступа.
- Четыре Docker-теста, три Compose-конфигурации, JSON dashboard и
  git diff --check прошли повторно. README/AGENTS/TASK не редактировались агентом.
- Повторные make quality и make container-check прошли (код 0).
  Отчёты quality: reports/20261118t205644z-16084/.
- pip-audit в тестовом образе из uv.lock: известных уязвимостей не найдено;
  локальный пакет inventory-accountment не проверяется по PyPI.
  В старом Windows-окружении отдельно найдены 17 записей уязвимостей
  certifi/filelock/msgpack; оно не полностью синхронизировано с lock.
- Локальный unit-only: 51 passed, один пропуск SIGTERM на Windows,
  покрытие 50,46% ниже 80%. Полный набор на VM ранее дал 80 passed,
  покрытие 84,98%, 160/160 уничтоженных мутантов. Исходная SSH-обёртка
  затем завершилась ошибкой exit; повторный make test завершился кодом 0:
  80 passed (39,91 с), покрытие 84,98%, уничтожены 160/160 мутантов.
  Отчёты: reports/20261118t205308z-5824/; журнал reports-stage1-recheck.log.

## Границы и остающиеся риски

Миграции и предметная модель не менялись. Критические изменения: корневой,
мониторинговый и staging Compose, существующие тесты метрик и Docker.
Перед слиянием нужны независимое одобрение и предусмотренные проверки.
Откат кода — возврат изменённых файлов к предыдущей совместимой ревизии;
тома БД, Prometheus и Grafana сохраняются. Старый Compose без сети не обеспечивает
мониторинг: для совместимого отката используйте текущую сетевую конфигурацию.
Не удаляйте inventory-observability при подключённых backend.

Ранее VM испытывала RCU stall/soft lockup нескольких CPU и процессов;
Docker сообщал об отсутствии exit event и zombie PID Prometheus.
После перезапуска пользователем восстановление и переключение проверены заново.
Причина системных зависаний не установлена; init и увеличение таймаута
не включены как неподтверждённые исправления. Отсутствие повторения при проверке
не доказывает устранение причины. Агент не перезапускал Docker daemon или VM.

Не выполнялись security/verify с полной Git-историей и Trivy, CI, PR,
выпуск Production, живой откат и этапы 2–3. Серверная копия передана без .git;
она не используется как доказательство полного security или релиза.
При пробном некорректном коде единицы API вернул 500
(PydanticSerializationError в обработчике валидации). Это наблюдение для этапа 2;
проверка предметной метрики выполнена с допустимым кодом KG.

## Этап 2: журналы и исправление валидации

Причина найденного HTTP 500: RequestValidationError.errors() содержал
ValueError в ctx. Обработчик пытался сериализовать его в JSON.
Теперь ответ 422 содержит только type/loc/msg, без input и ctx.
Необработанные ошибки преобразуются в 500 на границе HTTP middleware;
тип ошибки и request_id записываются безопасно, без текста исключения
и traceback Uvicorn. HTTP-событие записывается один раз, включая метрики.
Реальный уровень записи для 5xx — ERROR. SQL echo отключён даже при APP_DEBUG,
параметры SQL скрыты: пароли, сессии и тела не должны попадать в SQL-журнал.
В HTTP middleware оставлено локальное обоснованное исключение BLE001:
эта граница обязана обработать неизвестную ошибку без раскрытия traceback.
Конфигурации анализаторов и пороги не менялись; остальные проверки Ruff работают.

Регрессионный барьер — существующий backend/tests/unit/test_observability.py.
До исправления новые проверки дали 3 failed / 6 passed: сериализация ошибки,
повторное выбрасывание исключения с секретом, SQL echo при APP_DEBUG.
Проверяются успешные запросы, 404, 422, 500, обязательные поля HTTP-события,
корреляция с X-Request-ID, неизвестный и параметризованный URL, query string,
Authorization/Cookie, тело, недопустимый request_id и текст исключения.
Тестовая ошибка 500 не добавляет маршрут в штатное приложение.

Повторная диагностика от inv_acc на VM:

```bash
cd /home/inv_acc/inventory-monitoring-stage1
COMPOSE_PROJECT_NAME=inventory-monitoring-apicheck make status
curl -fsS http://127.0.0.1:8080/health/live
curl -fsS http://127.0.0.1:9090/api/v1/alerts
```

Ожидаются здоровые контейнеры, status=ok и пустой список alerts.
Для повторной проверки исправленного запроса (только тестовый Dev):

```bash
python3 - <<'PY'
import http.cookiejar, json, urllib.request, urllib.error
from pathlib import Path
op = urllib.request.build_opener(urllib.request.ProxyHandler({}),
    urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
base = 'http://127.0.0.1:8080/api/v1'
credentials = json.loads((Path.home()/'.config/inventory-monitoring/dev-api.json').read_text())
r = op.open(urllib.request.Request(base+'/auth/login', json.dumps(credentials).encode(),
    {'Content-Type':'application/json'}), timeout=10)
csrf = json.load(r)['csrf_token']
try:
    op.open(urllib.request.Request(base+'/units/', b'{"code":"INVALID"}',
        {'Content-Type':'application/json', 'X-CSRF-Token':csrf}), timeout=10)
except urllib.error.HTTPError as error:
    assert error.code == 422
    body = json.load(error)
    assert body['code'] == 'validation_error'
    assert all('ctx' not in x and 'input' not in x for x in body['details'])
    print(error.code, error.headers['X-Request-ID'], body['code'])
else:
    raise AssertionError('Ожидался HTTP 422')
PY
```

Ожидается 422, UUID и validation_error. По полученному UUID найдите запись
http_request следующей командой (подставьте UUID из ответа):

```bash
COMPOSE_PROJECT_NAME=inventory-monitoring-apicheck docker compose logs --since=5m backend | grep -F UUID_ИЗ_ОТВЕТА
```
Для регрессионной проверки всех исходов используйте штатные make test и make quality.
Восстановление кода: верните совместимую ревизию, выполните make build и make up
с COMPOSE_PROJECT_NAME=inventory-monitoring-apicheck; том и схема не меняются.
Учитывайте, что откат возвращает исправленные ошибки и риск утечки SQL-параметров.
Не очищайте таблицы и тома ради восстановления журналирования.

Фактические живые проверки этапа 2:

- Через Nginx/API подтверждены 200, 404 и исправленный 422, поля JSON и request_id;
  синтетический секрет не обнаружен в журналах обеих реплик backend.
- В одноразовом контейнере того же backend-образа настоящий Uvicorn обработал
  контролируемое исключение: ответ 500, безопасные события http_request и
  unexpected_http_error, без текста секрета и traceback. БД не использовалась.
- Контрольный синтетический query-маркер в журнале Nginx не обнаружен;
  конфигурация Nginx не менялась. Это ограниченная проверка, не гарантия
  секретности всех внутренних сообщений прокси при любых неисправностях.
- make quality прошёл, отчёты reports/20261118t221801z-169095/.
  pip-audit тестового образа из uv.lock: код 0, известных уязвимостей нет;
  локальный пакет inventory-accountment отсутствует в PyPI и не аудируется.

Это профилактический барьер для реально воспроизведённых дефектов,
но не завершение пункта 14 целиком: учебный инцидент и изменение процесса
по его результатам остаются в отложенном этапе 3. CI, PR и человеческая
приёмка не выполнялись. Критический файл этапа — существующий файл тестов.
Новых файлов, миграций, сервисов и стека сбора журналов не добавлено.

Итог автоматических проверок этапа 2: make test — код 0, 86 passed (38,79 с),
покрытие 84,98%, уничтожены 160/160 мутантов; штатная очистка завершена.
Отчёты: reports/20261118t221629z-164505/, журнал reports-stage2-test.log.
make quality, make container-check, четыре Docker-теста, три Compose-конфигурации,
JSON dashboard, promtool check config/check rules и git diff --check прошли.
Полный security/verify и Trivy не запускались: проверочная копия VM без .git
не подходит для штатной подготовки исходников и проверки полной истории;
на локальном компьютере Docker daemon недоступен. CI и релиз не выполнялись.
Проверка ссылок документации: используются существующие пути/команды;
команда ручной проверки 422 выполнена дословно и прошла.

## Этап 3: согласованный выпуск и учебный инцидент

Согласовано 19 ноября 2026: выпуск исправления HTTP 500 -> 422 и защиты
журналов из a396cee вместе с мониторингом 27e6387 через PR в dev.
Учебный инцидент — остановка только PostgreSQL inventory-monitoring-apicheck.
Новые исходные файлы не создаются. Данные и staging при инциденте не меняются.

### Исходное состояние выпуска

GitHub API: dev=9011cc9b6200b48e9e5275c106d7dcc76914440e, protected=false.
На момент начала последний CI run 44366873254 для этого SHA отменён;
предыдущий 44156770734 завершился failure. Эти прогоны не подтверждают выпуск.
Workflow запускает проверки только на dev/main; PR не запускает CI.
Publish и deploy выполняются только после push в dev и успешных needs.

Staging до выпуска: четыре running/healthy контейнера, /version по адресу
192.168.56.111:8081 вернул 68e29ad73022f1ce92cabd39a0574019e48293f4,
/health/ready — ok. Порт 8081 привязан к адресу VM, а не к loopback.
Образы (repository@sha256):

- inventory/backend: 86ae2be977ae6bf7853eb548a23fb450e4de9118ce270d3d3ecf270c334e3a81
- inventory/frontend: dd4a83f188cf48f1577bb06a5c84bf0f693995f9b896af711ed5331918ca58e4
- inventory/db: 6e9287c3a626921c4bd8ca3ad6e8c462018cb0673037c67d19a86d1730ef7de1

Registry всех ссылок — 192.168.56.111:5000.
Исходный профиль 09:16:21 UTC: GET /health/live через staging Nginx,
20 запросов, concurrency=1, пауза 0,2 с, ошибок=0,
p50=8,0635 мс, p95 (19-я из 20 отсортированных задержек)=22,89 мс.
После реального выпуска повторить тот же профиль; результатов после пока нет.

### Фактический инцидент и восстановление

БД Dev остановлена командой Compose stop db 09:08:54 UTC.
Журнал PostgreSQL подтверждает fast shutdown request и system is shut down
в 09:08:54.433/09:08:54.774 UTC. В 09:10:21 UTC обе backend-цели имели up=1,
но app_readiness=0; BackendUnavailable firing для обеих реплик,
activeAt=09:09:20.77759505 UTC. Поэтому успешный scrape не доказывает готовность БД.
Причина — недоступность PostgreSQL, а не отказ HTTP-сервера backend.

Compose start db и штатный make up восстановили приложение. PostgreSQL
ready to accept connections — 09:10:24.047 UTC. В 09:11:05 UTC обе
app_readiness=1, up=1, alerts пуст. Тома не удалялись и не восстанавливались из дампа.
Отдельно обнаружено: после reboot stdout backend не обновлялся, последние
HTTP-события были датированы предыдущим днём. После штатного Compose up
--force-recreate backend только в тестовом Dev свежие журналы подтверждены
в 09:16:20 UTC. Причина этой проблемы Docker/журналирования не установлена.
Не выдаём старые HTTP-журналы за свидетельство текущего инцидента;
причина подтверждена свежим lifecycle-журналом PostgreSQL и метриками.

После инцидента в существующий test_prometheus_metrics.py добавлен тест
реального обработчика SQL OperationalError: /metrics остаётся 200,
app_readiness падает до 0, /health/ready возвращает 503; после восстановления
соединения readiness возвращается к 1. Негативный контроль (ошибочная readiness,
всегда возвращающая True, только в памяти отдельного процесса) провалил этот тест.
Это новый проверенный профилактический барьер по наблюдавшемуся отказу.

### Проверки безопасности и реальные барьеры

Передача полной Git-истории в эту VM выполнена только после отдельного явного
разрешения пользователя. В Linux-копии нормализованы окончания строк CRLF -> LF
для штатных shell-команд, рабочий .env не копировался и не перезаписывался.
Полный make security действительно выполнен. Повторный результат:
gitleaks-source SUCCESS, gitleaks-history FINDINGS, код 1.
Отчёты reports/20261119t091518z-29509/security/.
История содержит две generic-api-key находки в тестовых синтетических маркерах:
коммиты efe9d944c8df0c4d0952c54e05ec3f087bc85c2a и
a396cee7fd2e116cb57a8e5287c425cd83f3adee, test_observability.py.
В текущих фикстурах маркеры теперь генерируются; проверка утечек сохранена.
История не переписывалась, исключения сканера и пороги не менялись.
До согласованного решения по историческим ложным срабатываниям security
остаётся блокирующим результатом, а не успешной проверкой.

CODEOWNERS и шаблон PR есть, но GitHub сообщает protected=false для dev.
Обязательное независимое review требуется правилами репозитория, однако
техническая блокировка слияния защитой dev сейчас не подтверждается.
Автор PR использует DevSecArs и не может сам дать независимое одобрение;
при совпадении автора и критического CODEOWNER нужно решение владельца процесса.
Автоматическая проверка named approval не подключена. Настройки защиты не менялись.
Настоящие автоматические барьеры доставки — needs publish/deploy, реальные
ошибки тестов/сканеров, проверки digest и версии. Они не заменяют защиту слияния:
при текущем workflow CI начинается только после попадания изменения в dev.

Слияние, выпуск и итоговое сравнение до/после пока не выполнялись.
Нельзя считать пункты 11–12 завершёнными по этому runbook или локальной сборке.

Проверки профилактического изменения: 15 затронутых unit-тестов прошли;
отрицательный контроль ошибочной readiness дал ожидаемый FAIL нового теста.
make quality — код 0, reports/20261119t091738z-34794/.
Полный make test завершился кодом 0: 87 passed (51,49 с), покрытие 84,98%,
уничтожены 160/160 мутантов, штатная очистка завершена.
Отчёты reports/20261119t091506z-28762/, журнал reports-stage3-test.log.

Ручное повторение согласованного инцидента только на тестовом Dev:

```bash
cd /home/inv_acc/inventory-monitoring-stage1
dev() { docker compose --project-name inventory-monitoring-apicheck -f docker-compose.yml "$@"; }
trap 'dev start db; COMPOSE_PROJECT_NAME=inventory-monitoring-apicheck make up' EXIT
dev stop db
sleep 90
curl -fsSG http://127.0.0.1:9090/api/v1/query --data-urlencode 'query=up{job="backend",environment="dev"}'
curl -fsSG http://127.0.0.1:9090/api/v1/query --data-urlencode 'query=app_readiness{environment="dev"}'
curl -fsS http://127.0.0.1:9090/api/v1/alerts
dev start db
COMPOSE_PROJECT_NAME=inventory-monitoring-apicheck make up
trap - EXIT
sleep 35
curl -fsS http://127.0.0.1:9090/api/v1/alerts
```

Ожидается: при отказе up=1, readiness=0 и firing для Dev; после запуска
БД readiness=1 и alerts пуст. Проверьте свежие события в журнале db
(received fast shutdown request / ready to accept connections).
Команды не выполняют down --volumes, миграцию или откат данных.

### Точечные исторические исключения для review PR #13

По явной команде пользователя подготовлены исключения только двух
исторических синтетических маркеров. Они проверяются в security_policy.py
только для отдельного режима gitleaks-history. Должны совпасть полный
fingerprint, commit, File, RuleID, StartLine и EndLine:

- a396cee7fd2e116cb57a8e5287c425cd83f3adee:backend/tests/unit/test_observability.py:generic-api-key:142
- efe9d944c8df0c4d0952c54e05ec3f087bc85c2a:backend/tests/unit/test_observability.py:generic-api-key:108

Сканер по-прежнему читает всю историю, его исходный JSON с обеими находками
сохраняется без удаления записей. Только классификация этих точных находок
получает отдельный статус SUCCESS_WITH_EXCEPTIONS, а не чистый SUCCESS.
Любая дополнительная находка блокирует проверку. На сканирование текущих
исходников исключения не распространяются. Ошибки/неполные отчёты сканера
остаются ERROR. Правила Gitleaks, severity Trivy и пороги не менялись.

Проверены пять unit-тестов политики, тест изоляции workspace, shell-тест
сбоя Docker и полный поведенческий shell-набор. В частности, точная находка
допускается только в истории, тот же отчёт в исходниках даёт FINDINGS;
изменение любого поля/добавление новой находки/ошибка сканера блокируют результат.
Полный make security: код 0, gitleaks-history SUCCESS_WITH_EXCEPTIONS,
gitleaks-source SUCCESS; исходный отчёт сохранён в
reports/20261119t093439z-81023/security/.

Критические изменения этого дополнения: scripts/security.sh,
scripts/security_policy.py, tests/docker/test_security_policy.py и
существующий tests/docker/test_security_behavior.sh. Они требуют review.
Условие сохранения исключений — неизменность этих двух коммитов/мест и
подтверждённая синтетическая природа; расширять исключения на файл, правило,
другие коммиты или текущие исходники нельзя. Откат — возврат этих файлов:
исторические находки снова заблокируют make security, данные не затрагиваются.

PR: https://github.com/DevSecArs/InventoryAccountment/pull/13 (draft).
Пользователь сообщил, что выполнит разрешение PR самостоятельно.
Агент не выполняет merge и не выдаёт самостоятельное слияние автора DevSecArs
за независимое GitHub Review. Независимое review пока не подтверждено.
Изменения защиты веток не выполнялись. После слияния нужно проверить реальный
CI, publication/deploy, SHA/digest и повторить исходный профиль нагрузки;
пункты 11–12 до этого остаются частично выполненными.

## Итог фактического выпуска 19 ноября 2026

Этот раздел фиксирует итог; прежние отметки об ожидании merge/CI/релиза
относятся к моментам подготовки PR и больше не описывают текущее состояние.

PR #13 слит пользователем в dev 2026-11-19 09:42:15 UTC:
https://github.com/DevSecArs/InventoryAccountment/pull/13
Merge SHA: af31e1abf4c2afe031610e25fb1f0f52be58c1f9.
GitHub Reviews при проверке после слияния — пустой список; независимое review
и человеческая приёмка не подтверждены. Защита веток агентом не менялась.

CI: https://github.com/DevSecArs/InventoryAccountment/actions/runs/44498856226
Итог completed/success. Все 12 jobs успешны: backend-тесты и мутации,
Ruff/форматирование/mypy, Bandit/Gitleaks/pip-audit, миграции на изолированной БД,
backup/restore на изолированной БД, контейнерная конфигурация, сборка,
три Trivy-сканирования, публикация и штатный staging deploy.
Журнал CI подтверждает 87 passed (33,34 с), покрытие 84,98%, 160/160 мутантов.
Gitleaks использует ровно два описанных выше исторических исключения.
Trivy backend: 6 MEDIUM, 1 LOW; Nginx и db — 0 находок в отчётах.
Это результаты при ignore-unfixed=true, а не гарантия отсутствия всех CVE.

Артефакт published-images-44498856226-1 содержит проверенный набор:
- backend: 192.168.56.111:5000/inventory/backend@sha256:043298fecfabb7af4fff258bb39766659d8a8789ad86b643bd6f21e32205825b
- frontend: 192.168.56.111:5000/inventory/frontend@sha256:9fa1b7e2dcc662354a7dfc8c2d75d370165c9a6f346d622555bcf7a0f3960fa0
- db: 192.168.56.111:5000/inventory/db@sha256:6e9287c3a626921c4bd8ca3ad6e8c462018cb0673037c67d19a86d1730ef7de1

Все три ссылки сверены с Config.Image/RepoDigests реально запущенных
контейнеров, SHA-тегами registry через SHA256 сырого манифеста и файлами
/opt/actions-runner/staging/releases/af31e1abf4c2afe031610e25fb1f0f52be58c1f9.env
и images.env. Читались только image-манифесты, не staging.env с паролями.
Запись выпуска создана штатным CI deploy, не вручную.

В Production работают nginx, db и две backend-реплики, все running/healthy.
Обе внутренние /version и ответ Nginx вернули полный merge SHA.
В серии из 20 запросов обе реплики обслуживали трафик: d71b5d18ad1d — 11,
cea0b2fa95bd — 9. Backend и frontend обновлены с прежних digest,
digest db sha256:6e9287c3a626921c4bd8ca3ad6e8c462018cb0673037c67d19a86d1730ef7de1 сохранился.

### Проверка рабочей схемы и первоначальная подготовка

После зелёного CI дополнительный alembic current не показал ревизии.
Read-only проверка установила: inventory_staging была полностью пустой,
таблиц public не было. Автоматический deploy проверяет процессы/версию
и /health/ready (SELECT 1), но сам не применяет миграции к рабочей БД.
Это реальный пробел автоматизации, не скрытый успешным статусом CI.

В рамках первоначального запуска выполнены существующие миграции именно
из выпущенного образа штатной командой:
```bash
docker exec inventory-staging-backend-1 /opt/app-root/src/.venv/bin/python -m alembic upgrade head
docker exec inventory-staging-backend-1 /opt/app-root/src/.venv/bin/python -m alembic current
```

Результат a5b7c9d1e004 (head). Созданы существующие девять таблиц, включая
alembic_version; новых миграций/изменений модели нет. Пользователи,
единицы, материалы, поставщики и поступления — по 0. Данные не очищались.
Учётная запись администратора не создавалась: первый администратор
регистрируется владельцем через интерфейс согласно README.
Полноценный вход и чтение справочников с пользовательской сессией
не проверялись; без сессии API защищённых разделов возвращает 401.
Первоначальный bootstrap схемы нельзя выдавать за автоматический шаг deploy.

### Сравнение до и после

Одинаковый клиентский профиль на VM: 20 GET /health/live через
192.168.56.111:8081, concurrency=1, пауза 0,2 с. p95 — 19-я отсортированная
задержка из 20. Выборка мала, фоновая нагрузка не фиксировалась;
это наблюдения, а не доказательство улучшения/ухудшения производительности.

| Показатель | До | После завершения подготовки схемы |
|---|---|---|
| /version | 68e29ad73022f1ce92cabd39a0574019e48293f4 | af31e1abf4c2afe031610e25fb1f0f52be58c1f9 |
| Состав и готовность | nginx + db + 2 backend, healthy | тот же состав, healthy |
| Ошибки health-серии | 0/20 | 0/20 |
| p50, мс | 8,0635 | 9.9920 |
| p95, мс | 22,89 | 49.6051 |
| Недопустимый login регистрации | HTTP 500 | HTTP 422, validation_error |
| Рабочая схема | таблиц public нет | a5b7c9d1e004 (head) |

Контрольный сценарий отклоняет запрос на валидации и не создаёт пользователя.
До: 09:44:29 UTC, request_id=342417e5-965e-4a61-b2bc-9dbf47c6127d, HTTP 500.
После: request_id=11554974-ba82-44f4-b597-a0f3daef1639, HTTP 422;
этот же id найден в свежем JSON http_request журнала Production,
timestamp=2026-11-19T10:16:49.765968+00:00. input/ctx в ответе отсутствуют.
Повтор после миграций также вернул 422.
Промежуточная серия сразу после deploy до bootstrap: p50=6,3712 мс,
p95=46,8851 мс, 0/20 ошибок. Она сохранена отдельно и не заменяет итоговую.
Итоговая серия: 2026-11-19T10:29:47.065640+00:00. p95 вырос относительно исходного замера;
причина этого изменения не установлена, SLO для него не задан.

До выпуска активным окружением Prometheus был Dev; production-метрики
за тот период не выдумываются. После выпуска выбран production:
две разные цели 172.24.0.6:8000 и 172.24.0.7:8000, up=1,
app_readiness=1 у обеих, node up=1, alerts пуст.
Снимок 2026-11-19T10:17:53.625270+00:00: сумма HTTP-запросов=127, 5xx=0,
histogram p95 за окно 5m=39,64 мс. Этот histogram включает служебные запросы
и не тождествен клиентскому профилю из 20 запросов.
Все девять панелей Grafana возвращают данные с environment=production.
Ресурсы VM: 6 CPU, RAM=5537943552 байт.
Тестовый Dev остановлен штатным make down, его тома сохранены.

Повторная внешняя проверка с клиентского компьютера: 8081 /version,
9090 /-/ready, 3000 /api/health — HTTP 200. Первая попытка 8081
завершилась таймаутом; повтор прошёл. Firewall не менялся,
общая причина прежних системных зависаний VM не установлена.

### Ручная проверка итогового релиза

От inv_acc на VM:
```bash
docker ps --filter label=com.docker.compose.project=inventory-staging --format '{{.Names}} {{.Status}}'
curl -fsS http://192.168.56.111:8081/version
curl -fsS http://192.168.56.111:8081/health/ready
for replica in 1 2; do
  docker exec "inventory-staging-backend-$replica" /opt/app-root/src/.venv/bin/python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8000/version',timeout=5).read().decode())"
done
curl -fsSG http://192.168.56.111:9090/api/v1/query --data-urlencode 'query=up{job="backend",environment="production"}'
curl -fsSG http://192.168.56.111:9090/api/v1/query --data-urlencode 'query=app_readiness{environment="production"}'
curl -fsS http://192.168.56.111:9090/api/v1/alerts
docker exec inventory-staging-backend-1 /opt/app-root/src/.venv/bin/python -m alembic current
```

Ожидаются четыре healthy-контейнера, SHA af31e1abf4c2afe031610e25fb1f0f52be58c1f9
во всех трёх ответах версии, готовность ok, две up=1/readiness=1,
alerts пуст, Alembic a5b7c9d1e004 (head).
Grafana: http://192.168.56.111:3000/d/inventory-observability?var-environment=production

Выпуск и согласованный ранее инцидент выполнены фактически; тестовый барьер
SQL OperationalError вошёл в этот релиз и прошёл CI. Рабочий откат на прежний
релиз и человеческая приёмка не проводились. Для следующего первого запуска
нужно учесть ручное применение существующих миграций; проверки версии и
SELECT 1 не доказывают готовность схемы. Внешняя защита dev и независимое
review остаются организационными пробелами, а не включёнными гарантиями.

Дополнительный ручной запрос исправленной функции без записи пользователя:
```bash
python3 -c 'import json,secrets; print(json.dumps({"login":"bad login","password":secrets.token_hex(12),"full_name":"Проверка валидации"}))' |
  curl -sS -H 'Content-Type: application/json' --data-binary @- -w '\nHTTP %{http_code}\n' http://192.168.56.111:8081/api/v1/auth/register
```
Ожидается validation_error, HTTP 422 и UUID request_id; пользователя запрос не создаёт.
