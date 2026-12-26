/** Exact mockup data rendered through the real API shapes for parity tests. */

export interface MockPromptItem {
  t: string;
  d: string;
  body: string;
}

export interface MockPromptRole {
  label: string;
  zero?: boolean;
  note: string;
  items: MockPromptItem[];
}

export interface MockStage {
  n: number;
  name: string;
  flow: string;
  mode: string;
  sub: string;
  checks: [string, string][];
}

export interface MockProfile {
  num: number;
  id: string;
  category: string;
  name: string;
  title: string;
  stock: string;
  typeKey: string;
  typeLabel: string;
  methodKey: string;
  methodLabel: string;
  langKey: string;
  langLabel: string;
  themeKey: string;
  themeLabel: string;
  audioValue: string;
  promptSummary: string;
  checkSummary: string;
  pipelineSummary: string;
  summary: string;
  mode: "auto" | "manual";
  tripReason: string | null;
  supplier: { id: string; variant: string | null } | null;
  facts: [string, string][];
  flow: string[];
  defaultRole: string;
  yt: { channel: string; binding: string; url: string } | null;
  formatOptions?: { active: string; plan: string[]; note: string };
  prompts: Record<string, MockPromptRole>;
  pipeline: MockStage[];
}

const MOCK_PROFILES: Record<string, MockProfile> = {
  profile_1: {
    num: 1,
    id: "profile_1",
    category: "psychology",
    name: "profile_1",
    title: "Красные флаги",
    stock: "0 / 10",
    mode: "manual",
    tripReason: "guard: ошибки подряд",
    supplier: { id: "dating_video", variant: "main" },
    typeKey: "shorts",
    typeLabel: "Шортсы",
    methodKey: "programmatic",
    methodLabel: "Программная",
    langKey: "ru",
    langLabel: "RU",
    themeKey: "psychology",
    themeLabel: "Психология",
    audioValue: "да",
    promptSummary: "видео 10 · текст 3 · QA 2",
    checkSummary: "Clef · Jade · check_video",
    pipelineSummary: "Генерация → Текст → Сборка",
    summary:
      "Психологические шортсы: нуарные сцены, вопросы и разборы. Язык и тема задаются один раз, дальше работают шаги пайплайна.",
    facts: [
      ["Тип", "Шортсы · видео"],
      ["Способ", "Программная · script"],
      ["Язык", "Русский (RU)"],
      ["Тематика", "Психология"],
      ["Аудио", "да · audio_approved"],
      ["Выдача", "title: fixed · hashtags: 3"],
      ["Промпты", "видео 10 · текст 3 · QA 2"],
      ["Проверки", "Clef FrameChecker · Jade ≥ 80 · check_video"],
    ],
    flow: ["Генерация", "QA видео (Clef)", "Текст", "QA текста (Jade)", "Сборка", "Названия"],
    defaultRole: "video",
    yt: {
      channel: "Orhan İsmet",
      binding: "Красные флаги · RU",
      url: "https://content.slaid098.dev/?profile=profile_1",
    },
    prompts: {
      text: {
        label: "Текст (3)",
        note: "ротация по кругу · следующая 02",
        items: [
          {
            t: "01 · Вопрос — разбор",
            d: "Вопрос по психологии и короткий разбор",
            body: "Сгенерируй короткий текст для шортса: вопрос по психологии, затем разбор из 3 пунктов. Пиши просто, без диагнозов и сложных терминов.",
          },
          {
            t: "02 · Три признака",
            d: "Перечисление с интригой",
            body: "Сгенерируй текст: «3 признака, что...». Каждый пункт — одно предложение. В конце — вопрос аудитории.",
          },
          {
            t: "03 · Миф и факт",
            d: "Разбор распространённого мифа",
            body: "Сгенерируй текст: миф о психологии и короткий разбор, почему это не так. Без сложных терминов.",
          },
        ],
      },
      video: {
        label: "Видео (10)",
        note: "look-карточки · ротация по кругу · следующая 04",
        items: [
          {
            t: "01 · Нуарный фон: тень",
            d: "Багровый отсвет сбоку, без людей",
            body: "Абстрактная тёмная сцена без людей: глубокая чернота, багровый отсвет сбоку, статичная камера, медленное движение тени, ни лиц, ни текста.",
          },
          {
            t: "02 · Нуарный фон: окно",
            d: "Дождь и силуэт за стеклом",
            body: "Тёмное окно с дождём, размытый силуэт за стеклом, приглушённый багровый свет, статичная камера, без лиц и текста.",
          },
          {
            t: "03 · Нуарный фон: тень и отсвет",
            d: "Тёмная сцена, статичная камера",
            body: "Абстрактная тёмная сцена без людей: глубокая чернота, багровый отсвет сбоку, статичная камера, медленное движение тени, ни лиц, ни текста.",
          },
          {
            t: "04 · Нуарный фон: лестница",
            d: "Тени на ступенях, без людей",
            body: "Тёмная лестница в нуарном свете, длинные тени на ступенях, статичная камера, без людей и текста.",
          },
          {
            t: "05 · Нуарный фон: коридор",
            d: "Глубокий коридор, свет из двери",
            body: "Тёмный коридор с полосой холодного света из приоткрытой двери, статичная камера, без людей и текста.",
          },
          {
            t: "06 · Нуарный фон: дверь",
            d: "Приоткрытая дверь, холодный свет",
            body: "Приоткрытая дверь в тёмной комнате, холодный свет из проёма, статичная камера, без людей и текста.",
          },
          {
            t: "07 · Нуарный фон: зеркало",
            d: "Тёмное зеркало, отражённый свет",
            body: "Тёмное зеркало в полумраке, отражённый багровый свет, статичная камера, без людей и текста.",
          },
          {
            t: "08 · Нуарный фон: свеча",
            d: "Одна свеча, тёплый отблеск",
            body: "Одна свеча на тёмном столе, тёплый отблеск, статичная камера, без людей и текста.",
          },
          {
            t: "09 · Нуарный фон: дождь",
            d: "Капли на стекле, размытые огни",
            body: "Капли дождя на тёмном стекле, размытые огни за окном, статичная камера, без людей и текста.",
          },
          {
            t: "10 · Нуарный фон: туман",
            d: "Туман и свет фонаря, без людей",
            body: "Плотный туман и свет одинокого фонаря, глубокая тень, статичная камера, без людей и текста.",
          },
        ],
      },
      qa: {
        label: "QA (2)",
        note: "рубрика Jade и Clef FrameChecker",
        items: [
          {
            t: "01 · Рубрика Jade",
            d: "7 критериев · порог 80 · floors",
            body: "Оцени текст по 7 критериям: hook, scene, punch, voice, audience, variety, format. Порог 80; floors: hook 6, scene 6, punch 6, voice 5, audience 5, variety 5, format 7. Отклонённый текст переписывается с обратной связью судьи.",
          },
          {
            t: "02 · Clef FrameChecker",
            d: "Вопросы к кадрам видео",
            body: "Проверь 12 кадров (2–98% + последний) вопросами Clef: back, short_skirt, cleavage, all_skin, nude. Порог ≥ 0.5; для nude ≥ 0.3. При срабатывании — preflight/замена.",
          },
        ],
      },
    },
    pipeline: [
      {
        n: 1,
        name: "Генерация",
        flow: "script / generate_batch",
        mode: "manual",
        sub: "Рецепт script · видео без людей. Один проход: план need + запас на брак.",
        checks: [
          ["script", "сценарий: тема, структура, без людей и текста"],
          ["mp4", "кодек, потоки, fps, длительность, декодирование"],
        ],
      },
      {
        n: 2,
        name: "QA видео",
        flow: "clef",
        mode: "auto",
        sub: "Clef FrameChecker · 12 кадров: 2–98% + последний",
        checks: [
          ["вопросы", "back · short_skirt · cleavage · all_skin · nude"],
          ["порог", "frame ≥ 0.5; nude ≥ 0.3"],
          ["preflight", "проверка до запуска и после генерации; при срабатывании — отказ/повтор"],
        ],
      },
      {
        n: 3,
        name: "Текст",
        flow: "text_batch",
        mode: "auto",
        sub: "3 карточки · ротация по кругу",
        checks: [
          ["промпты", "3 карточки, следующая 02"],
          ["язык", "только RU; без смешанных алфавитов"],
        ],
      },
      {
        n: 4,
        name: "QA текста",
        flow: "Jade",
        mode: "auto",
        sub: "Судья LLM, temperature 0",
        checks: [
          ["рубрика", "7 критериев: hook, scene, punch, voice, audience, variety, format"],
          ["порог", "≥ 80; floors 6 / 6 / 6 / 5 / 5 / 5 / 7"],
          ["попытки", "до 4 попыток; отказ → переписывание с обратной связью судьи"],
        ],
      },
      {
        n: 5,
        name: "Сборка",
        flow: "assembly_batch",
        mode: "auto",
        sub: "Оверлей, аудио, финальный mp4",
        checks: [
          ["overlay", "текст и блоки в кадре, без обрезки"],
          [
            "check_video",
            "размер ≥ 10 KiB; видео/аудио; W×H профиля; длительность ±max(0.75 с, 15%)",
          ],
          ["финал", "финальный mp4 + YouTube-разметка"],
        ],
      },
      {
        n: 6,
        name: "Названия и выдача",
        flow: "titles",
        mode: "auto",
        sub: "LLM по 3 кадрам · sidecar NNN.json",
        checks: [
          ["title", "15–70 символов, 2–7 слов; язык и запрещённые слова; первый уникальный из 3"],
          ["sidecar", "type, language, profile_id, title + hashtags (3)"],
        ],
      },
    ],
  },

  profile_2: {
    num: 2,
    id: "profile_2",
    category: "dating",
    name: "profile_2",
    title: "Давай знакомиться",
    stock: "5 / 10",
    mode: "auto",
    tripReason: null,
    supplier: { id: "dating_video", variant: "main" },
    typeKey: "shorts",
    typeLabel: "Шортсы",
    methodKey: "generation",
    methodLabel: "Генерация",
    langKey: "ru",
    langLabel: "RU",
    themeKey: "dating",
    themeLabel: "Dating",
    audioValue: "да",
    promptSummary: "видео 6 · текст 2 · QA 2",
    checkSummary: "Clef · Jade · check_video",
    pipelineSummary: "Генерация → Текст → Сборка",
    summary:
      "Короткие видео о знакомствах: сцены с одной героиней, текст поверх видео, фиксированное название и теги.",
    facts: [
      ["Тип", "Шортсы · видео"],
      ["Способ", "Генерация · Vast"],
      ["Язык", "Русский (RU)"],
      ["Тематика", "Dating"],
      ["Аудио", "да"],
      ["Выдача", "title: generated · hashtags: 3"],
      ["Промпты", "видео 6 · текст 2 · QA 2"],
      ["Проверки", "Clef FrameChecker · Jade ≥ 80 · check_video"],
    ],
    flow: ["Генерация", "QA видео (Clef)", "Текст", "QA текста (Jade)", "Сборка", "Названия"],
    defaultRole: "video",
    yt: {
      channel: "Dating Notes",
      binding: "Давай знакомиться · RU",
      url: "https://content.slaid098.dev/?profile=profile_2",
    },
    prompts: {
      text: {
        label: "Текст (2)",
        note: "ротация по кругу · следующая 02",
        items: [
          {
            t: "01 · Знакомство",
            d: "Короткий текст для видео",
            body: "Сгенерируй короткий текст для видео-знакомства: 1–2 предложения, простым языком, без встреч и обязательств.",
          },
          {
            t: "02 · Вопрос зрителю",
            d: "Вопрос в конце",
            body: "Сгенерируй текст с вопросом зрителю в конце, простым языком.",
          },
        ],
      },
      video: {
        label: "Видео (6)",
        note: "look-карточки · ротация по кругу · следующая 03",
        items: [
          {
            t: "01 · Сад",
            d: "Сцена в саду, мягкий свет",
            body: "Medium close-up, chest up, one Russian woman in a garden, static shot, natural light, early-2010s compact camera look, no other people.",
          },
          {
            t: "02 · Кухня",
            d: "Сцена на кухне",
            body: "Medium close-up, chest up, one Russian woman in a kitchen, static shot, natural light, no other people.",
          },
          {
            t: "03 · Улица",
            d: "Сцена на улице вечером",
            body: "Medium close-up, chest up, one Russian woman on a quiet evening street, static shot, soft city light, no other people.",
          },
          {
            t: "04 · Кофейня",
            d: "Сцена у окна кофейни",
            body: "Medium close-up, chest up, one Russian woman by a coffee shop window, static shot, natural light, no other people.",
          },
          {
            t: "05 · Парк",
            d: "Сцена в парке",
            body: "Medium close-up, chest up, one Russian woman in a green park, static shot, soft daylight, no other people.",
          },
          {
            t: "06 · Дом",
            d: "Сцена дома",
            body: "Medium close-up, chest up, one Russian woman at home, static shot, warm natural light, no other people.",
          },
        ],
      },
      qa: {
        label: "QA (2)",
        note: "рубрика Jade и Clef FrameChecker",
        items: [
          {
            t: "01 · Рубрика Jade",
            d: "7 критериев · порог 80 · floors",
            body: "Оцени текст по 7 критериям: hook, scene, punch, voice, audience, variety, format. Порог 80; floors: hook 6, scene 6, punch 6, voice 5, audience 5, variety 5, format 7.",
          },
          {
            t: "02 · Clef FrameChecker",
            d: "Вопросы к кадрам видео",
            body: "Проверь 12 кадров (2–98% + последний) вопросами Clef: back, short_skirt, cleavage, all_skin, nude. Порог ≥ 0.5; для nude ≥ 0.3.",
          },
        ],
      },
    },
    pipeline: [
      {
        n: 1,
        name: "Генерация",
        flow: "vast / generate_batch",
        mode: "auto",
        sub: "Vast GPU · один сервер (pool 1) · looks и промпты по кругу",
        checks: [
          ["mp4", "кодек, потоки, fps, длительность, декодирование"],
          ["сцена", "один человек в кадре, без других людей"],
        ],
      },
      {
        n: 2,
        name: "QA видео",
        flow: "clef",
        mode: "auto",
        sub: "Clef FrameChecker · 12 кадров: 2–98% + последний",
        checks: [
          ["вопросы", "back · short_skirt · cleavage · all_skin · nude"],
          ["порог", "frame ≥ 0.5; nude ≥ 0.3"],
          ["preflight", "проверка до запуска и после генерации; при срабатывании — отказ/повтор"],
        ],
      },
      {
        n: 3,
        name: "Текст",
        flow: "text_batch",
        mode: "auto",
        sub: "2 карточки · ротация по кругу",
        checks: [
          ["промпты", "2 карточки, следующая 02"],
          ["язык", "только RU; без смешанных алфавитов"],
        ],
      },
      {
        n: 4,
        name: "QA текста",
        flow: "Jade",
        mode: "auto",
        sub: "Судья LLM, temperature 0",
        checks: [
          ["рубрика", "7 критериев: hook, scene, punch, voice, audience, variety, format"],
          ["порог", "≥ 80; floors 6 / 6 / 6 / 5 / 5 / 5 / 7"],
          ["попытки", "до 4 попыток; отказ → переписывание с обратной связью"],
        ],
      },
      {
        n: 5,
        name: "Сборка",
        flow: "assembly_batch",
        mode: "auto",
        sub: "Оверлей, аудио, финальный mp4",
        checks: [
          ["overlay", "текст и блоки в кадре, без обрезки"],
          [
            "check_video",
            "размер ≥ 10 KiB; видео/аудио; W×H профиля; длительность ±max(0.75 с, 15%)",
          ],
          ["финал", "финальный mp4 + YouTube-разметка"],
        ],
      },
      {
        n: 6,
        name: "Названия и выдача",
        flow: "titles",
        mode: "auto",
        sub: "LLM по 3 кадрам · sidecar NNN.json",
        checks: [
          ["title", "15–70 символов, 2–7 слов; язык и запрещённые слова; первый уникальный из 3"],
          ["sidecar", "type, language, profile_id, title + hashtags (3)"],
        ],
      },
    ],
  },

  profile_5: {
    num: 5,
    id: "profile_5",
    category: "psychology",
    name: "profile_5",
    title: "Психология: разборы",
    stock: "3 / 10",
    mode: "manual",
    tripReason: null,
    supplier: null,
    typeKey: "shorts",
    typeLabel: "Шортсы",
    methodKey: "uniqueization",
    methodLabel: "Уникализация",
    langKey: "ru",
    langLabel: "RU",
    themeKey: "psychology",
    themeLabel: "Психология",
    audioValue: "из исходника",
    promptSummary: "текст 2 · QA 2",
    checkSummary: "QC копии · ffprobe · Jade",
    pipelineSummary: "Уникализация → QC → Сборка",
    summary:
      "Копии из исходников: внешний движок уникализации, QC каждой копии, затем текст, Jade и сборка.",
    facts: [
      ["Тип", "Шортсы · видео"],
      ["Способ", "Уникализация · uniq/segment-speed-v1"],
      ["Язык", "Русский (RU)"],
      ["Тематика", "Психология"],
      ["Аудио", "из исходника"],
      ["Выдача", "title: fixed · hashtags: 0"],
      ["Промпты", "текст 2 · QA 2"],
      ["Проверки", "QC копии (контракт, sha256, ffprobe, lease) · Jade ≥ 80"],
    ],
    flow: ["Уникализация", "QC копии", "Текст", "QA текста (Jade)", "Сборка"],
    defaultRole: "text",
    yt: null,
    prompts: {
      text: {
        label: "Текст (2)",
        note: "ротация по кругу · следующая 02",
        items: [
          {
            t: "01 · Подпись к копии",
            d: "Короткий текст для шортса",
            body: "Сгенерируй короткую подпись к видео: 1–2 предложения, без выдумок.",
          },
          {
            t: "02 · Вопрос аудитории",
            d: "Вопрос в конце",
            body: "Сгенерируй вопрос аудитории по теме видео.",
          },
        ],
      },
      video: {
        label: "Видео (0)",
        zero: true,
        note: "источник берётся из sources",
        items: [
          {
            t: "Видео-промпты не используются",
            d: "Видео приходит из очереди исходников",
            body: "Для уникализации видео-промпты не задаются: видео берётся из очереди исходников и обрабатывается внешним движком.",
          },
        ],
      },
      qa: {
        label: "QA (2)",
        note: "QC копии и рубрика Jade",
        items: [
          {
            t: "01 · QC копии",
            d: "Контракт, sha256, ffprobe, lease",
            body: "Проверить результат движка: схема, status completed, qc.passed=true, output_sha256 совпадает с claim; файл не пуст; ffprobe: видео, длительность, разрешение, кадры, fps 1–240, длительность 0.25–4× исходника.",
          },
          {
            t: "02 · Рубрика Jade",
            d: "7 критериев · порог 80 · floors",
            body: "Оцени текст по 7 критериям: hook, scene, punch, voice, audience, variety, format. Порог 80; floors: hook 6, scene 6, punch 6, voice 5, audience 5, variety 5, format 7.",
          },
        ],
      },
    },
    pipeline: [
      {
        n: 1,
        name: "Уникализация",
        flow: "uniq",
        mode: "manual",
        sub: "Внешний движок · рецепт uniq/segment-speed-v1",
        checks: [
          ["engine", "версия движка и рецепта; выходной файл создан"],
          ["source", "исходник цел; sha256 и use_count сходятся"],
        ],
      },
      {
        n: 2,
        name: "QC копии",
        flow: "qc",
        mode: "manual",
        sub: "Проверка до очереди текста и сборки",
        checks: [
          [
            "result_contract",
            "схема 1/2; status completed; qc.passed=true; output_sha256 совпадает с claim",
          ],
          ["artifact_hash", "MP4 не пуст; sha256 == claim; исходник не изменён"],
          [
            "ffprobe",
            "видео, длительность, разрешение, кадры; W/H и аудио как у исходника; fps 1–240; длительность 0.25–4×",
          ],
          ["queue_lease", "lease 600 с; transient → retry; permanent → failed"],
          ["step_guard", "max_errors=3; idle=6; manual по умолчанию"],
        ],
      },
      {
        n: 3,
        name: "Текст",
        flow: "text_batch",
        mode: "manual",
        sub: "Необязательный шаг · 2 карточки",
        checks: [
          ["промпты", "2 карточки, следующая 02"],
          ["язык", "только RU; без смешанных алфавитов"],
        ],
      },
      {
        n: 4,
        name: "QA текста",
        flow: "Jade",
        mode: "manual",
        sub: "Судья LLM, temperature 0",
        checks: [
          ["рубрика", "7 критериев: hook, scene, punch, voice, audience, variety, format"],
          ["порог", "≥ 80; floors 6 / 6 / 6 / 5 / 5 / 5 / 7"],
          ["попытки", "до 4 попыток; отказ → переписывание с обратной связью"],
        ],
      },
      {
        n: 5,
        name: "Сборка",
        flow: "assembly_batch",
        mode: "manual",
        sub: "Финальный ролик и YouTube-разметка",
        checks: [
          ["overlay", "текст в кадре, без обрезки"],
          ["финал", "финальный mp4 + sidecar NNN.json"],
        ],
      },
    ],
  },

  profile_4: {
    num: 4,
    id: "profile_4",
    category: "psychology",
    name: "profile_4",
    title: "Цитаты",
    stock: "4 / 20",
    mode: "auto",
    tripReason: null,
    supplier: { id: "h3_square", variant: "photo" },
    typeKey: "posts",
    typeLabel: "Посты",
    methodKey: "programmatic",
    methodLabel: "Программная",
    langKey: "ru",
    langLabel: "RU",
    themeKey: "psychology",
    themeLabel: "Психология",
    audioValue: "нет",
    promptSummary: "текст 3 · QA 1",
    checkSummary: "check_image · Jade",
    pipelineSummary: "Карточка → Текст → Сборка",
    summary:
      "Посты-карточки: обложка с текстом и подпись к публикации. Изображение собирает card/photo, отдельные image-промпты не нужны.",
    facts: [
      ["Тип", "Посты · фото"],
      ["Способ", "Программная · card/photo"],
      ["Язык", "Русский (RU)"],
      ["Тематика", "Психология"],
      ["Аудио", "нет"],
      ["Формат", "обложка + подпись (JSON)"],
      ["Промпты", "текст 3 · изображение 0 · QA 1"],
      ["Проверки", "check_image · Jade ≥ 80"],
    ],
    formatOptions: {
      active: "Обложка + подпись",
      plan: ["Только картинка", "Текст отдельно"],
      note: "Сейчас card/photo всегда делает обложку и подпись; варианты «только картинка» и «текст отдельно» — задел на будущее.",
    },
    flow: ["Карточка", "QA изображения", "Текст", "QA текста (Jade)", "Сборка поста"],
    defaultRole: "text",
    yt: {
      channel: "Психология заметки",
      binding: "Цитаты · RU",
      url: "https://content.slaid098.dev/?profile=profile_4",
    },
    prompts: {
      text: {
        label: "Текст (3)",
        note: "ротация по кругу · следующая 02",
        items: [
          {
            t: "01 · Короткая цитата",
            d: "Одна мысль, 1–2 предложения",
            body: "Сгенерируй короткую цитату по психологии: одна мысль, 1–2 предложения, простым языком, без диагнозов.",
          },
          {
            t: "02 · Вопрос — ответ",
            d: "Вопрос и короткий ответ",
            body: "Сгенерируй пост: вопрос по психологии и короткий ответ из 2–3 пунктов.",
          },
          {
            t: "03 · Миф и факт",
            d: "Миф и объяснение",
            body: "Сгенерируй пост: миф о психологии и короткое объяснение, почему это не так.",
          },
        ],
      },
      image: {
        label: "Изображение (0)",
        zero: true,
        note: "обложку собирает card/photo из текста",
        items: [
          {
            t: "Изображение не задаётся",
            d: "card/photo рисует обложку из текста",
            body: "Для программных постов изображение собирает producer card/photo: фон text_bg_color, обложка с текстом, JPEG q90. Отдельные image-промпты не используются.",
          },
        ],
      },
      qa: {
        label: "QA (1)",
        note: "рубрика Jade",
        items: [
          {
            t: "01 · Рубрика Jade",
            d: "7 критериев · порог 80 · floors",
            body: "Оцени текст по 7 критериям: hook, scene, punch, voice, audience, variety, format. Порог 80; floors: hook 6, scene 6, punch 6, voice 5, audience 5, variety 5, format 7.",
          },
        ],
      },
    },
    pipeline: [
      {
        n: 1,
        name: "Карточка",
        flow: "card / photo",
        mode: "manual",
        sub: "Рецепт photo: card/photo/[image] · стиль text_bg_color",
        checks: [
          ["image", "JPEG q90; W×H профиля; не пустой"],
          ["обложка", "текст на картинке, без обрезки"],
        ],
      },
      {
        n: 2,
        name: "QA изображения",
        flow: "check_image",
        mode: "auto",
        sub: "Технические проверки; vision-проверок пока нет",
        checks: [
          ["check_image", "не пустой JPEG; точный W×H профиля"],
          ["vision", "Clef-проверки по фото пока не подключены"],
        ],
      },
      {
        n: 3,
        name: "Текст",
        flow: "text_batch",
        mode: "auto",
        sub: "3 карточки · ротация по кругу",
        checks: [
          ["промпты", "3 карточки, следующая 02"],
          ["язык", "только RU; без смешанных алфавитов"],
        ],
      },
      {
        n: 4,
        name: "QA текста",
        flow: "Jade",
        mode: "auto",
        sub: "Судья LLM, temperature 0",
        checks: [
          ["рубрика", "7 критериев: hook, scene, punch, voice, audience, variety, format"],
          ["порог", "≥ 80; floors 6 / 6 / 6 / 5 / 5 / 5 / 7"],
          ["попытки", "до 4 попыток; отказ → переписывание с обратной связью"],
        ],
      },
      {
        n: 5,
        name: "Сборка поста",
        flow: "assembly_batch",
        mode: "auto",
        sub: "Обложка + подпись к публикации",
        checks: [
          ["sidecar", "NNN.json: type=photo, language, profile_id, text"],
          ["подпись", "≤ 4096 байт"],
          ["формат", "обложка + подпись (сейчас); «только картинка» и «текст отдельно» — план"],
        ],
      },
    ],
  },
};

