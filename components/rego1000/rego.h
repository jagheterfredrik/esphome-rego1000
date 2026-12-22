#pragma once
#include "esphome.h"
#include "esphome/core/version.h"
#include <vector>

using namespace esphome;

namespace rego {
static const char* TAG = "Rego";

// Delay before reading a value back after a write (ms)
static const uint32_t READBACK_DELAY_MS = 500;

// Numeric scheduler IDs (ESPHome 2026.11 recommends IDs instead of string names)
static constexpr uint32_t SCHED_ID_POLL = 1;
static constexpr uint32_t SCHED_ID_READBACK = 2;
static constexpr uint32_t SCHED_ID_INDOOR_TEMP = 3;
static constexpr uint32_t SCHED_ID_INITIAL_POLL = 4;

// True while can-sniffer.yaml's "mem" command reads the controller's memory. Entities skip their polls then, so
// the controller can stream the data without also answering polls, whose replies would lose arbitration anyway.
inline bool &polling_paused() {
  static bool paused = false;
  return paused;
}

class RegoBase : public Component {
public:
  virtual void setup() override {
    this->setup_listening();
    if (this->is_polling) {
      this->setup_polling();
    }
  }

  // Receive the replies (or broadcasts) for this entity. ESPHome 2026.12 removed the canbus trigger class,
  // so each entity registers a bus callback and filters on its own CAN ID.
  void setup_listening() {
#if ESPHOME_VERSION_CODE >= VERSION_CODE(2026, 12, 0)
    this->canbus->add_frame_callback([this](const canbus::CanFrame &frame) {
      if (frame.use_extended_id && !frame.remote_transmission_request &&
          (frame.can_id & 0x1fffffff) == this->can_recv_id)
        this->data_recv(frame.data, frame.payload_length(), frame.can_id);
    });
#else
    this->canbus->add_callback([this](uint32_t can_id, bool extended_id, bool rtr, const std::vector<uint8_t> &data) {
      if (extended_id && !rtr && (can_id & 0x1fffffff) == this->can_recv_id)
        this->data_recv(data.data(), data.size(), can_id);
    });
#endif
  }

  int parse_data(const uint8_t *data, size_t len) {
    if (len == 1) {
        return (int8_t)data[0];
    } else if (len == 2) {
        return (int16_t)(data[0] << 8 | data[1]);
    } else if (len == 4) {
        // Shift as unsigned: data[0] << 24 into the sign bit is undefined for int
        return (int32_t)((uint32_t)data[0] << 24 | (uint32_t)data[1] << 16 | (uint32_t)data[2] << 8 | data[3]);
    }
    return 0;
  }

  void data_recv(const uint8_t *data, size_t len, uint32_t can_id) {
    if (len != 1 && len != 2 && len != 4) {
      // Ignore the frame: do not publish 0 or remember an invalid length for writes
      ESP_LOGW(TAG, "Ignoring frame 0x%08X with invalid DLC %zu", (unsigned) can_id, len);
      return;
    }
    this->inferred_data_len = len;
    int value = this->parse_data(data, len);
    // Multiply in double precision so large counters (e.g. energy) are only
    // rounded once, when converted to float in publish().
    this->publish((float)((double)value * this->value_factor));
  }

  virtual void publish(float value)=0;

  void setup_polling() {
    this->set_interval(SCHED_ID_POLL, this->poll_interval, [this]() { this->rego_poll(); });
  }

  void rego_poll() {
    if (polling_paused())
      return;  // a variable dump is running; the next interval polls again
    this->canbus->send_data(this->can_poll_id, true, true, {});
  }

  // Read the value back shortly after a write so Home Assistant shows what the
  // heat pump actually has (the pump may reject or overwrite the value).
  void schedule_readback() {
    if (!this->is_polling)
      return;
    this->set_timeout(SCHED_ID_READBACK, READBACK_DELAY_MS, [this]() { this->rego_poll(); });
  }

  void set_canbus(canbus::Canbus *canbus) {
    this->canbus = canbus;
  }

  void set_rego_variable(uint16_t rego_variable) {
    this->can_recv_id = 0x0C003FE0 | (rego_variable << 14);
    this->can_poll_id = (rego_variable << 14) | 0x04003FE0;
    this->is_polling = true;
  }

  void set_rego_listen_can_id(uint32_t can_id) {
    this->can_recv_id = can_id;
    this->can_poll_id = 0;
    this->is_polling = false;
  }

  void set_value_factor(double value_factor) {
    this->value_factor = value_factor;
  }

  void set_poll_interval(uint32_t poll_interval) {
    this->poll_interval = poll_interval;
  }

  // True if value fits in len bytes, signed or unsigned (some one byte variables use e.g. 0xD0 = 208 for "off").
  // Lengths that send_data() rejects anyway give true.
  static bool fits(int32_t value, uint8_t len) {
    if (len != 1 && len != 2)
      return true;
    const int32_t bits = 8 * len;
    return value >= -(1 << (bits - 1)) && value < (1 << bits);
  }

  // Returns true if the CAN driver accepted the frame, false if nothing was sent
  bool send_data(uint32_t can_id, int32_t value) {
    std::vector<uint8_t> payload;
    if (!fits(value, this->inferred_data_len)) {
      // Cutting off the high bytes would write a different value: -150 as one byte is +106
      ESP_LOGW(TAG, "Not sending %d to CAN ID 0x%08X: the variable is only %u byte(s)", (int) value, (unsigned) can_id,
               (unsigned) this->inferred_data_len);
      return false;
    }
    if (this->inferred_data_len == 0) {
      ESP_LOGW(TAG, "Not sending to CAN ID 0x%08X before a value has been received", (unsigned) can_id);
      return false;
    } else if (this->inferred_data_len == 1) {
      payload = { (uint8_t)value };
    } else if (this->inferred_data_len == 2) {
      payload = { (uint8_t)((value >> 8) & 0xff), (uint8_t)(value & 0xff) };
    } else if (this->inferred_data_len == 4) {
      payload = { (uint8_t)((value >> 24) & 0xff), (uint8_t)((value >> 16) & 0xff), (uint8_t)((value >> 8) & 0xff), (uint8_t)(value & 0xff) };
    } else {
      ESP_LOGE(TAG, "Tried to send data with invalid inferred length %d", this->inferred_data_len);
      return false;
    }
    canbus::Error err = this->canbus->send_data(can_id, true, false, payload);
    if (err != canbus::ERROR_OK) {
      ESP_LOGW(TAG, "CAN send to 0x%08X failed (error %d)", (unsigned) can_id, (int) err);
      return false;
    }
    return true;
  }

protected:
  uint32_t can_recv_id{0};
  uint32_t can_poll_id{0};
  uint32_t poll_interval{10000};
  uint8_t inferred_data_len = 0;
  bool is_polling = false;
  double value_factor = 1;
  canbus::Canbus *canbus{nullptr};
};
}
