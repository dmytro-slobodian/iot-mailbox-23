# Запуск на Windows (PowerShell)

Усі команди виконуються з кореня проєкту (`mailbox-course`). Активувати `.venv` не обов'язково: команди нижче викликають його Python напряму.

## A. Середовище (один раз)

```powershell
py -m venv .venv
```

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

## B. Перевірки без хмари

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -t . -v
```

Очікується `Ran 56 tests … OK`.

```powershell
.\.venv\Scripts\python.exe -m tests.sim_firmware_e2e
```

Очікується `15/15`.

```powershell
.\.venv\Scripts\python.exe -m tests.sim_scenario30
```

Очікується `12/12`.

```powershell
.\.venv\Scripts\python.exe -m tests.integration_mqtt
```

Очікується `ПІДСУМОК: УСПІХ` (локальний брокер amqtt, порт 18830).

Дві симуляції самі знаходять компілятор: `g++`, а якщо його немає — MSVC з Visual Studio (компонент «Desktop development with C++»).

## C. C++-тести ядра прошивки

Відкрийте з меню «Пуск» **x64 Native Tools Command Prompt for VS** (це cmd, не PowerShell), перейдіть у `firmware\host_tests` і виконайте:

```bat
cl /nologo /std:c++14 /utf-8 /EHsc /I ..\wokwi test_core.cpp /Fo"%TEMP%\\" /Fe"%TEMP%\test_core.exe" && "%TEMP%\test_core.exe"
```

Очікується `Перевірок: 178, помилок: 0`.

## D. Повний запуск із EMQX Cloud

**D1. Брокер.** У EMQX Cloud створіть проєкт і deployment тарифу **Serverless** (Spend Limit $0 — лише безкоштовна квота). У Access Control → Authentication додайте двох користувачів: `mailbox-device` (для ESP32) і `mailbox-server` (для обробника). Адреса брокера (Address) є на сторінці Deployment Overview, порт 8883. Без жодних підключень 30 днів EMQX зупиняє deployment — перевірте перед захистом.

`firmware\wokwi\certs.h` містить DigiCert Global Root G2; для іншого брокера замініть сертифікат.

**D2. Файл `.env`.**

```powershell
Copy-Item config.example.env .env
```

```powershell
notepad .env
```

Впишіть `MQTT_HOST`, `MQTT_PASSWORD` (запис `mailbox-server`) та `API_KEY`. Випадковий ключ:

```powershell
.\.venv\Scripts\python.exe -c "import secrets; print(secrets.token_urlsafe(24))"
```

Сервер сам `.env` не читає, тому запускайте його через `run_env.py`: скрипт завантажує змінні з `.env` і не друкує їх.

**D3. Термінал 1 — обробник:**

```powershell
.\.venv\Scripts\python.exe run_env.py server.processor
```

Має з'явитися `MQTT connected to …:8883`.

**D4. Термінал 2 — API і панель:**

```powershell
.\.venv\Scripts\python.exe run_env.py uvicorn server.api:create_app --factory --port 8000
```

Панель: http://127.0.0.1:8000 (для кнопок потрібен `API_KEY` у полі `X-API-Key`).

Щоб почати з порожньою базою, не видаляйте стару, а вкажіть у `.env` нову назву, наприклад `DB_PATH=mailbox_wokwi.db`.

## E. Wokwi

Wokwi — онлайн-сервіс (wokwi.com), локально не встановлюється.

1. New Project → ESP32 → Arduino. Замініть `sketch.ino` і `diagram.json` вмістом з `firmware\wokwi\`.
2. Додайте файли `mailbox_core.h`, `certs.h`, `libraries.txt`, а також `secrets.h` (копія `secrets.example.h` з вашим хостом, `mailbox-device` і паролем).
3. Запустіть симуляцію. У Serial Monitor: `[wifi]` → `[ntp]` → `[mqtt] підключено…` → `[evt] baseline`.
4. Слайдер праворуч = «відчинено», ліворуч = «зачинено».

Стару заготовку `setup()`/`loop()` у `sketch.ino` треба видалити повністю: інакше збірка впаде з `redefinition of 'void setup()'` та `'mbx' has not been declared`.

Не публікуйте посилання на проєкт із `secrets.h`; пароль не повинен потрапити на скріншоти. Якщо зберігаєте проєкт у Wokwi, зробіть це **до** того, як впишете пароль.

`[mqtt] помилка підключення, lastError=-10` — брокер відмовив у підключенні: перевірте `MQTT_USER` і `MQTT_PASS` (зі зразковим `secrets.h` це очікувано). `lastError=-3` — не вдалося з'єднатися: перевірте `MQTT_HOST` і порт.

Тримайте вікно з Wokwi видимим: у фоні симуляція сповільнюється приблизно до 1 %, пристрій стає `offline`, а команди — `unknown`. Панель відкривайте в окремому вікні поруч. Якщо довго видно лише `[wifi] підключення…`, міг не відповідати мережевий шлюз Wokwi (`netwi.wokwi.com`): зачекайте й перезапустіть симуляцію.

Якщо щось не працює, скопіюйте текст помилки повністю. Перевірте насамперед: назву бібліотеки (`MQTT`, автор Joel Gaehwiler), `MQTT_HOST` без `https://`, порт 8883, пароль.

## F. Прогін для записки (таблиця 4.6)

Обробник і панель запущені, симуляція працює. Потрібно не менше 30 подій у трьох режимах (одне відчинення з закриттям — 2 події):

| Режим | Що робити | Що має бути |
|---|---|---|
| Норма | 10 циклів: праворуч на 2–3 с, назад; після 2–3 циклів «Пошту забрано» | `mail_event`, `led_on` → `applied` |
| Збій | 3 швидкі дотики (< 1 с); 1 відчинення довше 60 с; зупиніть симуляцію й натисніть «Пошту забрано» | `short_open_ignored`, `left_open`, команда → `unknown` |
| Відновлення | знову запустіть симуляцію; перезапустіть обробник (Ctrl+C, D3); ще 3–4 цикли | стан і лічильник збереглися |

Запишіть: кількість подій, кількість `mail_event`, час від `observed_at` закриття до `ACK` у журналі обробника, статус команди при зупиненій симуляції.