type SettingRowTuple = [string, string, string, string];

const SETTINGS_GROUPS: Array<{
  key: string;
  title: string;
  source: string;
  open: boolean;
  rows: SettingRowTuple[];
}> = [
  {
    key: "production",
    title: "Производство",
    source: "config.yaml · API",
    open: true,
    rows: [
      ["run.batch", "Размер батча сбора", "20", "config"],
      ["run.interval", "Интервал тика (не cron Prefect)", "15 мин", "config"],
      [
        "session.queries / session.duration",
        "Запросы и длительность сессии",
        "3 / 5 мин",
        "config",
      ],
      ["generator.target / refill_at", "Цель добора и порог запуска добора", "20 / 2", "config"],
      ["languages.ru.stock_target", "Цель стока для русского языка", "150", "config"],
      ["delivery.max_count", "Максимум видео в одном архиве", "100", "config"],
    ],
  },
  {
    key: "delivery_access",
    title: "Выдача и доступ",
    source: "env",
    open: true,
    rows: [
      [
        "CONTENT_FACTORY_DELIVERY_RETENTION_HOURS",
        "Срок хранения архива до автоудаления",
        "24 ч",
        "env",
      ],
      ["content link TTL", "Срок жизни ссылки выдачи", "24 ч", "env"],
      ["device cookie TTL", "Срок жизни cookie устройства", "180 дней", "env"],
      ["CONTENT_FACTORY_DEVICE_GATE_ENABLED", "Проверка доступа к страницам и API", "true", "env"],
    ],
  },
  {
    key: "generator_qa",
    title: "Генератор и QA",
    source: "env",
    open: true,
    rows: [
      ["GENERATOR_RENT_POOL_SIZE", "Сколько серверов поднимать одновременно", "1", "env"],
      ["GENERATOR_SAFETY_ENABLED", "Clef-проверка кадров (FrameChecker)", "true", "env"],
      [
        "safety.frames / thr / nude",
        "12 кадров (2–98% + последний); порог 0.5; nude 0.3",
        "12 / 0.5 / 0.3",
        "env",
      ],
      ["safety.attempts", "Попыток при срабатывании проверки", "2", "env"],
      [
        "job timeout / health",
        "Ожидание задания и проверка живости сервера",
        "1800 с / 300 с",
        "env",
      ],
    ],
  },
  {
    key: "steps_guard",
    title: "Шаги и предохранитель",
    source: "БД · API шагов",
    open: true,
    rows: [
      [
        "generation",
        "Ручной дорогой шаг; план need + запас на брак",
        "manual · target 20 · refill 2 · limit 1",
        "БД",
      ],
      ["text / assembly", "Дешёвые шаги работают автоматически", "auto · limit 5", "БД"],
      ["QC копии", "QC копий уникализации; cron */10 приостановлен", "manual", "БД"],
      ["guard", "Предохранитель: ошибки подряд и простой без прогресса", "errors 3 · idle 6", "БД"],
    ],
  },
  {
    key: "prefect",
    title: "Расписания Prefect",
    source: "prefect.yaml",
    open: false,
    rows: [
      [
        "collect / filter / download / queries / refill",
        "Тики сбора, фильтра, скачивания и добора",
        "*/15 мин",
        "prefect",
      ],
      ["titles / text / assembly", "Тики названий, текста и сборки", "*/10 мин", "prefect"],
      ["generation / overlay / QC копии", "Дорогие шаги; запускаются вручную", "manual", "prefect"],
    ],
  },
  {
    key: "secrets_llm",
    title: "Секреты и LLM",
    source: "env · только чтение",
    open: false,
    rows: [
      ["OPENAI_BASE_URL", "Адрес LLM-шлюза", "https://ollama.com/v1", "env"],
      ["OPENAI_API_KEY", "Ключ LLM; в интерфейсе не показывается", "скрыт", "env"],
      [
        "TITLES_MODEL · GENERATOR_MODEL · GENERATOR_JUDGE_MODEL",
        "Модели задач: названия, писатель, судья Jade",
        "из env",
        "env",
      ],
      ["SUPPLIER_*", "Отбор видео; без задачи не меняем", "из env", "env"],
    ],
  },
];

