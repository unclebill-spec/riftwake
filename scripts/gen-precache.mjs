#!/usr/bin/env node
// After vite build: write dist/precache.json and stamp dist/sw.js.
// Build id = first 10 hex chars of sha256 over the sorted list of "path+file-sha256"
// (one line per file, path concatenated with the hex sha256 of its bytes).
import { createHash } from "node:crypto";
import { existsSync, readdirSync, readFileSync, statSync, writeFileSync } from "node:fs";
import { join, relative, sep } from "node:path";

const dist = join(process.cwd(), "dist");
const SKIP = new Set(["sw.js", "precache.json", ".nojekyll"]);

function fail(message) {
  console.error(message);
  process.exit(1);
}

function walk(dir, out) {
  for (const name of readdirSync(dir)) {
    if (name.startsWith(".") || SKIP.has(name)) continue;
    const full = join(dir, name);
    const info = statSync(full);
    if (info.isDirectory()) {
      walk(full, out);
      continue;
    }
    if (!info.isFile()) continue;
    out.push(relative(dist, full).split(sep).join("/"));
  }
}

if (!existsSync(join(dist, "index.html"))) fail("dist/index.html is missing");

const swPath = join(dist, "sw.js");
if (!existsSync(swPath)) fail("dist/sw.js is missing");
const sw = readFileSync(swPath, "utf8");
if (!sw.includes("__BUILD__")) fail("dist/sw.js is missing the __BUILD__ placeholder");

const urls = [];
walk(dist, urls);
urls.sort();

const lines = urls.map((rel) => {
  const fileHash = createHash("sha256").update(readFileSync(join(dist, rel))).digest("hex");
  return rel + "+" + fileHash;
});
const build = createHash("sha256").update(lines.join("\n")).digest("hex").slice(0, 10);
if (!/^[0-9a-f]{10}$/.test(build)) fail("build id is not 10 hex chars");

writeFileSync(join(dist, "precache.json"), JSON.stringify({ urls }, null, 2) + "\n");

const stamped = sw.replaceAll("__BUILD__", build);
if (stamped.includes("__BUILD__")) fail("failed to replace __BUILD__ in dist/sw.js");
writeFileSync(swPath, stamped);
console.log(`wrote dist/precache.json (${urls.length} urls) build=${build}`);
