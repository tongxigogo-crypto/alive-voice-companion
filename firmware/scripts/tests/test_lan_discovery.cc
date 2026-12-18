#include "protocols/lan_discovery_parser.h"

#include <cassert>
#include <iostream>

int main() {
    using xiaozhi::ExtractUrlHost;
    using xiaozhi::IsLocalLanUrl;
    using xiaozhi::IsPrivateLanIpv4;
    using xiaozhi::LanDiscoveryResult;
    using xiaozhi::ParseLanDiscoveryResponse;

    // 1. Valid RFC1918 addresses
    assert(IsPrivateLanIpv4("192.168.0.106"));
    assert(IsPrivateLanIpv4("10.0.0.1"));
    assert(IsPrivateLanIpv4("172.16.0.1"));
    assert(IsPrivateLanIpv4("172.31.255.254"));

    // 2. Reject loopback, benchmark/VPN fake-ip, link-local, public, malformed
    assert(!IsPrivateLanIpv4("127.0.0.1"));
    assert(!IsPrivateLanIpv4("198.18.0.1"));
    assert(!IsPrivateLanIpv4("198.19.0.1"));
    assert(!IsPrivateLanIpv4("169.254.1.1"));
    assert(!IsPrivateLanIpv4("172.15.0.1"));
    assert(!IsPrivateLanIpv4("172.32.0.1"));
    assert(!IsPrivateLanIpv4("8.8.8.8"));
    assert(!IsPrivateLanIpv4("192.168.0.256"));
    assert(!IsPrivateLanIpv4("192.168.01.1"));
    assert(!IsPrivateLanIpv4("example.com"));
    assert(!IsPrivateLanIpv4(""));

    // 3. URL detection
    std::string scheme;
    std::string host;
    assert(ExtractUrlHost("http://192.168.0.106:8003/xiaozhi/ota/", scheme, host));
    assert(scheme == "http" && host == "192.168.0.106");
    assert(IsLocalLanUrl("http://192.168.0.106:8003/xiaozhi/ota/"));
    assert(IsLocalLanUrl("ws://10.1.2.3:8000/xiaozhi/v1/"));
    assert(!IsLocalLanUrl("https://192.168.0.106:8003/xiaozhi/ota/"));
    assert(!IsLocalLanUrl("wss://api.tenclass.net/xiaozhi/v1/"));
    assert(!IsLocalLanUrl("http://user@192.168.0.106:8003/"));
    assert(!IsLocalLanUrl("http://8.8.8.8:8003/"));

    // 4. Valid discovery payload
    LanDiscoveryResult res;
    const std::string valid =
        R"({"type":"alive_server","ota_url":"http://192.168.0.106:8003/xiaozhi/ota/","ws_url":"ws://192.168.0.106:8000/xiaozhi/v1/","http_port":8003,"ws_port":8000})";
    assert(ParseLanDiscoveryResponse(valid, "192.168.0.106", res));
    assert(res.host == "192.168.0.106");
    assert(res.ota_url == "http://192.168.0.106:8003/xiaozhi/ota/");
    assert(res.ws_url == "ws://192.168.0.106:8000/xiaozhi/v1/");

    // 5. Reject sender mismatch, public IP, scheme mismatch, wrong type, invalid JSON
    assert(!ParseLanDiscoveryResponse(valid, "192.168.0.107", res));
    assert(!ParseLanDiscoveryResponse(
        R"({"type":"alive_server","ota_url":"http://8.8.8.8:8003/xiaozhi/ota/","ws_url":"ws://8.8.8.8:8000/xiaozhi/v1/"})",
        "8.8.8.8", res));
    assert(!ParseLanDiscoveryResponse(
        R"({"type":"alive_server","ota_url":"https://192.168.0.106:8003/","ws_url":"ws://192.168.0.106:8000/"})",
        "192.168.0.106", res));
    assert(!ParseLanDiscoveryResponse(
        R"({"type":"alive_server","ota_url":"http://192.168.0.106:8003/","ws_url":"ws://192.168.0.107:8000/"})",
        "192.168.0.106", res));
    assert(!ParseLanDiscoveryResponse(
        R"({"type":"other","ota_url":"http://192.168.0.106:8003/","ws_url":"ws://192.168.0.106:8000/"})",
        "192.168.0.106", res));
    assert(!ParseLanDiscoveryResponse("NOT_JSON", "192.168.0.106", res));

    std::cout << "test_lan_discovery: ALL PASSED\n";
    return 0;
}