const PROFILE_KEYS = ["profile_1", "profile_2", "profile_4", "profile_5"];

function profileByKey(key: string): MockProfile {
  const profile = MOCK_PROFILES[key];
  if (!profile) {
    throw new Error(`Unknown mock profile ${key}`);
  }
  return profile;
}

function profileById(id: string): MockProfile | null {
  return MOCK_PROFILES[id] ?? null;
}

function stockParts(profile: MockProfile): { stock: number; target: number } {
  const [stockRaw, targetRaw] = profile.stock.split("/");
  return {
    stock: Number.parseInt((stockRaw ?? "0").trim(), 10),
    target: Number.parseInt((targetRaw ?? "0").trim(), 10),
  };
}

function summaryPayload(profile: MockProfile): Record<string, unknown> {
  const { stock, target } = stockParts(profile);
  return {
    id: profile.id,
    canonical_id: profile.id,
    category: profile.category,
    name: profile.name,
    language: profile.langKey,
    language_label: profile.langKey === "en" ? "Английский" : "Русский",
    niche: profile.themeKey,
    theme: profile.themeKey,
    title: profile.title,
    summary: profile.summary,
    profile_type: profile.typeKey,
    method: profile.methodKey,
    audio: profile.audioValue !== "нет",
    stock,
    target,
    number: profile.num,
    deliverable: profile.id !== "profile_5",
    audio_label: profile.audioValue,
    stock_summary: profile.stock,
    mode: profile.mode,
    refill_at: profile.id === "profile_1" ? 2 : 1,
    trip_reason: profile.tripReason,
    supplier: profile.supplier,
    suppliers: profile.supplier === null ? [] : [profile.supplier],
    prompt_summary: profile.promptSummary,
    check_summary: profile.checkSummary,
    pipeline_summary: profile.pipelineSummary,
    facts: profile.facts.map(([label, value]) => ({ label, value })),
    flow: profile.flow,
    format_options: profile.formatOptions
      ? {
          active: profile.formatOptions.active,
          plan: profile.formatOptions.plan,
          note: profile.formatOptions.note,
        }
      : null,
    default_role: profile.defaultRole,
    yt: profile.yt,
  };
}

