/**
 * SRT Motor Driver
 *
 * Controls alt-az drive for Small Radio Telescope.
 * Arduino Due with H-bridge motor drivers and reed switch encoders.
 *
 * Serial Commands:
 *   DRIVE <alt> <az>     - Slew to position (or just: <alt> <az>)
 *   HOME                 - Run homing sequence
 *   STOP                 - Emergency stop
 *   STATUS               - Show current status
 *   CONFIG               - Show all configuration
 *   SET <param> <value>  - Set configuration parameter
 *   SAVE                 - Save configuration to flash
 *   LOAD                 - Load configuration from flash
 *   DEFAULTS             - Reset to factory defaults
 *   HELP                 - Show command help
 *
 * ESP32 Bridge (WT32-ETH01 via Native USB):
 *   Serial output from ESP32 is forwarded to Native USB port for monitoring
 */

#include <Arduino.h>
#include <DueFlashStorage.h>
#include <math.h>
#include "config.h"

// Azimuth direction inversion: motor is wired in reverse
#if AZ_DIR_INVERT
#define AZ_DIR(level)  ((level) == HIGH ? LOW : HIGH)
#else
#define AZ_DIR(level)  (level)
#endif

// Altitude direction inversion: motor is wired in reverse
#if ALT_DIR_INVERT
#define ALT_DIR(level)  ((level) == HIGH ? LOW : HIGH)
#else
#define ALT_DIR(level)  (level)
#endif

// =============================================================================
// ESP32 SERIAL COMMUNICATION (WT32-ETH01)
// =============================================================================
// The Due communicates with the WT32-ETH01 via Serial1 (pins 18/19).
// The Native USB port (SerialUSB) bridges to Serial1 for monitoring.
//
// Hardware connections (directly, no level shifter needed - both 3.3V):
//   Due Pin 18 (TX1) -> WT32-ETH01 IO14 (ESP32 RX)
//   Due Pin 19 (RX1) <- WT32-ETH01 IO4  (ESP32 TX)
//   GND              -- GND
//
// Note: IO4/IO14 are used instead of IO32/IO33 because some WT32-ETH01
// variants have IO32/IO33 labelled CFG/485_EN for RS-485 circuitry.
// =============================================================================

#define ESP_BRIDGE_ENABLED  1       // Set to 0 to disable bridge functionality
#define ESP_BRIDGE_BAUD     115200  // Baud rate for ESP32 serial monitoring

// =============================================================================
// SIMULATION MODE - Override hardware I/O with software stubs
// =============================================================================
//
// When SIMULATION_MODE is defined, all motor control I/O is intercepted by
// shadow variables. simulatePulses() generates position feedback based on
// the commanded PWM speed, closing the control loop without real hardware.
//
// Build with: pio run -e simulation
// =============================================================================

#ifdef SIMULATION_MODE

// Shadow state for motor control outputs
static int simPwmAz = PWM_STOP;
static int simPwmAlt = PWM_STOP;
static bool simDirAz = true;    // true = HIGH (East/Up)
static bool simDirAlt = true;

// Fractional pulse accumulators
static float simAccumAz = 0.0f;
static float simAccumAlt = 0.0f;
static unsigned long simLastUpdateMs = 0;

// Override analogWrite - capture PWM values instead of hitting hardware
static void simAnalogWrite(uint32_t pin, uint32_t val) {
    if (pin == PIN_PWM_AZ)       simPwmAz = val;
    else if (pin == PIN_PWM_ALT) simPwmAlt = val;
}
#define analogWrite(pin, val) simAnalogWrite(pin, val)

// Override digitalWrite - capture direction state, but pass through ESP bridge pins
static void simDigitalWrite(uint32_t pin, uint32_t val) {
    if (pin == PIN_DIR_AZ)       simDirAz = (val == AZ_DIR(HIGH));
    else if (pin == PIN_DIR_ALT) simDirAlt = (val == ALT_DIR(HIGH));
    else {
        // Pass through to real hardware for non-motor pins (ESP bridge, etc.)
        PIO_SetOutput(g_APinDescription[pin].pPort, g_APinDescription[pin].ulPin,
                      val, 0, PIO_PULLUP);
    }
}
#define digitalWrite(pin, val) simDigitalWrite(pin, val)

// Override digitalRead - return no-fault state for motor pins, real read for others
static int simDigitalRead(uint32_t pin) {
    if (pin == PIN_FF1_AZ || pin == PIN_FF2_AZ || pin == PIN_FF1_ALT || pin == PIN_FF2_ALT) {
        return LOW;  // Fault flags LOW = no fault
    }
    // Real read for other pins
    return (PIO_Get(g_APinDescription[pin].pPort, PIO_INPUT, g_APinDescription[pin].ulPin) ? HIGH : LOW);
}
#define digitalRead(pin) simDigitalRead(pin)

// Save reference to real analogRead before we override it
static inline int realAnalogRead(uint32_t pin) {
    return analogRead(pin);
}

// Override analogRead - read real ADC for current sensors, stub others
static int simAnalogRead(uint32_t pin) {
    if (pin == PIN_CURRENT_AZ || pin == PIN_CURRENT_ALT) {
        return realAnalogRead(pin);
    }
    // Other analog pins: return mid-rail
    return (int)((CURRENT_SENSOR_OFFSET_V / ADC_REFERENCE_V) * ADC_RESOLUTION_BITS);
}
#define analogRead(pin) simAnalogRead(pin)

// Override pinMode - no-op for motor pins, real setup for others (ESP bridge)
static void simPinMode(uint32_t pin, uint32_t mode) {
    // Only actually configure non-motor pins (ESP bridge pins 2, 3, etc.)
    if (pin != PIN_PWM_AZ && pin != PIN_PWM_ALT &&
        pin != PIN_DIR_AZ && pin != PIN_DIR_ALT &&
        pin != PIN_PULSE_AZ && pin != PIN_PULSE_ALT &&
        pin != PIN_FF1_AZ && pin != PIN_FF2_AZ &&
        pin != PIN_FF1_ALT && pin != PIN_FF2_ALT &&
        pin != PIN_RESET_AZ && pin != PIN_RESET_ALT) {
        if (mode == OUTPUT) {
            PIO_Configure(g_APinDescription[pin].pPort, PIO_OUTPUT_0,
                          g_APinDescription[pin].ulPin, g_APinDescription[pin].ulPinConfiguration);
        } else {
            PIO_Configure(g_APinDescription[pin].pPort, PIO_INPUT,
                          g_APinDescription[pin].ulPin, g_APinDescription[pin].ulPinConfiguration);
        }
    }
}
#define pinMode(pin, mode) simPinMode(pin, mode)

#define attachInterrupt(a, b, c)    ((void)0)
// analogReadResolution is NOT overridden - real 12-bit ADC needed for current sensors

#endif // SIMULATION_MODE

// Flash storage for configuration
DueFlashStorage flashStorage;

// Active configuration (loaded from flash or defaults)
Config cfg;

// =============================================================================
// FORWARD DECLARATIONS
// =============================================================================

const char* getFaultString();
void outputStatus();
void outputStatusIfChanged();

#if ESP_BRIDGE_ENABLED
void setupESPBridge();
void handleESPBridge();
#endif

// =============================================================================
// STATE DEFINITIONS
// =============================================================================

typedef enum {
    STATE_INIT,
    STATE_HOMING,
    STATE_IDLE,
    STATE_DRIVING,
    STATE_FAULT
} SystemState;

typedef enum {
    FAULT_NONE = 0,
    FAULT_AZ_SHORT,
    FAULT_ALT_SHORT,
    FAULT_AZ_OVERTEMP,
    FAULT_ALT_OVERTEMP,
    FAULT_AZ_UNDERVOLT,
    FAULT_ALT_UNDERVOLT,
    FAULT_AZ_OVERCURRENT,
    FAULT_ALT_OVERCURRENT,
    FAULT_AZ_STALL,
    FAULT_ALT_STALL,
    FAULT_AZ_POSITION_BOUNDS,
    FAULT_ALT_POSITION_BOUNDS,
    FAULT_HOMING_ABORTED        // STOP received during a homing: position unknown until re-homed
} FaultCode;

// =============================================================================
// GLOBAL VARIABLES
// =============================================================================

// System state
volatile SystemState systemState = STATE_INIT;
volatile FaultCode faultCode = FAULT_NONE;

// Position tracking (in pulses, 2 pulses = 1 degree)
volatile int32_t positionAz = 0;    // Current azimuth position
volatile int32_t positionAlt = 0;   // Current altitude position

// Pulse timing for debounce and stall detection
volatile unsigned long lastPulseAz = 0;
volatile unsigned long lastPulseAlt = 0;

// Milliseconds since the last accepted pulse on an axis, read race-free:
// the pulse timestamp first, then the clock, so an ISR landing between the
// two can only make the answer smaller. Every stall test must use this.
// The old form, "(now - lastPulseAz) > stallTimeoutMs" with `now` sampled at
// the top of the loop, wrapped to ~4e9 whenever a pulse's millis() ticked
// past `now` inside the loop body, and declared the axis at its limit in
// the middle of a regular full-speed pulse train with the motor at running
// current. About one pulse in a few thousand: 2026-09-08 (alt, +49 deg on
// a descent from the stow) and twice on 2026-09-10 (az, +159 and +156.5),
// each of which sent the re-approach into the switch at full speed and put
// the azimuth zero two or three pulses beyond the cut edge.
static inline unsigned long msSincePulse(volatile unsigned long &lastPulse) {
    unsigned long lp = lastPulse;
    unsigned long now = millis();
    return (now >= lp) ? (now - lp) : 0UL;
}

// Target position (in pulses)
int32_t targetAz = 0;
int32_t targetAlt = 0;

// Set true when a new target is commanded; cleared when motion starts.
// Prevents auto-correcting from stray pulses while idle (which can stall
// into limit switches).
bool newTargetAz = false;
bool newTargetAlt = false;

// Motion state per axis
typedef enum {
    MOTION_IDLE,        // Not moving
    MOTION_DRIVING,     // Moving toward target
    MOTION_STOPPING,    // Decelerating to reverse direction
    MOTION_FINISHING    // At target, ensuring reed switch ends in steady LOW
} MotionState;

MotionState motionStateAz = MOTION_IDLE;
MotionState motionStateAlt = MOTION_IDLE;

// Current direction for each axis (true = positive/increasing, false = negative/decreasing)
bool currentDirAz = true;   // true = East (HIGH), false = West (LOW)
bool currentDirAlt = true;  // true = Up (HIGH), false = Down (LOW)

// Azimuth backlash compensation: pulses to absorb after direction change
volatile int32_t azBacklashRemaining = 0;
bool lastDrivenDirAz = true;  // Last direction az actually drove (for backlash detection)

// Timing for ramps
unsigned long driveStartTimeAz = 0;
unsigned long driveStartTimeAlt = 0;
unsigned long stopStartTimeAz = 0;
unsigned long stopStartTimeAlt = 0;

// Speed tracking for smooth stopping (PWM value when stop was initiated)
int stopStartPwmAz = PWM_STOP;
int stopStartPwmAlt = PWM_STOP;

// Serial input buffers (one for each port)
char serialBuffer[64];
int serialIndex = 0;
char lastLineEndChar = 0;  // Track CR/LF to handle CRLF pairs

#if ENABLE_SERIAL1
char serial1Buffer[64];
int serial1Index = 0;
char lastLineEndChar1 = 0;  // Track CR/LF for Serial1
#endif

// Previous status string (for duplicate suppression on programming port)
char prevStatusLine[128] = "";

// True when current command was received over Serial1 (ESP32/controller),
// false when from Serial (programming port).
bool cmdFromSerial1 = false;

// The status line ends in a checksum, " *HH": the XOR of every character
// before the " *", in hex, as NMEA does (2026-10-02). It replaced the trailing
// "Cal:ON|OFF" field, which the controller used as its end-of-line marker -
// a truncated line failed to end with it. The checksum catches truncation the
// same way and also a corrupted byte mid-line, which the marker could not.
// The calibrator it reported was removed (issue #39).
static int appendStatusChecksum(char *buf, int pos, int size) {
    uint8_t x = 0;
    for (int i = 0; i < pos && buf[i]; i++) x ^= (uint8_t)buf[i];
    return pos + snprintf(buf + pos, size - pos, " *%02X", x);
}

// =============================================================================
// DUAL SERIAL OUTPUT HELPER
// =============================================================================

// Print to Programming Port (Serial) only
// Native USB (SerialUSB) is reserved for ESP32 bridge traffic

void printAll(const char* str) {
    Serial.print(str);
}

void printAllLn(const char* str) {
    Serial.println(str);
}

void printAllFloat(float val, int decimals) {
    Serial.print(val, decimals);
}

void printAllInt(int val) {
    Serial.print(val);
}

void printPrompt() {
    printAll("> ");
}

// =============================================================================
// CONFIGURATION MANAGEMENT
// =============================================================================

uint32_t calculateChecksum(const Config* c) {
    uint32_t sum = 0;
    const uint8_t* p = (const uint8_t*)c;
    // Sum all bytes except the checksum field itself
    for (size_t i = 0; i < sizeof(Config) - sizeof(uint32_t); i++) {
        sum += p[i];
    }
    return sum;
}

void loadDefaults() {
    cfg.magic = CONFIG_MAGIC;
    // Hardware limits (physical limit switches)
    cfg.altHwMin = DEFAULT_ALT_HW_MIN;
    cfg.altHwMax = DEFAULT_ALT_HW_MAX;
    cfg.azHwMin = DEFAULT_AZ_HW_MIN;
    cfg.azHwMax = DEFAULT_AZ_HW_MAX;
    // Software limits (operational, inside hardware limits)
    cfg.altMin = DEFAULT_ALT_MIN;
    cfg.altMax = DEFAULT_ALT_MAX;
    cfg.azMin = DEFAULT_AZ_MIN;
    cfg.azMax = DEFAULT_AZ_MAX;
    cfg.homeAlt = DEFAULT_HOME_ALT;
    cfg.homeAz = DEFAULT_HOME_AZ;
    cfg.rampUpMs = DEFAULT_RAMP_UP_MS;
    cfg.rampDownDeg = DEFAULT_RAMP_DOWN_DEG;
    cfg.stopRampMs = DEFAULT_STOP_RAMP_MS;
    cfg.currentLimit = DEFAULT_CURRENT_LIMIT;
    #ifdef SIMULATION_MODE
    cfg.stallTimeoutMs = SIM_STALL_TIMEOUT_MS;  // Faster stall detection in simulation
    #else
    cfg.stallTimeoutMs = DEFAULT_STALL_TIMEOUT;
    #endif
    cfg.debounceMs = DEFAULT_DEBOUNCE_MS;
    cfg.debounceAltMs = DEFAULT_DEBOUNCE_ALT_MS;
    cfg.backlashAzDeg = DEFAULT_BACKLASH_AZ;
    cfg.checksum = calculateChecksum(&cfg);
}

bool loadConfig() {
    // Read config from flash
    byte* p = flashStorage.readAddress(0);
    memcpy(&cfg, p, sizeof(Config));

    // Validate magic and checksum
    if (cfg.magic != CONFIG_MAGIC) {
        return false;
    }

    uint32_t expectedChecksum = calculateChecksum(&cfg);
    if (cfg.checksum != expectedChecksum) {
        return false;
    }

    return true;
}

void saveConfig() {
    cfg.magic = CONFIG_MAGIC;
    cfg.checksum = calculateChecksum(&cfg);

    // Write config to flash
    byte* data = (byte*)&cfg;
    for (size_t i = 0; i < sizeof(Config); i++) {
        flashStorage.write(i, data[i]);
    }
}

// Helper to get home offset in pulses (from limit / position 0)
int32_t getHomeAzOffsetPulses() {
    return (int32_t)(cfg.homeAz * PULSES_PER_DEGREE);
}

int32_t getHomeAltOffsetPulses() {
    return (int32_t)(cfg.homeAlt * PULSES_PER_DEGREE);
}

// Helper to get ramp down pulses from degrees
int32_t getRampDownPulses() {
    return (int32_t)(cfg.rampDownDeg * PULSES_PER_DEGREE);
}

// =============================================================================
// INTERRUPT SERVICE ROUTINES
// =============================================================================

// Runt-pulse filter: after the rising edge, the pin should remain HIGH for at
// least this many microseconds. Glitches shorter than this are ignored.
#define PULSE_MIN_WIDTH_US 1000

