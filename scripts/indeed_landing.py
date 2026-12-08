#!/usr/bin/env python3
"""indeed_landing.py — descubre avisos por las páginas de SEO de Indeed.

Las URLs `ar.indeed.com/jobs?...` están bloqueadas por Cloudflare y además
`robots.txt` las excluye. Pero las páginas de aterrizaje
`/q-<puesto>-l-<zona>-empleos.html` están permitidas y el crawler de Exa las
lee. Cada una trae expandido el aviso mejor rankeado para esa combinación:
título, empresa y descripción completa.

El script arma el producto puesto × zona, crawlea cada página, junta el aviso
del tope y resuelve su URL real (`viewjob?jk=`) con una búsqueda en el índice
de Exa. Después verifica si sigue abierto y descarta lo ya postulado o
rechazado.

Uso:
    python3 scripts/indeed_landing.py                # matriz del perfil
    python3 scripts/indeed_landing.py --zona moron   # una zona
    python3 scripts/indeed_landing.py --json out.json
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

PUESTOS = [
    "soporte-tecnico",
    "soporte-tecnico-junior",
    "help-desk",
    "mesa-de-ayuda",
    "soporte-de-aplicaciones",
    "soporte-it",
    "qa",
    "qa-tester",
    "tester",
    "testing-manual",
    "desarrollador-junior",
    "desarrollador-python",
    "desarrollador-frontend",
    "analista-de-sistemas",
    "analista-funcional",
    "trainee-tecnologia",
    "pasante-sistemas",
    "tecnico-en-redes",
    "operador-de-monitoreo",
    "implementador",
]

ZONAS = [
    "buenos-aires",
    "capital-federal",
    "moron",
    "castelar",
    "haedo",
    "san-justo",
    "ramos-mejia",
    "ituzaingo",
    "vicente-lopez",
    "san-isidro",
    "martinez",
    "lanus",
]

EXPIRED = ("caducó", "caduco", "ya no acepta", "no longer accepting", "job has expired")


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
    sys.exit("Falta EXA_API_KEY (auth.json o ~/.pi/.env).")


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
        return {"error": f"HTTP {exc.code}"}
    except Exception as exc:  # noqa: BLE001
        return {"error": type(exc).__name__}


def ids(path: Path, field: str) -> set[str]:
    if not path.is_file():
        return set()
    try:
        data = json.loads(path.read_text())
    except json.JSONDecodeError:
        return set()
    value = data.get(field, {})
    return set(value if isinstance(value, list) else value)


def primera_tarjeta(text: str) -> dict | None:
    """La landing trae el primer aviso expandido: '##### Título' + empresa."""
    m = re.search(r"#####\s+(.+)", text)
    if not m:
        return None
    titulo = m.group(1).strip()
    resto = text[m.end() :]
    lineas = [ln.strip() for ln in resto.splitlines() if ln.strip() and not ln.strip().isdigit()]
    empresa = lineas[0] if lineas else ""
    return {"titulo": titulo, "empresa": empresa, "texto": re.sub(r"\s+", " ", resto)[:4000]}


def crawl_landings(key: str, pares: list[tuple[str, str]]) -> list[dict]:
    hallados: dict[str, dict] = {}
    urls = [f"https://ar.indeed.com/q-{p}-l-{z}-empleos.html" for p, z in pares]
    for i in range(0, len(urls), 5):
        res = post(key, "/contents", {"ids": urls[i : i + 5], "text": {"maxCharacters": 4000}})
        for item in res.get("results", []):
            card = primera_tarjeta(item.get("text") or "")
            if not card:
                continue
            clave = f"{card['titulo']}|{card['empresa']}"
            if clave in hallados:
                continue
            card["landing"] = item.get("url")
            hallados[clave] = card
    return list(hallados.values())


def resolver(key: str, card: dict) -> str | None:
    """Busca la URL del aviso por título + empresa en el índice de Exa."""
    q = f"site:ar.indeed.com {card['titulo']} {card['empresa']}"
    res = post(key, "/search", {"query": q, "includeDomains": ["ar.indeed.com"], "numResults": 5})
    for item in res.get("results", []):
        url = (item.get("url") or "").split("&vjs=")[0].split("&from=")[0]
        m = re.search(r"[?&]jk=([0-9a-z]+)", url)
        if m and ("viewjob" in url or "/job/" in url):
            return f"https://ar.indeed.com/viewjob?jk={m.group(1)}"
    return None


def verificar(key: str, urls: list[str]) -> dict[str, bool]:
    estado: dict[str, bool] = {}
    for i in range(0, len(urls), 10):
        res = post(key, "/contents", {"ids": urls[i : i + 10], "text": {"maxCharacters": 600}})
        for item in res.get("results", []):
            low = (item.get("text") or "").lower()
            estado[item.get("url", "")] = any(m in low for m in EXPIRED)
    return estado


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--zona", action="append", help="limitar a estas zonas (slug)")
    ap.add_argument("--puesto", action="append", help="limitar a estos puestos (slug)")
    ap.add_argument("--json")
    args = ap.parse_args()

    zonas = args.zona or ZONAS
    puestos = args.puesto or PUESTOS
    pares = [(p, z) for p in puestos for z in zonas]
    print(f"→ {len(pares)} landings ({len(puestos)} puestos × {len(zonas)} zonas)", file=sys.stderr)

    key = exa_key()
    tarjetas = crawl_landings(key, pares)
    print(f"→ {len(tarjetas)} avisos distintos en el tope de cada landing", file=sys.stderr)

    ya = ids(APPLIED_FILE, "applied") | ids(DISCARDED_FILE, "discarded")
    resueltos = []
    for card in tarjetas:
        url = resolver(key, card)
        card["url"] = url
        resueltos.append(card)
    con_url = [c for c in resueltos if c["url"]]
    print(f"→ {len(con_url)} con URL resuelta", file=sys.stderr)

    estado = verificar(key, [c["url"] for c in con_url])
    abiertos = []
    for c in con_url:
        jk = re.search(r"jk=([0-9a-z]+)", c["url"]).group(1)
        if estado.get(c["url"]) is False and jk not in ya:
            c["jk"] = jk
            abiertos.append(c)

    REPORTS.mkdir(exist_ok=True)
    salida = REPORTS / f"indeed-landing-{date.today().isoformat()}.md"
    lineas = [
        f"# Indeed AR — landings SEO {date.today().isoformat()}",
        "",
        f"_{len(pares)} landings `q-<puesto>-l-<zona>-empleos.html` crawleadas vía Exa._",
        "",
        f"- Avisos distintos: **{len(tarjetas)}** · con URL resuelta: **{len(con_url)}** · abiertos y sin postular: **{len(abiertos)}**",
        "",
    ]
    for c in abiertos:
        lineas.append(f"### {c['titulo']}")
        lineas.append(f"{c['empresa']} — {c['url']}")
        lineas.append("")
        lineas.append(f"> {c['texto'][:400]}")
        lineas.append("")
    salida.write_text("\n".join(lineas) + "\n")

    if args.json:
        Path(args.json).write_text(json.dumps(abiertos, ensure_ascii=False, indent=1))
    for c in abiertos:
        print(f"- {c['titulo'][:60]} | {c['empresa'][:28]} | {c['url']}")
    print(f"\nabiertos sin postular: {len(abiertos)} → {salida}")


if __name__ == "__main__":
    main()
