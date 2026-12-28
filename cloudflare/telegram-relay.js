/**
 * Remanso Telegram relay — Cloudflare Worker.
 *
 * Зачем: трафик между нашим сервером в России и серверами Telegram блокируется в обе стороны.
 * Worker работает на серверах Cloudflare и стоит посередине.
 *
 * 1) Telegram → Worker /webhook → https://api.remanso.ru/telegram/webhook
 *    Ответ сервера (например, sendMessage) возвращается Telegram как есть.
 * 2) (на будущее) Наш сервер → Worker /bot<token>/<method> → api.telegram.org
 *    Нужен для исходящих сообщений бота (напоминания и т.п.). Работает, только если
 *    в настройках Worker задан секрет RELAY_KEY и запрос пришёл с заголовком X-Relay-Key.
 * 4) Почта: наш сервер → Worker /mail → SMTP почты Рег.ру (mail.hosting.reg.ru:465).
 *    У Selectel исходящие порты 25/465/587 закрыты, а HTTPS к Cloudflare — открыт.
 *    Нужны секреты Worker: RELAY_KEY, SMTP_USER, SMTP_PASS (и при желании SMTP_HOST, SMTP_PORT).
 * 3) Зеркало сайта для пользователей с VPN (Mini App в Telegram):
 *    запросы с зарубежных адресов до серверов в России часто отсекаются, а Cloudflare до нас доходит.
 *    /api/... → https://api.remanso.ru/...   всё остальное → https://remanso.ru/...
 *    Сайт сам понимает, что открыт через Worker, и ходит в API через /api того же адреса.
 *
 * Код хранится в репозитории, а запускается в Cloudflare: вставьте его в редактор Worker и нажмите Deploy.
 */

import { connect } from "cloudflare:sockets";

const BACKEND_WEBHOOK = "https://api.remanso.ru/telegram/webhook";
const SITE = "https://remanso.ru";
const API = "https://api.remanso.ru";
// Заголовки запроса, которые передаём дальше (куки и служебные заголовки Cloudflare не нужны)
const PASS_HEADERS = ["authorization", "content-type", "accept", "accept-language", "user-agent", "if-none-match", "if-modified-since"];

function forwardHeaders(request) {
  const h = new Headers();
  for (const name of PASS_HEADERS) {
    const v = request.headers.get(name);
    if (v) h.set(name, v);
  }
  const ip = request.headers.get("cf-connecting-ip");
  if (ip) h.set("X-Forwarded-For", ip);
  return h;
}