export function profilesPayload(search?: URLSearchParams): Record<string, unknown> {
  const profileType = search?.get("profile_type") ?? "";
  const method = search?.get("method") ?? "";
  const language = search?.get("language") ?? "";
  const niche = search?.get("niche") ?? "";
  const keys = PROFILE_KEYS.filter((key) => {
    const profile = profileByKey(key);
    return (
      (profileType === "" || profile.typeKey === profileType) &&
      (method === "" || profile.methodKey === method) &&
      (language === "" || profile.langKey === language) &&
      (niche === "" || profile.themeKey === niche)
    );
  });
  return {
    profiles: keys.map((key) => summaryPayload(profileByKey(key))),
    languages: [
      { code: "ru", label: "Русский" },
      { code: "en", label: "Английский" },
    ],
    niches: ["psychology", "dating"],
    total: PROFILE_KEYS.length,
  };
}

export function profileDetailPayload(id: string): Record<string, unknown> | null {
  const profile = profileById(id);
  if (profile === null) {
    return null;
  }
  return {
    ...summaryPayload(profile),
    stages: profile.pipeline.map((stage) => ({
      id: `stage_${stage.n}`,
      block: `stage_${stage.n}`,
      name: stage.name,
      description: stage.sub,
      flow: stage.flow,
      producer_flow: stage.flow,
      mode: stage.mode,
      flow_label: stage.flow,
      subtitle: stage.sub,
      display_checks: stage.checks.map(([name, description]) => ({ name, description })),
      checks: stage.checks.map(([name, description]) => ({
        id: name,
        name,
        description,
        rules: [],
      })),
    })),
  };
}

