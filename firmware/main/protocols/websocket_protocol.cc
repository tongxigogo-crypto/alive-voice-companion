#include "websocket_protocol.h"
#include "application.h"
#include "board.h"
#include "protocols/lan_discovery.h"
#include "settings.h"
#include "system_info.h"

#include <esp_log.h>
#include <arpa/inet.h>
#include <cJSON.h>
#include <cstring>
#include "assets/lang_config.h"

#define TAG "WS"

WebsocketProtocol::WebsocketProtocol() { event_group_handle_ = xEventGroupCreate(); }

WebsocketProtocol::~WebsocketProtocol() {
    CancelOpenAudioChannel();
    std::shared_ptr<WebSocket> websocket;
    {
        std::lock_guard<std::mutex> lock(websocket_mutex_);
        websocket = std::move(websocket_);
    }
    // Destroy the transport while the event group is still valid. Its
    // callbacks can otherwise race ParseServerHello during teardown.
    websocket.reset();
    vEventGroupDelete(event_group_handle_);
}

bool WebsocketProtocol::Start() {
    // Only connect to server when audio channel is needed
    return true;
}

bool WebsocketProtocol::SendAudio(std::unique_ptr<AudioStreamPacket> packet) {
    std::shared_ptr<WebSocket> websocket;
    {
        std::lock_guard<std::mutex> lock(websocket_mutex_);
        websocket = websocket_;
    }
    if (websocket == nullptr || !websocket->IsConnected()) {
        return false;
    }

    if (version_ == 2) {
        std::string serialized;
        serialized.resize(sizeof(BinaryProtocol2) + packet->payload.size());
        auto bp2 = (BinaryProtocol2*)serialized.data();
        bp2->version = htons(version_);
        bp2->type = 0;
        bp2->reserved = 0;
        bp2->timestamp = htonl(packet->timestamp);
        bp2->payload_size = htonl(packet->payload.size());
        memcpy(bp2->payload, packet->payload.data(), packet->payload.size());

        return websocket->Send(serialized.data(), serialized.size(), true);
    } else if (version_ == 3) {
        std::string serialized;
        serialized.resize(sizeof(BinaryProtocol3) + packet->payload.size());
        auto bp3 = (BinaryProtocol3*)serialized.data();
        bp3->type = 0;
        bp3->reserved = 0;
        bp3->payload_size = htons(packet->payload.size());
        memcpy(bp3->payload, packet->payload.data(), packet->payload.size());

        return websocket->Send(serialized.data(), serialized.size(), true);
    } else {
        return websocket->Send(packet->payload.data(), packet->payload.size(), true);
    }
}

bool WebsocketProtocol::SendText(const std::string& text) {
    std::shared_ptr<WebSocket> websocket;
    {
        std::lock_guard<std::mutex> lock(websocket_mutex_);
        websocket = websocket_;
    }
    if (websocket == nullptr || !websocket->IsConnected()) {
        return false;
    }

    if (!websocket->Send(text)) {
        ESP_LOGE(TAG, "Failed to send text: %s", text.c_str());
        SetError(Lang::Strings::SERVER_ERROR);
        return false;
    }

    return true;
}

bool WebsocketProtocol::IsAudioChannelOpened() const {
    std::shared_ptr<WebSocket> websocket;
    {
        std::lock_guard<std::mutex> lock(websocket_mutex_);
        websocket = websocket_;
    }
    return published_epoch_.load(std::memory_order_acquire) == ConnectionEpoch() &&
           websocket != nullptr && websocket->IsConnected() && !error_occurred_ && !IsTimeout();
}

void WebsocketProtocol::CloseAudioChannel(bool send_goodbye) {
    (void)send_goodbye;  // Websocket doesn't need to send goodbye message
    CancelOpenAudioChannel();
    std::shared_ptr<WebSocket> websocket;
    {
        std::lock_guard<std::mutex> lock(websocket_mutex_);
        websocket = std::move(websocket_);
    }
    websocket.reset();
}

void WebsocketProtocol::CancelOpenAudioChannel() {
    // Invalidate the transport epoch before waking the open worker so late
    // data, hello, and close callbacks cannot reach the next session.
    BeginConnectionAttempt();
    open_cancelled_.store(true, std::memory_order_release);
    if (event_group_handle_ != nullptr) {
        xEventGroupSetBits(event_group_handle_, WEBSOCKET_PROTOCOL_OPEN_CANCEL_EVENT);
    }
}

