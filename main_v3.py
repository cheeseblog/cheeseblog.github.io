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