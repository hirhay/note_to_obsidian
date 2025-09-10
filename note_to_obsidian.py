#!/usr/bin/env python3
"""
note_to_obsidian.py

公開された note.com のクリエイターページから記事を取得し、
Obsidian Vault に Markdown（YAMLフロントマター付き）として保存します。

【主な仕様】
- RSSが見つかればRSSで新着URLを取得、本文は個別記事HTMLから抽出
- RSSが見つからない場合は、クリエイターページをクロールして記事一覧を収集
- 画像や添付をダウンロードして相対パスに書き換え
- state.json に取得済み・更新検知のメタデータを保持（インクリメンタル同期）
- リクエスト間隔のスロットリング、指数バックオフの簡易リトライ

【インストール（例）】
    pip install requests beautifulsoup4 markdownify python-slugify python-dateutil pyyaml tqdm

【使い方（例）】
    python note_to_obsidian.py \
        --user note_ID \
        --vault "/path/to/ObsidianVault" \
        --category-dir "NotesFromNote" \
        --interval 0.7

【ファイル構成（出力例）】
<VAULT>/
  NotesFromNote/
    _assets/
      <note_id>/
        img_001.jpg
        file_001.pdf
    2025/
      2025-09-01_タイトル短縮.md
  .note_sync/
    state.json

注意：サイト構造変更や利用規約により動作が変わる可能性があります。
"""

import argparse
import contextlib
import dataclasses
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time
import unicodedata

from bs4 import BeautifulSoup, Tag
from dateutil import parser as dtparser
from markdownify import markdownify as to_markdown
import requests
from slugify import slugify
from tqdm import tqdm
import yaml

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
HEADERS = {"User-Agent": USER_AGENT}
BASE = "https://note.com"

# -------------------------------
# データ構造
# -------------------------------


@dataclasses.dataclass
class Article:
    """note記事1件分のメタ情報と本文を保持するデータ構造。"""

    url: str
    note_id: str
    title: str
    author: str | None
    published_at: str | None  # ISO8601
    tags: list[str]
    html: str
    cover_image_url: str | None


# -------------------------------
# ユーティリティ
# -------------------------------


def sleep_with_interval(interval_sec: float) -> None:
    """指定秒数だけスリープする（0以下は何もしない）。"""
    if interval_sec > 0:
        time.sleep(interval_sec)


def request_get(url: str, *, timeout: int = 20, max_retries: int = 3, interval: float = 0.7) -> requests.Response:
    """GETを指数バックオフ付きで実行する。

    Args:
        url: 取得先URL
        timeout: タイムアウト秒
        max_retries: 最大リトライ回数
        interval: リクエスト間隔（秒）
    """
    last_exc: Exception | None = None
    for i in range(max_retries):
        try:
            resp = requests.get(url, headers=HEADERS, timeout=timeout)
            if resp.status_code == 200:
                sleep_with_interval(interval)
                return resp
            # 429/5xxはリトライ対象
            if resp.status_code in (429, 500, 502, 503, 504):
                raise requests.HTTPError(f"HTTP {resp.status_code}")
            # その他は即時エラー
            resp.raise_for_status()
        except Exception as e:
            last_exc = e
            backoff = interval * (2**i)
            time.sleep(backoff)
    assert last_exc is not None
    raise last_exc


def ensure_dir(path: Path) -> None:
    """ディレクトリ`path`を親ごと作成する（既存なら何もしない）。"""
    path.mkdir(parents=True, exist_ok=True)


def load_cleanup_rules(path: Path | None) -> dict | None:
    """YAML/TOML の外部ルールを読み込む。存在しなければ None。

    例 (YAML):
        banned_tail:
          - ダウンロード
          - copy
        banned_tail_regex:
          - "^\\s*</[^>]+>\\s*$"
        remove_lines_contains:
          - "Powered by RSS"
    """
    result: dict | None = None
    if not path:
        return result
    p = path.expanduser()
    if not p.exists():
        # try sample file: <name>.example<suffix>
        sample = p.with_name(f"{p.stem}.example{p.suffix}")
        if sample.exists():
            p = sample
        else:
            return result
    try:
        suffix = p.suffix.lower()
        if suffix in {".yaml", ".yml"}:
            with open(p, encoding="utf-8") as f:
                data = yaml.safe_load(f)
                if isinstance(data, dict):
                    result = data
        elif suffix == ".toml":
            try:
                import tomllib  # py311+
            except Exception:
                return result
            with open(p, "rb") as f:
                data = tomllib.load(f)
                if isinstance(data, dict):
                    result = data
    except Exception:
        return result
    return result


# -------------------------------
# RSS / 一覧 収集
# -------------------------------


