# Профили генератора: тип, метод и рецепт производства

`profile.yaml` объявляет `profile_type` (`shorts` или `posts`), `method`
(`generation`, `programmatic` или `uniqueization`) и явный `pipeline`.
Неполный, неизвестный или переставленный набор — `ProfileError`; runtime-legacy
и смешанный видео+фото профиль не поддерживаются. `pipeline` задаёт шаги
профиля, а режимы и цели хранятся в БД.

Допустимые сочетания:

| profile_type | method | pipeline | production |
| --- | --- | --- | --- |
| `shorts` | `generation` | `[generation, assembly]` или `[generation, text, assembly]` | `vast` |
| `shorts` | `programmatic` | `[generation, assembly]` или `[generation, text, assembly]` | `script` |
| `posts` | `programmatic` | `[generation, text, assembly]` | `card` |
| `shorts` | `uniqueization` | `[generation, assembly]` или `[generation, text, assembly]` | запрещён |

`posts+generation` и `posts+uniqueization` не поддержаны. `pipeline` без
блока `text` не требует промта и шрифта; с блоком `text` обязательны
`text_prompt.txt` и `font`. Для `uniqueization` дополнительно обязателен
`engine_profile`, а генераторные ключи (`width`, `frames`, `gpu`, `rent`,
`audio` и другие) запрещены. Шаги uniqueization-профиля задаёт `recipe`;
`pipeline` фиксирует совместимые стадии `generation`/`text`/`assembly`.

Рецепт видео-профиля:

```yaml
profile_type: shorts
method: generation
pipeline: [generation, text, assembly]
production:
  - producer: vast
    type: video
    qa: [clef, mp4]
```

Рецепт фото-профиля:

```yaml
profile_type: posts
method: programmatic
pipeline: [generation, text, assembly]
production:
  - producer: card
    type: photo
    qa: [image]
```

Минимальный uniq-профиль:

```yaml
profile_type: shorts
method: uniqueization
pipeline: [generation, assembly]
language: ru
engine_profile: uniq/segment-speed-v1
```

Каждый шаг `production` становится корневым слоем `Layer(name=producer,
producer=producer, inputs=(), output=type, checks=qa)`. В одном профиле один
producer: повтор шага запрещён, а mixed-профиль видео+фото больше не
существует.

Поля шага:

- `producer` — имя зарегистрированного producer'а, обязательно;
- `type` — тип контента, по умолчанию тип профиля; producer должен его
  поддерживать (`vast` и `script` производят только видео, `card` — только
  фото);
- `qa` — упорядоченный список именованных проверок слоя. По умолчанию он
  зависит от типа: для `video` — `[clef, mp4]`, для `photo` — `[image]`.
  Пустой список запрещён: рецепт не может отключать QA целиком. Проверки
  другого типа запрещены при загрузке: `mp4`/`clef` в photo-шаге и `image`
  в video-шаге дают `ProfileError`.

## Проверки при загрузке

`load_profile` проверяет рецепт до аренды сервера и бросает `ProfileError`,
если:

- `production` пуст, задан не списком или отсутствует у generation или
  programmatic профиля;
- у uniqueization-профиля есть `production`, `pipeline` без `generation` или
  генераторные ключи;
- шаг не словарь или в нём нет `producer`;
- producer или QA не зарегистрированы (в сообщении есть имя профиля и
  список допустимых значений);
- producer повторяется в рецепте, QA повторяется в шаге;
- producer не входит в allowlist типа и метода;
- `type` неизвестен, не поддерживается producer'ом или не совпадает с типом
  профиля;
- QA не подходит типу шага (`mp4`/`clef` для `photo`, `image` для
  `video`).

## Producers

Реестр — `services/production/registry.py`: `register(name, factory)`,
`resolve(name)`, `available()`. Встроенные producers — `vast`, `script` и
`card`. Тесты используют отдельный `ProducerRegistry` или `reset()`, поэтому
инъекция не протекает в другие тесты.

Производители:

- `vast` — слой поверх существующего `services.generator.generate_batch`,
  `supported_outputs = {video}`. На один прогон группы вызывается ровно один
  `generate_batch` со всеми именами профилей группы; он арендует серверы,
  генерирует видео и возвращает отчёт, из которого producer берёт скачанные
  исходники слоя. Текст и сборка выполняются отдельными тиками очередей
  `text_batch` и `assembly_batch`.
- `card` — фон фото-поста, `supported_outputs = {photo}`. Producer рисует
  непрозрачный JPEG размера профиля (quality 90) в
  `generated/<language>/<profile_slug>/<run_id>/source/` и журналирует item
  как `downloaded`; без фона item тоже проходит с пустым `source_path`.
  Текст, карточка, sidecar с подписью, QA и публикация выполняются шагами
  `text_batch` и `assembly_batch`. Ошибка одного item не мешает остальным
  item'ам и профилям группы.
- `script` — беззвучный фон короткого вертикального видео на CPU,
  `supported_outputs = {video}`. Фон рисуется PIL по карточке `looks.yaml`
  и кодируется в `source/<stem>.mp4`; item журналируется как `downloaded`,
  сервер не арендуется. Текст, наложение карточки, музыка, QA и публикация
  выполняются шагами `text_batch` и `assembly_batch`.

  Карточка фона — обычный элемент `looks.yaml`: `id` и `style`; `style`
  равен `id`, если ключ не задан. Встроенные стили — `night_glass`, `velvet`,
  `graphite`; цвета палитры можно переопределить ключами `top`, `bottom`,
  `glow`, `accent` (`#RRGGBB`), зерно — `grain` (0..1). Один и тот же `seed`
  всегда даёт один и тот же фон, поэтому перезапуск не меняет картинку.

  Текст рисует общий `render_card`. Для семи блоков (заголовок и шесть
  пунктов) удобны `hug_text: true`, `keep_lines: true`, `size: 0.048`,
  `gap: 0.012`, `block1_y: 0.2` и `cta_scale: 1.0`: плашки жмутся к тексту,
  явный перенос «факт / панч» сохраняется, а `block2_*` задаёт цвет пунктов.
  `hug_text` без `keep_lines` склеивает строки блока в абзац и переносит его
  заново. Длительность задают `frames` и `frames_jitter` профиля, а не
  число блоков.

`flows/generate_batch/flow.py` загружает профили, проверяет `count`, берёт
блокировку и группирует профили по точной сигнатуре слоёв (имя, producer,
входы, выход, проверки). Группа получает свой `run_id` и один вызов
`run_pipeline`; отчёт `run.json` каждого профиля flow пишет один раз по
результату конвейера. Имя flow, параметры `profiles/count/dry_run` и строка
исхода сохраняются.

Необязательный параметр `content_type` (`video` или `photo`) оставляет в
рецепте только слои этого типа — так плановый добор профиля производит ровно
один тип контента. Без параметра выполняются все слои, как в ручной партии.
Если слоя запрошенного типа нет или слой зависит от отфильтрованного слоя
другого типа, flow падает с `ProfileError` до первого producer'а, а
`run.json` получает только выбранные слои.

## Партии и `run_id`

Порядок групп — порядок первого профиля с таким рецептом, профили внутри
группы сохраняют порядок запроса. Одинаковые рецепты попадают в одну группу:
у них общий `run_id`, одна партия и один `run_pipeline`. Разные рецепты
получают разные `run_id`; все они перечисляются в строке исхода
(`run=... run=...`), ни одна партия не теряется. `count` проверяется до
первого producer'а и до аренды сервера. `run_id` обязан совпадать с шаблоном
`YYYYMMDDTHHMMSSZ[-N]`, а собранный каталог прогона проверяется на выход за
пределы `generated/<язык>/<профиль>/`. Профили, у которых совпадают язык и
`profile_slug` (например, `dating/p1` и `dating_p1`), отклоняются с
`ProfileError` до запуска producers: иначе они разделили бы один `run_dir` и
перезаписали бы файлы и отчёты друг друга.

