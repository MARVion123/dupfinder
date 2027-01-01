/**
 * Headless browser smoke test for the Duplicate File Finder for Synology NAS UI.
 *
 *   cd tests/ui && npm install && npx playwright install chromium && npm test
 *
 * Self-contained: it builds a throwaway tree of duplicate files, starts the
 * server against a throwaway data dir, drives the real UI in Chromium, and
 * tears everything down. Nothing outside the temp directory is touched.
 *
 * Every console error, uncaught exception and failed request the page produces
 * is collected and reported at the end - a step can "pass" visually while the
 * page is quietly throwing, and that should not go unnoticed.
 */

import { spawn, spawnSync } from "node:child_process";
import { chromium } from "playwright";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const REPO = path.resolve(HERE, "..", "..");
const SHOTS = path.join(HERE, "screenshots");
const PORT = 8791 + (process.pid % 100);
const BASE = `http://127.0.0.1:${PORT}`;
const PYTHON = process.env.DUPFINDER_PYTHON || "python";

const results = [];
const pageErrors = [];
const badResponses = [];

function step(name, ok, detail = "") {
  results.push({ name, ok, detail });
  console.log(`  ${ok ? "PASS" : "FAIL"}  ${name}${detail ? "  — " + detail : ""}`);
}

// ---------------------------------------------------------------- fixture

function buildFixture() {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "dupfinder-ui-"));
  const tree = path.join(root, "tree");
  for (const d of ["a", "b/sub", "c"]) {
    fs.mkdirSync(path.join(tree, d), { recursive: true });
  }
  // High-entropy content. Repetitive filler (e.g. one hash repeated) makes the
  // CTPH rolling hash degenerate and the near-duplicate pass finds nothing, so
  // seed a PRNG instead - random but reproducible.
  const big = Buffer.alloc(300000);
  let seed = 0x2545f491;
  for (let i = 0; i < big.length; i++) {
    seed ^= seed << 13; seed ^= seed >>> 17; seed ^= seed << 5;
    big[i] = seed & 0xff;
  }
  fs.writeFileSync(path.join(tree, "a/report.bin"), big);
  fs.writeFileSync(path.join(tree, "b/sub/report copy.bin"), big);
  fs.writeFileSync(path.join(tree, "c/report (1).bin"), big);

  const near = Buffer.from(big);                              // near-duplicate
  crypto.randomFillSync(near, near.length - 5000);
  fs.writeFileSync(path.join(tree, "b/report_edited.bin"), near);

  const text = Buffer.from("hello world ".repeat(5000));
  fs.writeFileSync(path.join(tree, "a/notes.txt"), text);
  fs.writeFileSync(path.join(tree, "c/notes-backup.txt"), text);

  // The same two files, in folders whose names differ by an addition. The
  // identical copies are of notes.txt, so the number of groups stays as it is.
  for (const d of ["c/Urlaub", "c/!Urlaub", "c/Leer", "c/Leer TODO"]) {
    fs.mkdirSync(path.join(tree, d));
  }
  fs.writeFileSync(path.join(tree, "c/Urlaub/n.txt"), text);
  fs.writeFileSync(path.join(tree, "c/!Urlaub/n.txt"), text);
  fs.writeFileSync(path.join(tree, "c/Leer/1.bin"), crypto.randomBytes(900));
  fs.writeFileSync(path.join(tree, "c/Leer TODO/2.bin"), crypto.randomBytes(901));

  fs.writeFileSync(path.join(tree, "a/unique.bin"), crypto.randomBytes(100000));

  // Two identical photos carrying an EXIF capture date and a camera, so the
  // preview and the metadata line have something real to render. Written with
  // Pillow because hand-rolling a valid JPEG with an EXIF IFD in the test
  // would be testing the fixture rather than the app.
  const photos = makePhotos(tree);

  const data = path.join(root, "data");
  fs.mkdirSync(data);
  // No BOM - the server silently falls back to defaults on a corrupt config.
  fs.writeFileSync(
    path.join(data, "config.json"),
    JSON.stringify({ roots_allowlist: [tree], ai_enabled: false, port: PORT }, null, 2),
    "utf8",
  );
  return { root, tree, data, photos };
}

