#pragma once

#include <string>

namespace xiaozhi {

struct LanDiscoveryResult {
    std::string host;
    std::string ota_url;
    std::string ws_url;
};

// Returns true iff host is a strict decimal IPv4 address in RFC1918
// (10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16). Rejects loopback, link-local,
// benchmarking/VPN fake-ip (198.18.0.0/15), public IPs, and hostnames.
bool IsPrivateLanIpv4(const std::string& host);

// Extracts lowercased scheme and host (without optional :port) from url.
bool ExtractUrlHost(const std::string& url, std::string& out_scheme, std::string& out_host);

// Returns true iff url uses plain http:// or ws:// against an RFC1918 IPv4 host.
bool IsLocalLanUrl(const std::string& url);

// Validates and parses a JSON LAN discovery reply against the UDP peer IP.
bool ParseLanDiscoveryResponse(const std::string& payload,
                               const std::string& expected_sender_ip,
                               LanDiscoveryResult& out);

}  // namespace xiaozhi
