// @ts-check
/**
 * WhatsApp de atendimento por QR code (docs/08 — "WhatsApp dos atendentes"). Cada atendente
 * conecta o próprio número; o bot continua no número oficial (Cloud API).
 *
 * - Fala SÓ com a API do WA-agent: chamadas da API exigem `Authorization: Bearer
 *   <WA_SIDECAR_SECRET>`; os eventos para a API vão assinados (`x-signature: sha256=…`).
 * - Credenciais de cada sessão ficam em `/data/sessions/<id>` (volume); nunca saem daqui.
 * - Sem regra de negócio: quem pode conectar, ver e responder é decidido pela API.
 */
import { createHmac, timingSafeEqual } from 'node:crypto';
import { mkdir, readdir, readFile, rm } from 'node:fs/promises';
import http from 'node:http';
import path from 'node:path';
import { spawn } from 'node:child_process';
import makeWASocket, {
  Browsers,
  DisconnectReason,
  downloadMediaMessage,
  fetchLatestBaileysVersion,
  fetchLatestWaWebVersion,
  jidNormalizedUser,
  useMultiFileAuthState,
} from 'baileys';
import pino from 'pino';
import QRCode from 'qrcode';
import {
  MEDIA_MAX_BYTES,
  inboundEvent,
  jidFor,
  mediaContent,
  statusEvent,
} from './messages.js';

const PORT = Number(process.env.PORT ?? 3010);
// Só o servidor do WA-agent fala com o sidecar: por padrão, nada de porta pública.
const HOST = process.env.HOST ?? '127.0.0.1';
const DATA_DIR = process.env.DATA_DIR ?? '/data/sessions';
const SECRET = process.env.WA_SIDECAR_SECRET ?? '';
const API_URL = (process.env.WA_AGENT_URL ?? 'http://127.0.0.1:8000').replace(/\/$/, '');
const WEBHOOK_PATH = '/internal/channel-events';

const log = pino({
  level: process.env.LOG_LEVEL ?? 'info',
  // Nunca registrar conteúdo de mensagem, QR nem credenciais.
  redact: ['qr', 'text', 'creds', '*.qr', '*.text', 'media.data', '*.media.data', 'media.base64'],
});
if (SECRET.length < 32) {
  log.fatal('WA_SIDECAR_SECRET precisa ter ao menos 32 caracteres');
  process.exit(1);
}

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/**
 * @typedef {'disconnected'|'connecting'|'qr'|'connected'|'logged_out'} Status
 * @typedef {{ id: string; status: Status; qr: string | null;
 *   phone: string | null; name: string | null; sock: any; stopping: boolean; retries: number;
 *   timer?: NodeJS.Timeout }} Session
 */
/** @type {Map<string, Session>} */
const sessions = new Map();

const dirOf = (/** @type {string} */ id) => path.join(DATA_DIR, id);

// ── Eventos para a API ───────────────────────────────────────────────────────

/**
 * POST assinado (HMAC) para o servidor WA-agent.
 * @param {Session} s
 * @param {Record<string, unknown>} payload
 */
async function notify(s, payload) {
  const body = Buffer.from(JSON.stringify({ sessionId: s.id, ...payload }));
  const signature = `sha256=${createHmac('sha256', SECRET).update(body).digest('hex')}`;
  const url = new URL(`${API_URL}${WEBHOOK_PATH}`);
  for (let attempt = 1; attempt <= 3; attempt++) {
    try {
      const status = await new Promise((resolve, reject) => {
        const req = http.request(
          {
            hostname: url.hostname,
            port: url.port || 80,
            path: url.pathname,
            method: 'POST',
            headers: {
              'content-type': 'application/json',
              'content-length': body.length,
              'x-signature': signature,
            },
            timeout: 10_000,
          },
          (res) => {
            res.resume();
            resolve(res.statusCode ?? 0);
          },
        );
        req.on('timeout', () => req.destroy(new Error('timeout')));
        req.on('error', reject);
        req.end(body);
      });
      if (typeof status === 'number' && status < 500) {
        if (status >= 400)
          log.warn({ session: s.id, status, type: payload.type }, 'API recusou o evento');
        return;
      }
    } catch (err) {
      log.warn({ session: s.id, attempt, err: String(err) }, 'falha ao avisar a API');
    }
    await new Promise((r) => setTimeout(r, attempt * 1000));
  }
}

