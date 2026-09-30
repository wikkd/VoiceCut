"""多 checkpoint 轮数对比评估:e20/e30/e40 同文本同 seed 合成。

走 api_v2 的 /set_gpt_weights + /set_sovits_weights 热切换,一次模型加载
反复换权重;seed 固定保证跨轮数可比。
产物: workdir/training/eval_鹿目圆/epochcmp_e{20,30,40}.wav
"""
import json
import time
import urllib.request

API = "http://127.0.0.1:9880"
EXP = "鹿目圆"
ROOT = "C:/Users/FrostStarInquire/Desktop/VoiceCut/GPT-SoVITS"
TEXT = "こんにちは、私は鹿目まどか。魔法少女として、みんなを守るために戦うよ。どんなつらいことがあっても、絶対にあきらめない。だから、一緒に頑張ろうね?"
REF = f"{ROOT}/logs/{EXP}/004.wav"  # 固定参考音频
EPOCHS = [20, 30, 40]

opener = urllib.request.build_opener()


def wait_api() -> None:
    for _ in range(480):
        try:
            opener.open(f"{API}/", timeout=1)
            return
        except urllib.error.HTTPError:
            return
        except Exception:
            time.sleep(1)
    raise RuntimeError("api_v2 启动超时")


def switch(kind: str, path: str) -> None:
    import urllib.parse
    url = f"{API}/set_{kind}_weights?weights_path=" + urllib.parse.quote(path)
    r = opener.open(url, timeout=300)
    body = json.loads(r.read().decode("utf-8"))
    if body.get("message") not in (None, "", "ok"):
        print(f"  switch {kind}: {body}")


def tts(out: str) -> None:
    body = {
        "text": TEXT, "text_lang": "ja",
        "ref_audio_path": REF,
        "prompt_text": "に人には見えないんだ", "prompt_lang": "ja",
        "seed": 20260929,
    }
    req = urllib.request.Request(f"{API}/tts", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        wav = opener.open(req, timeout=600).read()
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"tts HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:300]}")
    open(out, "wb").write(wav)
    print(f"  -> {out} ({len(wav)} bytes)")


if __name__ == "__main__":
    import pathlib, sys
    sys.path.insert(0, ".")
    from app import gptsovits as gs
    settings = gs.load_settings(pathlib.Path("workdir"))
    gs.start_api(settings, EXP, log_cb=print)
    wait_api()

    outdir = pathlib.Path(f"workdir/training/eval_{EXP}")
    outdir.mkdir(parents=True, exist_ok=True)
    # e40 是当前载入的,先切 e20;api_v2 的 cwd 是 GPT-SoVITS 根,要求相对路径
    for e in EPOCHS:
        gpt = f"GPT_weights_v2ProPlus/{EXP}-e{e}.ckpt"
        sovits = f"SoVITS_weights_v2ProPlus/{EXP}_e{e}_s{e*140}.pth"
        print(f"=== epoch {e} ===")
        switch("gpt", gpt)
        switch("sovits", sovits)
        tts(str(outdir / f"epochcmp_e{e}.wav"))
    print("全部完成")
