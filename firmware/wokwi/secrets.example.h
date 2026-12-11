#pragma once
// Скопіюйте цей файл у Wokwi як secrets.h і підставте СВОЇ значення.
// ВАЖЛИВО: не публікуйте Wokwi-проєкт із реальним паролем і не додавайте secrets.h у репозиторій / записку / скріншоти.

#define WIFI_SSID "Wokwi-GUEST"      // відкрита віртуальна мережа Wokwi, пароль не потрібен
#define WIFI_PASS ""
#define WIFI_CHANNEL 6               // вказівка каналу пропускає сканування (швидший старт)

#define MQTT_HOST "your-deployment.eu-central-1.emqxsl.com"   // Address з консолі EMQX Cloud
#define MQTT_PORT 8883                                   // MQTT поверх TLS
#define MQTT_USER "mailbox-device"                       // окремий обліковий запис ТІЛЬКИ для пристрою
#define MQTT_PASS "CHANGE_ME"
