// RFM69 -> Home Assistant gateway component.
//
// Receives packets from the Creek Moteino node over RFM69HW (915 MHz), decodes the
// node's JSON payload, and publishes the readings as native ESPHome entities. Home Assistant
// picks them up over the native API, so no MQTT broker sits in the data path.
//
// WIRING and pin constraints: see esp32_rfm69_gateway/gateway.yaml. In particular the
// SPI pins are remapped away from the XIAO's defaults because those collide with the
// ESP32-C3 boot straps.
#pragma once

#include <algorithm>
#include <atomic>
#include <cmath>
#include <cstdio>
#include <cstring>
#include <functional>
#include <utility>

#include "esphome/components/binary_sensor/binary_sensor.h"
#include "esphome/components/json/json_util.h"
#include "esphome/components/sensor/sensor.h"
#include "esphome/components/text_sensor/text_sensor.h"
#include "esphome/core/component.h"
#include "esphome/core/helpers.h"
#include "esphome/core/log.h"

#include <HTTPClient.h>
#include <RFM69.h>
#include <RFM69_OTA.h>
// RFM69_OTA.h defines LED unguarded (to LED_BUILTIN, else 13). esphome.h pulls this header in
// ahead of dozens of others, so retract the macro rather than rely on nothing downstream ever
// using that identifier. SHIFTCHANNEL is deliberately left defined -- it is asserted against
// OTA_SHIFT_HZ below.
#undef LED
#include <SPI.h>
#include <WiFiClientSecure.h>
#include <freertos/FreeRTOS.h>
#include <freertos/semphr.h>
#include <freertos/task.h>

namespace esphome {
namespace rfm69_gateway {

static const char *const TAG = "rfm69_gateway";

// The few SX1231 registers and flag bits read below. Do not include <RFM69registers.h> for them:
// it #defines about 80 bare REG_* names, and esphome.h pulls this header in ahead of other
// components' headers. ESPHome 2026.12's max170xx.h declares its own REG_VERSION, which the
// macro turned into a syntax error that broke the v2 build.
static constexpr uint8_t SX1231_REG_OPMODE = 0x01;
static constexpr uint8_t SX1231_REG_VERSION = 0x10;
static constexpr uint8_t SX1231_REG_IRQFLAGS1 = 0x27;
static constexpr uint8_t SX1231_REG_IRQFLAGS2 = 0x28;
static constexpr uint8_t SX1231_IRQFLAGS1_MODEREADY = 0x80;
static constexpr uint8_t SX1231_IRQFLAGS2_PAYLOADREADY = 0x04;

// RegVersion is a constant only the chip can produce: 0x24 is the SX1231H on most RFM69HCW
// modules, 0x23 the plain SX1231 that some batches carry (seen on the v2 bench radio). A
// floating MISO echoes the 0x00 clocked out during the read, never either value.
static inline bool is_sx1231_version(uint8_t v) { return v == 0x23 || v == 0x24; }

// How long a peak RSSI sample stays valid. A report is ~8 ms on the air at 55555 bps and
// handle_packet_() runs within a few ms of it, so this only has to outlive a single packet --
// short enough that the value published always belongs to the packet just received.
static const uint32_t RSSI_PEAK_WINDOW_MS = 100;

// Cadence for the noise-floor log line. Matches the node's report interval so each line pairs
// a floor with a packet from roughly the same period.
static const uint32_t RSSI_FLOOR_LOG_INTERVAL_MS = 60000;

// Upper bound on the decoded image. The node's application area is 254 KB, but the gateway has
// to hold this in heap alongside WiFi, the API and an open TLS session, so cap it well below
// that and fail loudly rather than exhausting the heap. Current image: ~45 KB.
static const size_t OTA_IMAGE_MAX_BYTES = 98304;  // 96 KB

// Chunk size for each radio record during the transfer -- matches the record size the node's
// bootloader expects (LowPowerLab's Intel-HEX-over-radio protocol carries up to 16 data bytes
// per record on this hardware).
static const size_t OTA_RECORD_BYTES = 16;

// Consecutive failed radar reads before the fault flag raises. One failed Modbus read is
// ordinary -- the healthy baseline runs under 1 % -- so flagging singles would cry wolf. Three
// in a row is three minutes with no measurement at the 60 s cadence, which is long enough to
// mean something and short enough to still be a warning rather than an autopsy. During the
// 2026-09-15..17 enclosure work the failure rate hit 12-72 %, which is exactly the sustained
// pattern this is meant to surface.
static const uint8_t RADAR_FAULT_CONSECUTIVE = 3;

// How long a press stays armed waiting for the node's next report. The node reports every 60 s,
// so this tolerates several missed cycles rather than making the user press the button again.
static const uint32_t OTA_ARM_TIMEOUT_MS = 600000;

// RFM69_OTA shifts the carrier by this much for the data phase, keeping the base channel clear
// of the transfer. The node's HandleWirelessHEXDataWrapper() does the same shift; if the gateway
// does not match it, the handshake succeeds on the base channel and then every data packet is
// transmitted where the node is not listening.
static const uint32_t OTA_SHIFT_HZ = 1000000;
static_assert(OTA_SHIFT_HZ == SHIFTCHANNEL, "gateway channel shift must match RFM69_OTA's");

// Bounds how many sendWithRetry() attempts the handshake makes -- NOT how long loop() blocks.
// The while loop re-tests the deadline only *between* calls, and one sendWithRetry(retries=2)
// is three RFM69::send() attempts, each able to spin in CSMA for up to RF69_CSMA_LIMIT_MS
// (1000 ms, RFM69.h:164) and then busy-wait 30 ms for the ACK. The yield inside that CSMA spin
// is compiled in under #ifdef ESP8266 only, so on this target it never yields. 200 ms therefore
// admits exactly one attempt, whose worst case is ~3.1 s of main-task block -- well past the
// node's 1500 ms listen window (OTA_LISTEN_MS in moteino_creek_node/src/main.cpp). The typical
// case is a few ms: the channel is idle and the node answers on the first try. The worst case
// is real and cannot be bounded from here without forking the library.
static const uint32_t OTA_HANDSHAKE_TIMEOUT_MS = 200;
static const uint32_t OTA_RECORD_TIMEOUT_MS = 3000;
static const uint8_t OTA_ACK_TIMEOUT_MS = 30;
static const uint32_t OTA_EOF_TIMEOUT_MS = 2000;

// How long fetch_hex_() tolerates a completely silent HTTP stream -- nothing buffered, nothing
// newly arriving -- before deciding the response is finished. http.connected() is deliberately
// not what ends that loop: arduino-esp32's NetworkClient::connected() infers liveness from
// errno after a non-blocking recv() peek, and a clean EOF (recv() returning 0) does not set
// errno, so a connection the server has gracefully closed can still read as "connected"
// indefinitely -- and HTTPClient requests keep-alive by default, so the peer closing at all is
// not even guaranteed. A stream silent for this long is trusted instead, regardless of what
// connected() reports. 8 s is generous for a ~124 KB fetch over local WiFi from a CDN that
// normally finishes in a couple of seconds.
static const uint32_t OTA_FETCH_IDLE_TIMEOUT_MS = 8000;

enum class OtaState : uint8_t {
  IDLE,
  FETCHING,
  ARMED,
  HANDSHAKING,
  TRANSFERRING,
  DONE,
  FAILED,
};

// The transfer runs on its own FreeRTOS task; xTaskCreate() takes a plain function pointer, so
// this trampoline bridges to the member. Declared here and defined below the class, where
// Rfm69Gateway is complete.
class Rfm69Gateway;
void ota_task_trampoline(void *arg);
// Same reason, for the fetch phase -- see run_ota_fetch() for why it has its own task too.
void ota_fetch_task_trampoline(void *arg);

class Rfm69Gateway : public Component {
 public:
  Rfm69Gateway(uint8_t cs_pin, uint8_t sck_pin, uint8_t miso_pin, uint8_t mosi_pin,
               uint8_t irq_pin, uint8_t frequency, int8_t reset_pin, uint8_t node_id,
               uint8_t network_id, bool is_rfm69hw, std::string encryption_key)
      : radio_(cs_pin, irq_pin, is_rfm69hw),
        cs_pin_(cs_pin),
        sck_pin_(sck_pin),
        miso_pin_(miso_pin),
        mosi_pin_(mosi_pin),
        irq_pin_(irq_pin),
        frequency_(frequency),
        reset_pin_(reset_pin),
        node_id_(node_id),
        network_id_(network_id),
        is_rfm69hw_(is_rfm69hw),
        encryption_key_(std::move(encryption_key)) {}