// Encoder statistics per drive, for the debounce-margin question (#32): the
// alt window (100 ms) sits only 28% under the pulse period at full speed
// (128 ms at 3.9 deg/s), so a gravity-assisted descent that runs faster
// rejects real pulses and the counter runs slow while the axis moves. These
// count what the ISR actually saw: pulses rejected by the window, the
// shortest interval it accepted (the true pulse period at speed), and the
// longest interval it rejected (how close a real pulse came to the window -
// near the window means a real pulse, near zero means contact bounce).
// Reset at each driveToLimits, printed with each limit line.
volatile uint32_t encRejectedAz = 0, encRejectedAlt = 0;
volatile unsigned long encMinAcceptedAz = 0, encMinAcceptedAlt = 0;  // 0 = none yet
volatile unsigned long encMaxRejectedAz = 0, encMaxRejectedAlt = 0;
volatile unsigned long encLastAcceptedAz = 0, encLastAcceptedAlt = 0; // interval of the latest accepted pulse: the speed at the stop

// The motor-on/coast gate (ENCODER_COAST_MS): whether each motor is driven,
// and when it was last switched off. Set by writeMotorPwm, the one way the
// motor PWM is written, and read by the ISRs. Edges outside the gate are
// counted here instead of in the position, since the last homing.
volatile bool motorOnAz = false, motorOnAlt = false;
volatile unsigned long motorOffMsAz = 0, motorOffMsAlt = 0;
volatile uint32_t encIgnoredAz = 0, encIgnoredAlt = 0;
// What the encoders did with the gate open (motor driven or coasting) between
// one homing's end and the next one's start - slews and tracking, not the
// homing's own approach: edges counted up and down, edges dropped as runts
// (the pin LOW again PULSE_MIN_WIDTH_US after the interrupt) and edges
// dropped by the debounce window. Printed at the start of every homing.
// 2026-12-02: the altitude counter ran 7 deg from the mount during a pulsar
// run (and on 10-26/27), with nothing ignored by the gate and nothing on
// record of what the reed did while the motor stepped; a step whose edge is
// dropped drives on to the next magnet, a degree of travel for half a degree
// of count.
volatile uint32_t encUpAz = 0, encDownAz = 0, encUpAlt = 0, encDownAlt = 0;
volatile uint32_t encRuntAz = 0, encRuntAlt = 0, encDebouncedAz = 0, encDebouncedAlt = 0;
// The end of each move (MOTION_FINISHING) creeps on until the reed reads
// steady LOW, for two seconds at most: how many times it ran out its two
// seconds, and how many main-loop passes it spent creeping, same interval.
uint32_t finishTimeoutsAz = 0, finishTimeoutsAlt = 0, finishDriveLoopsAz = 0, finishDriveLoopsAlt = 0;

static inline bool encoderGateOpen(bool alt, unsigned long now) {
    if (alt ? motorOnAlt : motorOnAz) return true;
    return (now - (alt ? motorOffMsAlt : motorOffMsAz)) < ENCODER_COAST_MS;
}

static void resetEncoderStats() {
    noInterrupts();
    encRejectedAz = encRejectedAlt = 0;
    encMinAcceptedAz = encMinAcceptedAlt = 0;
    encMaxRejectedAz = encMaxRejectedAlt = 0;
    encLastAcceptedAz = encLastAcceptedAlt = 0;
    interrupts();
}

static String encoderStats(bool alt) {
    uint32_t rej = alt ? encRejectedAlt : encRejectedAz;
    unsigned long minAcc = alt ? encMinAcceptedAlt : encMinAcceptedAz;
    unsigned long maxRej = alt ? encMaxRejectedAlt : encMaxRejectedAz;
    unsigned long last = alt ? encLastAcceptedAlt : encLastAcceptedAz;
    unsigned long window = alt ? cfg.debounceAltMs : cfg.debounceMs;
    return " [enc: rejected " + String(rej)
         + ", min accepted " + (minAcc ? String(minAcc) + " ms" : String("-"))
         + ", last accepted " + (last ? String(last) + " ms" : String("-"))
         + ", max rejected " + String(maxRej) + " ms"
         + ", window " + String(window) + " ms]";
}

void pulseAzISR() {
    // Reject runt pulses — confirm the pin is still HIGH after a brief delay
    delayMicroseconds(PULSE_MIN_WIDTH_US);
    if (digitalRead(PIN_PULSE_AZ) != HIGH) {
        if (encoderGateOpen(false, millis())) encRuntAz++;
        return;
    }

    unsigned long now = millis();
    if (!encoderGateOpen(false, now)) {   // motor off and the coast over: not the mount
        encIgnoredAz++;
        return;
    }
    unsigned long interval = now - lastPulseAz;
    if (interval >= cfg.debounceMs) {
        if (azBacklashRemaining > 0) {
            // Absorb backlash pulse - motor is taking up gear slack
            azBacklashRemaining--;
        } else {
            // Determine direction from DIR pin state
            if (digitalRead(PIN_DIR_AZ) == AZ_DIR(HIGH)) {
                positionAz++;   // Moving East (increasing)
                encUpAz++;
            } else {
                positionAz--;   // Moving West (decreasing)
                encDownAz++;
            }
        }
        if (encMinAcceptedAz == 0 || interval < encMinAcceptedAz) encMinAcceptedAz = interval;
        encLastAcceptedAz = interval;
        lastPulseAz = now;  // Only update on pulses that pass debounce
    } else {
        encRejectedAz++;
        encDebouncedAz++;
        if (interval > encMaxRejectedAz) encMaxRejectedAz = interval;
    }
}

void pulseAltISR() {
    delayMicroseconds(PULSE_MIN_WIDTH_US);
    if (digitalRead(PIN_PULSE_ALT) != HIGH) {
        if (encoderGateOpen(true, millis())) encRuntAlt++;
        return;
    }

    unsigned long now = millis();
    if (!encoderGateOpen(true, now)) {
        encIgnoredAlt++;
        return;
    }
    unsigned long interval = now - lastPulseAlt;
    if (interval >= cfg.debounceAltMs) {
        // Determine direction from DIR pin state
        if (digitalRead(PIN_DIR_ALT) == ALT_DIR(HIGH)) {
            positionAlt++;  // Moving Up (increasing)
            encUpAlt++;
        } else {
            positionAlt--;  // Moving Down (decreasing)
            encDownAlt++;
        }
        if (encMinAcceptedAlt == 0 || interval < encMinAcceptedAlt) encMinAcceptedAlt = interval;
        encLastAcceptedAlt = interval;
        lastPulseAlt = now;  // Only update on pulses that pass debounce
    } else {
        encRejectedAlt++;
        encDebouncedAlt++;
        if (interval > encMaxRejectedAlt) encMaxRejectedAlt = interval;
    }
}

// =============================================================================
// SIMULATION - Pulse Generation
// =============================================================================

#ifdef SIMULATION_MODE
/**
 * Generate simulated encoder pulses based on current motor PWM output.
 * Must be called every loop iteration (including inside performHoming loops).
 *
 * Converts the shadow PWM value to a speed fraction, accumulates fractional
 * pulses over real elapsed time, and updates the volatile position counters.
 * Simulates physical hard stops at the configured position limits - when
 * position reaches a limit, pulses stop (just like a real stalled motor),
 * which naturally triggers the stall detection logic.
 */
void simulatePulses() {
    unsigned long now = millis();
    if (simLastUpdateMs == 0) {
        simLastUpdateMs = now;
        return;
    }

    float dt = (float)(now - simLastUpdateMs) / 1000.0f;
    simLastUpdateMs = now;
    if (dt <= 0.0f || dt > 0.5f) return;  // Guard against timing glitches

    float maxPulseRate = SIM_MAX_SPEED_DEG_S * PULSES_PER_DEGREE;

    // Simulated hard stops at HARDWARE limits (physical limit switches)
    int32_t azLimitLow  = (int32_t)(cfg.azHwMin * PULSES_PER_DEGREE);
    int32_t azLimitHigh = (int32_t)(cfg.azHwMax * PULSES_PER_DEGREE);
    int32_t altLimitLow  = (int32_t)(cfg.altHwMin * PULSES_PER_DEGREE);
    int32_t altLimitHigh = (int32_t)(cfg.altHwMax * PULSES_PER_DEGREE);

    // --- Azimuth axis ---
    float speedAz = (float)(PWM_STOP - simPwmAz) / (float)(PWM_STOP - PWM_FULL_SPEED);
    if (speedAz > 0.0f) {
        simAccumAz += speedAz * maxPulseRate * dt;
        while (simAccumAz >= 1.0f) {
            int32_t nextPos = simDirAz ? (positionAz + 1) : (positionAz - 1);
            if (nextPos < azLimitLow || nextPos > azLimitHigh) {
                simAccumAz = 0.0f;  // Hit simulated hard stop
                break;
            }
            simAccumAz -= 1.0f;
            positionAz = nextPos;
            lastPulseAz = now;
        }
    }

    // --- Altitude axis ---
    float speedAlt = (float)(PWM_STOP - simPwmAlt) / (float)(PWM_STOP - PWM_FULL_SPEED);
    if (speedAlt > 0.0f) {
        simAccumAlt += speedAlt * maxPulseRate * dt;
        while (simAccumAlt >= 1.0f) {
            int32_t nextPos = simDirAlt ? (positionAlt + 1) : (positionAlt - 1);
            if (nextPos < altLimitLow || nextPos > altLimitHigh) {
                simAccumAlt = 0.0f;
                break;
            }
            simAccumAlt -= 1.0f;
            positionAlt = nextPos;
            lastPulseAlt = now;
        }
    }
}
#endif // SIMULATION_MODE

// =============================================================================
// MOTOR CONTROL FUNCTIONS
// =============================================================================

// Every write of a motor's PWM goes through here, so the encoder gate knows
// whether the motor is driven and when it stopped. Other pins pass through.
void writeMotorPwm(int pin, int val) {
    bool on = (val != PWM_STOP);
    if (pin == PIN_PWM_AZ) {
        if (motorOnAz && !on) motorOffMsAz = millis();
        motorOnAz = on;
    } else if (pin == PIN_PWM_ALT) {
        if (motorOnAlt && !on) motorOffMsAlt = millis();
        motorOnAlt = on;
    }
    analogWrite(pin, val);
}

void stopMotorAz() {
    writeMotorPwm(PIN_PWM_AZ, PWM_STOP);
    motionStateAz = MOTION_IDLE;
}

void stopMotorAlt() {
    writeMotorPwm(PIN_PWM_ALT, PWM_STOP);
    motionStateAlt = MOTION_IDLE;
}

void stopAllMotors() {
    stopMotorAz();
    stopMotorAlt();
}

// Helper to check if an axis is moving
bool isMovingAz() { return motionStateAz != MOTION_IDLE; }
bool isMovingAlt() { return motionStateAlt != MOTION_IDLE; }

void enableDrivers() {
    digitalWrite(PIN_RESET_AZ, HIGH);
    digitalWrite(PIN_RESET_ALT, HIGH);
}

void disableDrivers() {
    digitalWrite(PIN_RESET_AZ, LOW);
    digitalWrite(PIN_RESET_ALT, LOW);
}

/**
 * Calculate PWM value based on distance to target and time since start.
 * Uses linear ramp-up and quadratic ramp-down.
 *
 * @param pulsesRemaining Absolute distance to target in pulses
 * @param driveStartTime Time when motion started (millis)
 * @return PWM value (255 = stop, 0 = full speed)
 */
int calculatePWM(int32_t pulsesRemaining, unsigned long driveStartTime) {
    unsigned long elapsed = millis() - driveStartTime;
    int pwmSpeed;
    int32_t rampDownPulses = getRampDownPulses();

    // Ramp-down phase: quadratic deceleration near target
    if (pulsesRemaining <= rampDownPulses && pulsesRemaining > 0) {
        // Speed decreases quadratically as we approach target
        int speedReduction = pulsesRemaining * pulsesRemaining;
        pwmSpeed = 218 - speedReduction;
        if (pwmSpeed < PWM_FULL_SPEED) pwmSpeed = PWM_FULL_SPEED;
        if (pwmSpeed > PWM_MIN_SPEED) pwmSpeed = PWM_MIN_SPEED;
        return pwmSpeed;
    }

    // Ramp-up phase: linear acceleration at start
    if (elapsed < cfg.rampUpMs) {
        // Linear interpolation from PWM_MIN_SPEED to PWM_FULL_SPEED
        float rampFraction = (float)elapsed / (float)cfg.rampUpMs;
        pwmSpeed = PWM_MIN_SPEED - (int)(rampFraction * (PWM_MIN_SPEED - PWM_FULL_SPEED));
        if (pwmSpeed < PWM_FULL_SPEED) pwmSpeed = PWM_FULL_SPEED;
        return pwmSpeed;
    }

    // Cruise phase: full speed
    return PWM_FULL_SPEED;
}

// =============================================================================
// CURRENT SENSING
// =============================================================================

// Auto-calibrated zero-current offsets (set during startup)
float currentOffsetAz = CURRENT_SENSOR_OFFSET_V;
float currentOffsetAlt = CURRENT_SENSOR_OFFSET_V;

// XTRACE (USB diagnostic): stream both raw readings against frozen offsets.
static unsigned long xtraceUntil = 0;
static float xtraceOffAz = CURRENT_SENSOR_OFFSET_V, xtraceOffAlt = CURRENT_SENSOR_OFFSET_V;
static void xtraceSample() {
    if (xtraceUntil == 0) return;
    if ((long)(millis() - xtraceUntil) >= 0) { xtraceUntil = 0; Serial.println("XTRACE END"); return; }
    long sa = 0, sb = 0;
    for (int i = 0; i < 8; i++) { sa += analogRead(PIN_CURRENT_AZ); sb += analogRead(PIN_CURRENT_ALT); }
    float va = (ADC_REFERENCE_V / ADC_RESOLUTION_BITS) * (sa / 8.0f);
    float vb = (ADC_REFERENCE_V / ADC_RESOLUTION_BITS) * (sb / 8.0f);
    Serial.print("X "); Serial.print(millis()); Serial.print(' ');
    Serial.print((va - xtraceOffAz) / CURRENT_SENSOR_SENSITIVITY, 2); Serial.print(' ');
    Serial.print((vb - xtraceOffAlt) / CURRENT_SENSOR_SENSITIVITY, 2); Serial.print(' ');
    Serial.print((int)motionStateAz); Serial.print(' '); Serial.print((int)motionStateAlt); Serial.print(' ');
    Serial.print(positionAz); Serial.print(' '); Serial.println(positionAlt);
}

void calibrateCurrentSensors() {
    // Average multiple readings with motors off to find true zero offset
    const int samples = 50;
    long sumAz = 0;
    long sumAlt = 0;

    printAllLn("Calibrating current sensors...");

    for (int i = 0; i < samples; i++) {
        sumAz += analogRead(PIN_CURRENT_AZ);
        sumAlt += analogRead(PIN_CURRENT_ALT);
        delay(10);
    }

    float avgAdcAz = (float)sumAz / samples;
    float avgAdcAlt = (float)sumAlt / samples;

    // Convert ADC readings to voltage - this is our zero-current offset
    currentOffsetAz = (ADC_REFERENCE_V / ADC_RESOLUTION_BITS) * avgAdcAz;
    currentOffsetAlt = (ADC_REFERENCE_V / ADC_RESOLUTION_BITS) * avgAdcAlt;

    printAll("  Az offset: ");
    printAllFloat(currentOffsetAz, 3);
    printAllLn("V");
    printAll("  Alt offset: ");
    printAllFloat(currentOffsetAlt, 3);
    printAllLn("V");
}

// Exponential moving average for display (alpha = 0.2 gives ~5-sample smoothing)
// Alpha = 0.02 at 100Hz loop rate gives ~0.5s time constant (~1s to settle)
#define CURRENT_FILTER_ALPHA 0.02f
float filteredCurrentAz = 0.0f;
float filteredCurrentAlt = 0.0f;

float readCurrentAzRaw() {
    int adcValue = analogRead(PIN_CURRENT_AZ);
    float voltage = (ADC_REFERENCE_V / ADC_RESOLUTION_BITS) * adcValue;
    return (voltage - currentOffsetAz) / CURRENT_SENSOR_SENSITIVITY;
}

float readCurrentAltRaw() {
    int adcValue = analogRead(PIN_CURRENT_ALT);
    float voltage = (ADC_REFERENCE_V / ADC_RESOLUTION_BITS) * adcValue;
    return (voltage - currentOffsetAlt) / CURRENT_SENSOR_SENSITIVITY;
}