def discover_rss_url(user: str) -> str | None:
    """クリエイターホームからRSSリンクを探す。見つからなければNone。

    noteは <link rel="alternate" type="application/rss+xml" ...> を露出することが多い。
    """
    home = f"{BASE}/{user}"
    try:
        r = request_get(home)
    except Exception:
        return None
    soup = BeautifulSoup(r.text, "html.parser")
    link = soup.find("link", attrs={"rel": ["alternate"], "type": "application/rss+xml"})
    if link and link.get("href"):
        href = link["href"]
        # 絶対URLで返るはずだが保険
        if href.startswith("http"):
            return href
        return f"{BASE}{href}"
    return None


def fetch_rss_entries(rss_url: str) -> list[str]:
    """RSSをパースして記事URLのリストを返す（新しい順）。"""
    try:
        import feedparser  # 遅延インポート
    except ImportError as e:  # pragma: no cover
        raise SystemExit("feedparser が必要です: pip install feedparser") from e

    resp = request_get(rss_url)
    d = feedparser.parse(resp.text)
    urls: list[str] = []
    for e in d.entries:
        link = getattr(e, "link", None)
        if link and isinstance(link, str) and "/n/" in link:
            urls.append(link)
    # 重複削除
    return list(dict.fromkeys(urls))


def crawl_article_urls_from_home(user: str, max_pages: int = 20) -> list[str]:
    """クリエイタートップの「記事一覧」をページングしてURLを集める。
    - /<user>/n/n<hex> のリンクを、クエリやフラグメントが付いていても拾う
    - inline script（window.__NUXT__ 等）内からも記事URLを抽出
    - 取得URLは /<user>/n/n<hex> の正規形に正規化
    """
    urls: list[str] = []
    seen: set[str] = set()
    for page in range(1, max_pages + 1):
        url = f"{BASE}/{user}?page={page}"
        resp = request_get(url)
        soup = BeautifulSoup(resp.text, "html.parser")

        # 1) 通常のリンクから抽出
        for a in soup.select("a[href]"):
            href = a.get("href", "")
            m = re.search(r"/n/n([0-9a-f]+)", href, re.I)
            if not m:
                continue
            nid = m.group(1).lower()
            canon = f"{BASE}/{user}/n/n{nid}"
            if canon not in seen:
                seen.add(canon)
                urls.append(canon)

        # 2) inline script からも抽出（エスケープ解除して検索）
        for sc in soup.find_all("script"):
            if sc.get("src"):
                continue
            txt = sc.string or sc.get_text() or ""
            if not txt:
                continue
            with contextlib.suppress(Exception):
                txt = bytes(txt, "utf-8").decode("unicode_escape")
            txt = txt.replace("\\/", "/")
            txt = txt.replace("\\u002F", "/")
            # /<user>/n/n<hex> または /n/n<hex> を拾う
            for m in re.finditer(rf"/(?:{re.escape(user)}/)?n/n([0-9a-f]+)", txt, flags=re.I):
                nid = m.group(1).lower()
                canon = f"{BASE}/{user}/n/n{nid}"
                if canon not in seen:
                    seen.add(canon)
                    urls.append(canon)

    return urls


def fetch_article_urls_via_api(user: str, max_pages: int = 0, interval: float = 0.7) -> list[str]:
    """note公式の公開APIを使って記事URLを列挙する。

    API: https://note.com/api/v2/creators/<user>/contents?kind=note&page=<n>

    - hasNext/nextPage を見てページングする
    - key = "n<hex>" なので /<user>/n/<key> を正規形とする
    - `max_pages` が 0 の場合は無制限
    """
    urls: list[str] = []
    seen: set[str] = set()

    page = 1
    while True:
        api = f"{BASE}/api/v2/creators/{user}/contents?kind=note&page={page}"
        try:
            r = request_get(api, interval=interval)
        except Exception:
            break
        data = None
        with contextlib.suppress(Exception):
            data = r.json()
        if not isinstance(data, dict):
            break
        d = data.get("data") or {}
        contents = d.get("contents") or d.get("notes") or []

        # 収集
        for c in contents:
            key = (c.get("key") or "").strip()
            if not key:
                note = c.get("note") or {}
                key = (note.get("key") or "").strip()
            if not key:
                # noteUrl から抽出（保険）
                note_url = (c.get("note", {}).get("noteUrl") or c.get("noteUrl") or "").strip()
                m = re.search(r"/n/(n[0-9a-f]+)", note_url, re.I)
                if m:
                    key = m.group(1)
            if not key:
                continue
            canon = f"{BASE}/{user}/n/{key}"
            if canon not in seen:
                seen.add(canon)
                urls.append(canon)

        # ページングの判定を堅牢化：hasNext/nextPage が無くても contents が空になったら終了
        if max_pages and page >= max_pages:
            break
        has_next = bool(d.get("hasNext") if isinstance(d.get("hasNext"), bool | int) else False)
        next_page = d.get("nextPage")
        if not contents:
            break
        if has_next and isinstance(next_page, int) and next_page > page:
            page = next_page
        else:
            page += 1

    return urls


