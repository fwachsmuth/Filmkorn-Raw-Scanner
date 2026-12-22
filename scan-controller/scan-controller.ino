/*
 * Controller for the Noris based Film Scanner
 */

#include <avr/io.h>
#include <util/atomic.h>
#include <Wire.h>
#include <EEPROM.h>

#define EEPROM_CALIB_ADDR  0    // uint8_t motorMinDuty
#define EEPROM_MAGIC_ADDR  1    // magic byte to detect valid calibration data
#define EEPROM_CALIB_MAGIC 0xA5
#define EEPROM_BACKUP_MAGIC       0xC7
// Layout within the backup region (starting at EEPROM addr 5):
// [magic:1][len_lsb:1][len_msb:1][TLV...]
// Wipe = overwrite magic byte (offset 0 in region = absolute addr 5) with 0x00
#define EEPROM_BACKUP_BASE_ADDR   5     // backup region starts here

const byte SLAVE_ADDRESS = 42; // Our i2c address here
/*
i2c Setup:
The Raspi is the i2c Master (it can only be a master, and it isn't even running i2c, but SMBus.)
It polls the Arduino periodically for next thing to do, which is served by the i2cRequest() fuction, attached to the 
i2c ISR via `Wire.onRequest(i2cRequest);`in setup().

The response the Arduino sends is usually just one byte right now.
*/

// Define the Control Buttons
enum ControlButton {
  NONE,   // No Button pressed
  ZOOM,   // Toggle
  LIGHT,  // Toggle
  RUNREV, // Radio
  REV1,   // Push
  STOP,   // Radio
  FWD1,   // Push
  RUNFWD, // Radio
  SCAN,   // Radio
  LIGHT_HOLD,
  STOP_HOLD
};

// Define the motor states
enum MotorState : int8_t {
  REV = -1,
  STOPPED,
  FWD
};

// Define the Hardware wiring
#define EYE_PIN         2 // ISR
#define FILM_END_PIN    3
#define MOTOR_B_PIN     5 // PWM
#define MOTOR_A_PIN     6 // PWM
#define FAN_PIN         8
#define LAMP_PIN        9
#define BUTTONS_A_PIN   A0
#define BUTTONS_B_PIN   A1
#define SINGLE_STEP_POT A2
#define CONT_RUN_POT    A3
#define EXPOSURE_POT    A6
#define REV_PIN         A7   // Board revision: voltage divider 10k to GND, R51 (VCC to A7) per revision

enum Command : uint8_t
{
  CMD_NONE,

  // Arduino to Raspi
  CMD_PING,
  CMD_Z1_1,  // Zoom Level 1:1
  CMD_Z3_1,  // Zoom Level 3:1
  CMD_Z10_1, // Zoom Level 6:1
  CMD_SHOOT_RAW,
  CMD_LAMP_OFF, // needs to stay at an even number
  CMD_LAMP_ON,
  CMD_START_SCAN,
  CMD_STOP_SCAN,
  CMD_SET_EXP, // set new exposure time per trimpot position
  CMD_SHOW_INSERT_FILM,
  CMD_SHOW_READY_TO_SCAN,
  CMD_SET_INITVALUES, // get load state and exposure pot value (both only get send when they change)
  CMD_UPDATE_ENTER,
  CMD_UPDATE_PREV,
  CMD_UPDATE_NEXT,
  CMD_UPDATE_CONFIRM,
  CMD_UPDATE_CANCEL,
  CMD_PAIRING_ENTER,
  CMD_PAIRING_EXIT,
  CMD_PAIRING_CANCEL,
  CMD_LOGS_ENTER,
  CMD_LOGS_EXIT,
  CMD_UNPAIR_ENTER,
  CMD_UNPAIR_PREV,
  CMD_UNPAIR_NEXT,
  CMD_UNPAIR_CONFIRM,
  CMD_UNPAIR_CANCEL,
  CMD_AWB_ENTER = 30,
  CMD_AWB_PREV = 31,
  CMD_AWB_NEXT = 32,
  CMD_AWB_CONFIRM = 33,
  CMD_AWB_CANCEL = 34,
  CMD_TARGET_ENTER = 35,
  CMD_TARGET_PREV = 36,
  CMD_TARGET_NEXT = 37,
  CMD_TARGET_CONFIRM = 38,
  CMD_TARGET_CANCEL = 39,
  CMD_MENU_ENTER = 40,
  CMD_MENU_EXIT = 41,
  CMD_MENU_PREV = 42,
  CMD_MENU_NEXT = 43,
  CMD_MENU_SELECT = 44,
  CMD_WIFI_ENTER = 45,
  CMD_WIFI_PREV = 46,
  CMD_WIFI_NEXT = 47,
  CMD_WIFI_CONFIRM = 48,
  CMD_WIFI_CANCEL = 49,
  // EEPROM dotfile backup (bidirectional)
  CMD_EEPROM_WRITE_CHECKED = 150,
  CMD_EEPROM_WRITE_CHUNK = 55,   // Pi → Arduino: [offset_hi, offset_lo, data...]
  CMD_EEPROM_READ_REQUEST = 56,  // Pi → Arduino: [offset_hi, offset_lo, length]
  CMD_EEPROM_WIPE = 57,          // Pi → Arduino: wipe backup magic byte
  CMD_EEPROM_DATA = 58,          // Arduino → Pi: buffered read data (follows CMD_EEPROM_READ_REQUEST)
  CMD_EEPROM_READ_CHECKED = 80,  // [offset_hi, offset_lo, length, tag]
  CMD_EEPROM_REPLY = 81,         // [tag, offset_hi, offset_lo, data..., CRC-8] or BUSY

  // Motor calibration (bidirectional)
  CMD_CALIB_MOTOR_START = 61,    // Arduino → Pi: calibration starting (Pi shows status screen, exits menu)
  CMD_MOTOR_CALIB_RESULT = 60,   // Arduino → Pi: [duty, ~duty, CRC-8] with 255 for failure

  // Raspi to Arduino
  // 128 was an unnumbered READY. It must never start the motor.
  CMD_TELL_INITVALUES = 129, // send film load state and exposure pot value (both only get send when they change)
  CMD_ACK_STOP = 130,
  CMD_AWB_EXIT = 131,
  CMD_TARGET_EXIT = 132,
  CMD_TARGET_REENTER = 133,  // Re-enter target mode (used when returning from validation error)
  CMD_WIFI_EXIT = 134,
  CMD_SCAN_REJECTED = 135,   // Pi rejected START_SCAN (e.g. no drive / not paired)

  CMD_LOCALE_ENTER   = 62,   // Arduino → Pi: enter language selection submenu
  CMD_LOCALE_PREV    = 63,   // Arduino → Pi
  CMD_LOCALE_NEXT    = 64,   // Arduino → Pi
  CMD_LOCALE_CONFIRM = 65,   // Arduino → Pi
  CMD_LOCALE_CANCEL  = 66,   // Arduino → Pi
  CMD_LOCALE_EXIT    = 137,  // Pi → Arduino: exit locale submenu

  // Film-end sensor mode (bidirectional)
  CMD_FILMEND_ENTER    = 67,   // Arduino → Pi: enter film-end sensor submenu
  CMD_FILMEND_PREV     = 68,   // Arduino → Pi
  CMD_FILMEND_NEXT     = 69,   // Arduino → Pi
  CMD_FILMEND_CONFIRM  = 70,   // Arduino → Pi
  CMD_FILMEND_CANCEL   = 71,   // Arduino → Pi
  CMD_FILMEND_EXIT     = 138,  // Pi → Arduino: exit film-end sensor submenu

  // Board revision (bidirectional)
  CMD_BOARD_REV        = 73,   // Arduino → Pi: [letter] — board revision letter (ASCII)
  CMD_TOGGLE_EXPOSURE  = 74,   // Arduino → Pi: long LIGHT, with current pot reading
  CMD_REMOTE_ENTER     = 75,
  CMD_REMOTE_PREV      = 76,
  CMD_REMOTE_NEXT      = 77,
  CMD_REMOTE_CONFIRM   = 78,
  CMD_REMOTE_CANCEL    = 79,
  CMD_TELL_BOARD_REV   = 139,  // Pi → Arduino: request board revision
  CMD_REMOTE_BUTTON    = 140,
  CMD_READY_FRAME      = 141,
  CMD_TRANSPORT_STATUS = 142,
  CMD_CONFIGURE        = 143,
  CMD_ARM              = 144,
  CMD_ABORT_SCAN       = 145,
  CMD_STEP_TIMING      = 146,
  CMD_NEEDS_SETUP      = 82
};

enum ZoomMode : uint8_t {
  Z1_1, //  1:1
  Z3_1, //  3:1
  Z10_1 // 10:1
};

enum FilmEndMode {
  FILMEND_NORMAL = 0,    // HIGH = film present, LOW = no film (default)
  FILMEND_INVERTED = 1,  // LOW = film present, HIGH = no film
  FILMEND_NONE = 2       // skip all checks, behave as if film always present
};

enum MenuState {
  MENU_IDLE,      // Normal operation
  MENU_MAIN,      // Main settings menu
  MENU_UPDATE,    // Firmware update submenu
  MENU_PAIRING,   // Pairing submenu
  MENU_AWB,       // White balance submenu
  MENU_TARGET,    // Scan target submenu
  MENU_WIFI,      // WiFi setup submenu
  MENU_LOGS,      // Debug log submenu
  MENU_UNPAIR,    // Factory reset submenu
  MENU_LOCALE,    // Language selection submenu
  MENU_FILMEND,   // Film-end sensor submenu
  MENU_REMOTE     // Private link, physical panel only
};

enum MenuItem {
  MENU_ITEM_LANGUAGE = 0,
  MENU_ITEM_CALIB_MOTOR = 1,
  MENU_ITEM_FILMEND = 2,
  MENU_ITEM_AWB = 3,
  MENU_ITEM_WIFI = 4,
  MENU_ITEM_PAIRING = 5,
  MENU_ITEM_TARGET = 6,
  MENU_ITEM_UPDATE = 7,
  MENU_ITEM_LOGS = 8,
  MENU_ITEM_UNPAIR = 9,
  MENU_ITEM_REMOTE = 10,
  MENU_ITEM_COUNT = 11
};