/** Отправка письма по SMTP с TLS (порт 465) и авторизацией AUTH LOGIN. raw — готовое письмо (MIME, строки через CRLF). */
async function smtpSend(env, from, to, raw) {
  const socket = connect({ hostname: env.SMTP_HOST || "mail.hosting.reg.ru", port: Number(env.SMTP_PORT || 465) }, { secureTransport: "on" });
  const writer = socket.writable.getWriter();
  const reader = socket.readable.getReader();
  const enc = new TextEncoder(), dec = new TextDecoder();
  let buf = "";
  const reply = async () => {
    for (;;) {
      const lines = buf.split("\r\n");
      for (let i = 0; i < lines.length - 1; i++) {
        if (/^\d{3} /.test(lines[i])) {
          buf = lines.slice(i + 1).join("\r\n");
          return { code: Number(lines[i].slice(0, 3)), text: lines.slice(0, i + 1).join(" | ") };
        }
      }
      const { value, done } = await reader.read();
      if (done) throw new Error("SMTP: соединение закрыто");
      buf += dec.decode(value, { stream: true });
    }
  };
  const cmd = async (line, ok, shown) => {
    await writer.write(enc.encode(line + "\r\n"));
    const r = await reply();
    if (!ok.includes(r.code)) throw new Error(`SMTP ${shown || line.split(" ")[0]}: ${r.text}`);
    return r;
  };
  try {
    const hello = await reply();
    if (hello.code !== 220) throw new Error("SMTP приветствие: " + hello.text);
    await cmd("EHLO remanso.ru", [250]);
    await cmd("AUTH LOGIN", [334]);
    await cmd(btoa(env.SMTP_USER), [334], "логин");
    await cmd(btoa(env.SMTP_PASS), [235], "пароль");
    await cmd(`MAIL FROM:<${from}>`, [250]);
    await cmd(`RCPT TO:<${to}>`, [250, 251]);
    await cmd("DATA", [354]);
    // точка в начале строки удваивается (dot-stuffing), письмо заканчивается строкой "."
    const body = raw.replace(/\r?\n/g, "\r\n").replace(/^\./gm, "..");
    await cmd(body + "\r\n.", [250], "DATA");
    await writer.write(enc.encode("QUIT\r\n")).catch(() => {});
  } finally {
    try { await socket.close(); } catch (_) {}
  }
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);

    // 1) Входящие обновления от Telegram
    if (url.pathname === "/webhook" && request.method === "POST") {
      const backend = await fetch(BACKEND_WEBHOOK, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Telegram-Bot-Api-Secret-Token": request.headers.get("X-Telegram-Bot-Api-Secret-Token") || "",
        },
        body: await request.text(),
      });
      return new Response(await backend.text(), {
        status: backend.status,
        headers: { "Content-Type": "application/json" },
      });
    }

    // 2) Исходящие вызовы Bot API от нашего сервера
    if (url.pathname.startsWith("/bot")) {
      if (!env.RELAY_KEY || request.headers.get("X-Relay-Key") !== env.RELAY_KEY) {
        return new Response("Forbidden", { status: 403 });
      }
      const tg = await fetch("https://api.telegram.org" + url.pathname + url.search, {
        method: request.method,
        headers: { "Content-Type": request.headers.get("Content-Type") || "application/json" },
        body: request.method === "GET" || request.method === "HEAD" ? undefined : await request.text(),
      });
      return new Response(tg.body, { status: tg.status, headers: { "Content-Type": "application/json" } });
    }

    // 4) Почта от нашего сервера
    if (url.pathname === "/mail" && request.method === "POST") {
      if (!env.RELAY_KEY || request.headers.get("X-Relay-Key") !== env.RELAY_KEY) {
        return new Response("Forbidden", { status: 403 });
      }
      if (!env.SMTP_USER || !env.SMTP_PASS) return Response.json({ ok: false, error: "SMTP_USER/SMTP_PASS не заданы в секретах Worker" }, { status: 500 });
      try {
        const { from, to, raw } = await request.json();
        if (!/^[^@\s<>]+@[^@\s<>]+$/.test(from || "") || !/^[^@\s<>]+@[^@\s<>]+$/.test(to || "") || !raw) {
          return Response.json({ ok: false, error: "нужны from, to и raw" }, { status: 400 });
        }
        await smtpSend(env, from, to, raw);
        return Response.json({ ok: true });
      } catch (e) {
        return Response.json({ ok: false, error: String(e && e.message || e) }, { status: 502 });
      }
    }

    // 3) Зеркало API: /api/... → api.remanso.ru/...
    if (url.pathname === "/api" || url.pathname.startsWith("/api/")) {
      const target = API + (url.pathname.slice(4) || "/") + url.search;
      const hasBody = !["GET", "HEAD"].includes(request.method);
      const r = await fetch(target, {
        method: request.method,
        headers: forwardHeaders(request),
        body: hasBody ? await request.arrayBuffer() : undefined,
        redirect: "manual",
      });
      const headers = new Headers(r.headers);
      headers.set("Cache-Control", "no-store");
      return new Response(r.body, { status: r.status, headers });
    }

    // 3) Зеркало сайта: страница, значки и прочие файлы с remanso.ru (короткий кеш на стороне Cloudflare)
    if (request.method === "GET" || request.method === "HEAD") {
      const r = await fetch(SITE + url.pathname + url.search, {
        method: request.method,
        headers: forwardHeaders(request),
        cf: { cacheTtl: 60, cacheEverything: true },
      });
      const headers = new Headers(r.headers);
      headers.set("Cache-Control", "no-cache");
      return new Response(r.body, { status: r.status, headers });
    }

    return new Response("Method not allowed", { status: 405 });
  },
};
