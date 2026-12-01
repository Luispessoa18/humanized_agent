import assert from 'node:assert/strict';
import { test } from 'node:test';
import { inboundEvent, jidFor, phoneOf, statusEvent, textOf } from '../src/messages.js';

test('telefone: JID comum e LID com remoteJidAlt', () => {
  assert.equal(phoneOf({ remoteJid: '5511999998888@s.whatsapp.net' }), '+5511999998888');
  assert.equal(
    phoneOf({ remoteJid: '123456789@lid', remoteJidAlt: '5521988887777@s.whatsapp.net' }),
    '+5521988887777',
  );
  assert.equal(phoneOf({ remoteJid: '123456789@lid' }), null);
});

test('texto: conversa, texto estendido, legenda e mídia', () => {
  assert.equal(textOf({ conversation: 'oi' }), 'oi');
  assert.equal(textOf({ extendedTextMessage: { text: 'link' } }), 'link');
  assert.equal(textOf({ imageMessage: { caption: 'nota' } }), '[imagem] nota');
  assert.equal(textOf({ audioMessage: {} }), '[áudio]');
  assert.equal(textOf({ ephemeralMessage: { message: { conversation: 'efêmera' } } }), 'efêmera');
  assert.equal(textOf({ reactionMessage: { text: '👍' } }), null);
});

test('entrada: ignora as próprias, grupos e status', () => {
  const base = { key: { id: 'A1', remoteJid: '5511999998888@s.whatsapp.net' }, message: { conversation: 'olá' }, messageTimestamp: 1763042400, pushName: 'Ana' };
  assert.deepEqual(inboundEvent(base), {
    type: 'message',
    messageId: 'A1',
    jid: '5511999998888@s.whatsapp.net',
    phone: '+5511999998888',
    pushName: 'Ana',
    text: 'olá',
    timestamp: new Date(1763042400 * 1000).toISOString(),
  });
  assert.equal(inboundEvent({ ...base, key: { ...base.key, fromMe: true } }), null);
  assert.equal(inboundEvent({ ...base, key: { ...base.key, remoteJid: '1203@g.us' } }), null);
  assert.equal(inboundEvent({ ...base, key: { ...base.key, remoteJid: 'status@broadcast' } }), null);
});

test('status de entrega das mensagens enviadas', () => {
  assert.deepEqual(statusEvent({ key: { id: 'X', fromMe: true }, update: { status: 3 } }), {
    type: 'status',
    messageId: 'X',
    status: 'delivered',
  });
  assert.equal(statusEvent({ key: { id: 'X', fromMe: false }, update: { status: 3 } }), null);
});

test('destino: telefone vira JID; JID passa direto', () => {
  assert.equal(jidFor('+55 11 99999-8888'), '5511999998888@s.whatsapp.net');
  assert.equal(jidFor('123@lid'), '123@lid');
  assert.throws(() => jidFor('123'));
});

test('mídia: metadados da imagem e do documento com legenda', async () => {
  const { mediaOf, inboundEvent } = await import('../src/messages.js');
  assert.deepEqual(mediaOf({ imageMessage: { mimetype: 'image/jpeg', fileLength: 1234, caption: 'pix' } }), {
    kind: 'image',
    mime: 'image/jpeg',
    filename: null,
    size: 1234,
  });
  assert.deepEqual(
    mediaOf({
      documentWithCaptionMessage: {
        message: { documentMessage: { mimetype: 'application/pdf', fileName: 'comprovante.pdf' } },
      },
    }),
    { kind: 'document', mime: 'application/pdf', filename: 'comprovante.pdf', size: null },
  );
  assert.equal(mediaOf({ conversation: 'oi' }), null);
  const ev = inboundEvent({
    key: { id: 'A1', remoteJid: '5511988887777@s.whatsapp.net' },
    message: { audioMessage: { mimetype: 'audio/ogg; codecs=opus', ptt: true } },
  });
  assert.equal(ev?.text, '[áudio]');
  assert.equal(ev?.media?.mime, 'audio/ogg');
});

test('mídia: conteúdo do envio por tipo (voz vira ptt ogg/opus)', async () => {
  const { mediaContent } = await import('../src/messages.js');
  const buf = Buffer.from('x');
  assert.deepEqual(mediaContent({ mime: 'image/png', caption: 'segue' }, buf), { image: buf, caption: 'segue' });
  assert.deepEqual(mediaContent({ mime: 'audio/webm', ptt: true }, buf), {
    audio: buf,
    mimetype: 'audio/ogg; codecs=opus',
    ptt: true,
  });
  assert.deepEqual(mediaContent({ mime: 'application/pdf', filename: 'a.pdf' }, buf), {
    document: buf,
    mimetype: 'application/pdf',
    fileName: 'a.pdf',
  });
});
