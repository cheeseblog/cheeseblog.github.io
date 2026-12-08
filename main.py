"""
main_v3.py - Rakuten affiliate blog auto-post (no Rakuten App ID needed)
=========================================================================
v2 からの変更点:
  * Rakuten Developers (webservice.rakuten.co.jp) が 2025-11頃から 503 で
    App ID / Access Key を取得できないため、楽天市場APIは使わない。
  * 代わりに楽天市場の公開検索ページを requests で取得して商品を選ぶ。
        https://search.rakuten.co.jp/search/mall/<keyword>/?s=6
    s=6 はレビュー件数順ソート。レビュー件数 = 売れ行きの代理指標。
  * 記事には必ず「リンク付き商品画像」と「楽天市場でチェック」リンクを入れる。
  * 楽天は requests (datacenter IP) を Akamai でブロックすることがある
    (43バイトの 'Reference #18...' ページが返る)。その場合は curl_cffi
    (impersonate='chrome') で取り直すフォールバックを入れた。
  * レビュー件数の下限は 3 件。s=6 でも最大 7 件しかないキーワードがあり、
    10 件では候補が 0 件になるため (2026-12-08 実測)。
    従来の投稿にはアフィリエイトリンクも画像も一切なかった。

アフィリエイトリンクについて (実リンクで検証済み 2026-12-08):
  リンクは https://hb.afl.rakuten.co.jp/ichiba/{AFFILIATE_ID}/?pc={item_url}&link_type=picttext&ut={UT_PARAM}
  というテンプレートで組み立てる。これはユーザーが affiliate.rakuten.co.jp で
  実際に生成したリンク付き画像の HTML と同じ形式 (ichiba/{id}/?pc=...&link_type=picttext&ut=...)。
  以前の形式は市場アイテムには誤りだったため修正した。
  画像は hbb.afl.rakuten.co.jp/hgb/... のインプレッション追跡URLではなく、
  検索結果のサムネイルURLを直接使い、クリック追跡は hb.afl /ichiba/ リンクで行う。
  hbb 画像URLには me_id (ショップ数値ID) が必要で、検索スクレイパーには無いため。
  RAKUTEN_AFFILIATE_ID が未設定の場合は素の商品URLを使い、
  報酬は発生しない旨の WARNING を出す。IDを捏造してはいけない。

必要な GitHub Secrets:
  GEMINI_API_KEY (必須)
  RAKUTEN_AFFILIATE_ID (任意だが、無いと報酬は発生しない)
  ※ RAKUTEN_APP_ID は不要。

依存: google-genai, requests, beautifulsoup4 (bs4 が無くても regex で動く)
"""
import datetime
import json
import math
import os
import random
import re
import time
import urllib.parse
from pathlib import Path

import requests
from google import genai
from google.genai import errors

try:
    from bs4 import BeautifulSoup
except ImportError:  # pragma: no cover
    BeautifulSoup = None

MODEL_NAME = "gemini-3.8-flash"
RAKUTEN_SEARCH_URL = "https://search.rakuten.co.jp/search/mall/{kw}/?s=6"
# UT_PARAM: picttext 128x128 用の base64 JSON レイアウト設定。
# ユーザーが affiliate.rakuten.co.jp で生成した実リンクから取得した値。
# 内容は page=item, type=picttext, size=128x128 などの表示設定のみで、
# アフィリエイトIDは含まない。
UT_PARAM = "eyJwYWdlIjoiaXRlbSIsInR5cGUiOiJwaWN0dGV4dCIsInNpemUiOiIxMjh4MTI4IiwibmFtIjoxLCJuYW1wIjoicmlnaHQiLCJjb20iOjEsImNvbXAiOiJkb3duIiwicHJpY2UiOjEsImJvciI6MSwiY29sIjoxLCJiYnRuIjoxLCJwcm9kIjowLCJhbXAiOmZhbHNlfQ%3D%3D"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