/** @param {Session} s */
const connectionEvent = (s) =>
  notify(s, { type: 'connection', status: s.status, phone: s.phone, name: s.name });

// ── Sessões ──────────────────────────────────────────────────────────────────

/** @param {string} id */
async function start(id) {
  const existing = sessions.get(id);
  if (existing && existing.status !== 'logged_out' && existing.status !== 'disconnected') {
    return existing;
  }
  await mkdir(dirOf(id), { recursive: true });
  /** @type {Session} */
  const s = existing ?? {
    id,
    status: 'connecting',
    qr: null,
    phone: null,
    name: null,
    sock: null,
    stopping: false,
    retries: 0,
  };
  s.status = 'connecting';
  s.stopping = false;
  sessions.set(id, s);
  await open(s);
  return s;
}

/**
 * Versão do WhatsApp Web anunciada na conexão. A que vem embutida no Baileys envelhece e o
 * WhatsApp passa a recusar o pareamento com 405 (sem QR): pega a versão viva do web.whatsapp.com
 * e, se falhar, a lista do Baileys.
 * @returns {Promise<[number, number, number] | undefined>}
 */
async function waWebVersion() {
  const live = await fetchLatestWaWebVersion({}).catch(() => null);
  if (live?.isLatest) return live.version;
  const listed = await fetchLatestBaileysVersion().catch(() => null);
  return listed?.isLatest ? listed.version : undefined;
}

/** @param {Session} s */
async function open(s) {
  const { state, saveCreds } = await useMultiFileAuthState(dirOf(s.id));
  const version = await waWebVersion();
  const sock = makeWASocket({
    auth: state,
    ...(version ? { version } : {}),
    browser: Browsers.ubuntu('WA-agent'),
    logger: log.child({ session: s.id, module: 'baileys' }, { level: 'warn' }),
    markOnlineOnConnect: false,
    syncFullHistory: false,
    generateHighQualityLinkPreview: false,
  });
  s.sock = sock;
  sock.ev.on('creds.update', saveCreds);

  sock.ev.on('connection.update', async (u) => {
    if (u.qr) {
      s.qr = await QRCode.toDataURL(u.qr, { margin: 1, width: 320 });
      s.status = 'qr';
      void connectionEvent(s);
    }
    if (u.connection === 'open') {
      s.status = 'connected';
      s.qr = null;
      s.retries = 0;
      const me = sock.user;
      s.phone = me?.id ? `+${jidNormalizedUser(me.id).split('@')[0]}` : null;
      s.name = me?.name ?? me?.verifiedName ?? null;
      log.info({ session: s.id }, 'conectado');
      void connectionEvent(s);
    }
    if (u.connection === 'close') {
      const code = /** @type {any} */ (u.lastDisconnect?.error)?.output?.statusCode;
      s.sock = null;
      if (s.stopping) return;
      if (code === DisconnectReason.loggedOut) {
        // Desconectado pelo celular ("Aparelhos conectados") → apaga as credenciais.
        await rm(dirOf(s.id), { recursive: true, force: true });
        Object.assign(s, { status: 'logged_out', qr: null, phone: null, name: null });
        log.info({ session: s.id }, 'sessão encerrada pelo celular');
        void connectionEvent(s);
        return;
      }
      // `registered` só vira true no pareamento por código; quem leu o QR tem `creds.me`.
      if (!state.creds.me && code !== DisconnectReason.restartRequired) {
        // QR expirou sem leitura: para (o atendente clica em "Conectar" de novo).
        Object.assign(s, { status: 'disconnected', qr: null });
        void connectionEvent(s);
        return;
      }
      s.retries += 1;
      const delay =
        code === DisconnectReason.restartRequired ? 0 : Math.min(30_000, 1000 * 2 ** s.retries);
      s.status = 'connecting';
      void connectionEvent(s);
      s.timer = setTimeout(() => {
        open(s).catch((err) =>
          log.error({ session: s.id, err: String(err) }, 'falha ao reconectar'),
        );
      }, delay);
    }
  });

  sock.ev.on('messages.upsert', ({ messages, type }) => {
    if (type !== 'notify') return;
    for (const m of messages) {
      const ev = inboundEvent(m);
      if (!ev) continue;
      void (async () => {
        // Contato por LID sem número: tenta resolver pelo mapeamento LID → telefone do Baileys.
        if (!ev.phone && ev.jid.endsWith('@lid')) {
          try {
            const pn = await sock.signalRepository?.lidMapping?.getPNForLID?.(ev.jid);
            const digits =
              typeof pn === 'string' ? pn.split('@')[0]?.split(':')[0]?.replace(/\D/g, '') : '';
            if (digits && digits.length >= 8) ev.phone = `+${digits}`;
          } catch (err) {
            log.warn({ session: s.id, err: String(err) }, 'falha ao resolver LID');
          }
        }
        // Mídia (comprovante, áudio, PDF): baixa e vai junto do evento, em base64.
        if (ev.media && (ev.media.size ?? 0) <= MEDIA_MAX_BYTES) {
          try {
            const buf = /** @type {Buffer} */ (await downloadMediaMessage(m, 'buffer', {}));
            if (buf.length <= MEDIA_MAX_BYTES) {
              Object.assign(ev.media, { size: buf.length, data: buf.toString('base64') });
            }
          } catch (err) {
            log.warn({ session: s.id, err: String(err) }, 'falha ao baixar mídia');
          }
        }
        await notify(s, ev);
      })();
    }
  });

  sock.ev.on('messages.update', (updates) => {
    for (const u of updates) {
      const ev = statusEvent(u);
      if (ev) void notify(s, ev);
    }
  });
}

