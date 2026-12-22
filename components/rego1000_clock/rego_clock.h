#pragma once
#include "esphome.h"
#include "esphome/components/rego1000/rego.h"
#include <cstdlib>
#include <utility>
#include <vector>

using namespace esphome;

namespace rego {

// The clock variables, one byte each: two digit year, day of week 1 = Monday ... 7 = Sunday
enum ClockField : uint8_t {
  CLOCK_SECOND,
  CLOCK_MINUTE,
  CLOCK_HOUR,
  CLOCK_DAY,
  CLOCK_MONTH,
  CLOCK_YEAR,
  CLOCK_DAY_OF_WEEK,
  CLOCK_FIELD_COUNT,
};

// The variables are read one at a time. The seconds are read again at the end: if they went back, a minute
// passed during the read and the values may not belong together.
static constexpr ClockField CLOCK_READ_ORDER[] = {CLOCK_SECOND, CLOCK_MINUTE, CLOCK_HOUR,        CLOCK_DAY,
                                                  CLOCK_MONTH,  CLOCK_YEAR,   CLOCK_DAY_OF_WEEK, CLOCK_SECOND};
static constexpr int CLOCK_READ_STEPS = sizeof(CLOCK_READ_ORDER) / sizeof(CLOCK_READ_ORDER[0]);

static constexpr uint32_t CLOCK_READ_TIMEOUT_MS = 2000;
static constexpr uint32_t CLOCK_WRITE_GAP_MS = 20;  // the CAN driver's send queue only holds a few frames
// The controller takes a moment to apply a new time (v1.12.1 still answered with the old one after 0.5 s)
static constexpr uint32_t CLOCK_READBACK_DELAY_MS = 3000;

static constexpr uint32_t SCHED_ID_CLOCK_NEXT = 1;
static constexpr uint32_t SCHED_ID_CLOCK_TIMEOUT = 2;

class RegoClock;

// One clock variable. Only uses RegoBase's CAN parts, so it is not registered as a component.
class RegoClockVariable : public RegoBase {
public:
  void init(RegoClock *parent, ClockField field) {
    this->parent = parent;
    this->field = field;
  }
  void publish(float value) override;
  bool write(int value) {
    return this->send_data(this->can_poll_id, value);
  }

protected:
  RegoClock *parent{nullptr};
  ClockField field{CLOCK_SECOND};
};

// Sets the heat pump's clock from the ESP's time (e.g. from Home Assistant) when sync() is called, if it is off by
// more than the threshold or has the wrong day of week. Has no entity and sends nothing on the bus otherwise.
class RegoClock : public Component {
public:
  void setup() override {
    for (auto &variable : this->variables)
      variable.setup_listening();
  }

  void sync() {
    if (this->state != IDLE)
      return;
    if (!this->rtc->now().is_valid()) {
      ESP_LOGW(TAG, "Clock not synced: the ESP has no valid time yet");
      return;
    }
    this->state = SYNCING;
    this->start_read();
  }

  void set_canbus(canbus::Canbus *canbus) {
    for (auto &variable : this->variables)
      variable.set_canbus(canbus);
  }

  void set_time(time::RealTimeClock *rtc) {
    this->rtc = rtc;
  }

  void set_clock_variable(ClockField field, uint16_t rego_variable) {
    this->variables[field].init(this, field);
    this->variables[field].set_rego_variable(rego_variable);
  }

  // Seconds
  void set_threshold(uint32_t threshold) {
    this->threshold = threshold;
  }

  void clock_value_received(ClockField field, int value) {
    if (this->read_step < 0 || CLOCK_READ_ORDER[this->read_step] != field)
      return;
    bool last = this->read_step == CLOCK_READ_STEPS - 1;
    if (last && value < this->values[CLOCK_SECOND]) {
      this->read_step = 0;
    } else {
      this->values[field] = value;
      this->read_step++;
    }
    if (this->read_step < CLOCK_READ_STEPS) {
      this->variables[CLOCK_READ_ORDER[this->read_step]].rego_poll();
      return;
    }
    this->read_step = -1;
    this->cancel_timeout(SCHED_ID_CLOCK_TIMEOUT);
    this->read_done();
  }

protected:
  enum State : uint8_t { IDLE, SYNCING, VERIFYING };

  void start_read() {
    this->read_step = 0;
    this->set_timeout(SCHED_ID_CLOCK_TIMEOUT, CLOCK_READ_TIMEOUT_MS, [this]() {
      this->read_step = -1;
      this->state = IDLE;
      ESP_LOGW(TAG, "Clock not read: the heat pump did not answer");
    });
    this->variables[CLOCK_READ_ORDER[0]].rego_poll();
  }

