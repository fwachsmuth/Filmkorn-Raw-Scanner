// Pin levels are 0..255. Both motor pins HIGH means the bridge is braking.
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <initializer_list>

using byte = uint8_t;
#define F(s) s
#define min(a,b) ((a) < (b) ? (a) : (b))
#define ATOMIC_BLOCK(mode) if (true)
#define CHECK(expr) do { if (!(expr)) { std::fprintf(stderr, "line %d: %s\n", __LINE__, #expr); std::exit(1); } } while (0)
enum { LOW, HIGH, OUTPUT, INPUT, FALLING, A0 = 14, A1, A2, A3, A4, A5, A6, A7 };
int MCUSR, TCCR0B, EIFR, pins[24], adc[24], steps;
uint32_t ticks, stopAt, ackAt, filmAt, configureAt;
bool remoteStop, pulses, armAfterConfigure;
void (*eye)();

void pinMode(int, int) {}
void sei() {}
void digitalWrite(int pin, int value) { pins[pin] = value * 255; }
void analogWrite(int pin, int value) { pins[pin] = value; }
int digitalPinToInterrupt(int pin) { return pin; }
void attachInterrupt(int, void (*fn)(), int) { eye = fn; ++steps; }
void detachInterrupt(int) { eye = nullptr; }
long map(long x, long a, long b, long c, long d) { return (x-a)*(d-c)/(b-a)+c; }
uint32_t millis() { return ticks; }
void delay(unsigned long duration);
int analogRead(int pin);
int digitalRead(int pin);
struct {
  void begin(int) {}
  template<class T> void print(T) {}
  template<class T> void println(T) {}
} Serial;
struct {
  int read(int) { return 0; }
  void update(int, int) { delay(4 * 64); }
} EEPROM;
struct {
  void begin(int) {}
  void onRequest(void (*)()) {}
  void onReceive(void (*)(int)) {}
  uint8_t data[32];
  int index, size;
  int read() { return data[index++]; }
  int available() { return size - index; }
  void write(uint8_t *src, int n) { std::memcpy(data, src, n); }
} Wire;

#include "controller.inc"

void send(std::initializer_list<uint8_t> bytes) {
  Wire.index = 0;
  Wire.size = bytes.size();
  std::memcpy(Wire.data, bytes.begin(), bytes.size());
  i2cReceive(Wire.size);
}

void packet(Command command, uint32_t token, uint16_t extra = 0) {
  Wire.index = 0;
  Wire.size = command == CMD_READY_FRAME || command == CMD_CONFIGURE ? 8 : 6;
  Wire.data[0] = command;
  std::memcpy(&Wire.data[1], &token, 4);
  std::memcpy(&Wire.data[5], &extra, 2);
  Wire.data[Wire.size - 1] = crc8(Wire.data, Wire.size - 1);
  i2cReceive(Wire.size);
}

void delay(unsigned long duration) {
  ticks += duration;
  if (configureAt && ticks >= configureAt) {
    configureAt = 0;
    packet(CMD_CONFIGURE, 2000, 100);
    if (armAfterConfigure) packet(CMD_ARM, 2000);
  }
  if (filmAt && ticks >= filmAt) {
    pins[FILM_END_PIN] = HIGH;
    filmAt = 0;
  }
  if (remoteStop && stopAt && ticks >= stopAt) {
    stopAt = 0;
    send({CMD_REMOTE_BUTTON, STOP, uint8_t(~STOP)});
  }
  if (ackAt && ticks >= ackAt) {
    ackAt = 0;
    packet(CMD_ACK_STOP, transportToken);
  }
}

int analogRead(int pin) {
  if (pin == BUTTONS_B_PIN && stopAt && ticks >= stopAt && ticks - stopAt < 80 * 64)
    return 1023;
  return adc[pin];
}

int digitalRead(int pin) {
  if (pin != EYE_PIN) return pins[pin];
  delay(64);
  return pulses && (ticks / (25 * 64)) % 2;
}

void panel(int a = 0, int b = 0) {
  adc[BUTTONS_A_PIN] = a;
  adc[BUTTONS_B_PIN] = b;
  loop();
}