// Define some global variables
volatile uint8_t motorMinDuty = 100;     // lower bound for pot mapping; updated by calibration
volatile uint8_t calibrationResult = 255;  // Failure, never a motor setting.
volatile uint8_t fps18MotorPower = 0;
uint8_t singleStepMotorPower = 0;
volatile int16_t exposurePot = 0;
volatile int16_t lastSentExposurePot = -100;  // Force the first update.
volatile bool freshExposurePot = false;
volatile bool transportMoved = false;
// Preserve interruptions between checked status reads, even if a panel
// command replaces the film notification before the next Pi poll.
volatile bool gateInterrupted = true;
uint8_t filmLoadState;

bool lastFilmEndState;
bool filmEndState;
bool filmEndLowPending = false;
uint32_t filmEndLowSince = 0;
const uint32_t FILM_PRESENT_MS = 10000;
const uint32_t FILM_ABSENT_MS = 500;
uint32_t filmPresentSince = 0;
bool timingFilmPresence = false;
bool filmEndArmed = false;


int dummyread; // for throw-away ADC reads (avoids multiplex-carryover of S&H cap charges)

volatile bool lampMode = false;
volatile bool lampModeBeforeScan = false;  // saved on SCAN entry, restored on SCAN_REJECTED
volatile bool isScanning = false;
uint8_t scanExtraFrames = 0;  // frames to continue after film end detected
volatile uint8_t filmEjectAdvances = 0;  // advances to eject film after scanning done
volatile bool singleStepInProgress = false;  // true while single-step motor advance is running
volatile uint32_t stepStarted = 0;
uint8_t scanFilmEndCount = 0;  // consecutive film-end reads needed to trigger end-of-roll
uint8_t scanFilmReturnCount = 0;
bool updateMode = false;
bool pairingMode = false;
bool logsMode = false;
bool awbMode = false;
bool targetMode = false;
bool wifiMode = false;
bool localeMode = false;
bool filmEndMenuMode = false;
volatile uint8_t filmEndSensorMode = FILMEND_NORMAL;
volatile bool targetReenterPending = false;
uint32_t pairingModeEnteredAt = 0;
bool pairingCancelPending = false;
uint32_t pairingCancelSentAt = 0;
uint32_t bootIgnoreUntil = 0;

// Menu system
MenuState menuState = MENU_IDLE;
uint8_t menuSelected = 0;  // Current selection in main menu
bool stopButtonPressed = false;
uint32_t stopButtonPressedAt = 0;
const uint32_t STOP_LONG_PRESS_MS = 2000;  // 2 seconds
const uint32_t LIGHT_LONG_PRESS_MS = 2000;
bool lightHeld = false;
uint32_t lightPressedAt = 0;

volatile bool piIsReady = false;
volatile uint16_t frameSequence = 0;
volatile uint8_t scanCheck = 0;
volatile uint32_t transportToken = 0;  // Pi seed, incremented for each new roll.
volatile bool armed = false;
volatile uint8_t statusRequested = 0;
volatile bool abortPending = false;
volatile bool scanFault = false;
volatile uint32_t lastScanPoll = 0;
volatile uint32_t lastAdvance = 0;
volatile uint16_t startPot = 0;
volatile uint32_t shortestStep, longestStep;
volatile uint32_t lastStepTicks = 0;
volatile uint32_t eyeTicks = UINT32_MAX;
volatile uint16_t eyeSequence = 0;
volatile uint8_t lastStepPower = 0;
// The same mark presents a different falling edge in each direction.
enum ShaftIndex : uint8_t { INDEX_UNKNOWN, INDEX_FORWARD, INDEX_REVERSE };
volatile ShaftIndex shaftIndex = INDEX_UNKNOWN;
volatile ShaftIndex stepDirection = INDEX_FORWARD;

// A zero tag selects the old Pi's raw read protocol. New tags are 0xE0..0xEF.
const uint8_t EEPROM_BUSY = 0xF0;
uint8_t eepromReadBuf[32];
volatile uint8_t eepromReadLen = 0;  // Publish only after the whole reply is ready.
volatile uint8_t eepromReplyRegister = 0;
volatile uint8_t eepromReadTag = 0;
volatile bool eepromReadPending = false;
volatile uint16_t eepromReadPendingOffset = 0;
volatile uint8_t eepromReadPendingLen = 0;
// Deferred write request: set by ISR, consumed by loop() to avoid slow EEPROM writes inside ISR
volatile bool eepromWritePending = false;
uint8_t eepromWriteBuf[32];
uint8_t eepromWriteLen = 0;
volatile uint16_t eepromWriteOffset = 0;

char boardRevision = '?';  // Set once in readAndPrintBoardRevision(), served via CMD_BOARD_REV

/*
 * Board revision is encoded on A7 via voltage divider: 10 kOhm to GND, R51 (VCC to A7) per revision.
 * 3.3 V reference. If A7 is floating (no R51), readings are unstable → report Rev. D.
 * E24 values for R51 per revision (Rev E = first released with this identifier):
 * Revisions:
 * E: 0 R (short)
 * F: 330 R
 * G: 1.1 k
 * H: 2.0 k
 * I: 3.0 k
 * J: 4.3 k
 * K: 5.6 k
 * L: 7.5 k
 * M: 10 k
 * N: 13 k 
 * O: 18 k 
 * P: 24 k, Q: 33 k, R: 56 k, Rev S: not populated (open).
 */
void readAndPrintBoardRevision() {
  const int numSamples = 8;
  const int maxSpread = 120;   // if (max - min) > this, consider A7 floating
  dummyread = analogRead(EXPOSURE_POT);
  int v0 = analogRead(REV_PIN);
  int sum = v0;
  int vmin = v0, vmax = v0;
  for (int i = 1; i < numSamples; i++) {
    dummyread = analogRead(REV_PIN);
    int v = analogRead(REV_PIN);
    sum += v;
    if (v < vmin) vmin = v;
    if (v > vmax) vmax = v;
  }
  int mean = sum / numSamples;
  if (vmax - vmin > maxSpread) {
    boardRevision = 'D';
    Serial.println(F("Rev. D"));
    return;
  }
  // 15 bands: E (highest ADC) .. S (lowest). Thresholds are lower bounds for each rev.
  static const uint16_t revThresholds[] = { 970, 905, 840, 775, 710, 645, 580, 515, 450, 385, 320, 255, 190, 125, 60 };
  const char revLetters[] = { 'E', 'F', 'G', 'H', 'I', 'J', 'K', 'L', 'M', 'N', 'O', 'P', 'Q', 'R', 'S' };
  int rev = 0;
  while (rev < 14 && mean < (int)revThresholds[rev + 1])
    rev++;
  boardRevision = revLetters[rev];
  Serial.print(F("Rev. "));
  Serial.println(revLetters[rev]);
}

ControlButton currentButton = NONE;
ControlButton prevButton = NONE;
uint8_t currentMotor = 0;
volatile MotorState motorState = STOPPED;
volatile Command nextPiCmd = CMD_NONE;

// The Pi sends one edge, never a repeating key. Only an existing remote
// run can be extended by a heartbeat. All times here use raw Timer 0 ticks.
const uint8_t REMOTE_KEEP = 11, REMOTE_RELEASE = 12, REMOTE_MENU = 0x40;
volatile uint8_t remotePending = 0;
volatile uint32_t remoteReceived = 0;
volatile bool remoteRun = false;
uint32_t remoteRenewed = 0;

volatile ZoomMode zoomMode = Z1_1;

// Timer 0 prescaler is set to 1 in setup() to raise the PWM frequency on motor
// pins 5 & 6 from ~980 Hz (audible) to ~62.5 kHz (inaudible). As a side effect,
// millis() and delay() run 64x faster; use these wrappers everywhere instead.
#define TIMER0_PRESCALER_SCALE 64UL

unsigned long scaledMillis() {
  return millis() / TIMER0_PRESCALER_SCALE;
}

void scaledDelay(unsigned long ms) {
  delay(ms * TIMER0_PRESCALER_SCALE);
}

void setup() {  
  // Capture reset cause before any init clears it; then clear MCUSR for next reset.
  uint8_t mcusr = MCUSR;
  MCUSR = 0;

  // Immediately disable lamp to prevent brief flash during boot
  pinMode(LAMP_PIN, OUTPUT);
  digitalWrite(LAMP_PIN, LOW);

  Serial.begin(115200);

  // The Pi verifies the speed floor and sensor mode before arming the transport.
  // (EEPROM_CALIB_ADDR / EEPROM_MAGIC_ADDR bytes 0-1 are kept unused for layout compatibility)

  pinMode(BUTTONS_A_PIN, INPUT);
  pinMode(BUTTONS_B_PIN, INPUT);
  pinMode(SINGLE_STEP_POT, INPUT);
  pinMode(CONT_RUN_POT, INPUT);
  pinMode(EXPOSURE_POT, INPUT);
  pinMode(FAN_PIN, OUTPUT);
  pinMode(MOTOR_A_PIN, OUTPUT);
  pinMode(MOTOR_B_PIN, OUTPUT);
  pinMode(EYE_PIN, INPUT);
  pinMode(FILM_END_PIN, INPUT);
  pinMode(REV_PIN, INPUT);

  // Initialize film end state to current value to prevent spurious state change detection
  filmEndState = readFilmEndPin();
  lastFilmEndState = filmEndState;

  bootIgnoreUntil = scaledMillis() + 800;

  // Raise Timer 0 PWM to ~62.5 kHz (prescaler 1 instead of default 64).
  // See scaledMillis() / scaledDelay() above for the required compensation.
  TCCR0B = (TCCR0B & 0xF8) | 0x01;

  // Brake the motor (both HIGH = H-Bridge short-circuit brake, safer than freewheel on reset)
  digitalWrite(MOTOR_A_PIN, HIGH);
  digitalWrite(MOTOR_B_PIN, HIGH);
  digitalWrite(FAN_PIN, LOW);
  digitalWrite(LAMP_PIN, LOW);

  Wire.begin(SLAVE_ADDRESS);
  Wire.onReceive(i2cReceive);
  Wire.onRequest(i2cRequest);

  readAndPrintBoardRevision();
}