// Returns { ok, taken, camera }. ok=false when Pillow is missing locally, in
// which case the preview steps report as skipped instead of failing - the
// server degrades the same way.
function makePhotos(tree) {
  const taken = "2019:07:14 18:22:05";
  const camera = "NIKON D750";
  const script = `
import sys
from PIL import Image
im = Image.new("RGB", (640, 480))
for y in range(480):
    for x in range(0, 640, 8):
        im.paste((x % 256, y % 256, (x + y) % 256), (x, y, x + 8, y + 1))
exif = im.getexif()
exif[0x0110] = ${JSON.stringify(camera)}
exif[0x010F] = "NIKON CORPORATION"
exif.get_ifd(0x8769)[0x9003] = ${JSON.stringify(taken)}
for target in sys.argv[1:]:
    im.save(target, "JPEG", quality=92, exif=exif)
`;
  const a = path.join(tree, "a/holiday.jpg");
  const b = path.join(tree, "c/holiday copy.jpg");
  const res = spawnSync(PYTHON, ["-c", script, a, b], { encoding: "utf8" });
  if (res.status !== 0) {
    console.log(`  (no photo fixture: ${(res.stderr || "").trim().split("\n").pop()})`);
    return { ok: false };
  }
  // The server turns EXIF's "2019:07:14 18:22:05" into "2019-07-14 18:22:05"
  // by replacing exactly the first two colons.
  return { ok: true, a, b, camera, taken: "2019-07-14 18:22:05" };
}

// ---------------------------------------------------------------- server

async function startServer(dataDir) {
  const proc = spawn(
    PYTHON,
    ["-m", "dupfinder", "--data-dir", dataDir, "serve", "--host", "127.0.0.1", "--port", String(PORT)],
    { cwd: REPO, stdio: ["ignore", "pipe", "pipe"] },
  );
  let log = "";
  proc.stdout.on("data", (d) => (log += d));
  proc.stderr.on("data", (d) => (log += d));

  for (let i = 0; i < 60; i++) {
    try {
      const r = await fetch(`${BASE}/api/status`);
      if (r.ok) return proc;
    } catch { /* not listening yet */ }
    if (proc.exitCode !== null) throw new Error(`server exited (${proc.exitCode}):\n${log}`);
    await new Promise((r) => setTimeout(r, 250));
  }
  throw new Error(`server did not come up in 15s:\n${log}`);
}

// ---------------------------------------------------------------- test

