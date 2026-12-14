// Перевірка зв'язку в SimulIDE: Arduino Uno -> ESP-01 (AT-команди) -> MQTT-брокер.
// ESP-01 під'єднаний до апаратного UART (D0 = RX, D1 = TX), 115200 бод.
// Світлодіод D13: горить постійно — брокер підтвердив публікацію (PUBACK);
// блимає серіями — помилка, кількість спалахів дорівнює номеру кроку.

const char HOST[] = "127.0.0.1";
const uint16_t PORT = 1883;
const char CLIENT_ID[] = "link-test";
const char TOPIC[] = "pzir/course/mailbox-23/link-test";
const char PAYLOAD[] = "uno-esp01-ok";
const uint8_t LED_PIN = 13;

uint8_t failedStep = 0;

bool waitBytes(const uint8_t *token, size_t length, unsigned long timeoutMs) {
  size_t matched = 0;
  unsigned long start = millis();
  while (millis() - start < timeoutMs) {
    if (!Serial.available()) continue;
    uint8_t c = Serial.read();
    if (c == token[matched]) matched++;
    else matched = (c == token[0]) ? 1 : 0;
    if (matched == length) return true;
  }
  return false;
}

bool waitText(const char *text, unsigned long timeoutMs) {
  return waitBytes(reinterpret_cast<const uint8_t *>(text), strlen(text), timeoutMs);
}

void drainInput(unsigned long ms) {
  unsigned long start = millis();
  while (millis() - start < ms) {
    if (Serial.available()) Serial.read();
  }
}

bool atCommand(const char *command, const char *expected) {
  drainInput(50);
  Serial.print(command);
  Serial.print("\r\n");
  return waitText(expected, 5000);
}

bool openTcp() {
  drainInput(50);
  Serial.print(F("AT+CIPSTART=\"TCP\",\""));
  Serial.print(HOST);
  Serial.print(F("\","));
  Serial.print(PORT);
  Serial.print("\r\n");
  return waitText("CONNECT", 8000);
}

bool tcpSend(const uint8_t *data, size_t length) {
  drainInput(100);
  Serial.print(F("AT+CIPSEND="));
  Serial.print(length);
  Serial.print("\r\n");
  if (!waitText(">", 5000)) return false;
  drainInput(20);
  Serial.write(data, length);
  Serial.print("\r\n");
  return true;
}

size_t putString(uint8_t *buffer, size_t at, const char *text) {
  size_t length = strlen(text);
  buffer[at++] = length >> 8;
  buffer[at++] = length & 0xFF;
  memcpy(buffer + at, text, length);
  return at + length;
}

bool mqttConnect() {
  uint8_t packet[40] = {0x10, 0, 0, 4, 'M', 'Q', 'T', 'T', 4, 0x02, 0, 60};
  size_t end = putString(packet, 12, CLIENT_ID);
  packet[1] = end - 2;
  if (!tcpSend(packet, end)) return false;
  const uint8_t connack[] = {0x20, 0x02, 0x00, 0x00};
  return waitBytes(connack, sizeof(connack), 5000);
}

bool mqttPublish() {
  uint8_t packet[80] = {0x32, 0};
  size_t end = putString(packet, 2, TOPIC);
  packet[end++] = 0x00;  // packet id = 1
  packet[end++] = 0x01;
  size_t length = strlen(PAYLOAD);
  memcpy(packet + end, PAYLOAD, length);
  end += length;
  packet[1] = end - 2;
  if (!tcpSend(packet, end)) return false;
  const uint8_t puback[] = {0x40, 0x02, 0x00, 0x01};
  return waitBytes(puback, sizeof(puback), 5000);
}

uint8_t runTest() {
  if (!atCommand("AT", "OK")) return 1;
  if (!atCommand("AT+CWMODE=1", "OK")) return 2;
  if (!atCommand("AT+CWJAP=\"SimulIDE\",\"simulide\"", "GOT IP")) return 3;
  if (!atCommand("AT+CIPMUX=0", "OK")) return 4;
  if (!openTcp()) return 5;
  if (!mqttConnect()) return 6;
  if (!mqttPublish()) return 7;
  return 0;
}

void setup() {
  pinMode(LED_PIN, OUTPUT);
  Serial.begin(115200);
  delay(500);
  failedStep = runTest();
}

void loop() {
  if (failedStep == 0) {
    digitalWrite(LED_PIN, HIGH);
    return;
  }
  for (uint8_t i = 0; i < failedStep; i++) {
    digitalWrite(LED_PIN, HIGH);
    delay(200);
    digitalWrite(LED_PIN, LOW);
    delay(200);
  }
  delay(1500);
}
