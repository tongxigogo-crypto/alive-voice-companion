#include "protocols/lan_discovery.h"

#include <arpa/inet.h>
#include <cerrno>
#include <cstring>
#include <esp_log.h>
#include <esp_netif.h>
#include <esp_timer.h>
#include <netinet/in.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <unistd.h>

namespace xiaozhi {
namespace {

constexpr const char* TAG = "LanDiscovery";
constexpr const char* kDiscoverProbe = "ALIVE_DISCOVER";
constexpr int64_t kSecondProbeDelayUs = 400000;

uint32_t ComputeSubnetBroadcast() {
    esp_netif_t* netif = esp_netif_get_handle_from_ifkey("WIFI_STA_DEF");
    if (netif == nullptr) {
        return 0;
    }
    esp_netif_ip_info_t ip_info = {};
    if (esp_netif_get_ip_info(netif, &ip_info) != ESP_OK) {
        return 0;
    }
    if (ip_info.ip.addr == 0 || ip_info.netmask.addr == 0) {
        return 0;
    }
    return (ip_info.ip.addr & ip_info.netmask.addr) | (~ip_info.netmask.addr);
}

void SendProbePair(int sock, uint32_t subnet_bcast_addr, uint16_t port) {
    sockaddr_in dst = {};
    dst.sin_family = AF_INET;
    dst.sin_port = htons(port);

    if (subnet_bcast_addr != 0 && subnet_bcast_addr != INADDR_BROADCAST) {
        dst.sin_addr.s_addr = subnet_bcast_addr;
        sendto(sock, kDiscoverProbe, std::strlen(kDiscoverProbe), 0,
               reinterpret_cast<const sockaddr*>(&dst), sizeof(dst));
    }

    dst.sin_addr.s_addr = htonl(INADDR_BROADCAST);
    sendto(sock, kDiscoverProbe, std::strlen(kDiscoverProbe), 0,
           reinterpret_cast<const sockaddr*>(&dst), sizeof(dst));
}

}  // namespace

bool DiscoverLanServer(LanDiscoveryResult& out, int timeout_ms, uint16_t port) {
    if (timeout_ms <= 0 || port == 0) {
        return false;
    }

    const int sock = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
    if (sock < 0) {
        ESP_LOGW(TAG, "Failed to open discovery socket: errno=%d", errno);
        return false;
    }

    int broadcast = 1;
    setsockopt(sock, SOL_SOCKET, SO_BROADCAST, &broadcast, sizeof(broadcast));

    timeval rcv_tv = {};
    rcv_tv.tv_sec = 0;
    rcv_tv.tv_usec = 250000;
    setsockopt(sock, SOL_SOCKET, SO_RCVTIMEO, &rcv_tv, sizeof(rcv_tv));

    sockaddr_in bind_addr = {};
    bind_addr.sin_family = AF_INET;
    bind_addr.sin_addr.s_addr = htonl(INADDR_ANY);
    bind_addr.sin_port = 0;
    if (bind(sock, reinterpret_cast<const sockaddr*>(&bind_addr), sizeof(bind_addr)) < 0) {
        ESP_LOGW(TAG, "Failed to bind discovery socket: errno=%d", errno);
        close(sock);
        return false;
    }

    const uint32_t subnet_bcast = ComputeSubnetBroadcast();
    const int64_t start_us = esp_timer_get_time();
    const int64_t deadline_us = start_us + static_cast<int64_t>(timeout_ms) * 1000LL;
    bool second_sent = false;

    SendProbePair(sock, subnet_bcast, port);

    char buf[512];
    while (esp_timer_get_time() < deadline_us) {
        if (!second_sent && esp_timer_get_time() - start_us >= kSecondProbeDelayUs) {
            SendProbePair(sock, subnet_bcast, port);
            second_sent = true;
        }

        sockaddr_in src_addr = {};
        socklen_t src_len = sizeof(src_addr);
        const ssize_t n = recvfrom(sock, buf, sizeof(buf) - 1, 0,
                                   reinterpret_cast<sockaddr*>(&src_addr), &src_len);
        if (n <= 0) {
            continue;
        }
        buf[n] = '\0';

        char ip_buf[INET_ADDRSTRLEN] = {};
        if (inet_ntop(AF_INET, &src_addr.sin_addr, ip_buf, sizeof(ip_buf)) == nullptr) {
            continue;
        }
        const std::string sender_ip(ip_buf);
        if (!IsPrivateLanIpv4(sender_ip)) {
            continue;
        }

        if (ParseLanDiscoveryResponse(std::string(buf, static_cast<size_t>(n)), sender_ip, out)) {
            ESP_LOGI(TAG, "Discovered LAN server: ota=%s ws=%s",
                     out.ota_url.c_str(), out.ws_url.c_str());
            close(sock);
            return true;
        }
    }

    ESP_LOGD(TAG, "No LAN server response within %dms", timeout_ms);
    close(sock);
    return false;
}

}  // namespace xiaozhi
