"""
Scraper de inmobiliarias de Madrid desde Idealista Profesionales usando Scrapling.

Salida: CSV listo para importar en un CRM con las columnas
    nombre, telefono, direccion, web, perfil_idealista

INSTALACIÓN (en una máquina con internet libre, no en el contenedor remoto):
    pip install -r scraper/requirements.txt
    scrapling install           # descarga Chromium + dependencias

EJECUCIÓN:
    python scraper/scrape_idealista_madrid.py --max 100 --out madrid_inmobiliarias.csv

OPCIONES ÚTILES:
    --max N          Límite de agencias (default 100)
    --delay S        Segundos entre peticiones (default 2.5, sé conservador)
    --skip-profile   No entrar al perfil de cada agencia (más rápido pero sin teléfono ni web)
    --start-page N   Empezar en la página N del listado
    --headful        Lanzar el navegador en modo visible (útil para depurar)

AVISOS LEGALES IMPORTANTES (léelos):

1. Los Términos y Condiciones de Idealista PROHÍBEN el scraping automatizado.
   Si lo haces, es bajo tu propia responsabilidad. Considera alternativas
   oficiales como la Places API de Google para uso comercial.

2. Tener un teléfono publicado NO da derecho a llamarlo con fines comerciales
   en España. Antes de cargar este CSV a un CRM y llamar:
     - Consulta la Lista Robinson (https://www.listarobinson.es/) y excluye los
       números registrados.
     - La Ley General de Telecomunicaciones (modificada por Ley 11/2022, art.66)
       exige consentimiento previo para llamadas comerciales. Hay matices para
       B2B; revisa con un asesor legal antes de campañas masivas.
     - Cumple LOPDGDD/RGPD: informa del tratamiento, base jurídica y derechos.

3. Sé respetuoso con el sitio: este script aplica delays y un único hilo.
   No subas la concurrencia.
"""
from __future__ import annotations

import argparse
import csv
import re
import sys
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path
from urllib.parse import urljoin

from scrapling.fetchers import StealthyFetcher

BASE_URL = "https://www.idealista.com"
LISTING_URL = "https://www.idealista.com/profesionales/madrid-madrid/"

CSV_FIELDS = ["nombre", "telefono", "direccion", "web", "perfil_idealista"]

PHONE_RE = re.compile(
    r"(?:\+?34[\s\-.]?)?(?:6\d{2}|7[1-9]\d|9\d{2})[\s\-.]?\d{3}[\s\-.]?\d{3}"
)


@dataclass
class Agency:
    nombre: str = ""
    telefono: str = ""
    direccion: str = ""
    web: str = ""
    perfil_idealista: str = ""


def listing_url(page_num: int) -> str:
    if page_num <= 1:
        return LISTING_URL
    return f"{LISTING_URL}pagina-{page_num}.htm"


def fetch_page(url: str, headless: bool = True, page_action=None):
    """Wrap StealthyFetcher with sensible defaults for Idealista."""
    return StealthyFetcher.fetch(
        url,
        headless=headless,
        network_idle=True,
        humanize=True,
        solve_cloudflare=True,
        block_images=True,
        timeout=60_000,
        wait=1500,
        page_action=page_action,
    )


def extract_agency_cards(page):
    """Idealista renames CSS classes occasionally; try several candidates."""
    candidates = [
        "article.item",
        "div.professional-list article",
        "div.professionals-list article",
        ".professional-item",
        "div.list-item-container article",
    ]
    for sel in candidates:
        cards = page.css(sel)
        if cards:
            return cards
    return []


def parse_card(card) -> Agency:
    """Extract what we can from the listing card (name, address, profile URL)."""
    a = (
        card.css_first("h3 a")
        or card.css_first(".item-title a")
        or card.css_first("a.item-link")
        or card.css_first("a[href*='/profesional/']")
    )
    nombre = a.text.strip() if a else ""
    href = a.attrib.get("href", "") if a else ""
    perfil = urljoin(BASE_URL, href) if href else ""

    addr = (
        card.css_first(".item-detail-char")
        or card.css_first(".address")
        or card.css_first(".item-location")
        or card.css_first(".location")
    )
    direccion = addr.text.strip() if addr else ""

    return Agency(nombre=nombre, direccion=direccion, perfil_idealista=perfil)


