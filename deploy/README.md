# Деплой content-factory

Прод-контур — Linux 1 (`193.3.168.35`): Docker Compose поднимает API и
Prefect-воркер, том `app_data` живёт на хосте, партнёр забирает готовые файлы
по SFTP или через веб-страницу `content.slaid098.dev`, конфиг и список
запросов уходят в ночной бэкап. Prefect 3 работает на Linux 2
(`https://prefect.slaid098.dev/api`).

Проект лежит в `/root/dockers/content-factory`, как остальные compose-проекты
Linux 1. Корень принадлежит root, поэтому деплой-скрипт запускается через
`sudo`, а пользователь `deploy` не входит в группу `docker`.

## 1. Требования

- Docker Engine 24+ и Docker Compose 2.24+ (`env_file.required`,
  `host-gateway`). На Linux 1 Docker поставлен из snap: compose не задаёт
  `security_opt` с запретом повышения привилегий, иначе AppArmor snapd
  запрещает контейнерам `exec` (snapd LP#1908448). `cap_drop: ALL` и
  loopback-порт остаются.
- Prefect 3.6.x на Linux 2, доступный воркеру. Клиент в образе закреплён
  `prefect>=3.6,<3.7`, чтобы совпадать с сервером 3.6.22.
- BitBrowser и MCP-сервер, доступные из контейнера.
- OpenSSH 9.0+ на хосте: нужны `sftp-server -P`/`-p` и запрос `copy-data`.
  Проверка: `ssh -V` и `sftp-server -Q requests` (на Debian/Ubuntu бинарник
  лежит в `/usr/lib/openssh/sftp-server`).
- `sudo`, `git`, `curl`; на Linux 1 — пользователь `deploy` с ключом и
  sudoers-правилом на деплой-скрипт.
- Право `packages: write` у workflow: образ публикуется в GHCR.

Сеть Compose зафиксирована в `compose.yaml`: `172.28.0.0/24`, шлюз
`172.28.0.1`. Сервисы на хосте должны слушать этот адрес, а не `0.0.0.0`:
из контейнера `host.docker.internal` указывает именно на шлюз. Если подсеть
занята, поменяйте её в `compose.yaml` и адреса в этом runbook.

## 2. Контур CI/CD

`.github/workflows/ci.yml` состоит из четырёх job'ов:

| Job | Когда | Что делает |
|---|---|---|
| `ci` | push и PR в `main`, по расписанию и `workflow_dispatch` | `ruff check`, `ruff format --check`, `mypy`, `pytest` |
| `build-push` | после `ci`, только по расписанию или `workflow_dispatch` из `main` | собирает образ с SHA и временем сборки и пушит `latest` и `sha-<7>` |
| `deploy` | после `build-push` | заходит по SSH на Linux 1 и запускает `/usr/local/sbin/content-factory-deploy <full-sha>` |
| `release` | после успешного `deploy` | читает фактический SHA через `/api/version`, ставит тег `release-YYYY.MM.DD-<short-sha>` и публикует GitHub Release |

Push в `main` больше не запускает сборку и деплой: код попадает на прод
ночным запуском по расписанию или ручным `workflow_dispatch` из `main`.
Красный `ci` останавливает цепочку: `build-push` объявлен с `needs: ci`,
`deploy` — с `needs: build-push`, `release` — с `needs: deploy`.

Образ: `ghcr.io/slaid098/content-factory`. Теги:

- `latest` — образ из последнего зелёного `main`;
- `sha-<7>` — первые 7 символов `github.sha`, иммутабельный тег для отката.

`deploy` использует `concurrency: group: deploy-production` с
`cancel-in-progress: false`: одновременные запуски выполняются по очереди,
текущий деплой не обрывается.

`release` пропускается, если `deploy` пропустил устаревший SHA или упал.
Тег ставится на фактический SHA с прод-хоста, а не на `github.sha`; notes
содержат только заголовки PR и ссылки. Повторный деплой того же SHA не
создаёт второй Release.

Секретов в репозитории нет. Workflow получает их из GitHub Secrets:

| Секрет | Значение |
|---|---|
| `DEPLOY_HOST` | `193.3.168.35` |
| `DEPLOY_PORT` | `22` |
| `DEPLOY_USER` | `deploy` |
| `DEPLOY_SSH_KEY` | приватный ключ `deploy` целиком, без пароля |
| `DEPLOY_KNOWN_HOSTS` | вывод `ssh-keyscan` для Linux 1 |

Если секреты не заданы, `deploy` падает на шаге `Check deploy secrets` с
перечислением отсутствующих имён. `build-push` от этого не страдает: он
выполняется раньше и не использует `DEPLOY_*`.

В GitHub → Settings → Actions → General → Workflow permissions должно быть
разрешено `Read and write permissions` (или явный доступ к пакетам). При
read-only настройке `GITHUB_TOKEN` не сможет запушить образ в GHCR, даже
если в workflow указано `packages: write`.

Ветку `main` держите под branch protection: деплой-скрипт выполняет от root
код из этого коммита, поэтому в неё не должно попадать ничего в обход
зелёного `ci`.

## 3. Пользователи, ключи и sudoers

### 3.1 Пользователи и ключи

На Linux 1:

```bash
sudo useradd --system --user-group --create-home --shell /bin/bash \
  --home-dir /home/deploy deploy
sudo install -d -m 700 -o deploy -g deploy /home/deploy/.ssh
```

На рабочей машине создайте отдельную пару для GitHub Actions:

```bash
ssh-keygen -t ed25519 -C "github-actions content-factory" \
  -N "" -f content-factory-deploy
ssh-keyscan -p 22 193.3.168.35 > content-factory-known-hosts
```

Публичный ключ установите на Linux 1 с ограничениями `restrict` (запрещает
PTY и пересылки, но оставляет выполнение команды):

```bash
{ printf 'restrict '; cat content-factory-deploy.pub; } | \
  sudo install -m 600 -o deploy -g deploy /dev/stdin \
  /home/deploy/.ssh/authorized_keys
```

Приватный ключ и `known_hosts` попадут только в GitHub Secrets (см. §3.3).
Не коммитьте их и не копируйте в `/root/dockers/content-factory`.

Для SFTP нужен отдельный системный пользователь `content-partner`, которому
принадлежит `app_data/content/ru`. Создайте его и положите публичный ключ
партнёра:

```bash
sudo groupadd --system content-partner
sudo useradd --system --gid content-partner \
  --home-dir /var/lib/content-partner --shell /usr/sbin/nologin content-partner
sudo install -d -m 700 -o content-partner -g content-partner /var/lib/content-partner
sudo install -d -m 700 -o content-partner -g content-partner /var/lib/content-partner/.ssh
sudo install -m 600 -o content-partner -g content-partner \
  partner-key.pub /var/lib/content-partner/.ssh/authorized_keys
```

Ключ можно дополнительно ограничить префиксом `restrict` в `authorized_keys`:
он запрещает PTY и пересылки на уровне ключа. Не путайте `content-partner` с
пользователем `deploy`: первый читает готовые файлы по SFTP, второй только
запускает деплой через sudo.

### 3.2 sudoers

Пользователь `deploy` не входит в группу `docker` и не имеет доступа к
каталогу `/root`. Единственное повышение прав — один скрипт:

```bash
sudo tee /etc/sudoers.d/content-factory-deploy >/dev/null <<'EOF'
deploy ALL=(root) NOPASSWD: /usr/local/sbin/content-factory-deploy
EOF
sudo chmod 0440 /etc/sudoers.d/content-factory-deploy
sudo visudo -c
```

Правило без аргументов разрешает любые аргументы команды, поэтому скрипт сам
проверяет, что аргумент — 40-символьный SHA в нижнем регистре, и до этой
проверки ничего не меняет. Скрипт также требует `EUID=0`, так что прямой
запуск от `deploy` ничего не делает.

Проверка правила:

```bash
sudo -u deploy sudo -n -l /usr/local/sbin/content-factory-deploy
```

### 3.3 Секреты GitHub

С рабочей машины, где авторизован `gh` с правами администратора репозитория:

```bash
gh secret set DEPLOY_HOST --body "193.3.168.35"
gh secret set DEPLOY_PORT --body "22"
gh secret set DEPLOY_USER --body "deploy"
gh secret set DEPLOY_SSH_KEY < content-factory-deploy
gh secret set DEPLOY_KNOWN_HOSTS < content-factory-known-hosts
gh secret list
```

`DEPLOY_SSH_KEY` — приватный ключ, `DEPLOY_KNOWN_HOSTS` — файл из
`ssh-keyscan`. Оба значения передаются только через Secrets и не печатаются
в логах workflow.

## 4. Клон и каталоги

Клонируйте репозиторий от root: деплой-скрипт делает `git fetch` и
`git reset --hard`, поэтому рабочая копия должна быть root-овой.

```bash
sudo install -d -m 0755 /root/dockers
sudo git clone https://github.com/slaid098/content-factory.git \
  /root/dockers/content-factory
sudo chown -R root:root /root/dockers/content-factory
```

Если репозиторий приватный, настройте для root read-доступ (deploy key или
credential helper) до первого `git fetch`. Ключ не храните в репозитории.

### 4.1 Каталоги chroot

sshd требует, чтобы **каждый** компонент пути `ChrootDirectory` принадлежал
root и не был доступен на запись группе и остальным. `/root` имеет режим
`0700` — для chroot это допустимо, sshd заходит в путь от root. Корень
репозитория, `app_data` и `app_data/content` — `root:root 0755`:

```bash
sudo chown root:root /root/dockers/content-factory
sudo chmod 0755 /root/dockers/content-factory
sudo install -d -o root -g root -m 0755 \
  /root/dockers/content-factory/app_data \
  /root/dockers/content-factory/app_data/content
namei -l /root/dockers/content-factory/app_data/content
```

Последняя команда должна показать `root root` на всех компонентах и
отсутствие права записи для group/other. `/root` при этом остаётся
`drwx------`.

`app_data/config`, `app_data/db`, `app_data/queries`, `app_data/archive`,
`app_data/generated`, `app_data/preview`, `app_data/incidents`,
`app_data/suppliers`, `app_data/uniq` и `app_data/uniq-shadow` принадлежат
`10001` (пользователь `app` в контейнере) и закрыты от остальных (`0750`);
это делает одноразовый сервис `init` при каждом `docker compose up`.
`archive` лежит вне SFTP-chroot `content/` и партнёру не виден. `suppliers` —
рабочие файлы поставщика TikTok, `incidents` — журнал дрейфа и сбоев.
`uniq` — выход canary-шага, `uniq-shadow` — ручных теневых прогонов; оба вне
выдачи.

### 4.2 Каталоги языков

Приложение не может писать в root-овый `content`, поэтому каталоги активных
языков создаются заранее. Поставщик пишет в `content/general/<язык>`, а
финалы генератора — в `content/<ниша>/<язык>`:

```bash
sudo install -d -o 10001 -g content-partner -m 2770 \
  /root/dockers/content-factory/app_data/content/general/ru \
  /root/dockers/content-factory/app_data/content/dating/ru
```

`setgid` (`2770`) заставляет новые файлы наследовать группу
`content-partner`, поэтому партнёр читает их. Файлы поставщик создаёт с umask
`022`, то есть `0644`: группа получает только чтение. Не делайте файлы
group-writable: `-P write` запрещает SFTP-запрос `write`, но `open` с
`O_TRUNC` остаётся доступен, и такой файл можно обнулить. Проверка:

```bash
sudo find /root/dockers/content-factory/app_data/content -perm /022 -print
```

Вывод должен быть пустым.

Если включаете ещё язык, создайте для него такой же каталог в
`content/general` и в нише генератора, затем добавьте язык в `config.yaml`.
Выключенные языки каталогов не получают и партнёру не видны.

## 5. Переменные окружения

Compose читает `.env` из корня проекта: значения подставляются в
`compose.yaml`, а сервис `worker` получает файл целиком через `env_file`.
Поэтому тонкие настройки `SUPPLIER_*` можно менять в `.env`, не редактируя
compose. Каталог принадлежит root, поэтому `.env` создаём от root с правами
`0600`:

```bash
# install выполняйте только при первом создании: существующий .env не
# перезаписывайте, иначе потеряете ключи и настройки.
sudo install -m 600 -o root -g root /dev/null \
  /root/dockers/content-factory/.env
sudo tee /root/dockers/content-factory/.env >/dev/null <<'EOF'
PREFECT_API_URL=https://prefect.slaid098.dev/api
PREFECT_API_KEY=
TELEGRAM_BOT_TOKEN=
TELEGRAM_CHAT_ID=
SUPPLIER_MCP_URL=http://host.docker.internal:8765
SUPPLIER_BITBROWSER_URL=http://host.docker.internal:54529
# id профиля BitBrowser обязателен
SUPPLIER_PROFILE_ID=
SUPPLIER_PROXY=
# Bearer-токен выдачи контента; пустое значение выключает endpoint (503).
CONTENT_FACTORY_DELIVERY_TOKEN=
CONTENT_FACTORY_DELIVERY_RETENTION_HOURS=24
# DSN PostgreSQL; пусто — SQLite app_data/db/db.sqlite3 (поведение по умолчанию).
CONTENT_FACTORY_DATABASE_URL=
# Генератор дейтинг-роликов (flow generate_batch). OPENAI_API_KEY и
# OPENAI_BASE_URL — общие ключ и адрес LLM для названий и генератора;
# VAST_API_TOKEN — ключ Vast.ai с правом аренды.
OPENAI_API_KEY=
OPENAI_BASE_URL=https://ollama.com/v1
TITLES_MODEL=deepseek-v4.1-flash
VAST_API_TOKEN=
GENERATOR_MODEL=deepseek-v4.1-flash
GENERATOR_MAX_COST_PER_HOUR=
# Сколько серверов арендовать параллельно: первый ответивший на /system_stats
# остаётся, остальные уничтожаются. 1 — один сервер за раз (дефолт);
# больше 1 — только явная отладка пула.
GENERATOR_RENT_POOL_SIZE=1
# Сколько роликов отдавать одному серверу и сколько рабочих серверов
# поднимать максимум на одну партию профиля.
GENERATOR_VIDEOS_PER_SERVER=7
GENERATOR_MAX_SERVERS=4
# Как часто (сек) перепроверять рынок и добирать офферы в свободные слоты.
GENERATOR_OFFER_REFRESH_SECONDS=60
# Сколько секунд задание может не отдавать результат, прежде чем сервер
# считается зависшим и гасится (>= 300).
GENERATOR_COMFY_JOB_TIMEOUT=1800
# Как часто (сек) проверять /system_stats во время генерации (>= 10).
GENERATOR_COMFY_HEALTH_INTERVAL=60
# Проверка кадров Clef до плашки: сначала один запрос на синтетическом кадре
# до аренды, затем 12 кадров каждого исходника. Выключение возвращает прежнее
# поведение без проверки.
GENERATOR_SAFETY_ENABLED=true
GENERATOR_SAFETY_FRAMES=12
GENERATOR_SAFETY_THRESHOLD=0.5
GENERATOR_SAFETY_NUDE_THRESHOLD=0.3
GENERATOR_SAFETY_FRAME_ATTEMPTS=2
GENERATOR_CLEF_MODEL=clef
# Host source движка уникализации; монтируется в /opt/video-uniq-engine:ro.
# Пусто — /opt/video-uniq-engine. На linux1 /opt недоступен Docker как bind
# source, поэтому движок лежит в /root.
GENERATOR_UNIQ_ENGINE_HOST_DIR=/root/dockers/video-uniq-engine
EOF
```

| Переменная | Обязательно | По умолчанию | Назначение |
|---|---|---|---|
| `PREFECT_API_URL` | да | `http://host.docker.internal:4200/api` | API Prefect 3 на Linux 2 |
| `PREFECT_API_KEY` | для защищённого API | — | ключ API Prefect |
| `TELEGRAM_BOT_TOKEN` | нет | — | токен бота для алертов; без него алерты выключены |
| `TELEGRAM_CHAT_ID` | нет | — | чат алертов |
| `SUPPLIER_MCP_URL` | да | `http://host.docker.internal:8765` | MCP-сервер BitBrowser |
| `SUPPLIER_BITBROWSER_URL` | да | `http://host.docker.internal:54529` | API BitBrowser |
| `SUPPLIER_PROFILE_ID` | да | — | профиль BitBrowser для TikTok |
| `SUPPLIER_PROXY` | нет | — | прокси движка: `http://`, `https://`, `socks5://`, `socks5h://` |
| `CONTENT_FACTORY_DELIVERY_TOKEN` | нет | — | Bearer-токен `POST /api/v1/content/deliveries`; пусто — выдача выключена |
| `CONTENT_FACTORY_DELIVERY_RETENTION_HOURS` | нет | `24` | TTL zip-архивов выдачи, часов (≥ 1) |
| `CONTENT_FACTORY_DATABASE_URL` | нет | — | DSN PostgreSQL `postgresql://user:password@host:port/db`; пусто — SQLite |
| `OPENAI_API_KEY` | для названий и генерации | — | общий ключ OpenAI-совместимого API; пусто — flow `titles` выключен |
| `OPENAI_BASE_URL` | нет | `https://ollama.com/v1` | общий адрес API без завершающего `/` |
| `TITLES_MODEL` | нет | `deepseek-v4.1-flash` | модель названий |
| `VAST_API_TOKEN` | для генерации | — | ключ Vast.ai с правом аренды серверов |
| `GENERATOR_MODEL` | нет | `deepseek-v4.1-flash` | имя модели для текстов роликов |
| `GENERATOR_MAX_COST_PER_HOUR` | нет | — | глобальный потолок цены сервера, $/час; пусто — только `profile.max_cost` |
| `GENERATOR_RENT_POOL_SIZE` | нет | `1` | сколько серверов арендовать параллельно (1–8); первый готовый остаётся, остальные уничтожаются |
| `GENERATOR_VIDEOS_PER_SERVER` | нет | `7` | сколько роликов отдавать одному серверу (1–100); число серверов — `ceil(count / значение)`, но не больше `GENERATOR_MAX_SERVERS` |
| `GENERATOR_MAX_SERVERS` | нет | `4` | потолок рабочих серверов на партию одного профиля (1–10) |
| `GENERATOR_OFFER_REFRESH_SECONDS` | нет | `60` | как часто пул перепроверяет рынок и добирает новые офферы в свободные слоты, секунд (10–600) |
| `GENERATOR_COMFY_JOB_TIMEOUT` | нет | `1800` | сколько секунд задание может не отдавать результат, прежде чем сервер считается зависшим (≥ 300) |
| `GENERATOR_COMFY_HEALTH_INTERVAL` | нет | `60` | как часто во время генерации проверять `/system_stats`, секунд (≥ 10) |
| `GENERATOR_SERVER_READY_TIMEOUT` | нет | `3600` | сколько секунд ждать ComfyUI у каждого арендованного сервера, от момента аренды (≥ 60) |
| `GENERATOR_STALE_INSTANCE_HOURS` | нет | `3` | инстансы генератора старше этого возраста, часов, гасятся перед новой арендой (≥ 1) |
| `GENERATOR_SAFETY_ENABLED` | нет | `true` | проверять исходники Clef до плашки и не арендовать сервер, если preflight не прошёл |
| `GENERATOR_SAFETY_FRAMES` | нет | `12` | сколько кадров каждого исходника проверять, включая последний (3–24) |
| `GENERATOR_SAFETY_THRESHOLD` | нет | `0.5` | порог вопросов `back`, `short_skirt`, `cleavage`, `all_skin` |
| `GENERATOR_SAFETY_NUDE_THRESHOLD` | нет | `0.3` | порог вопроса `nude` |
| `GENERATOR_SAFETY_FRAME_ATTEMPTS` | нет | `2` | сколько раз генерировать ролик при браке кадров (1–3); затем слот `failed` |
| `GENERATOR_CLEF_MODEL` | нет | `clef` | имя модели Clef в `/systemone` |
| `GENERATOR_UNIQ_EXECUTABLE` | нет | `/opt/video-uniq-engine/current/venv/bin/video-uniq-engine` | абсолютный путь к внешнему движку уникализации в воркере |
| `GENERATOR_UNIQ_WORK_DIR` | нет | `/app/app_data/uniq/work` | рабочий каталог движка; `GENERATOR_UNIQ_CWD` не задаётся, чтобы движок работал в каталоге попытки |
| `GENERATOR_UNIQ_ENGINE_HOST_DIR` | нет | `/opt/video-uniq-engine` | абсолютный host path движка для read-only монтирования в `/opt/video-uniq-engine`; пусто — дефолт; приложение переменную не читает |
| `CONTENT_FACTORY_LOG_LEVEL` | нет | `INFO` | уровень loguru в API и воркере |

Пул аренды держит до `GENERATOR_RENT_POOL_SIZE` оплачиваемых инстансов, пока
ни один не ответит `/system_stats`; затем все проигравшие уничтожаются с
проверкой по списку аккаунта. Пока пул ждёт, он раз в
`GENERATOR_OFFER_REFRESH_SECONDS` повторяет поиск и занимает освободившиеся
слоты новыми офферами, не арендуя сверх размера пула.
`GENERATOR_RENT_POOL_SIZE=1` возвращает прежний последовательный перебор.
Каждый арендованный сервер получает полный `GENERATOR_SERVER_READY_TIMEOUT`
от момента аренды — общего дедлайна гонки нет. Оставьте на сервере дефолт
`GENERATOR_SERVER_READY_TIMEOUT=3600`: тяжёлый образ может скачиваться
дольше 15 минут, а поздний оффер не должен терять свой час. Если в `.env`
осталось прежнее `GENERATOR_SERVER_READY_TIMEOUT=900`, замените его на
`3600` или удалите строку и перезапустите worker: значение читается только
при старте процесса.

Худший случай: общего дедлайна пула нет — это осознанное решение. При
`GENERATOR_RENT_POOL_SIZE=3` и живом рынке проход может занять несколько
часов и стоить несколько server-hours: каждый оффер ждёт свой час, а
координатор добирает замену, пока Vast отдаёт офферы.
`GENERATOR_MAX_COST_PER_HOUR` ограничивает ставку за час, а не суммарную
стоимость партии.

Партия профиля делится между рабочими серверами:
`servers = min(GENERATOR_MAX_SERVERS, ceil(count / GENERATOR_VIDEOS_PER_SERVER))`.
При `servers = 1` путь прежний: один сервер, один `run_jobs` на всю партию.
Иначе план делится на `servers` непрерывных кусков по порядку, и каждый
сервер получает свой кусок целиком. Аренда сериализована: пока один сервер
поднимается, в гонке не больше `GENERATOR_RENT_POOL_SIZE` кандидатов; готовый
сервер сразу забирает свой кусок, а следующий арендуется, пока он генерирует.
Поэтому одновременно оплачиваемых инстансов не больше
`GENERATOR_MAX_SERVERS + GENERATOR_RENT_POOL_SIZE - 1`, а стоимость партии
растёт кратно числу рабочих серверов.

Падение куска не отменяет партию: ролики этого куска получают `failed` с
причиной, остальные куски продолжаются. Повтор упавшего куска на другом
сервере не делается. Все инстансы уничтожаются до текста, сборки и возврата из flow,
включая путь с ошибкой. `run.json` сохраняет схему и порядок `seq`; в
поле `server` пишется первый готовый сервер, а каждый сервер виден в логах по
`contract_id`, `gpu`, числу роликов и итогу.

Во время генерации воркер раз в `GENERATOR_COMFY_HEALTH_INTERVAL` проверяет
`/system_stats`; три ошибки подряд считают сервер мёртвым. Задание без
результата `GENERATOR_COMFY_JOB_TIMEOUT` секунд тоже считается потерей
сервера. В обоих случаях партия завершается `failed`, сервер уничтожается с
проверкой, а оставшиеся ролики получают `failed` с текстом ошибки; задание не
повторяется на том же сервере. Обычные сбои — HTTP 5xx при скачивании, пустой
файл, ошибка графа от `/prompt` — по-прежнему ретраятся.

При `GENERATOR_SAFETY_ENABLED=true` партия сначала делает один запрос Clef на
синтетическом кадре: если модель или ключ недоступны, сервер не арендуется.
Каждый скачанный исходник проверяется до плашки по
`GENERATOR_SAFETY_FRAMES` кадрам, последний — за 0,05 с до конца ролика. Брак
кадров перегенерируется на том же сервере с новым seed; после
`GENERATOR_SAFETY_FRAME_ATTEMPTS` попыток слот получает `failed` с причиной в
`run.json`. Сетевые ошибки и 5xx Clef повторяются один раз и затем тоже
закрывают ролик как `failed`.

`IMAGE_TAG` в `.env` не задаётся: его экспортирует деплой-скрипт. Значение по
умолчанию — `latest` (`compose.yaml`). `CONTENT_FACTORY_DATA_DIR=/app/app_data`
жёстко задан в `compose.yaml`: это путь внутри контейнера, а на хосте ему
соответствует `./app_data`.

У `SUPPLIER_*` с таймингами и лимитами есть значения по умолчанию в коде.
Полный список:

<details>
<summary>Необязательные настройки поставщика</summary>

| Переменная | По умолчанию |
|---|---|
| `SUPPLIER_MAX_VIEWS` | `1000` |
| `SUPPLIER_MAX_FOLLOWERS` | `500` |
| `SUPPLIER_MIN_DURATION` | `5` |
| `SUPPLIER_MAX_VIDEO_DURATION` | `60` |
| `SUPPLIER_MIN_AGE_DAYS` | `5` |
| `SUPPLIER_MAX_VIDEOS_PER_AUTHOR` | `1` (допустимо только `1`) |
| `SUPPLIER_PAUSE_SCROLL_MIN` / `SUPPLIER_PAUSE_SCROLL_MAX` | `1.5` / `4.0` |
| `SUPPLIER_PAGE_SETTLE_MIN` / `SUPPLIER_PAGE_SETTLE_MAX` | `3.0` / `6.0` |
| `SUPPLIER_CAPTCHA_COOLDOWN_MIN` / `SUPPLIER_CAPTCHA_COOLDOWN_MAX` | `900` / `1800` |
| `SUPPLIER_PROBE_WORKERS` | `8` |
| `SUPPLIER_HEADLESS` | `false` |
| `SUPPLIER_MCP_TIMEOUT` | `90` |
| `SUPPLIER_CLOSE_PROFILE_AFTER_CRAWL` | `true` |

</details>

После первого деплоя пересоздайте воркер на том же образе, что API. Тег
берётся из `.deploy-image-tag`, который пишет деплой-скрипт:

```bash
cd /root/dockers/content-factory
sudo env IMAGE_TAG="$(sudo cat .deploy-image-tag)" docker compose pull worker
sudo env IMAGE_TAG="$(sudo cat .deploy-image-tag)" docker compose up -d worker
```

Без `IMAGE_TAG` compose подставит `latest` и может поднять не тот образ,
который задеплоен (а при отсутствии `latest` — собрать локальный из `build: .`).

### 5.1 Движок уникализации `video-uniq-engine`

Движок разрабатывается отдельно: он не коммитится в content-factory, не
копируется в Docker image и не собирается `deploy.sh`. Воркер монтирует
каталог движка с хоста в `/opt/video-uniq-engine` только для чтения, поэтому
обновление и откат движка не меняют код CF или БД. Host source задаёт
`GENERATOR_UNIQ_ENGINE_HOST_DIR` (по умолчанию `/opt/video-uniq-engine`),
container target и `:ro` не настраиваются:

```text
${GENERATOR_UNIQ_ENGINE_HOST_DIR:-/opt/video-uniq-engine}:/opt/video-uniq-engine:ro
```

На linux1 демон Docker видит `/opt` как read-only namespace и не может
использовать его как bind source, поэтому в production `.env` задаётся
`GENERATOR_UNIQ_ENGINE_HOST_DIR=/root/dockers/video-uniq-engine`. Путь должен
быть абсолютным, без `:` и пробелов; относительные пути не поддерживаются.
Пустое значение означает дефолт `/opt/video-uniq-engine`.

Релиз ставится в `$GENERATOR_UNIQ_ENGINE_HOST_DIR/releases/<version>/venv`, а
`current` — единственная ссылка, которую читает CF. Ссылка относительная,
поэтому перенос host path не меняет путь внутри контейнера:

```bash
ENGINE_HOST=/root/dockers/video-uniq-engine
sudo install -d -o root -g root -m 0755 "$ENGINE_HOST" "$ENGINE_HOST/releases"
# Распакуйте готовый артефакт релиза в releases/0.2.0 (venv уже внутри).
sudo chown -R root:root "$ENGINE_HOST/releases/0.2.0"
# Каталоги 0755, файлы 0644; исполняемые файлы venv восстанавливаются ниже.
sudo find "$ENGINE_HOST/releases/0.2.0" -type d -exec chmod 0755 {} +
sudo find "$ENGINE_HOST/releases/0.2.0" -type f -exec chmod 0644 {} +
sudo chmod 0755 "$ENGINE_HOST/releases/0.2.0/venv/bin/video-uniq-engine"
sudo find "$ENGINE_HOST/releases/0.2.0/venv/bin" \
  -maxdepth 1 -name 'python*' -exec chmod 0755 {} +
sudo ln -sfn releases/0.2.0 "$ENGINE_HOST/current"
namei -l "$ENGINE_HOST/current/venv/bin/video-uniq-engine"
```

`namei` должен показать `root root` на всех компонентах. UID `10001`
(пользователь `app` в воркере) читает и исполняет движок, но не пишет в
`/opt/video-uniq-engine` внутри контейнера; кэш и временные файлы движок
обязан держать в `GENERATOR_UNIQ_WORK_DIR` (`app_data/uniq/work`), а не рядом
с бинарником. Venv собран под container path `/opt/video-uniq-engine`:
shebang в `venv/bin` и относительный `current` от host path не зависят,
поэтому каталог хоста можно переносить без пересборки venv.

Задайте host path в `.env` (для linux1) — настройка хранится только на хосте
и в репозиторий не коммитится:

```bash
grep -q '^GENERATOR_UNIQ_ENGINE_HOST_DIR=' /root/dockers/content-factory/.env \
  || echo 'GENERATOR_UNIQ_ENGINE_HOST_DIR=/root/dockers/video-uniq-engine' \
    | sudo tee -a /root/dockers/content-factory/.env >/dev/null
```

Порядок: установить релиз, задать переменную, пересоздать воркер. Compose
подставляет host path при создании контейнера, а `env_file` читается при
старте, поэтому рестарта процесса недостаточно:

```bash
cd /root/dockers/content-factory
sudo docker compose up -d --force-recreate worker
```

Проверка внутри контейнера (UID и доступ к движку):

```bash
sudo docker compose exec -T worker id
sudo docker compose exec -T worker sh -c \
  'test -x /opt/video-uniq-engine/current/venv/bin/video-uniq-engine && echo executable'
sudo docker compose exec -T worker sh -c \
  'test ! -w /opt/video-uniq-engine && echo read-only'
sudo docker compose exec -T worker \
  /opt/video-uniq-engine/current/venv/bin/video-uniq-engine render --help
sudo docker compose exec -T worker \
  /opt/video-uniq-engine/current/venv/bin/video-uniq-engine profiles --json
sudo docker compose exec -T worker ffmpeg -version
sudo docker compose exec -T worker ffprobe -version
```

`render --help` должен показать `--input`, `--output`, `--profile`,
`--copy-index`, `--attempt` и `--result`; `profiles --json` должен содержать
`id`, равный `engine_profile` профиля (для `uniq/shorts_ru` это
`uniq/segment-speed-v1`). Если артефакт собран на другом дистрибутиве,
проверьте импорты и `ldd` внутри воркера и добавьте недостающие системные
библиотеки в `docker/prod/Dockerfile`; сам движок в образ не добавляется.
Если каталога движка нет, uniq падает runtime-ошибкой: compose не ослабляет
`:ro` и не подставляет другой container path.

Обновление и откат — переключение `current` на другой релиз в host каталоге:

```bash
ENGINE_HOST=/root/dockers/video-uniq-engine
sudo ln -sfn releases/0.2.1 "$ENGINE_HOST/current"
sudo docker compose up -d --force-recreate worker
# откат
sudo ln -sfn releases/0.2.0 "$ENGINE_HOST/current"
sudo docker compose up -d --force-recreate worker
```

Откат образа на коммит до этой правки возвращает жёсткий host path
`/opt/video-uniq-engine`: на linux1 uniq в таком образе не запустится, пока
движок не появится в `/opt` или пока не вернёте образ с поддержкой
`GENERATOR_UNIQ_ENGINE_HOST_DIR`.

## 6. sshd

Создайте `/etc/ssh/sshd_config.d/60-content-partner.conf`:

```sshconfig
Match User content-partner
    ChrootDirectory /root/dockers/content-factory/app_data/content
    ForceCommand internal-sftp -d / -P write,setstat,fsetstat,mkdir,rmdir,rename,posix-rename,symlink,hardlink,lsetstat,fsync,copy-data,users-groups-by-id,expand-path,home-directory
    DisableForwarding yes
    AuthenticationMethods publickey
    KbdInteractiveAuthentication no
    PasswordAuthentication no
    PermitTTY no
    PermitTunnel no
    X11Forwarding no

Match all
```

`-d /` задаёт стартовый каталог внутри chroot: домашний каталог пользователя
`/var/lib/content-partner` находится снаружи. `-P` запрещает изменяющие
запросы, включая `write` и `copy-data`; `open` и `remove` остаются
разрешёнными — иначе не работают чтение и удаление.

`Match all` обязателен: файл подключается через `Include` в начале
`sshd_config`, и без него все последующие глобальные директивы попали бы в
блок партнёра. `DisableForwarding` закрывает TCP- и Unix-socket forwarding;
`AuthenticationMethods publickey` не даёт включиться keyboard-interactive.

Drop-in опирается на глобальную строку `Subsystem sftp ...` в основном
`sshd_config` (в Debian/Ubuntu она есть). В минимальном образе её нужно
добавить.

Проверьте оба прохода и перезагрузите:

```bash
sudo sshd -t
sudo sshd -T -C user=content-partner,host=localhost,addr=127.0.0.1 \
  | grep -E 'chrootdirectory|forcecommand|disableforwarding|permittty'
sudo systemctl reload ssh    # на Debian/Ubuntu; на других системах — sshd
```

### 6.1 Проверка

```bash
sftp content-partner@<host>
sftp> ls                 # виден ru/
sftp> get ru/<sha256>.mp4
sftp> rm ru/<sha256>.mp4  # удаление проходит
sftp> put /etc/hostname ru/test.mp4  # ошибка: write запрещён
```

`put` может создать пустой файл (`open` с `O_CREAT` разрешён), но данные не
запишутся; удалите его через `rm`. После проверки убедитесь, что в `ru/` не
осталось файлов нулевого размера.

OpenSSH не различает «создать» и «удалить» на уровне POSIX: и то и другое
требует write на каталог. Поэтому запись запрещена списком `-P`: сервер
отклоняет `write`, `setstat`, `rename`, `mkdir` и остальные изменяющие
запросы. Существующие `*.mp4` при этом не обнуляются: они принадлежат `app`
и не доступны партнёру на запись.

## 7. GHCR

Workflow пушит образ в `ghcr.io/slaid098/content-factory` от
`GITHUB_TOKEN` с правом `packages: write`; отдельный PAT для CI не нужен.

Пакет GHCR по умолчанию приватный. Тогда `docker compose pull` на Linux 1
падает с `unauthorized`. Два варианта:

1. **Публичный пакет.** GitHub → Packages → `content-factory` → Package
   settings → Change visibility → Public. Образ содержит код и зависимости,
   но не `.env` и не `app_data`; перед сменой видимости убедитесь, что в
   слоях нет секретов.
2. **Приватный пакет и read-токен.** Создайте PAT с единственным правом
   `read:packages` и залогиньтесь от root на Linux 1:

   ```bash
   sudo docker login ghcr.io -u slaid098
   # токен вводится в приглашении, в git и .env он не попадает
   ```

   Токен сохранится в `/root/.docker/config.json`. Тот же логин нужен после
   ротации токена.

Проверка:

```bash
sudo docker pull ghcr.io/slaid098/content-factory:latest
```

Деплой-скрипт логин не выполняет: он рассчитывает, что публичный пакет
доступен без авторизации или credential уже лежит у root.

## 8. Prefect и первый деплой

### 8.1 Пул до первого деплоя

Пул `content-factory` создаётся на сервере Prefect до первого запуска
deploy-скрипта. Если пула нет, `prefect deploy --all` только предупреждает, а
контейнеры уже обновлены; flow при этом не запустится.

С машины с настроенным Prefect CLI:

```bash
PREFECT_API_URL=https://prefect.slaid098.dev/api \
  prefect work-pool create content-factory --type process
```

Если пул уже существует, команда завершится ошибкой — это нормально.
Проверка:

```bash
PREFECT_API_URL=https://prefect.slaid098.dev/api prefect work-pool ls
```

### 8.2 Установка деплой-скрипта

`scripts/deploy.sh` — исходник root-овой копии. Установите её после клона и
переустанавливайте вручную при каждом изменении скрипта: автоматический
деплой не должен обновлять код, который выполняется от root.

```bash
sudo install -o root -g root -m 0755 \
  /root/dockers/content-factory/scripts/deploy.sh \
  /usr/local/sbin/content-factory-deploy
```

Проверка контракта без изменений:

```bash
sudo /usr/local/sbin/content-factory-deploy not-a-sha; echo "exit=$?"  # 2
```

### 8.3 Первый запуск

Запустите workflow вручную из `main`:

```bash
gh workflow run ci.yml --ref main
gh run watch
```

Цепочка: `ci` → `build-push` (образ `latest` и `sha-<7>`) → `deploy`
(`sudo /usr/local/sbin/content-factory-deploy <full-sha>`) → `release`.
Деплой-скрипт проверит SHA, обновит git-чекаут, выполнит `docker compose
pull`, поднимет сервисы, дождётся здорового API и стабильного `worker`.
После этого `release` прочитает `/api/version` на хосте и поставит тег и
GitHub Release на фактический SHA.

Проверка на Linux 1:

```bash
cd /root/dockers/content-factory
sudo docker compose ps
curl -f http://127.0.0.1:8000/api/v1/stock
sudo cat .deploy-image-tag
sudo docker image ls ghcr.io/slaid098/content-factory
```

- API слушает `0.0.0.0:8000` внутри контейнера, наружу порт опубликован
  только как `127.0.0.1:8000:8000`; новых публичных портов нет.
- Одноразовый сервис `init` создаёт
  `app_data/{config,db,content,archive,queries,generated,preview,incidents,suppliers}`,
  записываемым каталогам выставляет `10001:10001 0750` и фиксирует
  `root:root 0755` на `app_data` и `content`. Языковые каталоги внутри
  `content` он не трогает.
- `./app_data` — bind mount с хоста, в образ не попадает. `git reset --hard`
  его не удаляет: каталог в `.gitignore`.
- Healthcheck API: `curl -f http://127.0.0.1:8000/api/v1/stock`.
- После деплоя новой раскладки разово перенесите плоский сток:
  `sudo docker compose exec api python -m content_factory.services.stock.migrate /app/app_data`.
  Без переноса чтение работает, а повторный запуск пишет в лог
  `Перенесено файлов стока: 0`.

Снаружи API доступен только через SSH-туннель:

```bash
ssh -L 8000:127.0.0.1:8000 user@linux-1
curl -f http://127.0.0.1:8000/api/v1/stock
```

После первого деплоя проверьте deployment:

```bash
cd /root/dockers/content-factory
sudo docker compose run --rm --no-deps worker prefect deployment ls
sudo docker compose logs -f worker
```

`prefect.yaml` задаёт deployment всех шагов. У шагов поставщика `collect`,
`filter`, `download` и `queries` cron `*/15 * * * *`; у `titles` —
`*/10 * * * *`; у `profile_refill` — `*/15 * * * *`; `generate_batch` идёт без
расписания. Все используют pool `content-factory`, шаг
`set_working_directory` на `/app`, где в образе лежат `src/` и `prefect.yaml`;
deployment не зависит от текущего каталога процесса. Cron — это тик
планировщика: шаг сам решает по очереди, дефициту стока и
`flow_state.paused_until`, делать ли работу, поэтому холостой тик выходит
сразу.

`profile_refill` — такой же тик планировщика. Он смотрит на профили
генератора и запускает `generate_batch` для первого по id профиля с режимом
`auto`, у которого остаток не выше порога. По умолчанию все пары
`(профиль, шаг)` стоят на паузе (`mode = 'manual'` в `step_settings`), поэтому
тик ничего не запускает и денег не тратит. Цель и порог хранятся в
`step_settings`; без строки действуют глобальные `generator.target` и
`generator.refill_at` из `app_data/config/config.yaml` (по умолчанию `20` и
`2`). Guard пары переводит шаг в `manual` после серии ошибок или пустых
тиков и шлёт алерт. Включение добора стоит денег: каждый запуск
`generate_batch` арендует сервер Vast.ai.

Одновременность ограничена на двух уровнях:

- `concurrency_limit: 1` у каждого deployment в `prefect.yaml` — серверный
  лимит. Это timed lease: пока run жив, Prefect его продлевает, а
  `collision_strategy` по умолчанию (`ENQUEUE`) ставит новые тики в очередь.
  Если воркер убит (например, деплоем), lease убитого run'а истекает и сервер
  отдаёт слот следующему run'у, хотя state зомби остаётся `RUNNING` до
  следующего старта воркера: `scripts/prefect_worker.py` закрывает раны
  воркера без heartbeat как `Crashed` перед `prefect worker start`.
- `--limit 2` в команде сервиса `worker` (`compose.yaml`) — жёсткий кап
  воркера, не зависящий от lease. Два слота нужны, чтобы долгий шаг
  поставщика (окно `collect` до `session.duration`) не блокировал тики
  `titles`: каждый deployment всё равно выполняет не больше одного run, но
  два разных deployment могут идти одновременно. Если Prefect всё же выдаст
  лишний run, воркер напишет `Flow run limit reached` и не запустит его, пока
  не освободится слот.

Деплой может перезапустить `worker` и прервать активные run — это допустимо:
после рестарта запускается не больше одного run на deployment. Второй
`worker` в пуле per-worker лимит не покрывает и один run на весь пул не
гарантирует — это вне текущего контура.

## 9. Автоматический деплой и откат

`deploy` job выполняет на Linux 1 ровно одну команду от root:

```bash
sudo -n /usr/local/sbin/content-factory-deploy <full-sha>
```

`scripts/deploy.sh`:

1. принимает только `^[0-9a-f]{40}$`, иначе `exit 2` до любых изменений;
2. проверяет, что запущен от root, и что есть `docker`, `git`, `curl`;
3. читает предыдущий тег из `.deploy-image-tag` (по умолчанию `latest`);
4. делает `git fetch` (без интерактивного запроса пароля) и
   `git reset --hard <sha>`;
5. экспортирует `IMAGE_TAG=sha-<7>`, выполняет `docker compose pull` и
   `docker compose up -d --remove-orphans --no-build`: в проде образ только
   скачивается из GHCR и никогда не собирается на Linux 1;
6. до 30 раз с интервалом 2 с проверяет
   `http://127.0.0.1:8000/api/v1/stock`;
7. проверяет `worker`: находит контейнер через `docker compose ps -q worker`
   (пустой вывод — провал), до 60 с ждёт `State.Status == running`, затем не
   меньше 15 с (опрос раз в 2 с) требует, чтобы статус оставался `running`, а
   `RestartCount` не рос; при провале печатает `State.Status`,
   `RestartCount`, `State.ExitCode` и ограниченный
   `docker compose logs --tail 50 worker`;
8. при провале healthcheck API или проверки `worker` возвращает предыдущий
   `IMAGE_TAG` и поднимает прежний образ; если предыдущего образа нет
   локально или его тег совпадает с новым, откат невозможен — скрипт
   завершается с ненулевым кодом и не пишет state;
9. только после обеих проверок записывает новый тег в `.deploy-image-tag`;
10. best-effort запускает `/root/dockers/maintenance/disk-maintenance.sh
    images`: общий скрипт обслуживания Linux 1 удаляет устаревшие теги
    образов, оставляя образы всех контейнеров (включая остановленные),
    `latest`, два новейших тега на репозиторий и тег из
    `.deploy-image-tag`. Ошибка очистки пишется в лог и не отменяет уже
    состоявшийся деплой;
11. best-effort запускает `docker compose run --rm --no-deps worker prefect
    deploy --all`: ошибка Prefect логируется, но не отменяет уже выполненный
    `up -d`;
12. best-effort удаляет устаревший deployment `stock_topup` по полному имени
    `stock_topup/stock_topup`, не трогая остальные deployment. Если Prefect
    недоступен или старого deployment уже нет, скрипт пишет предупреждение и
    завершается успешно.

Очистка образов на Linux 1 живёт в одном месте —
`/root/dockers/maintenance/disk-maintenance.sh`: cron запускает `clean` в
04:00 и 16:00, а деплой вызывает `images` после записи state. Скрипт не
дублирует очистку в `scripts/deploy.sh` и применяет одно правило ко всем
локальным репозиториям. Каждый деплой скачивает только свой `sha-<7>`,
поэтому `latest` на хосте может быть старше текущего тега и остаётся
запасным вариантом для отката при повреждённом `.deploy-image-tag`.

Сервис `init` — one-shot: он завершается с кодом 0, а скрипт отдельно его не
проверяет. `api` и `worker` объявлены с
`depends_on: condition: service_completed_successfully`, поэтому к моменту
проверок `init` уже отработал.

Скрипт не печатает `.env`, не включает `set -x` и не логирует секреты.
Полный SHA остаётся в логе деплоя; тег `sha-<7>` может совпасть у двух
коммитов, для репозитория это допустимо.

Ручной откат на предыдущий коммит:

```bash
cd /root/dockers/content-factory
sudo git log --oneline -5
sudo /usr/local/sbin/content-factory-deploy <full-sha-предыдущего-коммита>
```

Скрипт сам скачает тег `sha-<7>` старого коммита, поднимет контейнеры и
обновит `.deploy-image-tag`. Если нужного образа нет ни локально, ни в
GHCR, сначала опубликуйте его или соберите вручную. Откат не трогает
`app_data`.

Изменения в `scripts/deploy.sh` вступают в силу только после ручной
переустановки из §8.2. Изменения в `scripts/backup_app_data.sh` — после
переустановки из §10.

## 10. Бэкап

`scripts/backup_app_data.sh` архивирует только `app_data/config` и
`app_data/queries`; `content/` и `db/` не трогаются. Если каталогов нет,
скрипт печатает предупреждение и завершается успешно.

Cron работает от root, поэтому установите root-овую копию скрипта: изменение
файла в git-чекауте не должно давать выполнение от root.

```bash
sudo install -d -m 700 -o root -g root /var/backups/content-factory
sudo install -o root -g root -m 0755 \
  /root/dockers/content-factory/scripts/backup_app_data.sh \
  /usr/local/sbin/content-factory-backup
sudo crontab -e
```

```cron
15 3 * * * APP_DATA_DIR=/root/dockers/content-factory/app_data BACKUP_DIR=/var/backups/content-factory /usr/local/sbin/content-factory-backup >> /var/log/content-factory-backup.log 2>&1
```

`APP_DATA_DIR` обязателен: установленная копия не может вычислить корень
репозитория по своему пути.

Проверка:

```bash
sudo env APP_DATA_DIR=/root/dockers/content-factory/app_data \
  BACKUP_DIR=/var/backups/content-factory \
  /usr/local/sbin/content-factory-backup
sudo tar -tzf /var/backups/content-factory/content-factory-config-queries-*.tar.gz
```

Восстановление: остановите `worker`, распакуйте архив в `app_data/`, затем
поднимите воркер на задеплоенном образе (тег лежит в `.deploy-image-tag`):

```bash
cd /root/dockers/content-factory
sudo env IMAGE_TAG="$(sudo cat .deploy-image-tag)" docker compose pull worker
sudo env IMAGE_TAG="$(sudo cat .deploy-image-tag)" docker compose up -d worker
```

`init` выставит владельца файлов `10001`.

## 11. Обновление и обслуживание

Обычное обновление — ночной запуск workflow по расписанию или ручной
`workflow_dispatch` из `main`. Push в `main` только прогоняет CI и не
деплоит. CI собирает образ, деплой обновляет Linux 1 и регистрирует
deployment в Prefect, release публикует тег и GitHub Release.

Ручной прогон того же контура:

```bash
gh workflow run ci.yml --ref main
```

Локальная проверка compose на Linux 1:

```bash
cd /root/dockers/content-factory
sudo docker compose config -q
sudo docker compose ps
```

Если менялся `prefect.yaml`, деплой-скрипт сам выполнит `prefect deploy
--all`. Если менялся `scripts/deploy.sh` или `scripts/backup_app_data.sh`,
переустановите соответствующую root-овую копию вручную. Если менялся
`compose.yaml`, новый образ всё равно приходит из GHCR; локальная сборка из
`docker/prod/Dockerfile` (контекст — корень репозитория) остаётся только для
разработки (`docker compose up -d --build`).

## 12. Веб-выдача для партнёра

Партнёру не нужен SFTP, чтобы забрать готовые видео: API отдаёт страницу
`GET /` и JSON выдачи, а NPM на `92.119.114.77` терминирует TLS для
`content.slaid098.dev` и больше не хранит токен выдачи. Доступ закрывает само
приложение: браузер без cookie `device_token` получает 403, а cookie
появляется после открытия одноразовой ссылки `/join/<token>`. Воркер YouTube
Kit ходит в `/api/v1/content/` со своим `Authorization: Bearer` и cookie не
имеет. IP-список NPM не нужен, поэтому смена мобильного IP не отрезает
партнёра. Страница и её скрипты токена не содержат.

Страница состоит из вкладок «Выдача», «Запросы» и «Настройки». «Выдача»
запускает асинхронную сборку `POST /api/v1/content/deliveries/link` и
опрашивает её статус; готовый архив открывается внешней ссылкой Litterbox или
локальным `/api/v1/content/archives/...`. «Запросы» читают и дополняют файл
запросов, «Настройки» показывают diff и применяют runtime-конфиг с бэкапом.

Схема запроса:

```
браузер партнёра
  → NPM 92.119.114.77:443 (TLS)
  → 172.20.0.1:8001 в сети digital_factory_app_network
  → SSH-туннель linux2 → 127.0.0.1:8000 API на linux1
  → gate: cookie device_token или 403
  → /api/v1/content/: cookie устройства или Bearer

YouTube Kit
  → NPM 92.119.114.77:443 (TLS)
  → 172.20.0.1:8001 в сети digital_factory_app_network
  → SSH-туннель linux2 → 127.0.0.1:8000 API на linux1
  → /api/v1/content/: Authorization: Bearer <delivery_token>
```

`172.20.0.1` — шлюз сети `digital_factory_app_network`, в которой живёт
контейнер NPM. Из контейнера адрес хоста linux2 доступен как шлюз этой сети,
а не как `127.0.0.1`. Адрес API для NPM — `http://172.20.0.1:8001`; туннель
слушает и `172.20.0.1:8001` (для NPM), и `127.0.0.1:8001` (для проверки с
хоста).

### 12.1 SSH-туннель linux2 → linux1

На linux2 создайте служебного пользователя и ключ:

```bash
sudo useradd --system --create-home --shell /usr/sbin/nologin tunnel
sudo install -d -m 700 -o tunnel -g tunnel /home/tunnel/.ssh
sudo -u tunnel ssh-keygen -t ed25519 -N "" -f /home/tunnel/.ssh/id_ed25519
sudo -u tunnel sh -c 'ssh-keyscan -H 193.3.168.35 >> ~/.ssh/known_hosts'
```

Публичный ключ добавьте на linux1 пользователю, от которого разрешён вход
(в примере ниже — `deploy`), с ограничением только на один forward:

```
restrict,port-forwarding,permitopen="127.0.0.1:8000" ssh-ed25519 AAAA... tunnel@linux2
```

`restrict` запрещает PTY, агент и остальные пересылки, а `port-forwarding`
возвращает только TCP-forward; `permitopen` оставляет единственный адрес
`127.0.0.1:8000`. Пользователь туннеля не получает shell.

Юнит `/etc/systemd/system/content-factory-tunnel.service`:

```ini
[Unit]
Description=SSH tunnel to content-factory API on linux1
Wants=network-online.target
After=network-online.target docker.service

[Service]
User=tunnel
Group=tunnel
ExecStart=/usr/bin/ssh -N \
  -o BatchMode=yes \
  -o ExitOnForwardFailure=yes \
  -o ServerAliveInterval=30 \
  -o ServerAliveCountMax=3 \
  -L 127.0.0.1:8001:127.0.0.1:8000 \
  -L 172.20.0.1:8001:127.0.0.1:8000 \
  deploy@193.3.168.35
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

`ExitOnForwardFailure` не даёт юниту «зависнуть» без туннеля: если порт
занят или адрес `172.20.0.1` ещё не появился, ssh завершается, и systemd
перезапускает его. На linux2 Docker поставлен из snap, поэтому вместо
`docker.service` может понадобиться `After=snap.docker.dockerd.service`;
проверьте `systemctl list-units --type=service | grep -i docker`. Если сеть
`digital_factory_app_network` поднимается не сразу, `RestartSec=5` закрывает
разрыв.

Установка и проверка:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now content-factory-tunnel.service
systemctl status content-factory-tunnel.service
curl -fsS http://127.0.0.1:8001/api/v1/stock
```

Адрес шлюза сети проверяется на linux2:

```bash
docker network inspect digital_factory_app_network \
  -f '{{ (index .IPAM.Config 0).Gateway }}'
```

Он должен совпадать с адресом в юните и в NPM. Если сеть называется иначе,
подставьте её имя и её шлюз.

### 12.2 NPM: proxy host и TLS

В NPM → Hosts → Proxy Hosts → Add:

| Поле | Значение |
|---|---|
| Domain Names | `content.slaid098.dev` |
| Scheme | `http` |
| Forward Hostname / IP | `172.20.0.1` |
| Forward Port | `8001` |
| Block Common Exploits | включено |
| Websockets Support | выключено |
| Access List | снята (`access_list_id = 0`) |

DNS-запись `content.slaid098.dev → 92.119.114.77` уже существует; отдельный
A-рекорд не создаётся.

На вкладке SSL запросите сертификат Let's Encrypt, включите `Force SSL`,
`HTTP/2 Support` и при желании `HSTS Enabled`. Без `Force SSL` партнёр
сможет открыть страницу по HTTP в обход HSTS. У proxy host снимите привязку
Access List (`access_list_id = 0`, как у `youtube.slaid098.dev`): IP-фильтр
заменён cookie устройства, которую проверяет приложение. Сам список
`Admin_Only` не удаляйте — им пользуются другие хосты; новых списков не
создавайте.

NPM больше не подставляет `Authorization`: у браузера есть cookie, у YouTube
Kit — свой Bearer. Custom location `/api/v1/content/` нужен только для
увеличенных таймаутов, потому что сборка десяти видео занимает минуты.
Откройте у proxy host вкладку Custom Locations, добавьте location:

| Поле | Значение |
|---|---|
| Location | `/api/v1/content/` |
| Scheme | `http` |
| Forward Hostname / IP | `172.20.0.1` |
| Forward Port | `8001` |

В поле Advanced configuration этой custom location вставьте:

```nginx
proxy_read_timeout 300s;
proxy_send_timeout 300s;
```

`proxy_read_timeout 300s` нужен, потому что сборка десяти видео занимает
минуты; таймаут меньше пяти минут оборвёт POST, пока API ещё пишет архив.
`POST /api/v1/content/deliveries/link` отвечает `202` сразу, но за ним идут
опрос статуса раз в 3 секунды и скачивание локального архива, поэтому оба
таймаута остаются 300 с.

Добавьте второй custom location `/join/` с выключенным access log: токен
одноразовой ссылки не должен попасть в лог NPM.

| Поле | Значение |
|---|---|
| Location | `/join/` |
| Scheme | `http` |
| Forward Hostname / IP | `172.20.0.1` |
| Forward Port | `8001` |

В Advanced configuration:

```nginx
access_log off;
```

Приложение редактирует `/join/<token>` в своём access-log до
`/join/[redacted]`, но лог NPM пишется раньше, поэтому его нужно выключить
отдельно. Таймауты для `/join/` не нужны.

Внешний архив Litterbox принимает до 1 ГБ. Если архив больше лимита или
заливка не удалась, zip остаётся на сервере, job получает `ready_local`, и
страница даёт ссылку на
`/api/v1/content/archives/<language>/<request_id>.zip`. Ссылка Litterbox
публичная и обходит gate устройства: это осознанно, видео уже публичны, а
ссылка живёт 24 часа. Cookie устройства и Bearer применяются к странице, API
и локальным архивам.

NPM сам добавляет к custom location стандартные `Host`, `X-Real-IP`,
`X-Forwarded-For` и `X-Forwarded-Proto`. Заголовок `Authorization` не
добавляйте ни в custom locations, ни в общий Advanced configuration proxy
host: браузер ходит с cookie, а сервис присылает свой Bearer.

Проверьте конфиг и примените изменения:

```bash
sudo docker exec nginx-proxy-manager nginx -t
```

Контейнер NPM может называться иначе; имя смотрите в `docker ps`. NPM
применяет конфиг сам после сохранения, `nginx -t` — только проверка.

### 12.3 Ссылки на устройство и проверка доступа

После деплоя снимите у proxy host `content.slaid098.dev` привязку Access List
(`access_list_id = 0`, как у `youtube.slaid098.dev`): пока IP-фильтр включён,
NPM ответит `403` раньше, чем приложение проверит cookie. Сам список
`Admin_Only` не удаляйте — им пользуются другие хосты; новых списков не
создавайте.

Ссылку выпускает CLI внутри контейнера `api`:

```bash
cd /root/dockers/content-factory
docker compose exec -T api python scripts/device_access.py issue --label phone
```

В stdout печатается одна строка `https://content.slaid098.dev/join/<token>`,
в stderr — `device_id`, `link_expires_at` и `expires_at`. Время жизни ссылки
по умолчанию 24 часа, устройства — 180 дней
(`CONTENT_FACTORY_DEVICE_LINK_TTL_HOURS`, `CONTENT_FACTORY_DEVICE_TTL_DAYS`).

Откройте ссылку на телефоне сразу: ответ `303` ставит cookie `device_token`
и ведёт на `/`, после чего ссылка мертва. Повторное открытие той же ссылки
даёт `410`. Список устройств и отзыв:

```bash
docker compose exec -T api python scripts/device_access.py list
docker compose exec -T api python scripts/device_access.py revoke --id <id>
```

`list` показывает `active`, `pending`, `revoked` или `expired`. После
`revoke` следующий же запрос устройства получает `403`. Вторая ссылка для
партнёра выпускается отдельно и работает независимо.

Не отправляйте ссылку в мессенджер, который показывает предпросмотр:
бот может погасить её раньше получателя. Если это случилось, URL уже мёртв,
действующего доступа предпросмотр не оставляет — выпустите новую ссылку.

Локальный healthcheck не требует cookie и не отдаёт данные стока:

```bash
curl -fsS -H 'Host: 127.0.0.1:8000' http://127.0.0.1:8000/api/v1/stock
# {"status":"ok"}
```

Без cookie через NPM страница получает `403` приложения (не NPM):

```bash
curl -s -o /dev/null -w '%{http_code}\n' https://content.slaid098.dev/   # 403
```

После открытия ссылки cookie можно сохранить и проверить доступ. Токен
`/join/` не попадает в access-log приложения (`/join/[redacted]`) и в лог NPM
(custom location `/join/` пишет `access_log off`):

```bash
curl -fsS -c cookies.txt -o /dev/null -w '%{http_code}\n' \
  "https://content.slaid098.dev/join/<token>"                            # 303
curl -fsS -b cookies.txt -o /dev/null -w '%{http_code}\n' \
  https://content.slaid098.dev/                                          # 200
curl -fsS -b cookies.txt https://content.slaid098.dev/api/v1/stock | head -c 300
curl -fsS -b cookies.txt https://content.slaid098.dev/api/v1/content/archives
```

Сервисные выдачи YouTube Kit идут со своим Bearer-токеном без cookie. Для
ручной проверки возьмите токен из `.env` на linux1 (в NPM его больше нет):

```bash
token="$(sudo grep '^CONTENT_FACTORY_DELIVERY_TOKEN=' /root/dockers/content-factory/.env | cut -d= -f2-)"
curl -fsS -H "Authorization: Bearer $token" \
  https://content.slaid098.dev/api/v1/content/archives
```

Те же запросы с Bearer-токеном — так ходит YouTube Kit:

```bash
request_id="$(python3 -c 'import uuid; print(uuid.uuid4())')"
curl -fsS -X POST https://content.slaid098.dev/api/v1/content/deliveries \
  -H "Authorization: Bearer $token" \
  -H "Content-Type: application/json" \
  -d "{\"language\":\"ru\",\"count\":1,\"request_id\":\"$request_id\"}" \
  -o delivery.zip
unzip -l delivery.zip

async_id="$(python3 -c 'import uuid; print(uuid.uuid4())')"
curl -fsS -X POST https://content.slaid098.dev/api/v1/content/deliveries/link \
  -H "Authorization: Bearer $token" \
  -H "Content-Type: application/json" \
  -d "{\"language\":\"ru\",\"count\":10,\"request_id\":\"$async_id\"}"
curl -fsS -H "Authorization: Bearer $token" \
  "https://content.slaid098.dev/api/v1/content/deliveries/ru/$async_id"
```

Из браузера те же запросы идут с `-b cookies.txt` и без `Authorization`.

В браузере с cookie страница показывает остаток по языкам и темы только для
чтения. На вкладке «Выдача» выберите язык и количество, нажмите «Собрать
архив», дождитесь статуса `ready` или `ready_local` и скачайте архив по
ссылке; повторное скачивание доступно в «Готовых архивах» и не пересобирает
zip. Вкладка «Запросы» ищет по списку, показывает остаток и `in_file` и
добавляет новый запрос. Вкладка «Настройки» сначала показывает diff по
«Проверить», затем применяет его по «Применить» с бэкапом
`config.yaml.bak-<YYYYmmdd-HHMMSS>`.

Локальная проверка без NPM: `http://127.0.0.1:8000/` без cookie отдаёт
`403`. Чтобы открыть страницу на localhost по HTTP, задайте
`CONTENT_FACTORY_DEVICE_COOKIE_SECURE=false` и выпустите ссылку; в проде
cookie всегда `Secure`. Запросы к `/api/v1/content/*` без cookie и без
Bearer получают `401`; с cookie страница работает без заголовка.

### 12.4 Ротация токена

1. Замените `CONTENT_FACTORY_DELIVERY_TOKEN` в `.env` на linux1.
2. Пересоздайте API, чтобы контейнер прочитал новое значение:
   `sudo env IMAGE_TAG="$(sudo cat .deploy-image-tag)" docker compose up -d api`.
3. Обновите токен в окружении YouTube Kit и перезапустите его сервис.
4. Повторите проверки из §12.3; старый токен после шага 2 даёт `401`.

Токен хранится в `.env` на linux1 и в окружении YouTube Kit; в конфиге NPM
его больше нет, поэтому шага с `proxy_set_header Authorization` не требуется.
Доступ к `/root/dockers/content-factory/.env` и к окружению YouTube Kit
должен быть только у эксплуатации; в браузер, логи API и git токен не
попадает. Одноразовые ссылки `/join/<token>` живут отдельно от токена выдачи:
их отзывают через `scripts/device_access.py`, а не ротацией.
