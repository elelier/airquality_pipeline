// Webhook de Resend (#65): cuando Resend suprime un correo (rebote duro,
// queja de spam o supresión manual), damos de baja sus suscripciones de
// alertas para no volver a escribirle. La baja se borra a los 10 días como
// cualquier otra (alerts_job.py, DATA_RETENTION_DAYS).
//
// Resend firma con Svix: cabeceras svix-id, svix-timestamp y svix-signature;
// se firma `${id}.${timestamp}.${body}` con HMAC-SHA256 y el secreto whsec_...

export const TOLERANCE_SECONDS = 5 * 60;

export type Deps = {
  secret: string;
  unsubscribeEmail: (email: string) => Promise<number>;
  now?: () => number; // segundos epoch
  log?: (message: string) => void;
};

function base64ToBytes(value: string): Uint8Array {
  const binary = atob(value);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
  return bytes;
}

function bytesToBase64(bytes: ArrayBuffer): string {
  let binary = "";
  for (const byte of new Uint8Array(bytes)) binary += String.fromCharCode(byte);
  return btoa(binary);
}

function timingSafeEqual(a: string, b: string): boolean {
  if (a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}

export async function sign(secret: string, id: string, timestamp: string, body: string): Promise<string> {
  const key = await crypto.subtle.importKey(
    "raw",
    base64ToBytes(secret.replace(/^whsec_/, "")),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"],
  );
  const mac = await crypto.subtle.sign("HMAC", key, new TextEncoder().encode(`${id}.${timestamp}.${body}`));
  return bytesToBase64(mac);
}

export async function verifySignature(
  secret: string,
  headers: Headers,
  body: string,
  nowSeconds: number,
): Promise<boolean> {
  const id = headers.get("svix-id");
  const timestamp = headers.get("svix-timestamp");
  const signatures = headers.get("svix-signature");
  if (!id || !timestamp || !signatures) return false;
  const ts = Number(timestamp);
  if (!Number.isFinite(ts) || Math.abs(nowSeconds - ts) > TOLERANCE_SECONDS) return false;
  const expected = await sign(secret, id, timestamp, body);
  // Puede traer varias firmas separadas por espacio: "v1,abc v1,def".
  return signatures.split(" ").some((entry) => {
    const [version, value] = entry.split(",");
    return version === "v1" && !!value && timingSafeEqual(value, expected);
  });
}

export function maskEmail(email: string): string {
  const [local, domain] = email.split("@");
  return domain ? `${local.slice(0, 1)}***@${domain}` : "***";
}

function json(status: number, body: Record<string, unknown>): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

export async function handleWebhook(req: Request, deps: Deps): Promise<Response> {
  const log = deps.log ?? console.log;
  if (req.method !== "POST") return json(405, { ok: false });
  if (!deps.secret) {
    log("resend-webhook: falta RESEND_WEBHOOK_SECRET");
    return json(500, { ok: false });
  }

  const body = await req.text();
  const now = deps.now ? deps.now() : Math.floor(Date.now() / 1000);
  if (!(await verifySignature(deps.secret, req.headers, body, now))) {
    return json(401, { ok: false });
  }

  let event: { type?: string; data?: { email?: string; origin?: string } };
  try {
    event = JSON.parse(body);
  } catch {
    return json(400, { ok: false });
  }

  if (event.type !== "suppression.added") {
    // Otros eventos no nos interesan; 200 para que Resend no los reintente.
    return json(200, { ok: true, ignored: event.type ?? null });
  }

  const email = (event.data?.email ?? "").trim().toLowerCase();
  if (!email.includes("@")) return json(200, { ok: true, ignored: "no_email" });

  const count = await deps.unsubscribeEmail(email);
  log(`resend-webhook: ${maskEmail(email)} suprimido (${event.data?.origin ?? "?"}), ${count} suscripción(es) dadas de baja`);
  return json(200, { ok: true, unsubscribed: count });
}