def reveal_phone(page):
    """Click 'Ver teléfono' / 'See phone' if present so the number renders."""
    selectors = [
        "button.see-phones-btn",
        "a.see-phones",
        "button[data-markup='phone']",
        "button[data-action='see-phone']",
        "button:has-text('Ver teléfono')",
        "button:has-text('Ver telefono')",
        "button:has-text('See phone')",
    ]
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if loc.count() and loc.is_visible():
                loc.click(timeout=3000)
                page.wait_for_timeout(1200)
                break
        except Exception:
            continue
    return page


def parse_profile(page) -> dict:
    tel = ""
    web = ""

    tel_link = page.css_first("a[href^='tel:']")
    if tel_link:
        tel = tel_link.attrib.get("href", "").replace("tel:", "").strip()

    if not tel:
        # The revealed phone is often rendered inline as plain text
        html = getattr(page, "html_content", "") or str(page)
        m = PHONE_RE.search(html)
        if m:
            tel = m.group(0).strip()

    web_link = (
        page.css_first("a[data-markup='web']")
        or page.css_first("a.web")
        or page.css_first("a[rel*='nofollow'][href^='http']:not([href*='idealista'])")
    )
    if web_link:
        web = web_link.attrib.get("href", "").strip()

    return {"telefono": normalize_phone(tel), "web": web}


def normalize_phone(raw: str) -> str:
    """Compact whitespace, drop non-digit/+ chars while preserving leading +."""
    if not raw:
        return ""
    raw = raw.strip()
    plus = raw.startswith("+")
    digits = re.sub(r"\D", "", raw)
    if plus:
        return "+" + digits
    if len(digits) == 9:
        return "+34" + digits  # Spanish number without country code
    return digits


def scrape(args):
    out_path = Path(args.out)
    collected: list[Agency] = []
    seen_profiles: set[str] = set()
    page_num = args.start_page

    write_header = not (out_path.exists() and args.append)
    mode = "a" if args.append else "w"
    out_file = out_path.open(mode, newline="", encoding="utf-8")
    writer = csv.DictWriter(out_file, fieldnames=CSV_FIELDS)
    if write_header:
        writer.writeheader()
        out_file.flush()

    try:
        while len(collected) < args.max:
            url = listing_url(page_num)
            print(f"[listing] page {page_num}  ->  {url}", flush=True)
            try:
                page = fetch_page(url, headless=not args.headful)
            except Exception as e:
                print(f"  ! listing fetch failed: {e}", file=sys.stderr)
                break

            cards = extract_agency_cards(page)
            if not cards:
                print("  ! no cards found, ending pagination", file=sys.stderr)
                break

            for card in cards:
                if len(collected) >= args.max:
                    break
                try:
                    agency = parse_card(card)
                except Exception as e:
                    print(f"  ! card parse error: {e}", file=sys.stderr)
                    continue
                if not agency.perfil_idealista or agency.perfil_idealista in seen_profiles:
                    continue
                seen_profiles.add(agency.perfil_idealista)

                if not args.skip_profile:
                    time.sleep(args.delay)
                    try:
                        prof_page = fetch_page(
                            agency.perfil_idealista,
                            headless=not args.headful,
                            page_action=reveal_phone,
                        )
                        details = parse_profile(prof_page)
                        agency.telefono = details["telefono"]
                        agency.web = details["web"]
                    except Exception as e:
                        print(
                            f"  ! profile fetch failed for {agency.nombre!r}: {e}",
                            file=sys.stderr,
                        )

                collected.append(agency)
                writer.writerow(asdict(agency))
                out_file.flush()
                print(
                    f"  ({len(collected):>3}) {agency.nombre[:50]:50s} | "
                    f"{agency.telefono:15s} | {agency.direccion[:40]}",
                    flush=True,
                )

            page_num += 1
            time.sleep(args.delay)
    finally:
        out_file.close()

    print(f"\nGuardadas {len(collected)} agencias en {out_path}")


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Scrape Madrid real estate agencies from Idealista.")
    p.add_argument("--max", type=int, default=100, help="Máximo de agencias a recolectar")
    p.add_argument("--out", default="madrid_inmobiliarias.csv", help="Ruta de salida CSV")
    p.add_argument("--delay", type=float, default=2.5, help="Delay (s) entre peticiones")
    p.add_argument("--start-page", type=int, default=1, help="Página de listado donde empezar")
    p.add_argument("--skip-profile", action="store_true", help="No abrir el perfil (sin teléfono ni web)")
    p.add_argument("--headful", action="store_true", help="Navegador visible (debug)")
    p.add_argument("--append", action="store_true", help="Append al CSV existente en lugar de sobrescribir")
    return p.parse_args(argv)


if __name__ == "__main__":
    scrape(parse_args())
