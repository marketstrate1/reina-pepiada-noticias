#!/usr/bin/env python3
"""
Genera el "Resumen del día" de ReinaPepiada.com.

1. Lee los titulares de Google News (los mismos 3 feeds que usa la web).
2. Pide a Gemini un resumen propio y corto de cada noticia relevante,
   usando SOLO el titular y el extracto (sin inventar cifras).
3. Escribe digest.json con el formato que espera src/lib/newsDigest.ts:

   {"updated": "ISO-8601",
    "items": [{"id","date","topic","headline","summary","source","url"}]}

Si algo falla (feeds, Gemini o validación), NO toca digest.json: la web sigue
mostrando el último dato bueno y lo oculta sola pasadas 48 h.

Solo usa la librería estándar de Python. Variables de entorno:
  GEMINI_API_KEY  (obligatoria, secreto del repositorio)
  GEMINI_MODEL    (opcional; se prueba primero, y si falla se prueban otros)
  DIGEST_PATH     (opcional; por defecto digest.json)
"""

import email.utils
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

FEEDS = [
    "https://news.google.com/rss/search?q=economia+dolar+venezuela&hl=es&gl=VE&ceid=VE:es",
    "https://news.google.com/rss/search?q=petroleo+venezuela&hl=es&gl=VE&ceid=VE:es",
    "https://news.google.com/rss/search?q=BCV+bolivares+venezuela&hl=es&gl=VE&ceid=VE:es",
]
TOPICS = {"dolar", "petroleo", "economia", "otros"}
MAX_CANDIDATES = 25
MAX_ITEMS = 8
HOURS_BACK = 36
API = "https://generativelanguage.googleapis.com/v1beta"
UA = "Mozilla/5.0 (compatible; ReinaPepiadaDigest/1.0)"


def log(msg):
    print(msg, file=sys.stderr)


def http_get(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def strip_html(text):
    text = re.sub(r"<[^>]+>", " ", text or "")
    text = (text.replace("&nbsp;", " ").replace("&amp;", "&")
            .replace("&quot;", '"').replace("&#39;", "'"))
    return re.sub(r"\s+", " ", text).strip()


def norm_title(t):
    t = re.sub(r"[^\w\s]", "", t.lower())
    return re.sub(r"\s+", " ", t).strip()


def parse_feed(xml_bytes):
    out = []
    root = ET.fromstring(xml_bytes)
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        pub = item.findtext("pubDate") or ""
        source_el = item.find("source")
        source = (source_el.text or "").strip() if source_el is not None else ""
        # Google News pone " - Medio" al final del titular.
        if source and title.endswith(" - " + source):
            title = title[: -len(" - " + source)].strip()
        desc = strip_html(item.findtext("description") or "")
        try:
            dt = email.utils.parsedate_to_datetime(pub)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            continue
        if not title or not link.startswith("https://"):
            continue
        out.append({"title": title, "link": link, "date": dt,
                    "source": source or "Google News", "desc": desc})
    return out


def parse_rss2json(raw):
    """Respaldo: el mismo feed a través de rss2json (lo que ya usa la web)."""
    data = json.loads(raw)
    if data.get("status") != "ok":
        raise ValueError(data.get("message", "rss2json sin datos"))
    out = []
    for it in data.get("items", []):
        title = (it.get("title") or "").strip()
        source = (it.get("author") or "").strip()
        m = re.match(r"^(.*) - ([^-]{2,60})$", title)
        if m:
            title, source = m.group(1).strip(), source or m.group(2).strip()
        link = (it.get("link") or "").strip()
        try:
            dt = datetime.strptime(it.get("pubDate", ""), "%Y-%m-%d %H:%M:%S")
            dt = dt.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if not title or not link.startswith("https://"):
            continue
        out.append({"title": title, "link": link, "date": dt,
                    "source": source or "Google News",
                    "desc": strip_html(it.get("description", ""))})
    return out


def read_feed(url):
    try:
        return parse_feed(http_get(url))
    except (urllib.error.URLError, ET.ParseError, TimeoutError) as e:
        # Google a veces responde "We're sorry" a servidores; probamos rss2json.
        log(f"Aviso: Google News directo falló ({e}); uso rss2json")
    api = "https://api.rss2json.com/v1/api.json?rss_url=" + urllib.parse.quote(url, safe="")
    return parse_rss2json(http_get(api))


def collect_candidates():
    now = datetime.now(timezone.utc)
    seen, items = set(), []
    for url in FEEDS:
        try:
            items.extend(read_feed(url))
        except (urllib.error.URLError, ValueError, TimeoutError) as e:
            log(f"Aviso: no se pudo leer {url}: {e}")
    fresh = []
    for it in sorted(items, key=lambda x: x["date"], reverse=True):
        key = norm_title(it["title"])
        if key in seen or now - it["date"] > timedelta(hours=HOURS_BACK):
            continue
        seen.add(key)
        fresh.append(it)
    return fresh[:MAX_CANDIDATES]


def candidate_models(key):
    """Modelos a probar, en orden. Algunos no tienen cuota gratis (límite 0),
    así que si uno responde 429 o 404 se prueba el siguiente."""
    forced = os.environ.get("GEMINI_MODEL", "").strip().removeprefix("models/")
    data = json.loads(http_get(f"{API}/models?pageSize=200&key={urllib.parse.quote(key)}"))
    names = [m["name"].removeprefix("models/") for m in data.get("models", [])
             if "generateContent" in m.get("supportedGenerationMethods", [])]
    bad = ("image", "tts", "live", "audio", "embedding", "robotics", "computer")
    names = [n for n in names if not any(b in n for b in bad)]

    def rank(n):
        return ("flash" not in n, "preview" in n or "exp" in n,
                "lite" in n, n)
    ordered = sorted(names, key=rank)
    # El modelo del ejemplo de AI Studio de Carlos va primero si existe.
    if not forced and "gemini-4-hydrogen" in names:
        forced = "gemini-4-hydrogen"
    if forced:
        ordered = [forced] + [n for n in ordered if n != forced]
    return ordered[:12]


PROMPT = """Eres editor de ReinaPepiada.com, un terminal financiero de Venezuela.
Abajo hay titulares de las últimas horas (número, medio, titular y extracto).

Elige hasta {max_items} noticias que importen a alguien en Venezuela que
sigue el dólar, los precios, el petróleo y la economía. Descarta duplicados
(la misma noticia en varios medios: quédate con una), deportes, farándula
y sucesos sin relación económica.

Para cada una escribe, en español neutro:
- "headline": titular propio, máx. 90 caracteres, NO copies el original.
- "summary": 1 o 2 frases (máx. 280 caracteres) que expliquen el hecho y,
  si se deduce del propio texto, por qué importa. Usa SOLO datos que estén
  en el titular o el extracto. No inventes cifras, fechas ni nombres.
  No opines. Si el extracto no da para más, resume el titular.
- "topic": "dolar" (tasas, BCV, bolívar, cambio), "petroleo",
  "economia" (precios, inflación, empresas, sanciones) u "otros".
- "n": el número de la noticia de la lista.

Responde solo con JSON: {{"items": [{{"n": 0, "topic": "", "headline": "", "summary": ""}}]}}

Titulares:
{lista}
"""


def ask_gemini(key, model, candidates):
    lista = "\n".join(
        f"[{i}] ({c['source']}) {c['title']} || {c['desc'][:300]}"
        for i, c in enumerate(candidates))
    body = {
        "contents": [{"role": "user", "parts": [{"text": PROMPT.format(
            max_items=MAX_ITEMS, lista=lista)}]}],
        "generationConfig": {"temperature": 0.3,
                             "responseMimeType": "application/json"},
    }
    req = urllib.request.Request(
        f"{API}/models/{model}:generateContent",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json",
                 "x-goog-api-key": key, "User-Agent": UA},
        method="POST")
    with urllib.request.urlopen(req, timeout=120) as r:
        resp = json.loads(r.read())
    parts = resp["candidates"][0]["content"]["parts"]
    text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    return json.loads(text)