export function recipeDetailPayload(id: string): Record<string, unknown> | null {
  const profile = profileById(id);
  if (profile === null) {
    return null;
  }
  return {
    ...summaryPayload(profile),
    production: [],
    stages: [],
    recipe: {
      variants: [
        {
          id: "main",
          type: "video",
          steps: [
            { id: "llm_step", cube: "llm", work_type: "llm" },
            { id: "local_step", cube: "prompts", work_type: "local" },
          ],
        },
        {
          id: "photo",
          type: "photo",
          steps: [{ id: "gen_step", cube: "comfy", work_type: "generate" }],
        },
      ],
      checks: [
        {
          id: "check_video",
          name: "Видео",
          kind: "deterministic",
          stage: "final",
          enabled: true,
          description: "Проверка финального файла",
          params: { width: 1080, height: 1920, expect_audio: true },
          thresholds: {},
          floors: {},
          pass_score: null,
          artifact: null,
          model: null,
          reasoning_effort: null,
          frames: null,
          attempts: null,
          timeout_seconds: null,
          criteria: [],
          rules: ["размер ≥ 10 KiB", "видео/аудио"],
        },
        {
          id: "judge",
          name: "Судья текста",
          kind: "llm",
          stage: "text",
          enabled: true,
          description: "Оценивает хук и панч",
          params: { attempts: 2 },
          thresholds: { hook: 0.7 },
          floors: { hook: 6 },
          pass_score: 80,
          artifact: null,
          model: "judge-model",
          reasoning_effort: "low",
          frames: null,
          attempts: 2,
          timeout_seconds: 30,
          criteria: ["hook", "punch"],
          rules: ["критерии: hook, punch", "проходной балл ≥ 80"],
        },
      ],
    },
  };
}

