"""Magia Exedra 会话注册+登录+Akamai token 全流程(Python 移植)。

流程(移植自 cc004/MagiaExedra_public 的 C# 实现):
1. GreeClient.Register → GREE /auth/initialize(匿名 HMAC-SHA1)→ uuid + RSA 密钥对
2. GameClient.Login → /api/login(msgpack AES,RSA SHA1 x-post-signature)→ sessionId
3. /api/akamai/create_token → Akamai CDN token
4. 资产 URL: md5-hash 路径 + ?key=<ja-Jpan哈希4><revision>&<token>
"""
import base64
import hashlib
import hmac as hmac_mod
import json
import random
import time
import urllib.parse
import urllib.request
from Crypto.Cipher import AES
from Crypto.PublicKey import RSA
from Crypto.Signature import pkcs1_15
from Crypto.Hash import SHA1, SHA256

PROXY = "http://127.0.0.1:7892"
opener = urllib.request.build_opener(
    urllib.request.ProxyHandler({"http": PROXY, "https": PROXY}))

APP_ID = "863165203288142"
APP_SECRET = "858931807c393c548db2a5f725bb6b45"
GREE_ROOT = "https://gl-pkl-jp-payment.gree-apps.net/v1.0"
GAME_ROOT = "https://api.mmme.pokelabo.jp"
CDN = "https://static-files-mmme.akamaized.net/web/resource/"
APP_VERSION = "1.1.10"
SM = "d105753ed367b2b0845a66ae2486d4b2co001E88A0177575728C9A399A9BD1F43A11D4100065n"
MSGPACK_APP_CRYPTO_KEY = "UVFBdDtWKhpESJj3"
AES_IV = bytes.fromhex("8846515530616782552cab5e1d7c850f")


def ts() -> str:
    return str(int(time.time()))


def b64url(data: bytes) -> str:
    return base64.b64encode(data).decode().rstrip("=").replace("+", "-").replace("/", "_")


def convert_to_hash(text: str, salt: str) -> str:
    return b64url(hashlib.md5((text + salt).encode()).digest())


def get_any_url(root: str, name: str, revision: str) -> str:
    v5 = "/".join(convert_to_hash(s, "") for s in root.split("/"))
    hashed = "/".join(convert_to_hash(s, "1c7f") for s in name.split("/"))
    return f"{v5}/{hashed}?key={convert_to_hash('ja-Jpan','')[:4]}{revision}"


def hash_string(text: str, max_len: int) -> str:
    key = "d9yye)f_Yypj~4!N,HWFe+*W4cyAe$J!B!#e|A%jaV~2*(yE9EE,w4r$RgCuu4Bp"
    salt = "%iL|L+6A"
    d = hmac_mod.new(key.encode(), (salt + text).encode(), SHA256).digest()
    b64 = base64.b64encode(d).decode()
    if len(b64) > max_len:
        off = (len(b64) - max_len) // 2
        return b64[off:off + max_len]
    return b64


def rsa_sha1_sign(key_pem: bytes, data: bytes) -> str:
    key = RSA.import_key(key_pem)
    h = SHA1.new(data)
    return base64.b64encode(pkcs1_15.new(key).sign(h)).decode()


def _oauth_enc(s: str) -> str:
    """GreeClient.Util.a:RFC3986 非保留字符之外的字符按 Latin1 逐字节 %XX。"""
    out = []
    for ch in s:
        if ch.isalnum() or ch in "-._~":
            out.append(ch)
        else:
            for byte in ch.encode("latin1"):
                out.append(f"%{byte:02X}")
    return "".join(out)


def _oauth_base(method: str, url: str, params: dict) -> str:
    base = url
    qs = ""
    if "?" in url:
        base, qs = url.split("?", 1)
    pairs = list(params.items())
    if qs:
        for p in qs.split("&"):
            k, _, v = p.partition("=")
            pairs.append((k, v))
    encoded = "&".join(f"{_oauth_enc(k)}={_oauth_enc(v)}" for k, v in sorted(pairs)
                       if k != "oauth_signature")
    return f"{method}&{_oauth_enc(base)}&{_oauth_enc(encoded)}"