MIN_PRICE = int(os.environ.get("MIN_PRICE", "2000"))
MAX_PRICE = int(os.environ.get("MAX_PRICE", "10000"))
MIN_REVIEW_COUNT = int(os.environ.get("MIN_REVIEW_COUNT", "3"))
MIN_REVIEW_AVERAGE = float(os.environ.get("MIN_REVIEW_AVERAGE", "4.0"))
KEYWORDS_PER_GENRE = int(os.environ.get("KEYWORDS_PER_GENRE", "3"))
HISTORY_DAYS = 30
HISTORY_PATH = Path("data/selected_history.json")
LOG_PATH = Path("data/selection_log.jsonl")

# --- TARGET_GENRES は元の main.py と同じ ---
TARGET_GENRES = [
    {"category": "カメラ", "name": "カメラ周辺機器・撮影グッズ", "keywords": [
        "三脚 軽量 トラベル", "ミニ三脚 卓上", "NDフィルター 可変", "ブラックミスト フィルター",
        "CPLフィルター 偏光", "ストロボ クリップオン 小型", "LEDビデオライト 小型",
        "忍者レフ 反射防止", "レリーズ シャッターリモコン", "カメラバッグ ショルダー スリング",
        "カメラリュック おしゃれ 軽量", "インナーカメラバッグ", "カメラストラップ クイックリリース",
        "ジンバル スタビライザー", "ワイヤレスマイク ピンマイク", "防湿庫 ドライボックス",
        "レンズクリーニングキット ブロアー", "互換バッテリー 充電器", "SDカード 高速 UHS-II",
        "L型プレート クイックリリース",
    ]},
    {"category": "植物", "name": "観葉植物・水耕栽培の育成グッズ", "keywords": [
        "植物育成ライト LED パネル", "植物育成ライト クリップ", "水耕栽培 キット 室内",
        "水耕栽培 液体肥料 ハイポニカ", "観葉植物 液体肥料 活力剤", "観葉植物 培養土 虫がわかない",
        "スリット鉢 観葉植物", "自動給水 プランター", "サーキュレーター 小型 静音",
        "水やりチェッカー サスティー", "温湿度計 デジタル 観葉植物", "霧吹き 観葉植物 おしゃれ",
        "剪定バサミ 観葉植物", "ハイドロカルチャー 用土", "コバエ 対策 観葉植物 粘着",
        "植物棚 アイアン ラック", "鉢カバー おしゃれ 室内", "苔テラリウム キット",
        "発根促進剤 メネデール", "植物 受け皿 キャスター付き",
    ]},
    {"category": "ゲーム", "name": "ゲーム周辺機器・おすすめソフト", "keywords": [
        "Switch コントローラー 背面ボタン", "Switch プロコン 代替 おすすめ", "Joy-Con 充電スタンド",
        "Switch ケース 持ち運び", "Switch カセットケース 収納", "microSDカード 256GB 512GB Switch",
        "ゲーミングヘッドセット 軽量", "ゲーミングイヤホン 有線 マイク付き",
        "ゲーミングマウス ワイヤレス 軽量", "ゲーミングキーボード ラピッドトリガー",
        "モバイルモニター ゲーミング", "キャプチャーボード 配信 録画", "Switch 有線LANアダプター",
        "Switch 保護フィルム ガラス", "アナログスティック カバー エイムリング",
        "Switch ソフト 2人プレイ おすすめ", "Switch パーティゲーム おすすめ",
        "レバーレス コントローラー", "PS5 コントローラー 充電スタンド", "ゲーミング座椅子 クッション",
    ]},
    {"category": "スマホ", "name": "スマホ充電・MagSafe・快適ガジェット", "keywords": [
        "モバイルバッテリー 軽量 小型", "モバイルバッテリー MagSafe", "モバイルバッテリー コンセント一体型",
        "Qi2 充電器 折りたたみ", "急速充電器 Type-C 小型 65W", "巻き取り式 ケーブル Type-C",
        "MagSafe カードケース ウォレット", "MagSafe スマホリング", "スマホショルダー ストラップホルダー",
        "ガラスフィルム ガイド枠付き", "覗き見防止 フィルム iPhone", "アンチグレア フィルム ゲーム",
        "スマホスタンド 卓上 折りたたみ", "車載ホルダー スマホ MagSafe", "紛失防止タグ スマートトラッカー",
        "外付けSSD スマホ Type-C", "SDカードリーダー iPhone Type-C", "スマホ 冷却ファン ペルチェ",
        "骨伝導イヤホン オープンイヤー", "スマホ ジンバル 自撮り棒",
    ]},
    {"category": "スマートグラス", "name": "スマートグラス・ウェアラブル映像グラス周辺機器", "keywords": [
        "スマートグラス おすすめ 比較", "スマートグラス 寝ながら 映画",
        "スマートグラス Switch 接続 アダプター", "HDMI Type-C 変換アダプター 給電",
        "Type-C 映像出力 ケーブル L字", "スマートグラス 度付き インサートレンズ",
        "スマートグラス 遮光カバー ライトシールド", "スマートグラス 翻訳 リアルタイム",
        "スマートグラス オーディオ メガネ", "ワイヤレスHDMI トランスミッター",
    ]},
]

