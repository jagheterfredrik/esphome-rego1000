#pragma once
// Dump of the controller's variable table (see README "Dumping the variable table").
//
// 1. Asks for the table size and record count: an RTR to 0x01FD7FE0 (index 0x7F5), the request the Husdata H1
//    interface uses. The Rego 1000 answers with 7 bytes: size[4] count[2] unknown[1], and sends no table.
// 2. Reads the table in chunks (chunk_size bytes, default 0x800): the read pointer and length are set on
//    0x01FD3FE0 (index 0x7F4), then an RTR to 0x01FDBFE0 (index 0x7F6) starts each chunk. Data arrives on index
//    0x7F6; the last frame is on index 0x7F7. Between chunks the button waits chunk_delay (default 100 ms): the
//    controller streams each chunk as fast as the bus allows, and long bursts seemed to upset it (Husdata reads
//    0x4E20 bytes at a time with no pause).
//
// While the dump runs, entities stop polling (rego::polling_paused()) and logging is turned down to WARN, because
// logging a line for each frame is slower than the bus and drops frames. Frames are parsed in RAM. The result is
// logged afterwards, a few lines per loop, with the TWAI driver's missed/overrun counters, and ends with a
// "DUMP RESULT" line that `tools/cansniff.py dump` checks.
#include <algorithm>
#include <string>
#include <vector>
#include <driver/twai.h>
#include <esp_heap_caps.h>
#include "esphome.h"
#include "esphome/core/version.h"
#include "esphome/components/rego1000/rego.h"

using namespace esphome;

namespace rego {

static const char *const DUMP_TAG = "rego.dump";

class RegoDumpButton : public button::Button, public Component {
 public:
  static constexpr uint32_t ADDR_MASK = 0x3FFF;  // addr<<4 | sub
  static constexpr uint32_t ADDR_REGO = 0x3FE0;  // addr 0x3FE, sub 0
  static constexpr uint16_t IDX_PTR = 0x7F4;     // set read pointer
  static constexpr uint16_t IDX_INFO = 0x7F5;    // table size and record count
  static constexpr uint16_t IDX_DATA = 0x7F6;    // data, more to come (and chunk read request)
  static constexpr uint16_t IDX_END = 0x7F7;     // data, last frame
  // Bits 26-28 of the ID: 1 = variable read/write request, 3 = variable reply or broadcast, 2 = dump data
  // (0x09FDBFE0). Real variables can have indexes 0x7F5-0x7F7 (e.g. PUMP_DHW_PROGRAM1_START_TIME on v3.14),
  // so their poll traffic must not be taken for dump frames.
  static constexpr uint8_t TYPE_VAR_REQUEST = 1;
  static constexpr uint8_t TYPE_VAR_REPLY = 3;
  static constexpr uint32_t HDR_LEN = 18;    // idx[2] unknown[7] max[4] min[4] name_length[1] (counts the zero)
  static constexpr uint32_t MIN_FREE_HEAP = 32 * 1024;
  static constexpr uint32_t INFO_TIMEOUT_MS = 1000;
  static constexpr uint32_t TIMEOUT_MS = 5000;
  static constexpr int LINES_PER_LOOP = 8;

  void set_canbus(canbus::Canbus *canbus) { this->canbus_ = canbus; }
  void set_chunk_size(uint32_t chunk_size) { this->chunk_size_ = chunk_size; }
  void set_chunk_delay(uint32_t chunk_delay) { this->chunk_delay_ = chunk_delay; }

  void setup() override {
    // Every frame from the controller's address; the index range is checked in data_recv().
#if ESPHOME_VERSION_CODE >= VERSION_CODE(2026, 12, 0)
    this->canbus_->add_frame_callback([this](const canbus::CanFrame &frame) {
      if (this->busy_state_() && frame.use_extended_id && (frame.can_id & ADDR_MASK) == ADDR_REGO)
        this->data_recv(frame.data, frame.payload_length(), frame.can_id);
    });
#else
    this->canbus_->add_callback([this](uint32_t can_id, bool extended_id, bool rtr, const std::vector<uint8_t> &data) {
      if (this->busy_state_() && extended_id && (can_id & ADDR_MASK) == ADDR_REGO)
        this->data_recv(data.data(), data.size(), can_id);
    });
#endif
  }