void openSettings() {
  menuState = MENU_MAIN;
  menuSelected = 0;
  stopButtonPressed = false;
  prevButton = currentButton = NONE;
  nextPiCmd = CMD_MENU_ENTER;
  Serial.println(F("Menu: enter (long press STOP)"));
}

uint8_t crc8(const uint8_t *data, uint8_t length) {
  uint8_t crc = 0;
  for (uint8_t i = 0; i < length; ++i) {
    crc ^= data[i];
    for (uint8_t bit = 0; bit < 8; ++bit)
      crc = (crc & 0x80) ? (crc << 1) ^ 0x07 : crc << 1;
  }
  return crc;
}

uint8_t frameCRC(uint8_t command, uint16_t sequence) {
  const uint8_t data[] = {command, (uint8_t)sequence, (uint8_t)(sequence >> 8)};
  return crc8(data, sizeof(data));
}

void prepareEEPROMReply() {
  uint16_t offset;
  uint8_t length, tag;
  ATOMIC_BLOCK(ATOMIC_RESTORESTATE) {
    offset = eepromReadPendingOffset;
    length = eepromReadPendingLen;
    tag = eepromReadTag;
    eepromReadPending = false;
  }
  uint8_t n = 0;
  if (tag) {
    eepromReadBuf[n++] = tag;
    eepromReadBuf[n++] = offset >> 8;
    eepromReadBuf[n++] = offset & 0xFF;
  }
  for (uint8_t i = 0; i < length; ++i)
    eepromReadBuf[n++] = EEPROM.read(EEPROM_BACKUP_BASE_ADDR + offset + i);
  if (tag) {
    eepromReadBuf[n] = crc8(eepromReadBuf, n);
    ++n;
  }
  ATOMIC_BLOCK(ATOMIC_RESTORESTATE) {
    // A retry can arrive while we fill the buffer.
    if (!eepromReadPending && !eepromWritePending)
      eepromReadLen = n;
  }
}

bool stepTimedOut() {
  return (uint32_t)(millis() - stepStarted) >= longestStep;
}

bool transportActive() {
  return isScanning || motorState != STOPPED || singleStepInProgress || filmEjectAdvances;
}

bool transportStopRequested() {
  dummyread = analogRead(BUTTONS_B_PIN);
  return analogRead(BUTTONS_B_PIN) > 990 || remotePending == STOP ||
         (remoteRun && remotePending == REMOTE_RELEASE);
}

void stopTransport() {
  filmEjectAdvances = 0;
  if (isScanning) stopScanning();
  else stopMotor();
}

void loop() {
  if (abortPending) {
    stopMotor();
    filmEjectAdvances = 0;
    abortPending = false;
    return;
  }
  bool lostContact;
  ATOMIC_BLOCK(ATOMIC_RESTORESTATE) {
    uint32_t now = millis();
    lostContact = isScanning && ((uint32_t)(now - lastScanPoll) >= 15000 * TIMER0_PRESCALER_SCALE ||
                                 (uint32_t)(now - lastAdvance) >= 90000 * TIMER0_PRESCALER_SCALE);
  }
  if (isScanning && (scanFault || lostContact)) {
    scanFault = true;
    stopTransport();
    return;
  }
  if (singleStepInProgress && stepTimedOut()) {
    bool stalled = false;
    ATOMIC_BLOCK(ATOMIC_RESTORESTATE) {
      // A completed step may have won the race with this check.
      if (singleStepInProgress) {
        detachInterrupt(digitalPinToInterrupt(EYE_PIN));
        remotePending = 0;
        stalled = true;
      }
    }
    if (stalled) {
      if (isScanning) scanFault = true;
      stopTransport();
      Serial.println(F("Step aborted: missing eye pulse"));
      return;
    }
  }
  if (remoteRun && (uint32_t)(millis() - remoteRenewed) >= 1000 * TIMER0_PRESCALER_SCALE)
    stopMotor();
  if (bootIgnoreUntil) {
    if (!updateMode && scaledMillis() < bootIgnoreUntil) {
      currentButton = pollButtons();
      prevButton = currentButton;
      return;
    }
    bootIgnoreUntil = 0;  // Timer 0 wraps during long sessions.
  }

  // Handle deferred EEPROM write request from i2cReceive ISR.
  // EEPROM.update() takes ~3.4 ms/byte so must not run inside the ISR.
  if (eepromWritePending) {
    uint16_t offset = eepromWriteOffset;
    uint8_t length = eepromWriteLen;
    for (uint8_t i = 0; i < length; i++) {
      if (transportActive() && transportStopRequested()) stopTransport();
      EEPROM.update(EEPROM_BACKUP_BASE_ADDR + offset + i, eepromWriteBuf[i]);
    }
    if (length == 1 && offset == 0 && eepromWriteBuf[0] == 0x00) {
      Serial.println(F("EEPROM backup: wiped"));
    }
    eepromWritePending = false;
  }

  // Finish a queued write before preparing its readback.
  if (eepromReadPending && !eepromWritePending)
    prepareEEPROMReply();

  // No button or sensor notification may replace a terminal request.
  if (!armed || nextPiCmd == CMD_STOP_SCAN) {
    prevButton = pollButtons();
    return;
  }

  // Handle deferred target re-enter from i2cReceive ISR
  if (targetReenterPending) {
    targetReenterPending = false;
    // Python is telling us to enter target mode (e.g., due to network failure)
    // This can be called from MENU_IDLE, so we need to enter menu mode first
    if (menuState == MENU_IDLE) {
      menuState = MENU_MAIN;
      Serial.println(F("Target: entering menu mode first"));
    }
    targetMode = true;
    menuState = MENU_TARGET;
    nextPiCmd = CMD_NONE;
    // Poll buttons immediately to sync state - this prevents any button that was
    // pressed before entering menu mode from triggering actions
    currentButton = pollButtons();
    prevButton = currentButton;
    Serial.print(F("Target menu: re-enter (from Pi), menuState="));
    Serial.print(menuState);
    Serial.print(F(", targetMode="));
    Serial.println(targetMode);
  }

  // Handle menu system
  if (menuState != MENU_IDLE) {
    if (transportActive() && transportStopRequested()) stopTransport();
    handleMenuSystem();
    return;
  }

  // Only the physical button can open settings by holding STOP while idle.
  if (!transportActive()) {
    dummyread = analogRead(BUTTONS_B_PIN);
    int buttonBankB = analogRead(BUTTONS_B_PIN);
    bool stopButtonCurrentlyPressed = (buttonBankB > 990);  // STOP button threshold
    
    if (stopButtonCurrentlyPressed) {
      if (!stopButtonPressed) {
        // Button just pressed - start timing
        stopButtonPressed = true;
        stopButtonPressedAt = scaledMillis();
        Serial.println(F("Menu: STOP button pressed, timing..."));
      } else {
        // Button still held - check if long enough
        uint32_t pressDuration = scaledMillis() - stopButtonPressedAt;
        if (pressDuration >= STOP_LONG_PRESS_MS) {
          openSettings();
          return;
        }
      }
    } else {
      // Button not pressed or released
      if (stopButtonPressed) {
        // Button was pressed but released before long-press threshold
        uint32_t pressDuration = scaledMillis() - stopButtonPressedAt;
        Serial.print(F("Menu: STOP released after "));
        Serial.print(pressDuration);
        Serial.println(F(" ms (too short)"));
        // Reset button state so pollButtons() can detect the release and handle it normally
        stopButtonPressed = false;
        // Reset prevButton so the button release can be detected by normal handler
        prevButton = NONE;
      } else {
        stopButtonPressed = false;
      }
    }
  } else {
    // Not idle - reset long-press state
    stopButtonPressed = false;
  }

  currentButton = pollButtons();
  if (currentButton == STOP_HOLD) {
    openSettings();
    return;
  }
  // STOP takes priority even between eject steps or without a button release.
  if (currentButton == STOP) {
    prevButton = STOP;
    if (transportActive()) stopTransport();
    return;
  }
  if (abortPending || (isScanning && scanFault)) return;
  bool filmPresent = readFilmEndPin();
  if (filmPresent) gateInterrupted = true;
  if (isScanning || motorState == FWD) trackFilmPresence(filmPresent);
  if (isScanning && piIsReady && nextPiCmd != CMD_STOP_SCAN && !singleStepInProgress)
  {
    piIsReady = false;
    // Prepare the reply before motion so neither the eye nor the poll ISR needs a CRC loop.
    scanCheck = frameCRC(CMD_SHOOT_RAW, frameSequence);
    if (scanTailComplete(filmPresent)) {
      filmEjectAdvances = 15;
      stopScanning();
      if (filmEjectAdvances) motorFWD1();
      return;
    }
    motorFWD1();
  }

  // Handle film eject advances (after scan ends)
  if (filmEjectAdvances > 0 && !singleStepInProgress)
  {
    if (filmPresent) filmEjectAdvances = 0;
    else filmEjectAdvances--;
    if (filmEjectAdvances > 0)
    {
      motorFWD1();  // next eject advance
    }
    else
    {
      Serial.println(F("Film eject complete"));
    }
  }

  // Read the trim pots to determine PWM width for the Motor
  dummyread = analogRead(CONT_RUN_POT);
  fps18MotorPower = map(analogRead(CONT_RUN_POT), 0, 1023, 255, motorMinDuty);
  dummyread = analogRead(SINGLE_STEP_POT);
  singleStepMotorPower = map(analogRead(SINGLE_STEP_POT), 0, 1023, 255, motorMinDuty);

  if (currentButton != prevButton) {
    prevButton = currentButton;

    if (armed && !abortPending && !isScanning && !singleStepInProgress && !filmEjectAdvances) {
      switch (currentButton) {
        case NONE:
        default:
          break;
        case ZOOM:
          setZoomMode((zoomMode == Z10_1) ? Z1_1 : (ZoomMode)((uint8_t)zoomMode + 1));
          nextPiCmd = (Command)((uint8_t)CMD_Z1_1 + (uint8_t)zoomMode);
          break;
        case LIGHT:
          setLampMode(!lampMode);
          nextPiCmd = (Command)((uint8_t)CMD_LAMP_OFF + lampMode);
          break;
        case LIGHT_HOLD:
          ATOMIC_BLOCK(ATOMIC_RESTORESTATE) {
            transportMoved = false;
            nextPiCmd = CMD_TOGGLE_EXPOSURE;
          }
          break;
        case RUNREV:
          gateInterrupted = true;
          transportMoved = true;
          if (motorState == FWD && !stopBriefly()) break;
          motorState = REV;
          Serial.print(F("Motor: << at Speed "));
          Serial.println(fps18MotorPower);
          motorRev();
          break;
        case REV1:
          gateInterrupted = true;
          transportMoved = true;
          if (motorState != STOPPED || singleStepInProgress) {
            Serial.println(F("Motor not stopped."));
          } else {
            Serial.print(F("< at Speed "));
            Serial.println(singleStepMotorPower);
            motorREV1();
          }
          break;
        case FWD1:
          gateInterrupted = true;
          transportMoved = true;
          if (motorState != STOPPED || singleStepInProgress) {
            Serial.println(F("Motor not stopped."));
          } else {
            Serial.print(F("> at Speed "));
            Serial.println(singleStepMotorPower);
            motorFWD1();
          }
          break;
        case RUNFWD:
          gateInterrupted = true;
          transportMoved = true;
          if (motorState == REV && !stopBriefly()) break;
          if (motorState != FWD) resetFilmDetection();
          motorState = FWD;
          Serial.print(F("Motor: >> at Speed "));
          Serial.println(fps18MotorPower);
          motorFwd();
          break;
        case SCAN:
          gateInterrupted = true;
          // As with remote winding, brake first. A fresh press starts the scan.
          if (motorState != STOPPED) {
            stopMotor();
            break;
          }
          lampModeBeforeScan = lampMode;
          resetFilmDetection();
          filmEjectAdvances = 0;  // cancel any pending eject
          startPot = sampleExposurePot();
          lastStepTicks = 0;
          setLampMode(true);
          // Skip the number a late READY from the previous roll could carry.
          ATOMIC_BLOCK(ATOMIC_RESTORESTATE) {
            ++transportToken;
            if (!transportToken) ++transportToken;
            scanFault = false;
            lastAdvance = lastScanPoll = millis();
            frameSequence += 2;
            scanCheck = frameCRC(CMD_START_SCAN, frameSequence);
            piIsReady = false;
            isScanning = true;
            nextPiCmd = CMD_START_SCAN;
          }
          break;
      }
    } 
  } else {
    // don't readExposurePot if a button has been pressed
    if (!isScanning) {
      readExposurePot();
      readFilmEndSensor(filmPresent);
    }
  }

  if (!isScanning && !singleStepInProgress && motorState != STOPPED) {
    analogWrite(currentMotor, fps18MotorPower);
  }
}