  void set_node_timeout(uint32_t timeout_ms) { this->node_timeout_ms_ = timeout_ms; }
  // 0 turns the self-recovery off. See recover_radio_().
  void set_radio_recovery_timeout(uint32_t timeout_ms) {
    this->radio_recovery_timeout_ms_ = timeout_ms;
  }
  void set_radio_recoveries_sensor(sensor::Sensor *s) { this->radio_recoveries_sensor_ = s; }
  void set_distance_sensor(sensor::Sensor *s) { this->distance_sensor_ = s; }
  void set_battery_sensor(sensor::Sensor *s) { this->battery_sensor_ = s; }
  void set_rssi_sensor(sensor::Sensor *s) { this->rssi_sensor_ = s; }
  void set_packet_count_sensor(sensor::Sensor *s) { this->packet_count_sensor_ = s; }
  void set_fast_mode_sensor(binary_sensor::BinarySensor *s) { this->fast_mode_sensor_ = s; }
  void set_diag_active_sensor(binary_sensor::BinarySensor *s) { this->diag_active_sensor_ = s; }
  void set_radar_fault_sensor(binary_sensor::BinarySensor *s) { this->radar_fault_sensor_ = s; }
  void set_radar_failures_sensor(sensor::Sensor *s) { this->radar_failures_sensor_ = s; }
  void set_node_status_sensor(binary_sensor::BinarySensor *s) { this->node_status_sensor_ = s; }
  void set_ota_status_sensor(text_sensor::TextSensor *s) { this->ota_status_sensor_ = s; }
  void set_reset_cause_sensor(text_sensor::TextSensor *s) { this->reset_cause_sensor_ = s; }
  void set_cycle_sensor(sensor::Sensor *s) { this->cycle_sensor_ = s; }
  void set_radio_init_failures_sensor(sensor::Sensor *s) { this->radio_init_failures_sensor_ = s; }
  void set_ota_hex_url(const std::string &url) { this->ota_hex_url_ = url; }
  // The armed radar-rail diagnostic build (open question #17). CI builds it from the same
  // commit as the normal image and publishes both to the same release, so pressing the
  // diagnostic button never requires anyone to build anything by hand.
  void set_ota_diag_hex_url(const std::string &url) { this->ota_diag_hex_url_ = url; }
#ifdef USE_RFM69_PACKET_HOOK
  // v2 gateway only (creek_store, firmware/esp32s3_feather_gateway). Defined by creek_store's
  // codegen and by nothing else, so v1's build does not contain any of this.
  //
  // The callback runs inside handle_packet_(), on the main task, WITH radio_mutex_ HELD. It
  // must not take the mutex (FreeRTOS mutexes are not recursive) or touch the SPI bus: the
  // store queues the record and writes it from its own loop().
  void add_on_packet_callback(std::function<void(const char *, int16_t)> &&cb) {
    this->packet_callback_.add(std::move(cb));
  }
  // The SD card on the Adalogger shares this SPI bus, so the store serialises on the same
  // mutex the OTA transfer task already holds for the radio.
  SemaphoreHandle_t bus_mutex() const { return this->radio_mutex_; }
#endif

  // Bit-banged SPI mode 0 read on the configured pins, deliberately slow (~150 kHz) and
  // completely independent of the SPI peripheral. It exists to answer the one question a
  // meter cannot: is the radio genuinely unreachable, or is the ESP32 not clocking the pins
  // we think it is? The remap in setup() rests on winning a race with RFM69::initialize()'s
  // bare SPI.begin(); if that ever stops holding, SCK/MOSI idle on the board's default pads
  // and MISO never moves, which looks exactly like a dead module from outside.
  // Mode 0: MSB first, MOSI set while SCK is low, both ends sampling on the rising edge.
  uint8_t bitbang_read_reg_on_(uint8_t cs, uint8_t sck, uint8_t mosi, uint8_t miso,
                               uint8_t addr) {
    pinMode(sck, OUTPUT);
    digitalWrite(sck, LOW);
    pinMode(mosi, OUTPUT);
    pinMode(miso, INPUT);
    pinMode(cs, OUTPUT);

    digitalWrite(cs, LOW);
    delayMicroseconds(5);

    for (int i = 7; i >= 0; i--) {  // address byte; bit 7 clear selects a read
      digitalWrite(mosi, ((addr & 0x7F) >> i) & 1);
      delayMicroseconds(3);
      digitalWrite(sck, HIGH);
      delayMicroseconds(3);
      digitalWrite(sck, LOW);
    }

    uint8_t in = 0;
    digitalWrite(mosi, LOW);
    for (int i = 7; i >= 0; i--) {
      delayMicroseconds(3);
      digitalWrite(sck, HIGH);
      in |= (uint8_t) (digitalRead(miso) ? 1 : 0) << i;
      delayMicroseconds(3);
      digitalWrite(sck, LOW);
    }

    digitalWrite(cs, HIGH);
    delayMicroseconds(5);
    return in;
  }

  uint8_t bitbang_read_reg_(uint8_t addr) {
    return this->bitbang_read_reg_on_(this->cs_pin_, this->sck_pin_, this->mosi_pin_,
                                      this->miso_pin_, addr);
  }

  // Drive a pin both ways and read the pad back. The bit-bang above assumes these pins
  // actually move; a pin held by something external, or damaged, fails silently and looks
  // exactly like a radio that will not answer.
  // arduino-esp32 configures OUTPUT as GPIO_MODE_INPUT_OUTPUT, so the pad reads back what it
  // is actually at rather than what we asked for -- which is the whole point here.
  void report_pin_drive_(const char *name, uint8_t pin) {
    pinMode(pin, OUTPUT);
    digitalWrite(pin, HIGH);
    delayMicroseconds(200);
    const bool hi = digitalRead(pin);
    digitalWrite(pin, LOW);
    delayMicroseconds(200);
    const bool lo = digitalRead(pin);
    const char *verdict = (hi && !lo)   ? "drives both ways"
                          : (!hi && !lo) ? "STUCK LOW -- held down externally"
                          : (hi && lo)   ? "STUCK HIGH -- held up externally"
                                         : "inverted -- not sane";
    ESP_LOGE(TAG, "  probe: %s (gpio %u) reads %d when driven high, %d when driven low -- %s",
             name, pin, hi, lo, verdict);
  }

  // Try every assignment of the four SPI signals across the four configured GPIOs and report
  // any that makes the radio answer. A harness re-terminated into a new enclosure can land a
  // wire on the wrong pad with every wire still passing a continuity test end to end, and the
  // result is indistinguishable from a dead module -- except that one permutation reads 0x23/0x24.
  void scan_pin_permutations_() {
    const uint8_t pins[4] = {this->cs_pin_, this->sck_pin_, this->mosi_pin_, this->miso_pin_};
    const char *names[4] = {"cs", "sck", "mosi", "miso"};
    bool found = false;

    for (int a = 0; a < 4; a++) {
      for (int b = 0; b < 4; b++) {
        if (b == a) continue;
        for (int c = 0; c < 4; c++) {
          if (c == a || c == b) continue;
          const int d = 6 - a - b - c;
          const uint8_t v =
              this->bitbang_read_reg_on_(pins[a], pins[b], pins[c], pins[d], SX1231_REG_VERSION);
          if (!is_sx1231_version(v)) continue;
          found = true;
          ESP_LOGE(TAG,
                   "  probe: RADIO ANSWERS 0x%02X with cs=%u sck=%u mosi=%u miso=%u "
                   "-- i.e. the wire on the %s pad is really %s, %s is %s, %s is %s, %s is %s",
                   v, pins[a], pins[b], pins[c], pins[d], names[a], "cs", names[b], "sck",
                   names[c], "mosi", names[d], "miso");
        }
      }
    }
    if (!found)
      ESP_LOGE(TAG, "  probe: no permutation of the four SPI pins gets an answer");
  }

  // Runs only on the init-failure path, where the component is about to be marked failed
  // anyway -- so it is free to reconfigure the pins. The caller hands the SPI bus back
  // afterwards (see restore_spi_bus_()), because another device may share it.
  // The probe turns SCK/MOSI/MISO into plain GPIOs, and arduino-esp32 stops the SPI
  // peripheral when its pins are taken away -- but SPIClass still believes the bus is up, so
  // the next transfer spins forever on a clock-gated peripheral. On v2 the SD card shares this
  // bus: a missing radio turned into a task-watchdog boot loop inside SD.begin(). Restart the
  // bus on our pins and park the radio's CS high so the module stays off MISO.
  void restore_spi_bus_() {
    SPI.end();
    SPI.begin(this->sck_pin_, this->miso_pin_, this->mosi_pin_, -1);
    pinMode(this->cs_pin_, OUTPUT);
    digitalWrite(this->cs_pin_, HIGH);
  }

  void probe_bus_() {
    // 1. The reset wire. Releasing the pin for a moment reads the wire rather than the
    //    ESP32: the Adafruit breakout carries a pull-up on RST to the radio's own 3V3 rail,
    //    so HIGH means the wire really does land on a powered RST net, and LOW means it is
    //    open or grounded. Reset is asserted for the length of the read and then driven back
    //    low, which is the same pulse setup() already performs.
    if (this->reset_pin_ >= 0) {
      pinMode(this->reset_pin_, INPUT);
      delayMicroseconds(500);
      const bool floats_high = digitalRead(this->reset_pin_);
      pinMode(this->reset_pin_, OUTPUT);
      digitalWrite(this->reset_pin_, LOW);
      delay(10);
      ESP_LOGE(TAG, "  probe: reset pin %d released reads %s -- %s", this->reset_pin_,
               floats_high ? "HIGH" : "LOW",
               floats_high ? "wire lands on a pulled-up RST net (rail is up)"
                           : "RST is open or tied to ground");
    } else {
      ESP_LOGE(TAG, "  probe: no reset pin configured");
    }

    // 2. MISO. With CS high a healthy radio tri-states MISO, so the internal pull decides the
    //    level and a line that refuses to follow it is shorted. This is the test a meter
    //    cannot do in circuit, because the module's ESD structures read low either way.
    digitalWrite(this->cs_pin_, HIGH);
    pinMode(this->miso_pin_, INPUT_PULLUP);
    delayMicroseconds(500);
    const bool miso_pu = digitalRead(this->miso_pin_);
    pinMode(this->miso_pin_, INPUT_PULLDOWN);
    delayMicroseconds(500);
    const bool miso_pd = digitalRead(this->miso_pin_);
    const char *miso_verdict = (miso_pu && !miso_pd) ? "follows the pull -- free, not shorted"
                               : (!miso_pu && !miso_pd)
                                   ? "STUCK LOW -- shorted to ground"
                                   : (miso_pu && miso_pd) ? "STUCK HIGH -- shorted to 3V3"
                                                          : "inverted -- wiring is not sane";
    ESP_LOGE(TAG, "  probe: miso pullup=%d pulldown=%d -- %s", miso_pu, miso_pd, miso_verdict);

    // 3. DIO0. The radio drives this pin whenever it has power and is out of reset, so unlike
    //    MISO -- legitimately tri-stated while CS is high -- it reports on the module's own
    //    3V3 rail. Following the internal pull means nothing is driving it, which separates a
    //    module that is unpowered (a dead regulator behind a healthy Vin) from one that is
    //    powered but not answering (a dead chip).
    pinMode(this->irq_pin_, INPUT_PULLUP);
    delayMicroseconds(500);
    const bool dio0_pu = digitalRead(this->irq_pin_);
    pinMode(this->irq_pin_, INPUT_PULLDOWN);
    delayMicroseconds(500);
    const bool dio0_pd = digitalRead(this->irq_pin_);
    ESP_LOGE(TAG, "  probe: dio0 pullup=%d pulldown=%d -- %s", dio0_pu, dio0_pd,
             (dio0_pu != dio0_pd)
                 ? "FLOATING -- nothing driving it; the module is unpowered or dead"
                 : "driven by the radio -- it has a live rail and is out of reset");

    // 4. The same register the hardware bus just failed to read, read again without the SPI
    //    peripheral. Twice, so a one-off glitch does not get mistaken for an answer.
    const uint8_t bb_version = this->bitbang_read_reg_(SX1231_REG_VERSION);
    const uint8_t bb_version2 = this->bitbang_read_reg_(SX1231_REG_VERSION);
    const uint8_t bb_opmode = this->bitbang_read_reg_(SX1231_REG_OPMODE);
    ESP_LOGE(TAG, "  probe: bit-banged REG_VERSION=0x%02X/0x%02X OPMODE=0x%02X", bb_version,
             bb_version2, bb_opmode);
    if (is_sx1231_version(bb_version)) {
      ESP_LOGE(TAG, "  probe: the radio ANSWERS when the pins are bit-banged -- the wiring and "
                    "the module are fine, and the SPI peripheral is not driving these pins");
      return;
    }
    ESP_LOGE(TAG, "  probe: no answer on the bit-banged bus either");

    // 5. Everything above still assumes these three pins move and land where we think. Prove
    //    the first, then brute-force the second.
    this->report_pin_drive_("cs", this->cs_pin_);
    this->report_pin_drive_("sck", this->sck_pin_);
    this->report_pin_drive_("mosi", this->mosi_pin_);
    this->scan_pin_permutations_();
  }