  float get_setup_priority() const override { return setup_priority::DATA; }

  void dump_config() override { ESP_LOGCONFIG(DUMP_TAG, "Rego variable table dump button"); }

  void data_recv(const uint8_t *data, size_t len, uint32_t can_id) {
    uint16_t idx = (can_id >> 14) & 0xFFF;
    if (idx < IDX_INFO || idx > IDX_END)
      return;
    uint8_t type = (can_id >> 26) & 7;
    if (type == TYPE_VAR_REQUEST || type == TYPE_VAR_REPLY) {
      this->ignored_var_frames_++;  // polling of a real variable with this index
      return;
    }
    this->last_frame_ = esphome::millis();
    if (idx == IDX_INFO) {
      if (len >= 6) {
        this->info_size_ = (uint32_t) data[0] << 24 | (uint32_t) data[1] << 16 | (uint32_t) data[2] << 8 | data[3];
        this->info_count_ = (uint16_t) (data[4] << 8 | data[5]);
        this->got_info_ = true;
      }
      if (this->state_ == State::INFO)
        this->start_read_();
      return;
    }
    if (this->state_ != State::READING)
      return;  // includes a late frame during PAUSE, which would mean the chunk was longer than asked
    this->frames_++;
    this->bytes_ += len;
    this->chunk_bytes_ += len;
    this->pending_.insert(this->pending_.end(), data, data + len);
    this->parse_();
    if (idx == IDX_END) {
      this->got_end_ = true;
      this->finish_();
    } else if (this->chunk_bytes_ >= this->chunk_size_) {
      // Pause before the next chunk; loop() requests it
      this->state_ = State::PAUSE;
      this->pause_until_ = esphome::millis() + this->chunk_delay_;
    }
  }

  void loop() override {
    uint32_t now = esphome::millis();
    if (this->state_ == State::INFO && now - this->last_frame_ > INFO_TIMEOUT_MS) {
      this->start_read_();  // no size/count reply; read the table anyway
    } else if (this->state_ == State::READING && now - this->last_frame_ > TIMEOUT_MS) {
      this->finish_();
    } else if (this->state_ == State::PAUSE && (int32_t) (now - this->pause_until_) >= 0) {
      this->start_read_();
    } else if (this->state_ == State::REPORT) {
      this->report_();
    } else if (this->state_ == State::LIST) {
      this->list_();
    }
  }

 protected:
  enum class State { IDLE, INFO, READING, PAUSE, REPORT, LIST };

  bool busy_state_() const {
    return this->state_ == State::INFO || this->state_ == State::READING || this->state_ == State::PAUSE;
  }

  void press_action() override {
    if (this->state_ != State::IDLE) {
      ESP_LOGW(DUMP_TAG, "A dump is already in progress");
      return;
    }
    this->reset_();
    twai_get_status_info(&this->st0_);
    ESP_LOGI(DUMP_TAG, "Dump started; logging paused until it ends");
    this->quiet_logs_(true);
    polling_paused() = true;
    this->started_ = this->last_frame_ = esphome::millis();
    this->state_ = State::INFO;
    this->canbus_->send_data(IDX_INFO << 14 | ADDR_REGO, true, true, {});  // 0x01FD7FE0
  }

  void start_read_() {
    this->state_ = State::READING;
    this->last_frame_ = esphome::millis();
    this->request_chunk_();
  }

  void reset_() {
    this->frames_ = this->bytes_ = this->chunk_bytes_ = this->chunks_ = this->records_ = this->rd_ptr_ = 0;
    this->ignored_var_frames_ = this->info_size_ = this->info_count_ = 0;
    this->got_info_ = this->got_end_ = this->truncated_ = false;
    this->parse_error_at_ = -1;
    this->pending_.clear();
    this->out_.clear();
    this->out_.reserve(16 * 1024);
    this->out_pos_ = 0;
  }

