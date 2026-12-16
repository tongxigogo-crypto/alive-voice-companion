"""Private device access policy; identity headers alone never authenticate."""
import hashlib
import hmac
from core.auth import AuthenticationError

def auth_mode(config):
    return config.get("server", {}).get("auth", {}).get("mode", "legacy")

def registered_paired_device(config, device_id):
    devices = config.get("server", {}).get("auth", {}).get("devices", {})
    return isinstance(devices, dict) and isinstance(devices.get(device_id), dict)

def authenticate_device(config, headers, legacy_auth):
    auth = config.get("server", {}).get("auth", {})
    mode = auth_mode(config)
    if mode not in ("legacy", "paired_device"):
        raise AuthenticationError("Unsupported authentication mode")
    if not auth.get("enabled", False):
        if mode == "paired_device":
            raise AuthenticationError("Paired authentication must be enabled")
        return None

    headers = {str(k).lower(): v for k, v in headers.items()}
    device_id = headers.get("device-id", "")
    client_id = headers.get("client-id", "")
    authorization = headers.get("authorization", "")
    if not device_id or not client_id or not isinstance(authorization, str):
        raise AuthenticationError("Missing device authentication")
    if not authorization.startswith("Bearer "):
        raise AuthenticationError("Missing device authentication")
    token = authorization[7:]
    if not token or len(token) > 1024:
        raise AuthenticationError("Invalid device authentication")

    if mode == "paired_device":
        devices = auth.get("devices", {})
        policy = devices.get(device_id) if isinstance(devices, dict) else None
        if not isinstance(policy, dict):
            raise AuthenticationError("Invalid device authentication")
        expected = policy.get("token_sha256", "")
        if not isinstance(expected, str) or len(expected) != 64:
            raise AuthenticationError("Invalid device policy")
        try:
            bytes.fromhex(expected)
        except ValueError:
            raise AuthenticationError("Invalid device policy") from None
        if "client_id" in policy and (not policy["client_id"] or policy["client_id"] != client_id):
            raise AuthenticationError("Invalid device authentication")
        actual = hashlib.sha256(token.encode("utf-8")).hexdigest()
        if not hmac.compare_digest(expected.lower(), actual):
            raise AuthenticationError("Invalid device authentication")
    else:
        allowed = auth.get("allowed_devices", [])
        if allowed and device_id not in allowed:
            raise AuthenticationError("Invalid device authentication")
        if not legacy_auth.verify_token(token, client_id=client_id, username=device_id):
            raise AuthenticationError("Invalid device authentication")
    return device_id
