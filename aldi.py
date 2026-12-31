#!/usr/bin/env python3
"""Preços do Aldi Irlanda para o DCC Warehouse. Grava aldi.json.

Roda todo dia no GitHub Actions (.github/workflows/aldi.yml).
Na mão: python aldi.py --minutes 10

Como lê:
  1. A primeira página de cada categoria de mercado (30 produtos por página).
  2. Os outros produtos, um a um, pela lista oficial do site (sitemap), começando pelos
     que estão há mais tempo sem conferir. Assim o catálogo todo se renova em poucos dias.
O robots.txt do Aldi pede para robôs não abrirem endereços com "?page=", e este não abre.
"""
import argparse
import asyncio
import datetime
import html
import html.parser
import json
import os
import re
import sys
import time

from playwright.async_api import async_playwright

SITE = "https://www.aldi.ie"
TOPS = {"Fresh Food", "Food Cupboard", "Chilled Food", "Alcohol", "Drinks", "Frozen Food", "Bakery",
        "Vegetarian & Plant Based", "Home Essentials", "Health & Beauty", "Baby & Toddler", "Pet Care"}
TOP_SLUGS = ("fresh-food", "food-cupboard", "chilled-food", "alcohol", "drinks", "frozen-food", "bakery",
             "vegetarian-plant-based", "home-essentials", "health-beauty", "baby-toddler", "pet-care")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
PAUSE = 0.7          # segundos entre um pedido e outro
FRESH_DAYS = 6       # não reconfere um produto lido há menos tempo que isso
DROP_DAYS = 21       # tira do arquivo o que sumiu do site

UNIT = re.compile(r"\(\s*€\s?\d+(?:\.\d+)?\s*/[^)]{1,20}\)")
PRICE = re.compile(r"€\s?(\d+(?:\.\d{1,2})?)(?:\s*/\s*(\d+(?:\.\d+)?)\s*(kg|g|l|ml)\b)?", re.I)
SIZE = re.compile(r"^\d+(?:[.,]\d+)?(?:\s*x\s*\d+(?:[.,]\d+)?)?\s*"
                  r"(?:kg|g|l|ltr|litres?|ml|cl|pack|pk|each|pieces?|sheets?|wash(?:es)?|rolls?|m|metres?|tablets?|capsules?)$", re.I)
PHOTO = re.compile(r"^https://dm\.emea\.cms\.aldi\.cx/is/image/aldiprodeu/product/jpg/scaleWidth/\d+/(.+)$")
PID = re.compile(r"/product/([^/?#]*?)-?0*(\d+)(?:[/?#]|$)")


class Refused(Exception):
    pass


def photo(url):
    """Guarda só o fim do endereço da foto, que é igual em todas; o app completa o começo."""
    url = html.unescape((url or "").strip().split(" ")[0])
    m = PHOTO.match(url)
    return m[1] if m else ""


def parse_lines(lines):
    """Linhas de um cartão ou página: MARCA, título, tamanho, (€x/1 KG), preço. Devolve nome, tamanho e preço."""
    lines = [re.sub(r"\s+", " ", x).strip() for x in lines]
    lines = [x for x in lines if x]
    text = "\n".join(lines)
    units = list(UNIT.finditer(text))
    if units:
        head, tail = text[:units[0].start()], text[units[-1].end():]
    else:
        m = PRICE.search(text)
        if not m:
            return None
        head, tail = text[:m.start()], text[m.start():]
    price = None
    for m in PRICE.finditer(tail[:160]):
        around = tail[max(0, m.start() - 10):m.start()].lower()
        after = tail[m.end():m.end() + 12].lower()
        if "+" in around or "plus" in around or "was" in around or "deposit" in after:
            continue
        price = m
        break
    if not price:
        return None
    size, name = "", []
    for x in head.split("\n"):
        x = x.strip(" ,|")
        if SIZE.match(x):
            size = x
        elif x and "€" not in x and not re.match(r"(?i)(save|was|new|while stocks|super \d|limited)", x):
            name.append(x)
    name = name[-2:]                                   # marca e título
    if len(name) == 2 and (name[0].lower() == name[1].lower() or name[1].lower().startswith(name[0].lower() + " ")):
        name = name[1:]
    if not name:
        return None
    if len(name) == 2 and name[0].isupper():
        name[0] = name[0].title().replace("'S", "'s")
    out = {"n": " ".join(name), "s": size, "p": float(price[1])}
    if price[2]:                                       # vendido por peso: "€6.15/0.5 kg"
        out["s"] = f"{float(price[2]):g} {price[3].lower()}"
        out["w"] = 1
    return out if out["p"] > 0 else None


