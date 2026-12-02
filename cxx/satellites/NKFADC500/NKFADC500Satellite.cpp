/**
 * @file
 * @brief NKFADC500 readout and miniTCB V2 lifecycle control
 *
 * @copyright Copyright (c) 2026 DESY and the Constellation authors.
 * SPDX-License-Identifier: EUPL-1.2
 */

#include "NKFADC500Satellite.hpp"

#include <algorithm>
#include <array>
#include <charconv>
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <stop_token>
#include <string>
#include <string_view>
#include <system_error>
#include <thread>
#include <utility>
#include <vector>

#include <libusb.h>
#include <NoticeMINITCB_V2.h>
#include <NoticeNKFADC500.h>
#include <usb3com.h>

#include "constellation/core/config/Configuration.hpp"
#include "constellation/core/config/exceptions.hpp"
#include "constellation/core/log/log.hpp"
#include "constellation/core/networking/zmq_helpers.hpp"
#include "constellation/core/protocol/CSCP_definitions.hpp"
#include "constellation/satellite/exceptions.hpp"
#include "constellation/satellite/TransmitterSatellite.hpp"

using namespace constellation::config;
using namespace constellation::satellite;
using namespace std::chrono_literals;

namespace {
    constexpr unsigned tcb_slots = 4;
    constexpr unsigned max_module_id = 254; // 255 selects all devices in the Notice USB library.
    constexpr std::uint32_t buffer_count_register = 0x20000010;
    constexpr std::uint32_t waveform_data_address = 0x40000000;
    constexpr std::uint32_t run_control_register = 0x20000000;
    constexpr unsigned kibibyte = 1024;
    constexpr unsigned pedestal_tolerance = 500;
    constexpr auto module_configuration_retry_delay = 3s;

    unsigned checked_setting(Section& section, std::string_view key, unsigned default_value, unsigned min, unsigned max) {
        const auto value = section.get<unsigned>(key, default_value);
        if(value < min || value > max) {
            throw InvalidValueError(section, key, "Expected " + std::to_string(min) + " to " + std::to_string(max));
        }
        return value;
    }

    void check_usb(int status, std::string_view operation, std::uint8_t id) {
        if(status != 0) {
            throw CommunicationError(std::string(operation) + " for NKFADC500 module " + std::to_string(id) +
                                     " failed with USB status " + std::to_string(status));
        }
    }

    unsigned hardware_run_number(std::string_view run_identifier) {
        const auto pos = run_identifier.rfind('_');
        const auto number = pos == std::string_view::npos ? run_identifier : run_identifier.substr(pos + 1);
        unsigned result {};
        const auto end = number.data() + number.size();
        const auto parsed = std::from_chars(number.data(), end, result);
        if(parsed.ec != std::errc {} || parsed.ptr != end || result > 0xFFFF) {
            throw SatelliteError("Use a numeric run identifier or a numeric suffix such as beam_42 (0 to 65535)");
        }
        return result;
    }
} // namespace

NKFADC500Satellite::NKFADC500Satellite(std::string_view type, std::string_view name, std::string_view version)
    : TransmitterSatellite(type, name, version) {}

NKFADC500Satellite::~NKFADC500Satellite() {
    close_hardware();
}

