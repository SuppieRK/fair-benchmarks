import { adaptersFor, comparisonGroups, readSnapshots, route, runPath } from "../lib/results.mjs";

export function GET({ site }) {
  const paths = ["", "methodology/"];
  const runs = readSnapshots();
  for (const run of runs) {
    const path = runPath(run);
    paths.push(path, `${path}compare/`, ...adaptersFor(run).map((id) => `${path}${id}/`));
  }
  for (const { id } of comparisonGroups(runs)) paths.push(`leaderboards/${id}/`, `leaderboards/${id}/compare/`);
  const urls = paths.map((path) => `<url><loc>${new URL(route(path), site).href}</loc></url>`);
  const sitemap = `<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">${urls.join("")}</urlset>`;
  return new Response(sitemap, { headers: { "Content-Type": "application/xml" } });
}
