// Despliegue: supabase functions deploy resend-webhook --no-verify-jwt
// (Resend no manda el JWT de Supabase; la seguridad es la firma de Svix).
// Secret: RESEND_WEBHOOK_SECRET (el "Signing secret" del webhook en Resend).
import { handleWebhook } from "./handler.ts";

const SUPABASE_URL = Deno.env.get("SUPABASE_URL") ?? "";
const SERVICE_ROLE_KEY = Deno.env.get("SUPABASE_SERVICE_ROLE_KEY") ?? "";

async function unsubscribeEmail(email: string): Promise<number> {
  const now = new Date().toISOString();
  const url = new URL(`${SUPABASE_URL}/rest/v1/alert_subscriptions`);
  url.searchParams.set("email", `eq.${email}`);
  url.searchParams.set("status", "in.(pending,active)");
  const response = await fetch(url, {
    method: "PATCH",
    headers: {
      apikey: SERVICE_ROLE_KEY,
      Authorization: `Bearer ${SERVICE_ROLE_KEY}`,
      "Content-Type": "application/json",
      Prefer: "return=representation",
    },
    body: JSON.stringify({ status: "unsubscribed", unsubscribed_at: now, updated_at: now }),
    signal: AbortSignal.timeout(5000),
  });
  if (!response.ok) throw new Error(`PostgREST ${response.status}`);
  const rows = await response.json();
  return Array.isArray(rows) ? rows.length : 0;
}

Deno.serve((req) =>
  handleWebhook(req, { secret: Deno.env.get("RESEND_WEBHOOK_SECRET") ?? "", unsubscribeEmail })
);