export function productionItemsPayload(id = "profile_1"): Record<string, unknown> {
  return {
    profile_id: id,
    items: [
      {
        profile_id: id,
        variant_id: "main",
        item_key: "second",
        step_id: "llm_step",
        status: "rejected",
        outputs: {},
        reason: "Плохой кадр: проверка не прошла",
        error: null,
        created_at: "2026-12-15T19:30:05Z",
        updated_at: "2026-12-15T19:32:00Z",
      },
      {
        profile_id: id,
        variant_id: "main",
        item_key: "first",
        step_id: "local_step",
        status: "done",
        outputs: { clip: { path: "001.mp4", meta: { tags: ["готово"] } }, score: 0.9 },
        reason: null,
        error: null,
        created_at: "2026-12-15T19:30:00Z",
        updated_at: "2026-12-15T19:31:00Z",
      },
    ],
  };
}

export function productionJournalPayload(id = "profile_1"): Record<string, unknown> {
  return {
    profile_id: id,
    entries: [
      {
        event_id: "evt-2",
        profile_id: id,
        variant_id: "main",
        item_key: "second",
        step_id: "llm_step",
        event: "rejected",
        reason: "Плохой кадр: проверка не прошла",
        created_at: "2026-12-15T19:32:00Z",
      },
      {
        event_id: "evt-1",
        profile_id: id,
        variant_id: "main",
        item_key: "first",
        step_id: "local_step",
        event: "ok",
        reason: null,
        created_at: "2026-12-15T19:31:00Z",
      },
    ],
  };
}