void WebsocketProtocol::OnAudioChannelOpenReserved(uint64_t reservation_epoch) {
    (void)reservation_epoch;
    open_cancelled_.store(false, std::memory_order_release);
    if (event_group_handle_ != nullptr) {
        xEventGroupClearBits(event_group_handle_, WEBSOCKET_PROTOCOL_SERVER_HELLO_EVENT |
                                                      WEBSOCKET_PROTOCOL_OPEN_CANCEL_EVENT);
    }
}

bool WebsocketProtocol::OpenAudioChannel() {
    return OpenAudioChannelForEpoch(ReserveAudioChannelOpen());
}

bool WebsocketProtocol::OpenAudioChannelForEpoch(uint64_t reservation_epoch) {
    bool expected = false;
    if (!open_in_progress_.compare_exchange_strong(expected, true, std::memory_order_acq_rel)) {
        ESP_LOGW(TAG, "OpenAudioChannel already in progress");
        return false;
    }
    struct OpenGuard {
        std::atomic<bool>& in_progress;
        ~OpenGuard() { in_progress.store(false, std::memory_order_release); }
    } guard{open_in_progress_};

    if (!IsAudioChannelOpenReservationValid(reservation_epoch) ||
        open_cancelled_.load(std::memory_order_acquire)) {
        return false;
    }
    const uint64_t epoch = reservation_epoch;

    // Quiesce the previous receiver on this worker before a new hello can
    // update shared session metadata. Never join while holding the main/audio mutex.
    std::shared_ptr<WebSocket> retired;
    {
        std::lock_guard<std::mutex> lock(websocket_mutex_);
        retired = std::move(websocket_);
    }
    retired.reset();
    if (!IsAudioChannelOpenReservationValid(epoch))
        return false;

    Settings settings("websocket", false);
    std::string url = settings.GetString("url");
    std::string token = settings.GetString("token");
    int version = settings.GetInt("version");
    if (version != 0) {
        version_ = version;
    }

    error_occurred_ = false;

    auto network = Board::GetInstance().GetNetwork();
    auto create_configured_ws = [&]() -> std::shared_ptr<WebSocket> {
        auto websocket_owner = network->CreateWebSocket(1);
        if (websocket_owner == nullptr) {
            ESP_LOGE(TAG, "Failed to create websocket");
            return nullptr;
        }
        std::shared_ptr<WebSocket> websocket = std::move(websocket_owner);

        std::string auth_token = token;
        if (!auth_token.empty()) {
            // If token not has a space, add "Bearer " prefix
            if (auth_token.find(" ") == std::string::npos) {
                auth_token = "Bearer " + auth_token;
            }
            websocket->SetHeader("Authorization", auth_token.c_str());
        }
        websocket->SetHeader("Protocol-Version", std::to_string(version_).c_str());
        websocket->SetHeader("Device-Id", SystemInfo::GetMacAddress().c_str());
        websocket->SetHeader("Client-Id", Board::GetInstance().GetUuid().c_str());

    websocket->OnData([this, epoch](const char* data, size_t len, bool binary) {
        if (epoch != connection_epoch()) {
            return;
        }
        if (binary) {
            if (on_incoming_audio_epoch_ != nullptr || on_incoming_audio_ != nullptr) {
                if (version_ == 2) {
                    BinaryProtocol2* bp2 = (BinaryProtocol2*)data;
                    bp2->version = ntohs(bp2->version);
                    bp2->type = ntohs(bp2->type);
                    bp2->timestamp = ntohl(bp2->timestamp);
                    bp2->payload_size = ntohl(bp2->payload_size);
                    auto payload = (uint8_t*)bp2->payload;
                    auto packet = std::make_unique<AudioStreamPacket>(AudioStreamPacket{
                        .sample_rate = server_sample_rate_,
                        .frame_duration = server_frame_duration_,
                        .timestamp = bp2->timestamp,
                        .payload = std::vector<uint8_t>(payload, payload + bp2->payload_size)});
                    if (on_incoming_audio_epoch_ != nullptr) {
                        on_incoming_audio_epoch_(epoch, std::move(packet));
                    } else {
                        on_incoming_audio_(std::move(packet));
                    }
                } else if (version_ == 3) {
                    BinaryProtocol3* bp3 = (BinaryProtocol3*)data;
                    bp3->type = bp3->type;
                    bp3->payload_size = ntohs(bp3->payload_size);
                    auto payload = (uint8_t*)bp3->payload;
                    auto packet = std::make_unique<AudioStreamPacket>(AudioStreamPacket{
                        .sample_rate = server_sample_rate_,
                        .frame_duration = server_frame_duration_,
                        .timestamp = 0,
                        .payload = std::vector<uint8_t>(payload, payload + bp3->payload_size)});
                    if (on_incoming_audio_epoch_ != nullptr) {
                        on_incoming_audio_epoch_(epoch, std::move(packet));
                    } else {
                        on_incoming_audio_(std::move(packet));
                    }
                } else {
                    auto packet = std::make_unique<AudioStreamPacket>(AudioStreamPacket{
                        .sample_rate = server_sample_rate_,
                        .frame_duration = server_frame_duration_,
                        .timestamp = 0,
                        .payload = std::vector<uint8_t>((uint8_t*)data, (uint8_t*)data + len)});
                    if (on_incoming_audio_epoch_ != nullptr) {
                        on_incoming_audio_epoch_(epoch, std::move(packet));
                    } else {
                        on_incoming_audio_(std::move(packet));
                    }
                }
            }
        } else {
            // Parse JSON data
            auto root = cJSON_ParseWithLength(data, len);
            auto type = cJSON_GetObjectItem(root, "type");
            if (cJSON_IsString(type)) {
                if (strcmp(type->valuestring, "hello") == 0) {
                    ParseServerHello(root);
                } else {
                    if (on_incoming_json_epoch_ != nullptr) {
                        on_incoming_json_epoch_(epoch, root);
                    } else if (on_incoming_json_ != nullptr) {
                        on_incoming_json_(root);
                    }
                }
            } else {
                ESP_LOGE(TAG, "Missing message type, data: %s", std::string(data, len).c_str());
            }
            cJSON_Delete(root);
        }
        last_incoming_time_ = std::chrono::steady_clock::now();
    });

    websocket->OnDisconnected([this, epoch]() {
        ESP_LOGI(TAG, "Websocket disconnected");
        if (epoch != connection_epoch()) {
            return;
        }
        if (on_audio_channel_closed_epoch_ != nullptr) {
            on_audio_channel_closed_epoch_(epoch);
        }
        if (on_audio_channel_closed_ != nullptr) {
            on_audio_channel_closed_();
        }
    });
        return websocket;
    };

    std::shared_ptr<WebSocket> websocket = create_configured_ws();
    if (websocket == nullptr) {
        return false;
    }

    ESP_LOGI(TAG, "Connecting to websocket server: %s with version: %d", url.c_str(), version_);
    if (open_cancelled_.load(std::memory_order_acquire) ||
        !IsAudioChannelOpenReservationValid(epoch)) {
        return false;
    }
    auto connected = websocket->Connect(url.c_str());
    if (!connected && !open_cancelled_.load(std::memory_order_acquire) &&
        IsAudioChannelOpenReservationValid(epoch) && xiaozhi::IsLocalLanUrl(url)) {
        xiaozhi::LanDiscoveryResult found;
        if (xiaozhi::DiscoverLanServer(found)) {
            if (!found.ota_url.empty()) {
                Settings wifi_settings("wifi", true);
                if (wifi_settings.GetString("ota_url") != found.ota_url) {
                    wifi_settings.SetString("ota_url", found.ota_url);
                }
            }
            if (!found.ws_url.empty() && found.ws_url != url) {
                Settings ws_settings("websocket", true);
                ws_settings.SetString("url", found.ws_url);
                url = found.ws_url;
                websocket.reset();
                websocket = create_configured_ws();
                if (websocket == nullptr) {
                    return false;
                }
                ESP_LOGI(TAG, "Retrying websocket server via LAN discovery: %s", url.c_str());
                connected = websocket->Connect(url.c_str());
            }
        }
    }
    if (!connected) {
        ESP_LOGE(TAG, "Failed to connect to websocket server: %s",
                 connected.error().ToString().c_str());
        SetError(Lang::Strings::SERVER_NOT_CONNECTED, url);
        return false;
    }
    if (open_cancelled_.load(std::memory_order_acquire) ||
        !IsAudioChannelOpenReservationValid(epoch)) {
        return false;
    }

    // Send hello message to describe the client
    auto message = GetHelloMessage();
    if (!websocket->Send(message)) {
        ESP_LOGE(TAG, "Failed to send text: %s", message.c_str());
        SetError(Lang::Strings::SERVER_ERROR);
        return false;
    }

    // Wait in bounded slices so CancelOpenAudioChannel can stop a recovery
    // attempt without blocking the main or audio task for the full 10 seconds.
    EventBits_t bits = 0;
    for (int i = 0; i < 100; ++i) {
        bits = xEventGroupWaitBits(
            event_group_handle_,
            WEBSOCKET_PROTOCOL_SERVER_HELLO_EVENT | WEBSOCKET_PROTOCOL_OPEN_CANCEL_EVENT, pdTRUE,
            pdFALSE, pdMS_TO_TICKS(100));
        if ((bits & WEBSOCKET_PROTOCOL_OPEN_CANCEL_EVENT) != 0 ||
            open_cancelled_.load(std::memory_order_acquire) ||
            !IsAudioChannelOpenReservationValid(epoch)) {
            return false;
        }
        if ((bits & WEBSOCKET_PROTOCOL_SERVER_HELLO_EVENT) != 0) {
            break;
        }
    }
    if ((bits & WEBSOCKET_PROTOCOL_SERVER_HELLO_EVENT) == 0 ||
        open_cancelled_.load(std::memory_order_acquire) ||
        !IsAudioChannelOpenReservationValid(epoch)) {
        ESP_LOGE(TAG, "Failed to receive server hello");
        SetError(Lang::Strings::SERVER_TIMEOUT);
        return false;
    }

    std::shared_ptr<WebSocket> previous;
    {
        std::lock_guard<std::mutex> lock(websocket_mutex_);
        if (open_cancelled_.load(std::memory_order_acquire) ||
            !IsAudioChannelOpenReservationValid(epoch)) {
            return false;
        }
        previous = std::move(websocket_);
        websocket_ = std::move(websocket);
        published_epoch_.store(epoch, std::memory_order_release);
    }
    // Joining the previous receive task must not hold a mutex used by main/audio.
    previous.reset();

    if (on_audio_channel_opened_ != nullptr) {
        on_audio_channel_opened_();
    }
    if (on_audio_channel_opened_epoch_ != nullptr) {
        on_audio_channel_opened_epoch_(epoch);
    }

    return true;
}