// Slowly track the zero-current offset while motor is idle, so that long-term
// sensor drift (temperature, supply variation) doesn't show up as a constant
// baseline current. Slow time constant so brief noise doesn't pull the offset.
#define OFFSET_TRACK_ALPHA 0.005f
#define OFFSET_TRACK_IDLE_LOOPS 200     // 2 s at the 10 ms loop before the zero is tracked

void updateFilteredCurrents() {
    int adcAz  = analogRead(PIN_CURRENT_AZ);
    int adcAlt = analogRead(PIN_CURRENT_ALT);
    float vAz  = (ADC_REFERENCE_V / ADC_RESOLUTION_BITS) * adcAz;
    float vAlt = (ADC_REFERENCE_V / ADC_RESOLUTION_BITS) * adcAlt;

    // Re-zero offsets while idle - but only once the axis has been idle for
    // OFFSET_TRACK_IDLE_LOOPS, and never during a homing. Two lessons from
    // 2026-09-14: (1) the homing back-off drove both motors with the axes
    // still marked idle, so this tracker pulled the azimuth zero ~0.4 A
    // toward the back-off current, and every reading on the re-approach
    // (creep level, the "0.4 A" left after the cut, the I= at the stall)
    // carried that error - it was read as crosstalk from the other axis
    // until an XTRACE with frozen offsets showed the sensor itself at 0.00 A;
    // (2) the post-slew braking transient pulls it the same way for a
    // second or two. A homing measures its own zero at rest before the
    // drives move (measureHomingCurrentZero) and must keep it.
    static int idleLoopsAz = 0, idleLoopsAlt = 0;
    idleLoopsAz  = (motionStateAz  == MOTION_IDLE) ? idleLoopsAz  + 1 : 0;
    idleLoopsAlt = (motionStateAlt == MOTION_IDLE) ? idleLoopsAlt + 1 : 0;
    if (systemState != STATE_HOMING) {
        if (idleLoopsAz > OFFSET_TRACK_IDLE_LOOPS) {
            currentOffsetAz += OFFSET_TRACK_ALPHA * (vAz - currentOffsetAz);
        }
        if (idleLoopsAlt > OFFSET_TRACK_IDLE_LOOPS) {
            currentOffsetAlt += OFFSET_TRACK_ALPHA * (vAlt - currentOffsetAlt);
        }
    }

    float rawAz  = (vAz  - currentOffsetAz)  / CURRENT_SENSOR_SENSITIVITY;
    float rawAlt = (vAlt - currentOffsetAlt) / CURRENT_SENSOR_SENSITIVITY;
    filteredCurrentAz  += CURRENT_FILTER_ALPHA * (rawAz  - filteredCurrentAz);
    filteredCurrentAlt += CURRENT_FILTER_ALPHA * (rawAlt - filteredCurrentAlt);
}

// =============================================================================
// SAFETY CHECKS
// =============================================================================

// Require the same fault to persist for this many consecutive checks before
// it is treated as real. Suppresses transient driver fault reports caused by
// inductive kickback when motors stop or brief supply sag during inrush.
#define FAULT_FLAG_PERSIST_COUNT 5

FaultCode checkFaultFlagsRaw() {
    int ff1Az = digitalRead(PIN_FF1_AZ);
    int ff2Az = digitalRead(PIN_FF2_AZ);
    int ff1Alt = digitalRead(PIN_FF1_ALT);
    int ff2Alt = digitalRead(PIN_FF2_ALT);

    // Check azimuth faults
    if (ff1Az == LOW && ff2Az == HIGH) return FAULT_AZ_SHORT;
    if (ff1Az == HIGH && ff2Az == LOW) return FAULT_AZ_OVERTEMP;
    if (ff1Az == HIGH && ff2Az == HIGH) return FAULT_AZ_UNDERVOLT;

    // Check altitude faults
    if (ff1Alt == LOW && ff2Alt == HIGH) return FAULT_ALT_SHORT;
    if (ff1Alt == HIGH && ff2Alt == LOW) return FAULT_ALT_OVERTEMP;
    if (ff1Alt == HIGH && ff2Alt == HIGH) return FAULT_ALT_UNDERVOLT;

    return FAULT_NONE;
}

FaultCode checkFaultFlags() {
    static FaultCode pendingFault = FAULT_NONE;
    static int pendingCount = 0;

    FaultCode now = checkFaultFlagsRaw();
    if (now == FAULT_NONE) {
        pendingFault = FAULT_NONE;
        pendingCount = 0;
        return FAULT_NONE;
    }
    if (now == pendingFault) {
        pendingCount++;
        if (pendingCount >= FAULT_FLAG_PERSIST_COUNT) {
            return now;
        }
    } else {
        pendingFault = now;
        pendingCount = 1;
    }
    return FAULT_NONE;
}

FaultCode checkCurrentLimits() {
    if (isMovingAz()) {
        if (fabs(filteredCurrentAz) > cfg.currentLimit) {
            return FAULT_AZ_OVERCURRENT;
        }
    }

    if (isMovingAlt()) {
        if (fabs(filteredCurrentAlt) > cfg.currentLimit) {
            return FAULT_ALT_OVERCURRENT;
        }
    }

    return FAULT_NONE;
}

FaultCode checkStall() {
    unsigned long now = millis();

    // Only check for stall when actively driving and enough time has elapsed
    // since the drive started for the timeout to be meaningful
    if (motionStateAz == MOTION_DRIVING &&
        (now - driveStartTimeAz) > cfg.stallTimeoutMs &&
        msSincePulse(lastPulseAz) > cfg.stallTimeoutMs) {
        return FAULT_AZ_STALL;
    }

    if (motionStateAlt == MOTION_DRIVING &&
        (now - driveStartTimeAlt) > cfg.stallTimeoutMs &&
        msSincePulse(lastPulseAlt) > cfg.stallTimeoutMs) {
        return FAULT_ALT_STALL;
    }

    return FAULT_NONE;
}

// Position bounds tolerance - if position exceeds hardware limits by this much,
// something is seriously wrong (encoder noise, broken stop, etc.)
#define POSITION_BOUNDS_TOLERANCE 5.0  // degrees beyond hardware limits = fault

FaultCode checkPositionBounds() {
    // Convert pulse counts to degrees
    float azDeg = positionAz / (float)PULSES_PER_DEGREE;
    float altDeg = positionAlt / (float)PULSES_PER_DEGREE;

    // Check if position exceeds hardware limits + tolerance
    // This catches encoder miscounts, broken hard stops, etc.
    if (azDeg < cfg.azHwMin - POSITION_BOUNDS_TOLERANCE ||
        azDeg > cfg.azHwMax + POSITION_BOUNDS_TOLERANCE) {
        return FAULT_AZ_POSITION_BOUNDS;
    }

    if (altDeg < cfg.altHwMin - POSITION_BOUNDS_TOLERANCE ||
        altDeg > cfg.altHwMax + POSITION_BOUNDS_TOLERANCE) {
        return FAULT_ALT_POSITION_BOUNDS;
    }

    return FAULT_NONE;
}

void runSafetyChecks() {
    FaultCode fault;

    // Check position bounds first (catches encoder/mechanical failures)
    fault = checkPositionBounds();
    if (fault != FAULT_NONE) {
        stopAllMotors();
        faultCode = fault;
        systemState = STATE_FAULT;
        return;
    }

    // Check fault flags from motor drivers
    fault = checkFaultFlags();
    if (fault != FAULT_NONE) {
        stopAllMotors();
        faultCode = fault;
        systemState = STATE_FAULT;
        return;
    }

    // Check current limits
    fault = checkCurrentLimits();
    if (fault != FAULT_NONE) {
        stopAllMotors();
        faultCode = fault;
        systemState = STATE_FAULT;
        return;
    }

    // Check for stalled motors (but not during homing - stall is expected at limits)
    if (systemState == STATE_DRIVING) {
        fault = checkStall();
        if (fault != FAULT_NONE) {
            // If the stalled axis was driving toward a hardware limit, treat the
            // stall as "arrived at limit": snap position to the limit value and
            // clear the stall instead of faulting. This handles the case where
            // accumulated encoder drift makes us think we're slightly above the
            // limit when we're physically already against it.
            if (fault == FAULT_AZ_STALL && !currentDirAz &&
                (positionAz / (float)PULSES_PER_DEGREE) <= cfg.azHwMin + 2.0) {
                stopMotorAz();
                positionAz = (int32_t)(cfg.azHwMin * PULSES_PER_DEGREE);
                targetAz = positionAz;
                printAllLn("Az limit reached (snap to limit)");
                return;
            }
            if (fault == FAULT_ALT_STALL && !currentDirAlt &&
                (positionAlt / (float)PULSES_PER_DEGREE) <= cfg.altHwMin + 2.0) {
                stopMotorAlt();
                positionAlt = (int32_t)(cfg.altHwMin * PULSES_PER_DEGREE);
                targetAlt = positionAlt;
                printAllLn("Alt limit reached (snap to limit)");
                return;
            }
            stopAllMotors();
            faultCode = fault;
            systemState = STATE_FAULT;
            return;
        }
    }
}

// =============================================================================
// POSITION VALIDATION
// =============================================================================

// Two-tier limit system:
// 1. Hardware limits - the ends of travel, rejected outright here
// 2. Software limits - operational limits, can be exceeded by up to TOLERANCE
//
// "Hardware" is only half true, and the half that is false is altHwMax. Every
// limit here is a comparison against positionAlt/positionAz, i.e. against the
// encoder count, so all of them constrain where the firmware BELIEVES the dish
// is. For altHwMin, azHwMin and azHwMax a physical switch backs that belief up.
// For altHwMax there is no switch: it is not a physical stop and it HAS been
// exceeded (2026-08-21, after the altitude axis lost counts). Treat a target
// inside these limits as validated against the count, never as safe by
// construction. See issue #16.
//
// Normal operation stays within software limits.
// Exceeding software limits by up to TOLERANCE triggers a warning but is allowed.
// Exceeding software limits by more than TOLERANCE, or any hardware limit, is rejected.

bool isValidTarget(float altDeg, float azDeg) {
    // Check HARDWARE limits first (the ends of travel - reject, never clamp)
    if (altDeg < cfg.altHwMin || altDeg > cfg.altHwMax) {
        printAll("ERROR: Altitude ");
        printAllFloat(altDeg, 1);
        printAll(" exceeds hardware limits (");
        printAllFloat(cfg.altHwMin, 1);
        printAll(" to ");
        printAllFloat(cfg.altHwMax, 1);
        printAllLn(" deg)");
        return false;
    }

    if (azDeg < cfg.azHwMin || azDeg > cfg.azHwMax) {
        printAll("ERROR: Azimuth ");
        printAllFloat(azDeg, 1);
        printAll(" exceeds hardware limits (");
        printAllFloat(cfg.azHwMin, 1);
        printAll(" to ");
        printAllFloat(cfg.azHwMax, 1);
        printAllLn(" deg)");
        return false;
    }

    // Check SOFTWARE limits with tolerance
    float altTolMin = cfg.altMin - SOFTWARE_LIMIT_TOLERANCE;
    float altTolMax = cfg.altMax + SOFTWARE_LIMIT_TOLERANCE;
    float azTolMin = cfg.azMin - SOFTWARE_LIMIT_TOLERANCE;
    float azTolMax = cfg.azMax + SOFTWARE_LIMIT_TOLERANCE;

    // Clamp tolerance limits to hardware limits
    if (altTolMin < cfg.altHwMin) altTolMin = cfg.altHwMin;
    if (altTolMax > cfg.altHwMax) altTolMax = cfg.altHwMax;
    if (azTolMin < cfg.azHwMin) azTolMin = cfg.azHwMin;
    if (azTolMax > cfg.azHwMax) azTolMax = cfg.azHwMax;

    // Check altitude against software limits + tolerance
    if (altDeg < altTolMin || altDeg > altTolMax) {
        printAll("ERROR: Altitude ");
        printAllFloat(altDeg, 1);
        printAll(" exceeds software limits + tolerance (");
        printAllFloat(altTolMin, 1);
        printAll(" to ");
        printAllFloat(altTolMax, 1);
        printAllLn(" deg)");
        return false;
    }

    // Check azimuth against software limits + tolerance
    if (azDeg < azTolMin || azDeg > azTolMax) {
        printAll("ERROR: Azimuth ");
        printAllFloat(azDeg, 1);
        printAll(" exceeds software limits + tolerance (");
        printAllFloat(azTolMin, 1);
        printAll(" to ");
        printAllFloat(azTolMax, 1);
        printAllLn(" deg)");
        return false;
    }

    // Warn if exceeding software limits (but within tolerance)
    if (altDeg < cfg.altMin || altDeg > cfg.altMax) {
        printAll("WARNING: Altitude ");
        printAllFloat(altDeg, 1);
        printAll(" outside software limits (");
        printAllFloat(cfg.altMin, 1);
        printAll(" to ");
        printAllFloat(cfg.altMax, 1);
        printAllLn(" deg)");
    }

    if (azDeg < cfg.azMin || azDeg > cfg.azMax) {
        printAll("WARNING: Azimuth ");
        printAllFloat(azDeg, 1);
        printAll(" outside software limits (");
        printAllFloat(cfg.azMin, 1);
        printAll(" to ");
        printAllFloat(cfg.azMax, 1);
        printAllLn(" deg)");
    }

    return true;
}

// =============================================================================
// HOMING SEQUENCE
// =============================================================================

// Helper: drive both axes toward their limits until no pulses for stallTimeoutMs.
// Uses the normal ramp-up profile, then cruises at full speed (no ramp-down,
// since we're driving to a limit switch). With slowFinal - the re-approach,
// where the counter is already relative to the first stop - each axis drops
// to creep speed within HOMING_SLOW_APPROACH_PULSES of it, so the coast past
// the switch, and with it the rest position the zero is taken from, stays a
// small fraction of a magnet pitch. Returns false if a fault occurred.
// The azimuth zero reference (#32). The limit switch cuts the motor current
// at a repeatable point, but the axis then coasts a further 0.3-0.7 deg
// even at creep speed - a 3 m dish on low-friction bearings has the
// momentum - and that coast varies by about a magnet pitch, so any zero
// taken from the REST position landed on one magnet or the next by luck.
// The cut itself is sharp (raw current collapses within one sample), and
// the first counted reed edge after it is the same physical magnet every
// time (probe of 2026-09-09: six cycles, one edge 92-152 ms after the cut in
// each, rest scattered over a pitch beyond it). driveToLimits captures the
// counter value at that edge on the re-approach; refineZeroPositiveEdge
// makes it the zero. INT32_MIN = not captured (no edge followed the cut).
static int32_t azCutEdgePosition = INT32_MIN;
static unsigned long azCutToEdgeMs = 0;
// Whether each axis met its switch at creep speed on the last driveToLimits -
// stalled while its PWM was PWM_MIN_SPEED inside the slow band. The first
// approach only slows if the counter it inherited was right; an axis that
// arrived at full speed has coasted an unknown way past its switch and its
// rest is no basis for a zero (issue #33).
static bool azArrivedCreeping = false;
static bool altArrivedCreeping = false;
static float azCutFromA = 0.0f, azCutToA = 0.0f;   // creep level and reading at the cut, for the log

// Eight conversions averaged (~0.3 ms) to take the PWM ripple off a single
// sample; the cut detector below compares this against an absolute level.
static float rawCurrentAz() {
    long sum = 0;
    for (int i = 0; i < 8; i++) sum += analogRead(PIN_CURRENT_AZ);
    float v = (ADC_REFERENCE_V / ADC_RESOLUTION_BITS) * (sum / 8.0f);
    return (v - currentOffsetAz) / CURRENT_SENSOR_SENSITIVITY;
}