PRICE_RE = re.compile(r"([\d,]{3,})\s*円")
# 実ページの表記は "5 (7件)" (整数評価) や "4.75 (64件)"。整数も拾えるようにする。
REVIEW_RE = re.compile(r"(\d(?:\.\d{1,2})?)\s*[\(（]\s*([\d,]+)\s*件")
REVIEW_RE2 = re.compile(r"レビュー\s*(\d(?:\.\d{1,2})?)[^0-9]{0,10}([\d,]+)\s*件")
ITEM_URL_RE = re.compile(r"https?://item\.rakuten\.co\.jp/[^\"'\s<>]+")
SOLD_OUT_WORDS = ("売り切れ", "在庫なし", "SOLD OUT", "sold out", "販売終了")


def score_product(review_count, review_average):
    return 2.0 * math.log10(review_count + 1) + 1.5 * review_average


def clean_item_url(url):
    """item.rakuten.co.jp/<shop>/<code>/ までを正規化し、クエリを落とす。"""
    url = urllib.parse.unquote(url).split("?")[0].split("#")[0].rstrip("/")
    m = re.match(r"(https?://item\.rakuten\.co\.jp/[^/]+/[^/]+)", url)
    return m.group(1) + "/" if m else url + "/"


def clean_image_url(url):
    """検索結果のサムネイルURLを正規化する。?_ex=128x128 のサイズ指定が
    付いている場合はそのパラメータだけ除く (他はそのまま)。
    hbb.afl.../hgb/... のインプレッション追跡URLは使わない。"""
    if not url:
        return ""
    if "_ex=" in url:
        parsed = urllib.parse.urlparse(url)
        qs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        qs = [(k, v) for k, v in qs if k != "_ex"]
        return urllib.parse.urlunparse(parsed._replace(query=urllib.parse.urlencode(qs)))
    return url


def parse_price(text):
    # 価格は複数出ることがある (税込/送料など) ので、範囲内の最初のものを採る。
    # 呼び出し側で範囲チェックするため、ここでは最大の候補を返す。
    nums = [int(n.replace(",", "")) for n in PRICE_RE.findall(text or "")]
    return max(nums) if nums else 0


def parse_review(text):
    for rx in (REVIEW_RE, REVIEW_RE2):
        m = rx.search(text or "")
        if m:
            return float(m.group(1)), int(m.group(2).replace(",", ""))
    return 0.0, 0