  enum class RadioStart : uint8_t { OK, INIT_FAILED, NOT_ANSWERING };

  // Brings the radio up from whatever state it is in: hardware reset, initialize(), power and
  // encryption. setup() runs it once at boot and recover_radio_() runs it again on a radio
  // that has gone deaf. The caller handles failure: setup() diagnoses and gives up,
  // recover_radio_() tries again later.
  RadioStart start_radio_() {
    // Optional hardware reset, per SX1231H: hold RESET high >=100 us, release, wait 5 ms before
    // any SPI access. RESET is active HIGH, so the pin idles LOW afterwards. The reset clears
    // every register, the FIFO and the IRQ flags, which is what a wedged receiver needs:
    // initialize() alone rewrites the configuration but cannot be trusted to clear a stuck
    // PayloadReady.
    if (this->reset_pin_ >= 0) {
      pinMode(this->reset_pin_, OUTPUT);
      digitalWrite(this->reset_pin_, HIGH);
      delayMicroseconds(200);
      digitalWrite(this->reset_pin_, LOW);
      delay(10);
    }

    if (!this->radio_.initialize(this->frequency_, this->node_id_, this->network_id_)) {
      return RadioStart::INIT_FAILED;
    }
    if (this->is_rfm69hw_) {
      this->radio_.setHighPower(true);
    }
    // initialize() can pass on a disconnected MISO: a floating line capacitively echoes the
    // byte just clocked out on MOSI, so its 0xAA/0x55 sync-value readbacks "succeed" without
    // the radio taking part. REG_VERSION is a constant the chip alone can produce, so check it
    // before believing the radio is there.
    if (!is_sx1231_version(this->radio_.readReg(SX1231_REG_VERSION))) {
      return RadioStart::NOT_ANSWERING;
    }
    this->radio_.encrypt(this->encryption_key_.c_str());
    return RadioStart::OK;
  }

  // Radio self-recovery. On 2026-12-18 the gateway stayed online (WiFi up, uptime ticking)
  // but received nothing for 3.7 h while the node kept transmitting; only a gateway restart
  // brought it back. The likely mechanism is in the RFM69 library: a packet is only read when
  // the DIO0 rising-edge interrupt has set _haveData, and with AutoRxRestart off a missed edge
  // leaves PayloadReady (and so DIO0) high forever -- no new edge, no new packet. Whatever the
  // cause, a restart cured it, so this does the radio half of a restart: after radio_recovery_timeout_ms_ of silence, reset the module, run
  // initialize() again (which re-attaches the interrupt) and go back to listening.
  //
  // A node that is really down also produces silence, so this fires every timeout for as long
  // as the node stays quiet. That costs about 20 ms of deafness each time, which is cheap
  // against a gateway that never hears the node again. It never marks the component failed:
  // a radio that will not come back is retried at the next timeout.
  void recover_radio_() {
    const uint32_t now = millis();
    this->last_radio_recovery_ms_ = now;
    // Non-blocking, like loop()'s take. The OTA flags are checked by the caller, so nothing
    // should hold this, but if something does, try again next timeout rather than stall.
    if (xSemaphoreTake(this->radio_mutex_, 0) != pdTRUE) {
      return;
    }
    // What the radio looked like when it went deaf, for the next time someone reads the log.
    // PAYLOADREADY set with DIO0 high is the stuck-interrupt case described above.
    const uint8_t opmode = this->radio_.readReg(SX1231_REG_OPMODE);
    const uint8_t irqflags1 = this->radio_.readReg(SX1231_REG_IRQFLAGS1);
    const uint8_t irqflags2 = this->radio_.readReg(SX1231_REG_IRQFLAGS2);
    const int dio0 = digitalRead(this->irq_pin_);
    ESP_LOGW(TAG,
             "No packet for %us -- resetting the radio. OPMODE=0x%02X IRQFLAGS1=0x%02X "
             "IRQFLAGS2=0x%02X (PAYLOADREADY=%s) DIO0=%d",
             (unsigned) ((now - this->last_packet_ms_) / 1000), opmode, irqflags1, irqflags2,
             (irqflags2 & SX1231_IRQFLAGS2_PAYLOADREADY) ? "set" : "clear", dio0);
    // initialize() attaches the interrupt again; detach first so the re-attach starts clean.
    detachInterrupt(digitalPinToInterrupt(this->irq_pin_));
    const RadioStart started = this->start_radio_();
    xSemaphoreGive(this->radio_mutex_);

    this->radio_recoveries_++;
    this->recovered_since_packet_ = true;
    if (this->radio_recoveries_sensor_ != nullptr) {
      this->radio_recoveries_sensor_->publish_state(this->radio_recoveries_);
    }
    if (started == RadioStart::OK) {
      this->status_clear_warning();
      ESP_LOGW(TAG, "Radio reset and listening again (recovery %u since boot)",
               (unsigned) this->radio_recoveries_);
    } else {
      // Shows on the device page until a later reset works. The component is never marked
      // failed here: that would stop loop(), and with it every retry.
      this->status_set_warning();
      ESP_LOGE(TAG, "Radio did not come back after reset (%s); trying again in %us",
               started == RadioStart::INIT_FAILED ? "initialize() failed" : "REG_VERSION wrong",
               (unsigned) (this->radio_recovery_timeout_ms_ / 1000));
    }
  }

  void setup() override {
    this->radio_mutex_ = xSemaphoreCreateMutex();
    if (this->radio_mutex_ == nullptr) {
      ESP_LOGE(TAG, "Could not create radio mutex");
      this->mark_failed();
      return;
    }

    this->status_mutex_ = xSemaphoreCreateMutex();
    if (this->status_mutex_ == nullptr) {
      ESP_LOGE(TAG, "Could not create status mutex");
      this->mark_failed();
      return;
    }

    // Claim the SPI bus on our pins before RFM69::initialize() runs. That function calls
    // SPI.begin() with no arguments, which would bind the XIAO's default pins — and on the
    // ESP32-C3 those (GPIO8 SCK / GPIO9 MISO) are boot straps the radio must stay off of.
    // arduino-esp32's SPIClass::begin() returns early once the bus is started, so whoever
    // calls it first wins; going first here makes the remap stick without patching the library.
    // Pass -1 for SS rather than cs_pin: handing CS to the SPI peripheral makes it a hardware
    // chip select, but RFM69 drives CS manually with digitalWrite(). Letting both manage it
    // logs "IO N is not set as GPIO" at boot and leaves CS in the peripheral's hands.
    SPI.begin(this->sck_pin_, this->miso_pin_, this->mosi_pin_, -1);
    pinMode(this->cs_pin_, OUTPUT);
    digitalWrite(this->cs_pin_, HIGH);

    const RadioStart started = this->start_radio_();
    if (started == RadioStart::INIT_FAILED) {
      // initialize() has four distinct `return false` paths (unusable IRQ pin, two sync-value
      // readback timeouts, ModeReady timeout) and ESPHome surfaces them all as the same bare
      // "marked FAILED: unspecified". These three registers say which one tripped:
      //   REG_VERSION 0x00/0xFF -> radio never answered. Suspect MISO first (an open MISO
      //                            reads as 0xFF/0x00 crosstalk), then power, wiring, or
      //                            RST held high (RESET is active HIGH -- never tie to 3V3)
      //   REG_VERSION 0x23/0x24 -> SPI is fine. If OPMODE reads 0x00 (sleep) and MODEREADY
      //                            stays clear, the radio's oscillator never started and it
      //                            is stuck in sleep -- a dead module, not a config problem.
      const uint8_t version = this->radio_.readReg(SX1231_REG_VERSION);
      const uint8_t opmode = this->radio_.readReg(SX1231_REG_OPMODE);
      const uint8_t irqflags1 = this->radio_.readReg(SX1231_REG_IRQFLAGS1);
      ESP_LOGE(TAG,
               "RFM69 init failed: REG_VERSION=0x%02X (expected 0x23/0x24) OPMODE=0x%02X "
               "IRQFLAGS1=0x%02X (MODEREADY=%s)",
               version, opmode, irqflags1,
               (irqflags1 & SX1231_IRQFLAGS1_MODEREADY) ? "set" : "clear");
      ESP_LOGE(TAG, "  pins cs=%u sck=%u miso=%u mosi=%u irq=%u reset=%d", this->cs_pin_,
               this->sck_pin_, this->miso_pin_, this->mosi_pin_, this->irq_pin_,
               this->reset_pin_);
      this->probe_bus_();
      this->restore_spi_bus_();
      this->mark_failed();
      return;
    }
    if (started == RadioStart::NOT_ANSWERING) {
      ESP_LOGE(TAG,
               "RFM69 reported ready but REG_VERSION=0x%02X (expected 0x23/0x24) -- the radio is "
               "not really answering. Check the MISO connection first.",
               this->radio_.readReg(SX1231_REG_VERSION));
      this->mark_failed();
      return;
    }

    // Start the liveness window at boot so a node that never transmits still resolves to
    // offline after one timeout, rather than sitting unknown forever.
    this->last_packet_ms_ = millis();
    this->last_radio_recovery_ms_ = this->last_packet_ms_;
    if (this->radio_recoveries_sensor_ != nullptr) {
      this->radio_recoveries_sensor_->publish_state(0);
    }
    ESP_LOGI(TAG, "RFM69 ready on band %u, listening for creek node packets", this->frequency_);
    this->set_ota_status_(OtaState::IDLE, 0, "");
  }