uint16_t sampleExposurePot() {
  // Let the ADC settle after sampling the motor pots.
  dummyread = analogRead(EXPOSURE_POT);
  dummyread = analogRead(EXPOSURE_POT);
  int16_t value = 0;
  for (uint8_t i = 0; i < 4; ++i)
    value += analogRead(EXPOSURE_POT);
  return (value + 2) / 4;
}

void readExposurePot() {
  int16_t value = sampleExposurePot();
  const int16_t threshold = lampMode && zoomMode == Z1_1 ? 3 : 8;

  // Only replace exposure updates. Other commands take priority until the Pi polls.
  ATOMIC_BLOCK(ATOMIC_RESTORESTATE) {
    if (nextPiCmd == CMD_NONE || nextPiCmd == CMD_SET_EXP) {
      exposurePot = value;
      freshExposurePot = true;
      nextPiCmd = abs(lastSentExposurePot - value) >= threshold ? CMD_SET_EXP : CMD_NONE;
    }
  }
}

// Returns true if film is present, false if not.
// Applies the filmEndSensorMode: Normal reads pin as-is, Inverted flips, None always returns true.
bool readFilmEndPin() {
  if (filmEndSensorMode == FILMEND_NONE) return true;
  bool raw = digitalRead(FILM_END_PIN);
  return (filmEndSensorMode == FILMEND_INVERTED) ? !raw : raw;
}

void resetFilmDetection() {
  timingFilmPresence = false;
  filmEndArmed = false;
  scanExtraFrames = 0;
  scanFilmEndCount = scanFilmReturnCount = 0;
}

// Sample between shots too. Threading can move the strip on and off the sensor.
void trackFilmPresence(bool present) {
  if (filmEndArmed) return;
  if (!present) {
    timingFilmPresence = false;
  } else if (!timingFilmPresence) {
    filmPresentSince = millis();
    timingFilmPresence = true;
  } else if ((uint32_t)(millis() - filmPresentSince) >= FILM_PRESENT_MS * TIMER0_PRESCALER_SCALE) {
    filmEndArmed = true;
  }
}

// Called once per READY. The advance that confirms the end is the first of 25.
bool scanTailComplete(bool present) {
  if (scanExtraFrames) {
    scanFilmReturnCount = present ? scanFilmReturnCount + 1 : 0;
    // At the last frame, even a single positive reading rules out ejection.
    if (scanFilmReturnCount >= 3 || (present && scanExtraFrames == 1)) {
      scanExtraFrames = 0;
      scanFilmReturnCount = 0;
      return false;
    }
    return --scanExtraFrames == 0;
  }
  if (!filmEndArmed || present) {
    scanFilmEndCount = 0;
  } else if (++scanFilmEndCount == 3) {
    scanFilmEndCount = 0;
    scanExtraFrames = 25;
    Serial.println(F("Film ended - scanning 25 extra frames"));
  }
  return false;
}

void readFilmEndSensor(bool present) {
  lastFilmEndState = filmEndState;
  filmEndState = present;
  if (!filmEndState) {
    if (lastFilmEndState) {
      filmEndLowSince = millis();
      filmEndLowPending = true;
    }
    if (filmEndLowPending && (uint32_t)(millis() - filmEndLowSince) >= FILM_ABSENT_MS * TIMER0_PRESCALER_SCALE) {
      if (motorState == REV || (motorState == FWD && filmEndArmed)) {
        Serial.println(F("Film ended during continuous run - stopping"));
        stopMotor();
      }
      nextPiCmd = CMD_SHOW_INSERT_FILM;
      filmEndLowPending = false;
    }
  } else {
    filmEndLowPending = false;
    if (!lastFilmEndState) {
      nextPiCmd = CMD_SHOW_READY_TO_SCAN;
    }
  }
}