  void read_done() {
    ESPTime clock{};
    clock.year = 2000 + this->values[CLOCK_YEAR];
    clock.month = this->values[CLOCK_MONTH];
    clock.day_of_month = this->values[CLOCK_DAY];
    clock.hour = this->values[CLOCK_HOUR];
    clock.minute = this->values[CLOCK_MINUTE];
    clock.second = this->values[CLOCK_SECOND];
    ESPTime now = this->rtc->now();
    bool right = clock.fields_in_range(false, false) && this->values[CLOCK_DAY_OF_WEEK] == day_of_week(now) &&
                 std::llabs(wall_seconds(clock) - wall_seconds(now)) <= (int64_t) this->threshold;

    if (right) {
      ESP_LOGI(TAG, "Clock is right (%04d-%02d-%02d %02d:%02d:%02d)", clock.year, clock.month, clock.day_of_month,
               clock.hour, clock.minute, clock.second);
      this->state = IDLE;
    } else if (this->state == VERIFYING) {
      ESP_LOGW(TAG, "Clock is still wrong after setting it (%04d-%02d-%02d %02d:%02d:%02d)", clock.year, clock.month,
               clock.day_of_month, clock.hour, clock.minute, clock.second);
      this->state = IDLE;
    } else if (now.second >= 55) {
      // Too close to the next minute: the clock could tick over between two writes
      this->set_timeout(SCHED_ID_CLOCK_NEXT, 10000, [this]() { this->start_read(); });
    } else {
      this->write_clock(now, clock);
    }
  }

  void write_clock(const ESPTime &to, const ESPTime &from) {
    ESP_LOGI(TAG, "Setting clock from %04d-%02d-%02d %02d:%02d:%02d to %04d-%02d-%02d %02d:%02d:%02d", from.year,
             from.month, from.day_of_month, from.hour, from.minute, from.second, to.year, to.month, to.day_of_month,
             to.hour, to.minute, to.second);
    this->writes.clear();
    // Seconds first, so the minute does not tick over while the rest is written
    this->add_write(CLOCK_SECOND, to.second);
    this->add_write(CLOCK_MINUTE, to.minute);
    this->add_write(CLOCK_HOUR, to.hour);
    // An earlier day goes before the month and a later one after it, so no date in between is invalid (Feb 31)
    bool day_first = to.day_of_month < from.day_of_month;
    if (day_first)
      this->add_write(CLOCK_DAY, to.day_of_month);
    this->add_write(CLOCK_YEAR, to.year % 100);
    this->add_write(CLOCK_MONTH, to.month);
    if (!day_first)
      this->add_write(CLOCK_DAY, to.day_of_month);
    this->add_write(CLOCK_DAY_OF_WEEK, day_of_week(to));
    this->write_next();
  }

  // Only what differs is written
  void add_write(ClockField field, int value) {
    if (this->values[field] != value)
      this->writes.emplace_back(field, value);
  }

  void write_next() {
    if (!this->writes.empty()) {
      auto next = this->writes.front();
      this->writes.erase(this->writes.begin());
      if (this->variables[next.first].write(next.second)) {
        this->set_timeout(SCHED_ID_CLOCK_NEXT, CLOCK_WRITE_GAP_MS, [this]() { this->write_next(); });
        return;
      }
      this->writes.clear();  // send_data logged why; the read below shows what the heat pump has now
    }
    this->state = VERIFYING;
    this->set_timeout(SCHED_ID_CLOCK_NEXT, CLOCK_READBACK_DELAY_MS, [this]() { this->start_read(); });
  }

  // Seconds since 1970 of the date and time as shown, without time zone, to compare two clocks
  static int64_t wall_seconds(ESPTime time) {
    time.recalc_timestamp_utc(false);
    return time.timestamp;
  }

  // 1 = Monday ... 7 = Sunday (1970-01-01 was a Thursday)
  static int day_of_week(const ESPTime &time) {
    return (wall_seconds(time) / 86400 + 3) % 7 + 1;
  }

  RegoClockVariable variables[CLOCK_FIELD_COUNT];
  int values[CLOCK_FIELD_COUNT]{};
  int read_step{-1};  // index in CLOCK_READ_ORDER, -1 when not reading
  std::vector<std::pair<ClockField, int>> writes;
  State state{IDLE};
  uint32_t threshold{60};
  time::RealTimeClock *rtc{nullptr};
};

inline void RegoClockVariable::publish(float value) {
  this->parent->clock_value_received(this->field, (int) value);
}

}