// Measure the current sensors' zero with the motors stopped and the axes at
// rest, as the boot does, and take it as the offset for this homing. The raw
// readings the cut detector compares against an absolute level are then
// referenced to a zero measured minutes before the cut, not hours (the probe
// of 2026-09-09 found a constant +0.15 A against the boot zero). The idle
// tracker carries on from here afterwards. Logged as the shift from the
// previous zero, so a sensor that has genuinely moved shows in the record.
static void measureHomingCurrentZero() {
    stopAllMotors();
    delay(500);                          // let any coast and braking current die
    long sumAz = 0, sumAlt = 0;
    const int samples = 64;
    for (int i = 0; i < samples; i++) {
        sumAz += analogRead(PIN_CURRENT_AZ);
        sumAlt += analogRead(PIN_CURRENT_ALT);
        delay(2);
    }
    float newAz = (ADC_REFERENCE_V / ADC_RESOLUTION_BITS) * ((float)sumAz / samples);
    float newAlt = (ADC_REFERENCE_V / ADC_RESOLUTION_BITS) * ((float)sumAlt / samples);
    float shiftAz = (newAz - currentOffsetAz) / CURRENT_SENSOR_SENSITIVITY;
    float shiftAlt = (newAlt - currentOffsetAlt) / CURRENT_SENSOR_SENSITIVITY;
    currentOffsetAz = newAz;
    currentOffsetAlt = newAlt;
    String m = "Homing: current zero re-measured at rest (shift az "
             + String(shiftAz, 2) + " A, alt " + String(shiftAlt, 2) + " A)";
    Serial.println(m);
    Serial1.println(m);
}

// Serial service inside the homing loops (issue #34). performHoming blocks
// for up to a minute and used to read nothing in that time, so the Due's
// 128-byte Serial1 ring filled with the controller's STATUS polls after ~16 s
// and the SAM core discarded everything after: the fragments ("STATUSSTATUS",
// "TATUS") parsed when the homing ended, and - worse - a STOP sent during a
// homing was either dropped or executed only after it finished. Every homing
// loop now pumps both ports: STATUS is answered (so the controller sees live
// progress instead of a burst afterwards), STOP aborts the homing into a
// fault that RESET clears (the position is unknown until the next HOME),
// anything else is refused with "busy". Commands never queue behind a homing.
static volatile bool homingStopRequested = false;
static char homingLineUsb[32], homingLineS1[32];
static int homingLineUsbLen = 0, homingLineS1Len = 0;
void processCommand(const char* buffer);
bool strEqualsIgnoreCase(const char* a, const char* b);

static void homingHandleLine(char* line, bool fromSerial1) {
    while (*line == ' ') line++;
    if (*line == '\0') return;
    if (strEqualsIgnoreCase(line, "STATUS")) {
        cmdFromSerial1 = fromSerial1;
        processCommand("STATUS");
        cmdFromSerial1 = false;
        return;
    }
    if (strEqualsIgnoreCase(line, "STOP")) {
        homingStopRequested = true;
        return;
    }
    String m = String("Homing: busy - ignored '") + line + "'";
    Serial.println(m);
    if (fromSerial1) Serial1.println(m);
}

static void homingPumpPort(Stream& port, char* buf, int& len, bool fromSerial1) {
    while (port.available() > 0) {
        char c = (char)port.read();
        if (c == '\n' || c == '\r') {
            if (len > 0) { buf[len] = '\0'; homingHandleLine(buf, fromSerial1); }
            len = 0;
        } else if (len < 31) {
            buf[len++] = c;
        } else {
            len = 0;            // overlong: not a command, drop the line
        }
    }
}

// Returns true when the homing must stop: motors already off, fault latched.
static bool homingServiceSerial() {
    homingPumpPort(Serial, homingLineUsb, homingLineUsbLen, false);
    #if ENABLE_SERIAL1
    homingPumpPort(Serial1, homingLineS1, homingLineS1Len, true);
    #endif
    if (!homingStopRequested) return false;
    stopAllMotors();
    faultCode = FAULT_HOMING_ABORTED;
    systemState = STATE_FAULT;
    printAllLn("Homing ABORTED: STOP received - position unknown, RESET then HOME");
    return true;
}

static bool driveToLimits(bool slowFinal, int32_t bandLow = -HOMING_SLOW_APPROACH_PULSES) {
    azCutEdgePosition = INT32_MIN;
    azCutToEdgeMs = 0;
    azArrivedCreeping = false;
    altArrivedCreeping = false;
    bool azArmed = false;          // creep current seen after the brake
    float azCreepA = 0.0f;         // running mean of the driving current while creeping (for the log)
    float azDriveSign = 1.0f;      // sign of the raw reading while driving, fixed by the creep's surge
    int azLowCount = 0;            // consecutive raw samples below the driving level
    bool azCutSeen = false;
    unsigned long azCutMs = 0;
    int32_t azPosAtCut = 0;
    int32_t azPosAtFirstLow = 0;   // counter and time at the first low sample: the cut is booked there, not at confirmation
    unsigned long azMsAtFirstLow = 0;
    int azEdgesAfterCut = 0;       // counted edges after the cut: more than 2 means it was not a cut
    lastPulseAz = millis();
    lastPulseAlt = millis();
    resetEncoderStats();

    digitalWrite(PIN_DIR_AZ, AZ_DIR(LOW));
    digitalWrite(PIN_DIR_ALT, ALT_DIR(LOW));

    unsigned long startTime = millis();
    writeMotorPwm(PIN_PWM_AZ, PWM_MIN_SPEED);
    writeMotorPwm(PIN_PWM_ALT, PWM_MIN_SPEED);

    motionStateAz = MOTION_DRIVING;
    motionStateAlt = MOTION_DRIVING;

    bool azAtLimit = false;
    bool altAtLimit = false;
    unsigned long azBrakeStart = 0;    // slowFinal: when the axis entered the slow zone
    unsigned long altBrakeStart = 0;

    while (!azAtLimit || !altAtLimit) {
        unsigned long now = millis();

        // Ramp up using calculatePWM (pass huge remaining so ramp-down branch
        // is never taken, only ramp-up + cruise)
        int currentPwm = calculatePWM(INT32_MAX, startTime);
        int azPwm = currentPwm;
        int altPwm = currentPwm;
        if (slowFinal) {
            // Entering the slow zone: stop first (HOMING_SLOW_BRAKE_MS), then
            // creep, so the switch is met at creep speed and not at whatever
            // friction has left of full speed. The stall timer restarts at
            // the end of the pause so it measures the creep, not the pause.
            // The zone runs from +HOMING_SLOW_APPROACH_PULSES down to bandLow:
            // on the re-approach the counter descends from the back-off
            // distance to its own stop, ±5 pulses; on the first approach from
            // the previous zero to the switch, whose offset moves with the
            // mechanics, so the zone reaches HOMING_FIRST_CREEP_FLOOR_PULSES
            // below. A boot-home starts at counter 0 wherever the mount is,
            // keeps the ±5 band, creeps through it and then runs at speed -
            // harmless, and precision is not expected of it.
            if (positionAz <= HOMING_SLOW_APPROACH_PULSES && positionAz >= bandLow) {
                if (azBrakeStart == 0) azBrakeStart = now;
                if (now - azBrakeStart < HOMING_SLOW_BRAKE_MS) {
                    azPwm = PWM_STOP;
                    lastPulseAz = now;
                } else {
                    azPwm = PWM_MIN_SPEED;
                }
            }
            if (positionAlt <= HOMING_SLOW_APPROACH_PULSES && positionAlt >= bandLow) {
                if (altBrakeStart == 0) altBrakeStart = now;
                if (now - altBrakeStart < HOMING_SLOW_BRAKE_MS) {
                    altPwm = PWM_STOP;
                    lastPulseAlt = now;
                } else {
                    altPwm = PWM_MIN_SPEED;
                }
            }
        }
        if (!azAtLimit) writeMotorPwm(PIN_PWM_AZ, azPwm);
        if (!altAtLimit) writeMotorPwm(PIN_PWM_ALT, altPwm);

        // Azimuth cut-edge capture: only while creeping (after the brake -
        // the brake itself takes the current to zero), arm on seeing creep
        // current, detect the cut as three consecutive readings under the
        // driving level, then take the next counted edge as the zero.
        if (slowFinal && !azAtLimit && azPwm == PWM_MIN_SPEED) {
            float iaSigned = rawCurrentAz();
            float ia = fabs(iaSigned);
#ifdef HOMING_TRACE
            // Diagnostic trace of the creep (USB only): ms, counter, reed, signed raw A, detector state
            Serial.print("T "); Serial.print(now); Serial.print(' '); Serial.print(positionAz);
            Serial.print(' '); Serial.print(digitalRead(PIN_PULSE_AZ)); Serial.print(' ');
            Serial.print(iaSigned, 2); Serial.print(' '); Serial.print(azArmed); Serial.print(azCutSeen);
            Serial.print(' '); Serial.println(azLowCount);
#endif
            if (!azArmed) {
                // The creep's opening surge fixes the sign of the driving current.
                if (ia > HOMING_CREEP_CURRENT_A) {
                    azArmed = true;
                    azDriveSign = (iaSigned < 0.0f) ? -1.0f : 1.0f;
                    azCreepA = ia;
                }
            } else if (!azCutSeen) {
                // Driving = current in the driving direction above the
                // driving level, SIGNED. The cut does not take the reading to
                // zero: it flips it. The USB trace of 2026-09-14 and the probe
                // of 09-09 both show a reverse-sign transient of 0.5-1 A for
                // 150-400 ms after every cut (the coasting dish back-driving
                // the motor). Judged by magnitude the first approach booked
                // its cut 40 ms AFTER the zero edge (issue #33's missing skip)
                // and the re-approach only passed because the transient
                // crossed zero on its way. (The re-approach also read ~0.4 A
                // high throughout - that was the idle zero tracker fed the
                // back-off current, fixed in updateFilteredCurrents, not
                // anything the other axis did: an XTRACE with frozen offsets
                // shows the sensor at 0.00 A after the cut whatever alt does.)
                // The sign flip is unambiguous. Deliberately NOT a drop from
                // the creep level or a fraction of it: every creep starts
                // with a surge (~7 A settling to ~1.5 A) and either of those
                // would read the settling as a cut.
                float drive = azDriveSign * iaSigned;      // positive while driving
                bool low = (drive < HOMING_CREEP_CURRENT_A);
                if (!low) azCreepA += 0.1f * (drive - azCreepA);
                azLowCount = low ? azLowCount + 1 : 0;
                if (azLowCount == 1) { azPosAtFirstLow = positionAz; azMsAtFirstLow = now; }
                if (azLowCount >= 3) {
                    // Confirmed. The cut happened at the FIRST low sample, so
                    // the counter from there is the reference: an edge arriving
                    // during the two confirming samples is after the cut, and
                    // must not be mistaken for one before it.
                    azCutSeen = true;
                    azCutMs = azMsAtFirstLow;
                    azPosAtCut = azPosAtFirstLow;
                    azCutFromA = azCreepA;
                    azCutToA = drive;          // negative: the reverse transient
                }
            } else if (positionAz != azPosAtCut) {
                // Edges after the cut. The first is the zero. After a real cut
                // the axis coasts under a pitch (0-1 edges in 18 of 18), so a
                // third edge means the motor was still driving: not a cut.
                // Discard the capture; the fallback creep zero is logged.
                azEdgesAfterCut = abs((int)(positionAz - azPosAtCut));
                if (azEdgesAfterCut == 1 && azCutEdgePosition == INT32_MIN) {
                    azCutEdgePosition = positionAz;
                    azCutToEdgeMs = now - azCutMs;
                } else if (azEdgesAfterCut > 2 && azCutEdgePosition != INT32_MIN) {
                    azCutEdgePosition = INT32_MIN;
                    String m = "Homing: Az " + String(azEdgesAfterCut)
                             + " edges followed the supposed current cut - not a cut, capture discarded";
                    Serial.println(m);
                    Serial1.println(m);
                }
            }
        }

        updateFilteredCurrents();
        xtraceSample();
        if (homingServiceSerial()) return false;
        outputStatusIfChanged();

        // The limit is a pulse silence of stallTimeoutMs. The motor current at
        // that moment goes into the line as diagnostics only: the limit switch
        // cuts current, but a genuine stop does not always read ~0 A (the alt
        // re-approach settles at ~0.8 A), so it cannot gate the decision - a
        // 2026-09-08 attempt to do so faulted a good homing (#32).
        if (!azAtLimit && msSincePulse(lastPulseAz) > cfg.stallTimeoutMs) {
            stopMotorAz();
            azAtLimit = true;
            azArrivedCreeping = (azPwm == PWM_MIN_SPEED);
            // The counter at the stop IS the net encoder error since the last
            // homing (the stop is the true zero), so report it rather than
            // overwrite it silently with 0. First approach: the accumulated
            // error. Re-approach after the back-off: the repeatability, ~0.
            // Sent to Serial1 as well as USB - printAll* go only to USB, and
            // the controller (which the scheduler reads) is on Serial1; the
            // prefix is unchanged so anything matching it still does. #24.
            String m = "Homing: Azimuth limit reached at " + String(positionAz)
                     + " pulses (" + String((float)positionAz / PULSES_PER_DEGREE, 2) + " deg)"
                     + encoderStats(false) + " I=" + String(filteredCurrentAz, 2) + "A";
            if (slowFinal) {
                m += " det[armed=" + String(azArmed ? 1 : 0) + " creep=" + String(azCreepA, 2)
                   + "A cut=" + String(azCutSeen ? 1 : 0) + " low=" + String(azLowCount)
                   + " edges=" + String(azEdgesAfterCut) + " cutToStall=" + String(azCutSeen ? (long)(now - azCutMs) : -1L)
                   + "ms brake=" + String(azBrakeStart ? (long)(now - azBrakeStart) : -1L) + "ms]";
            }
            Serial.println(m);
            Serial1.println(m);
        }
        if (!altAtLimit && msSincePulse(lastPulseAlt) > cfg.stallTimeoutMs) {
            stopMotorAlt();
            altAtLimit = true;
            altArrivedCreeping = (altPwm == PWM_MIN_SPEED);
            String m = "Homing: Altitude limit reached at " + String(positionAlt)
                     + " pulses (" + String((float)positionAlt / PULSES_PER_DEGREE, 2) + " deg)"
                     + encoderStats(true) + " I=" + String(filteredCurrentAlt, 2) + "A";
            Serial.println(m);
            Serial1.println(m);
        }

        FaultCode fault = checkFaultFlags();
        if (fault != FAULT_NONE) {
            stopAllMotors();
            faultCode = fault;
            systemState = STATE_FAULT;
            printAll("Homing ABORTED: ");
            printAllLn(getFaultString());
            return false;
        }
        fault = checkCurrentLimits();
        if (fault != FAULT_NONE) {
            stopAllMotors();
            faultCode = fault;
            systemState = STATE_FAULT;
            printAll("Homing ABORTED: ");
            printAllLn(getFaultString());
            return false;
        }

        delay(10);
        #ifdef SIMULATION_MODE
        simulatePulses();
        #endif
    }
    return true;
}

// Helper: back off both axes a fixed number of degrees from the limit.
// Resets positionAz/Alt to 0 first so we can use them as a count.
static bool backOffFromLimits(float degrees) {
    int32_t targetPulses = (int32_t)(degrees * PULSES_PER_DEGREE);

    positionAz = 0;
    positionAlt = 0;
    lastPulseAz = millis();
    lastPulseAlt = millis();

    digitalWrite(PIN_DIR_AZ, AZ_DIR(HIGH));
    digitalWrite(PIN_DIR_ALT, ALT_DIR(HIGH));

    unsigned long startTime = millis();
    writeMotorPwm(PIN_PWM_AZ, PWM_MIN_SPEED);
    writeMotorPwm(PIN_PWM_ALT, PWM_MIN_SPEED);
    // The axes are driving: say so, or anything keyed on the idle state (the
    // current-zero tracker, until 2026-09-14) treats the back-off current as
    // the sensor's zero.
    motionStateAz = MOTION_DRIVING;
    motionStateAlt = MOTION_DRIVING;

    bool azDone = false;
    bool altDone = false;

    while (!azDone || !altDone) {
        updateFilteredCurrents();
        xtraceSample();
        if (homingServiceSerial()) return false;
        outputStatusIfChanged();

        // Ramp up to full speed (no ramp-down — short distance, hard stop at count)
        int currentPwm = calculatePWM(INT32_MAX, startTime);
        if (!azDone) writeMotorPwm(PIN_PWM_AZ, currentPwm);
        if (!altDone) writeMotorPwm(PIN_PWM_ALT, currentPwm);

        if (!azDone && positionAz >= targetPulses) {
            writeMotorPwm(PIN_PWM_AZ, PWM_STOP);
            azDone = true;
        }
        if (!altDone && positionAlt >= targetPulses) {
            writeMotorPwm(PIN_PWM_ALT, PWM_STOP);
            altDone = true;
        }

        FaultCode fault = checkFaultFlags();
        if (fault != FAULT_NONE) {
            stopAllMotors();
            faultCode = fault;
            systemState = STATE_FAULT;
            printAll("Homing ABORTED: ");
            printAllLn(getFaultString());
            return false;
        }
        if (msSincePulse(lastPulseAz) > cfg.stallTimeoutMs && !azDone) {
            stopAllMotors();
            faultCode = FAULT_AZ_STALL;
            systemState = STATE_FAULT;
            printAllLn("Homing ABORTED: Az stall during back-off");
            return false;
        }
        if (msSincePulse(lastPulseAlt) > cfg.stallTimeoutMs && !altDone) {
            stopAllMotors();
            faultCode = FAULT_ALT_STALL;
            systemState = STATE_FAULT;
            printAllLn("Homing ABORTED: Alt stall during back-off");
            return false;
        }

        delay(10);
        #ifdef SIMULATION_MODE
        simulatePulses();
        #endif
    }

    // Let the coast finish before the caller reverses. The motors were cut
    // dead at the target count with no ramp-down, so both axes may still be
    // moving, and the re-approach sets DIR low at once; the ISR takes
    // direction from that pin, so a pulse arriving while still coasting
    // positive would be counted negative. DIR is still HIGH here, so the
    // coasting pulses count correctly; wait until none has arrived for
    // HOMING_SETTLE_MS, bounded by the stall timeout in case one never does.
    // Note this is hygiene, not the explanation of the constant -2 pulses
    // the re-approach reports on both axes: that is the single-channel
    // encoder counting the first pulse after each of the two reversals early
    // (by the reed switch's closed width), and it read -2 before and after
    // this wait (2026-09-08 12:13 UTC). The zero is set afterwards on the
    // positive edge, so neither matters for pointing.
    unsigned long settleStart = millis();
    while ((msSincePulse(lastPulseAz) < HOMING_SETTLE_MS ||
            msSincePulse(lastPulseAlt) < HOMING_SETTLE_MS) &&
           (millis() - settleStart) < (unsigned long)cfg.stallTimeoutMs) {
        updateFilteredCurrents();
        xtraceSample();
        if (homingServiceSerial()) return false;
        outputStatusIfChanged();
        delay(10);
        #ifdef SIMULATION_MODE
        simulatePulses();
        #endif
    }
    return true;
}