async function run() {
  fs.rmSync(SHOTS, { recursive: true, force: true });
  fs.mkdirSync(SHOTS, { recursive: true });

  // A syntax error in app.js leaves the page inert, and every later step then
  // fails as an unhelpful 30-second timeout. Checking it costs milliseconds.
  const syntax = spawnSync(process.execPath,
    ["--check", path.join(REPO, "dupfinder", "static", "app.js")], { encoding: "utf8" });
  step("app.js parses", syntax.status === 0,
    syntax.status === 0 ? "" : (syntax.stderr || "").split("\n").slice(0, 3).join(" ").trim());
  if (syntax.status !== 0) throw new Error("app.js does not parse");

  const fx = buildFixture();
  console.log(`fixture : ${fx.tree}`);
  const server = await startServer(fx.data);
  console.log(`server  : ${BASE}\n`);

  const browser = await chromium.launch();
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const page = await context.newPage();

  page.on("pageerror", (e) => pageErrors.push(`uncaught: ${e.message}`));
  page.on("console", (m) => {
    if (m.type() === "error" || m.type() === "warning") pageErrors.push(`console.${m.type()}: ${m.text()}`);
  });
  page.on("requestfailed", (r) => badResponses.push(`requestfailed ${r.url()} ${r.failure()?.errorText}`));
  page.on("response", (r) => {
    if (r.status() >= 400) badResponses.push(`HTTP ${r.status()} ${r.url()}`);
  });

  const shot = (name) => page.screenshot({ path: path.join(SHOTS, `${name}.png`), fullPage: true });

  try {
    // 1. Initial load ----------------------------------------------------
    await page.goto(BASE, { waitUntil: "networkidle" });
    step("page loads", (await page.title()) === "Duplicate File Finder for Synology NAS", await page.title());
    step("empty state visible", await page.locator("#emptyState").isVisible());
    await shot("01-initial");

    // 2. Folder picker ---------------------------------------------------
    await page.click("#btnPick");
    await page.waitForSelector("#modalPick:not(.hidden)");
    await page.waitForSelector("#pickList li");
    step("folder picker opens", await page.locator("#pickList li").count() > 0,
      `${await page.locator("#pickList li").count()} entries`);
    await shot("02-picker-roots");

    // Navigate into the allowed root, then confirm sub-folders are listed.
    await page.click("#pickList li >> nth=0");
    await page.waitForFunction(
      (t) => document.getElementById("pickPath").textContent.includes(t),
      path.basename(fx.tree),
    );
    const dirs = await page.locator("#pickList li").count();
    step("picker navigates into folder", dirs >= 3, `${dirs} entries incl. up-link`);
    step("scan button enabled once a folder is picked",
      !(await page.locator("#btnStartScan").isDisabled()));
    await shot("03-picker-inside");

    // 3. Run a scan ------------------------------------------------------
    await page.click("#btnStartScan");
    // The modal is closed by adding .hidden, so wait on the class, not visibility.
    await page.waitForSelector("#modalPick.hidden", { state: "attached" });
    // Three content groups, plus the photo pair when Pillow was there to write it.
    const expectGroups = fx.photos.ok ? 4 : 3;
    await page.waitForFunction((n) => document.querySelectorAll("tr.group-row").length >= n,
      expectGroups, { timeout: 60000 });
    const groups = await page.locator("tr.group-row").count();
    step("scan completes and renders groups", groups === expectGroups, `${groups} groups`);
    step("summary tiles filled",
      (await page.locator("#sumGroups").textContent()) === String(expectGroups) &&
      (await page.locator("#sumWasted").textContent()) !== "0 B",
      `${await page.locator("#sumGroups").textContent()} groups / ` +
      `${await page.locator("#sumWasted").textContent()} reclaimable`);
    step("verified badge shown on exact groups",
      await page.locator("span.verified").count() >= 2,
      `${await page.locator("span.verified").count()} verified`);

    // Regression: `.results { overflow: hidden }` made the sticky header stick
    // to the panel instead of the viewport, drawing it over the first data row.
    const layout = await page.evaluate(() => {
      const th = document.querySelector("table.grid thead th").getBoundingClientRect();
      const tr = document.querySelector("tr.group-row").getBoundingClientRect();
      return { overlap: Math.round(Math.min(th.bottom, tr.bottom) - Math.max(th.top, tr.top)) };
    });
    step("table header does not overlap the first row", layout.overlap <= 0,
      `${layout.overlap}px overlap`);

    // --- Sorting and page size ------------------------------------------
    // Sorting was implemented and looked broken: on a list of duplicate
    // *pairs* the reclaimable space equals the file size, so the default
    // sort and the file-size sort give the identical order. The click
    // landed and nothing moved. Direction is what proves it works.
    const sizeCells = () => page.evaluate(() =>
      [...document.querySelectorAll("tr.group-row")].map(
        (tr) => tr.cells[4].textContent.trim()));

    await page.click('th[data-sort="largest"]');
    await page.waitForTimeout(400);
    const descOrder = await sizeCells();
    await page.click('th[data-sort="largest"]');
    await page.waitForTimeout(400);
    const ascOrder = await sizeCells();

    step("clicking a header sorts by that column",
      descOrder.length > 1 && JSON.stringify(ascOrder) ===
        JSON.stringify([...descOrder].reverse()),
      `${JSON.stringify(descOrder)} -> ${JSON.stringify(ascOrder)}`);
    step("the sorted column is marked, so a click that changes no order still shows",
      await page.evaluate(() =>
        document.querySelector('th[data-sort="largest"]').classList.contains("sorted")));
    step("and the direction is marked too",
      await page.evaluate(() =>
        document.querySelector('th[data-sort="largest"]').classList.contains("asc")));

    // Every column but the checkbox sorts, in both directions.
    for (const key of await page.$$eval("#grid th:not(.col-check)",
      (ths) => ths.map((th) => th.dataset.sort || th.textContent))) {
      const seen = [];
      for (let click = 0; click < 2; click++) {
        const [response] = await Promise.all([
          page.waitForResponse((r) => r.url().includes(`sort=${key}&`)),
          page.click(`#grid th[data-sort="${key}"]`),
        ]);
        seen.push(new URL(response.url()).searchParams.get("dir"));
        await page.waitForTimeout(100);
      }
      step(`the ${key} column sorts both ways`,
        new Set(seen).size === 2 && await page.evaluate((k) =>
          document.querySelector(`#grid th[data-sort="${k}"]`)
            .classList.contains("sorted"), key), seen.join(", "));
    }
    const found = await page.locator("tr.group-row td.found").allInnerTexts();
    step("every row says when it was found",
      found.length === groups && found.every((t) => /\d/.test(t)), found[0]);

    const otherSorted = await page.evaluate(() =>
      document.querySelectorAll("th.sorted").length);
    step("only one column is marked at a time", otherSorted === 1,
      `${otherSorted} marked`);

    // The class alone was never the problem - it was applied before this
    // change too, and produced an arrow nobody saw. What matters is that
    // the marked column actually looks different from its neighbours.
    // Move the pointer away first. After page.click the cursor is still on
    // that header, and th.sortable:hover changes the colour - so measuring
    // here without this compares hover against not-hover and passes even
    // with the sorted styling deleted. It did.
    await page.mouse.move(0, 0);
    await page.waitForTimeout(150);
    const marking = await page.evaluate(() => {
      const on = document.querySelector("th.sorted");
      const off = document.querySelector("th.sortable:not(.sorted)");
      const a = getComputedStyle(on), b = getComputedStyle(off);
      return { colour: a.color !== b.color, underline: a.boxShadow !== b.boxShadow };
    });
    step("and it is visibly different, not just classed",
      marking.colour || marking.underline,
      `colour differs: ${marking.colour}, underline differs: ${marking.underline}`);

    // Page size: 100 rows was fixed, with no way to ask for more or less.
    // The tip jar lives in the settings dialog. It is the one link in the
    // app that leaves the NAS, so it must not be a dead end or a plain
    // navigation that loses the open scan.
    await page.click("#btnSettings");
    await page.waitForSelector("#modalSettings:not(.hidden)");
    const jar = await page.evaluate(() => {
      const a = document.querySelector(".tipjar a");
      if (!a) return null;
      return { href: a.getAttribute("href"), target: a.getAttribute("target"),
               rel: a.getAttribute("rel") || "", text: a.textContent.trim() };
    });
    // Which build is on the box, without a shell or curl.
    const running = (await (await fetch(`${BASE}/api/status`)).json()).version;
    const shown = (await page.locator("#settingsVersion").innerText()).trim();
    step("the settings dialog names the running version",
      !!running && shown === `Version ${running}`, shown);
    step("the settings dialog carries the tip jar", jar !== null);
    step("and it points at the right place",
      jar && jar.href === "https://buymeacoffee.com/marvion", jar && jar.href);
    step("it opens away from the app, not over the running scan",
      jar && jar.target === "_blank", jar && jar.target);
    step("and the new tab cannot reach back into the page",
      jar && jar.rel.includes("noopener"), jar && jar.rel);
    await page.click("#modalSettings [data-close]");
    await page.waitForSelector("#modalSettings.hidden", { state: "attached" });

    step("the page size picker is there",
      await page.locator("#pageSize").count() === 1);
    step("and starts at the default",
      (await page.locator("#pageSize").inputValue()) === "100");

    await page.selectOption("#pageSize", "25");
    await page.waitForTimeout(400);
    const askedFor = await page.evaluate(async () => {
      // No scan_id: the server resolves the latest scan itself.
      const r = await fetch("/api/groups?limit=25");
      return (await r.json()).limit;
    });
    step("the server honours the chosen page size", askedFor === 25, String(askedFor));

    await page.reload({ waitUntil: "networkidle" });
    await page.waitForSelector("tr.group-row");
    step("the choice survives a reload",
      (await page.locator("#pageSize").inputValue()) === "25",
      await page.locator("#pageSize").inputValue());

    // Put it back, so later steps see the whole fixture on one page.
    await page.selectOption("#pageSize", "100");
    await page.waitForTimeout(400);
    await shot("04-results");

    // 4. Sorting and filtering ------------------------------------------
    await page.click('th.sortable[data-sort="count"]');
    await page.waitForFunction(() =>
      document.querySelector('th.sortable[data-sort="count"]').classList.contains("sorted"));
    step("column sort marks the header", true, "sorted by copies");

    await page.selectOption("#fKind", "near");
    await page.waitForFunction(() => document.querySelectorAll("tr.group-row").length === 1);
    step("type filter narrows to near-duplicates", true, "1 group");
    await shot("05-filter-near");

    await page.selectOption("#fKind", "all");
    await page.waitForFunction((n) => document.querySelectorAll("tr.group-row").length === n, expectGroups);

    await page.fill("#fSearch", "notes");
    await page.waitForFunction(() => document.querySelectorAll("tr.group-row").length === 1,
      null, { timeout: 5000 });
    step("path search filters", true, "1 group for 'notes'");
    await page.fill("#fSearch", "");
    await page.waitForFunction((n) => document.querySelectorAll("tr.group-row").length === n, expectGroups);

    // 5. Expand a group --------------------------------------------------
    await page.click('th.sortable[data-sort="wasted"]');
    await page.waitForTimeout(300);
    await page.click("tr.group-row >> nth=0");
    await page.waitForSelector("tr.detail");
    const files = await page.locator("tr.detail table.files tr").count();
    step("group expands with its files", files === 3, `${files} files listed`);
    step("per-file verdict tags rendered",
      await page.locator("tr.detail span.tag").count() === 3,
      `${await page.locator("tr.detail span.tag.keep").count()} keep / ` +
      `${await page.locator("tr.detail span.tag.delete").count()} delete`);
    await shot("06-group-expanded");

    // 5b. Image preview and EXIF metadata --------------------------------
    if (fx.photos.ok) {
      await page.fill("#fSearch", "holiday");
      await page.waitForFunction(() => document.querySelectorAll("tr.group-row").length === 1,
        null, { timeout: 5000 });
      await page.click("tr.group-row >> nth=0");
      await page.waitForSelector("tr.detail img.thumb");
      // naturalWidth stays 0 unless the bytes actually decoded, so this proves
      // /api/thumb returned a real JPEG rather than a 404 body.
      await page.waitForFunction(() => {
        const img = document.querySelector("tr.detail img.thumb");
        return img && img.complete && img.naturalWidth > 0;
      }, null, { timeout: 15000 });
      const dims = await page.evaluate(() => {
        const img = document.querySelector("tr.detail img.thumb");
        return { w: img.naturalWidth, h: img.naturalHeight };
      });
      step("image preview decodes", dims.w > 0 && dims.w <= 360,
        `${dims.w}×${dims.h} thumbnail from a 640×480 original`);

      await page.waitForSelector("tr.detail .fmeta");
      const meta = (await page.locator("tr.detail .fmeta >> nth=0").textContent()).trim();
      step("dimensions, capture date and camera shown",
        meta.includes("640 × 480") && meta.includes(fx.photos.taken) &&
        meta.includes(fx.photos.camera), meta);
      await shot("06b-preview");

      await page.click("tr.group-row >> nth=0");            // collapse it again
      await page.fill("#fSearch", "");
      await page.waitForFunction((n) => document.querySelectorAll("tr.group-row").length === n,
        expectGroups);
    } else {
      step("image preview decodes", true, "skipped — Pillow not installed here");
      step("dimensions, capture date and camera shown", true, "skipped");
    }

    // 6. Selection -------------------------------------------------------
    await page.click(".act-select-sugg");
    await page.waitForSelector("#actionBar:not(.hidden)");
    const selText = await page.locator("#selCount").textContent();
    step("'select suggested deletions' fills the action bar", selText.startsWith("2"),
      `${selText}, ${await page.locator("#selBytes").textContent()}`);
    await shot("07-selected");

    // 6b. Rehearsal: same selection, nothing may be touched ---------------
    await page.selectOption("#delMode", "quarantine");
    const guarded = ["a/report.bin", "b/sub/report copy.bin", "c/report (1).bin"]
      .map((p) => path.join(fx.tree, ...p.split("/")))
      .filter((p) => fs.existsSync(p));

    await page.check("#optDryRun");
    await page.waitForFunction(() =>
      document.getElementById("btnDelete").textContent.includes("Simulate"));
    step("simulation relabels the delete button", true,
      `"${(await page.locator("#btnDelete").textContent()).trim()}"`);

    await page.click("#btnDelete");
    await page.waitForSelector("#modalConfirm:not(.hidden)");
    const dryAsk = (await page.locator("#confirmText").textContent()).trim();
    step("simulation says up front that nothing is touched",
      dryAsk.includes("Nothing will be touched"), dryAsk);
    await page.click("#btnConfirmGo");
    await page.waitForFunction(
      () => document.getElementById("toast").textContent.includes("Simulated"),
      null, { timeout: 15000 });
    const dryToast = (await page.locator("#toast").textContent()).trim();
    step("simulation reports what a real run would do",
      dryToast.includes("would be removed"), dryToast);

    step("simulation left every file on disk",
      guarded.length > 0 && guarded.every((p) => fs.existsSync(p)),
      `${guarded.length} files still present`);

    await page.click("#btnLog");
    await page.waitForSelector("#modalLog:not(.hidden)");
    await page.waitForSelector("#logBody tr.simulated");
    const simRows = await page.locator("#logBody tr.simulated").count();
    const simRestore = await page.locator("#logBody tr.simulated .act-restore").count();
    step("simulated entries are logged but never restorable",
      simRows === 2 && simRestore === 0,
      `${simRows} simulated rows, ${simRestore} restore buttons`);
    await shot("07a-simulated-log");
    await page.keyboard.press("Escape");
    await page.waitForSelector("#modalLog.hidden", { state: "attached" });

    await page.uncheck("#optDryRun");
    await page.waitForFunction(() =>
      document.getElementById("btnDelete").textContent.includes("Delete selected"));

    // 7. Delete with confirmation ---------------------------------------
    await page.click("#btnDelete");
    await page.waitForSelector("#modalConfirm:not(.hidden)");
    step("delete asks for confirmation first",
      (await page.locator("#confirmTitle").textContent()).includes("Delete 2 files"),
      await page.locator("#confirmText").textContent());
    await shot("08-confirm");

    await page.click("#btnConfirmGo");
    // The toast is shared and still carries the rehearsal's "2 would be
    // removed", which matches a naive "removed" check straight away. Wait for
    // a message that is about a real deletion.
    await page.waitForFunction(() => {
      const t = document.getElementById("toast").textContent;
      return t.includes("removed") && !t.includes("Simulated");
    }, null, { timeout: 15000 });
    const toast = (await page.locator("#toast").textContent()).trim();
    step("quarantine delete reports back", toast.includes("2 removed"), toast);

    // 8. Action log + restore -------------------------------------------
    await page.click("#btnLog");
    await page.waitForSelector("#modalLog:not(.hidden)");
    await page.waitForSelector("#logBody tr");
    const logRows = await page.locator("#logBody tr").count();
    const restorable = await page.locator(".act-restore").count();
    // Two simulated rows from the rehearsal plus the two real moves; only the
    // real ones may be offered for restore.
    step("action log lists the moves", logRows === 4 && restorable === 2,
      `${logRows} rows, ${restorable} restorable`);
    await shot("09-log");

    // Restoring appends a "restore" row and re-renders the log. Note the
    // original quarantine row keeps its Restore button, so the button count
    // does not drop - assert on the new row and the toast instead.
    await page.click(".act-restore >> nth=0");
    await page.waitForFunction((n) => document.querySelectorAll("#logBody tr").length === n,
      logRows + 1, { timeout: 15000 });
    const restoreToast = (await page.locator("#toast").textContent()).trim();
    const restoredOnDisk = fs.existsSync(path.join(fx.tree, "a", "report.bin")) ||
      fs.existsSync(path.join(fx.tree, "b", "sub", "report copy.bin")) ||
      fs.existsSync(path.join(fx.tree, "c", "report (1).bin"));
    step("restore puts the file back on disk",
      restoreToast.includes("Restored to") && restoredOnDisk,
      restoreToast);
    await shot("10-after-restore");
    await page.keyboard.press("Escape");
    await page.waitForSelector("#modalLog.hidden", { state: "attached" });
    step("Escape closes the modal", true);

    // 9. Settings --------------------------------------------------------
    await page.click("#btnSettings");
    await page.waitForSelector("#modalSettings:not(.hidden)");
    const roots = await page.locator("#setRoots").inputValue();
    step("settings load current config", roots.includes(fx.tree), `roots: ${roots}`);
    const ctphMin = await page.locator("#setCtphMinMB").inputValue();
    step("byte-hash floor defaults to off", ctphMin === "0", `${ctphMin} MB`);
    const fuzzyMiB = await page.locator("#setFuzzyMiB").inputValue();
    // 2 MiB is the default since the fuzzy window moved to the middle of the
    // file: half the bytes of the old 4 MiB prefix, and a better score on a
    // remux. See hashing.fuzzy_hash.
    step("fuzzy byte budget shown in MiB", fuzzyMiB === "2", `${fuzzyMiB} MiB`);
    await shot("11-settings");
    // Change it before saving: a field that only ever round-trips its default
    // would pass even if the save path dropped it entirely.
    await page.locator("#setFuzzyMiB").fill("32");
    await page.locator("#setCtphMinMB").fill("100");
    await page.locator("#setHelpers").check();
    await page.click("#btnSaveSettings");
    await page.waitForSelector("#modalSettings.hidden", { state: "attached" });
    const saved = await (await fetch(`${BASE}/api/config`)).json();
    step("settings save round-trips", saved.roots_allowlist.includes(fx.tree),
      `delete_mode=${saved.delete_mode}`);
    step("the helper switch round-trips", saved.helpers_enabled === true,
      "ticked in Settings and saved");
    step("byte-hash floor persists as bytes", saved.ctph_min_size === 104857600,
      `${saved.ctph_min_size} bytes`);
    step("fuzzy byte budget persists as bytes", saved.fuzzy_max_bytes === 33554432,
      `${saved.fuzzy_max_bytes} bytes`);

    // 9b. Folders with nearly the same name -----------------------------
    await page.click("#btnFolders");
    await page.waitForSelector("#modalFolders:not(.hidden)");
    step("the folder view opens on shared files, as before",
      await page.locator("#folderDepthRow").isVisible()
      && !(await page.locator("#folderNamesIntro").isVisible()));
    await page.selectOption("#fFolderView", "names");
    await page.waitForSelector("tr.name-pair");
    const namePairs = await page.locator("tr.name-pair").allInnerTexts();
    step("both pairs are listed, the one with shared files first",
      namePairs.length === 2 && /!Urlaub · 1 file, 1 also/.test(namePairs[0])
      && /Leer TODO · 1 file, 0 also/.test(namePairs[1]), namePairs.join(" | "));
    await shot("12b-folder-names");

    // Sort by every column, twice, and read the cells back. What the server
    // does with long lists is in test_folder_sort.py.
    const sortFolders = async (rows) => {
      const wrong = [];
      for (const [cell, key, first] of [[0, "pair", "asc"], [1, "shared_files", "desc"],
        [2, "overlap", "desc"], [3, "shared_bytes", "desc"]]) {
        for (const dir of first === "asc" ? ["asc", "desc"] : ["desc", "asc"]) {
          const [response] = await Promise.all([
            page.waitForResponse((r) => r.url().includes(`sort=${key}&dir=${dir}`)),
            page.click(`#folderGrid th[data-sort="${key}"]`),
          ]);
          const { pairs } = await response.json();
          await page.waitForTimeout(100);
          const view = await page.evaluate(([sel, i]) => ({
            cells: [...document.querySelectorAll(sel)].map((tr) => i
              ? tr.cells[i].textContent.trim()
              : tr.querySelector(".pairline").firstChild.textContent),
            marked: [...document.querySelectorAll("#folderGrid th.sorted")].map(
              (th) => th.dataset.sort + (th.classList.contains("asc") ? " asc" : " desc")),
          }), [rows, cell]);
          const values = pairs.map((p) => (cell ? p[key] : p.a.toLowerCase()));
          const ordered = values.every((v, i) => !i
            || (dir === "asc" ? values[i - 1] <= v : values[i - 1] >= v));
          const shown = view.cells.length === pairs.length && (cell === 3
            || view.cells.every((t, i) => (cell ? parseInt(t, 10) === values[i]
              : t === pairs[i].a)));
          if (!ordered || !shown || view.marked.join() !== `${key} ${dir}`) {
            wrong.push(`${key} ${dir}: ${view.cells.join(", ")} [${view.marked}]`);
          }
        }
      }
      return wrong;
    };
    const mainMark = () => page.evaluate(() =>
      [...document.querySelectorAll("#grid th.sorted")].map((th) => th.className).join());
    const markBefore = await mainMark();
    const namesWrong = await sortFolders("tr.name-pair");
    step("every column of the similar names sorts both ways",
      namesWrong.length === 0, namesWrong.join(" | "));
    // Smallest shared size first, as the last click left it.
    step("so the pair without a shared file is on top now",
      /Leer TODO/.test(await page.locator("tr.name-pair >> nth=0").innerText()));
    await shot("12c-folder-names-sorted");
    await page.click("#modalFolders [data-close]");
    await page.click("#btnFolders");
    await page.waitForFunction(() =>
      /Urlaub/.test((document.querySelector("tr.name-pair") || {}).textContent));
    step("reopening the window brings the usual order back",
      await page.locator("#folderGrid th.sorted").count() === 0);
    await page.click("tr.name-pair >> nth=1");
    step("a pair that shares nothing has nowhere to jump to",
      await page.locator("#modalFolders").isVisible());
    await page.click("tr.name-pair >> nth=0");
    await page.waitForSelector("#modalFolders.hidden", { state: "attached" });
    await page.waitForFunction(
      () => document.querySelectorAll("tr.group-row").length === 1);
    step("a click opens the comparison of the two folders",
      /!Urlaub$/.test(await page.locator("#cbPathA").textContent())
      && /Urlaub$/.test(await page.locator("#cbPathB").textContent()));
    await page.click("#cbClear");
    await page.waitForFunction(
      () => document.querySelectorAll("tr.group-row").length > 1);
    await page.click("#btnFolders");
    await page.waitForSelector("#modalFolders:not(.hidden)");
    await page.selectOption("#fFolderView", "shared");
    await page.waitForSelector("tr.folder-pair:not(.name-pair)");
    step("and switching back shows the shared-files view again",
      await page.locator("#folderDepthRow").isVisible()
      && await page.locator("tr.name-pair").count() === 0);
    const sharedWrong = await sortFolders("#folderBody tr.folder-pair");
    step("every column of the shared files sorts both ways",
      sharedWrong.length === 0, sharedWrong.join(" | "));
    await shot("12d-folders-sorted");
    step("and the main table keeps its own order", await mainMark() === markBefore
      && markBefore !== "", markBefore);
    await page.click("#modalFolders [data-close]");

    // 10. Dark mode + narrow viewport -----------------------------------
    const dark = await browser.newContext({ colorScheme: "dark", viewport: { width: 1440, height: 900 } });
    const darkPage = await dark.newPage();
    await darkPage.goto(BASE, { waitUntil: "networkidle" });
    await darkPage.waitForSelector("tr.group-row");
    const bg = await darkPage.evaluate(() => getComputedStyle(document.body).backgroundColor);
    step("dark mode applies a dark background", bg !== "rgb(255, 255, 255)", bg);
    await darkPage.screenshot({ path: path.join(SHOTS, "12-dark.png"), fullPage: true });
    await dark.close();

    const narrow = await browser.newContext({ viewport: { width: 420, height: 900 } });
    const narrowPage = await narrow.newPage();
    await narrowPage.goto(BASE, { waitUntil: "networkidle" });
    await narrowPage.waitForSelector("tr.group-row");
    const overflow = await narrowPage.evaluate(() =>
      document.documentElement.scrollWidth - document.documentElement.clientWidth);
    step("no horizontal overflow at 420px", overflow <= 0, `${overflow}px overflow`);
    await narrowPage.screenshot({ path: path.join(SHOTS, "13-narrow.png"), fullPage: true });
    await narrow.close();

    // 11. Emptying the database - last, because it removes what the
    //     checks above need on screen. The first draft ran it in the
    //     middle and the dark-mode check then waited 30s for a group row
    //     that no longer existed.
    // The destructive one, so it is exercised last of the settings and the
    // confirm dialog is answered rather than suppressed.
    const before = await (await fetch(`${BASE}/api/database/usage`)).json();
    step("database usage reports rows", before.counts.files > 0,
      `${before.counts.files} file rows, ${before.scans} scan(s)`);

    await page.click("#btnSettings");
    await page.waitForSelector("#modalSettings:not(.hidden)");
    await page.waitForFunction(
      () => !/Reading/.test(document.getElementById("dbUsage").textContent));
    const usageText = await page.locator("#dbUsage").textContent();
    step("settings show what the database holds", /scan\(s\)/.test(usageText), usageText.trim());

    // Refuse once, to prove the button cannot fire without an answer.
    page.once("dialog", d => d.dismiss());
    await page.click("#btnClearDb");
    await page.waitForTimeout(300);
    const afterDismiss = await (await fetch(`${BASE}/api/database/usage`)).json();
    step("cancelling the confirm changes nothing",
      afterDismiss.counts.files === before.counts.files,
      `${afterDismiss.counts.files} file rows still there`);

    page.once("dialog", d => d.accept());
    await page.click("#btnClearDb");
    // Poll the API for the state the click is supposed to produce. The first
    // draft waited on a condition that was already true before the click, so it
    // returned instantly and measured the database as it was beforehand.
    let cleared = null;
    for (let i = 0; i < 40; i++) {
      cleared = await (await fetch(`${BASE}/api/database/usage`)).json();
      if (cleared.scans === 0 && cleared.counts.files === 0) break;
      await page.waitForTimeout(250);
    }
    step("emptying removes every scan", cleared.scans === 0, `${cleared.scans} scan(s)`);
    step("emptying removes the file rows", cleared.counts.files === 0,
      `${cleared.counts.files} rows`);
    step("emptying removes the action log", cleared.counts.actions === 0,
      `${cleared.counts.actions} entries`);
    step("emptying leaves the settings alone",
      (await (await fetch(`${BASE}/api/config`)).json()).fuzzy_max_bytes === 33554432,
      "fuzzy_max_bytes survived");
    await shot("13-database-emptied");
    await page.click("#modalSettings [data-close]");
    await page.waitForSelector("#modalSettings.hidden", { state: "attached" });

    // The point of emptying is usually that nothing points at those folders
    // any more. The rows went, but the scanner's in-memory status outlived
    // them, so the header kept reading "Ready · /volume1/..." about a scan
    // that no longer existed - and "Run again" still offered to rescan it.
    let traces = null;
    for (let i = 0; i < 40; i++) {
      traces = await page.evaluate(() => ({
        subtitle: document.getElementById("scanSubtitle").textContent.trim(),
        rescanShown: !document.getElementById("btnRescan").classList.contains("hidden"),
        rows: document.querySelectorAll("tr.group-row").length,
        compareShown: !document.getElementById("compareBar").classList.contains("hidden"),
        sideA: document.getElementById("cbPathA").textContent.trim(),
        search: document.getElementById("fSearch").value,
      }));
      if (traces.subtitle === "No scan yet") break;
      await page.waitForTimeout(250);
    }
    const apiRoot = (await (await fetch(`${BASE}/api/status`)).json()).scan.root;

    step("the header no longer names the folder that was scanned",
      traces.subtitle === "No scan yet", traces.subtitle);
    step("and the server has stopped reporting it too",
      apiRoot === null || apiRoot === "", String(apiRoot));
    step("Run again does not offer a scan that no longer exists",
      traces.rescanShown === false);
    step("the results table is empty", traces.rows === 0, `${traces.rows} rows`);
    step("the folder comparison is cleared", !traces.compareShown
      && traces.sideA === "choose a folder…", `${traces.sideA}`);
    step("and the path search is cleared", traces.search === "",
      traces.search);

  } catch (err) {
    // Capture the page as it was when the step failed, before tearing down.
    try { await shot("99-failure"); } catch { /* page may already be gone */ }
    try {
      fs.writeFileSync(path.join(SHOTS, "99-failure.html"), await page.content(), "utf8");
    } catch { /* ditto */ }
    throw err;
  } finally {
    await browser.close();
    server.kill();
    // The server holds the SQLite file open; wait for it to actually exit
    // before removing the fixture, or the cleanup masks the real failure.
    await new Promise((resolve) => {
      const timer = setTimeout(resolve, 5000);
      server.on("exit", () => { clearTimeout(timer); resolve(); });
    });
    const clean = results.every((r) => r.ok) && !pageErrors.length && !badResponses.length;
    if (clean) {
      try { fs.rmSync(fx.root, { recursive: true, force: true }); } catch { /* best effort */ }
    } else {
      console.log(`\nfixture kept for inspection: ${fx.root}`);
    }
  }
}

run().then(() => {
  const failed = results.filter((r) => !r.ok);
  console.log("\n" + "=".repeat(66));
  console.log(`steps      : ${results.length - failed.length}/${results.length} passed`);
  console.log(`page errors: ${pageErrors.length}`);
  pageErrors.forEach((e) => console.log(`   ${e}`));
  console.log(`bad HTTP   : ${badResponses.length}`);
  badResponses.forEach((e) => console.log(`   ${e}`));
  console.log(`screenshots: ${SHOTS}`);
  console.log("=".repeat(66));
  process.exit(failed.length || pageErrors.length || badResponses.length ? 1 : 0);
}).catch((err) => {
  console.error("\nharness error:", err);
  process.exit(2);
});