  // Turn logging down to WARN while frames arrive: ESPHome's canbus component logs every received frame at
  // DEBUG, and any on_frame sniffer would log too.
  void quiet_logs_(bool quiet) {
#ifdef USE_LOGGER
    if (logger::global_logger == nullptr)
      return;
    if (quiet) {
      this->saved_log_level_ = logger::global_logger->get_log_level();
      if (this->saved_log_level_ > ESPHOME_LOG_LEVEL_WARN)
        logger::global_logger->set_log_level(ESPHOME_LOG_LEVEL_WARN);
    } else if (this->saved_log_level_ > ESPHOME_LOG_LEVEL_WARN) {
      logger::global_logger->set_log_level(this->saved_log_level_);
    }
#endif
  }

  void request_chunk_() {
    uint32_t p = this->rd_ptr_;
    uint32_t n = this->chunk_size_;
    std::vector<uint8_t> ptr = {(uint8_t) (n >> 24), (uint8_t) (n >> 16), (uint8_t) (n >> 8), (uint8_t) n,
                                (uint8_t) (p >> 24), (uint8_t) (p >> 16), (uint8_t) (p >> 8), (uint8_t) p};
    this->canbus_->send_data(IDX_PTR << 14 | ADDR_REGO, true, false, ptr);  // 0x01FD3FE0
    this->canbus_->send_data(IDX_DATA << 14 | ADDR_REGO, true, true, {});  // 0x01FDBFE0
    this->rd_ptr_ += n;
    this->chunk_bytes_ = 0;
    this->chunks_++;
  }

  static bool printable_(const uint8_t *p, size_t n) {
    for (size_t i = 0; i < n; i++)
      if (p[i] < 0x20 || p[i] > 0x7E)
        return false;
    return true;
  }

  void parse_() {
    size_t pos = 0;
    while (this->parse_error_at_ < 0 && this->pending_.size() - pos >= HDR_LEN) {
      const uint8_t *r = &this->pending_[pos];
      uint8_t len = r[HDR_LEN - 1];
      if (this->pending_.size() - pos < HDR_LEN + len)
        break;
      // The length includes the name's terminating zero byte
      uint8_t name_len = len;
      while (name_len > 0 && r[HDR_LEN + name_len - 1] == 0)
        name_len--;
      if (name_len == 0 || !printable_(r + HDR_LEN, name_len)) {
        this->parse_error_at_ = (int) (this->bytes_ - (this->pending_.size() - pos));
        break;
      }
      if (!this->truncated_ && heap_caps_get_free_size(MALLOC_CAP_8BIT) < MIN_FREE_HEAP)
        this->truncated_ = true;
      if (!this->truncated_) {
        char idx[10];
        snprintf(idx, sizeof(idx), "0x%02X%02X: ", r[0], r[1]);
        this->out_.append(idx);
        this->out_.append((const char *) r + HDR_LEN, name_len);
        this->out_.push_back('\n');
      }
      this->records_++;
      pos += HDR_LEN + len;
    }
    this->pending_.erase(this->pending_.begin(), this->pending_.begin() + pos);
  }

  void finish_() {
    polling_paused() = false;
    this->quiet_logs_(false);
    this->state_ = State::REPORT;
  }