void braked() {
  CHECK(pins[MOTOR_A_PIN] == 255 && pins[MOTOR_B_PIN] == 255);
  CHECK(motorState == STOPPED && !singleStepInProgress && !eye && !remoteRun);
}

bool emptyGate() {
  send({CMD_TRANSPORT_STATUS});
  i2cRequest();
  CHECK(Wire.data[0] == CMD_TRANSPORT_STATUS && Wire.data[12] == crc8(Wire.data, 12));
  return Wire.data[1] & 128;
}

void startScan() {
  panel(0, 50);
  CHECK(nextPiCmd == CMD_START_SCAN && isScanning);
  panel();
  packet(CMD_READY_FRAME, transportToken, frameSequence);
  CHECK(piIsReady);
}

void filmFor(bool present, int ms) {
  pins[FILM_END_PIN] = present != (filmEndSensorMode == FILMEND_INVERTED);
  for (int i = 0; i < ms; i += 10) panel();
}

// At 90 ms per frame, the 113th sample is 10.08 s after the first.
constexpr int stableFrames = 113;

void scanFrames(bool present, int count) {
  pins[FILM_END_PIN] = present;
  for (int i = 0; i < count; ++i) {
    panel();
    CHECK(isScanning && eye && !filmEjectAdvances);
    delay(80 * 64);
    eye();
    CHECK(nextPiCmd == CMD_SHOOT_RAW && !scanFault);
    packet(CMD_READY_FRAME, transportToken, frameSequence + 1);
  }
}

void positionForward() {
  panel(0, 310);
  CHECK(eye);
  delay(80 * 64);
  eye();
  braked();
  panel();
}

// Exercise the real Wire callbacks from Python, including failed reads and writes.
void paired() {
  int n, a, b;
  while (std::scanf("%d", &n) == 1) {
    if (n == 0) {
      CHECK(std::scanf("%d%d", &a, &b) == 2);
      if (a == -1) {
        pins[FILM_END_PIN] = b;
        panel();
      } else if (a == -2) {
        CHECK(eye);
        delay(b * TIMER0_PRESCALER_SCALE);
        eye();
        braked();
      } else panel(a,b);
    } else {
      Wire.index = 0;
      Wire.size = n < 0 ? 1 : n;
      for (int i = 0; i < Wire.size; ++i) {
        CHECK(std::scanf("%d", &a) == 1);
        Wire.data[i] = a;
      }
      i2cReceive(Wire.size);
      if (n < 0) i2cRequest();
    }
    std::printf("%d %d %d %d %u %d", menuState, menuSelected, motorState, nextPiCmd, ticks, steps);
    for (int i = 0; i < -n; ++i) std::printf(" %d", Wire.data[i]);
    std::puts("");
    std::fflush(stdout);
  }
}

