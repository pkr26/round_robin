import { createServer, type Server } from "node:http";

// A real second origin in the same loopback address space. This deliberately
// avoids making Chromium's public-to-private network restriction the defense.
export async function startFramingAttacker(uiOrigin: string) {
  const server: Server = createServer((request, response) => {
    const target = new URL(request.url ?? "/", "http://127.0.0.1").searchParams.get("target");
    if (!target || new URL(target).origin !== uiOrigin) {
      response.writeHead(400).end("Expected the owned UI origin");
      return;
    }
    const escaped = target.replaceAll("&", "&amp;").replaceAll('"', "&quot;").replaceAll("<", "&lt;");
    response.writeHead(200, { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store" });
    response.end(`<!doctype html><title>Framing attacker fixture</title>
      <h1>Untrusted parent</h1><iframe title="Framed workspace" name="workspace"
      style="width:1280px;height:1000px" src="${escaped}"></iframe>`);
  });
  await new Promise<void>((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => { server.off("error", reject); resolve(); });
  });
  const origin = `http://127.0.0.1:${(server.address() as { port: number }).port}`;
  return {
    origin,
    url(target: string) { return `${origin}/?target=${encodeURIComponent(target)}`; },
    async close() {
      server.closeAllConnections();
      await new Promise<void>((resolve, reject) => server.close(error => error ? reject(error) : resolve()));
    },
  };
}
