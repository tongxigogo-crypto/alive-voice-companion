#include "protocols/lan_discovery_parser.h"

#include <cctype>
#include <cstdint>

namespace xiaozhi {
namespace {

std::string TrimWhitespace(const std::string& text) {
    size_t start = 0;
    while (start < text.size() && std::isspace(static_cast<unsigned char>(text[start]))) {
        ++start;
    }
    size_t end = text.size();
    while (end > start && std::isspace(static_cast<unsigned char>(text[end - 1]))) {
        --end;
    }
    return text.substr(start, end - start);
}

std::string ToLowerAscii(const std::string& text) {
    std::string out;
    out.reserve(text.size());
    for (unsigned char ch : text) {
        out.push_back(static_cast<char>(std::tolower(ch)));
    }
    return out;
}

bool ParseIpv4Octet(const std::string& part, uint8_t& out) {
    if (part.empty() || part.size() > 3) {
        return false;
    }
    if (part.size() > 1 && part[0] == '0') {
        return false;
    }
    int value = 0;
    for (unsigned char ch : part) {
        if (!std::isdigit(ch)) {
            return false;
        }
        value = value * 10 + (ch - '0');
    }
    if (value < 0 || value > 255) {
        return false;
    }
    out = static_cast<uint8_t>(value);
    return true;
}

bool ParsePrivateIpv4Octets(const std::string& host, uint8_t octets[4]) {
    size_t start = 0;
    for (int idx = 0; idx < 4; ++idx) {
        const size_t dot = host.find('.', start);
        if (idx < 3 && dot == std::string::npos) {
            return false;
        }
        if (idx == 3 && dot != std::string::npos) {
            return false;
        }
        const std::string part = (idx < 3) ? host.substr(start, dot - start) : host.substr(start);
        if (!ParseIpv4Octet(part, octets[idx])) {
            return false;
        }
        start = dot + 1;
    }
    if (octets[0] == 10) {
        return true;
    }
    if (octets[0] == 172 && octets[1] >= 16 && octets[1] <= 31) {
        return true;
    }
    if (octets[0] == 192 && octets[1] == 168) {
        return true;
    }
    return false;
}

bool ParseJsonStringAt(const std::string& json, size_t& pos, std::string& out) {
    if (pos >= json.size() || json[pos] != '"') {
        return false;
    }
    ++pos;
    out.clear();
    while (pos < json.size()) {
        const char ch = json[pos++];
        if (ch == '"') {
            return true;
        }
        if (ch == '\\') {
            if (pos >= json.size()) {
                return false;
            }
            const char esc = json[pos++];
            switch (esc) {
                case '"':
                case '\\':
                case '/':
                    out.push_back(esc);
                    break;
                case 'b':
                    out.push_back('\b');
                    break;
                case 'f':
                    out.push_back('\f');
                    break;
                case 'n':
                    out.push_back('\n');
                    break;
                case 'r':
                    out.push_back('\r');
                    break;
                case 't':
                    out.push_back('\t');
                    break;
                default:
                    return false;
            }
        } else if (static_cast<unsigned char>(ch) < 0x20) {
            return false;
        } else {
            out.push_back(ch);
        }
    }
    return false;
}

void SkipJsonWhitespace(const std::string& json, size_t& pos) {
    while (pos < json.size() && std::isspace(static_cast<unsigned char>(json[pos]))) {
        ++pos;
    }
}

bool SkipJsonValue(const std::string& json, size_t& pos) {
    SkipJsonWhitespace(json, pos);
    if (pos >= json.size()) {
        return false;
    }
    const char ch = json[pos];
    if (ch == '"') {
        std::string ignored;
        return ParseJsonStringAt(json, pos, ignored);
    }
    if (ch == '{' || ch == '[') {
        const char open = ch;
        const char close = (open == '{') ? '}' : ']';
        int depth = 0;
        while (pos < json.size()) {
            const char cur = json[pos];
            if (cur == '"') {
                std::string ignored;
                if (!ParseJsonStringAt(json, pos, ignored)) {
                    return false;
                }
                continue;
            }
            ++pos;
            if (cur == open) {
                ++depth;
            } else if (cur == close) {
                --depth;
                if (depth == 0) {
                    return true;
                }
            }
        }
        return false;
    }
    const size_t start = pos;
    while (pos < json.size() && json[pos] != ',' && json[pos] != '}' &&
           !std::isspace(static_cast<unsigned char>(json[pos]))) {
        ++pos;
    }
    return pos > start;
}

bool ExtractTopLevelJsonFields(const std::string& payload,
                               std::string& out_type,
                               std::string& out_ota_url,
                               std::string& out_ws_url) {
    const std::string trimmed = TrimWhitespace(payload);
    if (trimmed.size() < 2 || trimmed.front() != '{' || trimmed.back() != '}') {
        return false;
    }
    size_t pos = 1;
    SkipJsonWhitespace(trimmed, pos);
    if (pos < trimmed.size() && trimmed[pos] == '}') {
        return pos + 1 == trimmed.size();
    }

    while (pos < trimmed.size()) {
        SkipJsonWhitespace(trimmed, pos);
        std::string key;
        if (!ParseJsonStringAt(trimmed, pos, key)) {
            return false;
        }
        SkipJsonWhitespace(trimmed, pos);
        if (pos >= trimmed.size() || trimmed[pos] != ':') {
            return false;
        }
        ++pos;
        SkipJsonWhitespace(trimmed, pos);
        if (pos < trimmed.size() && trimmed[pos] == '"') {
            std::string val;
            if (!ParseJsonStringAt(trimmed, pos, val)) {
                return false;
            }
            if (key == "type") {
                out_type = std::move(val);
            } else if (key == "ota_url") {
                out_ota_url = std::move(val);
            } else if (key == "ws_url") {
                out_ws_url = std::move(val);
            }
        } else if (!SkipJsonValue(trimmed, pos)) {
            return false;
        }

        SkipJsonWhitespace(trimmed, pos);
        if (pos >= trimmed.size()) {
            return false;
        }
        if (trimmed[pos] == ',') {
            ++pos;
            continue;
        }
        if (trimmed[pos] == '}') {
            return pos + 1 == trimmed.size();
        }
        return false;
    }
    return false;
}

}  // namespace

bool IsPrivateLanIpv4(const std::string& host) {
    uint8_t octets[4] = {};
    return ParsePrivateIpv4Octets(host, octets);
}

bool ExtractUrlHost(const std::string& url, std::string& out_scheme, std::string& out_host) {
    const size_t sep = url.find("://");
    if (sep == std::string::npos || sep == 0) {
        return false;
    }
    const std::string scheme = ToLowerAscii(url.substr(0, sep));
    for (unsigned char ch : scheme) {
        if (!std::isalnum(ch) && ch != '+' && ch != '-' && ch != '.') {
            return false;
        }
    }

    const size_t auth_start = sep + 3;
    const size_t auth_end = url.find_first_of("/?#", auth_start);
    const std::string authority =
        (auth_end == std::string::npos) ? url.substr(auth_start)
                                        : url.substr(auth_start, auth_end - auth_start);
    if (authority.empty() || authority.find('@') != std::string::npos) {
        return false;
    }

    std::string host = authority;
    const size_t colon = authority.rfind(':');
    if (colon != std::string::npos) {
        const std::string port_str = authority.substr(colon + 1);
        if (port_str.empty() || port_str.size() > 5) {
            return false;
        }
        int port = 0;
        for (unsigned char ch : port_str) {
            if (!std::isdigit(ch)) {
                return false;
            }
            port = port * 10 + (ch - '0');
        }
        if (port < 1 || port > 65535) {
            return false;
        }
        host = authority.substr(0, colon);
    }
    if (host.empty()) {
        return false;
    }

    out_scheme = scheme;
    out_host = host;
    return true;
}

bool IsLocalLanUrl(const std::string& url) {
    std::string scheme;
    std::string host;
    if (!ExtractUrlHost(url, scheme, host)) {
        return false;
    }
    if (scheme != "http" && scheme != "ws") {
        return false;
    }
    return IsPrivateLanIpv4(host);
}

bool ParseLanDiscoveryResponse(const std::string& payload,
                               const std::string& expected_sender_ip,
                               LanDiscoveryResult& out) {
    std::string type;
    std::string ota_url;
    std::string ws_url;
    if (!ExtractTopLevelJsonFields(payload, type, ota_url, ws_url)) {
        return false;
    }
    if (type != "alive_server") {
        return false;
    }

    std::string ota_scheme;
    std::string ota_host;
    std::string ws_scheme;
    std::string ws_host;
    if (!ExtractUrlHost(ota_url, ota_scheme, ota_host) || ota_scheme != "http") {
        return false;
    }
    if (!ExtractUrlHost(ws_url, ws_scheme, ws_host) || ws_scheme != "ws") {
        return false;
    }
    if (!IsPrivateLanIpv4(ota_host) || ota_host != ws_host) {
        return false;
    }
    if (!expected_sender_ip.empty() && ota_host != expected_sender_ip) {
        return false;
    }

    out.host = ota_host;
    out.ota_url = ota_url;
    out.ws_url = ws_url;
    return true;
}

}  // namespace xiaozhi