void NKFADC500Satellite::initializing(Configuration& config) {
    config.getSection("_data", {}).setDefault("queue_size", 128U);
    auto& readout = config.getSection("readout", {});
    poll_interval_ = std::chrono::milliseconds(checked_setting(readout, "poll_interval_ms", 1, 1, 1000));
    drain_timeout_ = std::chrono::milliseconds(checked_setting(readout, "drain_timeout_ms", 1000, 0, 60000));
    max_read_kib_ = checked_setting(readout, "max_read_kib", 256, 1, 10240);
    monitor_port_ = checked_setting(readout, "monitor_port", 0, 0, 65535);

    auto& tcb = config.getSection("minitcb", {});
    tcb_ip_ = tcb.get<std::string>("ip_address", "192.168.0.2");
    tcb_coincidence_width_ = checked_setting(tcb, "coincidence_width_ns", 32, 8, 32760);
    tcb_multiplicity_ = checked_setting(tcb, "multiplicity_threshold", 1, 1, 255);
    tcb_prescale_ = checked_setting(tcb, "trigger_prescale", 1, 1, 65535);
    tcb_pedestal_interval_ = checked_setting(tcb, "pedestal_interval_ms", 1, 0, 0xFFFFFF);
    const auto self = tcb.get<bool>("self_trigger", true);
    const auto pedestal = tcb.get<bool>("pedestal_trigger", false);
    const auto software = tcb.get<bool>("software_trigger", false);
    const auto external = tcb.get<bool>("external_trigger", true);
    tcb_trigger_mask_ = (external ? 8U : 0U) | (software ? 4U : 0U) | (pedestal ? 2U : 0U) | (self ? 1U : 0U);

    modules_.clear();
    auto& modules = config.getSection("modules");
    const auto module_keys = modules.getKeys();
    if(module_keys.empty() || module_keys.size() > tcb_slots) {
        throw InvalidValueError(config, "modules", "Configure one to four NKFADC500 modules");
    }

    for(const auto& key : module_keys) {
        auto& settings = modules.getSection(key);
        const auto id = settings.get<unsigned>("id");
        if(id == 0 || id > max_module_id || std::ranges::any_of(modules_, [id](const auto& m) { return m.id == id; })) {
            throw InvalidValueError(settings, "id", "Expected a unique module ID from 1 to 254");
        }
        const auto length = checked_setting(settings, "recording_length", 4, 1, 256);
        if((length & (length - 1)) != 0) {
            throw InvalidValueError(settings, "recording_length", "Expected a power of two in units of 128 ns");
        }
        const auto local = settings.get<bool>("local_trigger", true);
        if(local && !self) {
            throw InvalidValueError(settings, "local_trigger", "Requires minitcb.self_trigger");
        }
        Module module {
            static_cast<std::uint8_t>(id), length, checked_setting(settings, "trigger_lut", 0x8888, 0, 0xFFFF), local, {}};

        auto& channels = settings.getSection("channels", {});
        for(std::size_t i = 0; i < module.channels.size(); ++i) {
            auto& channel = channels.getSection("channel_" + std::to_string(i + 1), {});
            module.channels.at(i) = {
                checked_setting(channel, "adc_mode", 1, 0, 1),
                checked_setting(channel, "coincidence_width_ns", 32, 8, 32760),
                checked_setting(channel, "adc_offset", 500, 0, 4095),
                checked_setting(channel, "delay_ns", 0, 0, 31992),
                checked_setting(channel, "deadtime_ns", 20, 0, 8355840),
                checked_setting(channel, "pulse_count_interval_ns", 32, 32, 8160),
                checked_setting(channel, "pulse_count_threshold", 1, 1, 15),
                channel.get<bool>("positive_polarity", false),
                checked_setting(channel, "peak_sum_width_ns", 2, 2, 16382),
                checked_setting(channel, "pulse_width_threshold_ns", 2, 2, 1022),
                checked_setting(channel, "threshold", 100, 1, 4095),
                checked_setting(channel, "trigger_mode", 1, 0, 15),
            };
        }
        modules_.push_back(module);
    }
}

void NKFADC500Satellite::launching() {
    connect_tcb();
    try {
        MINITCB_V2stop(tcb_handle_);
        MINITCB_V2reset(tcb_handle_);
        MINITCB_V2write_CW(tcb_handle_, 0, 1, tcb_coincidence_width_);
        MINITCB_V2write_MTHR(tcb_handle_, tcb_multiplicity_);
        MINITCB_V2write_PSCALE(tcb_handle_, tcb_prescale_);
        MINITCB_V2write_PTRIG(tcb_handle_, tcb_pedestal_interval_);
        MINITCB_V2write_TRIGENABLE(tcb_handle_, 0, tcb_trigger_mask_);
        try {
            configure_modules(true);
        } catch(const CommunicationError& error) {
            LOG(WARNING) << error.what() << ". Retrying module configuration in "
                         << module_configuration_retry_delay.count() << " s";
            std::this_thread::sleep_for(module_configuration_retry_delay);
            configure_modules(false);
        }
    } catch(...) {
        close_hardware();
        throw;
    }
    close_hardware();
    needs_relaunch_ = false;
    if(monitor_port_ != 0) {
        try {
            // PUB drops messages for slow viewers without delaying the CDTP writer.
            monitor_socket_.emplace(*constellation::networking::global_zmq_context(), zmq::socket_type::pub);
            monitor_socket_->set(zmq::sockopt::linger, 0);
            monitor_socket_->set(zmq::sockopt::sndhwm, 16);
            monitor_socket_->bind("tcp://127.0.0.1:" + std::to_string(monitor_port_));
            LOG(INFO) << "Waveform monitor feed listening on 127.0.0.1:" << monitor_port_;
        } catch(const zmq::error_t& error) {
            monitor_socket_.reset();
            LOG(WARNING) << "Could not open waveform monitor feed: " << error.what();
        }
    }
}

