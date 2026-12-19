#!/usr/bin/env python3
"""GoogleアラートのRSS(Atom)を集めて、重複を除き、news.json を作る。標準ライブラリのみ。"""
import json, os, re, sys, html, unicodedata, urllib.request, urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from difflib import SequenceMatcher

NS = {"a": "http://www.w3.org/2005/Atom"}
# 有料(会員限定)になりやすいドメイン。必要に応じて足す。
PAYWALL = ["nikkei.com", "asahi.com", "mainichi.jp", "yomiuri.co.jp", "toyokeizai.net",
           "diamond.jp", "bloomberg.co.jp", "wsj.com", "ft.com", "nytimes.com", "newspicks.com"]
KEEP_DAYS = 14


def load_feeds():
    raw = os.environ.get("FEEDS_JSON")  # GitHubのSecretから渡せる(URLを公開しないため)
    if raw:
        return json.loads(raw)
    with open("feeds.json", encoding="utf-8") as f:
        return json.load(f)


def load_categories():
    """categories.json: {"アラート名": "カテゴリー"} か {"アラート名": {"category":..,"label":..}}"""
    try:
        with open("categories.json", encoding="utf-8") as f:
            return {" ".join(k.split()): v for k, v in json.load(f).items()}
    except FileNotFoundError:
        return {}


def read(url):
    if url.startswith(("http://", "https://")):
        req = urllib.request.Request(url, headers={"User-Agent": "news-reader/1.0"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.read()
    with open(url, "rb") as f:  # ローカルファイル(テスト用)
        return f.read()


def clean(s):
    s = html.unescape(re.sub(r"<[^>]+>", "", s or ""))
    return re.sub(r"\s+", " ", s).strip()


def real_url(link):
    # GoogleのリダイレクトURLから本当の記事URLを取り出す
    q = urllib.parse.parse_qs(urllib.parse.urlparse(link).query)
    return q["url"][0] if "url" in q else link


def norm_title(t):
    t = re.sub(r"\s[-－|｜]\s[^-－|｜]{1,30}$", "", t)  # 末尾の「 - 媒体名」を除く
    return re.sub(r"[\s　、。,.!！?？「」『』()（）\-－]", "", t).lower()


def grams(title):
    t = unicodedata.normalize("NFKC", title)
    t = re.sub(r"\s[-|｜]\s[^-|｜]{1,30}$", "", t)   # 末尾の「 - 媒体名」
    t = re.sub(r"[（(][^）)]{1,12}[）)]", "", t)         # （時事通信）など
    t = re.sub(r"[\s、。,.．!！?？「」『』()（）\-・：:｜|―]", "", t)
    return {t[k:k + 2] for k in range(len(t) - 1)}


def assign_groups(items, threshold=0.4):
    """見出しの2文字連続の重なりで、似た話題の記事に同じ group 番号を付ける(新しい順に代表と比較)。"""
    reps = []
    for it in items:  # items は新しい順
        g = grams(it["title"])
        best, score = None, 0.0
        for k, r in enumerate(reps):
            sc = len(g & r) / max(1, min(len(g), len(r)))
            if sc > score:
                best, score = k, sc
        if best is not None and score >= threshold:
            it["group"] = best
        else:
            reps.append(g)
            it["group"] = len(reps) - 1


def domain(u):
    return urllib.parse.urlparse(u).netloc.lower().removeprefix("www.")


def resolve(feed, cats):
    m = cats.get(" ".join(feed.get("name", "").split()), {})
    if isinstance(m, str):
        m = {"category": m}
    return {**feed, "category": feed.get("category") or m.get("category", "その他"),
            "name": m.get("label") or feed["name"]}


def parse(feed):
    root = ET.fromstring(read(feed["url"]))
    for e in root.findall("a:entry", NS):
        link = e.find("a:link", NS)
        url = real_url(link.get("href", "")) if link is not None else ""
        pub = (e.findtext("a:published", default="", namespaces=NS)
               or e.findtext("a:updated", default="", namespaces=NS))
        yield {
            "title": clean(e.findtext("a:title", default="", namespaces=NS)),
            "url": url,
            "snippet": clean(e.findtext("a:content", default="", namespaces=NS)),
            "published": pub,
            "source": domain(url),
            "topics": [feed["name"]],
            "categories": [feed.get("category", "その他")],
            "paywall": any(domain(url).endswith(d) for d in PAYWALL),
        }


def merge(items):
    out, by_url = [], {}
    for it in sorted(items, key=lambda x: x["published"], reverse=True):
        dup = by_url.get(it["url"])
        if not dup:
            nt = norm_title(it["title"])
            dup = next((o for o in out if o["_nt"] == nt or
                        SequenceMatcher(None, o["_nt"], nt).ratio() > 0.9), None)
        if dup:
            for key in ("topics", "categories"):
                dup.setdefault(key, [])
                for t in it.get(key, []):
                    if t not in dup[key]:
                        dup[key].append(t)
            if dup["paywall"] and not it["paywall"]:  # 無料で読める版があればそちらを主にする
                for k in ("url", "source", "paywall", "snippet"):
                    dup[k] = it[k]
            dup.setdefault("also", []).append(it["source"])
            continue
        it.setdefault("categories", ["その他"])  # 前回分に無い場合の既定値
        it["_nt"] = norm_title(it["title"])
        by_url[it["url"]] = it
        out.append(it)
    for o in out:
        o.pop("_nt", None)
    return out


def main():
    cats = load_categories()
    feeds = [resolve(f, cats) for f in load_feeds()]
    items, failed_names = [], []
    for f in feeds:
        try:
            items += list(parse(f))
        except Exception as ex:  # 1本失敗しても他は続ける
            failed_names.append(f["name"])
            print(f"skip {f.get('name')}: {ex}", file=sys.stderr)
    if len(failed_names) == len(feeds):  # 全部失敗したら赤くして気づけるようにする
        sys.exit("全てのフィードの取得に失敗しました。URLを確認してください")
    # 入れ替え方式: 取得できたフィードは最新分だけにする。
    # 取得に失敗したフィードの分だけ、前回の記事を残す(その日だけ空になるのを防ぐ)。
    try:
        with open("news.json", encoding="utf-8") as fh:
            old = json.load(fh)["items"]
        items += [i for i in old if i.get("topics") and all(t in failed_names for t in i["topics"])]
    except Exception:
        pass
    now = datetime.now(timezone.utc)
    items = [i for i in items if i["published"] and
             (now - datetime.fromisoformat(i["published"].replace("Z", "+00:00"))).days <= KEEP_DAYS]
    result = merge(items)
    result.sort(key=lambda x: x["published"], reverse=True)
    assign_groups(result)
    with open("news.json", "w", encoding="utf-8") as fh:
        json.dump({"updated": now.isoformat(), "items": result}, fh, ensure_ascii=False, indent=1)
    print(f"{len(result)} items")


if __name__ == "__main__":
    main()
