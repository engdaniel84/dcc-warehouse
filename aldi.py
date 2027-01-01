#!/usr/bin/env python3
"""Preços do Aldi Irlanda para o DCC Warehouse. Grava aldi.json.

Roda todo dia no GitHub Actions (.github/workflows/aldi.yml).
Na mão: python aldi.py --minutes 10

Como lê, em duas partes:
  1. Abre a página de cada categoria de mercado (até 30 produtos em cada uma). Todo dia.
  2. Com o tempo que sobra, abre um a um os produtos que faltam, pela lista que o próprio site publica
     para robôs (sitemap, indicada no robots.txt). Em poucos dias o catálogo se completa; depois,
     cada um desses produtos é reconferido a cada 6 dias.
Ele se identifica como robô, faz um pedido por vez e não abre os endereços com "?page=", que o
robots.txt pede para robôs não abrirem. Se o site recusar (401, 403 ou 429), ele para e não insiste.
"""
import argparse
import asyncio
import base64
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
# Uma categoria de cada seção, para começar; as vizinhas saem dos links destas.
START = ("fresh-food/beef/k/1588161416978075002", "chilled-food/dairy/k/1588161416978076002",
         "food-cupboard/rice-pasta-noodles/k/1588161416978078008",
         "home-essentials/dishwashing/k/1588161416978084003", "health-beauty/dental-care/k/1588161416978083004",
         "baby-toddler/nappies/k/1588161416978082004", "pet-care/dog-food/k/1588161416978085004",
         "vegetarian-plant-based/plant-based-drinks/k/1588161421881175001")
TOPS = {"fresh food", "food cupboard", "chilled food", "alcohol", "drinks", "frozen food", "bakery",
        "vegetarian & plant based", "home essentials", "health & beauty", "baby & toddler", "pet care"}
FRESH_DAYS = 6       # reconfere um produto da parte 2 depois desse tempo
SKIP_DAYS = 30       # volta a olhar um produto fora do mercado ou sem preço
TOP_SLUGS = ("fresh-food", "food-cupboard", "chilled-food", "alcohol", "drinks", "frozen-food", "bakery",
             "vegetarian-plant-based", "home-essentials", "health-beauty", "baby-toddler", "pet-care")
UA = "DCCWarehouseBot/1.0 (+https://github.com/engdaniel84/dcc-warehouse; uso pessoal, 1 vez por dia)"
PAUSE = 2.0          # segundos entre uma página e outra
DROP_DAYS = 21       # tira do arquivo o que sumiu do site

UNIT = re.compile(r"\(\s*€\s?\d+(?:\.\d+)?\s*/[^)]{1,20}\)")
PRICE = re.compile(r"€\s?(\d+(?:\.\d{1,2})?)(?:\s*/\s*(\d+(?:\.\d+)?)\s*(kg|g|l|ml)\b)?", re.I)
SIZE = re.compile(r"^\d+(?:[.,]\d+)?(?:\s*x\s*\d+(?:[.,]\d+)?)?\s*"
                  r"(?:kg|g|l|ltr|litres?|ml|cl|pack|pk|each|pieces?|sheets?|wash(?:es)?|rolls?|m|metres?|tablets?|capsules?)$", re.I)
PHOTO = re.compile(r"^https://dm\.emea\.cms\.aldi\.cx/is/image/aldiprodeu/product/jpg/scaleWidth/\d+/(.+)$")
PID = re.compile(r"/product/([^/?#]*?)-?0*(\d+)(?:[/?#]|$)")


PIXEL = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")