  void report_() {
    twai_status_info_t st{};
    twai_get_status_info(&st);
    uint32_t missed = st.rx_missed_count - this->st0_.rx_missed_count;
    uint32_t overrun = st.rx_overrun_count - this->st0_.rx_overrun_count;
    this->ok_ = this->got_end_ && missed == 0 && overrun == 0 && this->parse_error_at_ < 0 && !this->truncated_ &&
                this->records_ > 0 && (!this->got_info_ || this->records_ == this->info_count_);
    ESP_LOGI(DUMP_TAG, "Dump %s in %u ms", this->got_end_ ? "finished" : "TIMED OUT",
             (unsigned) (this->last_frame_ - this->started_));
    if (this->got_info_)
      ESP_LOGI(DUMP_TAG, "  table size %u bytes, %u records (reported by the controller)",
               (unsigned) this->info_size_, (unsigned) this->info_count_);
    else
      ESP_LOGW(DUMP_TAG, "  no size/count reply on 0x7F5; the record count cannot be checked");
    ESP_LOGI(DUMP_TAG, "  received %u frames, %u bytes in %u chunks of %u bytes (%u ms apart), %u records",
             (unsigned) this->frames_, (unsigned) this->bytes_, (unsigned) this->chunks_,
             (unsigned) this->chunk_size_, (unsigned) this->chunk_delay_, (unsigned) this->records_);
    ESP_LOGI(DUMP_TAG, "  dropped: TWAI rx_missed %u, rx_overrun %u -> %s", (unsigned) missed, (unsigned) overrun,
             (missed || overrun) ? "FRAMES LOST" : "none");
    if (this->ignored_var_frames_)
      ESP_LOGI(DUMP_TAG, "  ignored %u variable poll frames that share the dump indexes",
               (unsigned) this->ignored_var_frames_);
    if (this->parse_error_at_ >= 0)
      ESP_LOGW(DUMP_TAG, "  record parse failed at byte %d (lost frame or different format)", this->parse_error_at_);
    if (this->truncated_)
      ESP_LOGW(DUMP_TAG, "  ran low on memory, names after record %u were counted but not kept",
               (unsigned) std::count(this->out_.begin(), this->out_.end(), '\n'));
    if (this->got_info_ && this->records_ != this->info_count_)
      ESP_LOGW(DUMP_TAG, "  record count %u does not match the %u the controller reported",
               (unsigned) this->records_, (unsigned) this->info_count_);
    this->pending_.clear();
    this->pending_.shrink_to_fit();
    this->out_pos_ = 0;
    ESP_LOGI(DUMP_TAG, "DUMP LIST BEGIN");
    this->state_ = State::LIST;
  }

  void list_() {
    for (int i = 0; i < LINES_PER_LOOP && this->out_pos_ < this->out_.size(); i++) {
      size_t nl = this->out_.find('\n', this->out_pos_);
      ESP_LOGI(DUMP_TAG, "%.*s", (int) (nl - this->out_pos_), this->out_.c_str() + this->out_pos_);
      this->out_pos_ = nl + 1;
    }
    if (this->out_pos_ >= this->out_.size()) {
      ESP_LOGI(DUMP_TAG, "DUMP LIST END");
      // One machine-readable line for `tools/cansniff.py dump`
      ESP_LOGI(DUMP_TAG, "DUMP RESULT ok=%d records=%u expected=%d", this->ok_ ? 1 : 0, (unsigned) this->records_,
               this->got_info_ ? (int) this->info_count_ : -1);
      this->out_.clear();
      this->out_.shrink_to_fit();
      this->state_ = State::IDLE;
    }
  }

  canbus::Canbus *canbus_{nullptr};
  State state_{State::IDLE};
  uint8_t saved_log_level_{0};
  uint32_t started_{0}, last_frame_{0}, pause_until_{0};
  uint32_t chunk_size_{0x800}, chunk_delay_{100};
  uint32_t frames_{0}, bytes_{0}, chunk_bytes_{0}, chunks_{0}, records_{0}, rd_ptr_{0};
  uint32_t ignored_var_frames_{0}, info_size_{0};
  uint16_t info_count_{0};
  bool got_info_{false}, got_end_{false}, truncated_{false}, ok_{false};
  int parse_error_at_{-1};
  std::vector<uint8_t> pending_;
  std::string out_;  // "0xIDX: NAME\n" lines
  size_t out_pos_{0};
  twai_status_info_t st0_{};
};

}  // namespace rego