def build_digest(candidates, answer):
    items, used = [], set()
    for a in answer.get("items", []):
        try:
            n = int(a.get("n"))
        except (TypeError, ValueError):
            continue
        if n in used or not 0 <= n < len(candidates):
            continue
        headline = strip_html(str(a.get("headline", "")))[:120]
        summary = strip_html(str(a.get("summary", "")))[:400]
        topic = str(a.get("topic", "otros")).strip().lower()
        if len(headline) < 10 or len(summary) < 20:
            continue
        used.add(n)
        c = candidates[n]
        items.append({
            "id": hashlib.sha1(c["link"].encode()).hexdigest()[:12],
            "date": c["date"].astimezone(timezone(timedelta(hours=-4))).strftime("%Y-%m-%d"),
            "topic": topic if topic in TOPICS else "otros",
            "headline": headline,
            "summary": summary,
            "source": c["source"],   # el medio y el enlace salen del feed,
            "url": c["link"],        # nunca de la IA
        })
        if len(items) >= MAX_ITEMS:
            break
    return {"updated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "items": items}


def main():
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        log("Falta GEMINI_API_KEY")
        return 1
    path = os.environ.get("DIGEST_PATH", "digest.json")

    candidates = collect_candidates()
    log(f"{len(candidates)} titulares candidatos")
    if len(candidates) < 3:
        log("Muy pocos titulares; no se actualiza digest.json")
        return 1

    answer = None
    for model in candidate_models(key):
        try:
            answer = ask_gemini(key, model, candidates)
            log(f"Modelo: {model}")
            break
        except urllib.error.HTTPError as e:
            log(f"{model}: error {e.code} ({e.read()[:200]!r}); pruebo otro")
        except (KeyError, IndexError, ValueError, OSError) as e:  # OSError incluye tiempo agotado
            log(f"{model}: respuesta no válida ({e}); pruebo otro")
    if answer is None:
        log("Ningún modelo de Gemini respondió; no se actualiza digest.json")
        return 1
    digest = build_digest(candidates, answer)
    if len(digest["items"]) < 3:
        log("La IA devolvió menos de 3 resúmenes válidos; no se actualiza")
        return 1

    with open(path, "w", encoding="utf-8") as f:
        json.dump(digest, f, ensure_ascii=False, indent=2)
        f.write("\n")
    log(f"OK: {len(digest['items'])} resúmenes en {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