async def scroll(page):
    """Desce a página até o fim: o site só coloca o endereço da foto quando o produto aparece."""
    for _ in range(40):
        done = await page.evaluate(
            "() => { window.scrollBy(0, window.innerHeight * 0.8);"
            " return window.scrollY + window.innerHeight >= document.body.scrollHeight - 4; }")
        await page.wait_for_timeout(200)
        if done:
            break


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
      for (const u of [e.getAttribute('src'), e.currentSrc, e.getAttribute('srcset'), e.dataset.src, e.dataset.srcset])
        if (!img && u && u.includes('/aldiprodeu/product/')) img = u;
    out.push({url: url, text: c.innerText || '', img: img});
  }
  const h = document.querySelector('h1');
  const links = Array.from(document.querySelectorAll('a[href*="/products/"]')).map((a) => a.href.split(/[?#]/)[0]);
  return {cards: out, title: h ? h.innerText.trim() : '', links: links};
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
    n_cat = pages = n_one = 0
    missing = None                                      # só se sabe depois de ler a lista do site
    extra = ""
    note, sample = "", ""
    age = lambda d: (today - datetime.date.fromisoformat(d)).days  # noqa: E731

    def put(url, d):
        m = PID.search(url)
        if not m:
            return False
        pid = m[2]
        if len(d["n"].split()) == 1 and "-" in m[1]:      # veio só a marca: usa o nome do endereço
            w = m[1].split("-")
            d["n"] = " ".join(x for i, x in enumerate(w) if not i or x != w[i - 1]).title()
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
            kind = route.request.resource_type
            if kind == "image":
                # Não baixa a foto, mas responde com um ponto vazio: se desse erro, o site trocaria
                # o endereço dela por um desenho de "sem imagem".
                await route.fulfill(status=200, content_type="image/png", body=PIXEL)
            elif kind in ("font", "media"):
                await route.abort()
            else:
                await route.continue_()
        await page.route("**/*", light)

        ok = re.compile(r"/products/(?:" + "|".join(TOP_SLUGS) + r")/[^/]+/k/\d+$")
        todo = [f"{a.site}/products/{x}" for x in START]
        seen = set(todo)
        try:
            while todo and time.monotonic() < end:
                u = todo.pop(0)
                await asyncio.sleep(PAUSE)
                try:
                    r = await page.goto(u, wait_until="domcontentloaded", timeout=45000)
                    if r and r.status in (401, 403, 429):
                        raise Refused(f"o Aldi recusou o acesso automático (HTTP {r.status})")
                    try:
                        await page.wait_for_selector('a[href*="/product/"]', timeout=12000)
                        await page.wait_for_timeout(700)
                        await scroll(page)
                    except Exception:  # noqa: BLE001  categoria vazia
                        pass
                    got = await page.evaluate(CARDS_JS)
                except Refused:
                    raise
                except Exception as e:  # noqa: BLE001
                    print("categoria falhou:", u, str(e)[:100], flush=True)
                    continue
                pages += 1
                for x in got["links"]:
                    if x.startswith(a.site) and ok.search(x) and x not in seen:
                        seen.add(x)
                        todo.append(x)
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

            # Parte 2: um a um.
            try:
                await asyncio.sleep(PAUSE)
                r = await page.goto(a.site + "/sitemap_products.xml", wait_until="domcontentloaded", timeout=60000)
                if not r or r.status != 200:
                    raise Refused(f"o site não entregou a lista de produtos (HTTP {r.status if r else '?'})")
                urls = {}
                for x in re.findall(r"<loc>\s*([^<\s]+)", await r.text()):
                    m = PID.search(x)
                    if m and x.startswith(a.site + "/product/"):
                        urls[m[2]] = x
                skip = {i: d for i, d in skip.items() if i in urls and age(d) < SKIP_DAYS}
                todo = [i for i in urls if i not in skip and not (i in items and age(items[i]["d"]) < FRESH_DAYS)]
                todo.sort(key=lambda i: items[i]["d"] if i in items else "0")
                missing = sum(1 for i in todo if i not in items)
                print(f"{len(urls)} produtos na lista do site, {missing} ainda sem preço aqui", flush=True)
                row, failed = 0, []
                for pid in todo:
                    if time.monotonic() > end:
                        break
                    await asyncio.sleep(PAUSE)
                    try:
                        r = await page.goto(urls[pid], wait_until="domcontentloaded", timeout=45000)
                        if r and r.status in (401, 403, 429):
                            raise Refused(f"o Aldi recusou as páginas dos produtos (HTTP {r.status})")
                        if r and r.status in (404, 410):
                            skip[pid] = stamp
                            items.pop(pid, None)
                            continue
                        try:
                            await page.wait_for_function(
                                "() => { const h = document.querySelector('h1');"
                                " return h && document.body.innerText.includes('€'); }", timeout=6000)
                        except Exception:  # noqa: BLE001  sem preço
                            pass
                        body = await page.content()
                    except Refused:
                        raise
                    except Exception as e:  # noqa: BLE001
                        print("produto falhou:", urls[pid], str(e)[:100], flush=True)
                        continue
                    d, top = parse_product(body)
                    if top and top.lower() not in TOPS:
                        skip[pid] = stamp                  # Specialbuys e outros fora do mercado
                        items.pop(pid, None)
                        row = 0
                    elif d and top:
                        put(urls[pid], d)
                        n_one += 1
                        row = 0
                    else:
                        failed.append(pid)
                        row += 1
                        if not sample:
                            x = Text()
                            x.feed(body)
                            k = x.title or 0
                            sample = " | ".join(x.out[max(0, k - 5):k + 12])[:400]
                        if row >= 20:
                            failed = failed[:-20]
                            extra = "20 páginas de produto seguidas sem leitura; o formato pode ter mudado"
                            break
                for pid in failed:
                    skip[pid] = stamp
                missing = sum(1 for i in urls if i not in items and i not in skip)
            except Refused as e:
                extra = str(e)
            for pid in [i for i, x in items.items() if age(x["d"]) > DROP_DAYS]:
                del items[pid]
        except Refused as e:
            note = str(e)
        finally:
            await browser.close()

    data = {"generated": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
            "note": note or extra, "missing": missing, "count": len(items)}
    rows = sorted(items.values(), key=lambda x: (x.get("k", ""), x["n"]))
    with open(a.out, "w", encoding="utf-8") as f:
        f.write(json.dumps(data, ensure_ascii=False)[:-1] + ', "items": [\n')
        f.write(",\n".join(json.dumps(x, ensure_ascii=False, separators=(",", ":")) for x in rows))
        f.write('\n], "skip": ' + json.dumps(dict(sorted(skip.items())), separators=(",", ":")) + "}\n")
    pics = sum(1 for x in items.values() if x.get("i"))
    print(f"Total {len(items)} produtos, {pics} com foto. Hoje: {n_cat} preços em {pages} categorias e "
          f"{n_one} um a um. Faltam {'?' if missing is None else missing}. {note or extra}")
    if sample:
        print("Exemplo que não deu para ler:", sample)
    if note or not n_cat:
        sys.exit("Coleta incompleta: " + (note or "nenhum preço lido"))


if __name__ == "__main__":
    asyncio.run(main())