def build_affiliate_url(item_url, affiliate_id):
    """ichiba 形式のアフィリエイトリンクを組み立てる。
    実リンク (affiliate.rakuten.co.jp で生成) と同じ形式:
    https://hb.afl.rakuten.co.jp/ichiba/{AFFILIATE_ID}/?pc={item_url}&link_type=picttext&ut={UT_PARAM}
    UT_PARAM は picttext 128x128 のレイアウト設定 (上記定数)。
    画像は hbb.afl.../hgb/... のインプレッション追跡URLではなく検索結果の
    サムネイルURLを直接使う。クリック追跡はこの hb.afl /ichiba/ リンクで行う。
    hbb 画像URLは me_id (ショップ数値ID) が必要で、検索スクレイパーには無いため任意とし、必須にしない。"""
    if not affiliate_id:
        print("WARNING: RAKUTEN_AFFILIATE_ID が未設定です。"
              "素の商品URLを使います。クリックされても報酬は発生しません。")
        return item_url
    enc = urllib.parse.quote(item_url, safe="")
    return (f"https://hb.afl.rakuten.co.jp/ichiba/{affiliate_id}/"
            f"?pc={enc}&link_type=picttext&ut={UT_PARAM}")


def _product_from_fields(title, item_url, price, review_average, review_count,
                         shop, image_url):
    if not title or not item_url:
        return None
    title = re.sub(r"\s+", " ", title).strip()
    if "中古" in title:
        return None
    if not (MIN_PRICE <= price <= MAX_PRICE):
        return None
    if review_average < MIN_REVIEW_AVERAGE or review_count < MIN_REVIEW_COUNT:
        return None
    return {
        "title": title,
        "item_url": clean_item_url(item_url),
        "price": price,
        "review_average": review_average,
        "review_count": review_count,
        "review_info": f"レビュー{review_count}件・評価{review_average}",
        "shop": shop or "",
        "image_url": clean_image_url(image_url),
        "score": score_product(review_count, review_average),
    }


def parse_search_html_bs4(html):
    """BeautifulSoup 版。商品カードごとに <a href=item.rakuten...> を起点に掘る。"""
    soup = BeautifulSoup(html, "html.parser")
    seen, out = set(), []
    for a in soup.find_all("a", href=ITEM_URL_RE):
        raw_url = a.get("href", "")
        url = clean_item_url(raw_url)
        if url in seen:
            continue
        seen.add(url)
        # 商品カード: 祖先を最大6段まで遡り、価格とレビューが両方ある最小の塊を探す
        container = a
        block_text = ""
        for _ in range(6):
            container = container.parent
            if container is None:
                break
            block_text = container.get_text(" ", strip=True)
            if PRICE_RE.search(block_text) and REVIEW_RE.search(block_text):
                break
        title = (a.get("title") or a.get_text(" ", strip=True) or "").strip()
        if not title:
            img = a.find("img")
            title = (img.get("alt", "") if img else "").strip()
        # ショップ名: URLの item.rakuten.co.jp/<shop>/ が最も確実。
        # 表示名が取れればそれを使う (例: K&F CONCEPT)。
        shop = url.split("/")[3] if url.count("/") >= 3 else ""
        if container is not None:
            for sa in container.find_all("a", href=re.compile(r"www\.rakuten\.co\.jp")):
                name = sa.get_text(" ", strip=True)
                if name and len(name) <= 30 and "同じ商品" not in name:
                    shop = name
                    break
        img_url = ""
        if container is not None:
            img = container.find("img")
            if img:
                img_url = img.get("data-src") or img.get("data-lazy-src") or img.get("src") or ""
        if any(w in block_text for w in SOLD_OUT_WORDS):
            continue
        price = parse_price(block_text)
        ra, rc = parse_review(block_text)
        p = _product_from_fields(title, url, price, ra, rc, shop, img_url)
        if p:
            out.append(p)
    return out


