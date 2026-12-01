// @ts-check
/**
 * Conversão das mensagens do Baileys para o formato que a API entende. Funções puras (testes em
 * `test/messages.test.js`), sem dependência do socket.
 */

/** @param {string | null | undefined} jid */
const userPart = (jid) => (jid ? jid.split('@')[0]?.split(':')[0] ?? '' : '');

/** @param {string | null | undefined} jid */
export const isGroupOrBroadcast = (jid) =>
  !jid ||
  jid.endsWith('@g.us') ||
  jid.endsWith('@broadcast') ||
  jid === 'status@broadcast' ||
  jid.endsWith('@newsletter');

/**
 * Telefone E.164 do contato. Com LID (`…@lid`, WhatsApp v7), o número real vem em
 * `remoteJidAlt`; sem ele não há telefone (a conversa usa só o JID).
 * @param {{ remoteJid?: string | null; remoteJidAlt?: string | null }} key
 * @returns {string | null}
 */
export function phoneOf(key) {
  const candidates = [key.remoteJid, key.remoteJidAlt];
  for (const jid of candidates) {
    if (jid && jid.endsWith('@s.whatsapp.net')) {
      const digits = userPart(jid).replace(/\D/g, '');
      if (digits.length >= 8) return `+${digits}`;
    }
  }
  return null;
}

/**
 * Texto legível da mensagem. Mídia sem legenda vira um marcador (o arquivo vai em `media`).
 * @param {Record<string, any> | null | undefined} message
 * @returns {string | null} `null` = não é mensagem de conversa (reação, protocolo…)
 */
export function textOf(message) {
  if (!message) return null;
  const m = message.ephemeralMessage?.message ?? message.viewOnceMessage?.message ?? message;
  if (typeof m.conversation === 'string') return m.conversation;
  if (m.extendedTextMessage?.text) return m.extendedTextMessage.text;
  if (m.imageMessage) return m.imageMessage.caption ? `[imagem] ${m.imageMessage.caption}` : '[imagem]';
  if (m.videoMessage) return m.videoMessage.caption ? `[vídeo] ${m.videoMessage.caption}` : '[vídeo]';
  if (m.documentMessage)
    return `[documento] ${m.documentMessage.fileName ?? m.documentMessage.caption ?? ''}`.trim();
  if (m.audioMessage) return '[áudio]';
  if (m.stickerMessage) return '[figurinha]';
  if (m.locationMessage) return '[localização]';
  if (m.contactMessage || m.contactsArrayMessage) return '[contato]';
  if (m.buttonsResponseMessage?.selectedDisplayText) return m.buttonsResponseMessage.selectedDisplayText;
  if (m.listResponseMessage?.title) return m.listResponseMessage.title;
  return null;
}

/**
 * Mensagem recebida → evento para a API (ou `null` se deve ser ignorada).
 * @param {any} msg WAMessage
 */
export function inboundEvent(msg) {
  const key = msg?.key ?? {};
  if (key.fromMe) return null;
  if (isGroupOrBroadcast(key.remoteJid)) return null;
  const text = textOf(msg.message);
  if (text === null || !key.id) return null;
  const ts = Number(msg.messageTimestamp ?? 0);
  const media = mediaOf(msg.message);
  return {
    type: 'message',
    messageId: String(key.id),
    jid: String(key.remoteJid),
    phone: phoneOf(key),
    pushName: typeof msg.pushName === 'string' ? msg.pushName : null,
    text: text.slice(0, 4000),
    ...(media ? { media } : {}),
    timestamp: new Date((ts > 0 ? ts : Date.now() / 1000) * 1000).toISOString(),
  };
}

/** Status do Baileys (proto.WebMessageInfo.Status) → status da API. */
const ACK = /** @type {const} */ ({ 2: 'sent', 3: 'delivered', 4: 'read', 5: 'read' });

/**
 * @param {any} update WAMessageUpdate
 */
export function statusEvent(update) {
  if (!update?.key?.fromMe || !update.key.id) return null;
  const code = update.update?.status;
  const status = typeof code === 'number' ? ACK[/** @type {2|3|4|5} */ (code)] : undefined;
  if (!status) return null;
  return { type: 'status', messageId: String(update.key.id), status };
}

/**
 * Destino do envio: JID já conhecido (`…@s.whatsapp.net`/`…@lid`) ou telefone.
 * @param {string} to
 */
export function jidFor(to) {
  if (to.includes('@')) return to;
  const digits = to.replace(/\D/g, '');
  if (digits.length < 8) throw new Error('destino inválido');
  return `${digits}@s.whatsapp.net`;
}

/** Tamanho máximo de mídia que o sidecar baixa/envia (igual ao gateway-ops). */
export const MEDIA_MAX_BYTES = 16 * 1024 * 1024;

/**
 * Mídia da mensagem (imagem, vídeo, áudio, documento, figurinha) — só os metadados; o arquivo é
 * baixado pelo servidor com `downloadMediaMessage`.
 * @param {Record<string, any> | null | undefined} message
 * @returns {{ kind: 'image'|'video'|'audio'|'document'|'sticker'; mime: string; filename: string | null; size: number | null } | null}
 */
export function mediaOf(message) {
  if (!message) return null;
  const m = message.ephemeralMessage?.message ?? message.viewOnceMessage?.message ?? message;
  /** @type {[string, 'image'|'video'|'audio'|'document'|'sticker'][]} */
  const kinds = [
    ['imageMessage', 'image'],
    ['videoMessage', 'video'],
    ['audioMessage', 'audio'],
    ['documentMessage', 'document'],
    ['documentWithCaptionMessage', 'document'],
    ['stickerMessage', 'sticker'],
  ];
  for (const [field, kind] of kinds) {
    const node =
      field === 'documentWithCaptionMessage'
        ? m.documentWithCaptionMessage?.message?.documentMessage
        : m[field];
    if (!node) continue;
    const mime = String(node.mimetype ?? '').split(';')[0]?.trim() || 'application/octet-stream';
    const size = Number(node.fileLength ?? 0);
    return {
      kind,
      mime,
      filename: typeof node.fileName === 'string' ? node.fileName.slice(0, 200) : null,
      size: Number.isFinite(size) && size > 0 ? size : null,
    };
  }
  return null;
}

/**
 * Conteúdo do `sendMessage` do Baileys para um arquivo.
 * @param {{ mime: string; filename?: string; caption?: string; ptt?: boolean }} media
 * @param {Buffer} data
 */
export function mediaContent(media, data) {
  const mime = String(media.mime || 'application/octet-stream');
  const caption = media.caption ? String(media.caption).slice(0, 1024) : undefined;
  if (mime.startsWith('image/')) return { image: data, ...(caption ? { caption } : {}) };
  if (mime.startsWith('video/')) return { video: data, ...(caption ? { caption } : {}) };
  if (mime.startsWith('audio/')) {
    return media.ptt
      ? { audio: data, mimetype: 'audio/ogg; codecs=opus', ptt: true }
      : { audio: data, mimetype: mime };
  }
  return {
    document: data,
    mimetype: mime,
    fileName: String(media.filename || 'arquivo').slice(0, 200),
    ...(caption ? { caption } : {}),
  };
}
