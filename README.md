# Поштова скринька (варіант 23): курсова робота «ПЗ інтернету речей», маршрут А (симуляція)

Arduino Uno читає два геркони MC-38: на щілині для листів і на дверцятах видачі. Дані йдуть через Wi-Fi (ESP-01) по MQTT у EMQX Cloud. Сервер у Azure перевіряє повідомлення, застосовує правило, зберігає події в SQLite і повертає команду на світлодіод, а плата відповідає підтвердженням (ACK).

```
Uno + ESP-01 (SimulIDE) --TCP, 127.0.0.1--> шлюз на ПК --TLS 8883--> EMQX Cloud
                                                                        ^
                              віртуальна машина Azure: обробник, SQLite, API, панель
                                                                        ^
                                                  браузер --HTTPS + пароль--
```

Правило: цикл «зачинено → відчинено → зачинено» з відчиненням не менше 1 с. Цикл на щілині означає «є пошта» (`led_on`), цикл на дверцятах означає «пошту забрано» (`led_off`, якщо пошта була).

## Структура

```
firmware/mailbox_uno/   прошивка Uno: mailbox_uno.ino, mailbox_core.h, secrets.example.h, схема mailbox.sim1
firmware/link_test/     найпростіша перевірка зв'язку Uno та ESP-01 у SimulIDE
firmware/host_tests/    C++-тести ядра прошивки
server/                 контракт, правило, обробник, сховище, API, вебпанель
tests/                  тести Python, протокол T1-T14, інтеграційна перевірка з брокером, шлюз net_relay.py,
                        scenarios/cloud_run.csv - сценарій прогону через хмару
deploy/                 встановлення на віртуальну машину Azure
```

## Підготовка

Потрібні Python 3.11+, компілятор C++ (g++ або MSVC), arduino-cli з ядром `arduino:avr`, SimulIDE 2.0, обліковий запис EMQX Cloud Serverless.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

## Перевірка без хмари

```powershell
python -m unittest discover -s tests -t .
python -m tests.protocol
python -m tests.integration_mqtt
```

Тести ядра прошивки (g++; для MSVC `cl /EHsc /utf-8 /I..\mailbox_uno test_uno_core.cpp`):

```bash
cd firmware/host_tests
g++ -std=c++11 -Wall -Wextra -I../mailbox_uno test_uno_core.cpp -o test_uno_core && ./test_uno_core
```

Прошивку збирають з більшим буфером приймання UART:

```powershell
arduino-cli compile --fqbn arduino:avr:uno --build-property "build.extra_flags=-DSERIAL_RX_BUFFER_SIZE=128" --output-dir build firmware/mailbox_uno
```

Готовий `build/mailbox_uno.ino.hex` скопіюйте в `firmware/mailbox_uno/mailbox_uno.hex`: саме цей файл завантажує схема.

## Запуск із хмарою

1. У EMQX Cloud створіть deployment Serverless і два облікові записи: `mailbox-device` (пристрій) та `mailbox-server` (обробник).
2. Скопіюйте `config.example.env` у `.env` і впишіть хост, пароль обробника та `API_KEY`.
3. Скопіюйте `firmware/mailbox_uno/secrets.example.h` у `secrets.h`, задайте `BROKER_USER` і `BROKER_PASS` пристрою.
4. Розгорніть сервер за інструкцією [deploy/README.md](deploy/README.md) або запустіть локально у двох терміналах:

```powershell
python run_env.py server.processor
python run_env.py uvicorn server.api:create_app --factory --port 8000
```

5. Зберіть прошивку, додавши в `build.extra_flags` ще `-DBROKER_PORT=18831`.
6. Запустіть шлюз `python run_env.py tests.net_relay --cloud`, відкрийте `mailbox.sim1` у SimulIDE і запустіть симуляцію.

Файли `.env`, `secrets.h` і `.hex` містять паролі, у репозиторій вони не додаються.

Протокол (`tests.protocol`) для кожної перевірки T1-T14 друкує вхідну послідовність, початковий стан, очікуване й фактичне рішення. Послідовність дій прогону через хмару (41 подія: норма, аномалія, обрив, відновлення) описана в [tests/scenarios](tests/scenarios/README.md).

## Контракт

Теми `pzir/course/mailbox-23/`: `telemetry`, `command`, `ack`, `status`, `time_req`, `time`. Телеметрія містить `boot` і `seq`, тому сервер помічає втрачені повідомлення й перезапуски плати. Підтвердження містить стан виводу світлодіода і час виконання. Точні правила перевірки: `server/contract.py`.

## Обмеження прототипу

* Пристрій і геркони змодельовані в SimulIDE, фізичні вимірювання не проводились.
* Модуль ESP-01 у SimulIDE не підтримує TLS, тому на ділянці до шлюзу на тому самому ПК трафік іде без шифрування.
* Книга команд на платі зберігається в RAM і після перезапуску порожня.
* Обробник працює одним процесом із базою SQLite.
