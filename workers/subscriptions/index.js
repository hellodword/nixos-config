import {reply} from "./auth.js";

const formats = {
  linux: ["linux.json", "application/json"],
  "sing-box": ["sing-box.json", "application/json"],
  shadowrocket: ["shadowrocket.conf", "text/plain; charset=utf-8"],
  "shadowrocket-subscribe": ["shadowrocket.txt", "text/plain; charset=utf-8"],
  "shadowrocket-config": ["shadowrocket-config.conf", "text/plain; charset=utf-8"],
};

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    // Cloudflare selects the Worker by route; the final segment identifies the subscription.
    const path = url.pathname.slice(url.pathname.lastIndexOf("/"));
    if (request.method !== "GET" || url.protocol !== "https:" ||
        !/^\/[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/.test(path)) {
      return reply(null, 404);
    }
    const rootMetadata = await env.ASSETS.fetch(new Request(new URL(`${path}/metadata.json`, url.origin)));
    if (!rootMetadata.ok) {
      await rootMetadata.body?.cancel();
      return reply(null, rootMetadata.status === 404 ? 404 : 502);
    }
    let client = url.searchParams.get("client")?.toLowerCase();
    if (client === undefined) {
      const agent = request.headers.get("User-Agent") ?? "";
      if (/shadowrocket\//i.test(agent)) client = "shadowrocket";
      else if (/sing-box|\b(?:sfa|sfi|sfm|sft)\//i.test(agent)) client = "sing-box";
    }
    if (!Object.hasOwn(formats, client)) {
      await rootMetadata.body?.cancel();
      return reply("Specify ?client=linux, sing-box, shadowrocket, shadowrocket-subscribe or shadowrocket-config\n", 400, "text/plain; charset=utf-8");
    }
    const mode = url.searchParams.get("mode") ?? "hy2";
    if (!["hy2", "trojan", "trojan-chain"].includes(mode)) {
      await rootMetadata.body?.cancel();
      return reply("Specify mode=hy2, trojan or trojan-chain\n", 400, "text/plain; charset=utf-8");
    }
    const folder = mode === "hy2" ? path : `${path}/${mode}`;
    const [filename, contentType] = formats[client];
    const asset = await env.ASSETS.fetch(new Request(new URL(`${folder}/${filename}`, url.origin)));
    if (!asset.ok) {
      await rootMetadata.body?.cancel();
      await asset.body?.cancel();
      return reply(null, asset.status === 404 ? 404 : 502);
    }
    let disposition = null;
    if (client === "shadowrocket" || client === "shadowrocket-config" || client === "sing-box") {
      const metadata = mode === "hy2"
        ? rootMetadata
        : await env.ASSETS.fetch(new Request(new URL(`${folder}/metadata.json`, url.origin)));
      if (mode !== "hy2") await rootMetadata.body?.cancel();
      if (!metadata.ok) {
        await metadata.body?.cancel();
        await asset.body?.cancel();
        return reply(null, metadata.status === 404 ? 404 : 502);
      }
      let parsed;
      try {
        parsed = await metadata.json();
      } catch {
        await asset.body?.cancel();
        return reply(null, 502);
      }
      if (!parsed || typeof parsed !== "object" || Array.isArray(parsed) ||
          typeof parsed.id !== "string" || !parsed.id ||
          typeof parsed.name !== "string" || !parsed.name) {
        await asset.body?.cancel();
        return reply(null, 502);
      }
      const {id, name} = parsed;
      const suffix = client === "sing-box" ? ".json" : ".conf";
      const asciiName = (mode === "hy2" ? id : `${id}-${mode}`) + suffix;
      const encodedName = encodeURIComponent(name + suffix).replace(/['()*]/g,
        character => `%${character.charCodeAt(0).toString(16).toUpperCase()}`);
      disposition = `attachment; filename="${asciiName}"; filename*=UTF-8''${encodedName}`;
    } else {
      await rootMetadata.body?.cancel();
    }
    const response = reply(asset.body, 200, contentType);
    response.headers.set("Vary", "User-Agent");
    if (disposition !== null) response.headers.set("Content-Disposition", disposition);
    return response;
  },
};