/** @param {string} id */
async function logout(id) {
  const s = sessions.get(id);
  if (s) {
    s.stopping = true;
    if (s.timer) clearTimeout(s.timer);
    try {
      await s.sock?.logout();
    } catch {
      /* já desconectado */
    }
    s.sock?.end?.(undefined);
    Object.assign(s, { status: 'logged_out', qr: null, phone: null, name: null, sock: null });
  }
  await rm(dirOf(id), { recursive: true, force: true });
}

/** Reabre as sessões que já estavam pareadas (reinício do container). */
async function restore() {
  await mkdir(DATA_DIR, { recursive: true });
  for (const id of await readdir(DATA_DIR)) {
    if (!UUID.test(id)) continue;
    try {
      await readFile(path.join(dirOf(id), 'creds.json'));
      await start(id);
      log.info({ session: id }, 'sessão restaurada');
    } catch {
      /* sem credenciais: nunca foi pareada */
    }
  }
}

/** @param {Session | undefined} s */
const view = (s) => ({
  status: s?.status ?? 'disconnected',
  qr: s?.status === 'qr' ? s.qr : null,
  phone: s?.phone ?? null,
  name: s?.name ?? null,
});

// ── HTTP ─────────────────────────────────────────────────────────────────────

/** @param {http.IncomingMessage} req */
function authorized(req) {
  const given = Buffer.from(String(req.headers.authorization ?? ''));
  const expected = Buffer.from(`Bearer ${SECRET}`);
  return given.length === expected.length && timingSafeEqual(given, expected);
}

/**
 * @param {http.IncomingMessage} req
 * @param {number} [limit] bytes (envio de arquivo aceita a mídia em base64)
 * @returns {Promise<any>}
 */
async function readJson(req, limit = 64 * 1024) {
  let size = 0;
  /** @type {Buffer[]} */
  const chunks = [];
  for await (const chunk of req) {
    size += chunk.length;
    if (size > limit) throw Object.assign(new Error('corpo muito grande'), { status: 413 });
    chunks.push(chunk);
  }
  return chunks.length ? JSON.parse(Buffer.concat(chunks).toString('utf8')) : {};
}

/**
 * Converte áudio (webm/mp3/m4a) para ogg/opus com o ffmpeg do sistema.
 * @param {Buffer} input
 * @returns {Promise<Buffer>}
 */