def gree_post(route: str, body: str, privkey: bytes | None = None,
              uuid: str | None = None) -> dict:
    oauth = {
        "oauth_body_hash": base64.b64encode(hashlib.sha1(body.encode()).digest()).decode(),
        "oauth_consumer_key": APP_ID,
        "oauth_nonce": str(random.getrandbits(63)),
        "oauth_timestamp": ts(),
        "oauth_version": "1.0",
    }
    url = GREE_ROOT + route
    if privkey:
        oauth["oauth_signature_method"] = "RSA-SHA1"
        oauth["xoauth_as_hash"] = rsa_sha1_sign(privkey, (APP_SECRET + ts()).encode())
        oauth["xoauth_requestor_id"] = uuid or ""
        sig_input = _oauth_base("POST", url, dict(oauth))
        oauth["oauth_signature"] = rsa_sha1_sign(privkey, sig_input.encode())
    else:
        oauth["oauth_signature_method"] = "HMAC-SHA1"
        sig_input = _oauth_base("POST", url, dict(oauth))
        oauth["oauth_signature"] = base64.b64encode(
            hmac_mod.new(APP_SECRET.encode(), sig_input.encode(), SHA1).digest()).decode()
    auth = "OAuth " + ", ".join(f'{k}="{urllib.parse.quote(v)}"' for k, v in oauth.items())
    req = urllib.request.Request(url, data=body.encode(), headers={
        "Authorization": auth,
        "Content-Type": "application/json",
        "User-Agent": "Mozilla/5.0 (Linux; Android 9) Mobile Safari/537.36",
    })
    return json.loads(opener.open(req, timeout=30).read().decode())


def game_post(route: str, payload: dict, privkey: bytes, uuid: str,
              session_id=None, user_id=0) -> dict:
    import msgpack
    req = {
        "actionTime": time.time_ns() // 100 + 621355968000000000,
        "sessionId": session_id,
        "userId": user_id,
        "uuid": uuid,
        "payload": payload,
    }
    buf = msgpack.packb(req, use_bin_type=True)
    cipher = AES.new(hash_string(MSGPACK_APP_CRYPTO_KEY, 16).encode(), AES.MODE_CBC, AES_IV)
    enc = cipher.encrypt(_pad(buf))
    sig = rsa_sha1_sign(privkey, enc)
    headers = {
        "content-type": "application/x-msgpack",
        "x-game-server-url": GAME_ROOT,
        "x-timezone-offset": "28800",
        "x-language": "ja-Jpan",
        "x-unity-version": "2022.3.21f1",
        "x-region": "JP",
        "x-app-version": APP_VERSION,
        "user-agent": "UnityRequest   (Asus ASUS_I003DD Android OS 9 / API-28)",
        "x-post-signature": sig,
    }
    r = opener.open(urllib.request.Request(GAME_ROOT + route, data=enc,
                                           headers=headers), timeout=60)
    data = r.read()
    iv, ct = data[:16], data[16:]
    dec = _unpad(AES.new(hash_string(MSGPACK_APP_CRYPTO_KEY, 16).encode(),
                         AES.MODE_CBC, iv).decrypt(ct))
    return msgpack.unpackb(dec, raw=False)


def _pad(b: bytes) -> bytes:
    n = 16 - len(b) % 16
    return b + bytes([n]) * n


def _unpad(b: bytes) -> bytes:
    return b[:-b[-1]]


def main() -> None:
    # ① GREE 匿名注册
    device_id = base64.b64encode(
        bytes(random.getrandbits(8) for _ in range(8)).hex().encode()).decode()
    device_id = base64.b64encode(
        bytes(random.getrandbits(8) for _ in range(8))).decode()
    key = RSA.generate(1024)
    pub_pem = key.publickey().export_key(format="PEM").decode()
    priv_der = key.export_key(format="PEM")
    template = json.dumps({
        "appVersion": APP_VERSION, "urlParam": None,
        "deviceModel": "Asus ASUS_I003DD", "osType": 2,
        "osVersion": "Android OS 9 / API-28", "storeType": 2,
        "graphicsDeviceId": 0, "graphicsDeviceVendorId": 0,
        "processorCount": 4, "processorType": "x86-64",
        "supportedRenderTargetCount": 8, "supports3DTextures": True,
        "supportsAccelerometer": False, "supportsComputeShaders": True,
        "supportsGyroscope": False, "supportsImageEffects": True,
        "supportsInstancing": True, "supportsLocationService": False,
        "supportsRenderTextures": True, "supportsRenderToCubemap": True,
        "supportsShadows": True, "supportsSparseTextures": False,
        "supportsStencil": 1, "supportsVibration": False,
        "uuid": None, "xuid": 0, "sm": SM,
    }, separators=(",", ":"))
    body = json.dumps({"device_id": device_id, "token": pub_pem,
                       "payload": template}, separators=(",", ":"))
    r = gree_post("/auth/initialize", body)
    print("gree register:", json.dumps(r, ensure_ascii=False)[:300])


if __name__ == "__main__":
    main()