  void loop() override {
    this->publish_ota_status_();
    // The fetch task signals completion by flipping ota_fetch_done_ and exits right after --
    // exchange() both reads and clears it atomically, so this only fires once, and its acquire
    // order is what makes reading ota_image_/ota_image_len_/ota_fetch_ok_ below safe without a
    // mutex: the fetch task's writes to all three happen-before its release store to this flag
    // (see run_ota_fetch()), so this acquire-load happens-after them too.
    if (this->ota_fetch_done_.exchange(false, std::memory_order_acquire)) {
      if (this->ota_fetch_ok_) {
        this->ota_armed_ = true;
        this->ota_deadline_ms_ = millis() + OTA_ARM_TIMEOUT_MS;
        this->set_ota_status_(OtaState::ARMED, 0, "");
        ESP_LOGI(TAG, "OTA armed; waiting for the node's next report");
      }
      // On failure fetch_hex_() has already published FAILED with a specific reason -- nothing
      // more to do here.
    }
    // Non-blocking on purpose. During an OTA push the transfer task holds this mutex for the
    // whole transfer; a blocking take here would stall the main task for that entire time and
    // defeat the reason the transfer runs on its own task at all. Skipping a few iterations of
    // RSSI sampling costs nothing -- the node is blocked inside CheckForWirelessHEX() then and
    // is not transmitting telemetry anyway.
    //
    // ota_active_ is checked before the mutex, not instead of it. Between loop() releasing the
    // mutex after the handshake and the task taking it, a loop iteration could otherwise win the
    // try-take and call receiveDone(), consuming the node's reply out from under the task.
    if (!this->ota_active_ && xSemaphoreTake(this->radio_mutex_, 0) == pdTRUE) {
      this->sample_rssi_peak_();
      if (this->radio_.receiveDone()) {
        this->handle_packet_();
        // The sender of the telemetry IS the node to flash, so capture SENDERID and transmit
        // back to that. node_id_ is NOT the node's address -- it is the gateway's own, handed
        // to radio_.initialize() as _address (gateway.base.yaml: `rfm69_node_id: "2"  # gateway
        // ID`). The creek node is NODEID 1 and sends to GATEWAYID 2, so `SENDERID == node_id_`
        // would be 1 == 2 and never fire, and transmitting to node_id_ would address the
        // gateway itself -- the node drops anything whose TARGETID is not its own _address.
        // Capturing the remote id off the triggering packet is what RFM69_OTA itself does
        // (`uint16_t remoteID = radio.SENDERID;` in CheckForWirelessHEX/HandleSerialHEXData).
        if (this->ota_armed_ && this->radio_.SENDERID != this->node_id_) {
          this->ota_peer_id_ = this->radio_.SENDERID;
          this->try_start_transfer_();
        }
      }
      xSemaphoreGive(this->radio_mutex_);
    }
    if (millis() - this->last_packet_ms_ > this->node_timeout_ms_) {
      this->publish_node_status_(false);
    }
    // Never during an OTA: the fetch is followed by an armed window and a transfer that both
    // need the radio exactly as it is, and the node is silent for the whole transfer anyway.
    // last_packet_ms_ is left alone, so the node stays offline until a packet really arrives.
    if (this->radio_recovery_timeout_ms_ > 0 && !this->ota_fetching_ && !this->ota_armed_ &&
        !this->ota_active_ && millis() - this->last_packet_ms_ > this->radio_recovery_timeout_ms_ &&
        millis() - this->last_radio_recovery_ms_ > this->radio_recovery_timeout_ms_) {
      this->recover_radio_();
    }
    if (this->ota_armed_ && (int32_t)(millis() - this->ota_deadline_ms_) > 0) {
      this->ota_armed_ = false;
      this->free_ota_image_();
      ESP_LOGW(TAG, "OTA arm window expired without a handshake");
      this->set_ota_status_(OtaState::FAILED, 0, "timeout, node did not respond");
    }
  }

  float get_setup_priority() const override { return setup_priority::LATE; }

  // Public: called from a button.template on_press lambda in gateway.base.yaml.
  // `diagnostic` picks the armed radar-rail build instead of the normal one. Both are built
  // by CI from the same commit and attached to the same release, so this is a choice between
  // two images that already exist, not a request to produce one.
  void start_ota_push(bool diagnostic = false) {
    // All three flags, not just ota_armed_/ota_active_. try_start_transfer_() clears ota_armed_
    // *before* it spawns the transfer task, so for the whole multi-minute transfer ota_armed_ is
    // false while the task is streaming ota_image_ over the radio; ota_fetching_ is false by
    // then too, but true for the whole fetch that precedes it. A second press slipping into any
    // of these three windows would re-enter fetch_hex_() and reassign ota_image_/ota_image_len_
    // out from under whichever task is still reading them, with no lock protecting either field
    // -- a data race on top of leaking whatever buffer that task was still using. The three
    // flags together span every window from the first press to the transfer's end.
    if (this->ota_fetching_ || this->ota_armed_ || this->ota_active_) {
      ESP_LOGW(TAG, "OTA push already in progress, ignoring");
      return;
    }
    // Resolve the URL here, on the main task, and hand it to the fetch task through a member
    // rather than re-deciding inside fetch_hex_(). The guard above guarantees no other push is
    // in flight, so there is exactly one writer and the value cannot change under the task.
    //
    // An unset diagnostic URL falls back to the normal image rather than fetching an empty
    // string. The fallback is the safe direction: the worst case is a diagnostic press that
    // quietly reinstalls the ordinary firmware, which is the state the node should be in
    // anyway -- as against bricking the push on a config key nobody set.
    if (diagnostic && !this->ota_diag_hex_url_.empty()) {
      this->ota_fetch_url_ = this->ota_diag_hex_url_;
    } else {
      if (diagnostic) {
        ESP_LOGW(TAG, "no diagnostic image configured; pushing the normal firmware");
      }
      this->ota_fetch_url_ = this->ota_hex_url_;
    }
    ESP_LOGI(TAG, "OTA push requested (%s), fetching %s", diagnostic ? "diagnostic" : "normal",
             this->ota_fetch_url_.c_str());
    this->set_ota_status_(OtaState::FETCHING, 0, "");
    this->publish_ota_status_();  // make "fetching" visible before the fetch task starts
    // ota_fetching_ has to be set before the task exists, same reasoning as ota_active_ in
    // try_start_transfer_() below: the task never sets it itself, so a failed xTaskCreate() has
    // to roll it back by hand or every future press would find it already "in progress" forever.
    this->ota_fetching_ = true;
    // 12 KB, larger than the transfer task's 8 KB (try_start_transfer_() below): this task's
    // call chain goes through a full TLS handshake (WiFiClientSecure/mbedTLS), which is more
    // stack-hungry than the transfer task's plain RFM69 SPI/radio calls. Not bench-verified
    // against a worst-case handshake, just sized with margin above the transfer task's figure.
    if (xTaskCreate(ota_fetch_task_trampoline, "rfm69_ota_fetch", 12288, this, 1, nullptr) !=
        pdPASS) {
      ESP_LOGE(TAG, "Could not create the OTA fetch task; aborting the push");
      this->ota_fetching_ = false;
      this->set_ota_status_(OtaState::FAILED, 0, "no memory for fetch task");
    }
  }

  // Runs on its own task -- see fetch_hex_() for why. Mirrors run_ota_transfer()'s shape: do the
  // work, then hand the outcome back to the main task rather than touching any ESPHome object or
  // the main-task-only ota_armed_/ota_deadline_ms_ from here.
  void run_ota_fetch() {
    const bool ok = this->fetch_hex_();
    this->ota_fetch_ok_ = ok;
    this->ota_fetching_ = false;
    // Release order: everything fetch_hex_() wrote (ota_image_/ota_image_len_ on success, or the
    // FAILED status via set_ota_status_() on failure) must be visible to loop() before it can
    // observe ota_fetch_done_ true. See loop()'s exchange() for the acquire side of this edge.
    this->ota_fetch_done_.store(true, std::memory_order_release);
  }

  // Runs on its own task. Holds the radio for the whole transfer so the main loop keeps
  // servicing WiFi, the API and the watchdog.
  void run_ota_transfer() {
    xSemaphoreTake(this->radio_mutex_, portMAX_DELAY);
    const bool ok = this->transfer_image_();
    this->radio_.receiveDone();  // re-arm RX on the base channel
    xSemaphoreGive(this->radio_mutex_);

    // The image is only needed for the duration of the transfer, on both outcomes -- free it
    // here rather than duplicating this call at every return point inside transfer_image_().
    this->free_ota_image_();

    // Success only. The failure case is deliberately silent here: every path on which
    // transfer_image_() returns false has already set FAILED with a reason that says which
    // failure it was, and a generic "transfer error" here would overwrite all of them. The
    // status sensor exists so someone can tell "this image can never be pushed by this
    // protocol" from "the radio timed out, try again" without opening the logs.
    if (ok) {
      ESP_LOGI(TAG, "OTA transfer complete; node should reboot into the new image");
      this->set_ota_status_(OtaState::DONE, 100, "");
    }
    this->ota_active_ = false;
  }