class Text(html.parser.HTMLParser):
    """Textos da página em ordem, com a posição do título (h1)."""
    def __init__(self):
        super().__init__()
        self.skip, self.h1, self.out, self.title, self.img = 0, False, [], None, ""

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript", "svg", "template"):
            self.skip += 1
        a = dict(attrs)
        if tag == "meta" and a.get("property") == "og:image":
            self.img = photo(a.get("content")) or self.img
        if tag == "img" and not self.img and self.title is not None:
            self.img = photo(a.get("src")) or photo(a.get("srcset"))
        if tag == "h1":
            self.h1 = True
            self.title = len(self.out)

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript", "svg", "template") and self.skip:
            self.skip -= 1
        if tag == "h1":
            self.h1 = False

    def handle_data(self, data):
        if not self.skip and data.strip():
            self.out.append(data.strip())


def parse_product(page_html):
    """Página de um produto. Devolve (produto ou None, categoria de cima ou None)."""
    t = Text()
    t.feed(page_html)
    if t.title is None:
        return None, None
    before = t.out[:t.title]
    end = next((i for i in range(t.title, len(t.out)) if t.out[i].lower().startswith("product details")), len(t.out))
    top = kind = None
    homes = [i for i, x in enumerate(before) if x.lower() == "home"]
    if homes:
        crumbs = [x for x in before[homes[-1] + 1:] if x not in ("/", ">", "›")]
        top = crumbs[0] if crumbs else None
        kind = crumbs[1] if len(crumbs) > 1 else top
    brand = [before[-1]] if before and before[-1].isupper() and before[-1] != kind else []
    block = brand + t.out[t.title:end]
    # Preço partido em pedaços ("€", "0.99") volta a ser um só.
    text = re.sub(r"€\s*\n\s*(?=\d)", "€", "\n".join(block))
    text = re.sub(r"\(\s*\n?\s*€", "(€", text)
    text = re.sub(r"(€\d+(?:\.\d+)?)\s*\n\s*/\s*", r"\1/", text)
    d = parse_lines(text.split("\n"))
    if d and kind:
        d["k"] = kind
    if d and t.img:
        d["i"] = t.img
    return d, top