// Define the encoder zero on the first edge seen driving in the POSITIVE
// (observing) direction off the stop, not on the negative stall that found it.
//
// The stall quantises to +-1 pulse, and worse it uses the opposite edge
// direction to all subsequent tracking (homing drives into the lower limit;
// every observation then drives positive away from it), so a given reed
// magnet counts at a different position on the way in than on the way out.
// Zeroing on a positive edge makes the zero share the same edges tracking
// reads, so that ~1-pulse ambiguity becomes common-mode and cancels. The
// occasional homing that landed a pulse off was the source of the azimuth
// outliers in the pointing fit (kept scans agree to 0.02 deg; the rejected
// ones sat at ~1 pulse). Sets positionAz/Alt to 0 at that edge and returns
// true; on no edge within a safe travel (encoder not responding) it faults
// and returns false, exactly as driveToLimits does.
// Which side of the counted edge the reed came to rest on. The ISR counts the
// pin going HIGH, once per magnet. Read at rest after the re-approach: LOW
// means the reed sits just before that rising edge of the reference magnet,
// so the first edge on the positive creep is that magnet's own; HIGH means
// the coast carried it past, so the first edge belongs to the NEXT magnet.
// Sampled a few times over 50 ms and decided by majority, against bounce.
static bool reedRestsHigh(int pin) {
    int high = 0;
    for (int i = 0; i < 5; i++) {
        if (digitalRead(pin) == HIGH) high++;
        delay(10);
    }
    return high >= 3;
}

static bool refineZeroPositiveEdge() {
    int32_t azStart = positionAz;
    int32_t altStart = positionAlt;
    // The azimuth zero was bistable by exactly one pulse across homings
    // (2026-09-08/09, issue #32). The probe of 2026-09-09 showed why: the
    // switch cuts the current at a repeatable point, but the axis coasts a
    // further 0.3-0.7 deg even at creep, varying by about a pitch, so any
    // zero taken from where it came to REST - the first edge of this creep,
    // with or without a rest-level rule - landed on one magnet or the next
    // by luck. The zero is therefore the first counted edge AFTER THE CUT,
    // captured in driveToLimits (azCutEdgePosition): the same magnet every
    // time, the coast beyond it just a known number of pulses. Altitude
    // keeps the first-edge creep, which has been repeatable on that axis
    // (0.027 deg rms over the 2026-09-09 scans). The rest level and creep
    // transitions are still logged for both axes.
    bool azRestHigh = reedRestsHigh(PIN_PULSE_AZ);
    bool altRestHigh = reedRestsHigh(PIN_PULSE_ALT);
    // Azimuth: the zero is the first counted edge after the current cut on
    // the re-approach, captured by driveToLimits - the coast past it is then
    // just a known number of pulses. No creep needed. Falls back to the
    // first-edge creep below only if no edge followed the cut.
    bool azFromCut = (azCutEdgePosition != INT32_MIN);
    // Which side of its dwell the rest is on decides the counter. Going in,
    // the counted edge is where the reed ENTERS a 0.25 deg dwell; "coast 0
    // pulses beyond" holds whether the mount stopped inside that dwell (reed
    // HIGH) or coasted through it into the gap beyond (reed LOW), because no
    // further edge is counted either way. But tracking drives positive, and
    // the positive-going counted edges sit on the OTHER side of each dwell:
    // from a HIGH rest the first positive edge is the next dwell's entry,
    // from a LOW rest it is the cut dwell's own entry - one lattice step
    // earlier for the same counter value. 2026-09-10/11: the four scans a
    // pulse off were exactly the four homings that rested LOW; the twenty
    // that rested HIGH were right. So a HIGH rest keeps the counter; a LOW
    // rest creeps positive to the first counted edge - from there always the
    // cut dwell's entry - and takes the counter value THERE, which also
    // holds when the rest sits on the dwell boundary itself.
    int32_t azCutBase = 0;
    bool azCreepToEntry = false;
    if (azFromCut) {
        int32_t coastPulses = positionAz - azCutEdgePosition;
        azCutBase = positionAz - azCutEdgePosition;      // counter value the rest deserves
        azCreepToEntry = !azRestHigh;
        if (!azCreepToEntry) positionAz = azCutBase;
        String m = "Homing: Az zero on the first edge after the current cut (cut "
                 + String(azCutFromA, 2) + "->" + String(azCutToA, 2) + " A, cut->edge "
                 + String(azCutToEdgeMs) + " ms, coast " + String(coastPulses)
                 + " pulses beyond it, reed " + (azRestHigh ? "HIGH" : "LOW") + " at rest"
                 + (azCreepToEntry ? "; coasted through the dwell - creeping to its entry" : "") + ")";
        Serial.println(m);
        Serial1.println(m);
    } else {
        Serial.println("Homing: Az no edge followed the current cut - zeroing on the first edge of the creep");
        Serial1.println("Homing: Az no edge followed the current cut - zeroing on the first edge of the creep");
    }
    azBacklashRemaining = 0;                 // count the real edge, not gear slack
    digitalWrite(PIN_DIR_AZ, AZ_DIR(HIGH));  // positive: the tracking direction
    digitalWrite(PIN_DIR_ALT, ALT_DIR(HIGH));
    lastPulseAz = millis();
    lastPulseAlt = millis();
    unsigned long startTime = millis();
    if (!azFromCut || azCreepToEntry) {       // az creeps on the fallback path, or to the dwell entry
        writeMotorPwm(PIN_PWM_AZ, PWM_MIN_SPEED);   // slow creep, so the edge is precise
        motionStateAz = MOTION_DRIVING;
    }
    writeMotorPwm(PIN_PWM_ALT, PWM_MIN_SPEED);
    motionStateAlt = MOTION_DRIVING;

    // Every level transition of the reed pin during the creep, with its time:
    // the sequence before the counted edge shows the wiring polarity (does a
    // LOW stretch precede the rising edge?) and the dwell width, the facts
    // the zero rule above rests on. Sampled at the loop's 5 ms.
    int azLevel = digitalRead(PIN_PULSE_AZ);
    int altLevel = digitalRead(PIN_PULSE_ALT);
    String azTrans = (azLevel == HIGH) ? "H" : "L";
    String altTrans = (altLevel == HIGH) ? "H" : "L";
    unsigned long azFirstTransMs = 0;   // creep time to the first level change

    bool azDone = azFromCut && !azCreepToEntry;   // az already zeroed from the cut edge
    bool altDone = false;
    while (!azDone || !altDone) {
        unsigned long now = millis();

        if (!azDone) {
            int l = digitalRead(PIN_PULSE_AZ);
            if (l != azLevel && azTrans.length() < 60) {
                if (azFirstTransMs == 0) azFirstTransMs = now - startTime;
                azTrans += (l == HIGH) ? ">H@" : ">L@";
                azTrans += String(now - startTime);
                azLevel = l;
            }
        }
        if (!altDone) {
            int l = digitalRead(PIN_PULSE_ALT);
            if (l != altLevel && altTrans.length() < 60) {
                altTrans += (l == HIGH) ? ">H@" : ">L@";
                altTrans += String(now - startTime);
                altLevel = l;
            }
        }

        // The first counted edge off the stop is the zero for that axis -
        // except when the azimuth rest had already crossed it: reed HIGH at
        // rest with the falling edge far ahead means the coast carried the
        // reed just past the edge into the next dwell, so the first edge on
        // the creep belongs to the NEXT magnet and the counter starts at +1
        // there, putting the zero on the same magnet a LOW rest reaches.
        if (!azDone && positionAz != azStart) {
            stopMotorAz();
            // The fallback (no edge followed the cut): the coast stopped short
            // of the cut dwell, in the gap before it (reed LOW), so the first
            // positive edge is the entry of the dwell ABOVE the cut dwell -
            // the edge the cut-edge zero counts as +1. Zeroing on it left the
            // counter one pulse low: the next normal approach read -2 at the
            // switch where it reads -1 after a cut-edge zero (2 of 3; the
            // third -3), a fallback approach read 0 after a cut-edge zero (4
            // of 4) and -1 after a fallback one, and the Sun sat 0.35-0.39
            // deg behind the beam on 2026-11-11 and 11-26 (issue #54). A
            // fallback from a HIGH rest has never been seen; it keeps 0 and
            // says so.
            const int32_t azFallbackBase = azRestHigh ? 0 : 1;
            positionAz = azFromCut ? azCutBase : azFallbackBase;
            azDone = true;
            String m = String(azFromCut ? "Homing: Az counter set at the cut dwell's entry (reed "
                                        : "Homing: Az zero on first edge of the creep (fallback; reed ")
                     + (azRestHigh ? "HIGH" : "LOW") + " at rest, edge after "
                     + String(now - startTime) + " ms, levels " + azTrans
                     + (azFromCut ? "" : (azRestHigh ? "; counter 0, HIGH rest unverified" : "; counter +1"))
                     + ")";
            Serial.println(m);
            Serial1.println(m);
        }
        if (!altDone && positionAlt != altStart) {
            stopMotorAlt();
            positionAlt = 0;
            altDone = true;
            String m = String("Homing: Alt zero on first edge (reed ")
                     + (altRestHigh ? "HIGH" : "LOW") + " at rest, edge after "
                     + String(now - startTime) + " ms, levels " + altTrans + ")";
            Serial.println(m);
            Serial1.println(m);
        }

        // If an axis has driven for a few stall-timeouts without an edge, the
        // encoder is not responding - fault rather than run into the mount.
        if ((!azDone || !altDone) &&
            (now - startTime) > (unsigned long)cfg.stallTimeoutMs * 3) {
            stopAllMotors();
            faultCode = azDone ? FAULT_ALT_STALL : FAULT_AZ_STALL;
            systemState = STATE_FAULT;
            printAllLn("Homing ABORTED: no encoder edge leaving the stop");
            return false;
        }

        FaultCode fault = checkFaultFlags();
        if (fault != FAULT_NONE) {
            stopAllMotors();
            faultCode = fault;
            systemState = STATE_FAULT;
            printAll("Homing ABORTED: ");
            printAllLn(getFaultString());
            return false;
        }

        delay(5);
        #ifdef SIMULATION_MODE
        simulatePulses();
        #endif
    }
    return true;
}

// False until a homing completes, and again whenever one does not (a fault
// or a STOP mid-way leaves the position unknown). A homing started with it
// false says so on its "Drive to limits" line: its first-approach counters
// then measure only where the counter happened to start - after a reset, 0
// wherever the mount was - and the controller and scheduler must not judge
// them as drift (2026-10-02: a boot homing reported as a "false stall").
static bool positionKnown = false;

