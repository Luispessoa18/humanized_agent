# WhatsApp dos atendentes por QR code (Baileys) — ver docs/08.
FROM node:22-alpine
RUN apk add --no-cache ffmpeg
WORKDIR /app
ENV NODE_ENV=production DATA_DIR=/data/sessions PORT=3010
COPY package.json package-lock.json* ./
RUN npm install --omit=dev --no-audit --no-fund && npm cache clean --force
COPY src ./src
RUN mkdir -p /data/sessions && chown -R node:node /data /app
USER node
EXPOSE 3010
HEALTHCHECK --interval=15s --timeout=3s --retries=5 \
  CMD wget -qO- http://127.0.0.1:3010/health >/dev/null || exit 1
CMD ["node", "src/server.js"]