void NKFADC500Satellite::landing() {
    monitor_socket_.reset();
}

void NKFADC500Satellite::publish_monitor(std::string_view header, zmq::const_buffer payload) {
    if(!monitor_socket_) {
        return;
    }
    try {
        const auto flags = zmq::send_flags::dontwait;
        if(payload.size() == 0) {
            monitor_socket_->send(zmq::buffer(header), flags);
        } else if(monitor_socket_->send(zmq::buffer(header), flags | zmq::send_flags::sndmore)) {
            monitor_socket_->send(payload, flags);
        }
    } catch(const zmq::error_t& error) {
        monitor_socket_.reset();
        LOG(WARNING) << "Waveform monitor feed closed: " << error.what();
    }
}

void NKFADC500Satellite::configure_modules(bool require_pedestal_match) const {
    const auto links = MINITCB_V2read_LNSTAT(tcb_handle_);
    std::vector<unsigned long> linked_ids;
    for(unsigned slot = 1; slot <= tcb_slots; ++slot) {
        if((links & (1UL << (slot - 1))) != 0) {
            const auto id = MINITCB_V2read_MIDS(tcb_handle_, slot);
            if(std::ranges::find(linked_ids, id) != linked_ids.end()) {
                throw CommunicationError("Duplicate module ID " + std::to_string(id) + " on miniTCB");
            }
            linked_ids.push_back(id);
            LOG(INFO) << "Found NKFADC500 module " << id << " on miniTCB slot " << slot;
        }
    }
    if(linked_ids.size() != modules_.size() || !std::ranges::all_of(modules_, [&linked_ids](const auto& module) {
           return std::ranges::find(linked_ids, module.id) != linked_ids.end();
       })) {
        throw CommunicationError("Configured module IDs do not match the NKFADC500 modules linked to miniTCB");
    }

    for(const auto& module : modules_) {
        const auto id = module.id;
        MINITCB_V2write_DRAMON(tcb_handle_, id, 1);
        MINITCB_V2write_RL(tcb_handle_, id, module.recording_length);
        MINITCB_V2write_TLT(tcb_handle_, id, module.trigger_lut);
        MINITCB_V2write_TRIGENABLE(tcb_handle_, id, module.local_trigger);
        for(std::size_t i = 0; i < module.channels.size(); ++i) {
            const auto ch = i + 1;
            const auto& settings = module.channels.at(i);
            MINITCB_V2write_AMODE(tcb_handle_, id, ch, settings.adc_mode);
            MINITCB_V2write_CW(tcb_handle_, id, ch, settings.coincidence_width_ns);
            MINITCB_V2write_DACOFF(tcb_handle_, id, ch, settings.adc_offset);
            MINITCB_V2measure_PED(tcb_handle_, id, ch);
            MINITCB_V2write_DLY(tcb_handle_, id, ch, settings.delay_ns);
            MINITCB_V2write_DT(tcb_handle_, id, ch, settings.deadtime_ns);
            MINITCB_V2write_PCI(tcb_handle_, id, ch, settings.pulse_count_interval_ns);
            MINITCB_V2write_PCT(tcb_handle_, id, ch, settings.pulse_count_threshold);
            MINITCB_V2write_POL(tcb_handle_, id, ch, settings.positive_polarity);
            MINITCB_V2write_PSW(tcb_handle_, id, ch, settings.peak_sum_width_ns);
            MINITCB_V2write_PWT(tcb_handle_, id, ch, settings.pulse_width_threshold_ns);
            MINITCB_V2write_THR(tcb_handle_, id, ch, settings.threshold);
            MINITCB_V2write_TM(tcb_handle_, id, ch, settings.trigger_mode);
            MINITCB_V2write_ZEROSUP(tcb_handle_, id, ch, 0);
        }
        MINITCB_V2_ADCALIGN_DRAM(tcb_handle_, id);
        if(MINITCB_V2read_RL(tcb_handle_, id) != module.recording_length ||
           MINITCB_V2read_TLT(tcb_handle_, id) != module.trigger_lut) {
            throw CommunicationError("Configuration readback mismatch for NKFADC500 module " + std::to_string(id));
        }
    }

    for(const auto& module : modules_) {
        const auto id = module.id;
        for(std::size_t ch = 1; ch <= module.channels.size(); ++ch) {
            const auto offset = MINITCB_V2read_DACOFF(tcb_handle_, id, ch);
            const auto pedestal = MINITCB_V2read_PED(tcb_handle_, id, ch);
            if(std::max(offset, pedestal) - std::min(offset, pedestal) > pedestal_tolerance) {
                const auto message = "NKFADC500 module " + std::to_string(id) + " channel " + std::to_string(ch) +
                                     " ADC offset " + std::to_string(offset) + " and pedestal " +
                                     std::to_string(pedestal) + " differ by more than " +
                                     std::to_string(pedestal_tolerance) + " ADC counts";
                if(require_pedestal_match) {
                    throw CommunicationError(message);
                }
                LOG(WARNING) << message << " after retry";
            }
        }
    }
}