# -------------------------------
# 記事パース
# -------------------------------


def extract_note_id(url: str) -> str:
    """URL末尾の`/.../n/n<hex>`から記事IDを抽出し、無ければURLのSHA1先頭12桁を返す。"""
    # 例: https://note.com/<user>/n/n0123456789ab → 0123456789ab
    m = re.search(r"/n/n([0-9a-f]+)$", url)
    if not m:
        # /n/<id> でなければハッシュで代替
        return hashlib.sha1(url.encode()).hexdigest()[:12]
    return m.group(1)


def parse_article(url: str) -> Article:
    """記事ページを取得して、タイトル/著者/公開日時/タグ/本文などを抽出する。"""
    resp = request_get(url)
    soup = BeautifulSoup(resp.text, "html.parser")

    # タイトル
    title = None
    og_title = soup.find("meta", property="og:title")
    if og_title and og_title.get("content"):
        title = og_title["content"].strip()
    if not title:
        h1 = soup.find(["h1", "h2"])  # 念のため
        title = h1.get_text(strip=True) if h1 else "Untitled"

    # 著者
    author = None
    meta_author = soup.find("meta", attrs={"name": "author"})
    if meta_author and meta_author.get("content"):
        author = meta_author["content"].strip()

    # 公開日時（ISO8601想定のメタ、またはtimeタグ）
    published_iso = None
    for cand in [
        ("meta", {"property": "article:published_time"}),
        ("meta", {"name": "pubdate"}),
    ]:
        tag = soup.find(cand[0], attrs=cand[1])
        if tag and tag.get("content"):
            try:
                published_iso = dtparser.parse(tag["content"]).astimezone().isoformat()
                break
            except Exception:
                pass
    if not published_iso:
        t = soup.find("time")
        if t and (t.get("datetime") or t.text):
            text = t.get("datetime") or t.text
            try:
                published_iso = dtparser.parse(text).astimezone().isoformat()
            except Exception:
                published_iso = None

    # タグ（ページ末尾のハッシュタグ群を想定）
    tags: list[str] = []
    for a in soup.select("a[href*='/hashtag/'], a[rel='tag']"):
        tag_text = a.get_text(strip=True)
        if tag_text:
            tag_text = tag_text.lstrip("#")
            tags.append(tag_text)
    tags = list(dict.fromkeys(tags))

    # カバー画像
    cover_image_url = None
    og_img = soup.find("meta", property="og:image")
    if og_img and og_img.get("content"):
        cover_image_url = og_img["content"].strip()

    # 本文の抽出（だいたい article 要素や content 本体のdiv）
    article_container = None
    for sel in [
        "article",
        "div#content",
        "div[class*='article'], div[class*='Article'], div[class*='note']",
        "main",
    ]:
        article_container = soup.select_one(sel)
        if article_container:
            break
    html = str(article_container) if article_container else resp.text

    return Article(
        url=url,
        note_id=extract_note_id(url),
        title=title,
        author=author,
        published_at=published_iso,
        tags=tags,
        html=html,
        cover_image_url=cover_image_url,
    )


# -------------------------------
# 画像・添付のダウンロードと書き換え
# -------------------------------


def download_asset(url: str, out_path: Path, interval: float) -> Path | None:
    """`url`のコンテンツをダウンロードして`out_path`に保存する。成功時はPathを返す。"""
    try:
        r = request_get(url, interval=interval)
    except Exception:
        return None
    ensure_dir(out_path.parent)
    with open(out_path, "wb") as f:
        f.write(r.content)
    return out_path