function toOggOpus(input) {
  return new Promise((resolve, reject) => {
    const ff = spawn('ffmpeg', ['-loglevel', 'error', '-i', 'pipe:0', '-c:a', 'libopus', '-b:a', '32k', '-f', 'ogg', 'pipe:1']);
    /** @type {Buffer[]} */
    const out = [];
    ff.stdout.on('data', (c) => out.push(c));
    ff.on('error', reject);
    ff.on('close', (code) =>
      code === 0 ? resolve(Buffer.concat(out)) : reject(new Error(`ffmpeg saiu com ${String(code)}`)),
    );
    ff.stdin.on('error', () => undefined);
    ff.stdin.end(input);
  });
}

/** @param {http.ServerResponse} res @param {number} status @param {unknown} body */
function send(res, status, body) {
  const data = JSON.stringify(body);
  res.writeHead(status, { 'content-type': 'application/json' });
  res.end(data);
}

const server = http.createServer(async (req, res) => {
  try {
    const url = new URL(req.url ?? '/', 'http://local');
    if (req.method === 'GET' && url.pathname === '/health') {
      return send(res, 200, { ok: true, sessions: sessions.size });
    }
    if (!authorized(req)) return send(res, 401, { error: 'unauthorized' });

    const m = /^\/sessions\/([^/]+)(?:\/(start|logout|send|presence))?$/.exec(url.pathname);
    if (!m || !UUID.test(m[1] ?? '')) return send(res, 404, { error: 'not_found' });
    const id = /** @type {string} */ (m[1]);
    const action = m[2];

    if (req.method === 'GET' && !action) return send(res, 200, view(sessions.get(id)));
    if (req.method === 'POST' && action === 'start') {
      return send(res, 200, view(await start(id)));
    }
    if (req.method === 'POST' && action === 'logout') {
      await logout(id);
      return send(res, 200, view(sessions.get(id)));
    }
    if (req.method === 'POST' && action === 'send') {
      const s = sessions.get(id);
      if (!s?.sock || s.status !== 'connected') return send(res, 409, { error: 'not_connected' });
      const body = await readJson(req, Math.ceil(MEDIA_MAX_BYTES * 1.4) + 64 * 1024);
      const jid = jidFor(String(body.to ?? ''));
      if (body.media && typeof body.media === 'object') {
        let data = Buffer.from(String(body.media.base64 ?? ''), 'base64');
        if (data.length === 0 || data.length > MEDIA_MAX_BYTES) {
          return send(res, 400, { error: 'media' });
        }
        // Mensagem de voz do WhatsApp é ogg/opus; o navegador grava webm.
        if (body.media.ptt && !String(body.media.mime ?? '').includes('ogg')) {
          data = await toOggOpus(data);
        }
        const sent = await s.sock.sendMessage(jid, mediaContent(body.media, data));
        return send(res, 200, { messageId: sent?.key?.id ?? null });
      }
      const text = String(body.text ?? '');
      if (!text || text.length > 4096) return send(res, 400, { error: 'text' });
      const sent = await s.sock.sendMessage(jid, { text });
      return send(res, 200, { messageId: sent?.key?.id ?? null });
    }
    if (req.method === 'POST' && action === 'presence') {
      // Marca como lida e mostra "digitando…" (naturalidade do atendimento). Melhor esforço.
      const s = sessions.get(id);
      if (!s?.sock || s.status !== 'connected') return send(res, 409, { error: 'not_connected' });
      const body = await readJson(req);
      const jid = jidFor(String(body.to ?? ''));
      if (body.readMessageId) {
        await s.sock.readMessages([
          { remoteJid: jid, id: String(body.readMessageId), fromMe: false },
        ]);
      }
      if (body.composing !== false) await s.sock.sendPresenceUpdate('composing', jid);
      return send(res, 200, { ok: true });
    }
    return send(res, 405, { error: 'method_not_allowed' });
  } catch (err) {
    const status = /** @type {any} */ (err)?.status ?? 500;
    log.error({ err: String(err) }, 'erro na requisição');
    return send(res, status, { error: status === 500 ? 'internal' : String(err) });
  }
});

await restore();
server.listen(PORT, HOST, () => log.info({ port: PORT, host: HOST }, 'whatsapp-sessions no ar'));

const shutdown = () => {
  for (const s of sessions.values()) {
    s.stopping = true;
    s.sock?.end?.(undefined);
  }
  server.close(() => process.exit(0));
};
process.on('SIGTERM', shutdown);
process.on('SIGINT', shutdown);
