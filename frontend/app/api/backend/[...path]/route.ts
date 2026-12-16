/**
 * Server-side proxy (Backend-for-Frontend) for the SOLARA dashboard.
 *
 * The browser calls same-origin `/api/backend/<path>` instead of hitting the
 * backend directly. This handler:
 *   1. requires a valid NextAuth session (signed-in @solara.in user), and
 *   2. forwards the request to the real backend with the server-only API key.
 *
 * The backend URL and key live in server-only env vars (BACKEND_URL,
 * BACKEND_API_KEY) and are never exposed to the browser bundle.
 */
import { NextRequest, NextResponse } from "next/server";
import { auth } from "@/lib/auth";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

const BACKEND_URL = (process.env.BACKEND_URL ?? "http://localhost:8000").replace(/\/+$/, "");
const BACKEND_API_KEY = process.env.BACKEND_API_KEY ?? "";

async function proxy(req: NextRequest, path: string[]): Promise<Response> {
  // Only authenticated dashboard users may use the proxy. (middleware also
  // gates /api/* — this is defence in depth.)
  const session = await auth();
  if (!session?.user?.email) {
    return NextResponse.json({ error: "Not authenticated" }, { status: 401 });
  }

  const target = `${BACKEND_URL}/${path.join("/")}${req.nextUrl.search}`;

  const headers: Record<string, string> = { accept: "application/json" };
  if (BACKEND_API_KEY) headers["x-api-key"] = BACKEND_API_KEY;

  const method = req.method.toUpperCase();
  let body: ArrayBuffer | undefined;
  if (method !== "GET" && method !== "HEAD") {
    body = await req.arrayBuffer();
    const ct = req.headers.get("content-type");
    if (ct) headers["content-type"] = ct;
  }

  let res: Response;
  try {
    res = await fetch(target, { method, headers, body, cache: "no-store" });
  } catch {
    return NextResponse.json({ error: "Backend unreachable" }, { status: 502 });
  }

  // Pass through status + body + content-type (handles JSON and file downloads).
  const out = new NextResponse(await res.arrayBuffer(), { status: res.status });
  for (const h of ["content-type", "content-disposition"]) {
    const v = res.headers.get(h);
    if (v) out.headers.set(h, v);
  }
  return out;
}

type Ctx = { params: { path?: string[] } };
const handler = (req: NextRequest, { params }: Ctx) => proxy(req, params.path ?? []);

export const GET = handler;
export const POST = handler;
export const PUT = handler;
export const PATCH = handler;
export const DELETE = handler;