 protected:
  // The RFM69's RSSI register only reflects a packet while that packet is physically on the air.
  // The library samples it at PAYLOADREADY -- after reception has finished and the receiver is
  // already listening to an empty channel -- and because the init table runs DAGC continuously
  // in RX (REG_TESTDAGC = RF_DAGC_IMPROVED_LOWBETA0), the register has tracked back down to the
  // noise floor by then. That produced a flat -95..-103 dBm whether the radios were touching on
  // a bench or two floors apart, a span over which real path loss differs by 30-50 dB.
  //
  // A ~50-byte report occupies the air for roughly 8 ms at 55555 bps, so polling from loop() and
  // keeping the strongest reading from the last RSSI_PEAK_WINDOW_MS catches the packet itself.
  // Continuous DAGC is also why no RSSI_START trigger is needed here (see RFM69::readRSSI) --
  // this is a plain register read that never writes to the radio and never touches the FIFO, so
  // unlike a trigger-and-wait it cannot stall the CPU or disturb a reception in progress.
  void sample_rssi_peak_() {
    // A reading is only meaningful while the receiver is actually running; between a completed
    // receive and the next receiveBegin() the radio sits in standby.
    if (RFM69::_mode != RF69_MODE_RX) {
      return;
    }
    const int16_t rssi = this->radio_.readRSSI();
    const uint32_t now = millis();
    if (now - this->rssi_peak_ms_ > RSSI_PEAK_WINDOW_MS || rssi > this->rssi_peak_) {
      this->rssi_peak_ = rssi;
      this->rssi_peak_ms_ = now;
    }

    // Quietest reading of the interval: the ambient noise floor. Logged next to the last
    // packet's value because the comparison is what makes either number interpretable --
    // a packet only a dB or two above the floor means the poll never landed inside one
    // (or the signal really is that weak), whereas a clear gap means the peak is real.
    if (rssi < this->rssi_floor_) {
      this->rssi_floor_ = rssi;
    }
    if (now - this->rssi_floor_ms_ > RSSI_FLOOR_LOG_INTERVAL_MS) {
      ESP_LOGI(TAG, "RSSI: noise floor %d dBm, last packet %d dBm", this->rssi_floor_,
               this->rssi_last_packet_);
      this->rssi_floor_ = 0;  // 0 dBm is above any real reading, so the min-hold restarts
      this->rssi_floor_ms_ = now;
    }
  }

  void handle_packet_() {
    const int16_t rssi = this->rssi_peak_;
    this->rssi_last_packet_ = rssi;
    const uint8_t sender_id = this->radio_.SENDERID;

    // Copy the payload before ACKing — the RFM69 library reuses its receive buffer.
    uint8_t len = this->radio_.DATALEN;
    if (len > RF69_MAX_DATA_LEN) {
      len = RF69_MAX_DATA_LEN;
    }
    char payload[RF69_MAX_DATA_LEN + 1];
    memcpy(payload, (const void *) this->radio_.DATA, len);
    payload[len] = '\0';

    if (this->radio_.ACKRequested()) {
      this->radio_.sendACK();
    }

    ESP_LOGD(TAG, "RX [%u] RSSI=%d : %s", sender_id, rssi, payload);

    this->last_packet_ms_ = millis();
    if (this->recovered_since_packet_) {
      // The first packet since a radio reset. One that arrives within a report or two of the
      // reset says the gateway was the deaf one; one that arrives hours later says the node
      // was down and the resets in between changed nothing.
      ESP_LOGW(TAG, "Node heard again %us after radio recovery %u",
               (unsigned) ((this->last_packet_ms_ - this->last_radio_recovery_ms_) / 1000),
               (unsigned) this->radio_recoveries_);
      this->recovered_since_packet_ = false;
    }
    this->publish_node_status_(true);
    if (this->rssi_sensor_ != nullptr) {
      this->rssi_sensor_->publish_state(rssi);
    }

    // Counts packets, because the node's own telemetry cannot be counted downstream. Every
    // wake costs the same energy whatever it reports, so "how many wakes in this window" is
    // half the average-current calculation (docs/node-hardware.md, "Measuring average draw
    // without a shunt") -- but HA's recorder only writes a row when a state CHANGES, and the
    // node's 10-bit battery ADC quantises to 6.45 mV, so consecutive reports routinely carry
    // an identical voltage and collapse into one row. Counting battery rows undercounts wakes
    // by ~60 %, and the undercount tracks how fast the pack happens to be moving, which is
    // correlated with the very thing being measured. A monotonic counter cannot dedup: it
    // changes on every packet by construction.
    //
    // This counts packets RECEIVED, not transmitted -- an RF loss is a wake the node paid for
    // and this never sees, so it is a lower bound on wakes. Compare it against the elapsed
    // time and the cadence implied by Node Fast Sampling below to get the loss rate. Making
    // it exact needs a cycle counter in the payload, which is a node change; see the packet
    // budget note in moteino_creek_node/src/main.cpp before adding a key.
    this->packet_count_++;
    if (this->packet_count_sensor_ != nullptr) {
      this->packet_count_sensor_->publish_state(this->packet_count_);
    }

    const bool parsed = json::parse_json(std::string(payload), [this](JsonObject root) -> bool {
      // Two payload dialects. Since 2026-09-30 the node sends single-letter keys, which is
      // what made room for the r/n/i diagnostics inside the 61-byte frame; before that it
      // sent distance_mm/battery_mv/fast/diag. The gateway is flashed over WiFi and the node
      // over the radio, so for a while after either update the other side is still on the
      // old form -- decode both, keyed off `v`, which the compact form always carries and
      // the long form never does. Battery is the discriminator rather than distance because
      // distance is legitimately null on a failed read.
      const bool compact = !root["v"].isNull();
      auto distance = compact ? root["d"] : root["distance_mm"];
      auto battery = compact ? root["v"] : root["battery_mv"];
      auto fast = compact ? root["f"] : root["fast"];
      auto diag = compact ? root["g"] : root["diag"];

      // The node sends a null distance when its Modbus read fails. Publish NAN for that
      // so the reading shows as unknown in HA instead of a plausible-looking zero.
      if (this->distance_sensor_ != nullptr) {
        this->distance_sensor_->publish_state(distance.isNull() ? NAN : distance.as<float>());
      }

      // A packet that arrived carrying no reading is the radar's problem, not the radio's --
      // the link plainly works, or this packet would not be here. That distinction is the
      // whole point of flagging it separately from the link going quiet.
      //
      // EXCEPT during a diagnostic hold, where a null distance is the firmware doing exactly
      // what it was told (open question #17). Counting those would raise a radar fault every
      // time the diagnostic ran, which is both wrong and the kind of false alarm that teaches
      // people to ignore the real one.
      const bool held = !diag.isNull() && diag.as<int>() != 0;
      if (!held) {
        if (distance.isNull()) {
          if (this->radar_failures_ < 255) this->radar_failures_++;
        } else {
          this->radar_failures_ = 0;
        }
        if (this->radar_failures_sensor_ != nullptr) {
          this->radar_failures_sensor_->publish_state(this->radar_failures_);
        }
        if (this->radar_fault_sensor_ != nullptr) {
          this->radar_fault_sensor_->publish_state(
              this->radar_failures_ >= RADAR_FAULT_CONSECUTIVE);
        }
      }
      if (this->battery_sensor_ != nullptr) {
        this->battery_sensor_->publish_state(battery.isNull() ? NAN : battery.as<float>());
      }
      // The node has put `fast` on the wire since adaptive crest sampling landed, and the
      // gateway has ignored it until now -- main.cpp said surfacing it later would be a
      // gateway-only change, and this is that change. It matters for power because the two
      // cadences are not the same wake: fast mode shortens the post-TX OTA listen window
      // (OTA_LISTEN_FAST_MS 300 ms vs OTA_LISTEN_MS 1500 ms), so a fast wake costs less than
      // a normal one while arriving 12x more often. Without this flag a raised packet rate is
      // ambiguous -- it could be a rise, or it could be the gateway having been offline.
      // Whether the node deliberately held the radar rail off for this cycle (open question
      // #17). It matters because a held cycle and a failed Modbus read both publish a null
      // distance, and nothing else distinguishes them -- which made "did the diagnostic
      // window actually run?" a question only a recorder query could answer. It was asked
      // twice, and both times the honest answer turned out to be no, after the unchanged
      // battery slope had already been read as a confirmed diagnosis. This entity is that
      // question, answered on the dashboard.
      if (this->diag_active_sensor_ != nullptr) {
        this->diag_active_sensor_->publish_state(held);
      }
      if (this->fast_mode_sensor_ != nullptr) {
        // Absent (an older node build) is not the same as false, but a binary_sensor has no
        // unknown to publish into, and "not fast" is the safe reading: it attributes the
        // cheaper wake cost to a node that may be doing the more expensive one, so a power
        // figure derived from it errs low rather than flattering the budget.
        this->fast_mode_sensor_->publish_state(!fast.isNull() && fast.as<int>() != 0);
      }

      // The outage diagnostics (moteino_creek_node/src/main.cpp, "Diagnostics on the wire").
      // Only the compact form carries them; a long-form packet leaves the entities alone
      // rather than publishing a made-up zero.
      //   r  PM->RCAUSE, one bit set: which reset brought the node up.
      //   n  cycles since boot. Published raw; a drop is a reset and HA's history shows it.
      //   i  radio init attempts that failed since the node's previous transmit.
      auto reset = root["r"];
      if (this->reset_cause_sensor_ != nullptr && !reset.isNull()) {
        const unsigned cause = reset.as<unsigned>();
        const char *text = (cause & 0x40) ? "software"          // SYST: NVIC_SystemReset, the OTA reboot
                         : (cause & 0x20) ? "watchdog"          // WDT
                         : (cause & 0x10) ? "external"          // EXT: the reset button
                         : (cause & 0x04) ? "brown-out 3.3 V"   // BOD33
                         : (cause & 0x02) ? "brown-out 1.2 V"   // BOD12
                         : (cause & 0x01) ? "power-on"          // POR
                                          : "unknown";
        if (this->reset_cause_sensor_->state != text) {
          this->reset_cause_sensor_->publish_state(text);
        }
      }
      auto cycle = root["n"];
      if (this->cycle_sensor_ != nullptr && !cycle.isNull()) {
        this->cycle_sensor_->publish_state(cycle.as<float>());
      }
      auto init_failures = root["i"];
      if (this->radio_init_failures_sensor_ != nullptr && !init_failures.isNull()) {
        this->radio_init_failures_sensor_->publish_state(init_failures.as<float>());
      }
      return true;
    });

    if (!parsed) {
      ESP_LOGW(TAG, "Could not parse packet from node %u: %s", sender_id, payload);
    }
#ifdef USE_RFM69_PACKET_HOOK
    this->packet_callback_.call(payload, rssi);
#endif
  }