void handleMenuSystem() {
  currentButton = pollButtons();

  if (menuState == MENU_REMOTE) {
    if (currentButton != prevButton && nextPiCmd == CMD_NONE) {
      switch (currentButton) {
        case REV1:   nextPiCmd = CMD_REMOTE_PREV; break;
        case FWD1:   nextPiCmd = CMD_REMOTE_NEXT; break;
        case RUNFWD: nextPiCmd = CMD_REMOTE_CONFIRM; break;
        case RUNREV:
        case STOP:
          menuState = MENU_MAIN;
          nextPiCmd = CMD_REMOTE_CANCEL;
          break;
        default: break;
      }
    }
    prevButton = currentButton;
    return;
  }

  if (menuState == MENU_MAIN) {
    // Main menu navigation
    if (currentButton != prevButton) {
      Serial.print(F("Menu: button changed from "));
      Serial.print(prevButton);
      Serial.print(F(" to "));
      Serial.println(currentButton);
      prevButton = currentButton;
      switch (currentButton) {
        case REV1:
          // Navigate up (wrap around)
          menuSelected = (menuSelected - 1 + MENU_ITEM_COUNT) % MENU_ITEM_COUNT;
          nextPiCmd = CMD_MENU_PREV;
          Serial.print(F("Menu: selected item "));
          Serial.println(menuSelected);
          break;
        case FWD1:
          // Navigate down (wrap around)
          menuSelected = (menuSelected + 1) % MENU_ITEM_COUNT;
          nextPiCmd = CMD_MENU_NEXT;
          Serial.print(F("Menu: selected item "));
          Serial.println(menuSelected);
          break;
        case RUNFWD:
          // Enter selected menu item - go directly to submenu ENTER command
          Serial.print(F("Menu: entering item "));
          Serial.println(menuSelected);
          switch ((MenuItem)menuSelected) {
            case MENU_ITEM_UPDATE:
              menuState = MENU_UPDATE;
              updateMode = true;
              nextPiCmd = CMD_UPDATE_ENTER;
              break;
            case MENU_ITEM_PAIRING:
              menuState = MENU_PAIRING;
              pairingMode = true;
              pairingModeEnteredAt = scaledMillis();
              nextPiCmd = CMD_PAIRING_ENTER;
              break;
            case MENU_ITEM_AWB:
              menuState = MENU_AWB;
              awbMode = true;
              nextPiCmd = CMD_AWB_ENTER;
              break;
            case MENU_ITEM_TARGET:
              menuState = MENU_TARGET;
              targetMode = true;
              nextPiCmd = CMD_TARGET_ENTER;
              break;
            case MENU_ITEM_WIFI:
              menuState = MENU_WIFI;
              wifiMode = true;
              nextPiCmd = CMD_WIFI_ENTER;
              break;
            case MENU_ITEM_LOGS:
              menuState = MENU_LOGS;
              logsMode = true;
              nextPiCmd = CMD_LOGS_ENTER;
              break;
            case MENU_ITEM_UNPAIR:
              menuState = MENU_UNPAIR;
              nextPiCmd = CMD_UNPAIR_ENTER;
              break;
            case MENU_ITEM_REMOTE:
              menuState = MENU_REMOTE;
              nextPiCmd = CMD_REMOTE_ENTER;
              break;
            case MENU_ITEM_LANGUAGE:
              menuState = MENU_LOCALE;
              localeMode = true;
              nextPiCmd = CMD_LOCALE_ENTER;
              break;
            case MENU_ITEM_CALIB_MOTOR:
              // Notify Pi to exit menu and show calibrating screen, then run calibration locally
              menuState = MENU_IDLE;
              nextPiCmd = CMD_CALIB_MOTOR_START;
              calibrateMotor();
              break;
            case MENU_ITEM_FILMEND:
              menuState = MENU_FILMEND;
              filmEndMenuMode = true;
              nextPiCmd = CMD_FILMEND_ENTER;
              break;
            default:
              // If no specific submenu, send MENU_SELECT for Python to handle
              nextPiCmd = CMD_MENU_SELECT;
              break;
          }
          break;
        case RUNREV:
          // Exit menu
          menuState = MENU_IDLE;
          nextPiCmd = CMD_MENU_EXIT;
          Serial.println(F("Menu: exit"));
          break;
        default:
          break;
      }
    }
  } else {
    // Handle submenu modes (update, pairing, awb, logs, unpair)
    // Note: currentButton already set at start of handleMenuSystem() - don't call pollButtons() again!
    if (updateMode) {
      if (currentButton != prevButton) {
        prevButton = currentButton;
        switch (currentButton) {
          case RUNREV:
            // Go back to main menu
            menuState = MENU_MAIN;
            updateMode = false;
            nextPiCmd = CMD_UPDATE_CANCEL;
            Serial.println(F("Update: back to menu"));
            break;
          case REV1:
            nextPiCmd = CMD_UPDATE_PREV;
            Serial.println(F("Update: prev"));
            break;
          case FWD1:
            nextPiCmd = CMD_UPDATE_NEXT;
            Serial.println(F("Update: next"));
            break;
          case RUNFWD:
            nextPiCmd = CMD_UPDATE_CONFIRM;
            Serial.println(F("Update: confirm"));
            break;
          case STOP:
            // Exit menu completely
            menuState = MENU_IDLE;
            updateMode = false;
            nextPiCmd = CMD_UPDATE_CANCEL;
            Serial.println(F("Update: exit menu"));
            // Note: Python will need to detect menu exit via menuState change
            // We'll send CMD_MENU_EXIT on next i2c request if menuState is IDLE
            break;
          default:
            break;
        }
      }
    } else if (pairingMode) {
      dummyread = analogRead(BUTTONS_B_PIN);
      int pairingButtonsB = analogRead(BUTTONS_B_PIN);
      // Note: currentButton already set at start of handleMenuSystem() - don't call pollButtons() again!
      if (pairingButtonsB > 990 || currentButton == STOP) {
        Serial.println(F("Pairing mode: stop pressed"));
        menuState = MENU_MAIN;
        pairingMode = false;
        pairingCancelPending = true;
        pairingCancelSentAt = scaledMillis();
        nextPiCmd = CMD_PAIRING_CANCEL;
      } else if (currentButton == RUNREV) {
        // Go back to main menu
        menuState = MENU_MAIN;
        pairingMode = false;
        nextPiCmd = CMD_PAIRING_CANCEL;
        Serial.println(F("Pairing: back to menu"));
      } else if ((scaledMillis() - pairingModeEnteredAt) > 130000) {
        menuState = MENU_MAIN;
        pairingMode = false;
        nextPiCmd = CMD_PAIRING_CANCEL;
        Serial.println(F("Pairing: timed out, back to menu"));
      }
    } else if (awbMode) {
      if (currentButton != prevButton) {
        prevButton = currentButton;
        switch (currentButton) {
          case RUNREV:
            // Go back to main menu
            menuState = MENU_MAIN;
            awbMode = false;
            nextPiCmd = CMD_AWB_CANCEL;
            Serial.println(F("AWB: back to menu"));
            break;
          case REV1:
            nextPiCmd = CMD_AWB_PREV;
            break;
          case FWD1:
            nextPiCmd = CMD_AWB_NEXT;
            break;
          case RUNFWD:
            nextPiCmd = CMD_AWB_CONFIRM;
            break;
          case STOP:
            // Exit menu completely
            menuState = MENU_IDLE;
            awbMode = false;
            nextPiCmd = CMD_AWB_CANCEL;
            Serial.println(F("AWB: exit menu"));
            break;
          default:
            break;
        }
      }
    } else if (localeMode) {
      if (currentButton != prevButton) {
        prevButton = currentButton;
        switch (currentButton) {
          case RUNREV:
            menuState = MENU_MAIN;
            localeMode = false;
            nextPiCmd = CMD_LOCALE_CANCEL;
            Serial.println(F("Locale: back to menu"));
            break;
          case REV1:
            nextPiCmd = CMD_LOCALE_PREV;
            break;
          case FWD1:
            nextPiCmd = CMD_LOCALE_NEXT;
            break;
          case RUNFWD:
            nextPiCmd = CMD_LOCALE_CONFIRM;
            break;
          case STOP:
            menuState = MENU_IDLE;
            localeMode = false;
            nextPiCmd = CMD_LOCALE_CANCEL;
            Serial.println(F("Locale: exit menu"));
            break;
          default:
            break;
        }
      }
    } else if (filmEndMenuMode) {
      if (currentButton != prevButton) {
        prevButton = currentButton;
        switch (currentButton) {
          case RUNREV:
            menuState = MENU_MAIN;
            filmEndMenuMode = false;
            nextPiCmd = CMD_FILMEND_CANCEL;
            Serial.println(F("FilmEnd: back to menu"));
            break;
          case REV1:
            nextPiCmd = CMD_FILMEND_PREV;
            break;
          case FWD1:
            nextPiCmd = CMD_FILMEND_NEXT;
            break;
          case RUNFWD:
            nextPiCmd = CMD_FILMEND_CONFIRM;
            break;
          case STOP:
            menuState = MENU_IDLE;
            filmEndMenuMode = false;
            nextPiCmd = CMD_FILMEND_CANCEL;
            Serial.println(F("FilmEnd: exit menu"));
            break;
          default:
            break;
        }
      }
    } else if (targetMode) {
      if (currentButton != prevButton) {
        prevButton = currentButton;
        switch (currentButton) {
          case RUNREV:
            // Go back to main menu
            menuState = MENU_MAIN;
            targetMode = false;
            nextPiCmd = CMD_TARGET_CANCEL;
            Serial.println(F("Target: back to menu"));
            break;
          case REV1:
            nextPiCmd = CMD_TARGET_PREV;
            Serial.println(F("Target: prev"));
            break;
          case FWD1:
            nextPiCmd = CMD_TARGET_NEXT;
            Serial.println(F("Target: next"));
            break;
          case RUNFWD:
            nextPiCmd = CMD_TARGET_CONFIRM;
            Serial.println(F("Target: confirm"));
            break;
          case STOP:
            // Exit menu completely
            menuState = MENU_IDLE;
            targetMode = false;
            nextPiCmd = CMD_TARGET_CANCEL;
            Serial.println(F("Target: exit menu"));
            break;
          default:
            break;
        }
      }
    } else if (wifiMode) {
      if (currentButton != prevButton) {
        prevButton = currentButton;
        switch (currentButton) {
          case RUNREV:
            // Go back to main menu
            menuState = MENU_MAIN;
            wifiMode = false;
            nextPiCmd = CMD_WIFI_CANCEL;
            Serial.println(F("WiFi: back to menu"));
            break;
          case REV1:
            nextPiCmd = CMD_WIFI_PREV;
            Serial.println(F("WiFi: prev"));
            break;
          case FWD1:
            nextPiCmd = CMD_WIFI_NEXT;
            Serial.println(F("WiFi: next"));
            break;
          case RUNFWD:
            nextPiCmd = CMD_WIFI_CONFIRM;
            Serial.println(F("WiFi: confirm"));
            break;
          case STOP:
            // Exit menu completely
            menuState = MENU_IDLE;
            wifiMode = false;
            nextPiCmd = CMD_WIFI_CANCEL;
            Serial.println(F("WiFi: exit menu"));
            break;
          default:
            break;
        }
      }
    } else if (logsMode) {
      currentButton = pollButtons();
      if (currentButton != prevButton) {
        prevButton = currentButton;
        if (currentButton == RUNREV || currentButton == STOP) {
          // Go back to main menu or exit
          menuState = MENU_MAIN;
          logsMode = false;
          nextPiCmd = CMD_LOGS_EXIT;
          Serial.println(F("Logs: back to menu"));
        }
      }
    } else if (menuState == MENU_UNPAIR) {
      // Note: currentButton already set at start of handleMenuSystem() - don't call pollButtons() again!
      if (currentButton != prevButton) {
        prevButton = currentButton;
        switch (currentButton) {
          case REV1:
            nextPiCmd = CMD_UNPAIR_PREV;
            Serial.println(F("Unpair: prev"));
            break;
          case FWD1:
            nextPiCmd = CMD_UNPAIR_NEXT;
            Serial.println(F("Unpair: next"));
            break;
          case RUNFWD:
            nextPiCmd = CMD_UNPAIR_CONFIRM;
            Serial.println(F("Unpair: confirm"));
            break;
          case RUNREV:
            // Go back to main menu
            menuState = MENU_MAIN;
            nextPiCmd = CMD_UNPAIR_CANCEL;
            Serial.println(F("Unpair: back to menu"));
            break;
          case STOP:
            // Exit menu completely
            menuState = MENU_IDLE;
            nextPiCmd = CMD_UNPAIR_CANCEL;
            Serial.println(F("Unpair: exit menu"));
            break;
          default:
            break;
        }
      }
    }
  }
}


#define RAMP_STEP_CONT    3    // PWM units per step for continuous run
#define RAMP_MS_CONT      5    // ms per step  →  ~200 ms total

// Keep checking STOP while the normal button loop is suspended.
bool waitForMotor(uint16_t ms) {
  uint32_t start = millis();
  do {
    scaledDelay(5);
    if (transportStopRequested()) return false;
  } while ((uint32_t)(millis() - start) < ms * TIMER0_PRESCALER_SCALE);
  return true;
}

// Ramp a motor pin from fromDuty up to toDuty in 'step' PWM increments,
// pausing stepMs ms between each. The inactive pin must already be 0.
void motorRamp(uint8_t pin, uint8_t fromDuty, uint8_t toDuty,
               uint8_t step, unsigned long stepMs) {
  shaftIndex = INDEX_UNKNOWN;
  for (int d = fromDuty; d < (int)toDuty; d += step) {
    analogWrite(pin, (uint8_t)min(d, (int)toDuty));
    if (!waitForMotor(stepMs)) {
      stopMotor();
      return;
    }
  }
  analogWrite(pin, toDuty);  // land exactly on target
}