export function emptyProductionItemsPayload(id = "profile_1"): Record<string, unknown> {
  return { profile_id: id, items: [] };
}

export function emptyProductionJournalPayload(id = "profile_1"): Record<string, unknown> {
  return { profile_id: id, entries: [] };
}

function stripNumber(title: string): string {
  return title.replace(/^\d{2} · /, "");
}

export function promptsPayload(id: string): Record<string, unknown> | null {
  const profile = profileById(id);
  if (profile === null) {
    return null;
  }
  const roleOrder = Object.keys(profile.prompts);
  const roles: Record<string, unknown> = {};
  for (const name of roleOrder) {
    const role = profile.prompts[name];
    if (!role) {
      continue;
    }
    const zero = role.zero === true;
    const items = role.items.map((item, index) => ({
      id: `${name}_${index + 1}`,
      title: zero ? item.t : stripNumber(item.t),
      description: item.d,
      body: item.body,
    }));
    const emptyCard = zero && items[0] ? items[0] : null;
    roles[name] = {
      role: name,
      count: zero ? 0 : items.length,
      rotation: zero ? "none" : name === "qa" ? "fixed" : "round_robin",
      next: zero ? null : `card_${name}_1`,
      message: null,
      label: role.label,
      note: role.note,
      readonly: true,
      zero,
      cards: zero ? [] : items,
      empty_card: emptyCard,
    };
  }
  return { roles, role_order: roleOrder, readonly: true };
}

