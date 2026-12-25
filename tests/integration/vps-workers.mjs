import assert from "node:assert/strict";
import {timingSafeEqual} from "node:crypto";
import {readFile} from "node:fs/promises";
import path from "node:path";
import {pathToFileURL} from "node:url";
import test from "node:test";

crypto.subtle.timingSafeEqual ??= timingSafeEqual;
const root = process.env.VPS_DIRECTORY;

test("certificate credentials remain at the Porkbun boundary", async () => {
  const dir = path.join(root, "workers/certificates");
  const worker = (await import(pathToFileURL(path.join(dir, "index.js")))).default;
  const env = JSON.parse(await readFile(path.join(root, "secrets/certificates.json")));
  const metadata = JSON.parse(await readFile(path.join(root, "metadata.json")));
  const certificate = JSON.parse(await readFile(path.join(root, "nodes/edge", metadata.nodes.edge.release, "certificate.json")));
  const original = globalThis.fetch;
  let calls = 0;
  globalThis.fetch = async (url, options) => {
    calls++;
    assert.equal(url, "https://api.porkbun.com/api/json/v3/ssl/retrieve/example.com");
    assert.deepEqual(JSON.parse(options.body), {apikey: env.PORKBUN_API_KEY, secretapikey: env.PORKBUN_SECRET_KEY});
    return Response.json({status: "SUCCESS", certificatechain: "fixture-certificate", privatekey: "fixture-key"});
  };
  try {
    const request = new Request(certificate.url, {headers: {authorization: `Bearer ${certificate.token}`}});
    assert.deepEqual(await (await worker.fetch(request, env)).json(), {certificate: "fixture-certificate", key: "fixture-key"});
    const httpUrl = certificate.url.replace(/^https:/, "http:");
    assert.equal((await worker.fetch(new Request(httpUrl, {headers: {authorization: `Bearer ${certificate.token}`}}), env)).status, 404);
    for (const malformed of [`bearer ${certificate.token}`, `Bearer  ${certificate.token}`, `Bearer ${certificate.token} extra`, certificate.token]) {
      const rejected = new Request(certificate.url, {headers: {authorization: malformed}});
      assert.equal((await worker.fetch(rejected, env)).status, 401);
    }
    env.ACCESS = "{corrupt";
    assert.equal((await worker.fetch(request, env)).status, 401);
    env.ACCESS = "{}";
    assert.equal((await worker.fetch(request, env)).status, 401);
    assert.equal(calls, 1);
  } finally { globalThis.fetch = original; }
});

test("subscription worker distinguishes upstream 5xx from 404 and cancels unused bodies", async () => {
  const dir = path.join(root, "workers/subscriptions");
  const worker = (await import(pathToFileURL(path.join(dir, "index.js")))).default;
  const uuid = "/35f4c777-f5ad-43d1-8f53-a736d5ccab62";
  let cancelled = 0;
  const trackedStream = text => new ReadableStream({
    start(controller) {
      controller.enqueue(new TextEncoder().encode(text));
    },
    cancel() {
      cancelled++;
    },
  });
  const env503 = {
    ASSETS: {
      async fetch() {
        return new Response(trackedStream("unavailable"), {status: 503});
      },
    },
  };
  const res502 = await worker.fetch(new Request(`https://example.com/route${uuid}?client=linux`), env503);
  assert.equal(res502.status, 502);
  assert.equal(cancelled, 1);

  cancelled = 0;
  const envTrojanFail = {
    ASSETS: {
      async fetch(req) {
        const pathname = new URL(req.url).pathname;
        if (pathname === `${uuid}/metadata.json`) {
          return new Response(trackedStream(JSON.stringify({id: "primary", name: "Primary"})), {status: 200});
        }
        if (pathname === `${uuid}/trojan/sing-box.json`) {
          return new Response(trackedStream("{}"), {status: 200});
        }
        return new Response(trackedStream("broken"), {status: 500});
      },
    },
  };
  const trojanRes = await worker.fetch(new Request(`https://example.com/route${uuid}?client=sing-box&mode=trojan`), envTrojanFail);
  assert.equal(trojanRes.status, 502);
  assert.equal(cancelled, 3);

  for (const mode of ["hy2", "trojan"]) {
    for (const badMetadata of [
      "{corrupt",
      "null",
      "[]",
      "{}",
      JSON.stringify({id: "primary"}),
      JSON.stringify({name: "Primary"}),
      JSON.stringify({id: 123, name: "Primary"}),
      JSON.stringify({id: "primary", name: ""}),
    ]) {
      let assetCancelled = 0;
      let rootCancelled = 0;
      const envMalformed = {
        ASSETS: {
          async fetch(req) {
            const pathname = new URL(req.url).pathname;
            if (pathname === `${uuid}/metadata.json`) {
              const payload = mode === "hy2" ? badMetadata : JSON.stringify({id: "primary", name: "Primary"});
              return new Response(new ReadableStream({
                start(controller) {
                  controller.enqueue(new TextEncoder().encode(payload));
                  controller.close();
                },
                cancel() {
                  rootCancelled++;
                },
              }), {status: 200});
            }
            if (pathname === `${uuid}/trojan/metadata.json`) {
              return new Response(badMetadata, {status: 200});
            }
            return new Response(new ReadableStream({
              start(controller) {
                controller.enqueue(new TextEncoder().encode("{}"));
              },
              cancel() {
                assetCancelled++;
              },
            }), {status: 200});
          },
        },
      };
      const res = await worker.fetch(
        new Request(`https://example.com/route${uuid}?client=sing-box&mode=${mode}`),
        envMalformed,
      );
      assert.equal(res.status, 502);
      assert.equal(assetCancelled, 1);
      if (mode !== "hy2") assert.equal(rootCancelled, 1);
    }
  }
});
