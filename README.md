# Поштова скринька (варіант 23) — курсова робота «ПЗ інтернету речей», маршрут А (симуляція)

IoT-система: геркон на дверцятах поштової скриньки → **ESP32 (прошивка C++, симуляція Wokwi)** → MQTT/TLS → **EMQX Cloud** → Python-обробник (валідація, правило, SQLite) → API/панель → команда `led_on/led_off` → ACK.

Правило варіанта: цикл `closed → open → closed` (відчинено ≥ 1 с) = нова подія `mail_event`; LED сигналізує «є пошта», доки користувач не підтвердить «пошту забрано».

```
firmware/wokwi/        sketch.ino, mailbox_core.h, certs.h, secrets.example.h, diagram.json, libraries.txt  ← вставляється у Wokwi
firmware/host_tests/   C++-тести ядра та хост-симуляція реального sketch.ino
server/                contract.py, policy.py, store.py, processor.py, api.py, web/index.html
tests/                 unittest (56 тестів), sim_firmware_e2e.py, integration_mqtt.py
docs/evidence/        журнали запусків
```

## 1. Вимоги
**Windows:** покрокова інструкція — `docs/RUN_WINDOWS.md` (замість g++ підходить MSVC з Visual Studio).

Python 3.11+, g++ або MSVC (для C++-тестів і симуляцій), обліковий запис [Wokwi](https://wokwi.com) (безкоштовний) і [EMQX Cloud Serverless](https://docs.emqx.com/en/cloud/latest/create/serverless.html) (безкоштовна квота). Версії залежностей — `requirements.txt`.

```bash
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
python -m pip install -r requirements.txt
```

## 2. Перевірка без хмари (відтворює результати з розділу 4 записки)
```bash
python -m unittest discover -s tests -t . -v           # 56 тестів: контракт, правило, обробник, API
(cd firmware/host_tests && g++ -std=c++11 -Wall -Wextra -I../wokwi test_core.cpp -o test_core && ./test_core)   # 178 перевірок ядра прошивки
python -m tests.sim_firmware_e2e                       # реальний код sketch.ino + реальний обробник, 15 перевірок
python -m tests.integration_mqtt                       # справжній MQTT-брокер (amqtt), QoS 1, відновлення після простою
python -m tests.sim_scenario30                         # 45 подій від прошивки у трьох режимах (норма / збій / відновлення), 12 перевірок
```

## 3. Повний запуск: Wokwi + EMQX Cloud
**3.1 Брокер.** У EMQX Cloud створіть deployment Serverless (Spend Limit $0). Access Control → Authentication → два окремі облікові записи: `mailbox-device` (для ESP32) і `mailbox-server` (для обробника). Права на теми можна обмежити в Authorization (у прототипі не налаштовано). Порт 8883 (TLS).

**3.2 Сервер.**
```bash
cp config.example.env .env     # підставте MQTT_HOST/USER/PASSWORD, API_KEY (довгий випадковий)
python run_env.py server.processor                                  # термінал 1: обробник (змінні з .env)
python run_env.py uvicorn server.api:create_app --factory --port 8000   # термінал 2: API + панель → http://127.0.0.1:8000
```

**3.3 Пристрій у Wokwi.**
1. wokwi.com → New Project → **ESP32** → Arduino. Замініть `sketch.ino` і `diagram.json` вмістом з `firmware/wokwi/`.
2. Додайте файли (кнопка «New file»): `mailbox_core.h`, `certs.h`, `libraries.txt` (як є) та `secrets.h` — копія `secrets.example.h` з вашим `MQTT_HOST`, `MQTT_USER=mailbox-device`, паролем.
3. Якщо Wokwi не підтягне бібліотеку: Library Manager («+») → «MQTT» (автор Joel Gaehwiler, arduino-mqtt). Після першого успішного запуску закріпіть версію в `libraries.txt` (`MQTT@x.y.z`).
4. Запустіть симуляцію. У Serial Monitor має з'явитись `[mqtt] підключено…`, `[evt] baseline …`.
5. **Сценарій:** слайдер вправо = «відчинено», вліво = «зачинено». Відчиніть на ≥ 2 с і зачиніть → у панелі з'явиться «є пошта», LED засвітиться (`[cmd] … result=applied`, `[ack] …`). Натисніть «Пошту забрано» (потрібен `API_KEY`) → LED згасне.

> Не публікуйте Wokwi-проєкт із `secrets.h` і не вставляйте пароль у скріншоти.

## 4. Контракт (коротко)
Теми: `pzir/course/mailbox-23/{telemetry|command|ack|status}`. Телеметрія: `schema_version, event_id (UUID), device_id, observed_at (UTC, мс), metric=door_state, value (1 відчинено / 0 зачинено), unit=state, source=simulated, seq`. Команда: `command_id, action, issued_at, expires_at`. ACK: `command_id, device_id, status (applied|rejected|expired), ack_at`. Повні правила — `server/contract.py`.

## 5. Обмеження прототипу (чесно)
* Геркон у Wokwi замінює слайдер: це **змодельований** вхід (`source=simulated`), а не фізичне вимірювання.
* Кеш `command_id` на ESP32 живе в RAM: після перезапуску повторна команда `led_on/led_off` може виконатися ще раз (виконавець — лише LED, дія ідемпотентна).
* Вбудований розбір JSON у прошивці — мінімальний (плоский об'єкт, рядки без екранування); формат команди формує наш сервер.
* Обробник — один процес на SQLite; для кількох екземплярів потрібна СУБД з мережевим доступом.
* Аутентифікація пристрою — логін/пароль MQTT + перевірка сертифіката брокера; взаємна TLS-автентифікація не реалізована.