std::string WebsocketProtocol::GetHelloMessage() {
    // keys: message type, version, audio_params (format, sample_rate, channels)
    cJSON* root = cJSON_CreateObject();
    cJSON_AddStringToObject(root, "type", "hello");
    cJSON_AddNumberToObject(root, "version", version_);
    cJSON* features = cJSON_CreateObject();
#if CONFIG_USE_SERVER_AEC
    cJSON_AddBoolToObject(features, "aec", true);
#endif
    cJSON_AddBoolToObject(features, "mcp", true);
    cJSON_AddItemToObject(root, "features", features);
    AddTextFontCapabilities(root);
    cJSON_AddStringToObject(root, "transport", "websocket");
    cJSON* audio_params = cJSON_CreateObject();
    cJSON_AddStringToObject(audio_params, "format", "opus");
    cJSON_AddNumberToObject(audio_params, "sample_rate", 16000);
    cJSON_AddNumberToObject(audio_params, "channels", 1);
    cJSON_AddNumberToObject(audio_params, "frame_duration", OPUS_FRAME_DURATION_MS);
    cJSON_AddItemToObject(root, "audio_params", audio_params);
    auto json_str = cJSON_PrintUnformatted(root);
    std::string message(json_str);
    cJSON_free(json_str);
    cJSON_Delete(root);
    return message;
}