export function stockPayload(): Record<string, unknown> {
  return {
    generated_at: "2026-12-15T19:36:00Z",
    languages: [{ language: "ru", label: "Русский", stock: 100, target: 100 }],
    general: [{ language: "ru", label: "Русский", stock: 100, target: 100 }],
  };
}

export function archivesPayload(): Record<string, unknown>[] {
  return [
    {
      language: "ru",
      language_label: "Русский",
      request_id: "11111111-1111-4111-8111-111111111111",
      size: 1_887_437,
      created_at: "2026-12-14T23:06:00Z",
      expires_at: "2026-12-15T23:06:00Z",
      storage: "local",
      url: null,
      files: 1,
      profile: null,
      type: "video",
    },
    {
      language: "ru",
      language_label: "Русский",
      request_id: "22222222-2222-4222-8222-222222222222",
      size: 13_002_342,
      created_at: "2026-12-15T19:10:00Z",
      expires_at: "2026-12-16T19:10:00Z",
      storage: "local",
      url: null,
      files: 1,
      profile: "profile_1",
      type: "video",
    },
  ];
}

export function settingsOverviewPayload(): Record<string, unknown> {
  return {
    delivery_retention_hours: 24,
    delivery: { max_count: 100, retention_hours: 24 },
    runtime: { delivery: { max_count: 100 } },
    config: { delivery: { max_count: 100 } },
    groups: SETTINGS_GROUPS.map((group) => ({
      key: group.key,
      title: group.title,
      source: group.source,
      open: group.open,
      rows: group.rows.map(([key, description, value, src]) => ({
        key,
        description,
        value,
        src,
      })),
    })),
  };
}

export function suppliersPayload(): Record<string, unknown> {
  return {
    suppliers: [
      {
        id: "h3_square",
        description: "Hermetic H3 square photo supplier.",
        target: 1,
        refill_at: 0,
        variants: [
          {
            id: "photo",
            type: "photo",
            steps: [
              { id: "server", cube: "server", work_type: "generate", config: {} },
              {
                id: "comfy",
                cube: "comfy",
                work_type: "generate",
                config: { outputs: { photo: "9" } },
              },
              { id: "download", cube: "download", work_type: "local", config: {} },
              {
                id: "stash",
                cube: "stash",
                work_type: "local",
                config: { supplier_id: "h3_square", type: "photo" },
              },
            ],
          },
        ],
        status: {
          mode: "manual",
          trip_reason: "guard: пустой ответ",
          steps: [
            supplierStepPayload("server", "manual", 1, "guard: пустой ответ"),
            supplierStepPayload("comfy", "auto", 1),
            supplierStepPayload("download", "auto", 5),
            supplierStepPayload("stash", "auto", 5),
          ],
          variants: [{ variant_id: "photo", type: "photo", raw: 1, claimed: 0, pending: 0 }],
        },
      },
      {
        id: "dating_video",
        description:
          "Dating video supplier: script, patch rules and LLM text. https://example.invalid/very-long-unbroken-description-0123456789abcdefghijklmnopqrstuvwxyz",
        target: 3,
        refill_at: 1,
        variants: [
          {
            id: "main",
            type: "video",
            steps: [
              { id: "server", cube: "server", work_type: "generate", config: {} },
              {
                id: "patch",
                cube: "patch",
                work_type: "local",
                config: {
                  unpack: "graph",
                  rules: [
                    {
                      path: ["@prompt", "inputs", "text"],
                      op: "fixed",
                      value: "Сцена для ролика о знакомствах",
                    },
                    {
                      path: ["@negative", "inputs", "text"],
                      op: "fixed",
                      value: "размытие, текст",
                    },
                    {
                      path: ["@caption", "inputs", "text"],
                      op: "template",
                      template:
                        "Кадр: {prompt} https://example.invalid/very-long-unbroken-token-0123456789abcdefghijklmnopqrstuvwxyz",
                    },
                    {
                      path: ["@sampler", "inputs", "scheduler"],
                      op: "choice",
                      options: ["euler", "dpmpp_2m"],
                    },
                    {
                      path: ["@sampler", "inputs", "steps"],
                      op: "range",
                      min: 10,
                      max: 30,
                      step: 5,
                    },
                    {
                      path: ["@sampler", "inputs", "seed"],
                      op: "seed",
                    },
                  ],
                },
              },
              {
                id: "llm",
                cube: "llm",
                work_type: "llm",
                config: {
                  role: "generate",
                  model: "writer",
                  system:
                    "Ты пишешь короткий текст для видео-знакомства: 1–2 предложения, простым языком, без встреч и обязательств.",
                  prompt: "Сгенерируй текст с вопросом зрителю в конце, простым языком.",
                },
              },
              { id: "stash", cube: "stash", work_type: "local", config: {} },
            ],
          },
        ],
        status: {
          mode: "auto",
          trip_reason: null,
          steps: [
            supplierStepPayload("server", "auto", 1),
            supplierStepPayload("patch", "auto", 1),
            supplierStepPayload("llm", "auto", 1),
            supplierStepPayload("stash", "auto", 5),
          ],
          variants: [{ variant_id: "main", type: "video", raw: 2, claimed: 1, pending: 0 }],
        },
      },
    ],
  };
}

function supplierStepPayload(
  step: string,
  mode: string,
  limit: number,
  tripReason: string | null = null,
): Record<string, unknown> {
  return {
    profile_id: "supplier/h3_square",
    step,
    mode,
    target: 0,
    refill_at: 0,
    limit,
    error_streak: tripReason === null ? 0 : 3,
    idle_ticks: 0,
    tripped_at: tripReason === null ? null : "2026-12-15T19:30:00Z",
    trip_reason: tripReason,
    last_success_at: null,
  };
}
