/**
 * @file
 * @brief Satellite for NKFADC500 readout with miniTCB V2 trigger control
 *
 * @copyright Copyright (c) 2026 DESY and the Constellation authors.
 * SPDX-License-Identifier: EUPL-1.2
 */

#pragma once

#include <array>
#include <chrono>
#include <cstdint>
#include <optional>
#include <stop_token>
#include <string>
#include <string_view>
#include <vector>

#include <zmq.hpp>

#include "constellation/core/config/Configuration.hpp"
#include "constellation/core/protocol/CSCP_definitions.hpp"
#include "constellation/satellite/TransmitterSatellite.hpp"

struct libusb_context;

class NKFADC500Satellite final : public constellation::satellite::TransmitterSatellite {
public:
    NKFADC500Satellite(std::string_view type, std::string_view name, std::string_view version);
    ~NKFADC500Satellite() override;

protected:
    void initializing(constellation::config::Configuration& config) override;
    void launching() override;
    void landing() override;
    void starting(std::string_view run_identifier) override;
    void running(const std::stop_token& stop_token) override;
    void stopping() override;
    void failure(constellation::protocol::CSCP::State previous_state, std::string_view reason) override;

private:
    struct Channel {
        unsigned adc_mode;
        unsigned coincidence_width_ns;
        unsigned adc_offset;
        unsigned delay_ns;
        unsigned deadtime_ns;
        unsigned pulse_count_interval_ns;
        unsigned pulse_count_threshold;
        bool positive_polarity;
        unsigned peak_sum_width_ns;
        unsigned pulse_width_threshold_ns;
        unsigned threshold;
        unsigned trigger_mode;
    };

    struct Module {
        std::uint8_t id;
        unsigned recording_length;
        unsigned trigger_lut;
        bool local_trigger;
        std::array<Channel, 4> channels;
    };

    void configure_modules(bool require_pedestal_match) const;
    void connect_tcb();
    void stop_triggers() noexcept;
    void close_hardware() noexcept;
    bool read_module(std::uint8_t id);
    void publish_monitor(std::string_view header, zmq::const_buffer payload = {});

    std::string tcb_ip_;
    unsigned tcb_coincidence_width_ {};
    unsigned tcb_multiplicity_ {};
    unsigned tcb_prescale_ {};
    unsigned tcb_pedestal_interval_ {};
    unsigned tcb_trigger_mask_ {};
    std::vector<Module> modules_;
    std::vector<std::uint8_t> open_modules_;
    std::chrono::milliseconds poll_interval_ {};
    std::chrono::milliseconds drain_timeout_ {};
    unsigned max_read_kib_ {};
    unsigned monitor_port_ {};
    std::optional<zmq::socket_t> monitor_socket_;
    bool needs_relaunch_ {};

    libusb_context* usb_context_ {};
    int tcb_handle_ {-1};
    bool triggers_started_ {};
};