void performHoming() {
    // Phase 1: drive to limits with ramp-up. The phase markers go to Serial1
    // as well as USB, because the controller uses "Drive to limits" to reset
    // its homing-error latch and "Re-approach" to tell the first approach
    // (the accumulated error) from the second (repeatability). #24.
    // Both approaches slow to creep near the expected zero: the first so its
    // stall counter (the error since the last homing) is not smeared by the
    // coast from full speed, which makes first + second approach a clean
    // consistency test of the zero between homings, the switch as fiducial.
    homingStopRequested = false;
    homingLineUsbLen = homingLineS1Len = 0;
    measureHomingCurrentZero();
    const bool fromKnown = positionKnown;
    const char *start = fromKnown ? "Homing: Drive to limits..."
                                  : "Homing: Drive to limits... (from an unknown position)";
    positionKnown = false;               // until this homing completes
    printAllLn(start);
    Serial1.println(start);
    {
        // The edges the encoder gate kept out of the counters since the last
        // homing (ENCODER_COAST_MS): each would have been a pulse of error.
        noInterrupts();
        uint32_t ia = encIgnoredAz, il = encIgnoredAlt;
        encIgnoredAz = encIgnoredAlt = 0;
        interrupts();
        String m = "Homing: Encoder edges ignored since the last homing (motor off): az "
                 + String(ia) + ", alt " + String(il);
        printAllLn(m.c_str());
        Serial1.println(m);
        // And what they did with the motor on, since the last homing ended.
        noInterrupts();
        uint32_t ua = encUpAz, da = encDownAz, ra = encRuntAz, ba = encDebouncedAz;
        uint32_t ul = encUpAlt, dl = encDownAlt, rl = encRuntAlt, bl = encDebouncedAlt;
        interrupts();
        String e = "Homing: Encoder since the last homing (motor on): az up " + String(ua) + " down " + String(da)
                 + " runts " + String(ra) + " debounced " + String(ba)
                 + "; alt up " + String(ul) + " down " + String(dl)
                 + " runts " + String(rl) + " debounced " + String(bl);
        printAllLn(e.c_str());
        Serial1.println(e);
        String f = "Homing: Move endings since the last homing: az creep passes " + String(finishDriveLoopsAz)
                 + " timeouts " + String(finishTimeoutsAz)
                 + "; alt creep passes " + String(finishDriveLoopsAlt)
                 + " timeouts " + String(finishTimeoutsAlt);
        printAllLn(f.c_str());
        Serial1.println(f);
    }
    if (!driveToLimits(true, fromKnown ? -HOMING_FIRST_CREEP_FLOOR_PULSES : -HOMING_SLOW_APPROACH_PULSES)) return;

    // The re-approach exists for the case where the first approach could not
    // slow down - a counter that was wrong (a boot-home starts at 0 wherever
    // the mount is; a slew that lost counts) brings the switch before the
    // slow band, the axis arrives at full speed, and its rest is a coast of
    // unknown length past the switch. When both axes met their switches at
    // creep and the azimuth cut edge was captured, the first approach has
    // already done everything the re-approach would: skip it, and save ~40 s
    // and one switch impact per homing - eighteen a calibration day (#33).
    // The ESP32 reports the skip; the scheduler's judgement reads it.
    bool skipReapproach = (azCutEdgePosition != INT32_MIN) && altArrivedCreeping;
    {
        String m = String("Homing: first approach - az cut edge ")
                 + (azCutEdgePosition != INT32_MIN ? "captured" : "not captured")
                 + ", az arrived " + (azArrivedCreeping ? "creeping" : "at speed")
                 + ", alt arrived " + (altArrivedCreeping ? "creeping" : "at speed");
        Serial.println(m);
        Serial1.println(m);
    }
    if (skipReapproach) {
        printAllLn("Homing: Re-approach skipped - both axes met the switch at creep and the azimuth cut edge was captured");
        Serial1.println("Homing: Re-approach skipped - both axes met the switch at creep and the azimuth cut edge was captured");
    } else {
        // Phase 2: back off a few degrees (back-off zeros position, then drives positive)
        printAllLn("Homing: Backing off limits...");
        if (!backOffFromLimits(5.0)) return;

        // Phase 3: re-approach, slowing to creep for the last pulses so the rest
        // position the zero is taken from is repeatable (see driveToLimits)
        printAllLn("Homing: Re-approach limits...");
        Serial1.println("Homing: Re-approach limits...");
        if (!driveToLimits(true)) return;
    }

    // Set the zero on the first positive-going edge off the stop, not on the
    // negative stall - see refineZeroPositiveEdge. It zeroes positionAz/Alt.
    if (!refineZeroPositiveEdge()) return;

    printAllLn("Homing: Moving to home position...");

    // Drive to home position offset
    digitalWrite(PIN_DIR_AZ, AZ_DIR(HIGH));
    digitalWrite(PIN_DIR_ALT, ALT_DIR(HIGH));

    // Reset pulse timestamps
    lastPulseAz = millis();
    lastPulseAlt = millis();

    // Calculate home offsets from config
    int32_t homeAzOffset = getHomeAzOffsetPulses();
    int32_t homeAltOffset = getHomeAltOffsetPulses();

    // Start driving to home offset
    driveStartTimeAz = millis();
    driveStartTimeAlt = millis();
    motionStateAz = (homeAzOffset > 0) ? MOTION_DRIVING : MOTION_IDLE;
    motionStateAlt = (homeAltOffset > 0) ? MOTION_DRIVING : MOTION_IDLE;

    while (motionStateAz != MOTION_IDLE || motionStateAlt != MOTION_IDLE) {
        unsigned long now = millis();

        updateFilteredCurrents();
        xtraceSample();
        if (homingServiceSerial()) return;

        // Output status when it changes
        outputStatusIfChanged();

        // Update Az motor
        if (motionStateAz == MOTION_DRIVING) {
            int32_t remaining = homeAzOffset - positionAz;
            if (remaining <= 0) {
                stopMotorAz();
            } else {
                int pwm = calculatePWM(remaining, driveStartTimeAz);
                writeMotorPwm(PIN_PWM_AZ, pwm);
            }
        }

        // Update Alt motor
        if (motionStateAlt == MOTION_DRIVING) {
            int32_t remaining = homeAltOffset - positionAlt;
            if (remaining <= 0) {
                stopMotorAlt();
            } else {
                int pwm = calculatePWM(remaining, driveStartTimeAlt);
                writeMotorPwm(PIN_PWM_ALT, pwm);
            }
        }

        // Safety checks
        FaultCode fault = checkFaultFlags();
        if (fault != FAULT_NONE) {
            stopAllMotors();
            faultCode = fault;
            systemState = STATE_FAULT;
            printAll("Homing ABORTED: ");
            printAllLn(getFaultString());
            return;
        }

        fault = checkCurrentLimits();
        if (fault != FAULT_NONE) {
            stopAllMotors();
            faultCode = fault;
            systemState = STATE_FAULT;
            printAll("Homing ABORTED: ");
            printAllLn(getFaultString());
            return;
        }

        // Stall detection - if driving but no pulses, motors aren't connected
        if (motionStateAz == MOTION_DRIVING && msSincePulse(lastPulseAz) > cfg.stallTimeoutMs) {
            stopAllMotors();
            faultCode = FAULT_AZ_STALL;
            systemState = STATE_FAULT;
            printAllLn("Homing ABORTED: Azimuth motor not responding");
            return;
        }
        if (motionStateAlt == MOTION_DRIVING && msSincePulse(lastPulseAlt) > cfg.stallTimeoutMs) {
            stopAllMotors();
            faultCode = FAULT_ALT_STALL;
            systemState = STATE_FAULT;
            printAllLn("Homing ABORTED: Altitude motor not responding");
            return;
        }

        delay(MAIN_LOOP_DELAY_MS);
        #ifdef SIMULATION_MODE
        simulatePulses();
        #endif
    }

    // Now at home position. The azimuth counter is kept as it is: the zeroing
    // above set it on the cut edge or its fallback, with the coast beyond it
    // counted, and the drive to the home offset (if any) has counted on from
    // there in the same coordinates. Assigning homeAz here threw that away
    // (issue #50) - harmless while the coast was 0 pulses, but it would have
    // erased the fallback's +1 (issue #54). Altitude zeroes on its first
    // creep edge and has no such remainder, so it is still assigned.
    positionAlt = (int32_t)round(cfg.homeAlt * PULSES_PER_DEGREE);
    targetAz = positionAz;
    targetAlt = positionAlt;

    printAllLn("");
    // The motor-on encoder record starts again here, so that it holds what
    // follows the homing and not the homing's own approach and creep.
    noInterrupts();
    encUpAz = encDownAz = encRuntAz = encDebouncedAz = 0;
    encUpAlt = encDownAlt = encRuntAlt = encDebouncedAlt = 0;
    interrupts();
    finishTimeoutsAz = finishTimeoutsAlt = finishDriveLoopsAz = finishDriveLoopsAlt = 0;
    positionKnown = true;
    printAll("Homing complete. Position: Alt=");
    printAllFloat(cfg.homeAlt, 1);
    printAll(" Az=");
    printAllFloat(cfg.homeAz, 1);
    printAllLn("");
    printAllLn("Ready. Type HELP for commands.");

    systemState = STATE_IDLE;
    lastDrivenDirAz = true;    // Homing ends driving positive, no backlash on first slew
    azBacklashRemaining = 0;
    prevStatusLine[0] = '\0';  // Force next status output to print

    printPrompt();
}

// =============================================================================
// MOTION CONTROL
// =============================================================================

/**
 * Calculate PWM for stopping ramp (decelerating to reverse).
 * Linear deceleration from current speed to stop.
 */
int calculateStopPWM(int startPwm, unsigned long stopStartTime) {
    unsigned long elapsed = millis() - stopStartTime;

    if (elapsed >= cfg.stopRampMs) {
        return PWM_STOP;  // Fully stopped
    }

    // Linear interpolation from startPwm to PWM_STOP
    float fraction = (float)elapsed / (float)cfg.stopRampMs;
    int pwm = startPwm + (int)(fraction * (PWM_STOP - startPwm));
    return pwm;
}

/**
 * Update motion for a single axis.
 * Handles state transitions: IDLE -> DRIVING -> STOPPING -> IDLE -> DRIVING (reversed)
 */
void updateAxisMotion(
    int32_t target,
    volatile int32_t* position,
    MotionState* motionState,
    bool* currentDir,
    unsigned long* driveStartTime,
    unsigned long* stopStartTime,
    int* stopStartPwm,
    volatile unsigned long* lastPulse,
    int pinPwm,
    int pinDir,
    int pinPulse,
    bool* newTarget
) {
    int32_t diff = target - *position;
    bool needsPositiveDir = (diff > 0);  // true = increase position
    int32_t remaining = abs(diff);

    switch (*motionState) {
        case MOTION_IDLE:
            // Only start driving if a new target was just commanded.
            // Don't auto-correct stray drift (would stall into limit switches).
            if (*newTarget) {
                // Consume the flag on sight, not only when it produces a move.
                // executeDrive() rounds the target to the nearest pulse, so a
                // command for a position we are already at leaves remaining == 0;
                // clearing the flag only in that branch left it latched true
                // indefinitely, and the next stray encoder pulse then started an
                // uncommanded drive - exactly what this guard exists to prevent.
                *newTarget = false;

                if (remaining > 0) {
                    // Start moving toward target
                    *currentDir = needsPositiveDir;
                    int level = needsPositiveDir ? HIGH : LOW;
                    digitalWrite(pinDir,
                        (pinDir == PIN_DIR_AZ) ? AZ_DIR(level) :
                        (pinDir == PIN_DIR_ALT) ? ALT_DIR(level) : level);
                    // Apply backlash compensation on az direction change
                    if (pinDir == PIN_DIR_AZ && needsPositiveDir != lastDrivenDirAz) {
                        azBacklashRemaining = (int32_t)(cfg.backlashAzDeg * PULSES_PER_DEGREE);
                        lastDrivenDirAz = needsPositiveDir;
                    }
                    *driveStartTime = millis();
                    *lastPulse = millis();
                    *motionState = MOTION_DRIVING;
                }
            }
            break;

        case MOTION_DRIVING:
            if (remaining == 0) {
                // Reached target — stop the motor and verify the reed switch
                // settles in a steady LOW (closed) state in MOTION_FINISHING.
                writeMotorPwm(pinPwm, PWM_STOP);
                *stopStartTime = millis();
                *motionState = MOTION_FINISHING;
            } else if (needsPositiveDir != *currentDir) {
                // Target changed direction - need to stop first
                // Capture current PWM for smooth deceleration
                // Estimate current speed based on ramp position
                unsigned long elapsed = millis() - *driveStartTime;
                if (elapsed < cfg.rampUpMs) {
                    // Still ramping up - use current ramp position
                    float rampFraction = (float)elapsed / (float)cfg.rampUpMs;
                    *stopStartPwm = PWM_MIN_SPEED - (int)(rampFraction * (PWM_MIN_SPEED - PWM_FULL_SPEED));
                } else {
                    // At full speed
                    *stopStartPwm = PWM_FULL_SPEED;
                }
                *stopStartTime = millis();
                *motionState = MOTION_STOPPING;
            } else {
                // Continue driving toward target
                int pwm = calculatePWM(remaining, *driveStartTime);
                writeMotorPwm(pinPwm, pwm);
            }
            break;

        case MOTION_STOPPING:
            {
                int pwm = calculateStopPWM(*stopStartPwm, *stopStartTime);
                writeMotorPwm(pinPwm, pwm);

                if (pwm >= PWM_STOP - 5) {  // Close enough to stopped
                    writeMotorPwm(pinPwm, PWM_STOP);

                    // The ramp is down but the axis may still be coasting, and
                    // DIR still points the old way, so any coast pulse counts
                    // correctly *now*. Flip DIR only once no pulse has arrived
                    // for REVERSAL_SETTLE_MS - the wait the homing back-off
                    // has had since 2026-09-14 and ordinary slews never did
                    // (issue #47). Bounded by the stall timeout from the end
                    // of the ramp in case a pulse never stops arriving.
                    unsigned long sinceRamp = millis() - *stopStartTime;
                    if (msSincePulse(*lastPulse) < REVERSAL_SETTLE_MS &&
                        sinceRamp < (unsigned long)cfg.stopRampMs + (unsigned long)cfg.stallTimeoutMs) {
                        break;  // still coasting: stay in MOTION_STOPPING
                    }

                    // Now reverse direction and start driving
                    // Recalculate direction (target may have changed again)
                    diff = target - *position;
                    remaining = abs(diff);

                    if (remaining > 0) {
                        needsPositiveDir = (diff > 0);
                        *currentDir = needsPositiveDir;
                        int lvl = needsPositiveDir ? HIGH : LOW;
                        digitalWrite(pinDir,
                            (pinDir == PIN_DIR_AZ) ? AZ_DIR(lvl) :
                            (pinDir == PIN_DIR_ALT) ? ALT_DIR(lvl) : lvl);
                        // Apply backlash compensation on az direction change
                        if (pinDir == PIN_DIR_AZ && needsPositiveDir != lastDrivenDirAz) {
                            azBacklashRemaining = (int32_t)(cfg.backlashAzDeg * PULSES_PER_DEGREE);
                            lastDrivenDirAz = needsPositiveDir;
                        }
                        *driveStartTime = millis();
                        *lastPulse = millis();
                        *motionState = MOTION_DRIVING;
                    } else {
                        *motionState = MOTION_IDLE;
                    }
                }
            }
            break;

        case MOTION_FINISHING: {
            // End-of-slew clean-up: ensure the reed switch settles in a steady
            // LOW (closed) state. Robust against runt pulses by requiring N
            // consecutive LOW samples taken over a few ms.
            unsigned long now = millis();
            unsigned long sinceStop = now - *stopStartTime;

            // Initial settle: let any motor coast finish before sampling
            if (sinceStop < 50) {
                writeMotorPwm(pinPwm, PWM_STOP);
                break;
            }

            // Safety timeout — never reached steady LOW
            if (sinceStop > 2000) {
                // Up to two seconds of creep with the reed never reading
                // steady LOW: a reed that sticks HIGH gives the ISR no edge
                // to count, so this is travel the counter does not see.
                // Counted since the last homing and printed at the next (#55).
                if (pinPwm == PIN_PWM_ALT) finishTimeoutsAlt++; else finishTimeoutsAz++;
                writeMotorPwm(pinPwm, PWM_STOP);
                *motionState = MOTION_IDLE;
                break;
            }

            // Sample the pulse pin several times over ~1 ms. If all samples
            // are LOW the switch is steadily closed; any HIGH means we still
            // need to drive (a single LOW could be a runt).
            bool steadyLow = true;
            for (int i = 0; i < 10; i++) {
                if (digitalRead(pinPulse) != LOW) { steadyLow = false; break; }
                delayMicroseconds(100);
            }

            if (steadyLow) {
                writeMotorPwm(pinPwm, PWM_STOP);
                *motionState = MOTION_IDLE;
            } else {
                // Not steady LOW — drive slowly until it settles closed
                writeMotorPwm(pinPwm, PWM_MIN_SPEED);
                if (pinPwm == PIN_PWM_ALT) finishDriveLoopsAlt++; else finishDriveLoopsAz++;
            }
            break;
        }
    }
}

void updateMotion() {
    // Update azimuth axis
    updateAxisMotion(
        targetAz, &positionAz,
        &motionStateAz, &currentDirAz,
        &driveStartTimeAz, &stopStartTimeAz, &stopStartPwmAz,
        &lastPulseAz,
        PIN_PWM_AZ, PIN_DIR_AZ, PIN_PULSE_AZ,
        &newTargetAz
    );

    // Update altitude axis
    updateAxisMotion(
        targetAlt, &positionAlt,
        &motionStateAlt, &currentDirAlt,
        &driveStartTimeAlt, &stopStartTimeAlt, &stopStartPwmAlt,
        &lastPulseAlt,
        PIN_PWM_ALT, PIN_DIR_ALT, PIN_PULSE_ALT,
        &newTargetAlt
    );

    // Update system state
    if (motionStateAz != MOTION_IDLE || motionStateAlt != MOTION_IDLE) {
        systemState = STATE_DRIVING;
    } else {
        systemState = STATE_IDLE;
    }
}

// =============================================================================
// SERIAL COMMUNICATION
// =============================================================================

const char* getStatusString() {
    switch (systemState) {
        case STATE_INIT:    return "Initializing";
        case STATE_HOMING:  return "Homing";
        case STATE_IDLE:    return "Ready";
        case STATE_DRIVING:
            // Check if either axis is reversing
            if (motionStateAz == MOTION_STOPPING || motionStateAlt == MOTION_STOPPING) {
                return "Reversing";
            }
            return "Slewing";
        case STATE_FAULT:   return "FAULT";
        default:            return "Unknown";
    }
}

const char* getFaultString() {
    switch (faultCode) {
        case FAULT_NONE:            return "None";
        case FAULT_AZ_SHORT:        return "Azimuth motor short circuit";
        case FAULT_ALT_SHORT:       return "Altitude motor short circuit";
        case FAULT_AZ_OVERTEMP:     return "Azimuth motor overheating";
        case FAULT_ALT_OVERTEMP:    return "Altitude motor overheating";
        case FAULT_AZ_UNDERVOLT:    return "Azimuth motor undervoltage";
        case FAULT_ALT_UNDERVOLT:   return "Altitude motor undervoltage";
        case FAULT_AZ_OVERCURRENT:  return "Azimuth motor overcurrent";
        case FAULT_ALT_OVERCURRENT: return "Altitude motor overcurrent";
        case FAULT_AZ_STALL:            return "Azimuth motor stalled";
        case FAULT_ALT_STALL:           return "Altitude motor stalled";
        case FAULT_AZ_POSITION_BOUNDS:  return "Azimuth position out of bounds";
        case FAULT_ALT_POSITION_BOUNDS: return "Altitude position out of bounds";
        case FAULT_HOMING_ABORTED:      return "Homing aborted by STOP - RESET then HOME";
        default:                        return "Unknown fault";
    }
}