void WebsocketProtocol::ParseServerHello(const cJSON* root) {
    auto transport = cJSON_GetObjectItem(root, "transport");
    if (!cJSON_IsString(transport)) {
        ESP_LOGE(TAG, "Missing or non-string transport in server hello");
        return;
    }
    if (strcmp(transport->valuestring, "websocket") != 0) {
        ESP_LOGE(TAG, "Unsupported transport: %s", transport->valuestring);
        return;
    }

    auto session_id = cJSON_GetObjectItem(root, "session_id");
    if (cJSON_IsString(session_id)) {
        session_id_ = session_id->valuestring;
        ESP_LOGI(TAG, "Session ID: %s", session_id_.c_str());
    }

    auto audio_params = cJSON_GetObjectItem(root, "audio_params");
    if (cJSON_IsObject(audio_params)) {
        auto sample_rate = cJSON_GetObjectItem(audio_params, "sample_rate");
        if (cJSON_IsNumber(sample_rate)) {
            server_sample_rate_ = sample_rate->valueint;
        }
        auto frame_duration = cJSON_GetObjectItem(audio_params, "frame_duration");
        if (cJSON_IsNumber(frame_duration)) {
            server_frame_duration_ = frame_duration->valueint;
        }
    }

    xEventGroupSetBits(event_group_handle_, WEBSOCKET_PROTOCOL_SERVER_HELLO_EVENT);
}
