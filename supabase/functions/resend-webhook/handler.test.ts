// node --experimental-strip-types --test supabase/functions/resend-webhook/handler.test.ts
import { test } from "node:test";
import assert from "node:assert/strict";
import { handleWebhook, sign, TOLERANCE_SECONDS } from "./handler.ts";

const SECRET = "whsec_" + Buffer.from("clave-de-prueba-32-bytes-xxxxxxx").toString("base64");
const NOW = 1_800_000_000;

async function request(body: object | string, opts: { secret?: string; ts?: number; method?: string; sig?: string } = {}) {
  const raw = typeof body === "string" ? body : JSON.stringify(body);
  const ts = String(opts.ts ?? NOW);
  const sig = opts.sig ?? `v1,${await sign(opts.secret ?? SECRET, "msg_1", ts, raw)}`;
  return new Request("https://x/functions/v1/resend-webhook", {
    method: opts.method ?? "POST",
    headers: { "svix-id": "msg_1", "svix-timestamp": ts, "svix-signature": sig },
    body: opts.method === "GET" ? undefined : raw,
  });
}

function deps(calls: string[]) {
  return {
    secret: SECRET,
    now: () => NOW,
    log: () => {},
    unsubscribeEmail: async (email: string) => { calls.push(email); return 2; },
  };
}

const suppression = { type: "suppression.added", data: { email: " El@Example.com ", origin: "bounce" } };

test("una supresión válida da de baja el correo normalizado", async () => {
  const calls: string[] = [];
  const res = await handleWebhook(await request(suppression), deps(calls));
  assert.equal(res.status, 200);
  assert.deepEqual(calls, ["el@example.com"]);
  assert.equal((await res.json()).unsubscribed, 2);
});

test("acepta si alguna de varias firmas es válida", async () => {
  const raw = JSON.stringify(suppression);
  const good = await sign(SECRET, "msg_1", String(NOW), raw);
  const calls: string[] = [];
  const res = await handleWebhook(await request(raw, { sig: `v1,AAAA v1,${good}` }), deps(calls));
  assert.equal(res.status, 200);
  assert.equal(calls.length, 1);
});

test("rechaza firma de otro secreto, sin firma o vieja", async () => {
  const other = "whsec_" + Buffer.from("otra-clave").toString("base64");
  for (const req of [
    await request(suppression, { secret: other }),
    await request(suppression, { sig: "" }),
    await request(suppression, { ts: NOW - TOLERANCE_SECONDS - 1 }),
  ]) {
    const calls: string[] = [];
    const res = await handleWebhook(req, deps(calls));
    assert.equal(res.status, 401);
    assert.equal(calls.length, 0);
  }
});

test("el cuerpo alterado no pasa la firma", async () => {
  const raw = JSON.stringify(suppression);
  const sig = `v1,${await sign(SECRET, "msg_1", String(NOW), raw)}`;
  const req = new Request("https://x", {
    method: "POST",
    headers: { "svix-id": "msg_1", "svix-timestamp": String(NOW), "svix-signature": sig },
    body: raw.replace("El@", "Otro@"),
  });
  assert.equal((await handleWebhook(req, deps([]))).status, 401);
});

test("ignora otros eventos con 200 y sin tocar la base", async () => {
  const calls: string[] = [];
  const res = await handleWebhook(await request({ type: "email.delivered", data: {} }), deps(calls));
  assert.equal(res.status, 200);
  assert.equal(calls.length, 0);
});

test("sin secreto configurado responde 500; GET responde 405", async () => {
  assert.equal((await handleWebhook(await request(suppression), { ...deps([]), secret: "" })).status, 500);
  assert.equal((await handleWebhook(await request(suppression, { method: "GET" }), deps([]))).status, 405);
});
