# Хмарне розгортання

```
Uno + ESP-01 (SimulIDE) --TCP, 127.0.0.1--> шлюз на ПК --TLS 8883--> EMQX Cloud
                                                                        ^
                              віртуальна машина Azure: обробник, SQLite, API, панель
                                                                        ^
                                                  браузер --HTTPS + пароль--
```

Шлюз потрібен лише симулятору: модуль Esp01 у SimulIDE не вміє TLS.

## 1. Віртуальна машина (один раз, у браузері)

1. <https://azure.microsoft.com/en-us/free/students> — увійти з університетською поштою. Картка не потрібна, дають 100 USD на 12 місяців.
2. На <https://portal.azure.com> обрати Virtual machines → Create:
   - Image: Ubuntu Server 24.04 LTS; Size: B1s;
   - Authentication: SSH public key, Username: `azureuser`, Generate new key pair;
   - Inbound ports: SSH (22), HTTP (80), HTTPS (443).
3. Завантажений ключ `.pem` покласти в `%USERPROFILE%\.ssh\mailbox.pem`.
4. На сторінці машини: DNS name → Configure → задати мітку. Вийде адреса `<мітка>.<регіон>.cloudapp.azure.com`.

## 2. Встановлення (з ПК)

Потрібен файл `.env` у корені проєкту (хост і облікові дані EMQX, `API_KEY`). Скрипт копіює його на машину по SSH.

```powershell
.\deploy\push.ps1 -Server azureuser@<адреса> -KeyFile $env:USERPROFILE\.ssh\mailbox.pem
```

Під час першого встановлення скрипт запитає пароль панелі (логін `student`). Після цього панель доступна на `https://<адреса>/`.

Поки працює обробник у хмарі, локальний `server.processor` не запускати: у них однаковий client id.

## 3. Пристрій (симулятор)

1. `firmware/mailbox_uno/secrets.h`: вписати пароль користувача пристрою в `BROKER_PASS`.
2. Зібрати прошивку з `-DBROKER_PORT=18831`.
3. Запустити шлюз і лишити працювати:

```powershell
python run_env.py tests.net_relay --cloud
```

4. Відкрити схему в SimulIDE 2.0 і запустити.

Файл `.hex` і вікно журналу SimulIDE містять пароль брокера: не комітити і не показувати на скриншотах.

## Перевірка й обслуговування

```bash
systemctl status mailbox-processor mailbox-api caddy
journalctl -u mailbox-processor -f
```

База: `/var/lib/mailbox/mailbox.db`. Після перевірки роботи машину зупинити (Stop) або видалити, щоб не витрачати кредит.
