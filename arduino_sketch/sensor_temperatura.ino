const int PINO_SENSOR = A0;
const float LIMITE_GRAUS = 30.0;

void setup() {
  Serial.begin(9600);
}

void loop() {
  int leitura = analogRead(PINO_SENSOR);
  float tensao = leitura * (5.0 / 1023.0);
  float temperaturaC = tensao * 100.0;

  Serial.print("Temp: ");
  Serial.print(temperaturaC, 1);
  Serial.print(" C | ");

  if (temperaturaC >= LIMITE_GRAUS) {
    Serial.println("ESQUENTOU");
  } else {
    Serial.println("NORMAL");
  }

  delay(500);
}