  // BinarySensor::publish_state() forwards every call, so track transitions here rather than
  // republishing "offline" on each loop iteration once the node goes quiet. The transition is
  // tracked even without a node_status sensor, because clearing the measurements hangs off
  // it too and must not depend on that entity being configured.
  void publish_node_status_(bool online) {
    if (this->node_status_known_ && this->node_online_ == online) {
      return;
    }
    this->node_online_ = online;
    this->node_status_known_ = true;
    if (this->node_status_sensor_ != nullptr) {
      this->node_status_sensor_->publish_state(online);
    }
    if (!online) {
      this->clear_measurements_();
    }
  }

  // Blanks everything the node *measures* once it is declared offline. Left alone, each of
  // these sensors holds the last packet's value indefinitely, and in a time series a held
  // value is indistinguishable from a real one: a day-long outage drew as a perfectly level
  // creek and a perfectly steady battery, and a level stage differences to a rate of rise of
  // zero -- the most reassuring reading there is, at the moment nothing is known. NaN shows
  // as unknown in HA, which the recorder stores and the history graph draws as a gap, and
  // which long-term statistics leave out rather than averaging a frozen value into.
  //
  // Unknown, not unavailable: the gateway is up and answering, it just has no current
  // reading. Unavailable stays reserved for the gateway itself dropping off the API.
  //
  // Distance is what clears stage and depth: they are derived from it in gateway.base.yaml's
  // on_value lambda, which passes NaN through. The next packet republishes real values.
  //
  // Counters and the last-known node state (packet count, cycle, reset cause, radio init
  // failures, radar failures and fault, fast mode, diagnostic hold) are deliberately kept.
  // They describe the node as it was last heard, which is what you want on the way out to
  // fix it -- and the packet counter must keep its last_updated, because HA and the add-on
  // date the outage from it (creek_telemetry_stale, FeatureBuilder._node_online).
  void clear_measurements_() {
    // RSSI describes a packet, and an offline node has no current packet: a dead link
    // otherwise still shows a healthy -72 dBm on the signal chart.
    if (this->rssi_sensor_ != nullptr) {
      this->rssi_sensor_->publish_state(NAN);
    }
    if (this->distance_sensor_ != nullptr) {
      this->distance_sensor_->publish_state(NAN);
    }
    if (this->battery_sensor_ != nullptr) {
      this->battery_sensor_->publish_state(NAN);
    }
  }

  // Callable from any task. Only ever touches the status fields under status_mutex_ -- never an
  // ESPHome object, because publishing from a non-main task is not safe.
  void set_ota_status_(OtaState state, uint8_t percent, const char *reason) {
    xSemaphoreTake(this->status_mutex_, portMAX_DELAY);
    this->ota_state_ = state;
    this->ota_percent_ = percent;
    if (reason != nullptr) {
      strncpy(this->ota_reason_, reason, sizeof(this->ota_reason_) - 1);
      this->ota_reason_[sizeof(this->ota_reason_) - 1] = '\0';
    }
    xSemaphoreGive(this->status_mutex_);
  }

  // Main task only. Publishes on change, so "transferring NN%" does not republish per record.
  void publish_ota_status_() {
    if (this->ota_status_sensor_ == nullptr || this->status_mutex_ == nullptr) {
      return;
    }
    OtaState state;
    uint8_t percent;
    char reason[sizeof(this->ota_reason_)];
    if (xSemaphoreTake(this->status_mutex_, 0) != pdTRUE) {
      return;
    }
    state = this->ota_state_;
    percent = this->ota_percent_;
    memcpy(reason, this->ota_reason_, sizeof(reason));
    xSemaphoreGive(this->status_mutex_);

    if (state == this->published_state_ && percent == this->published_percent_) {
      return;
    }
    this->published_state_ = state;
    this->published_percent_ = percent;

    char buf[80];
    switch (state) {
      case OtaState::IDLE: strcpy(buf, "idle"); break;
      case OtaState::FETCHING: strcpy(buf, "fetching"); break;
      case OtaState::ARMED: strcpy(buf, "armed, waiting for node"); break;
      case OtaState::HANDSHAKING: strcpy(buf, "handshaking"); break;
      case OtaState::TRANSFERRING: snprintf(buf, sizeof(buf), "transferring %u%%", percent); break;
      case OtaState::DONE: strcpy(buf, "done"); break;
      case OtaState::FAILED: snprintf(buf, sizeof(buf), "failed: %s", reason); break;
    }
    this->ota_status_sensor_->publish_state(buf);
  }

  // Called from every path that ends a push, armed or not, successful or not: a fetched image
  // has to be released exactly once between the successful fetch that allocated it and whichever
  // of arm-window expiry, a rejected handshake, a failed task spawn, or run_ota_transfer()'s
  // return brings the push to an end. Safe to call when nothing is held (idle is the common case).
  void free_ota_image_() {
    if (this->ota_image_ != nullptr) {
      free(this->ota_image_);
      this->ota_image_ = nullptr;
    }
    this->ota_image_len_ = 0;
  }