def rewrite_and_download_assets(html: str, assets_dir: Path, interval: float) -> tuple[str, list[Path]]:
    """
    HTML内の画像/添付をローカル保存し、src/hrefを書き換える。
    - 画像近傍のキャプション文字列を抽出して、画像ファイル名に含める
      例: img_001_ボタンの例.png  （禁則文字は中点に、長さは20文字程度でクリップ）
    - 抽出したキャプション行は本文から削除
    - data:image は削除
    """

    def sanitize_snippet(s: str, max_len: int = 20) -> str:
        s = unicodedata.normalize("NFKC", s)
        s = re.sub(r"\s+", " ", s).strip()
        s = re.sub(r'[\\/:*?"<>|]', "・", s)
        return s[:max_len]

    soup = BeautifulSoup(html, "html.parser")
    saved_paths: list[Path] = []

    # 画像
    img_idx = 1
    for img in list(soup.find_all("img")):
        src = img.get("src")
        if not src or src.startswith("data:"):
            img.decompose()
            continue

        # キャプション探索：次の見出し/画像までの間の figcaption / p
        caption = None
        steps = 0
        for el in img.next_elements:
            if el is img:
                continue
            if isinstance(el, Tag) and el.name in ("img", "h1", "h2", "h3", "h4", "h5", "h6"):
                break
            if isinstance(el, Tag) and el.name in ("figcaption", "p"):
                t = el.get_text(strip=True)
                if t:
                    caption = t
                    el.decompose()  # 本文からは消す
                    break
            steps += 1
            if steps > 30:
                break

        ext = os.path.splitext(src.split("?")[0])[1] or ".jpg"
        snippet = "_" + sanitize_snippet(caption) if caption else ""
        filename = f"img_{img_idx:03d}{snippet}{ext}"
        img_idx += 1

        out_path = assets_dir / filename
        p = download_asset(src, out_path, interval)
        if p:
            saved_paths.append(p)
            img["src"] = str(Path(".") / p.relative_to(assets_dir.parent.parent))

    # 添付（PDF等）
    file_idx = 1
    for a in soup.find_all("a"):
        href = a.get("href")
        if not href or not re.search(r"\.(pdf|zip|docx?|pptx?|xlsx?)($|\?)", href, re.I):
            continue
        ext = os.path.splitext(href.split("?")[0])[1]
        filename = f"file_{file_idx:03d}{ext}"
        file_idx += 1
        out_path = assets_dir / filename
        p = download_asset(href, out_path, interval)
        if p:
            saved_paths.append(p)
            a["href"] = str(Path(".") / p.relative_to(assets_dir.parent.parent))

    return str(soup), saved_paths


# -------------------------------
# HTML → Markdown & Front Matter
# -------------------------------


def clean_html_before_markdown(html: str) -> str:
    """記事本文から不要なセクションを削除し、画像前後に改行を追加、目次を箇条書きに整形。"""
    soup = BeautifulSoup(html, "html.parser")

    # 不要なテキストを含む要素を削除
    unwanted_phrases = [
        "いいなと思ったら応援しよう！",
        "チップで応援する",
    ]
    for phrase in unwanted_phrases:
        for tag in soup.find_all(string=lambda text, phrase=phrase: text and phrase in text):
            parent = tag.parent
            if parent:
                parent.decompose()

    # note独自の目次画像を削除し、代わりにリンクテキストを抽出
    for img in soup.find_all("img"):
        if img.get("src", "").startswith("data:image/svg+xml"):
            li = img.find_parent("li")
            if li:
                text = li.get_text(" ", strip=True)
                href = li.find("a").get("href") if li.find("a") else None
                if href and text:
                    # ページ内リンクに変換 (#以下は見出しIDをslugify)
                    anchor = slugify(text)
                    li.clear()
                    new_a = soup.new_tag("a", href=f"#{anchor}")
                    new_a.string = text
                    li.append(new_a)
            else:
                img.decompose()

    # YouTube iframe を画像記法で埋め込み扱いに変換（![](https://www.youtube.com/watch?v=...））
    for iframe in soup.find_all("iframe"):
        src = iframe.get("src", "")
        if not src:
            continue
        lower = src.lower()
        if any(host in lower for host in ("youtube.com", "youtube-nocookie.com", "youtu.be")):
            vid = None
            # /embed/<id>
            m = re.search(r"/embed/([A-Za-z0-9_-]{6,})", src)
            if m:
                vid = m.group(1)
            # watch?v=<id>
            if not vid:
                m = re.search(r"[?&]v=([A-Za-z0-9_-]{6,})", src)
                if m:
                    vid = m.group(1)
            watch_url = f"https://www.youtube.com/watch?v={vid}" if vid else src
            # 画像タグにして markdownify → ![](URL) へ変換させる
            new_img = soup.new_tag("img", src=watch_url)
            iframe.replace_with(new_img)
        else:
            # 汎用iframeは裸URLの段落に変換してリンクを失わないようにする
            p = soup.new_tag("p")
            p.string = src
            iframe.replace_with(p)

    # YouTube への空ラベルリンク <a href="...youtube..."> を画像記法に変換
    for a in list(soup.find_all("a")):
        href = a.get("href")
        if not href:
            continue
        text = a.get_text(strip=True)
        lower = href.lower()
        if text:
            continue
        if any(host in lower for host in ("youtube.com", "youtube-nocookie.com", "youtu.be")):
            vid = None
            m = re.search(r"/embed/([A-Za-z0-9_-]{6,})", href)
            if m:
                vid = m.group(1)
            if not vid:
                m = re.search(r"[?&]v=([A-Za-z0-9_-]{6,})", href)
                if m:
                    vid = m.group(1)
            if not vid:
                m = re.search(r"youtu\.be/([A-Za-z0-9_-]{6,})", href)
                if m:
                    vid = m.group(1)
            watch_url = f"https://www.youtube.com/watch?v={vid}" if vid else href
            new_img = soup.new_tag("img", src=watch_url)
            a.replace_with(new_img)

    # 埋め込みリンク（中身が画像やdiv等でテキストが空の<a>）にテキストを補う
    # 例: <a href="..."><img .../></a> → <a href="...">(alt もしくは URL)</a>
    for a in soup.find_all("a"):
        href = a.get("href")
        if not href:
            continue
        text = a.get_text(strip=True)
        if text:
            continue
        img = a.find("img")
        alt = (img.get("alt") if img else None) or a.get("title")
        label = (alt or href).strip()
        a.clear()
        a.append(label)

    # 画像の前後に改行用 <p> を挿入（リンク内の画像は壊れるので除外）
    for img in soup.find_all("img"):
        if img.find_parent("a"):
            continue
        br_before = soup.new_tag("p")
        br_before.string = "\n"
        img.insert_before(br_before)
        br_after = soup.new_tag("p")
        br_after.string = "\n"
        img.insert_after(br_after)

    return str(soup)