void outputStatus() {
    float altDeg = (float)positionAlt / PULSES_PER_DEGREE;
    float azDeg = (float)positionAz / PULSES_PER_DEGREE;
    // Build full status string
    char statusLine[128];
    int pos = 0;

    pos += snprintf(statusLine + pos, sizeof(statusLine) - pos, "Alt:%.1f Az:%.1f",
                    altDeg, azDeg);
    pos += snprintf(statusLine + pos, sizeof(statusLine) - pos, " Ialt:%.1fA Iaz:%.1fA",
                    filteredCurrentAlt, -filteredCurrentAz);
    pos += snprintf(statusLine + pos, sizeof(statusLine) - pos, " Status:%s",
                    getStatusString());

    if (systemState == STATE_FAULT) {
        pos += snprintf(statusLine + pos, sizeof(statusLine) - pos, " [%s]",
                        getFaultString());
    }

    if (systemState == STATE_DRIVING) {
        pos += snprintf(statusLine + pos, sizeof(statusLine) - pos, " -> Alt:%.1f Az:%.1f",
                        (float)targetAlt / PULSES_PER_DEGREE,
                        (float)targetAz / PULSES_PER_DEGREE);
    }

    pos = appendStatusChecksum(statusLine, pos, sizeof(statusLine));

    // Build comparison string excluding currents (for programming port dedup)
    char statusCompare[128];
    int cpos = 0;
    cpos += snprintf(statusCompare + cpos, sizeof(statusCompare) - cpos, "Alt:%.1f Az:%.1f Status:%s",
                     altDeg, azDeg, getStatusString());
    if (systemState == STATE_FAULT) {
        cpos += snprintf(statusCompare + cpos, sizeof(statusCompare) - cpos, " [%s]", getFaultString());
    }
    if (systemState == STATE_DRIVING) {
        cpos += snprintf(statusCompare + cpos, sizeof(statusCompare) - cpos, " -> Alt:%.1f Az:%.1f",
                         (float)targetAlt / PULSES_PER_DEGREE, (float)targetAz / PULSES_PER_DEGREE);
    }

    // Only print to programming port if non-current fields changed
    if (strcmp(statusCompare, prevStatusLine) != 0) {
        Serial.println(statusLine);
        strncpy(prevStatusLine, statusCompare, sizeof(prevStatusLine));
    }

    // Rate-limit the line to the ESP32. This used to be unconditional, and
    // outputStatusIfChanged() calls it on every main-loop pass and on every
    // iteration of the homing loops - roughly 100 lines a second, ~6.5 kB/s.
    // The controller drains at most five lines a second into a 256-byte RX
    // buffer, so the buffer was in permanent overflow: bytes were dropped
    // mid-line and the tail of one status line arrived welded to the head of
    // the next. Those splices still satisfied the controller's format check and
    // parsed, which is how a status of "RIaz:-0.0A" reached the web UI on
    // 2026-08-19. STATUS_INTERVAL_MS has been sitting in config.h unused since
    // it was written; this is what it was for.
    //
    // Nothing is delayed by this. A STATUS command arriving on Serial1 is
    // answered on its own path further down, immediately and ungated, and that
    // is how the controller actually polls; faults during homing are reported
    // by their own printAll() lines. This is only the unsolicited push.
    #if ENABLE_SERIAL1
    static unsigned long lastSerial1Status = 0;
    unsigned long nowMs = millis();
    if (lastSerial1Status == 0 || (nowMs - lastSerial1Status) >= STATUS_INTERVAL_MS) {
        lastSerial1Status = nowMs;
        Serial1.println(statusLine);
    }
    #endif
}

// Output status periodically (duplicate suppression is in outputStatus itself)
void outputStatusIfChanged() {
    outputStatus();
}

// Show help message
void showHelp() {
    printAllLn("Commands:");
    printAllLn("  <alt> <az>       - Slew to position (e.g., 45.0 180.0)");
    printAllLn("  DRIVE <alt> <az> - Slew to position");
    printAllLn("  HOME             - Run homing sequence");
    printAllLn("  STOP             - Emergency stop");
    printAllLn("  RESET            - Clear fault");
    printAllLn("  STATUS           - Show current status");
    printAllLn("  CONFIG           - Show configuration");
    printAllLn("  SET <param> <val>- Set parameter (see below)");
    printAllLn("  SAVE             - Save config to flash");
    printAllLn("  LOAD             - Load config from flash");
    printAllLn("  DEFAULTS         - Reset to factory defaults");
    #if ESP_BRIDGE_ENABLED
    printAllLn("");
    printAllLn("ESP32 Bridge: Serial1 <-> Native USB (monitoring only)");
    #endif
    printAllLn("");
    printAllLn("SET parameters:");
    printAllLn("  ALTHWMIN, ALTHWMAX - Altitude hardware limits (deg)");
    printAllLn("  AZHWMIN, AZHWMAX   - Azimuth hardware limits (deg)");
    printAllLn("  ALTMIN, ALTMAX     - Altitude software limits (deg)");
    printAllLn("  AZMIN, AZMAX       - Azimuth software limits (deg)");
    printAllLn("  HOMEALT, HOMEAZ    - Home position (deg)");
    printAllLn("  RAMPUP           - Accel time (ms)");
    printAllLn("  RAMPDOWN         - Decel distance (deg)");
    printAllLn("  STOPRAMP         - Reversal decel time (ms)");
    printAllLn("  CURRENT          - Current limit (A)");
    printAllLn("  STALL            - Stall timeout (ms)");
    printAllLn("  DEBOUNCE         - Az encoder debounce (ms)");
    printAllLn("  DEBOUNCE_ALT     - Alt encoder debounce (ms)");
    printAllLn("  BACKLASH         - Az backlash compensation (deg)");
}

// Show current configuration with SET parameter names
void showConfig() {
    printAllLn("Configuration (use SET <param> <value>):");
    printAllLn("Hardware limits (physical limit switches):");
    printAll("  ALTHWMIN="); printAllFloat(cfg.altHwMin, 1);
    printAll("  ALTHWMAX="); printAllFloat(cfg.altHwMax, 1); printAllLn(" (deg)");
    printAll("  AZHWMIN="); printAllFloat(cfg.azHwMin, 1);
    printAll("   AZHWMAX="); printAllFloat(cfg.azHwMax, 1); printAllLn(" (deg)");
    printAllLn("Software limits (operational, inside hardware limits):");
    printAll("  ALTMIN="); printAllFloat(cfg.altMin, 1);
    printAll("   ALTMAX="); printAllFloat(cfg.altMax, 1); printAllLn(" (deg)");
    printAll("  AZMIN="); printAllFloat(cfg.azMin, 1);
    printAll("    AZMAX="); printAllFloat(cfg.azMax, 1); printAllLn(" (deg)");
    printAllLn("Other settings:");
    printAll("  HOMEALT="); printAllFloat(cfg.homeAlt, 1);
    printAll(" HOMEAZ="); printAllFloat(cfg.homeAz, 1); printAllLn(" (deg)");
    printAll("  RAMPUP="); printAllInt(cfg.rampUpMs); printAllLn(" (ms)");
    printAll("  RAMPDOWN="); printAllFloat(cfg.rampDownDeg, 1); printAllLn(" (deg)");
    printAll("  STOPRAMP="); printAllInt(cfg.stopRampMs); printAllLn(" (ms)");
    printAll("  CURRENT="); printAllFloat(cfg.currentLimit, 1); printAllLn(" (A)");
    printAll("  STALL="); printAllInt(cfg.stallTimeoutMs); printAllLn(" (ms)");
    printAll("  DEBOUNCE="); printAllInt(cfg.debounceMs); printAllLn(" (ms, az)");
    printAll("  DEBOUNCE_ALT="); printAllInt(cfg.debounceAltMs); printAllLn(" (ms, alt)");
    printAll("  BACKLASH="); printAllFloat(cfg.backlashAzDeg, 1); printAllLn(" (deg, az only)");
}

// Execute a drive command
// The controller's answer to a drive command (issue #34). printAll writes to
// the USB port only, so until 2026-09-30 the controller never learnt whether a
// target had been taken: a line lost on the wire and a target refused (FAULT,
// homing, beyond a limit) looked the same from the ESP32, and the dawn test of
// that morning sat at the stow for four minutes leaving no record of which it
// was. Every drive command read from Serial1 now gets one line back on Serial1:
// "ACK DRIVE <alt> <az>" with the target as rounded to the pulse grid, or
// "ERR DRIVE <reason>". The ESP32 re-sends a target that is not acknowledged.
static void driveAck() {
    if (!cmdFromSerial1) return;
    char b[48];
    snprintf(b, sizeof(b), "ACK DRIVE %.1f %.1f",
             (float)targetAlt / PULSES_PER_DEGREE, (float)targetAz / PULSES_PER_DEGREE);
    Serial1.println(b);
}

static void driveErr(const char* reason) {
    if (!cmdFromSerial1) return;
    Serial1.print("ERR DRIVE ");
    Serial1.println(reason);
}

void executeDrive(float alt, float az) {
    if (!isValidTarget(alt, az)) {
        driveErr("limits");
        return;
    }
    if (systemState == STATE_FAULT) {
        printAllLn("ERROR: Cannot slew while in FAULT state. Power cycle to reset.");
        driveErr("fault");
    } else if (systemState == STATE_HOMING) {
        printAllLn("ERROR: Cannot slew while homing in progress.");
        driveErr("homing");
    } else {
        targetAlt = (int32_t)round(alt * PULSES_PER_DEGREE);
        targetAz = (int32_t)round(az * PULSES_PER_DEGREE);
        newTargetAlt = true;
        newTargetAz = true;
        printAll("Slewing to Alt:");
        printAllFloat(alt, 1);
        printAll(" Az:");
        printAllFloat(az, 1);
        printAllLn("");
        driveAck();
    }
}

// Case-insensitive string comparison
bool strEqualsIgnoreCase(const char* a, const char* b) {
    while (*a && *b) {
        if (toupper(*a) != toupper(*b)) return false;
        a++; b++;
    }
    return *a == *b;
}

// Process SET command
void processSetCommand(const char* param, float value) {
    // Hardware limits
    if (strEqualsIgnoreCase(param, "ALTHWMIN")) {
        cfg.altHwMin = value;
        printAll("Alt hardware min set to "); printAllFloat(value, 1); printAllLn(" deg");
    } else if (strEqualsIgnoreCase(param, "ALTHWMAX")) {
        cfg.altHwMax = value;
        printAll("Alt hardware max set to "); printAllFloat(value, 1); printAllLn(" deg");
    } else if (strEqualsIgnoreCase(param, "AZHWMIN")) {
        cfg.azHwMin = value;
        printAll("Az hardware min set to "); printAllFloat(value, 1); printAllLn(" deg");
    } else if (strEqualsIgnoreCase(param, "AZHWMAX")) {
        cfg.azHwMax = value;
        printAll("Az hardware max set to "); printAllFloat(value, 1); printAllLn(" deg");
    }
    // Software limits
    else if (strEqualsIgnoreCase(param, "ALTMIN")) {
        cfg.altMin = value;
        printAll("Alt software min set to "); printAllFloat(value, 1); printAllLn(" deg");
    } else if (strEqualsIgnoreCase(param, "ALTMAX")) {
        cfg.altMax = value;
        printAll("Alt software max set to "); printAllFloat(value, 1); printAllLn(" deg");
    } else if (strEqualsIgnoreCase(param, "AZMIN")) {
        cfg.azMin = value;
        printAll("Az software min set to "); printAllFloat(value, 1); printAllLn(" deg");
    } else if (strEqualsIgnoreCase(param, "AZMAX")) {
        cfg.azMax = value;
        printAll("Az software max set to "); printAllFloat(value, 1); printAllLn(" deg");
    } else if (strEqualsIgnoreCase(param, "HOMEALT")) {
        cfg.homeAlt = value;
        printAll("Home alt set to "); printAllFloat(value, 1); printAllLn(" deg");
    } else if (strEqualsIgnoreCase(param, "HOMEAZ")) {
        cfg.homeAz = value;
        printAll("Home az set to "); printAllFloat(value, 1); printAllLn(" deg");
    } else if (strEqualsIgnoreCase(param, "RAMPUP")) {
        cfg.rampUpMs = (uint16_t)value;
        printAll("Ramp up set to "); printAllInt(cfg.rampUpMs); printAllLn(" ms");
    } else if (strEqualsIgnoreCase(param, "RAMPDOWN")) {
        cfg.rampDownDeg = value;
        printAll("Ramp down set to "); printAllFloat(value, 1); printAllLn(" deg");
    } else if (strEqualsIgnoreCase(param, "STOPRAMP")) {
        cfg.stopRampMs = (uint16_t)value;
        printAll("Stop ramp set to "); printAllInt(cfg.stopRampMs); printAllLn(" ms");
    } else if (strEqualsIgnoreCase(param, "CURRENT")) {
        cfg.currentLimit = value;
        printAll("Current limit set to "); printAllFloat(value, 1); printAllLn(" A");
    } else if (strEqualsIgnoreCase(param, "STALL")) {
        cfg.stallTimeoutMs = (uint16_t)value;
        printAll("Stall timeout set to "); printAllInt(cfg.stallTimeoutMs); printAllLn(" ms");
    } else if (strEqualsIgnoreCase(param, "DEBOUNCE")) {
        cfg.debounceMs = (uint16_t)value;
        printAll("Az debounce set to "); printAllInt(cfg.debounceMs); printAllLn(" ms");
    } else if (strEqualsIgnoreCase(param, "DEBOUNCE_ALT")) {
        cfg.debounceAltMs = (uint16_t)value;
        printAll("Alt debounce set to "); printAllInt(cfg.debounceAltMs); printAllLn(" ms");
    } else if (strEqualsIgnoreCase(param, "BACKLASH")) {
        cfg.backlashAzDeg = value;
        printAll("Az backlash set to "); printAllFloat(cfg.backlashAzDeg, 1); printAllLn(" deg");
    } else {
        printAll("ERROR: Unknown parameter '"); printAll(param); printAllLn("'");
    }
}

// Process a complete command line

// =============================================================================
// PROBE - characterise the azimuth limit switch against the reed lattice
// =============================================================================
// Test instrument for issue #32. From near the lower azimuth limit, creep OUT
// 3 deg, settle, creep IN until the switch cuts (pulse silence), rest, and
// repeat; the whole time streaming, every 4 ms on the USB serial only:
//   t_ms, reed level, position counter, raw motor current (mA), phase
// Phases: o = creeping out, s = settled after out, i = creeping in, r = at rest
// after the cut. Plotted, this shows the dwell widths, where the current cut
// sits relative to the reed edges, the rest scatter, bounce and the reversal
// double-trigger directly - the geometry every zeroing rule has been guessing
// at. Ends 3 deg out so the axis is not left against the switch. Altitude is
// untouched. Aborts on any fault exactly as homing does.
static void probeAzSwitch(int cycles) {
    if (cycles < 1) cycles = 1;
    if (cycles > 12) cycles = 12;
    systemState = STATE_HOMING;          // keep the motion controller out
    azBacklashRemaining = 0;
    measureHomingCurrentZero();
    unsigned long t0 = millis();
    Serial.println("PROBE START t_ms,level,pos,raw_mA,phase");

    auto sample = [&](char phase) {
        int adc = analogRead(PIN_CURRENT_AZ);
        float v = (ADC_REFERENCE_V / ADC_RESOLUTION_BITS) * adc;
        int mA = (int)((v - currentOffsetAz) / CURRENT_SENSOR_SENSITIVITY * 1000.0f);
        Serial.print(millis() - t0); Serial.print(',');
        Serial.print(digitalRead(PIN_PULSE_AZ)); Serial.print(',');
        Serial.print(positionAz); Serial.print(',');
        Serial.print(mA); Serial.print(',');
        Serial.println(phase);
    };
    auto faulted = [&]() -> bool {
        FaultCode f = checkFaultFlags();
        if (f == FAULT_NONE) f = checkCurrentLimits();
        if (f != FAULT_NONE) {
            stopAllMotors(); faultCode = f; systemState = STATE_FAULT;
            Serial.println("PROBE ABORTED: fault");
            return true;
        }
        return false;
    };
    auto settle = [&](char phase, unsigned long ms) {
        unsigned long s = millis();
        while (millis() - s < ms) { sample(phase); delay(4); }
    };

    for (int c = 0; c < cycles; c++) {
        // OUT: creep positive 3 deg by count
        int32_t target = positionAz + 3 * PULSES_PER_DEGREE;
        digitalWrite(PIN_DIR_AZ, AZ_DIR(HIGH));
        lastPulseAz = millis();
        motionStateAz = MOTION_DRIVING;
        writeMotorPwm(PIN_PWM_AZ, PWM_MIN_SPEED);
        unsigned long s = millis();
        while (positionAz < target && millis() - s < 15000UL) {
            sample('o'); if (faulted()) return; delay(4);
            #ifdef SIMULATION_MODE
            simulatePulses();
            #endif
        }
        stopMotorAz();
        settle('s', 600);

        // IN: creep negative until the switch cuts - pulses stop for 1 s
        digitalWrite(PIN_DIR_AZ, AZ_DIR(LOW));
        lastPulseAz = millis();
        motionStateAz = MOTION_DRIVING;
        writeMotorPwm(PIN_PWM_AZ, PWM_MIN_SPEED);
        s = millis();
        while (msSincePulse(lastPulseAz) < 1000UL && millis() - s < 15000UL) {
            sample('i'); if (faulted()) return; delay(4);
            #ifdef SIMULATION_MODE
            simulatePulses();
            #endif
        }
        stopMotorAz();
        settle('r', 800);
    }
    // leave the axis 3 deg out, not against the switch
    int32_t target = positionAz + 3 * PULSES_PER_DEGREE;
    digitalWrite(PIN_DIR_AZ, AZ_DIR(HIGH));
    lastPulseAz = millis();
    motionStateAz = MOTION_DRIVING;
    writeMotorPwm(PIN_PWM_AZ, PWM_MIN_SPEED);
    unsigned long s = millis();
    while (positionAz < target && millis() - s < 15000UL) {
        sample('o'); if (faulted()) return; delay(4);
        #ifdef SIMULATION_MODE
        simulatePulses();
        #endif
    }
    stopMotorAz();
    Serial.println("PROBE END");
    systemState = STATE_IDLE;
}

