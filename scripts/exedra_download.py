"""Magia Exedra 语音资产下载器(圆 鹿目まどか / 100101)。

协议来源(社区逆向,cc004/MagiaExedra_public + cbtj01/ma-ex-data):
- 资产 CDN: https://static-files-mmme.akamaized.net/web/resource/{hashed_path}?key={key4}{revision}&{token}
- 路径哈希: md5(段+salt)→base64url 去尾'=';root 段 salt='',文件名段 salt='1c7f'
- key 前缀: md5("ja-Jpan") base64url 前 4 字符
- token: POST api-gl.mmme.pokelabo.jp/api/akamai/create_token,AES-CBC(msgpack) 响应
- 本批音频 isEncrypted=False,无需 XOR 解密
"""
import base64
import hashlib
import json
import sys
import urllib.request

PROXY = "http://127.0.0.1:7892"
CDN = "https://static-files-mmme.akamaized.net/web/resource/"
TOKEN_API = "https://api-gl.mmme.pokelabo.jp/api/akamai/create_token"
AES_KEY = b"/TZh+1VxrtkNiDEH"
SALT = "1c7f"
JAPAN_TAG = "ja-Jpan"

ENC_REQ = bytes.fromhex(
    "8846515530616782552cab5e1d7c850fa3cfbbb21e660dc1baf05c6c89dd94d7"
    "a3a7e78af6642f805bdcec4eefd83dffc8603ed35618d25bd1911355f411ac17"
    "d4b274fbd6f5fa5bb4c30522b2c0555b459208520794c6b5cdb7c5b00fc5cd3c"
    "748dc323e94cbc5d37479d66a11141f06cea3c3d7814f422fa20303f16bfb9e2"
    "2b86ccf0027c837702e44b958ed4d658038e0b315c2d12d8700a42ee92eb68f7"
    "bebd9810d6bd1f0f16dc412b8bd05321020a38786d5cc9b9e23565396411c6b5"
    "641f2f6014e7850b4a6c1fcba2a9216bd40a1c19f7eb433a9332ca7f272c59bf"
    "b3fc44f7f64592db5d8081abddbce5d69ece72c18a5166920faa0e34887369dc"
    "8354b3ae3ab05b4439fda69bd9bfa2235725221a6b04336fcab15c468938ab44")

HEADERS = {
    "Host": "api-gl.mmme.pokelabo.jp",
    "Accept": "*/*",
    "Content-Type": "application/x-msgpack",
    "x-region": "AU",
    "x-language": "en-Latn",
    "x-timezone-offset": "-14400",
    "x-app-version": "1.0.1",
    "X-post-signature": "2DlXpy5aeOO3HiBaIPv4l+bUcxthxXtf0qRT4lduPdbNj5aoEXeOSxgkDl/hXjiH/71gQLX3b2X+WBsgyYzAnA==",
    "X-Unity-Version": "2022.3.21f1",
}

opener = urllib.request.build_opener(
    urllib.request.ProxyHandler({"http": PROXY, "https": PROXY}))


def b64url_no_pad(data: bytes) -> str:
    return base64.b64encode(data).decode().rstrip("=").replace("+", "-").replace("/", "_")


def convert_to_hash(text: str, salt: str) -> str:
    return b64url_no_pad(hashlib.md5((text + salt).encode()).digest())


def convert_id_to_hash(id_: str) -> str:
    return convert_to_hash(id_, "")[:4]


def get_any_url(root: str, name: str, revision: str) -> str:
    v5 = "/".join(convert_to_hash(seg, "") for seg in root.split("/"))
    hashed_name = "/".join(convert_to_hash(seg, SALT) for seg in name.split("/"))
    return f"{v5}/{hashed_name}?key={convert_id_to_hash(JAPAN_TAG)}{revision}"


def get_token() -> str:
    req = urllib.request.Request(TOKEN_API, data=ENC_REQ, headers=HEADERS)
    resp = opener.open(req, timeout=30).read()
    from Crypto.Cipher import AES
    from Crypto.Util.Padding import unpad
    import msgpack
    iv, ct = resp[:16], resp[16:]
    plain = unpad(AES.new(AES_KEY, AES.MODE_CBC, iv).decrypt(ct), AES.block_size)
    return msgpack.unpackb(plain).get("payload", {}).get("token")


def download(name: str, path_prefix: str, revision: str, out: str, token: str) -> bool:
    full = path_prefix + name if path_prefix else name
    rel = get_any_url("files", full, revision)
    url = f"{CDN}{rel}&{token}"
    try:
        data = opener.open(urllib.request.Request(url, headers={"User-Agent": "UnityPlayer/2022.3.21f1"}), timeout=60).read()
    except Exception as e:  # noqa: BLE001
        print(f"  FAIL {name}: {e}")
        return False
    open(out, "wb").write(data)
    print(f"  ok {name}: {len(data)} bytes")
    return len(data) > 1000


if __name__ == "__main__":
    mst = json.load(open("workdir/ma-ex-data/manifests/resen/get_resource_file_mst_list.json",
                         encoding="utf-8"))["payload"]["mstList"]
    pm = {x["pathId"]: x["path"] for x in json.load(
        open("workdir/ma-ex-data/manifests/resen/get_resource_file_mst_list.json",
             encoding="utf-8"))["payload"]["pathMappingMstList"]}
    targets = [x for x in mst if "100101" in x["name"]
               and str(x["name"]).endswith((".acb", ".awb"))]
    print(f"目标档案: {len(targets)} 个")

    try:
        token = get_token()
        print("token 获取成功:", token[:20], "...")
    except Exception as e:  # noqa: BLE001
        print("token 失败:", e)
        sys.exit(1)

    import pathlib
    outdir = pathlib.Path("workdir/exedra_audio")
    outdir.mkdir(exist_ok=True)
    ok = 0
    for x in targets:
        out = outdir / x["name"]
        if download(x["name"], pm.get(x["pathId"], ""), x["revision"], str(out), token):
            ok += 1
    print(f"完成: {ok}/{len(targets)}")