void NKFADC500Satellite::connect_tcb() {
    tcb_handle_ = MINITCB_V2open(tcb_ip_.data());
    if(tcb_handle_ < 0) {
        throw CommunicationError("Could not connect to miniTCB V2 at " + tcb_ip_);
    }
}

void NKFADC500Satellite::starting(std::string_view run_identifier) {
    if(needs_relaunch_) {
        throw SatelliteError("Land and launch the NKFADC500 again after the readout drain timed out");
    }

    const auto run_number = hardware_run_number(run_identifier);
    open_modules_.reserve(modules_.size());
    connect_tcb();
    try {
        MINITCB_V2write_RUNNO(tcb_handle_, run_number);
        if(MINITCB_V2read_RUNNO(tcb_handle_) != run_number) {
            throw CommunicationError("miniTCB run number readback mismatch");
        }
        const auto usb_status = libusb_init(&usb_context_);
        if(usb_status != 0) {
            usb_context_ = nullptr;
            throw CommunicationError("Could not initialize libusb, status " + std::to_string(usb_status));
        }
        for(const auto& module : modules_) {
            const auto id = module.id;
            check_usb(USB3Open(NKFADC500_VENDOR_ID, NKFADC500_PRODUCT_ID, id, usb_context_), "Open USB device", id);
            const auto claim = USB3ClaimInterface(NKFADC500_VENDOR_ID, NKFADC500_PRODUCT_ID, id, 0);
            if(claim != 0) {
                USB3Close(NKFADC500_VENDOR_ID, NKFADC500_PRODUCT_ID, id);
                check_usb(claim, "Claim USB interface", id);
            }
            open_modules_.push_back(id);
            check_usb(
                USB3Write(NKFADC500_VENDOR_ID, NKFADC500_PRODUCT_ID, id, run_control_register, 8), "Start acquisition", id);
        }
        setBORTag("hardware_run_number", run_number);
        setBORTag("data_format", std::string("NKFADC500_RAW"));
    } catch(...) {
        close_hardware();
        throw;
    }
}

void NKFADC500Satellite::running(const std::stop_token& stop_token) {
    if(stop_token.stop_requested()) {
        return;
    }

    // The framework sends BOR before entering running().
    if(monitor_socket_) {
        publish_monitor("BOR " + getCanonicalName() + " " + std::string(getRunIdentifier()));
    }
    triggers_started_ = true;
    MINITCB_V2start(tcb_handle_);
    try {
        while(!stop_token.stop_requested()) {
            bool received = false;
            for(const auto id : open_modules_) {
                if(stop_token.stop_requested() || !canSendRecord()) {
                    break;
                }
                received |= read_module(id);
            }
            if(!received) {
                std::this_thread::sleep_for(poll_interval_);
            }
        }
    } catch(...) {
        close_hardware();
        throw;
    }
}