def parse_search_html_regex(html):
    """bs4 が無い場合のフォールバック。各商品URLの前後ウィンドウから抽出する。"""
    seen, out = set(), []
    for m in ITEM_URL_RE.finditer(html):
        url = clean_item_url(m.group(0))
        if url in seen:
            continue
        seen.add(url)
        # リンクの直前 2000字 + 直後 6000字を窓にする (タイトル・画像は前、価格・レビューは後に出る)
        window = html[max(0, m.start() - 2000): m.start() + 6000]
        text = re.sub(r"<[^>]+>", " ", window)
        text = re.sub(r"\s+", " ", text)
        if any(w in text for w in SOLD_OUT_WORDS):
            continue
        # タイトル: 商品URLへの <a> の内側テキストを使う。画像だけの <a> は
        # 属性の残骸 ("src=...") になるので、まともなテキストのものだけ採用する。
        title = ""
        for am in re.finditer(r"<a[^>]*href=[\"'][^\"']*item\.rakuten\.co\.jp[^\"']*[\"'][^>]*>(.*?)</a>",
                              window, re.DOTALL):
            cand = re.sub(r"<[^>]+>", " ", am.group(1)).strip()
            cand = re.sub(r"\s+", " ", cand)
            if len(cand) >= 10 and "src=" not in cand and "http" not in cand:
                title = cand
                break
        if not title:
            title = text[:120].strip()
        img_url = ""
        im = re.search(r"https?://(?:thumbnail\.image\.rakuten\.co\.jp|tshop\.r10s\.jp)[^\"'\s<>]+",
                       window)
        if im:
            img_url = im.group(0)
        price = parse_price(text)
        ra, rc = parse_review(text)
        shop = url.split("/")[3] if url.count("/") >= 3 else ""
        p = _product_from_fields(title, url, price, ra, rc, shop, img_url)
        if p:
            out.append(p)
    return out


def parse_search_html(html):
    if BeautifulSoup is not None:
        items = parse_search_html_bs4(html)
        if items:
            return items
        print("[楽天検索] bs4 で 0件だったため regex フォールバックに切り替えます")
    return parse_search_html_regex(html)


def _http_get(url):
    """楽天検索ページを取得する。requests が Akamai ブロック (43バイトの
    'Reference #...' ページ) された場合は curl_cffi (Chrome 偽装) で再試行する。"""
    headers = {"User-Agent": USER_AGENT, "Accept-Language": "ja-JP,ja;q=0.9"}
    try:
        r = requests.get(url, headers=headers, timeout=20)
        r.raise_for_status()
        if len(r.text) > 5000 and "Reference #" not in r.text[:200]:
            return r.text
        print("[楽天検索] requests がブロックページを返したため curl_cffi に切替えます")
    except requests.RequestException as exc:
        print(f"[楽天検索] requests 失敗: {exc}。curl_cffi に切替えます")
    try:
        from curl_cffi import requests as creq
        r = creq.get(url, impersonate="chrome", timeout=20,
                     headers={"Accept-Language": "ja-JP,ja;q=0.9"})
        r.raise_for_status()
        return r.text
    except Exception as exc:  # curl_cffi 未インストール時も含む
        raise RuntimeError(f"楽天検索ページを取得できませんでした: {exc}")


def fetch_rakuten_search(keyword):
    """1キーワードを楽天市場検索 (s=6: レビュー件数順) で取得し、条件を満たす商品を返す。"""
    url = RAKUTEN_SEARCH_URL.format(kw=urllib.parse.quote(keyword))
    for attempt in range(2):
        try:
            html = _http_get(url)
            items = parse_search_html(html)
            print(f"[楽天検索] {keyword}: {len(items)}件 (条件クリア)")
            return items
        except Exception as exc:
            print(f"[楽天検索] {keyword}: {exc} ({attempt + 1}/2)")
            time.sleep(5 * (attempt + 1))
    print(f"[楽天検索] {keyword}: 取得失敗")
    return []


def load_recent_item_urls():
    if not HISTORY_PATH.exists():
        return set()
    try:
        data = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
    except Exception:
        return set()
    cutoff = datetime.date.today() - datetime.timedelta(days=HISTORY_DAYS)
    return {d["item_url"] for d in data
            if d.get("item_url") and d.get("date", "") >= cutoff.isoformat()}