  // Runs on its own task (spawned by start_ota_push(), see run_ota_fetch()) -- it did not
  // always. The original design ran this inline on the main task on the theory that a ~150 KB
  // GET over local WiFi is only a couple of seconds and not worth a thread boundary. On real
  // hardware it is not that fast: http.GET() below does DNS + TCP connect + a full TLS
  // handshake with raw.githubusercontent.com as one blocking call with no yield point
  // HTTPClient exposes, and a live crash trace caught it taking long enough to starve loopTask's
  // ESP-IDF task watchdog (~4 s to the abort, against ESP-IDF's 5 s default) -- Core 0 stuck in
  // xQueueSemaphoreTake, then a hard reset, every single press. Newly created FreeRTOS tasks are
  // not subscribed to that watchdog by default (only loopTask is), which is exactly why
  // run_ota_transfer() already worked this way for the radio phase and why this phase needed
  // the same fix.
  //
  // The .hex file is ASCII text -- Intel HEX records, one per line -- but the node only ever
  // sees the binary payload underneath: ~45 KB against the ~124 KB of hex text. Decoding here,
  // as the response streams in, means only the ~45 KB ever has to be held anywhere, and it lands
  // in a plain heap buffer rather than a filesystem this target doesn't have room for. Everything
  // below through the data-byte append is the same per-record logic transfer_image_() used to
  // apply while walking the file; it moved here because decoding now happens once, during the
  // fetch, rather than being re-parsed record-by-record during the radio transfer.
  bool fetch_hex_() {
    WiFiClientSecure client;
    client.setInsecure();  // no cert pinning; the payload is validated per-record by the node
    HTTPClient http;
    if (!http.begin(client, this->ota_fetch_url_.c_str())) {
      this->set_ota_status_(OtaState::FAILED, 0, "bad url");
      return false;
    }
    http.setFollowRedirects(HTTPC_STRICT_FOLLOW_REDIRECTS);
    const int code = http.GET();
    if (code != HTTP_CODE_OK) {
      ESP_LOGE(TAG, "OTA fetch failed: HTTP %d", code);
      char reason[48];
      snprintf(reason, sizeof(reason), "fetch error http %d", code);
      this->set_ota_status_(OtaState::FAILED, 0, reason);
      http.end();
      return false;
    }

    // The decoded binary is always smaller than half the hex text -- every byte costs at least
    // two ASCII hex digits, plus per-line address/type/checksum/newline overhead -- so
    // getSize()/2 is a safe upper bound whenever the server reports a length. A chunked response
    // reports no length at all (getSize() < 0); OTA_IMAGE_MAX_BYTES is the fallback either way a
    // size could still exceed it.
    const int content_length = http.getSize();
    size_t buf_size = OTA_IMAGE_MAX_BYTES;
    if (content_length > 0) {
      buf_size = std::min((size_t) (content_length / 2), OTA_IMAGE_MAX_BYTES);
    }
    uint8_t *image = (uint8_t *) malloc(buf_size);
    if (image == nullptr) {
      ESP_LOGE(TAG, "OTA fetch: no memory for a %u-byte image buffer (free heap %u)",
               (unsigned) buf_size, (unsigned) ESP.getFreeHeap());
      this->set_ota_status_(OtaState::FAILED, 0, "no memory for image");
      http.end();
      return false;
    }

    NetworkClient &stream = http.getStream();
    size_t image_len = 0;
    // Total bytes consumed off the HTTP stream so far (each line's characters plus the '\n'
    // that ended the read) -- not the decoded byte count. This is what the completeness check
    // after the loop compares against content_length: an idle timeout that fires with this
    // short of what the server declared means the fetch was cut off, not finished.
    size_t raw_consumed = 0;
    bool ok = true;
    char line[128];
    uint32_t last_progress_ms = millis();
    while (millis() - last_progress_ms < OTA_FETCH_IDLE_TIMEOUT_MS) {
      const size_t n = stream.readBytesUntil('\n', line, sizeof(line) - 1);
      if (n == 0) {
        // No full line yet. If the stack has bytes buffered, more of the response is still
        // arriving -- reset the idle clock rather than let a single slow line trip the timeout.
        // If not, say nothing: the idle clock keeps running, and the loop condition above is
        // what ends it once OTA_FETCH_IDLE_TIMEOUT_MS of true silence has passed.
        if (stream.available() > 0) {
          last_progress_ms = millis();
        }
        continue;
      }
      last_progress_ms = millis();
      raw_consumed += n + 1;
      line[n] = '\0';

      // Strip a trailing \r (the file has CRLF line endings) and any trailing spaces.
      size_t trimmed = n;
      while (trimmed > 0 && (line[trimmed - 1] == '\r' || line[trimmed - 1] == ' ')) {
        line[--trimmed] = '\0';
      }
      if (trimmed < 11 || line[0] != ':') {
        continue;  // blank or malformed line
      }

      // Strip the Intel HEX ':' -- the protocol frames records without it.
      char *record = line + 1;
      const uint8_t record_len = (uint8_t) (trimmed - 1);

      // Filter on the record TYPE field (chars 6-7), not on data length alone. A real node
      // image ends with a type 03 start-address record carrying 4 bytes of entry point --
      // validateHEXData() happily returns 4 for it, so a length-only check would treat those
      // 4 bytes as if they were firmware. Types 02 and 04 are worse: they re-base the address
      // for everything after them, and this protocol writes strictly sequentially, so there is
      // no correct way to carry them -- abort rather than silently misplace the rest of the image.
      const uint8_t type = (uint8_t) (BYTEfromHEX(record[6], record[7]));
      if (type == 0x02 || type == 0x04) {
        ESP_LOGE(TAG, "Image uses extended addressing (record type %02X); cannot transfer", type);
        this->set_ota_status_(OtaState::FAILED, 0, "image uses extended addressing");
        ok = false;
        break;
      }
      if (type != 0x00) {
        continue;  // 01 EOF, 03/05 entry-point metadata: not firmware data
      }

      // Abort, never skip. Past the type filter above every remaining record is firmware data,
      // so each of validateHEXData()'s failure codes means the downloaded image is damaged: 255
      // for a non-hex character, 254 for a bad checksum, 253 for a length/header mismatch, and 0
      // for a record under the 12-char minimum -- and a genuine type-00 record always carries a
      // non-zero data length. Skipping a bad record and continuing would punch a silent hole in
      // the image, and nothing downstream would ever notice. This is the only integrity check
      // the image ever gets: the GET runs setInsecure(), so a corrupt or actively hostile
      // response is exactly what this is guarding against.
      //
      // The upper bound is send_buf[57]'s capacity in transfer_image_() (10-char worst-case
      // header + up to 47 data bytes fits comfortably below 57), not 253: validateHEXData() can
      // legitimately return up to 58 from a 127-char line, and this image arrives over that same
      // setInsecure() connection.
      const uint8_t data_len = validateHEXData(record, record_len);
      if (data_len == 0 || data_len > 47) {
        ESP_LOGE(TAG, "Bad data record: validateHEXData returned %u (want 1..47)", data_len);
        this->set_ota_status_(OtaState::FAILED, 0, "corrupt or oversized image record");
        ok = false;
        break;
      }

      // Bounds-check every append against the allocation before writing a single byte of it.
      // buf_size is only ever a safe *estimate* (Content-Length/2, or the hard cap when the
      // server didn't give one) -- a malicious or corrupt response can still claim a small body
      // and then send more, and this is the check that turns that into a clean failure instead
      // of a heap overrun.
      if (image_len + data_len > buf_size) {
        ESP_LOGE(TAG, "OTA image exceeds the %u-byte buffer; aborting", (unsigned) buf_size);
        this->set_ota_status_(OtaState::FAILED, 0, "no memory for image");
        ok = false;
        break;
      }
      // +8 skips the record's own header (2 length + 4 address + 2 type chars): only the data
      // bytes are kept, in seq order, exactly as the node will receive them.
      for (uint8_t i = 0; i < data_len; i++) {
        image[image_len++] = BYTEfromHEX(record[8 + i * 2], record[9 + i * 2]);
      }
    }
    http.end();

    if (!ok) {
      free(image);
      return false;
    }
    // A positive content_length is the number of bytes the server promised for this response;
    // falling short of it means the idle timeout above gave up on a stalled or dropped
    // connection mid-download, not that the file actually ended there. Flashing a node from a
    // silently truncated image is worse than failing loudly here -- the node's own EOF handshake
    // has no way to know the image was supposed to be longer (see firmware/README.md, "A push
    // blocks a second push," for the same failure shape on the radio side) -- so this counts as
    // no image at all rather than a partial one. The few bytes of slack are just for
    // raw_consumed's own accounting being an estimate (it assumes every line it reads ends in a
    // '\n', which is true for every real line but not for a would-be final read past the last
    // one); a handful of bytes is nowhere near enough to hide a connection that actually dropped.
    const bool truncated = content_length > 0 && raw_consumed + 8 < (size_t) content_length;
    if (image_len == 0 || truncated) {
      ESP_LOGE(TAG, "OTA fetch %s (%u bytes decoded, %u of %d bytes of response consumed)",
               truncated ? "stalled before the response finished" : "decoded no data",
               (unsigned) image_len, (unsigned) raw_consumed, content_length);
      this->set_ota_status_(OtaState::FAILED, 0, "empty image");
      free(image);
      return false;
    }

    this->ota_image_ = image;
    this->ota_image_len_ = image_len;
    // The byte count is how the bench test confirms the fetch actually decoded the image (it
    // will read ~44,984, not the ~123,744 of hex text this used to log), and the free-heap figure
    // is the number that says whether OTA_IMAGE_MAX_BYTES is realistic on this device.
    ESP_LOGI(TAG, "OTA image fetched and decoded: %u bytes (free heap %u)", (unsigned) image_len,
             (unsigned) ESP.getFreeHeap());
    return true;
  }

  // Sends FLX? (or FLX?EOF) until the node answers with an FLX? reply or the timeout expires.
  // Replaces RFM69_OTA's HandleSerialHandshake() to add the yield.
  bool send_flx_handshake_(bool is_eof, uint32_t timeout_ms) {
    const char *msg = is_eof ? "FLX?EOF" : "FLX?";
    const uint8_t msg_len = is_eof ? 7 : 4;
    const uint32_t start = millis();
    while (millis() - start < timeout_ms) {
      if (this->radio_.sendWithRetry(this->ota_peer_id_, msg, msg_len, 2, OTA_ACK_TIMEOUT_MS)) {
        if (this->radio_.DATALEN >= 6 &&
            memcmp((const void *) this->radio_.DATA, "FLX?", 4) == 0) {
          return true;
        }
      }
      vTaskDelay(1);
    }
    return false;
  }

  // Replaces RFM69_OTA's sendHEXPacket(): same protocol, but parses the ACK sequence by hand
  // instead of sscanf("%u") into a uint16_t, which corrupts the stack on this target.
  bool send_hex_record_(uint8_t *buf, uint8_t len, uint16_t seq) {
    const uint32_t start = millis();
    while (millis() - start < OTA_RECORD_TIMEOUT_MS) {
      if (this->radio_.sendWithRetry(this->ota_peer_id_, buf, len, 2, OTA_ACK_TIMEOUT_MS)) {
        const uint8_t ack_len = this->radio_.DATALEN;
        if (ack_len >= 8 && memcmp((const void *) this->radio_.DATA, "FLX:", 4) == 0 &&
            this->radio_.DATA[ack_len - 3] == ':' && this->radio_.DATA[ack_len - 2] == 'O' &&
            this->radio_.DATA[ack_len - 1] == 'K') {
          uint32_t acked = 0;
          bool valid = (ack_len - 3) > 4;
          for (uint8_t i = 4; i < ack_len - 3; i++) {
            const char c = (char) this->radio_.DATA[i];
            if (c < '0' || c > '9') {
              valid = false;
              break;
            }
            acked = acked * 10 + (uint32_t)(c - '0');
          }
          if (valid && acked == seq) {
            return true;
          }
        }
      }
      vTaskDelay(1);
    }
    ESP_LOGE(TAG, "No ACK for record %u", seq);
    return false;
  }

