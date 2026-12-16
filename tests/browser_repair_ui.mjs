import fs from "node:fs/promises";
import path from "node:path";
import assert from "node:assert/strict";
import { createRequire } from "node:module";

const modules = process.env.NODE_RUNTIME_MODULES;
const require = createRequire(modules ? path.join(modules, "package.json") : import.meta.url);
const { chromium } = require("playwright");
const browser = await chromium.launch({ channel: process.env.BROWSER_CHANNEL || "msedge", headless: true });
const [rendered, output] = process.argv.slice(2);
const html = await fs.readFile(rendered, "utf8");
const origin = "http://127.0.0.1:18765";
const summary = [];
try {
  for (const [name, width, height] of [["desktop", 1440, 1000], ["mobile", 390, 844]]) {
    const page = await browser.newPage({ viewport: { width, height } });
    const calls = [], errors = [];
    page.on("pageerror", (error) => errors.push(String(error)));
    await page.route("**/*", async (route) => {
      const url = new URL(route.request().url());
      if (url.origin !== origin) return route.abort();
      if (url.pathname === "/") return route.fulfill({ contentType: "text/html", body: html });
      if (url.pathname.startsWith("/static/")) {
        const file = path.resolve("app", "." + url.pathname);
        if (!file.startsWith(path.resolve("app/static") + path.sep)) return route.abort();
        try {
          return route.fulfill({ body: await fs.readFile(file),
            contentType: file.endsWith(".js") ? "text/javascript" :
              file.endsWith(".css") ? "text/css" : "application/octet-stream" });
        } catch { return route.fulfill({ status: 404, body: "" }); }
      }
      if (url.pathname === "/refresh/card/verify") {
        calls.push(route.request().postDataJSON());
        return route.fulfill({ contentType: "application/json", body: JSON.stringify({
          success: true, confirmation_token: "synthetic-preview",
          subject: { order_no: "LOCAL-0001", email: "owner@example.com", product_name: "Synthetic JSON",
            seat_type: "standard", code_hint: "****TEST", delivered_at: "2026-09-18T00:00:00" },
        }) });
      }
      return route.fulfill({ contentType: "application/json", body: "{}" });
    });
    await page.goto(origin + "/?tab=refresh");
    await page.locator("#tabRefresh").click();
    const field = page.locator("#repairDownloadToken");
    await field.waitFor({ state: "visible" });
    await page.locator("#repairCode").fill("LOCAL-CARD-TEST");
    await field.fill("https://untrusted.example/redeem/delivery/synthetic-token");
    await page.locator("#repairVerifyButton").click();
    await page.locator("#repairAlert:not([hidden])").waitFor();
    assert.equal(calls.length, 0, "foreign URL must not be sent");
    await field.fill(origin + "/redeem/delivery/synthetic-token");
    await page.screenshot({ path: path.join(output, `repair-${name}-form.png`), fullPage: true });
    const bounds = await field.boundingBox();
    assert.ok(bounds.width > 150 && bounds.x >= 0 && bounds.x + bounds.width <= width + 1);
    assert.equal(await field.getAttribute("type"), "password");
    await page.locator("#repairVerifyButton").click();
    await page.locator("#repairOrder[open]").waitFor();
    assert.deepEqual(calls, [{ code: "LOCAL-CARD-TEST", download_token: "synthetic-token", turnstile_token: null }]);
    const dialog = await page.locator("#repairOrder").boundingBox();
    assert.ok(dialog.x >= 0 && dialog.y >= 0 && dialog.x + dialog.width <= width + 1 &&
      dialog.y + dialog.height <= height + 1, "confirmation must fit viewport");
    await page.screenshot({ path: path.join(output, `repair-${name}-confirmation.png`), fullPage: true });
    await page.locator("#repairChangeCode").click();
    assert.equal(await field.inputValue(), "", "reset must clear bearer credential");
    assert.deepEqual(errors, []);
    summary.push({ name, viewport: { width, height }, field: bounds, dialog,
      requests: calls.length, foreignUrlRejected: true, tokenCleared: true, pageErrors: errors });
    await page.close();
  }
  await fs.writeFile(path.join(output, "repair-ui-results.json"), JSON.stringify(summary, null, 2));
  console.log(JSON.stringify(summary));
} finally {
  await browser.close();
}