def select_product_today():
    affiliate_id = os.environ.get("RAKUTEN_AFFILIATE_ID", "").strip()
    today = datetime.date.today()
    rng = random.Random(today.isoformat())
    recent = load_recent_item_urls()
    candidates = []
    for genre in TARGET_GENRES:
        for kw in rng.sample(genre["keywords"], min(KEYWORDS_PER_GENRE, len(genre["keywords"]))):
            for p in fetch_rakuten_search(kw):
                if p["item_url"] in recent:
                    continue
                p["keyword"] = kw
                p["genre"] = genre
                p["affiliate_url"] = build_affiliate_url(p["item_url"], affiliate_id)
                candidates.append(p)
            time.sleep(1.0)  # サイトへの負荷軽減
    if not candidates:
        raise RuntimeError(
            "条件 (価格2,000〜10,000円・評価4.0以上・レビュー3件以上・"
            "過去30日未選出) を満たす商品が見つかりませんでした。"
            "楽天検索ページの構造が変わった可能性もあります。")
    candidates.sort(key=lambda x: x["score"], reverse=True)
    best = candidates[0]
    same_kw = [c for c in candidates
               if c["keyword"] == best["keyword"] and c["item_url"] != best["item_url"]]
    competitors = (same_kw + [c for c in candidates if c["item_url"] != best["item_url"]])[:2]
    return best, competitors, best["genre"], best["keyword"]


def generate_with_retry(client, prompt, max_retries=5):
    for attempt in range(1, max_retries + 1):
        try:
            print(f"[{MODEL_NAME}] で生成を試行中 ({attempt}/{max_retries}) ...")
            response = client.models.generate_content(model=MODEL_NAME, contents=prompt)
            return (response.text or "").strip()
        except errors.ServerError as exc:
            if attempt == max_retries:
                raise
            wait_sec = 15 * attempt
            print(f"[{MODEL_NAME}] サーバー混雑 ({exc.code})。{wait_sec}秒待機して再試行します...")
            time.sleep(wait_sec)
    return ""


def build_prompt(product, competitors, genre, keyword):
    comp_text = "\n".join(
        f"- {c['title']} / {c['price']}円 / {c['review_info']} / {c['shop']}"
        for c in competitors) or "（該当なし）"
    return f"""
以下の「実在商品データ」に書かれている商品だけをレビューしてください。
商品名・価格・レビュー件数・評価を捏造・推測してはいけません。
競合も下記の実在商品だけを使い、存在しない型番やスペックを書かないでください。
和英併記 (日本語＋英語) のレビュー記事を書いてください。

【今回の商品】
- 商品名・型番: {product['title']}
- 価格: {product['price']}円
- レビュー: {product['review_info']}
- ショップ: {product['shop']}
- 選定キーワード: {keyword} (カテゴリ: {genre['name']})
- 選定理由: スコア {product['score']:.2f} で本日の候補中1位 (レビュー件数・評価で評価)
- 商品画像URL: {product['image_url']}
- 商品ページURL: {product['item_url']}
- 購入リンクURL: {product['affiliate_url']}

【同等クラスの競合 (実在)】
{comp_text}

【出力ルール】
- 1行目は記事タイトルのみ。「日本語タイトル | English Title」の和英併記 (#、ダブルクォーテーション、「タイトル：」は付けない)
- 2行目は空行、3行目以降はMarkdown本文。挨拶や前置きは書かない
- 各セクション・表・箇条書き・引用は、日本語のすぐ下 (または同じ項目内) に自然な英語を併記する

【本文の構成】
1. 導入文 (具体的な悩み・利用シーンに寄り添い、売れ行きや口コミで注目されている背景を簡潔に)
2. 商品画像の表示。冒頭付近に次の形式で必ず表示すること:
   [![{product['title']}]({product['image_url']})]({product['affiliate_url']})
   画像URLが空の場合は、この行を省き、代わりに購入リンクのテキストリンクを入れること
3. ## 売れ行き・口コミで評価されている理由 / Why It Sells & High Ratings
4. ## 同等レベルの競合商品との比較 / Comparison with Similar Products (Markdown表で今回の商品・競合A・競合Bを比較し、表のあとに選び方の違いを解説)
5. ## 実際に使ってわかるメリット3選 / Top 3 Benefits in Daily Use (`✅` を使い、具体的な使用シーンを交えて箇条書き＋太字)
6. ## 購入前に知っておきたい注意点・向かない人 / Caveats & Who Should Skip It (`⚠️` を使い、デメリット2つと「こういう人には合わない」を明記)
7. ## まとめ・チェックはこちら / Summary & Where to Check (引用「>」でおすすめ像をまとめ、購入リンクURLを案内)
"""