void processCommand(const char* buffer) {
    char cmd[16];
    float val1, val2;
    char param[16];

    // Skip leading whitespace
    while (*buffer == ' ') buffer++;

    // Empty command
    if (*buffer == '\0') return;

    // Try parsing as two floats first (simple drive command)
    if (sscanf(buffer, "%f %f", &val1, &val2) == 2) {
        // Check if first token is a number (not a command like DRIVE)
        if (isdigit(buffer[0]) || buffer[0] == '-' || buffer[0] == '.') {
            executeDrive(val1, val2);
            return;
        }
    }

    // Parse command word
    if (sscanf(buffer, "%15s", cmd) != 1) return;

    // Command dispatch
    if (strEqualsIgnoreCase(cmd, "HELP") || cmd[0] == '?') {
        showHelp();
    }
    else if (strEqualsIgnoreCase(cmd, "DRIVE")) {
        if (sscanf(buffer, "%*s %f %f", &val1, &val2) == 2) {
            executeDrive(val1, val2);
        } else {
            printAllLn("Usage: DRIVE <altitude> <azimuth>");
        }
    }
    else if (strEqualsIgnoreCase(cmd, "HOME")) {
        if (systemState == STATE_FAULT) {
            printAllLn("ERROR: Cannot home while in FAULT state. Power cycle to reset.");
        } else if (systemState == STATE_HOMING) {
            printAllLn("Already homing.");
        } else {
            printAllLn("Starting homing sequence...");
            systemState = STATE_HOMING;
            performHoming();
        }
    }
    else if (strEqualsIgnoreCase(cmd, "XTRACE")) {
        // Sensor cross-check (2026-09-14): XTRACE [seconds]. USB only. Streams
        // both raw current readings every loop with the zero offsets FROZEN at
        // the values of this moment, so an offset the idle tracker would
        // otherwise absorb stays visible. Drive one axis alone meanwhile and
        // watch the other axis's reading.
        int n = 60;
        sscanf(buffer, "%*s %d", &n);
        xtraceOffAz = currentOffsetAz;
        xtraceOffAlt = currentOffsetAlt;
        xtraceUntil = millis() + (unsigned long)n * 1000UL;
        Serial.println("XTRACE START ms rawAz rawAlt stateAz stateAlt posAz posAlt");
    }
    else if (strEqualsIgnoreCase(cmd, "PROBE")) {
        // Azimuth switch characterisation (#32): PROBE [cycles]. USB only.
        if (systemState == STATE_FAULT) {
            printAllLn("ERROR: Cannot probe while in FAULT state.");
        } else if (systemState == STATE_HOMING) {
            printAllLn("Busy.");
        } else {
            int n = 3;
            sscanf(buffer, "%*s %d", &n);
            probeAzSwitch(n);
        }
    }
    else if (strEqualsIgnoreCase(cmd, "STOP")) {
        stopAllMotors();
        printAllLn("STOPPED");
    }
    else if (strEqualsIgnoreCase(cmd, "RESET")) {
        if (systemState != STATE_FAULT) {
            printAllLn("No fault to reset.");
        } else {
            printAllLn("Fault cleared. Use HOME to re-home.");
            faultCode = FAULT_NONE;
            systemState = STATE_IDLE;
        }
    }
    else if (strEqualsIgnoreCase(cmd, "STATUS")) {
        if (cmdFromSerial1) {
            // Controller request: send only to Serial1, don't touch Serial dedup
            // Build the status line and send directly to Serial1.
            float altDeg = (float)positionAlt / PULSES_PER_DEGREE;
            float azDeg = (float)positionAz / PULSES_PER_DEGREE;
            char line[128];
            int p = 0;
            p += snprintf(line+p, sizeof(line)-p, "Alt:%.1f Az:%.1f", altDeg, azDeg);
            p += snprintf(line+p, sizeof(line)-p, " Ialt:%.1fA Iaz:%.1fA",
                          filteredCurrentAlt, -filteredCurrentAz);
            p += snprintf(line+p, sizeof(line)-p, " Status:%s", getStatusString());
            if (systemState == STATE_FAULT) {
                p += snprintf(line+p, sizeof(line)-p, " [%s]", getFaultString());
            }
            if (systemState == STATE_DRIVING) {
                p += snprintf(line+p, sizeof(line)-p, " -> Alt:%.1f Az:%.1f",
                              (float)targetAlt / PULSES_PER_DEGREE,
                              (float)targetAz / PULSES_PER_DEGREE);
            }
            p = appendStatusChecksum(line, p, sizeof(line));
            #if ENABLE_SERIAL1
            Serial1.println(line);
            #endif
        } else {
            prevStatusLine[0] = '\0';  // Force print even if unchanged
            outputStatus();
        }
    }
    else if (strEqualsIgnoreCase(cmd, "CONFIG")) {
        showConfig();
    }
    else if (strEqualsIgnoreCase(cmd, "SET")) {
        if (sscanf(buffer, "%*s %15s %f", param, &val1) == 2) {
            processSetCommand(param, val1);
        } else {
            printAllLn("Usage: SET <parameter> <value>");
        }
    }
    else if (strEqualsIgnoreCase(cmd, "SAVE")) {
        saveConfig();
        printAllLn("Configuration saved to flash.");
    }
    else if (strEqualsIgnoreCase(cmd, "LOAD")) {
        if (loadConfig()) {
            printAllLn("Configuration loaded from flash.");
        } else {
            printAllLn("No valid configuration in flash. Using defaults.");
            loadDefaults();
        }
    }
    else if (strEqualsIgnoreCase(cmd, "DEFAULTS")) {
        loadDefaults();
        printAllLn("Configuration reset to defaults.");
    }
    // Debug: force pin 2 LOW/HIGH to test GPIO
    else if (strEqualsIgnoreCase(cmd, "TEST2")) {
        pinMode(2, OUTPUT);
        digitalWrite(2, LOW);
        printAllLn("Pin 2 forced LOW - measure with multimeter");
    }
    else if (strEqualsIgnoreCase(cmd, "TEST2H")) {
        pinMode(2, OUTPUT);
        digitalWrite(2, HIGH);
        printAllLn("Pin 2 forced HIGH - measure with multimeter");
    }
    else {
        // Try as simple two-number command
        if (sscanf(buffer, "%f %f", &val1, &val2) == 2) {
            executeDrive(val1, val2);
        } else {
            printAll("Unknown command: "); printAllLn(cmd);
            printAllLn("Type HELP for commands.");
            // Tell the controller too: a truncated poll or a drive target
            // spliced behind one ("STATUS59.2 176.4") lands here, and was
            // dropped without trace before (issue #34).
            if (cmdFromSerial1) {
                char b[40];
                snprintf(b, sizeof(b), "ERR UNKNOWN %.24s", buffer);
                Serial1.println(b);
            }
        }
    }
}

void processSerialInput() {
    // Process USB serial (Programming Port)
    while (Serial.available() > 0) {
        char c = Serial.read();

        if (c == '\n' || c == '\r') {
            // Skip second char of CRLF or LFCR pair
            if ((lastLineEndChar == '\r' && c == '\n') ||
                (lastLineEndChar == '\n' && c == '\r')) {
                lastLineEndChar = 0;
                continue;
            }
            lastLineEndChar = c;

            if (serialIndex > 0) {
                printAllLn("");  // Echo newline
                serialBuffer[serialIndex] = '\0';
                cmdFromSerial1 = false;
                processCommand(serialBuffer);
                serialIndex = 0;
                printPrompt();
            } else {
                // Empty line - just print new prompt
                printAllLn("");
                printPrompt();
            }
        } else if (c == '\b' || c == 127) {
            lastLineEndChar = 0;
            // Handle backspace
            if (serialIndex > 0) {
                serialIndex--;
                printAll("\b \b");  // Erase character on screen
            }
        } else if (serialIndex < (int)(sizeof(serialBuffer) - 1)) {
            lastLineEndChar = 0;
            serialBuffer[serialIndex++] = c;
            // Echo character back to originating port only
            Serial.print(c);
        }
    }

    // Process Serial1 commands (from ESP32 or direct connection)
    #if ENABLE_SERIAL1
    while (Serial1.available() > 0) {
        char c = Serial1.read();

        #if ESP_BRIDGE_ENABLED
        // Forward to SerialUSB for monitoring when bridge is enabled
        SerialUSB.write(c);
        #endif

        if (c == '\n' || c == '\r') {
            if ((lastLineEndChar1 == '\r' && c == '\n') ||
                (lastLineEndChar1 == '\n' && c == '\r')) {
                lastLineEndChar1 = 0;
                continue;
            }
            lastLineEndChar1 = c;

            if (serial1Index > 0) {
                serial1Buffer[serial1Index] = '\0';
                 // Ignore Due status lines if Serial1 output is looped back into RX.
                if (strncmp(serial1Buffer, "Alt:", 4) != 0) {
                    cmdFromSerial1 = true;
                    processCommand(serial1Buffer);
                    cmdFromSerial1 = false;
                }
                serial1Index = 0;
                #if !ESP_BRIDGE_ENABLED
                Serial1.println();
                Serial1.print("> ");
                #endif
            }
            #if !ESP_BRIDGE_ENABLED
            else {
                Serial1.println();
                Serial1.print("> ");
            }
            #endif
        } else if (c == '\b' || c == 127) {
            lastLineEndChar1 = 0;
            if (serial1Index > 0) {
                serial1Index--;
                #if !ESP_BRIDGE_ENABLED
                Serial1.print("\b \b");
                #endif
            }
        } else if (serial1Index < (int)(sizeof(serial1Buffer) - 1)) {
            lastLineEndChar1 = 0;
            serial1Buffer[serial1Index++] = c;
            #if !ESP_BRIDGE_ENABLED
            Serial1.print(c);  // Echo to Serial1 only when no bridge
            #endif
        }
    }
    #endif
}

// =============================================================================
// ESP32 BRIDGE FUNCTIONS (WT32-ETH01)
// Serial monitoring only - programming done externally via USB-TTL adapter
// =============================================================================

#if ESP_BRIDGE_ENABLED

void setupESPBridge() {
    // Initialize Native USB for ESP32 serial monitoring
    // SerialUSB on Due is native USB CDC - baud rate parameter is ignored
    // but begin() is required to initialize the USB stack
    SerialUSB.begin(0);
}

// Handle ESP32 serial bridge - forward PC commands to ESP32
// Note: Serial1->SerialUSB forwarding is now done in processSerialInput()
// where we also process commands from ESP32
void handleESPBridge() {
    // Forward Native USB -> Serial1 (PC to ESP32)
    while (SerialUSB.available()) {
        Serial1.write(SerialUSB.read());
    }
}

#endif // ESP_BRIDGE_ENABLED

// =============================================================================
// SETUP AND MAIN LOOP
// =============================================================================

void setup() {
    // Configure fault flag inputs
    pinMode(PIN_FF1_AZ, INPUT);
    pinMode(PIN_FF2_AZ, INPUT);
    pinMode(PIN_FF1_ALT, INPUT);
    pinMode(PIN_FF2_ALT, INPUT);

    // Configure encoder inputs
    pinMode(PIN_PULSE_AZ, INPUT);
    pinMode(PIN_PULSE_ALT, INPUT);

    // Configure and initialize reset outputs (enable drivers)
    pinMode(PIN_RESET_AZ, OUTPUT);
    pinMode(PIN_RESET_ALT, OUTPUT);
    enableDrivers();

    // Configure and initialize PWM outputs (motors stopped)
    pinMode(PIN_PWM_AZ, OUTPUT);
    pinMode(PIN_PWM_ALT, OUTPUT);
    stopAllMotors();

    // Configure and initialize direction outputs
    pinMode(PIN_DIR_AZ, OUTPUT);
    pinMode(PIN_DIR_ALT, OUTPUT);
    digitalWrite(PIN_DIR_AZ, AZ_DIR(HIGH));
    digitalWrite(PIN_DIR_ALT, ALT_DIR(HIGH));

    // Pin 26 drove the noise calibrator, removed with issue #39; it is
    // driven low so it does not float in case anything is ever wired to it.
    pinMode(26, OUTPUT);
    digitalWrite(26, LOW);

    // Attach interrupts for position sensing
    attachInterrupt(digitalPinToInterrupt(PIN_PULSE_AZ), pulseAzISR, RISING);
    attachInterrupt(digitalPinToInterrupt(PIN_PULSE_ALT), pulseAltISR, RISING);

    // Configure ADC for 12-bit resolution
    analogReadResolution(12);

    // Initialize serial communication
    // Programming Port is UART via ATmega16U2 - always ready, no wait needed
    Serial.begin(SERIAL_BAUD);

    #if ENABLE_SERIAL1
    // Initialize Serial1 for ESP32 connection (TX1=pin 18, RX1=pin 19)
    Serial1.begin(ESP_BRIDGE_BAUD);
    #endif

    #if ESP_BRIDGE_ENABLED
    // Initialize ESP32 bridge (Native USB <-> Serial1)
    setupESPBridge();
    #endif

    // Load configuration from flash (or use defaults)
    if (!loadConfig()) {
        loadDefaults();
    }

    printAllLn("=================================");
    printAllLn("SRT Motor Driver v1.2");
    printAllLn("Acre Road Observatory, Glasgow");
    #ifdef SIMULATION_MODE
    printAllLn("*** SIMULATION MODE ***");
    #endif
    #if ESP_BRIDGE_ENABLED
    printAllLn("ESP32 Bridge: Native USB <-> Serial1");
    #endif
    printAllLn("=================================");
    printAllLn("");
    printAllLn("Type HELP for commands.");
    printAllLn("");
    #ifdef SIMULATION_MODE
    // Set initial simulated position (as if telescope is at an arbitrary position)
    positionAz = (int32_t)(SIM_INITIAL_AZ_DEG * PULSES_PER_DEGREE);
    positionAlt = (int32_t)(SIM_INITIAL_ALT_DEG * PULSES_PER_DEGREE);
    simLastUpdateMs = millis();
    #endif

    // Calibrate current sensors while motors are off
    calibrateCurrentSensors();

    printAllLn("Starting homing sequence...");

    // Begin homing sequence
    systemState = STATE_HOMING;
    performHoming();
}

void loop() {
    #if ESP_BRIDGE_ENABLED
    // Bridge Native USB <-> Serial1 (ESP32) - runs every loop, always active
    handleESPBridge();
    #endif

    // Update current filter every loop (100Hz at 10ms loop delay)
    updateFilteredCurrents();
    xtraceSample();

    // Safety checks (always run)
    runSafetyChecks();

    // Process serial commands
    processSerialInput();

    // Update motor control (if not in fault state)
    if (systemState != STATE_FAULT && systemState != STATE_HOMING) {
        updateMotion();
    }

    #ifdef SIMULATION_MODE
    simulatePulses();
    #endif

    // Output status only when something changes
    outputStatusIfChanged();

    delay(MAIN_LOOP_DELAY_MS);
}
