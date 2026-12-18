#include <SoftwareSerial.h>

const int GPS_RX_PIN = 4;
const int GPS_TX_PIN = 5;
const long GPS_BAUD_RATE = 9600;
const long USB_BAUD_RATE = 9600;
const int LED_PIN = 13;

SoftwareSerial gpsSerial(GPS_RX_PIN, GPS_TX_PIN);

bool ledState = false;
unsigned long lastBlink = 0;
const unsigned long BLINK_INTERVAL = 100;

void setup() {
  Serial.begin(USB_BAUD_RATE);
  gpsSerial.begin(GPS_BAUD_RATE);

  pinMode(LED_PIN, OUTPUT);
  digitalWrite(LED_PIN, LOW);

  Serial.println("GPS Bridge Started");
  Serial.println("Waiting for GPS data...");
  delay(100);
}

void loop() {
  while (gpsSerial.available()) {
    char c = gpsSerial.read();
    Serial.write(c);

    unsigned long currentTime = millis();
    if (currentTime - lastBlink >= BLINK_INTERVAL) {
      ledState = !ledState;
      digitalWrite(LED_PIN, ledState);
      lastBlink = currentTime;
    }
  }

  delay(10);
}