#define CALIB_STEP       2     // PWM step down per iteration
#define CALIB_STEP_MS    300   // ms to hold each duty level before checking
#define CALIB_TIMEOUT_MS 1000  // ms without eye pulse → motor considered stalled
#define CALIB_BUFFER     15    // safety margin added on top of stall duty cycle

bool calibrationPulse(uint16_t timeoutMs, bool &cancelled) {
  uint32_t start = millis();
  uint32_t lastCheck = start;
  uint8_t lastEye = digitalRead(EYE_PIN);
  while ((uint32_t)(millis() - start) < timeoutMs * TIMER0_PRESCALER_SCALE) {
    uint8_t eye = digitalRead(EYE_PIN);
    if (lastEye == HIGH && eye == LOW) return true;
    lastEye = eye;
    if ((uint32_t)(millis() - lastCheck) >= 5 * TIMER0_PRESCALER_SCALE) {
      if (transportStopRequested()) {
        cancelled = true;
        return false;
      }
      lastCheck = millis();
    }
  }
  return false;
}

uint8_t measureMotorMinimum() {
  if (transportStopRequested()) return 255;
  analogWrite(MOTOR_A_PIN, 255);
  analogWrite(MOTOR_B_PIN, 0);
  bool cancelled = false;
  if (!calibrationPulse(3000, cancelled)) return 255;

  // Sweep duty cycle down from 255 until the motor stalls
  uint8_t stalledAt = 30;  // fallback if motor never stalls within sweep range
  for (uint8_t duty = 255; duty >= 30; duty -= CALIB_STEP) {
    analogWrite(MOTOR_A_PIN, duty);
    if (!waitForMotor(CALIB_STEP_MS)) return 255;
    if (!calibrationPulse(CALIB_TIMEOUT_MS, cancelled)) {
      if (cancelled || transportStopRequested()) return 255;
      stalledAt = duty;
      break;
    }
  }
  return min((uint16_t)stalledAt + CALIB_BUFFER, (uint16_t)255);
}

void calibrateMotor() {
  Serial.println(F("Calib: starting motor sweep"));
  shaftIndex = INDEX_UNKNOWN;
  uint8_t newMin = measureMotorMinimum();
  stopMotor();
  calibrationResult = newMin;
  if (newMin < 255) motorMinDuty = newMin;
  Serial.print(F("Calib: motorMinDuty = "));
  Serial.println(motorMinDuty);

  nextPiCmd = CMD_MOTOR_CALIB_RESULT;
  Serial.println(F("Calib: result queued for Pi"));
}

void stopMotor() {
  detachInterrupt(digitalPinToInterrupt(EYE_PIN));
  if (singleStepInProgress) shaftIndex = INDEX_UNKNOWN;
  remoteRun = false;
  motorState = STOPPED;
  singleStepInProgress = false;
  digitalWrite(MOTOR_A_PIN, HIGH);
  digitalWrite(MOTOR_B_PIN, HIGH);
  Serial.println(F("Motor: Stop"));
}

bool stopBriefly() {
  // This makes direct direction changes less harsh
  stopMotor();
  Serial.println(F("(Briefly...)"));
  return waitForMotor(250);
}

void setLampMode(bool mode) {
  if (mode == lampMode)
    return;

  if (!mode)
    setZoomMode(Z1_1);

  gateInterrupted = true;
  lampMode = mode;
  Serial.print(F("Lamp mode: "));
  Serial.println(lampMode);

  if (lampMode) {
    digitalWrite(FAN_PIN, HIGH);
    digitalWrite(LAMP_PIN, HIGH);
  } else {
    digitalWrite(FAN_PIN, LOW);
    digitalWrite(LAMP_PIN, LOW);
  }
}

void setZoomMode(ZoomMode mode) {
  if (mode == zoomMode)
    return;

  if (mode != Z1_1)
    setLampMode(true);

  zoomMode = mode;
  Serial.print(F("Zoom mode: "));
  Serial.print(zoomMode);
  Serial.print(F(". Telling Raspi to zoom "));
  Serial.println(zoomMode == Z1_1 ? F("out") : F("in"));
}

void startStep(ShaftIndex direction, uint8_t power) {
  ATOMIC_BLOCK(ATOMIC_RESTORESTATE) {
    if (!armed || abortPending || remotePending == STOP || nextPiCmd == CMD_STOP_SCAN) return;
    // The mark may be directly under the sensor when positioning the shaft.
    stepDirection = direction;
    bool fullTurn = shaftIndex == direction;
    shortestStep = fullTurn ? 10 * TIMER0_PRESCALER_SCALE : 0;
    longestStep = 2000 * TIMER0_PRESCALER_SCALE;
    if (fullTurn && isScanning && lastStepTicks && abs((int)power - lastStepPower) <= 3) {
      if (lastStepTicks / 2 > shortestStep) shortestStep = lastStepTicks / 2;
      longestStep = min(longestStep, lastStepTicks + lastStepTicks * 3 / 4);
    }
    lastStepPower = power;
    eyeTicks = UINT32_MAX;
    eyeSequence = frameSequence;
    stepStarted = millis();
    singleStepInProgress = true;
    EIFR = 1;
    attachInterrupt(digitalPinToInterrupt(EYE_PIN), stopMotorISR, FALLING);
    analogWrite(MOTOR_A_PIN, direction == INDEX_FORWARD ? power : 0);
    analogWrite(MOTOR_B_PIN, direction == INDEX_REVERSE ? power : 0);
  }
}

void motorFWD1() {
  startStep(INDEX_FORWARD, singleStepMotorPower);
}

void motorREV1() {
  startStep(INDEX_REVERSE, singleStepMotorPower);
}

void motorFwd() {
  detachInterrupt(digitalPinToInterrupt(EYE_PIN));
  currentMotor = MOTOR_A_PIN;
  analogWrite(MOTOR_B_PIN, 0);
  motorRamp(MOTOR_A_PIN, motorMinDuty, fps18MotorPower, RAMP_STEP_CONT, RAMP_MS_CONT);
}

void motorRev() {
  detachInterrupt(digitalPinToInterrupt(EYE_PIN));
  currentMotor = MOTOR_B_PIN;
  analogWrite(MOTOR_A_PIN, 0);
  motorRamp(MOTOR_B_PIN, motorMinDuty, fps18MotorPower, RAMP_STEP_CONT, RAMP_MS_CONT);
}

void stopMotorISR() {
  if (!singleStepInProgress) return;
  uint32_t duration = millis() - stepStarted;
  motorState = STOPPED;
  singleStepInProgress = false;
  digitalWrite(MOTOR_A_PIN, HIGH);
  digitalWrite(MOTOR_B_PIN, HIGH);
  detachInterrupt(digitalPinToInterrupt(EYE_PIN));
  eyeTicks = duration;  // Preserve even a rejected pulse for timing diagnostics.
  if (duration < shortestStep || duration >= longestStep) {
    shaftIndex = INDEX_UNKNOWN;
    filmEjectAdvances = 0;
    if (isScanning) scanFault = true;
  } else {
    // A positioning edge establishes the index but cannot time a full revolution.
    if (isScanning) {
      lastStepTicks = shaftIndex == stepDirection ? duration : 0;
      nextPiCmd = CMD_SHOOT_RAW;
    }
    shaftIndex = stepDirection;
  }
}

void stopScanning() {
  // Cancel any shot the Pi has not yet picked up. A late READY must not advance the film.
  ATOMIC_BLOCK(ATOMIC_RESTORESTATE) {
    if (!isScanning || abortPending) return;
    isScanning = false;
    piIsReady = false;
    detachInterrupt(digitalPinToInterrupt(EYE_PIN));
    scanCheck = frameCRC(CMD_STOP_SCAN, frameSequence);
    nextPiCmd = CMD_STOP_SCAN;
  }
  stopMotor();

  // Keep the lamp and fan on until the Pi acknowledges STOP after saving the
  // current frame, with a fallback if the Pi loses contact.
  uint32_t started = millis();
  uint32_t lastCheck = started;
  while (nextPiCmd == CMD_STOP_SCAN && (uint32_t)(millis() - started) < 5000 * TIMER0_PRESCALER_SCALE) {
    scaledDelay(1);
    if (filmEjectAdvances && (uint32_t)(millis() - lastCheck) >= 5 * TIMER0_PRESCALER_SCALE) {
      if (transportStopRequested() || readFilmEndPin()) filmEjectAdvances = 0;
      lastCheck = millis();
    }
  }
  setLampMode(false);
  zoomMode = Z1_1;
  if (nextPiCmd == CMD_STOP_SCAN || abortPending ||
      (filmEjectAdvances && (transportStopRequested() || readFilmEndPin()))) filmEjectAdvances = 0;
}

ControlButton remoteButton(bool panelFree) {
  uint8_t code;
  uint32_t received;
  ATOMIC_BLOCK(ATOMIC_RESTORESTATE) {
    code = remotePending;
    received = remoteReceived;
    remotePending = 0;
  }
  if (!code || menuState == MENU_REMOTE) return NONE;
  if (code == REMOTE_RELEASE) {
    if (remoteRun) stopMotor();
    return NONE;
  }
  if (code == STOP && menuState == MENU_IDLE) return STOP;
  if (!panelFree || isScanning || filmEjectAdvances ||
      (uint32_t)(millis() - received) > 400 * TIMER0_PRESCALER_SCALE) return NONE;
  if (code == REMOTE_KEEP) {
    if (remoteRun) remoteRenewed = received;
    return NONE;
  }
  // A delayed menu selection must never start the transport.
  if (bool(code & REMOTE_MENU) != (menuState != MENU_IDLE)) return NONE;
  ControlButton key = (ControlButton)(code & ~REMOTE_MENU);
  if (key < ZOOM || key > STOP_HOLD || nextPiCmd != CMD_NONE || prevButton != NONE) return NONE;
  if (menuState != MENU_IDLE) {
    if (key == RUNFWD && (menuState == MENU_UPDATE || menuState == MENU_UNPAIR ||
        (menuState == MENU_MAIN && (menuSelected == MENU_ITEM_CALIB_MOTOR ||
          menuSelected == MENU_ITEM_UNPAIR || menuSelected == MENU_ITEM_UPDATE ||
          menuSelected == MENU_ITEM_PAIRING || menuSelected == MENU_ITEM_REMOTE)))) return NONE;
    return key;
  }
  if (motorState != STOPPED || singleStepInProgress) return NONE;
  if (key == LIGHT_HOLD && (!lampMode || zoomMode != Z1_1)) return NONE;
  if (key == RUNFWD || key == RUNREV) {
    remoteRenewed = received;
    remoteRun = true;
  }
  return key;
}