## QA

В конвейере `qa` слоя — это `LayerCheck`-адаптеры над прежними проверками:

- `mp4` (`final`) — `qa.check_video`: mp4 читается, содержит видео,
  ожидаемую аудиодорожку и длительность в допуске. При генерации `vast` и
  `script` его пропускают: скачанный исходник ещё не финальный mp4,
  проверку и публикацию выполняет шаг `assembly_batch` по `qa` слоя профиля;
- `clef` (`source`) — кадры исходника; их проверяет сам генератор до
  наложения текста, поэтому адаптер слоя только пропускает уже собранный
  источник;
- `image` (`final`) — PIL открывает готовый JPEG, файл непустой, а размеры
  совпадают с профилем. При генерации `card` его пропускает: фон ещё не
  финальное фото, проверку выполняет `assembly_batch`.

Обязательные проверки producers не снимаются рецептом: `generate_batch`
проверяет скачанный исходник, финальный mp4 и фото проверяет и публикует
`assembly_batch`.
Слой `qa` проверяет уже готовый артефакт; producers публикуют только после
своих обязательных проверок, поэтому отклонённый item в сток не попадает и
в следующие слои не проходит. Причина провала попадает в `run.json`.

## `run.json`

Отчёт фиксирует рецепт и итог конвейера:

- `production` — слои профиля (`producer`, `type`, `qa`);
- у каждого item — `producer`, `type` и `qa` слоя;
- у фото-item `look_id`, `seed` и `frames` — `null`; у видео они
  заполнены;
- item локального producer'а (`script`, `card`) остаётся `downloaded`:
  исходник получен, текст и сборка идут отдельными шагами;
- item, отклонённый проверкой слоя, остаётся в отчёте со статусом `failed`
  и причиной;
- `totals` считает принятые артефакты всех слоёв профиля, включая
  `downloaded` исходники.

При `dry_run` вызывается только `plan_layer` каждого слоя: video — план
looks/seeds/frames, photo — имена файлов и статус `dry_run`. `produce_layer`,
проверки, LLM, сеть и Vast не вызываются, курсор не двигается. Рецепт
проверяется и попадает в `run.json`.

## Название и пояснение профиля

В `profile.yaml` можно указать необязательные верхнеуровневые поля:

```yaml
title: Знакомства для 30+
summary: Спокойные знакомства с акцентом на серьёзные отношения.
```

`title` — одна строка длиной 3..80 символов, `summary` — одна строка длиной
20..300 символов. Реестр и `GET /api/v1/content/profiles` отдают `null`, если
поля нет или оно пустое; невалидный тип или длина пропускают профиль, как
битый YAML. Поля не влияют на генерацию, выдачу и refill.

Flow `profiles_describe` (`prefect deployment`, ежедневно в 04:00 UTC)
обходит реестр и заполняет только профили, у которых `title` или `summary`
пусты. Ручной запуск с `force=true` перегенерирует описания и у заполненных
профилей. Для каждого flow вызывает текстовую модель `GENERATOR_MODEL`;
промпт собирается из `profile.yaml`, `prompt_template.txt` (или старого
`video_prompt.txt`) и `text_prompt.txt`, ответ — строгий JSON на русском
независимо от языка профиля. `title` — короткий ярлык конкретной сцены,
`summary` — одна строка конкретики (возраст, место, внешность, свет,
действие); общие слова (`контент`, `профиль`, `Content Factory`,
`генератор`, `тематика`, `направление`) в ответе запрещены. Невалидный
ответ повторяется один раз, затем профиль попадает в `failed`, а файл
остаётся прежним. Ошибка одного профиля не останавливает остальные; без
`OPENAI_API_KEY` flow выходит со статусом `disabled`. Запись атомарная:
`profile.yaml` перезаписывается через временный файл с сохранением прав,
остальные ключи остаются, комментарии не сохраняются.