def build_toc_from_markdown(md_text: str, min_level: int = 2, max_level: int = 3) -> str:
    """見出しから箇条書きTOC（Obsidian [[#...]]）を生成。不要見出しは除外。"""
    banned = {"いいなと思ったら応援しよう！", "チップで応援する", "ダウンロード", "copy"}

    lines = []
    for line in md_text.splitlines():
        m = re.match(r"^(#{1,6})\s+(.+?)\s*$", line)
        if not m:
            continue
        level, title = len(m.group(1)), m.group(2)
        if level < min_level or level > max_level or title in banned:
            continue
        indent = "  " * (level - min_level)
        lines.append(f"{indent}- [[#{title}]]")
    return "\n".join(lines) + ("\n" if lines else "")


def build_front_matter(a: Article, assets_dir: Path, fetched_at: datetime) -> str:
    """Article情報からYAMLフロントマター（文字列）を生成して返す。"""
    fm = {
        "title": a.title,
        "author": a.author,
        "note_user": None,  # 実行時に埋める
        "note_id": a.note_id,
        "url": a.url,
        "published_at": a.published_at,
        "fetched_at": fetched_at.astimezone().isoformat(),
        "tags": a.tags,
        "cover_image": str(assets_dir / "cover"),  # 実際の拡張子は後で補正
        "assets_dir": str(assets_dir),
        "magazines": [],
        "license": None,
    }
    return "---\n" + yaml.safe_dump(fm, allow_unicode=True, sort_keys=False).strip() + "\n---\n\n"


# -------------------------------
# ファイル名、ディレクトリ
# -------------------------------


def year_dir(vault_root: Path, category_dir: str, published_at: str | None) -> Path:
    """公開年（なければ現在年）のディレクトリを作成して返す。"""
    year = None
    if published_at:
        with contextlib.suppress(Exception):
            year = dtparser.parse(published_at).year
    if not year:
        year = datetime.now().year
    p = vault_root / category_dir / f"{year}"
    ensure_dir(p)
    return p


def build_filename(a: Article, date_format: str = "%Y-%m-%d", max_title_len: int = 80) -> str:
    """`<日付>_<タイトル>.md` 形式の安全なファイル名を生成して返す。"""
    dt_label = "unknown-date"
    if a.published_at:
        with contextlib.suppress(Exception):
            dt_label = dtparser.parse(a.published_at).strftime(date_format)

    # 「｜」より前だけを採用。日本語は残す
    base_title = (a.title or "").split("｜")[0].strip() or "untitled"

    # Windows等で禁止の記号だけ無害化
    name = unicodedata.normalize("NFKC", base_title)
    name = re.sub(r'[\\/:*?"<>|]', "・", name).strip().rstrip(". ")
    name = name[:max_title_len]

    return f"{dt_label}_{name}.md"


def html_to_markdown(
    html: str,
    *,
    user: str | None = None,
    author: str | None = None,
    cleanup_rules: dict | None = None,
) -> str:
    """HTMLを前処理→markdownify→後処理して、最終的なMarkdownを返す。"""
    cleaned_html = clean_html_before_markdown(html)
    md_text = to_markdown(
        cleaned_html,
        heading_style="ATX",
        convert=[
            "p",
            "br",  # 段落・改行を反映
            "b",
            "i",
            "em",
            "strong",
            "a",
            "img",
            "code",
            "pre",
            "blockquote",
            "ul",
            "ol",
            "li",
            "h1",
            "h2",
            "h3",
            "h4",
            "h5",
            "h6",
        ],
    )
    return postprocess_markdown(md_text, user=user, author=author, cleanup_rules=cleanup_rules)