ControlButton pollButtons() {
  static bool noButtonPressed = false;
  dummyread = analogRead(BUTTONS_A_PIN); // avoid spill-over from multiplexed ADC (discharge S&H cap)
  int buttonBankA = analogRead(BUTTONS_A_PIN); // Substract 5 since A0 tends to get noisy when other A-ins are used!?
  dummyread = analogRead(BUTTONS_B_PIN);   // avoid spill-over from multiplexed ADC (discharge S&H cap)
  int buttonBankB = analogRead(BUTTONS_B_PIN) ;
  ControlButton buttonChoice = NONE;

  // Brake immediately on STOP and check again before acting on a debounced key.
  if (buttonBankB <= 990 || menuState != MENU_IDLE || !transportActive())
    scaledDelay(10);
  if (menuState == MENU_IDLE && (buttonBankB > 990 || analogRead(BUTTONS_B_PIN) > 990)) {
    noButtonPressed = false;
    lightHeld = false;
    remoteButton(false);
    return STOP;
  }

  if (noButtonPressed)
  {
    if (buttonBankA < 2 && buttonBankB < 2) {
      buttonChoice = NONE;

    // Button bank A
    } else if (buttonBankA > 30 && buttonBankA < 70) {
      buttonChoice = REV1;    // on Vero Board: ZOOM
    } else if (buttonBankA > 120 && buttonBankA < 160) {
      buttonChoice = RUNREV;  // on Vero Board: LIGHT
    } else if (buttonBankA > 290 && buttonBankA < 330) {
      buttonChoice = ZOOM;    // on Vero Board: RUNREV
    } else if (buttonBankA > 990) {
      buttonChoice = LIGHT;   // on Vero Board: REV1

    // Button bank B
    } else if (buttonBankB > 30 && buttonBankB < 70) {
      buttonChoice = SCAN;     // on Vero Board: STOP
    } else if (buttonBankB > 120 && buttonBankB < 160) {
      buttonChoice = RUNFWD;  // on Vero Board: FWD1
    } else if (buttonBankB > 290 && buttonBankB < 330) {
      buttonChoice = FWD1;    // on Vero Board: RUNFWD
    } else if (buttonBankB > 990) {
      buttonChoice = STOP;    // on Vero Board: SCAN
    }
  }

  // Defer LIGHT until release only when a long press can measure exposure.
  if (buttonChoice == LIGHT && menuState == MENU_IDLE && !isScanning &&
      lampMode && zoomMode == Z1_1 && motorState == STOPPED &&
      !singleStepInProgress && !filmEjectAdvances) {
    lightHeld = true;
    lightPressedAt = millis();
    buttonChoice = NONE;
  } else if (lightHeld) {
    if (isScanning || menuState != MENU_IDLE || buttonBankB > 30) {
      lightHeld = false;
    } else if (millis() - lightPressedAt >= LIGHT_LONG_PRESS_MS * TIMER0_PRESCALER_SCALE) {
      lightHeld = false;
      buttonChoice = LIGHT_HOLD;
    } else if (buttonBankA < 30) {
      lightHeld = false;
      buttonChoice = LIGHT;
    }
  }

  // Stop reading values until all buttons are clearly released
  noButtonPressed = buttonBankA < 2 && buttonBankB < 2;

  const ControlButton remote = remoteButton(noButtonPressed && buttonChoice == NONE && !lightHeld);
  if (remote == STOP) return STOP;
  if (remoteRun && (buttonChoice == RUNFWD || buttonChoice == RUNREV ||
                    buttonChoice == SCAN || buttonChoice == REV1 || buttonChoice == FWD1)) {
    stopMotor();
    return NONE;
  }
  return buttonChoice == NONE ? remote : buttonChoice;
}

void i2cReceive(int howMany) {
  // This is called when the Pi tells us something (like: ready to take next photo)
  if (howMany < 1) return;
  uint8_t i2cCommand = Wire.read();
  // Read any payload bytes that follow the command byte
  uint8_t payload[32];
  uint8_t payloadLen = 0;
  while (Wire.available() && payloadLen < (uint8_t)sizeof(payload)) {
    payload[payloadLen++] = Wire.read();
  }
  // Drain any excess bytes (safety)
  while (Wire.available()) Wire.read();

  statusRequested = (i2cCommand == CMD_TRANSPORT_STATUS || i2cCommand == CMD_STEP_TIMING)
                    ? i2cCommand : 0;
  if (statusRequested) return;

  // Setup and motion writes carry a 32-bit token and a CRC over command and data.
  if (i2cCommand == CMD_CONFIGURE || i2cCommand == CMD_ARM ||
      i2cCommand == CMD_READY_FRAME || i2cCommand == CMD_ABORT_SCAN ||
      i2cCommand == CMD_ACK_STOP || i2cCommand == CMD_SCAN_REJECTED) {
    bool extra = i2cCommand == CMD_CONFIGURE || i2cCommand == CMD_READY_FRAME;
    if (payloadLen != (extra ? 7 : 5)) return;
    uint8_t data[7] = {i2cCommand};
    memcpy(data + 1, payload, payloadLen - 1);
    if (crc8(data, payloadLen) != payload[payloadLen - 1]) return;
    uint32_t token;
    memcpy(&token, payload, sizeof(token));
    if (i2cCommand == CMD_CONFIGURE) {
      if (!token || transportActive() || abortPending || nextPiCmd == CMD_STOP_SCAN ||
          payload[4] == 255 || payload[5] > FILMEND_NONE) return;
      armed = false;
      gateInterrupted = true;
      transportToken = token;
      motorMinDuty = payload[4];
      filmEndSensorMode = payload[5];
      return;
    }
    if (!token || token != transportToken) return;
    if (i2cCommand == CMD_ARM) {
      armed = true;
      return;
    }
    if (i2cCommand == CMD_ACK_STOP) {
      if (nextPiCmd == CMD_STOP_SCAN) nextPiCmd = CMD_NONE;
      return;
    }
    if (i2cCommand == CMD_ABORT_SCAN || i2cCommand == CMD_SCAN_REJECTED) {
      bool reject = i2cCommand == CMD_SCAN_REJECTED;
      if (reject && nextPiCmd != CMD_START_SCAN) return;
      if (!isScanning && nextPiCmd != CMD_STOP_SCAN) return;
      // Brake here, even if the foreground loop has already consumed READY.
      abortPending = true;
      detachInterrupt(digitalPinToInterrupt(EYE_PIN));
      if (singleStepInProgress) shaftIndex = INDEX_UNKNOWN;
      digitalWrite(MOTOR_A_PIN, HIGH);
      digitalWrite(MOTOR_B_PIN, HIGH);
      singleStepInProgress = false;
      filmEjectAdvances = 0;
      piIsReady = false;
      isScanning = false;
      nextPiCmd = CMD_NONE;
      lampMode = reject && lampModeBeforeScan;
      digitalWrite(LAMP_PIN, lampMode);
      digitalWrite(FAN_PIN, lampMode);
      if (!lampMode) zoomMode = Z1_1;
      return;
    }
    if (!armed || !isScanning || scanFault || singleStepInProgress || remotePending == STOP) return;
    uint16_t sequence = payload[4] | ((uint16_t)payload[5] << 8);
    if (nextPiCmd == CMD_START_SCAN) {
      if (sequence != frameSequence) return;
    } else if (nextPiCmd == CMD_SHOOT_RAW) {
      if (sequence != (uint16_t)(frameSequence + 1)) return;
    } else return;
    nextPiCmd = CMD_NONE;
    frameSequence = sequence;
    piIsReady = true;
    lastAdvance = lastScanPoll = millis();
    return;
  }

  // --- EEPROM backup commands (multi-byte payloads) ---
  eepromReplyRegister = 0;
  if (i2cCommand == CMD_EEPROM_DATA || i2cCommand == CMD_EEPROM_REPLY) {
    eepromReplyRegister = i2cCommand;
    return;
  }
  eepromReadLen = 0;
  // Keep unrelated writes from replacing a pending scan request.
  if ((isScanning || nextPiCmd == CMD_STOP_SCAN) &&
      i2cCommand != CMD_REMOTE_BUTTON) return;
  if (i2cCommand == CMD_EEPROM_READ_REQUEST || i2cCommand == CMD_EEPROM_READ_CHECKED) {
    bool checked = i2cCommand == CMD_EEPROM_READ_CHECKED;
    if (payloadLen != (checked ? 4 : 3)) return;
    uint16_t offset = ((uint16_t)payload[0] << 8) | payload[1];
    uint8_t length = payload[2];
    if (!length || length > (checked ? 28 : 32) ||
        offset > 1024 - EEPROM_BACKUP_BASE_ADDR - length) return;
    if (checked && (payload[3] & 0xF0) != 0xE0) return;
    eepromReadPendingOffset = offset;
    eepromReadPendingLen = length;
    eepromReadTag = checked ? payload[3] : 0;
    eepromReadPending = true;
    return;
  }
  if (i2cCommand == CMD_EEPROM_WRITE_CHUNK || i2cCommand == CMD_EEPROM_WRITE_CHECKED) {
    if (eepromWritePending || payloadLen < 3) return;
    if (i2cCommand == CMD_EEPROM_WRITE_CHECKED) {
      --payloadLen;
      if (payloadLen < 3 || crc8(payload, payloadLen) != payload[payloadLen]) return;
    }
    // Don't write EEPROM here — EEPROM.update() takes ~3.4 ms/byte and would block the ISR.
    // Record the request and let loop() do the actual writes.
    uint16_t offset = ((uint16_t)payload[0] << 8) | payload[1];
    uint8_t dataLen = payloadLen - 2;
    if (dataLen > 28 || offset > 1024 - EEPROM_BACKUP_BASE_ADDR - dataLen) return;
    for (uint8_t i = 0; i < dataLen; i++) {
      eepromWriteBuf[i] = payload[2 + i];
    }
    eepromWriteOffset = offset;
    eepromWriteLen = dataLen;
    eepromWritePending = true;
  }
  if (i2cCommand == CMD_EEPROM_WIPE && !payloadLen && !eepromWritePending) {
    // Defer to loop() — even a single EEPROM.update() takes ~3.4 ms
    eepromWriteBuf[0] = 0x00;
    eepromWriteOffset = 0;
    eepromWriteLen = 1;
    eepromWritePending = true;
  }

  // Single-byte commands (existing behaviour unchanged)
  if (armed && i2cCommand == CMD_REMOTE_BUTTON && payloadLen == 2 &&
      (payload[0] ^ payload[1]) == 0xff) {
    if (!remotePending || payload[0] == STOP ||
        (payload[0] == REMOTE_RELEASE && remotePending != STOP)) {
      remotePending = payload[0];
      remoteReceived = millis();
    }
    return;
  }
  if ((Command)i2cCommand == CMD_PAIRING_EXIT) {
    pairingMode = false;
    menuState = MENU_MAIN;
    nextPiCmd = CMD_NONE;
    pairingCancelPending = false;
  }
  if ((Command)i2cCommand == CMD_LOGS_EXIT) {
    logsMode = false;
    menuState = MENU_MAIN;
    nextPiCmd = CMD_NONE;
  }
  if ((Command)i2cCommand == CMD_AWB_EXIT) {
    awbMode = false;
    menuState = MENU_MAIN;
    nextPiCmd = CMD_NONE;
    Serial.println(F("AWB menu: exit"));
  }
  if ((Command)i2cCommand == CMD_LOCALE_EXIT) {
    localeMode = false;
    menuState = MENU_MAIN;
    nextPiCmd = CMD_NONE;
    Serial.println(F("Locale menu: exit"));
  }
  if ((Command)i2cCommand == CMD_FILMEND_EXIT) {
    filmEndMenuMode = false;
    menuState = MENU_MAIN;
    nextPiCmd = CMD_NONE;
    Serial.println(F("FilmEnd menu: exit"));
  }
  if ((Command)i2cCommand == CMD_TARGET_EXIT) {
    targetMode = false;
    menuState = MENU_MAIN;
    nextPiCmd = CMD_NONE;
    Serial.println(F("Target menu: exit"));
  }
  if ((Command)i2cCommand == CMD_WIFI_EXIT) {
    wifiMode = false;
    menuState = MENU_MAIN;
    nextPiCmd = CMD_NONE;
    Serial.println(F("WiFi menu: exit"));
  }
  if ((Command)i2cCommand == CMD_TARGET_REENTER) {
    targetReenterPending = true;
  }
  if ((Command)i2cCommand == CMD_MENU_EXIT) {
    // If we're in a submenu, go back to main menu; otherwise exit completely
    if (menuState != MENU_IDLE && menuState != MENU_MAIN && menuState != MENU_REMOTE) {
      menuState = MENU_MAIN;
      // Clear submenu modes
      updateMode = false;
      pairingMode = false;
      awbMode = false;
      targetMode = false;
      logsMode = false;
      filmEndMenuMode = false;
      nextPiCmd = CMD_NONE;
      Serial.println(F("Menu: back to main (from Pi)"));
    } else {
      menuState = MENU_IDLE;
      nextPiCmd = CMD_NONE;
      Serial.println(F("Menu: exit (from Pi)"));
    }
  }
  if ((Command)i2cCommand == CMD_TELL_INITVALUES) {
    filmLoadState = readFilmEndPin();
    dummyread = analogRead(EXPOSURE_POT);
    exposurePot = analogRead(EXPOSURE_POT);
    Serial.print(F("Current Film load state: "));
    Serial.println(filmLoadState);
    Serial.print(F("Current Exposure Setting: "));
    Serial.println(exposurePot);
    nextPiCmd = CMD_SET_INITVALUES;
  }
  if ((Command)i2cCommand == CMD_TELL_BOARD_REV) {
    nextPiCmd = CMD_BOARD_REV;
  }
}


