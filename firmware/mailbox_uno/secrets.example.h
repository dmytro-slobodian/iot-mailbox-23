#pragma once
// Приклад налаштувань. Скопіюйте у secrets.h (він у .gitignore) і впишіть свої значення.
// Без secrets.h прошивка збирається з цими значеннями: локальний брокер без пароля.

#define WIFI_SSID "SimulIDE"
#define WIFI_PASS "simulide"

#define BROKER_HOST "127.0.0.1"
#ifndef BROKER_PORT             // можна задати під час збирання, напр. порт релея tests/net_relay.py
#define BROKER_PORT 1883
#endif
#define BROKER_USER ""          // порожньо — підключення без пароля (лише для локальної перевірки)
#define BROKER_PASS ""