CARDS_JS = """() => {
  const seen = new Set(), out = [];
  const count = (e) => new Set(Array.from(e.querySelectorAll('a[href*="/product/"]')).map((a) => a.href.split(/[?#]/)[0])).size;
  for (const a of document.querySelectorAll('a[href*="/product/"]')) {
    const url = a.href.split(/[?#]/)[0];
    if (seen.has(url)) continue;
    let c = a;
    for (let i = 0; i < 12 && !(c.innerText || '').includes('€') && c.parentElement; i++) c = c.parentElement;
    if (count(c) > 1) continue;
    while (c.parentElement && count(c.parentElement) === 1 && c.parentElement !== document.body) c = c.parentElement;
    seen.add(url);
    let img = '';
    for (const e of c.querySelectorAll('img, source'))
      for (const u of [e.getAttribute('src'), e.getAttribute('srcset'), e.dataset.src, e.dataset.srcset])
        if (!img && u && u.includes('/product/')) img = u;
    out.push({url: url, text: c.innerText || '', img: img});
  }
  const h = document.querySelector('h1');
  return {cards: out, title: h ? h.innerText.trim() : ''};
}"""


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="aldi.json")
    ap.add_argument("--minutes", type=float, default=45)
    ap.add_argument("--site", default=SITE)
    a = ap.parse_args()
    today = datetime.date.today()
    stamp = today.isoformat()
    items, skip = {}, {}
    if os.path.exists(a.out):
        with open(a.out, encoding="utf-8") as f:
            old = json.load(f)
        items = {x["id"]: x for x in old.get("items", [])}
        skip = old.get("skip", {})
    end = time.monotonic() + a.minutes * 60
    n_cat = n_one = bad = 0
    note, sample = "", ""
    age = lambda d: (today - datetime.date.fromisoformat(d)).days  # noqa: E731

    def put(url, d):
        m = PID.search(url)
        if not m:
            return False
        pid = m[2]
        was = items.get(pid, {})
        items[pid] = {"id": pid, **d, "u": url.rsplit("/", 1)[-1], "d": stamp}
        for f in ("k", "i"):
            if f not in d and was.get(f):
                items[pid][f] = was[f]
        return True

    async with async_playwright() as p:
        browser = await p.chromium.launch(executable_path=os.environ.get("CHROME") or None)
        ctx = await browser.new_context(user_agent=UA, locale="en-IE", timezone_id="Europe/Dublin",
                                        viewport={"width": 1366, "height": 900})
        page = await ctx.new_page()

        async def light(route):
            if route.request.resource_type in ("image", "font", "media"):
                await route.abort()
            else:
                await route.continue_()
        await page.route("**/*", light)

        async def get(url):
            await asyncio.sleep(PAUSE)
            r = await ctx.request.get(url, timeout=45000)
            if r.status in (401, 403, 429):
                raise Refused(f"o Aldi recusou o acesso automático (HTTP {r.status})")
            return r.status, await r.text()

        try:
            _, cats = await get(a.site + "/sitemap_categories.xml")
            cat_urls = [u for u in dict.fromkeys(re.findall(r"<loc>\s*([^<\s]+)", cats))
                        if any(re.search(rf"/products/{s}/[^/]+/k/\d+$", u) for s in TOP_SLUGS)]
            _, prods = await get(a.site + "/sitemap_products.xml")
            urls = {}
            for u in re.findall(r"<loc>\s*([^<\s]+)", prods):
                m = PID.search(u)
                if m:
                    urls[m[2]] = u
            print(f"{len(cat_urls)} categorias, {len(urls)} produtos na lista do site", flush=True)

            for u in cat_urls:
                if time.monotonic() > end:
                    break
                await asyncio.sleep(PAUSE)
                try:
                    r = await page.goto(u, wait_until="domcontentloaded", timeout=45000)
                    if r and r.status in (401, 403, 429):
                        raise Refused(f"o Aldi recusou o acesso automático (HTTP {r.status})")
                    try:
                        await page.wait_for_selector('a[href*="/product/"]', timeout=12000)
                        await page.wait_for_timeout(700)
                    except Exception:  # noqa: BLE001  categoria vazia
                        continue
                    got = await page.evaluate(CARDS_JS)
                except Refused:
                    raise
                except Exception as e:  # noqa: BLE001
                    print("categoria falhou:", u, str(e)[:100], flush=True)
                    continue
                n = 0
                for c in got["cards"]:
                    d = parse_lines(c["text"].split("\n"))
                    if d:
                        if got["title"]:
                            d["k"] = got["title"]
                        if photo(c.get("img")):
                            d["i"] = photo(c["img"])
                        n += put(c["url"], d)
                    elif not sample:
                        sample = c["text"][:200]
                n_cat += n
                print(f"{n:3d}  {u}", flush=True)

            todo = [pid for pid in urls
                    if not (pid in items and items[pid].get("i") and age(items[pid]["d"]) < FRESH_DAYS)
                    and not (pid in skip and age(skip[pid]) < 30)]
            # Primeiro os que faltam, depois os mais antigos, e por fim os que só não têm foto.
            todo.sort(key=lambda i: items[i]["d"] if i in items else "0")
            print(f"{len(todo)} produtos para conferir um a um", flush=True)
            row = 0
            for pid in todo:
                if time.monotonic() > end:
                    break
                try:
                    status, body = await get(urls[pid])
                    if status in (404, 410):
                        skip[pid] = stamp
                        items.pop(pid, None)
                        continue
                    d, top = parse_product(body)
                    if not d and top is not None and top not in TOPS:
                        skip[pid] = stamp                  # Specialbuys e outros fora do mercado
                        continue
                    if not d:                              # sem preço no HTML: abre no navegador
                        await page.goto(urls[pid], wait_until="domcontentloaded", timeout=45000)
                        try:
                            await page.wait_for_function("document.body.innerText.includes('€')", timeout=6000)
                        except Exception:  # noqa: BLE001
                            pass
                        body = await page.content()
                        d, top = parse_product(body)
                    if top is not None and top not in TOPS:
                        skip[pid] = stamp
                        items.pop(pid, None)
                    elif d:
                        put(urls[pid], d)
                        n_one += 1
                        row = 0
                    else:
                        bad += 1
                        row += 1
                        skip[pid] = stamp                  # sem preço hoje: tenta de novo em 30 dias
                        if not sample:
                            t = Text()
                            t.feed(body)
                            i = t.title or 0
                            sample = " | ".join(t.out[max(0, i - 4):i + 14])[:400]
                        if row >= 25 and n_one == 0:
                            for x in todo:
                                skip.pop(x, None)
                            note = "o formato da página do produto mudou"
                            break
                except Refused:
                    raise
                except Exception as e:  # noqa: BLE001
                    print("produto falhou:", urls[pid], str(e)[:100], flush=True)
            for pid in [i for i, x in items.items() if age(x["d"]) > DROP_DAYS]:
                del items[pid]
        except Refused as e:
            note = str(e)
        finally:
            await browser.close()

    data = {"generated": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
            "note": note, "count": len(items)}
    rows = sorted(items.values(), key=lambda x: (x.get("k", ""), x["n"]))
    with open(a.out, "w", encoding="utf-8") as f:
        f.write(json.dumps(data, ensure_ascii=False)[:-1] + ', "items": [\n')
        f.write(",\n".join(json.dumps(x, ensure_ascii=False, separators=(",", ":")) for x in rows))
        f.write('\n], "skip": ' + json.dumps(dict(sorted(skip.items())), separators=(",", ":")) + "}\n")
    print(f"Total {len(items)}. Hoje: {n_cat} por categoria, {n_one} um a um, {bad} sem preço. {note}")
    if sample:
        print("Exemplo que não deu para ler:", sample)
    if note or not (n_cat + n_one):
        sys.exit("Coleta incompleta: " + (note or "nenhum preço lido"))


if __name__ == "__main__":
    asyncio.run(main())