void i2cRequest() {
  // This gets called when the Pi uses ask_arduino() in its loop to ask what to do next.
  if (statusRequested == CMD_STEP_TIMING) {
    statusRequested = 0;
    // Read without consuming the pending camera request or renewing the scan watchdog.
    uint8_t flags = (singleStepInProgress ? 1 : 0) | (motorState != STOPPED ? 2 : 0) |
                    (scanFault ? 4 : 0) | (shaftIndex != INDEX_FORWARD ? 8 : 0);
    uint8_t report[11] = {CMD_STEP_TIMING, flags, lastStepPower, fps18MotorPower};
    uint16_t sequence = eyeSequence;
    uint32_t ticks = eyeTicks;
    memcpy(report + 4, &sequence, sizeof(sequence));
    memcpy(report + 6, &ticks, sizeof(ticks));
    report[10] = crc8(report, 10);
    Wire.write(report, sizeof(report));
    return;
  }
  if (statusRequested == CMD_TRANSPORT_STATUS) {
    statusRequested = 0;
    uint8_t flags = (armed ? 1 : 0) | (isScanning ? 2 : 0) | (lampMode ? 4 : 0) |
                    (nextPiCmd == CMD_STOP_SCAN ? 8 : 0) | (scanFault ? 16 : 0) |
                    (nextPiCmd == CMD_START_SCAN ? 32 : 0) | (nextPiCmd == CMD_SHOOT_RAW ? 64 : 0);
    bool empty = armed && lampMode && !transportActive() && !abortPending &&
                 menuState == MENU_IDLE && !readFilmEndPin();
    if (empty && !gateInterrupted) flags |= 128;
    gateInterrupted = !empty;
    uint8_t status[13] = {CMD_TRANSPORT_STATUS, flags, motorMinDuty, filmEndSensorMode};
    uint32_t token = transportToken;
    memcpy(status + 4, &token, sizeof(token));
    status[8] = frameSequence;
    status[9] = frameSequence >> 8;
    status[10] = startPot;
    status[11] = startPot >> 8;
    status[12] = crc8(status, 12);
    Wire.write(status, sizeof(status));
    return;
  }
  // Even an early EEPROM poll must leave the next scanner command queued.
  if (eepromReplyRegister) {
    bool checked = eepromReplyRegister == CMD_EEPROM_REPLY;
    eepromReplyRegister = 0;
    if (eepromReadLen && checked == (eepromReadTag != 0)) {
      Wire.write(eepromReadBuf, eepromReadLen);
      eepromReadLen = 0;
    } else {
      uint8_t busy = EEPROM_BUSY;
      Wire.write(&busy, 1);
    }
    return;
  }
  if (!armed) {
    uint8_t request[] = {CMD_NEEDS_SETUP, 0, 0, 0, (uint8_t)~CMD_NEEDS_SETUP};
    Wire.write(request, sizeof(request));
    return;
  }
  if (isScanning) lastScanPoll = millis();
  Command cmdToSend = nextPiCmd;
  // Response layout is always 5 bytes: [cmd, b1, b2, b3, check]
  // where check = ~cmd.  Unused payload slots are zero-padded so that the
  // check byte is always at index 4.
  uint8_t response[5];
  response[0] = (uint8_t)cmdToSend;
  response[1] = 0;
  response[2] = 0;
  response[3] = 0;
  response[4] = (uint8_t)~cmdToSend;

  if (pairingCancelPending && (scaledMillis() - pairingCancelSentAt) > 5000) {
    pairingCancelPending = false;
  }

  // Measure movement from the value the Pi received, including the initial reading.
  if (cmdToSend == CMD_SET_EXP || cmdToSend == CMD_SET_INITVALUES || cmdToSend == CMD_TOGGLE_EXPOSURE) {
    lastSentExposurePot = exposurePot;
  }
  // IDLE carries one fresh sample per poll so the Pi can check sustained
  // movement even when the pot has stopped just beyond the unlock threshold.
  if (cmdToSend == CMD_SET_EXP || (cmdToSend == CMD_NONE && freshExposurePot)) {
    response[3] = transportMoved ? 2 : 1;
    transportMoved = false;
  }
  if (response[3] || cmdToSend == CMD_SET_INITVALUES || cmdToSend == CMD_TOGGLE_EXPOSURE) {
    freshExposurePot = false;
    response[1] = (uint8_t)(exposurePot & 0xFF);        // low byte
    response[2] = (uint8_t)((exposurePot >> 8) & 0xFF);  // high byte
  }
  if (cmdToSend == CMD_SET_INITVALUES) {
    response[3] = filmLoadState;
  }
  if (cmdToSend == CMD_MOTOR_CALIB_RESULT) {
    response[1] = calibrationResult;
    response[2] = (uint8_t)~response[1];
    response[3] = crc8(response, 3);
  }
  if (cmdToSend == CMD_MENU_ENTER) {
    response[1] = MENU_ITEM_COUNT;
  }
  if (cmdToSend == CMD_BOARD_REV) {
    response[1] = (uint8_t)boardRevision;
    response[2] = CMD_REMOTE_BUTTON;
    response[3] = (uint8_t)~CMD_REMOTE_BUTTON;
  }

  if (cmdToSend == CMD_START_SCAN || cmdToSend == CMD_SHOOT_RAW || cmdToSend == CMD_STOP_SCAN) {
    response[1] = (uint8_t)frameSequence;
    response[2] = (uint8_t)(frameSequence >> 8);
    response[3] = scanCheck;
    Wire.write(response, 5);
    return;  // A poll can fail after Wire.write(). Retain the request until acknowledged.
  }
  Wire.write(response, 5);

  if (pairingCancelPending && cmdToSend == CMD_PAIRING_CANCEL) {
    nextPiCmd = CMD_PAIRING_CANCEL;
  } else if (cmdToSend == CMD_UPDATE_CANCEL && menuState == MENU_IDLE) {
    // If we just canceled update and menu is now IDLE, send MENU_EXIT next
    // so Python knows to exit menu mode
    nextPiCmd = CMD_MENU_EXIT;
  } else if (cmdToSend == CMD_UNPAIR_CANCEL && menuState == MENU_MAIN) {
    // If we just canceled unpair and menu is back to MAIN, clear the command
    // so Python can continue navigating the main menu
    nextPiCmd = CMD_NONE;
  } else {
    nextPiCmd = CMD_NONE;
  }
}