def compute_content_hash(html: str) -> str:
    """文章本体に近い正規化Markdownでハッシュを算出して返す。

    手順:
    - `clean_html_before_markdown` を通す
    - `markdownify` でMarkdown化
    - 画像URLの「?」以降を除外（クエリ揺れ対策）
    - 余分な空白を正規化
    """
    cleaned = clean_html_before_markdown(html)
    md_text = to_markdown(
        cleaned,
        heading_style="ATX",
        convert=[
            "p",
            "br",
            "b",
            "i",
            "em",
            "strong",
            "a",
            "img",
            "code",
            "pre",
            "blockquote",
            "ul",
            "ol",
            "li",
            "h1",
            "h2",
            "h3",
            "h4",
            "h5",
            "h6",
        ],
    )
    md_text = re.sub(
        r"(!\[[^\]]*\]\()([^)]+?)(\))",
        lambda m: m.group(1) + m.group(2).split("?")[0] + m.group(3),
        md_text,
    )
    canon = re.sub(r"\s+", " ", md_text).strip()
    return hashlib.sha1(canon.encode("utf-8")).hexdigest()


def postprocess_markdown(
    md_text: str,
    *,
    user: str | None = None,
    author: str | None = None,
    cleanup_rules: dict | None = None,
) -> str:
    """
    - 著者/日付や data:image の残骸を除去
    - 末尾フッターの不要行（ダウンロード / copy / プロフィール文）を **末尾側だけ** 削除
    - 「いいなと思ったら応援しよう！」セクションを除去
    - 箇条書き内の余分な空行を圧縮
    - 画像の前後に空行を追加
    - blockquote + 次行タイトル を Obsidian Callout（[!reference]）へ
    """
    # 正規表現はモジュール先頭で読み込み済み

    # 不要行の除去＆応援セクション除去
    out, skip_donation = [], False
    for line in md_text.splitlines():
        if "data:image" in line:
            continue
        # 動的な著者＋ユーザーに基づくプロフィール行の除去
        if user and author and (f"/{user}" in line) and (author in line):
            continue
        # 追加の任意除外（部分一致）
        if (
            cleanup_rules
            and isinstance(cleanup_rules.get("remove_lines_contains"), list)
            and any(isinstance(s, str) and s and (s in line) for s in cleanup_rules["remove_lines_contains"])
        ):
            continue
        if re.search(r"\d{4}年\d{1,2}月\d{1,2}日", line):
            continue
        if re.match(r"^##\s*いいなと思ったら応援しよう！\s*$", line):
            skip_donation = True
            continue
        if skip_donation:
            if re.match(r"^##\s+", line):  # 次のH2で再開
                skip_donation = False
                out.append(line)
            continue
        out.append(line)

    # ② 末尾フッター除去（本文中は温存）
    # デフォルトの末尾除去語は外部ファイル由来（例: local_rules.yaml / local_rules.example.yaml）とし、
    # コード内では空にしておく（プロジェクト依存の文言を埋め込まない）。
    default_banned_tail = []
    default_banned_tail_re = [
        re.compile(r"^\s*[-*]\s*</[^>]+>\s*$"),  # 箇条書きで閉じタグ風の行: * </...>
        re.compile(r"^\s*</[^>]+>\s*$"),  # 単独の閉じタグ風の行: </...>
        re.compile(r"/rss>\s*$", re.I),  # 末尾が /rss>
    ]

    # 外部設定の適用（存在しなければ既定値）
    banned_tail: list[str] = default_banned_tail
    banned_tail_re: list[re.Pattern[str]] = default_banned_tail_re
    if cleanup_rules:
        if isinstance(cleanup_rules.get("banned_tail"), list):
            banned_tail = [str(x) for x in cleanup_rules["banned_tail"] if isinstance(x, str | int | float)]
        if isinstance(cleanup_rules.get("banned_tail_regex"), list):
            pats: list[re.Pattern[str]] = []
            for p in cleanup_rules["banned_tail_regex"]:
                if not isinstance(p, str) or not p:
                    continue
                with contextlib.suppress(Exception):
                    pats.append(re.compile(p))
            if pats:
                banned_tail_re = pats

    def _is_banned_tail(s: str) -> bool:
        t = (s or "").strip()
        if t in banned_tail or t.lower() == "copy":
            return True
        return any(p.search(t) for p in banned_tail_re)

    # ②-a タグ一覧の直前をクリーンアップ（* [#タグ] 形式）
    tag_pat = re.compile(r"^\s*[-*]\s*\[#.+?\]\(https?://note\.com/hashtag/[^)]+\)")
    tags_start = None
    for i, ln in enumerate(out):
        if tag_pat.match(ln):
            tags_start = i
            break
    if tags_start is not None:
        pre, post = out[:tags_start], out[tags_start:]
        while pre and (not pre[-1].strip() or _is_banned_tail(pre[-1])):
            pre.pop()
        out = pre + post

    # ②-b（保険）タグ一覧が無い/見つからない場合は、本当の末尾だけを削る
    while out and (not out[-1].strip() or _is_banned_tail(out[-1])):
        out.pop()

    text = "\n".join(out)

    # 箇条書き内の余分な空行を圧縮
    text = re.sub(r"(^\s*[-+*]\s.*)\n\s*\n(\s*[-+*]\s)", r"\1\n\2", text, flags=re.M)
    text = re.sub(r"(^\s*[-+*]\s.*)\n\s*\n(\s{2,}[-+*]\s)", r"\1\n\2", text, flags=re.M)

    # 画像の前後に空行（リンク [![...]](...) の内側画像は壊れるので除外）
    text = re.sub(r"(?<!\n)(?<!\[)\n?(!\[[^\]]*\]\([^)]+\))", r"\n\n\1", text)  # 前
    text = re.sub(r"(!\[[^\]]*\]\([^)]+\))(?!\n{2,})(?!\]\()", r"\1\n\n", text)  # 後

    # 単独行のオートリンク <https://...> を裸URLに（プラグインが検出しやすい）
    lines2: list[str] = []
    for ln in text.splitlines():
        m = re.fullmatch(r"\s*<((?:https?|ftp)://[^>]+)>\s*", ln)
        if m:
            lines2.append(m.group(1))
        else:
            lines2.append(ln)
    text = "\n".join(lines2)

    # blockquote + タイトル行 → callout
    lines = text.splitlines()
    i, new_lines = 0, []
    while i < len(lines):
        if lines[i].startswith(">"):
            start = i
            j = i
            while j < len(lines) and lines[j].startswith(">"):
                j += 1
            k = j
            if k < len(lines) and not lines[k].strip():
                k += 1
            title = None
            if k < len(lines):
                t = lines[k].strip()
                if t and not t.startswith((">", "#", "- ", "* ", "+ ")):
                    title = t
            if title:
                new_lines.append("> [!reference] " + title)
                new_lines.extend(lines[start:j])  # 引用本文
                i = k + 1
                continue
            else:
                new_lines.extend(lines[start:j])
                i = j
                continue
        else:
            new_lines.append(lines[i])
            i += 1
    return "\n".join(new_lines)


