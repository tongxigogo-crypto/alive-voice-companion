#pragma once

#include <cstdint>

#include "protocols/lan_discovery_parser.h"

namespace xiaozhi {

constexpr uint16_t kDefaultLanDiscoveryPort = 8004;

// Broadcasts a lightweight UDP probe on the active Wi-Fi STA subnet to find
// an Alive Voice Companion server running with dynamic LAN IP.
bool DiscoverLanServer(LanDiscoveryResult& out,
                       int timeout_ms = 1200,
                       uint16_t port = kDefaultLanDiscoveryPort);

}  // namespace xiaozhi