bool NKFADC500Satellite::read_module(std::uint8_t id) {
    // Use the same USB registers as NKFADC500read_BCOUNT/read_DATA so transfer failures can be checked.
    std::array<unsigned char, 4> count_bytes {};
    check_usb(USB3Read(NKFADC500_VENDOR_ID, NKFADC500_PRODUCT_ID, id, 1, buffer_count_register, count_bytes.data()),
              "Read buffer count",
              id);
    const auto count = std::uint32_t {count_bytes[0]} | (std::uint32_t {count_bytes[1]} << 8) |
                       (std::uint32_t {count_bytes[2]} << 16) | (std::uint32_t {count_bytes[3]} << 24);
    if(count == 0) {
        return false;
    }
    const auto read_kib = std::min(count, max_read_kib_);
    std::vector<unsigned char> data(static_cast<std::size_t>(read_kib) * kibibyte);
    check_usb(
        USB3Read(
            NKFADC500_VENDOR_ID, NKFADC500_PRODUCT_ID, id, read_kib * (kibibyte / 4), waveform_data_address, data.data()),
        "Read waveform data",
        id);

    auto record = newDataRecord();
    record.addTag("module_id", id);
    record.addTag("buffer_count_kib", read_kib);
    if(monitor_socket_) {
        publish_monitor("DATA " + std::to_string(record.getSequenceNumber()) + " " + std::to_string(id),
                        zmq::buffer(data));
    }
    record.addBlock(std::move(data));
    sendDataRecord(std::move(record));
    return true;
}

void NKFADC500Satellite::stopping() {
    const auto was_running = triggers_started_;
    stop_triggers();

    // Drain the complete buffers still reported by the digitizers after triggers stop.
    if(was_running) {
        const auto deadline = std::chrono::steady_clock::now() + drain_timeout_;
        try {
            while(std::chrono::steady_clock::now() < deadline) {
                bool received = false;
                bool queue_full = false;
                for(const auto id : open_modules_) {
                    if(!canSendRecord()) {
                        queue_full = true;
                        break;
                    }
                    received |= read_module(id);
                }
                if(!received && !queue_full) {
                    publish_monitor("EOR");
                    close_hardware();
                    return;
                }
                if(queue_full) {
                    std::this_thread::sleep_for(poll_interval_);
                }
            }
            if(drain_timeout_ > 0ms) {
                markRunTainted();
                needs_relaunch_ = true;
                LOG(WARNING) << "Timed out draining NKFADC500 data after stopping triggers";
            }
        } catch(...) {
            close_hardware();
            throw;
        }
    }
    publish_monitor("EOR");
    close_hardware();
}

void NKFADC500Satellite::failure(constellation::protocol::CSCP::State /*previous_state*/, std::string_view /*reason*/) {
    monitor_socket_.reset();
    close_hardware();
}

void NKFADC500Satellite::stop_triggers() noexcept {
    if(triggers_started_) {
        MINITCB_V2stop(tcb_handle_);
        triggers_started_ = false;
    }
}

void NKFADC500Satellite::close_hardware() noexcept {
    stop_triggers();
    for(const auto id : open_modules_) {
        USB3Write(NKFADC500_VENDOR_ID, NKFADC500_PRODUCT_ID, id, run_control_register, 0);
        USB3ReleaseInterface(NKFADC500_VENDOR_ID, NKFADC500_PRODUCT_ID, id, 0);
        USB3Close(NKFADC500_VENDOR_ID, NKFADC500_PRODUCT_ID, id);
    }
    open_modules_.clear();
    if(usb_context_ != nullptr) {
        libusb_exit(usb_context_);
        usb_context_ = nullptr;
    }
    if(tcb_handle_ >= 0) {
        MINITCB_V2close(tcb_handle_);
        tcb_handle_ = -1;
    }
}