# -------------------------------
# state.json（インクリメンタル同期）
# -------------------------------


def load_state(state_path: Path) -> dict[str, dict[str, str]]:
    """`state.json`から状態を読み込んで返す（存在しない/壊れている場合は空辞書）。"""
    if not state_path.exists():
        return {}
    try:
        with open(state_path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(state_path: Path, state: dict[str, dict[str, str]]) -> None:
    """状態辞書を`state.json`へUTF-8で保存する（インデント2）。"""
    ensure_dir(state_path.parent)
    with open(state_path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


# -------------------------------
# メイン処理
# -------------------------------


def process_article(
    a: Article,
    *,
    user: str,
    vault_root: Path,
    category_dir: str,
    state: dict[str, dict[str, str]],
    interval: float,
    cleanup_rules: dict | None = None,
) -> Path | None:
    """記事1本を処理してMarkdownを出力し、`state`を更新して保存先Pathを返す。"""
    category_root = vault_root / category_dir
    ensure_dir(category_root)

    assets_dir = category_root / "_assets" / a.note_id
    ensure_dir(assets_dir)

    # HTML内の画像/添付を保存してパスを書き換え
    rewritten_html, _saved = rewrite_and_download_assets(a.html, assets_dir, interval)

    # カバー画像の保存（あれば）
    cover_rel = None
    if a.cover_image_url:
        ext = os.path.splitext(a.cover_image_url.split("?")[0])[1] or ".jpg"
        cover_path = assets_dir / f"cover{ext}"
        p = download_asset(a.cover_image_url, cover_path, interval)
        if p:
            cover_rel = str(p)

    # Markdown化
    md_body = html_to_markdown(rewritten_html, user=user, author=a.author, cleanup_rules=cleanup_rules)

    # 目次生成（H2/H3を対象）
    toc = build_toc_from_markdown(md_body, min_level=2, max_level=3)
    if toc:
        md_body = "## 目次\n\n" + toc + "\n" + md_body

    # Front Matter
    fetched_at = datetime.now().astimezone()
    fm_yaml = build_front_matter(a, assets_dir, fetched_at)
    # front matter中の cover_image の拡張子補正
    if cover_rel:
        fm_yaml = re.sub(r"(cover_image:\s*)\S+", rf"\1{cover_rel}", fm_yaml)
    # note_userを埋める
    fm_yaml = re.sub(r"note_user:\s*null", f'note_user: "{user}"', fm_yaml)

    # 出力先
    target_dir = year_dir(vault_root, category_dir, a.published_at)
    filename = build_filename(a)
    out_path = target_dir / filename

    # 書き込み
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(fm_yaml)
        f.write(md_body)

    # state更新
    state[a.note_id] = {
        "url": a.url,
        "title": a.title,
        "published_at": a.published_at or "",
        "saved_path": str(out_path),
        "fetched_at": fetched_at.isoformat(),
        "hash": compute_content_hash(a.html),
    }

    return out_path


def main() -> int:
    """CLIエントリポイント。URL収集→新規/更新判定→保存→state更新まで実行する。"""
    parser = argparse.ArgumentParser(description="note.com → Obsidian Markdown 同期ツール")
    parser.add_argument("--user", required=True, help="note のユーザーID（例: note_ID）")
    parser.add_argument("--vault", required=True, help="Obsidian Vault のルートディレクトリ")
    parser.add_argument("--category-dir", default="NotesFromNote", help="Vault内の保存先フォルダ名")
    parser.add_argument("--interval", type=float, default=0.7, help="リクエスト間隔（秒）")
    parser.add_argument("--max-pages", type=int, default=20, help="RSS未発見時の一覧クロール最大ページ数")
    parser.add_argument("--limit", type=int, default=0, help="処理する記事数の上限（0で制限なし）")
    parser.add_argument("--state-dir", default=".note_sync", help="state.json を保存する相対ディレクトリ（Vault直下）")
    parser.add_argument(
        "--config",
        default="local_rules.yaml",
        help="不要行・末尾除去の外部ルール（YAML/TOML）。存在しない場合は既定を使用",
    )
    parser.add_argument("--force", action="store_true", help="既存記事も再取得して上書きする")
    parser.add_argument("--debug", action="store_true", help="収集件数やURLの内訳を表示する")
    args = parser.parse_args()

    user = args.user.strip().lstrip("@")
    vault_root = Path(args.vault).expanduser().resolve()
    category_dir = args.category_dir
    interval = args.interval
    max_pages = args.max_pages
    limit = args.limit

    # state.json
    state_root = vault_root / args.state_dir
    ensure_dir(state_root)
    state_path = state_root / "state.json"
    state = load_state(state_path)

    # cleanup rules
    cleanup_rules = load_cleanup_rules(Path(args.config))

    # 記事URLリスト（RSS + 一覧の両取り → 重複除去）
    urls_rss: list[str] = []
    urls_api: list[str] = []
    urls_list: list[str] = []

    rss_url = discover_rss_url(user)
    if rss_url:
        try:
            urls_rss = fetch_rss_entries(rss_url)
        except Exception as e:
            if args.debug:
                print(f"[DEBUG] RSS fetch error: {e}")
            urls_rss = []

    # APIでの全件取得を優先
    try:
        urls_api = fetch_article_urls_via_api(user, max_pages=(max_pages if max_pages > 0 else 0), interval=interval)
    except Exception as e:
        if args.debug:
            print(f"[DEBUG] API crawl error: {e}")
        urls_api = []

    # HTML一覧のフォールバック（保険）
    try:
        urls_list = crawl_article_urls_from_home(user, max_pages=max_pages)
    except Exception as e:
        if args.debug:
            print(f"[DEBUG] List crawl error: {e}")
        urls_list = []

    # RSS（新着順）を優先、その後に一覧のURLを追加しつつ重複除去
    merged: list[str] = list(dict.fromkeys(urls_rss + urls_api + urls_list))
    urls: list[str] = merged[:limit] if (limit and limit > 0) else merged

    if args.debug:
        print(f"[DEBUG] rss_url: {rss_url}")
        print(
            f"[DEBUG] Counts - RSS: {len(urls_rss)}, API: {len(urls_api)}, List: {len(urls_list)}, Merged: {len(urls)}"
        )
        sample = urls[:10]
        for i, u in enumerate(sample, 1):
            print(f"[DEBUG] URL[{i}]: {u}")

    if not urls:
        print("記事URLが見つかりませんでした。ユーザーIDをご確認ください。", file=sys.stderr)
        return 1

    # 既存記事のスキップ制御
    targets: list[str] = []
    for u in urls:
        nid = extract_note_id(u)
        if args.force or nid not in state:
            targets.append(u)
        else:
            # 更新検知: ひとまずHTMLのハッシュ比較を採用（簡易）。
            # 実際はIf-Modified-Since等で最適化した方が良い。
            try:
                a = parse_article(u)
                new_hash = compute_content_hash(a.html)
                if state.get(nid, {}).get("hash") != new_hash:
                    targets.append(u)
            except Exception:
                # 取得失敗時は既存を尊重してスキップ
                pass

    if not targets:
        print("新規/更新の記事はありません。")
        return 0

    # 進捗表示
    for url in tqdm(targets, desc="Fetching articles"):
        try:
            a = parse_article(url)
            out = process_article(
                a,
                user=user,
                vault_root=vault_root,
                category_dir=category_dir,
                state=state,
                interval=interval,
                cleanup_rules=cleanup_rules,
            )
            if out:
                print(f"Saved: {out}")
        except Exception as e:
            print(f"Error: {url} -> {e}", file=sys.stderr)

    save_state(state_path, state)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
