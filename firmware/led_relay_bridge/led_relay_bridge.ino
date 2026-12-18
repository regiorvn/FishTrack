const int RED_RELAY = 2;
const int GREEN_RELAY = 3;
const int YELLOW_RELAY = 4;
const int BLUE_RELAY = 5;

void processCommand(String cmd);

void setup() {
  Serial.begin(9600);

  pinMode(RED_RELAY, OUTPUT);
  pinMode(GREEN_RELAY, OUTPUT);
  pinMode(YELLOW_RELAY, OUTPUT);
  pinMode(BLUE_RELAY, OUTPUT);

  digitalWrite(RED_RELAY, HIGH);
  digitalWrite(GREEN_RELAY, HIGH);
  digitalWrite(YELLOW_RELAY, HIGH);
  digitalWrite(BLUE_RELAY, HIGH);

  Serial.println("Arduino Relay Bridge Ready");
}

void loop() {
  if (Serial.available() > 0) {
    String command = Serial.readStringUntil('\n');
    command.trim();
    processCommand(command);
  }
}

void processCommand(String cmd) {
  cmd.toUpperCase();

  if (cmd == "R1") {
    digitalWrite(RED_RELAY, LOW);
    Serial.println("Red: ON");
  } else if (cmd == "R0") {
    digitalWrite(RED_RELAY, HIGH);
    Serial.println("Red: OFF");
  } else if (cmd == "G1") {
    digitalWrite(GREEN_RELAY, LOW);
    Serial.println("Green: ON");
  } else if (cmd == "G0") {
    digitalWrite(GREEN_RELAY, HIGH);
    Serial.println("Green: OFF");
  } else if (cmd == "Y1") {
    digitalWrite(YELLOW_RELAY, LOW);
    Serial.println("Yellow: ON");
  } else if (cmd == "Y0") {
    digitalWrite(YELLOW_RELAY, HIGH);
    Serial.println("Yellow: OFF");
  } else if (cmd == "B1") {
    digitalWrite(BLUE_RELAY, LOW);
    Serial.println("Blue: ON");
  } else if (cmd == "B0") {
    digitalWrite(BLUE_RELAY, HIGH);
    Serial.println("Blue: OFF");
  } else if (cmd == "ALL1") {
    digitalWrite(RED_RELAY, LOW);
    digitalWrite(GREEN_RELAY, LOW);
    digitalWrite(YELLOW_RELAY, LOW);
    digitalWrite(BLUE_RELAY, LOW);
    Serial.println("All: ON");
  } else if (cmd == "ALL0") {
    digitalWrite(RED_RELAY, HIGH);
    digitalWrite(GREEN_RELAY, HIGH);
    digitalWrite(YELLOW_RELAY, HIGH);
    digitalWrite(BLUE_RELAY, HIGH);
    Serial.println("All: OFF");
  } else if (cmd == "STATUS") {
    Serial.print("Red:");
    Serial.print(digitalRead(RED_RELAY) == LOW ? "ON" : "OFF");
    Serial.print(" Green:");
    Serial.print(digitalRead(GREEN_RELAY) == LOW ? "ON" : "OFF");
    Serial.print(" Yellow:");
    Serial.print(digitalRead(YELLOW_RELAY) == LOW ? "ON" : "OFF");
    Serial.print(" Blue:");
    Serial.println(digitalRead(BLUE_RELAY) == LOW ? "ON" : "OFF");
  } else {
    Serial.println("ERROR: Unknown command");
  }
}
