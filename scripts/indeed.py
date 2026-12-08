#!/usr/bin/env python3
"""indeed.py — barrido de Indeed Argentina con verificación en vivo.

Por qué existe: `ar.indeed.com` responde 403/401 a cualquier fetch directo
(Cloudflare). Pero el crawler de la API de Exa sí entra, incluso a las páginas
de resultados con filtro de fecha (`&fromage=N`). Así que el camino es:

1. Crawlear `ar.indeed.com/jobs?q=...&l=...&fromage=N` (resultados frescos).
2. Sacar los `jk` de los links `rc/clk` de cada tarjeta.
3. Pedir el contenido de cada `viewjob?jk=...`: si el aviso caducó, la página
   lo dice textualmente ("Este empleo caducó en Indeed").
4. Descartar lo que ya está en `reports/indeed-postuladas.json`.

Uso:
    python3 scripts/indeed.py                      # barrido del perfil, 3 días
    python3 scripts/indeed.py --fresh 7            # última semana
    python3 scripts/indeed.py --query "qa junior" --where "Morón, Buenos Aires"
    python3 scripts/indeed.py --check URL [URL ...]
    python3 scripts/indeed.py --json reports/indeed-raw.json

La key de Exa se resuelve desde ~/.pi/agent/auth.json (.exa.key) o
~/.pi/.env (EXA_API_KEY). Nunca se imprime.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import date
from pathlib import Path
from urllib.parse import quote_plus

ROOT = Path(__file__).resolve().parent.parent
REPORTS = ROOT / "reports"
API = "https://api.exa.ai"
APPLIED_FILE = REPORTS / "indeed-postuladas.json"
DISCARDED_FILE = REPORTS / "indeed-descartadas.json"

# (búsqueda, ubicación) alineadas al foco del CV: soporte IT, QA/testing,
# desarrollo junior, automatización y seguridad. Zona oeste incluida porque
# los portales indexan mal Morón/Haedo/San Justo/Castelar.
QUERIES: list[tuple[str, str]] = [
    ("soporte tecnico", "Buenos Aires"),
    ("soporte tecnico junior", "Buenos Aires"),
    ("analista de soporte tecnico", "Buenos Aires"),
    ("mesa de ayuda help desk", "Buenos Aires"),
    ("help desk nivel 1", "Capital Federal"),
    ("QA tester", "Buenos Aires"),
    ("QA analyst junior", "Buenos Aires"),
    ("testing manual junior", "Buenos Aires"),
    ("desarrollador junior", "Buenos Aires"),
    ("desarrollador python junior", "Buenos Aires"),
    ("desarrollador frontend junior", "Buenos Aires"),
    ("desarrollador java junior", "Buenos Aires"),
    ("analista de sistemas", "Buenos Aires"),
    ("analista funcional junior", "Buenos Aires"),
    ("trainee tecnologia", "Buenos Aires"),
    ("pasante sistemas informatica", "Buenos Aires"),
    ("implementador sistemas", "Buenos Aires"),
    ("soporte tecnico", "Morón, Buenos Aires"),
    ("soporte tecnico", "Castelar, Buenos Aires"),
    ("soporte tecnico", "Haedo, Buenos Aires"),
    ("soporte tecnico", "San Justo, Buenos Aires"),
    ("soporte tecnico", "Ramos Mejía, Buenos Aires"),
    ("soporte tecnico", "Ituzaingó, Buenos Aires"),
    ("soporte IT", "Vicente López, Buenos Aires"),
    ("soporte tecnico", "San Isidro, Buenos Aires"),
    ("analista de sistemas", "Lanús, Buenos Aires"),
    ("soporte tecnico", "Avellaneda, Buenos Aires"),
    ("soporte tecnico junior", "Remoto"),
    ("operador NOC monitoreo", "Buenos Aires"),
    ("seguridad informatica junior", "Buenos Aires"),
]

EXPIRED_MARKERS = (
    "caducó",
    "caduco",
    "ya no acepta",
    "no longer accepting",
    "job has expired",
    "esta oferta ya no",
    "página no encontrada",
)


def exa_key() -> str:
    key = os.environ.get("EXA_API_KEY", "")
    if key:
        return key
    auth = Path(os.path.expanduser("~/.pi/agent/auth.json"))
    if auth.is_file():
        try:
            key = json.loads(auth.read_text()).get("exa", {}).get("key", "")
        except json.JSONDecodeError:
            key = ""
    if key:
        return key
    env = Path(os.path.expanduser("~/.pi/.env"))
    if env.is_file():
        for line in env.read_text().splitlines():
            if line.startswith("EXA_API_KEY="):
                return line.split("=", 1)[1].strip()
    sys.exit("No encontré EXA_API_KEY (auth.json o ~/.pi/.env).")


def post(key: str, path: str, payload: dict, timeout: int = 120) -> dict:
    req = urllib.request.Request(
        API + path,
        data=json.dumps(payload).encode(),
        headers={"x-api-key": key, "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return {"error": f"HTTP {exc.code}", "body": exc.read()[:400].decode(errors="replace")}
    except Exception as exc:  # noqa: BLE001 - reportamos y seguimos con el resto
        return {"error": type(exc).__name__, "body": str(exc)[:200]}


def jk_of(url: str) -> str | None:
    m = re.search(r"[?&]jk=([0-9a-z]+)", url)
    if m:
        return m.group(1)
    m = re.search(r"/job/[^?\s]+?-([0-9a-z]{12,16})", url)
    return m.group(1) if m else None


def applied_ids() -> set[str]:
    """IDs de avisos a los que ya se postuló (reports/indeed-postuladas.json)."""
    if not APPLIED_FILE.is_file():
        return set()
    try:
        return set(json.loads(APPLIED_FILE.read_text()).get("applied", []))
    except json.JSONDecodeError:
        return set()


def discarded_ids() -> set[str]:
    """Avisos ya evaluados y descartados por filtro duro."""
    if not DISCARDED_FILE.is_file():
        return set()
    try:
        return set(json.loads(DISCARDED_FILE.read_text()).get("discarded", {}))
    except json.JSONDecodeError:
        return set()


def serp_url(query: str, where: str, fresh: int, start: int = 0) -> str:
    return (
        f"https://ar.indeed.com/jobs?q={quote_plus(query)}"
        f"&l={quote_plus(where)}&radius=25&fromage={fresh}"
        + (f"&start={start}" if start else "")
    )


def cards_from_text(text: str) -> dict[str, dict]:
    """Asocia cada `jk` (en orden de aparición) con la tarjeta del SERP.

    Heurística: Indeed emite un link `rc/clk?jk=` por tarjeta, en el mismo
    orden que el texto. Se usa solo para el resumen; el título y la descripción
    definitivos salen de la página del aviso.
    """
    blocks = re.split(r"\n(?=- ### |##### )", text)
    out: dict[str, dict] = {}
    for block in blocks:
        m = re.match(r"(?:- ### |##### )(.+)", block.strip())
        if not m:
            continue
        title = m.group(1).strip()
        lines = [ln.strip() for ln in block.splitlines()[1:] if ln.strip()]
        company = lines[0] if lines else ""
        snippet = next((ln[2:].strip() for ln in lines if ln.startswith("- ")), "")
        loc = ""
        if " " in company:
            parts = company.rsplit(" ", 2)
            loc = parts[-2] + " " + parts[-1] if len(parts) >= 3 else ""
            company = parts[0]
        out[title] = {"title": title, "company": company, "location": loc, "snippet": snippet}
    return out


def scan_serps(key: str, pairs: list[tuple[str, str]], fresh: int, pages: int = 1) -> list[dict]:
    """Crawlea los SERP y devuelve los avisos con su `jk`, en orden."""
    found: dict[str, dict] = {}
    targets = [(q, w, (p - 1) * 10) for q, w in pairs for p in range(1, pages + 1)]
    for i in range(0, len(targets), 5):
        batch = targets[i : i + 5]
        urls = [serp_url(q, w, fresh, s) for q, w, s in batch]
        res = post(key, "/contents", {"ids": urls, "text": {"maxCharacters": 8000}, "extras": {"links": 40}})
        for item in res.get("results", []):
            serp = item.get("url", "")
            parsed = re.search(r"q=([^&]+).*?l=([^&]+)", serp)
            query = quote_plus(parsed.group(1)) if parsed else ""
            where = quote_plus(parsed.group(2)) if parsed else ""
            cards = cards_from_text(item.get("text") or "")
            jks: list[str] = []
            for link in item.get("extras", {}).get("links") or []:
                m = re.search(r"[?&]jk=([0-9a-z]+)", link)
                if m and "/rc/clk" in link and m.group(1) not in jks:
                    jks.append(m.group(1))
            titles = list(cards.keys())
            for idx, jk in enumerate(jks):
                if jk in found:
                    found[jk]["queries"].append(f"{query} @ {where}")
                    continue
                card = cards.get(titles[idx], {}) if idx < len(titles) else {}
                found[jk] = {
                    "jk": jk,
                    "url": f"https://ar.indeed.com/viewjob?jk={jk}",
                    "title": card.get("title", ""),
                    "company": card.get("company", ""),
                    "location": card.get("location", ""),
                    "snippet": card.get("snippet", ""),
                    "queries": [f"{query} @ {where}"],
                }
        if "error" in res:
            print(f"  ! SERP batch: {res.get('error')}", file=sys.stderr)
    return list(found.values())


def scan_index(key: str, pairs: list[tuple[str, str]], limit: int = 25) -> list[dict]:
    """Descubre avisos vía el índice de Exa (devuelve URLs de viewjob reales).

    Es más confiable que parsear el SERP: Indeed a veces renderiza una sola
    tarjeta sin links `rc/clk`, y el parser se queda sin ids.
    """
    found: dict[str, dict] = {}
    for query, where in pairs:
        q = f"site:ar.indeed.com {query} {where}"
        res = post(
            key,
            "/search",
            {
                "query": q,
                "includeDomains": ["ar.indeed.com"],
                "numResults": limit,
                "type": "auto",
                "contents": {"text": {"maxCharacters": 900}},
            },
        )
        if "results" not in res:
            print(f"  ! índice {query}: {res.get('error')}", file=sys.stderr)
            continue
        for item in res["results"]:
            url = (item.get("url") or "").split("&vjs=")[0].split("&from=")[0]
            jk = jk_of(url)
            if not jk or "viewjob" not in url and "/job/" not in url:
                continue
            if jk in found:
                found[jk]["queries"].append(query)
                continue
            found[jk] = {
                "jk": jk,
                "url": f"https://ar.indeed.com/viewjob?jk={jk}",
                "title": (item.get("title") or "").split(" - ")[0].strip(),
                "company": "",
                "location": where,
                "snippet": re.sub(r"\s+", " ", item.get("text") or "")[:200],
                "queries": [query],
            }
    return list(found.values())


def check(key: str, urls: list[str]) -> dict[str, dict]:
    """Trae el contenido vivo de cada aviso y detecta si caducó."""
    result: dict[str, dict] = {}
    for i in range(0, len(urls), 10):
        batch = urls[i : i + 10]
        res = post(key, "/contents", {"ids": batch, "text": {"maxCharacters": 4000}})
        for item in res.get("results", []):
            url = item.get("url", "")
            text = item.get("text") or ""
            low = text.lower()
            body = re.sub(r"^(.*?Indeed\.com\s*\|\s*)+", "", text, flags=re.S)
            body = re.sub(r"^\s*Buscar empleos\s*", "", body)
            result[url] = {
                "url": url,
                "title": (item.get("title") or "").split(" - ")[0].strip(),
                "expired": any(m in low for m in EXPIRED_MARKERS),
                "text": body,
            }
        for url in batch:
            result.setdefault(url, {"url": url, "title": "", "expired": None, "text": ""})
    return result


def md_report(cands: list[dict], checks: dict[str, dict], out: Path, fresh: int) -> None:
    applied = applied_ids()
    discarded = discarded_ids()
    live = [c for c in cands if checks.get(c["url"], {}).get("expired") is False]
    dead = [c for c in cands if checks.get(c["url"], {}).get("expired") is True]
    fresh_ones = [c for c in live if c["jk"] not in applied and c["jk"] not in discarded]
    already = [c for c in live if c["jk"] in applied]

    lines = [
        f"# Indeed AR — barrido {date.today().isoformat()} (últimos {fresh} días)",
        "",
        "_Método: SERP de Indeed crawleado vía Exa (`fromage`) + verificación de cada aviso en vivo._",
        "",
        f"- Candidatos únicos: **{len(cands)}**",
        f"- Abiertos: **{len(live)}** (sin postular: **{len(fresh_ones)}** · ya postulados: {len(already)})"
        f" · Caducados: **{len(dead)}**",
        "",
        "## 🆕 Abiertos y sin postular",
        "",
    ]
    for c in fresh_ones:
        t = re.sub(r"\s+", " ", checks[c["url"]]["text"])
        lines.append(f"### {c['title'] or checks[c['url']]['title']}")
        lines.append(f"{c['company']} · {c['location']} — {c['url']}")
        lines.append("")
        lines.append(f"> {t[:600]}")
        lines.append("")
    if already:
        lines += ["## 📬 Abiertos pero ya postulados", ""]
        lines += [f"- {c['title']} — {c['url']}" for c in already]
        lines.append("")
    if dead:
        lines += ["## ❌ Caducados", ""]
        lines += [f"- {c['title']} — {c['url']}" for c in dead]
    out.write_text("\n".join(lines) + "\n")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--query", action="append", help="búsqueda extra (repetible)")
    ap.add_argument("--where", default="Buenos Aires", help="ubicación para --query")
    ap.add_argument("--fresh", type=int, default=3, help="antigüedad máxima en días (fromage)")
    ap.add_argument("--pages", type=int, default=1, help="páginas del SERP por búsqueda (10 avisos c/u)")
    ap.add_argument("--mode", choices=["serp", "index", "both"], default="both", help="fuente de descubrimiento")
    ap.add_argument("--check", nargs="+", help="solo verificar estas URLs")
    ap.add_argument("--json", help="guardar el crudo en este archivo")
    args = ap.parse_args()

    key = exa_key()

    if args.check:
        applied = applied_ids()
        for url, info in check(key, args.check).items():
            state = "ABIERTO" if info["expired"] is False else ("CADUCADO" if info["expired"] else "SIN DATO")
            tag = " · YA POSTULADO" if jk_of(url) in applied else ""
            print(f"{state}{tag}  {url}\n  {info['title']}\n  {re.sub(r'\\s+', ' ', info['text'])[:600]}\n")
        return

    pairs = QUERIES + [(q, args.where) for q in (args.query or [])]
    print(f"→ {len(pairs)} búsquedas, últimos {args.fresh} días…", file=sys.stderr)
    cands: dict[str, dict] = {}
    if args.mode in ("serp", "both"):
        for c in scan_serps(key, pairs, args.fresh, args.pages):
            cands[c["jk"]] = c
    if args.mode in ("index", "both"):
        for c in scan_index(key, pairs):
            cands.setdefault(c["jk"], c)
    cands = list(cands.values())
    print(f"→ {len(cands)} avisos en el SERP; verificando en vivo…", file=sys.stderr)

    checks = check(key, [c["url"] for c in cands])

    REPORTS.mkdir(exist_ok=True)
    md_report(cands, checks, REPORTS / f"indeed-{date.today().isoformat()}.md", args.fresh)
    if args.json:
        Path(args.json).write_text(json.dumps({"candidates": cands, "checks": checks}, ensure_ascii=False, indent=1))

    applied = applied_ids() | discarded_ids()
    live = [c for c in cands if checks[c["url"]]["expired"] is False]
    dead = [c for c in cands if checks[c["url"]]["expired"] is True]
    fresh_ones = [c for c in live if c["jk"] not in applied]
    print(f"abiertos={len(live)} (sin_postular={len(fresh_ones)}) caducados={len(dead)} sin_dato={len(cands) - len(live) - len(dead)}")
    print(f"reporte → reports/indeed-{date.today().isoformat()}.md")


if __name__ == "__main__":
    main()