int main(int argc, char **argv) {
  CHECK(argc == 2);
  pins[FILM_END_PIN] = HIGH;
  adc[CONT_RUN_POT] = 400;
  adc[SINGLE_STEP_POT] = 900;
  setup();
  delay(900 * 64);
  if (!std::strcmp(argv[1], "paired")) {
    panel();
    paired();
    return 0;
  }
  if (!std::strcmp(argv[1], "standby")) {
    // A key held through power cycling, even STOP, needs a release first.
    for (int i = 0; i < 200; ++i) panel(0, 1023);
    CHECK(panelEvent == CMD_STANDBY);
    panel();
    send({CMD_REMOTE_BUTTON, SCAN, uint8_t(~SCAN)});
    packet(CMD_ARM, 1000);
    packet(CMD_READY_FRAME, 1000);
    panel(19, 27);
    panel(400, 900);
    panel();
    stopAt = ticks + 5 * 64;  // Only the second ADC sample sees STOP.
    panel();
    stopAt = 0;
    CHECK(panelEvent == CMD_STANDBY && !armed && !remotePending);
    panel(0, 50);
    CHECK(panelEvent == CMD_WAKE);
    for (int i = 0; i < 200; ++i) panel(1023);
    panel();
    CHECK(panelEvent == CMD_WAKE && !isScanning && !steps && !lightHeld);
    CHECK(!pins[LAMP_PIN] && !pins[FAN_PIN] && menuState == MENU_IDLE);
    braked();
    return 0;
  }
  panel(0, 50);
  CHECK(!isScanning && !lampMode && !steps && !armed);
  packet(CMD_CONFIGURE, 1000, 100);
  CHECK(!armed);
  packet(CMD_ARM, 1000);
  CHECK(armed);
  panel(0, 140);
  CHECK(motorState == STOPPED);
  Wire.index = 0;
  Wire.size = 10;
  Wire.data[0] = CMD_PANEL_ACK;
  uint32_t session = 1000;
  std::memcpy(&Wire.data[1], &session, 4);
  std::memset(&Wire.data[5], 0, 4);
  Wire.data[9] = crc8(Wire.data, 9);
  i2cReceive(Wire.size);
  CHECK(!panelEvent);
  panel();
  panel();
  i2cRequest();
  const char *test = argv[1];
  if (!std::strcmp(test, "eeprom-bounds")) {
    send({CMD_EEPROM_WRITE_CHUNK, 3, 250, 1, 2});
    CHECK(!eepromWritePending);
    uint8_t bytes[] = {3, 250, 1};
    uint8_t checksum = crc8(bytes, 3);
    send({CMD_EEPROM_WRITE_CHECKED, 3, 249, 1, checksum});
    CHECK(!eepromWritePending);
    send({CMD_EEPROM_WRITE_CHECKED, 3, 250, 1, checksum});
    CHECK(eepromWritePending && eepromWriteOffset == 1018 && eepromWriteLen == 1);
    send({CMD_EEPROM_WIPE});
    CHECK(eepromWriteOffset == 1018);
    loop();
    CHECK(!eepromWritePending);
  } else if (!std::strcmp(test, "empty-gate")) {
    filmFor(false, 50);
    CHECK(!emptyGate());
    filmFor(true, 10);
    CHECK(nextPiCmd == CMD_SHOW_READY_TO_SCAN);
    panel(1023);  // Lamp replaces the film notification before the Pi polls.
    CHECK(nextPiCmd == CMD_LAMP_ON && !emptyGate());
    i2cRequest();
    panel();
    CHECK(!emptyGate());
    filmFor(false, 10);
    CHECK(!emptyGate() && emptyGate());
    filmFor(true, 10);
    filmFor(false, 10);
    CHECK(!emptyGate() && emptyGate());
    setLampMode(false);
    setLampMode(true);
    CHECK(!emptyGate() && emptyGate());
    positionForward();
    CHECK(!emptyGate() && emptyGate());
    panel(0, 140);
    panel();
    i2cRequest();
    CHECK(motorState == FWD && !emptyGate() && !emptyGate());
    stopMotor();
    CHECK(!emptyGate() && emptyGate());
    filmEndSensorMode = FILMEND_INVERTED;
    CHECK(!emptyGate());
    filmFor(false, 10);
    CHECK(!emptyGate() && emptyGate());
    filmEndSensorMode = FILMEND_NONE;
    CHECK(!emptyGate() && !emptyGate());
  } else if (!std::strcmp(test, "wind-light")) {
    positionForward();
    CHECK(!lampMode);
    panel(140);
    CHECK(motorState == REV && !lampMode);
    panel();
    panel(0, 140);
    CHECK(motorState == FWD && lampMode && pins[LAMP_PIN] && pins[FAN_PIN] && !emptyGate());
    panel();
    panel(1023);  // Manual off before the Pi polls.
    CHECK(!lampMode && !pins[LAMP_PIN] && !pins[FAN_PIN]);
    i2cRequest();
    CHECK(Wire.data[0] == CMD_LAMP_OFF);
    panel();
    panel(0, 140);  // Already winding.
    filmFor(false, 600);
    filmFor(true, 600);
    CHECK(motorState == FWD && !lampMode);
    panel(0, 1023);
    braked();
    panel();
    panel(0, 140);
    CHECK(lampMode && motorState == FWD);
    i2cRequest();
    CHECK(Wire.data[0] == CMD_LAMP_ON);
    i2cRequest();
    CHECK(Wire.data[0] == CMD_SHOW_READY_TO_SCAN);
    panel(0, 1023);
    braked();
    panel();
    panel(310);  // Keep the existing zoom on a new run.
    panel();
    panel(0, 140);
    i2cRequest();
    CHECK(Wire.data[0] == CMD_Z3_1);
    i2cRequest();
    CHECK(Wire.data[0] != CMD_LAMP_ON && zoomMode == Z3_1);
  } else if (!std::strcmp(test, "wind-remote")) {
    pins[FILM_END_PIN] = LOW;
    filmAt = ticks + 25 * 64;
    send({CMD_REMOTE_BUTTON, RUNFWD, uint8_t(~RUNFWD)});
    panel();
    CHECK(remoteRun && motorState == FWD && lampMode && !emptyGate());
    delay(1000 * 64);  // No heartbeat or command poll.
    panel();
    braked();
    i2cRequest();
    CHECK(Wire.data[0] == CMD_LAMP_ON);
  } else if (!std::strcmp(test, "wind-scan")) {
    for (bool forward : {false, true}) {
      panel(forward ? 0 : 140, forward ? 140 : 0);
      CHECK(motorState == (forward ? FWD : REV));
      panel();
      panel(0, 50);
      braked();
      CHECK(!isScanning && lampMode == forward && nextPiCmd != CMD_START_SCAN && !steps);
      panel();
    }
    startScan();
    panel();
    CHECK(eye && pins[MOTOR_A_PIN] == 119 && pins[MOTOR_B_PIN] == 0);
    delay(80 * 64);
    eye();
    panel();
    braked();
    CHECK(nextPiCmd == CMD_SHOOT_RAW && steps == 1);
  } else if (!std::strcmp(test, "first-edge") || !std::strcmp(test, "partial-abort")) {
    if (!std::strcmp(test, "partial-abort")) {
      positionForward();
      startScan();
      panel();
      delay(115 * 64);
      packet(CMD_ABORT_SCAN, transportToken);
      panel();
      braked();
      panel();
    }
    startScan();
    panel();
    CHECK(eye);
    // Reproduce the 9.6875 ms interval measured after an interrupted advance.
    delay(620);
    eye();
    braked();
    CHECK(nextPiCmd == CMD_SHOOT_RAW && !scanFault && lastStepTicks == 0);
    packet(CMD_READY_FRAME, transportToken, frameSequence + 1);
    panel();
    CHECK(eye);
    delay(130 * 64);
    eye();
    CHECK(nextPiCmd == CMD_SHOOT_RAW && lastStepTicks == 130 * 64);
    packet(CMD_READY_FRAME, transportToken, frameSequence + 1);
    panel();
    CHECK(eye);
    delay(620);
    eye();
    braked();
    CHECK(scanFault && nextPiCmd != CMD_SHOOT_RAW);
  } else if (!std::strcmp(test, "partial-timeout")) {
    startScan();
    panel();
    CHECK(eye);
    delay(2000 * 64);
    panel();
    braked();
    CHECK(scanFault && nextPiCmd == CMD_STOP_SCAN && !isScanning);
  } else if (!std::strcmp(test, "direction-change")) {
    positionForward();
    panel(50);
    CHECK(eye);
    delay(64);
    eye();
    braked();
    panel();
    startScan();
    panel();
    CHECK(eye);
    delay(64);
    eye();
    braked();
    CHECK(nextPiCmd == CMD_SHOOT_RAW && !scanFault && lastStepTicks == 0);
  } else if (!std::strcmp(test, "threshold")) {
    for (uint32_t duration : {639, 640, 641}) {
      panel(0, 140);
      panel(0, 1023);
      panel();
      startScan();
      panel();
      CHECK(eye);
      delay(0);
      eye();
      braked();
      CHECK(nextPiCmd == CMD_SHOOT_RAW && !scanFault && lastStepTicks == 0);
      packet(CMD_READY_FRAME, transportToken, frameSequence + 1);
      panel();
      CHECK(eye);
      delay(duration);
      eye();
      braked();
      CHECK(scanFault == (duration < 640));
      if (scanFault) panel();
      send({CMD_STEP_TIMING});
      i2cRequest();
      uint32_t observed;
      std::memcpy(&observed, Wire.data + 6, 4);
      CHECK(Wire.data[0] == CMD_STEP_TIMING && crc8(Wire.data, 10) == Wire.data[10]);
      CHECK(observed == duration && Wire.data[2] == 119 && Wire.data[3] == 195);
      CHECK(bool(Wire.data[1] & 4) == scanFault && !(Wire.data[1] & 3));
      CHECK(nextPiCmd == (scanFault ? CMD_STOP_SCAN : CMD_SHOOT_RAW));
      packet(scanFault ? CMD_ACK_STOP : CMD_ABORT_SCAN, transportToken);
      panel();
      panel();
    }
  } else if (!std::strcmp(test, "speed-pots")) {
    motorMinDuty = 174;
    for (bool forward : {true, false}) {
      for (int wind : {0, 256, 512, 768, 1023}) {
        for (int step : {0, 256, 512, 768, 1023}) {
          adc[CONT_RUN_POT] = wind;
          adc[SINGLE_STEP_POT] = step;
          panel();
          panel(forward ? 0 : 140, forward ? 140 : 0);
          CHECK(pins[forward ? MOTOR_A_PIN : MOTOR_B_PIN] == 255 - wind * 81 / 1023);
          panel(0, 1023);
          braked();
          panel();
          startScan();
          // Both a short positioning move and ordinary full turns.
          for (int ms : {step == 512 ? 35 : 1, 154, 138, 138}) {
            panel();
            CHECK(eye && pins[MOTOR_A_PIN] == 255 - step * 81 / 1023);
            delay(ms * 64);
            eye();
            braked();
            CHECK(nextPiCmd == CMD_SHOOT_RAW && !scanFault);
            packet(CMD_READY_FRAME, transportToken, frameSequence + 1);
          }
          // A missed pulse must still stop the roll once full turns are known.
          panel();
          CHECK(eye);
          delay(276 * 64);
          eye();
          CHECK(scanFault && nextPiCmd != CMD_SHOOT_RAW);
          ackAt = ticks + 20 * 64;
          panel();
          braked();
          CHECK(!isScanning && !lampMode);
        }
      }
    }
  } else if (!std::strcmp(test, "speed-change")) {
    motorMinDuty = 174;
    adc[SINGLE_STEP_POT] = 1023;
    positionForward();
    startScan();
    panel();
    CHECK(eye && pins[MOTOR_A_PIN] == 174);
    delay(150 * 64);
    eye();
    adc[SINGLE_STEP_POT] = 0;
    panel();
    packet(CMD_READY_FRAME, transportToken, frameSequence + 1);
    panel();
    CHECK(eye && pins[MOTOR_A_PIN] == 255);
    delay(70 * 64);
    eye();
    CHECK(nextPiCmd == CMD_SHOOT_RAW && !scanFault);
    // Changing only the winding speed must leave the step reference intact.
    adc[CONT_RUN_POT] = 0;
    panel();
    packet(CMD_READY_FRAME, transportToken, frameSequence + 1);
    panel();
    CHECK(eye && pins[MOTOR_A_PIN] == 255);
    delay(140 * 64);
    eye();
    braked();
    CHECK(scanFault && nextPiCmd != CMD_SHOOT_RAW);
  } else if (!std::strcmp(test, "held-stop")) {
    for (bool forward : {true, false}) {
      for (int button : {140, forward ? 310 : 50}) {
        panel(forward ? 0 : button, forward ? button : 0);
        CHECK(motorState != STOPPED || eye);
        panel(0, 1023);
        braked();
        panel();
      }
    }
  } else if (!std::strcmp(test, "ramp")) {
    for (bool remote : {false, true}) {
      remoteStop = remote;
      stopAt = ticks + 25 * 64;
      panel(0, 140);
      braked();
      CHECK(!lampMode);
      delay(100 * 64);
      panel();
      braked();
    }
  } else if (!std::strcmp(test, "reverse")) {
    panel(140);
    panel();
    stopAt = ticks + 50 * 64;
    panel(0, 140);
    braked();
  } else if (!std::strcmp(test, "reverse-setup") || !std::strcmp(test, "reverse-arm")) {
    armAfterConfigure = !std::strcmp(test, "reverse-arm");
    panel(140);
    panel();
    CHECK(motorState == REV);
    configureAt = ticks + 100 * 64;
    panel(0, 140);
    CHECK(panelEvent == CMD_NEEDS_SETUP && armed == armAfterConfigure);
    braked();
  } else if (!std::strcmp(test, "release-reverse")) {
    send({CMD_REMOTE_BUTTON, RUNREV, uint8_t(~RUNREV)});
    panel();
    panel();
    CHECK(motorState == REV && remoteRun);
    send({CMD_REMOTE_BUTTON, REMOTE_RELEASE, uint8_t(~REMOTE_RELEASE)});
    panel(0, 140);
    braked();
    panel();
    panel(0, 140);
    CHECK(motorState == FWD && !remoteRun);
  } else if (!std::strcmp(test, "calibration")) {
    motorMinDuty = 174;
    for (int when : {20, 150, 360, 4000}) {
      pulses = when != 20;
      remoteStop = when == 150;
      uint32_t start = ticks;
      stopAt = start + when * 64;
      calibrateMotor();
      braked();
      CHECK(ticks - start <= (when + 15) * 64UL);
      CHECK(calibrationResult == 255 && motorMinDuty == 174 && nextPiCmd == CMD_MOTOR_CALIB_RESULT);
      i2cRequest();
      CHECK(Wire.data[0] == CMD_MOTOR_CALIB_RESULT && Wire.data[1] == 255 && Wire.data[2] == 0);
      CHECK(Wire.data[3] == crc8(Wire.data, 3));
      delay(100 * 64);
      panel();
    }
    stopAt = 0;
    calibrateMotor();
    braked();
    CHECK(motorMinDuty == 45 && calibrationResult == 45);
    i2cRequest();
    CHECK(Wire.data[0] == CMD_MOTOR_CALIB_RESULT && Wire.data[1] == 45 && Wire.data[2] == 210);
    CHECK(Wire.data[3] == crc8(Wire.data, 3));
  } else if (!std::strcmp(test, "menu-reject")) {
    panel(0, 50);
    panel();
    CHECK(isScanning && lampMode && nextPiCmd == CMD_START_SCAN);
    packet(CMD_SCAN_REJECTED, transportToken);
    panel();
    braked();
    CHECK(!steps && !isScanning && !lampMode && nextPiCmd == CMD_NONE);
    startScan();
    panel();
    CHECK(steps == 1 && eye);
  } else if (!std::strcmp(test, "threading") || !std::strcmp(test, "inverted")) {
    if (!std::strcmp(test, "inverted")) filmEndSensorMode = FILMEND_INVERTED;
    filmFor(false, 600);
    panel(0, 140);
    CHECK(!lampMode);
    // Keep bouncing past the old 30-second timer.
    for (int i = 0; i < 10; ++i) {
      filmFor(true, 10000);  // 9.99 seconds between the first and last samples.
      CHECK(!filmEndArmed && lampMode);
      filmFor(false, 800);
      CHECK(motorState == FWD && pins[MOTOR_A_PIN] > 0);
    }
    filmFor(true, 10000);
    CHECK(!filmEndArmed);
    filmFor(true, 10);
    CHECK(filmEndArmed);
    filmFor(false, 500);
    CHECK(motorState == FWD);
    filmFor(true, 20);
    filmFor(false, 510);
    braked();
    panel(0, 140);
    filmFor(true, 200);
    filmFor(false, 1000);
    CHECK(motorState == FWD);
    panel(0, 1023);
    braked();
  } else if (!std::strcmp(test, "short-roll")) {
    panel(0, 140);
    filmFor(true, 10010);
    filmFor(false, 510);
    braked();
    filmFor(true, 100);
    panel(140);
    panel();
    CHECK(motorState == REV);
    filmFor(false, 510);
    braked();
  } else if (!std::strcmp(test, "film-wrap")) {
    panel(0, 140);
    ticks = UINT32_MAX - 1000 * 64;
    filmFor(true, 1500);
    filmFor(false, 900);
    CHECK(motorState == FWD);
    ticks = UINT32_MAX - 10200 * 64;
    filmFor(true, 10010);
    filmFor(false, 500);
    CHECK(motorState == FWD);
    filmFor(false, 10);
    braked();
  } else if (!std::strcmp(test, "disabled")) {
    filmEndSensorMode = FILMEND_NONE;
    panel(0, 140);
    CHECK(lampMode);
    filmFor(true, 10500);
    filmFor(false, 1000);
    CHECK(motorState == FWD);
    panel(0, 1023);
    panel();
    startScan();
    scanFrames(true, stableFrames);
    scanFrames(false, 40);
    CHECK(!scanExtraFrames && !scanFilmEndCount);
  } else if (!std::strcmp(test, "scan-bounce")) {
    startScan();
    for (int i = 0; i < 3; ++i) {
      scanFrames(true, 110);
      scanFrames(false, 32);
    }
    CHECK(!scanExtraFrames && !scanFilmEndCount);
    scanFrames(true, stableFrames);
    scanFrames(false, 2);
    CHECK(!scanExtraFrames);
    scanFrames(false, 1);
    CHECK(scanExtraFrames == 25);
  } else if (!std::strcmp(test, "scan-return")) {
    startScan();
    scanFrames(true, stableFrames);
    scanFrames(false, 3);
    scanFrames(true, 3);
    CHECK(!scanExtraFrames);
    scanFrames(true, 30);
    scanFrames(false, 3);
    CHECK(scanExtraFrames == 25);
  } else if (!std::strcmp(test, "tail") || !std::strcmp(test, "tail-return") ||
             !std::strcmp(test, "return-at-stop") || !std::strcmp(test, "return-at-eject")) {
    startScan();
    scanFrames(true, stableFrames);
    scanFrames(false, 3);
    scanFrames(true, 1);  // One bounce must not restart the tail.
    scanFrames(false, 23);
    CHECK(steps == stableFrames + 2 + 25 && scanExtraFrames == 1);
    if (!std::strcmp(test, "tail-return")) {
      scanFrames(true, 3);
      CHECK(!scanExtraFrames);
    } else {
      if (!std::strcmp(test, "return-at-stop")) filmAt = ticks + 50 * 64;
      ackAt = ticks + 120 * 64;
      panel();
      CHECK(!isScanning && !lampMode && !ackAt);
      int advances = 15;
      if (!std::strcmp(test, "return-at-stop")) advances = 0;
      if (!std::strcmp(test, "return-at-eject")) advances = 1;
      for (int i = 0; i < advances; ++i) {
        CHECK(eye);
        if (advances == 1) pins[FILM_END_PIN] = HIGH;
        delay(80 * 64);
        eye();
        panel();
      }
      braked();
      CHECK(!filmEjectAdvances && steps == stableFrames + 27 + advances);
    }
  } else if (!std::strcmp(test, "eject")) {
    for (bool remote : {false, true}) {
      startScan();
      pins[FILM_END_PIN] = LOW;
      scanExtraFrames = 1;
      remoteStop = remote;
      stopAt = ticks + 200 * 64;
      ackAt = ticks + 500 * 64;
      panel();
      panel();
      braked();
      CHECK(!filmEjectAdvances && !steps && !isScanning && !lampMode && !ackAt);
    }
  } else if (!std::strcmp(test, "wrap")) {
    panel(0, 140);
    ticks = 0xfffffff0;
    panel();
    panel(0, 1023);
    braked();
  } else if (!std::strcmp(test, "debounce")) {
    startScan();
    stopAt = ticks + 5 * 64;
    ackAt = ticks + 30 * 64;
    panel();
    braked();
    CHECK(!steps && !isScanning && !lampMode);
  } else if (!std::strcmp(test, "eeprom")) {
    panel(0, 140);
    eepromWriteLen = 28;
    eepromWritePending = true;
    stopAt = ticks + 10 * 64;
    panel();
    braked();
  } else if (!std::strcmp(test, "normal")) {
    panel(0, 140);
    panel();
    panel(140);
    CHECK(motorState == REV && pins[MOTOR_B_PIN] == 195);
    panel();
    panel(0, 1023);
    panel();
    startScan();
    pins[FILM_END_PIN] = LOW;
    scanExtraFrames = 1;
    ackAt = ticks + 20 * 64;
    panel();
    for (int i = 0; i < 15; ++i) {
      CHECK(eye && !isScanning);
      delay(80 * 64);
      eye();
      panel();
    }
    braked();
    CHECK(steps == 15 && !filmEjectAdvances);
    for (int i = 0; i < 205; ++i) panel(0, 1023);
    CHECK(menuState == MENU_MAIN);
  } else if (!std::strcmp(test, "early") || !std::strcmp(test, "missed")) {
    positionForward();
    startScan();
    panel();
    if (!std::strcmp(test, "missed")) {
      delay(80 * 64);
      eye();
      CHECK(nextPiCmd == CMD_SHOOT_RAW);
      packet(CMD_READY_FRAME, transportToken, frameSequence + 1);
      panel();
      delay(160 * 64);
    } else delay(64);
    eye();
    braked();
    CHECK(scanFault && nextPiCmd != CMD_SHOOT_RAW);
    panel();
    CHECK(nextPiCmd == CMD_STOP_SCAN && !isScanning && !lampMode);
  } else if (!std::strcmp(test, "sticky-stop")) {
    startScan();
    panel();
    panel(0, 1023);
    pins[FILM_END_PIN] = LOW;
    delay(2000 * 64);
    panel();
    panel(0, 50);
    CHECK(nextPiCmd == CMD_STOP_SCAN && !isScanning && !lampMode);
    packet(CMD_ACK_STOP, transportToken - 1);
    CHECK(nextPiCmd == CMD_STOP_SCAN);
    packet(CMD_ACK_STOP, transportToken);
    CHECK(nextPiCmd == CMD_NONE);
  } else if (!std::strcmp(test, "disconnect")) {
    for (bool shoot : {false, true}) {
      if (shoot) {
        startScan();
        panel();
        delay(80 * 64);
        eye();
      } else panel(0, 50);
      CHECK(isScanning && lampMode);
      delay(15001 * 64);
      panel();
      braked();
      CHECK(scanFault && !isScanning && !lampMode && nextPiCmd == CMD_STOP_SCAN);
      packet(CMD_ACK_STOP, transportToken);
      panel();
    }
  } else if (!std::strcmp(test, "abort")) {
    for (bool moving : {false, true}) {
      startScan();
      if (moving) panel();
      packet(CMD_SCAN_REJECTED, transportToken);
      CHECK(isScanning);
      packet(CMD_ABORT_SCAN, transportToken - 1);
      CHECK(isScanning);
      packet(CMD_ABORT_SCAN, transportToken);
      CHECK(!isScanning && !lampMode && !piIsReady && !eye);
      CHECK(pins[MOTOR_A_PIN] == 255 && pins[MOTOR_B_PIN] == 255);
      panel();
      panel();
      braked();
    }
  } else if (!std::strcmp(test, "setup")) {
    packet(CMD_CONFIGURE, 2000, 174 | (1 << 8));
    panel(0, 140);
    i2cRequest();
    CHECK(Wire.data[0] == CMD_NEEDS_SETUP && motorState == STOPPED);
    packet(CMD_ARM, 1000);
    CHECK(!armed);
    send({CMD_TRANSPORT_STATUS});
    i2cRequest();
    CHECK(Wire.data[2] == 174 && Wire.data[3] == 1 && crc8(Wire.data, 12) == Wire.data[12]);
    packet(CMD_ARM, 2000);
    CHECK(armed && motorMinDuty == 174 && filmEndSensorMode == 1);
  } else CHECK(false);
}
