// IndexTTS-2.5 wake-keeper：占住 127.0.0.1:19882，应答 dsh-gptsovits-voice 桥的
// POST /wake（profile 的 remoteIndexttsKeeperUrl）。/wake 时确保 indextts_server.py
// 在 19881 上运行且 /health 就绪后才返回 200；服务已在跑时立即返回。
//
// 背景：Mac 时代这两个端口走 SSH 隧道到 GPU 节点；Windows 迁移后引擎本机化，
// 本脚本接替隧道成为 keeper。GPT-SoVITS 引擎（19880）另有
// ~/.xiaoyuan/xiaoyuan-gptsovits-keeper.js 守护，两者互不管理。
//
// 跑法：node D:/VoiceCut/scripts/indextts_keeper.js
// 日志：C:/Users/FrostStarInquire/.xiaoyuan/logs/indextts-keeper.log
const { spawn } = require('node:child_process');
const http = require('node:http');
const fs = require('node:fs');

const SERVER_PORT = 19881;
const KEEPER_PORT = 19882;
const PY = 'D:/VoiceCut/index-tts/.venv/Scripts/python.exe';
const SERVER_SCRIPT = 'D:/VoiceCut/scripts/indextts_server.py';
const MODEL_DIR = 'D:/VoiceCut/index-tts/checkpoints';
const LOG = 'C:/Users/FrostStarInquire/.xiaoyuan/logs/indextts-keeper.log';

function log(line) {
  try { fs.appendFileSync(LOG, `[keeper] ${new Date().toISOString()} ${line}\n`); } catch {}
}

function healthOk() {
  return new Promise((resolve) => {
    const req = http.get({ host: '127.0.0.1', port: SERVER_PORT, path: '/health', timeout: 3000 }, (res) => {
      res.resume();
      resolve(res.statusCode === 200);
    });
    req.on('timeout', () => { req.destroy(); resolve(false); });
    req.on('error', () => resolve(false));
  });
}

let starting = null;

async function ensureServer() {
  if (await healthOk()) return true;
  if (starting) return starting;
  starting = (async () => {
    log('spawning indextts_server on 19881');
    const out = fs.openSync(LOG, 'a');
    const child = spawn(PY, [SERVER_SCRIPT, '--model_dir', MODEL_DIR, '--host', '127.0.0.1', '--port', String(SERVER_PORT)], {
      cwd: 'D:/VoiceCut/index-tts',
      // python <script> 模式把 scripts/ 而非 cwd 放进 sys.path，indextts 包必须显式给
      env: { ...process.env, PYTHONPATH: 'D:/VoiceCut/index-tts' },
      stdio: ['ignore', out, out],
      windowsHide: true,
    });
    child.on('exit', (code) => log(`indextts_server exited code=${code}`));
    const deadline = Date.now() + 180_000;
    while (Date.now() < deadline) {
      await new Promise((r) => setTimeout(r, 1500));
      if (await healthOk()) { log('indextts_server ready'); return true; }
    }
    log('indextts_server not ready after 180s');
    return false;
  })();
  try { return await starting; } finally { starting = null; }
}

const server = http.createServer((req, res) => {
  if (req.method === 'POST' && req.url.replace(/\/+$/, '') === '/wake') {
    ensureServer().then((ok) => {
      res.writeHead(ok ? 200 : 502, { 'content-type': 'application/json' });
      res.end(JSON.stringify(ok ? { ok: true } : { ok: false, error: 'indextts not ready' }));
    });
    return;
  }
  if (req.method === 'GET' && req.url.replace(/\/+$/, '') === '/health') {
    healthOk().then((up) => {
      res.writeHead(200, { 'content-type': 'application/json' });
      res.end(JSON.stringify({ ok: true, indextts: up }));
    });
    return;
  }
  res.writeHead(404, { 'content-type': 'application/json' });
  res.end(JSON.stringify({ error: 'not found' }));
});

server.listen(KEEPER_PORT, '127.0.0.1', () => {
  log(`listening on 127.0.0.1:${KEEPER_PORT} (wakes indextts_server on ${SERVER_PORT})`);
  console.log(`[indextts-keeper] watching 127.0.0.1:${KEEPER_PORT} -> ${SERVER_PORT}`);
});