def ensure_affiliate_link_in_body(body, product):
    """Gemini が画像リンクや購入リンクを落とした場合の保険。記事の冒頭に補う。"""
    lines = body.splitlines()
    has_image_link = bool(product.get("image_url")) and product["image_url"] in body
    has_affiliate = product["affiliate_url"] in body
    block = []
    if product.get("image_url") and not has_image_link:
        block.append(f"[![{product['title']}]({product['image_url']})]({product['affiliate_url']})")
        block.append("")
    if not has_affiliate:
        block.append(f"[楽天市場でチェック / Check on Rakuten]({product['affiliate_url']})")
        block.append("")
    if block:
        # 導入文の直後 (最初の空行の後) ではなく、冒頭に置くのが確実
        return "\n".join(block) + "\n" + body
    return body


def save_history_and_log(product, keyword):
    HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    history = []
    if HISTORY_PATH.exists():
        try:
            history = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
        except Exception:
            history = []
    entry = {"date": datetime.date.today().isoformat(), "item_url": product["item_url"],
             "title": product["title"], "price": product["price"],
             "review_count": product["review_count"], "review_average": product["review_average"],
             "score": round(product["score"], 2), "keyword": keyword,
             "affiliate_url": product["affiliate_url"]}
    history.append(entry)
    HISTORY_PATH.write_text(json.dumps(history, ensure_ascii=False, indent=2), encoding="utf-8")
    with LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def main():
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise ValueError("GEMINI_API_KEY environment variable is not set.")
    product, competitors, genre, keyword = select_product_today()
    print(f"選定: {product['title']} / {product['price']}円 / {product['review_info']} "
          f"/ score {product['score']:.2f} / キーワード:{keyword}")
    print(f"リンク: {product['affiliate_url']}")
    client = genai.Client(api_key=api_key)
    raw_text = generate_with_retry(client, build_prompt(product, competitors, genre, keyword))
    if not raw_text:
        raise RuntimeError("Gemini が空の記事を返しました。投稿せずに終了します。")
    lines = raw_text.splitlines()
    article_title = lines[0].replace("#", "").replace('"', "”").strip() if lines else ""
    if not article_title:
        article_title = f"{product['title']} レビュー | Product Review"
    article_body = "\n".join(lines[1:]).strip()
    if not article_body:
        raise RuntimeError("Gemini が本文を返しませんでした。投稿せずに終了します。")
    article_body = ensure_affiliate_link_in_body(article_body, product)

    os.makedirs("_posts", exist_ok=True)
    now = datetime.datetime.now()
    filename = f"_posts/{now.strftime('%Y-%m-%d-%H-%M-%S')}-review.md"
    front_matter = f"""---
layout: post
title: "{article_title}"
date: {now.strftime('%Y-%m-%d %H:%M:%S')}
categories: [{genre['category']}]
---

"""
    with open(filename, "w", encoding="utf-8") as f:
        f.write(front_matter + article_body + "\n")
    save_history_and_log(product, keyword)
    print(f"記事の生成と保存に成功しました: {filename} (カテゴリ: {genre['category']}, タイトル: {article_title})")


if __name__ == "__main__":
    main()