  bool transfer_image_() {
    // ota_image_len_ is always > 0 here: fetch_hex_() fails the whole push (never arms) on a
    // zero-length decode, so try_start_transfer_() never reaches this with an empty buffer.
    this->radio_.setFrequency(this->radio_.getFrequency() + OTA_SHIFT_HZ);

    bool ok = true;
    uint16_t seq = 0;
    uint8_t last_percent = 0;
    size_t offset = 0;

    while (offset < this->ota_image_len_) {
      // At the top of the body: with the hex parsing gone (it all happened during the fetch),
      // every iteration here does a radio round trip, but this yield stays for the same reason
      // it always did -- send_hex_record_()'s own vTaskDelay(1) is only reached on retry, so
      // without one here too a run of first-try successes could still starve the idle task the
      // watchdog feeds.
      vTaskDelay(1);

      // send_buf is 57 bytes; sprintf's worst case is a 10-char header ("FLX:65535:") plus a
      // 16-byte chunk (OTA_RECORD_BYTES), 26 bytes total -- well inside the buffer, no bounds
      // check needed here the way fetch_hex_()'s buffer append needed one.
      uint8_t send_buf[57];
      const uint8_t header_len = (uint8_t) sprintf((char *) send_buf, "FLX:%u:", seq);
      const size_t chunk = std::min(OTA_RECORD_BYTES, this->ota_image_len_ - offset);
      memcpy(send_buf + header_len, this->ota_image_ + offset, chunk);
      if (!this->send_hex_record_(send_buf, (uint8_t) (header_len + chunk), seq)) {
        // Name the record. Dying on record 3 and dying on record 2800 are different faults --
        // the first says the node stopped listening or was never in range, the second says the
        // link carried thousands of packets and then lost one, i.e. a collision or a node that
        // went back to sleep. That distinction is worth a snprintf.
        char reason[sizeof(this->ota_reason_)];
        snprintf(reason, sizeof(reason), "record %u not acknowledged", seq);
        this->set_ota_status_(OtaState::FAILED, 0, reason);
        ok = false;
        break;
      }
      seq++;
      offset += chunk;

      const uint8_t percent = (uint8_t) ((offset * 100) / this->ota_image_len_);
      if (percent != last_percent) {
        last_percent = percent;
        this->set_ota_status_(OtaState::TRANSFERRING, percent, "");
      }
    }

    if (ok) {
      ok = this->send_flx_handshake_(true, OTA_EOF_TIMEOUT_MS);
      if (!ok) {
        // Its own reason, because this is not a mid-transfer failure: the whole image reached
        // the node and only the final confirmation was lost. The node holds a complete image in
        // SPI flash but never got the EOF that makes it commit and reboot, so a retry starts the
        // whole transfer again rather than resuming.
        ESP_LOGE(TAG, "Node never acknowledged EOF");
        this->set_ota_status_(OtaState::FAILED, 0, "node never acknowledged EOF");
      }
    }

    this->radio_.setFrequency(this->radio_.getFrequency() - OTA_SHIFT_HZ);
    return ok;
  }

  // Called with radio_mutex_ held, immediately after a telemetry packet from the node -- the one
  // moment its listen window is open.
  void try_start_transfer_() {
    this->set_ota_status_(OtaState::HANDSHAKING, 0, "");
    if (!this->send_flx_handshake_(false, OTA_HANDSHAKE_TIMEOUT_MS)) {
      ESP_LOGW(TAG, "Node did not answer the handshake; staying armed for the next report");
      this->set_ota_status_(OtaState::ARMED, 0, "");
      return;
    }
    if (this->radio_.DATALEN >= 7 && this->radio_.DATA[4] == 'N') {
      // "FLX?NOK:NOFLASH" -- the node has no usable SPI flash chip. Retrying will not help.
      ESP_LOGE(TAG, "Node rejected the push: %.*s", this->radio_.DATALEN,
               (const char *) this->radio_.DATA);
      this->ota_armed_ = false;
      this->free_ota_image_();
      this->set_ota_status_(OtaState::FAILED, 0, "node rejected the image");
      return;
    }
    ESP_LOGI(TAG, "Handshake accepted; handing off to the transfer task");
    this->ota_armed_ = false;
    this->ota_active_ = true;
    this->set_ota_status_(OtaState::TRANSFERRING, 0, "");
    // ota_active_ has to be set before the task exists, because the task never sets it itself --
    // so it also has to be rolled back by hand when no task is created. An 8 KB stack allocation
    // can plausibly fail on an ESP32-C3 right after a TLS session. Left latched, loop()'s
    // !ota_active_ guard would short-circuit every iteration for the rest of the boot: no
    // receiveDone(), no telemetry, no RSSI, status frozen, and only a reboot to recover.
    // ota_armed_ is already false here and stays false -- a failure this deep is not worth
    // re-arming into, and the user can press the button again.
    if (xTaskCreate(ota_task_trampoline, "rfm69_ota", 8192, this, 1, nullptr) != pdPASS) {
      ESP_LOGE(TAG, "Could not create the OTA transfer task; aborting the push");
      this->ota_active_ = false;
      // The task is what normally frees ota_image_ (see run_ota_transfer()); with no task ever
      // created, nothing else will.
      this->free_ota_image_();
      this->set_ota_status_(OtaState::FAILED, 0, "no memory for transfer task");
    }
  }

  RFM69 radio_;
  uint8_t cs_pin_;
  uint8_t sck_pin_;
  uint8_t miso_pin_;
  uint8_t mosi_pin_;
  uint8_t irq_pin_;
  uint8_t frequency_;
  int8_t reset_pin_;
  uint8_t node_id_;
  uint8_t network_id_;
  bool is_rfm69hw_;
  std::string encryption_key_;
#ifdef USE_RFM69_PACKET_HOOK
  CallbackManager<void(const char *, int16_t)> packet_callback_;
#endif

  sensor::Sensor *distance_sensor_{nullptr};
  sensor::Sensor *battery_sensor_{nullptr};
  sensor::Sensor *rssi_sensor_{nullptr};
  sensor::Sensor *packet_count_sensor_{nullptr};
  binary_sensor::BinarySensor *fast_mode_sensor_{nullptr};
  binary_sensor::BinarySensor *diag_active_sensor_{nullptr};
  binary_sensor::BinarySensor *radar_fault_sensor_{nullptr};
  sensor::Sensor *radar_failures_sensor_{nullptr};
  // Consecutive failed radar reads. Saturates rather than wrapping: past the threshold the
  // exact count stops mattering, and a wrap to 0 would clear the fault flag on a radar that
  // has been dead for four hours.
  uint8_t radar_failures_{0};
  binary_sensor::BinarySensor *node_status_sensor_{nullptr};
  text_sensor::TextSensor *ota_status_sensor_{nullptr};
  text_sensor::TextSensor *reset_cause_sensor_{nullptr};
  sensor::Sensor *cycle_sensor_{nullptr};
  sensor::Sensor *radio_init_failures_sensor_{nullptr};

  // Resets to 0 on a gateway reboot, which is why the entity is TOTAL_INCREASING rather than
  // TOTAL: HA treats a drop as a counter reset and keeps the derived statistics continuous
  // across it instead of booking a huge negative step.
  uint32_t packet_count_{0};

  int16_t rssi_peak_{-127};
  uint32_t rssi_peak_ms_{0};
  int16_t rssi_floor_{0};
  uint32_t rssi_floor_ms_{0};
  int16_t rssi_last_packet_{0};
  uint32_t node_timeout_ms_{300000};
  uint32_t last_packet_ms_{0};
  uint32_t radio_recovery_timeout_ms_{600000};
  uint32_t last_radio_recovery_ms_{0};
  uint32_t radio_recoveries_{0};
  // True from a radio reset until the next packet, so that packet can log how long it took.
  bool recovered_since_packet_{false};
  sensor::Sensor *radio_recoveries_sensor_{nullptr};
  bool node_online_{false};
  bool node_status_known_{false};
  SemaphoreHandle_t radio_mutex_{nullptr};

  SemaphoreHandle_t status_mutex_{nullptr};
  OtaState ota_state_{OtaState::IDLE};
  uint8_t ota_percent_{0};
  char ota_reason_[48]{};
  OtaState published_state_{OtaState::FAILED};  // != IDLE, so the first publish always fires
  uint8_t published_percent_{255};

  std::string ota_hex_url_;
  std::string ota_diag_hex_url_;
  // Which of the two the in-flight push is fetching. Written once on the main task in
  // start_ota_push() before the fetch task exists, read only by that task; the
  // fetching/armed/active guard there means there is never a second writer.
  std::string ota_fetch_url_;
  // ota_armed_ stays a plain bool: it is only ever touched from the main task -- run_ota_fetch()
  // does not set it directly; loop() does, after observing ota_fetch_done_ (see loop()).
  bool ota_armed_{false};
  uint32_t ota_deadline_ms_{0};

  // Written by the main task (start_ota_push(), true) and the fetch task (run_ota_fetch(),
  // false right before it exits) -- std::atomic for the same reason as ota_active_ below: a
  // plain bool gives the compiler no reason not to reorder or cache a write across that
  // cross-task boundary.
  std::atomic<bool> ota_fetching_{false};
  // Sequences the handoff of ota_image_/ota_image_len_/ota_fetch_ok_ from the fetch task back to
  // the main task -- see run_ota_fetch() (release store) and loop() (acquire exchange).
  std::atomic<bool> ota_fetch_done_{false};
  // Valid only once ota_fetch_done_ has been observed true; the same release/acquire pair that
  // guards ota_image_/ota_image_len_ covers this too, so it does not need to be atomic itself.
  bool ota_fetch_ok_{false};

  // The decoded firmware image. The .hex is ~124 KB of ASCII; the payload the node actually
  // receives is the ~45 KB of binary underneath it, so decode during the fetch and hold only
  // that. Lives from a successful fetch until the transfer ends or the arm window expires --
  // free_ota_image_() is the only thing allowed to release it, and every path that ends a push
  // calls it exactly once. Written by the fetch task (fetch_hex_(), inside run_ota_fetch())
  // before its release store to ota_fetch_done_, and by the main task (every free_ota_image_()
  // call) only after that store has been observed or before the fetch task exists -- so nothing
  // ever touches these two fields from both tasks at once. See loop() and run_ota_fetch() for
  // the happens-before edge between the fetch and transfer phases.
  uint8_t *ota_image_{nullptr};
  size_t ota_image_len_{0};

  // The node's radio address, captured from the telemetry packet that opened the listen window
  // (see loop()). Written by the main task before the transfer task exists and read by that task
  // afterwards; the radio_mutex_ give/take pair between the two is the happens-before edge, so
  // no atomic is needed. 0 until the first packet arrives, and nothing transmits before then.
  uint16_t ota_peer_id_{0};

  // Written by the transfer task, read by the main loop. std::atomic rather than volatile --
  // volatile orders nothing, and this flag is what keeps the two tasks off each other's radio.
  std::atomic<bool> ota_active_{false};
};

inline void ota_task_trampoline(void *arg) {
  static_cast<Rfm69Gateway *>(arg)->run_ota_transfer();
  vTaskDelete(nullptr);
}

inline void ota_fetch_task_trampoline(void *arg) {
  static_cast<Rfm69Gateway *>(arg)->run_ota_fetch();
  vTaskDelete(nullptr);
}

}  // namespace rfm69_gateway
}  // namespace esphome
