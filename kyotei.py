"""
競艇（ボートレース）予想モジュール
- 公式サイト boatrace.jp の出走表（番組表）を取得して6艇のデータを構造化
- Claude で本命/対抗/穴・買い目（3連単/3連複/2連単）を生成
- LINE / CLI 共用

使い方（CLI）:
  python kyotei.py 戸田 3          # 今日の戸田3R
  python kyotei.py 桐生 1 20260618 # 日付指定
"""

import os
import re
import sys
import datetime

import requests
import anthropic

try:
    from bs4 import BeautifulSoup
    _HAS_BS4 = True
except ImportError:  # bs4未導入でも import 自体は失敗させない
    _HAS_BS4 = False


# ── 全国24競艇場：名称・別名 → 場コード(jcd) ───────────────────
STADIUMS: dict[str, str] = {
    "桐生": "01",
    "戸田": "02",
    "江戸川": "03",
    "平和島": "04",
    "多摩川": "05",
    "浜名湖": "06",
    "蒲郡": "07",
    "常滑": "08",
    "津": "09",
    "三国": "10",
    "びわこ": "11", "琵琶湖": "11",
    "住之江": "12",
    "尼崎": "13",
    "鳴門": "14",
    "丸亀": "15",
    "児島": "16",
    "宮島": "17",
    "徳山": "18",
    "下関": "19",
    "若松": "20",
    "芦屋": "21",
    "福岡": "22",
    "唐津": "23",
    "大村": "24",
}

# 場コード → 正式名（出力用）
JCD_TO_NAME: dict[str, str] = {
    "01": "桐生", "02": "戸田", "03": "江戸川", "04": "平和島",
    "05": "多摩川", "06": "浜名湖", "07": "蒲郡", "08": "常滑",
    "09": "津", "10": "三国", "11": "びわこ", "12": "住之江",
    "13": "尼崎", "14": "鳴門", "15": "丸亀", "16": "児島",
    "17": "宮島", "18": "徳山", "19": "下関", "20": "若松",
    "21": "芦屋", "22": "福岡", "23": "唐津", "24": "大村",
}

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
}

_RACELIST_URL   = "https://www.boatrace.jp/owpc/pc/race/racelist"
_BEFOREINFO_URL = "https://www.boatrace.jp/owpc/pc/race/beforeinfo"


# ── 入力解析 ────────────────────────────────────────────────

def resolve_stadium(text: str) -> tuple[str, str] | None:
    """テキストから競艇場を特定し (jcd, 正式名) を返す。見つからなければ None"""
    # 長い名前から照合（「びわこ」など）
    for name in sorted(STADIUMS, key=len, reverse=True):
        if name in text:
            jcd = STADIUMS[name]
            return jcd, JCD_TO_NAME[jcd]
    return None


def parse_race_no(text: str) -> int | None:
    """「3R」「3レース」「第3R」などからレース番号(1-12)を抽出"""
    m = re.search(r'(\d{1,2})\s*(?:R|レース|r|Ｒ)', text)
    if not m:
        m = re.search(r'第\s*(\d{1,2})', text)
    if m:
        n = int(m.group(1))
        if 1 <= n <= 12:
            return n
    return None


def parse_date(text: str) -> str:
    """YYYYMMDD を抽出。なければ今日の日付。"""
    m = re.search(r'(20\d{2})[/\-年.]?\s*(\d{1,2})[/\-月.]?\s*(\d{1,2})', text)
    if m:
        y, mo, d = m.group(1), int(m.group(2)), int(m.group(3))
        return f"{y}{mo:02d}{d:02d}"
    return datetime.date.today().strftime("%Y%m%d")


def is_kyotei_request(text: str) -> bool:
    """競艇関連の問い合わせか判定"""
    if re.search(r'競艇|ボートレース', text):
        return True
    # 競艇場名 + レース番号 が揃っていれば競艇とみなす
    return bool(resolve_stadium(text) and parse_race_no(text))


# ── スクレイピング ──────────────────────────────────────────

def _num(text: str) -> str:
    """数値（小数・符号付き）だけ抜き出す。なければ空文字。"""
    m = re.search(r'-?\d+(?:\.\d+)?', text or "")
    return m.group(0) if m else ""


def fetch_racelist(jcd: str, rno: int, hd: str) -> list[dict]:
    """
    出走表ページを取得し、6艇分の選手・モーター・ボートデータを返す。
    取得・解析に失敗した場合は例外を送出する（呼び出し側でフォールバック）。
    """
    if not _HAS_BS4:
        raise RuntimeError("beautifulsoup4が未インストールです（requirements.txt参照）")

    params = {"rno": rno, "jcd": jcd, "hd": hd}
    resp = requests.get(_RACELIST_URL, params=params, headers=_HEADERS, timeout=20)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.content, "html.parser")

    table = soup.select_one("table.is-w748") or soup.select_one("div.table1 table")
    if table is None:
        raise RuntimeError("出走表テーブルが見つかりません（開催なし/締切後の可能性）")

    boats: list[dict] = []
    # 選手1人ごとに <tbody> が1つ
    for tbody in table.select("tbody"):
        cells = tbody.find_all("td")
        if len(cells) < 5:
            continue

        text_all = re.sub(r"\s+", " ", tbody.get_text(" ", strip=True))

        # 枠番（1-6）
        boat_no = ""
        head = tbody.get_text(" ", strip=True)
        mfr = re.match(r'^([1-6])\b', head)
        if mfr:
            boat_no = mfr.group(1)

        # 登録番号(4桁) と 級別(A1/A2/B1/B2)
        reg_no = ""
        m = re.search(r'\b(\d{4})\b', text_all)
        if m:
            reg_no = m.group(1)
        klass = ""
        mk = re.search(r'(A1|A2|B1|B2)', text_all)
        if mk:
            klass = mk.group(1)

        # 選手名（リンクテキスト優先）
        name = ""
        a = tbody.select_one("a")
        if a:
            name = a.get_text(strip=True)
        if not name:
            mn = re.search(r'([一-龥ぁ-んァ-ヶ]{2,4}\s*[一-龥ぁ-んァ-ヶ]{1,4})', text_all)
            if mn:
                name = mn.group(1).replace(" ", "")

        # 全国・当地の勝率/2連率/3連率、モーター・ボートの2連率/3連率
        # 出走表は td に小数（勝率: x.xx、連率: xx.xx）が並ぶため順番で拾う
        rates = re.findall(r'\d+\.\d{2}', text_all)

        boats.append({
            "boat_no": boat_no,
            "reg_no": reg_no,
            "class": klass,
            "name": name,
            "rates": rates,          # 生の連率列（Claudeに解釈させる）
            "raw": text_all[:300],   # 解析しきれない場合の保険
        })
        if len(boats) >= 6:
            break

    if not boats:
        raise RuntimeError("選手データを抽出できませんでした")
    return boats


def fetch_beforeinfo(jcd: str, rno: int, hd: str) -> str:
    """直前情報（展示タイム・天候・風・水面）をテキストで返す。失敗時は空文字。"""
    try:
        params = {"rno": rno, "jcd": jcd, "hd": hd}
        resp = requests.get(_BEFOREINFO_URL, params=params, headers=_HEADERS, timeout=15)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.content, "html.parser")
        weather = soup.select_one(".weather1")
        if weather:
            return re.sub(r"\s+", " ", weather.get_text(" ", strip=True))[:300]
    except Exception:
        pass
    return ""


# ── プロンプト構築・予想生成 ────────────────────────────────

def _build_boats_text(boats: list[dict]) -> str:
    lines = []
    for b in boats:
        no = b["boat_no"] or "?"
        rates = b.get("rates", [])
        # 連率列の先頭から：全国勝率,全国2連率,全国3連率,当地勝率,当地2連率,当地3連率,モーター2連率,モーター3連率,ボート2連率,ボート3連率
        labels = ["全国勝率", "全国2連率", "全国3連率",
                  "当地勝率", "当地2連率", "当地3連率",
                  "モーター2連率", "モーター3連率",
                  "ボート2連率", "ボート3連率"]
        rate_str = " / ".join(
            f"{lab}{rates[i]}" for i, lab in enumerate(labels) if i < len(rates)
        )
        if not rate_str:
            rate_str = b.get("raw", "")
        lines.append(
            f"{no}号艇 {b['name']}（{b['class']} 登番{b['reg_no']}）: {rate_str}"
        )
    return "\n".join(lines)


def build_prompt(venue: str, rno: int, hd: str,
                 boats: list[dict], before: str, for_line: bool) -> str:
    boats_text = _build_boats_text(boats)
    before_text = f"\n【直前情報・水面】\n{before}\n" if before else ""
    line_note = (
        "\n出力はLINE向けに絵文字なし・箇条書きで、全体700文字以内にまとめてください。"
        if for_line else ""
    )
    date_disp = f"{hd[:4]}/{hd[4:6]}/{hd[6:]}"
    return f"""【レース】{venue} {rno}R（{date_disp}）

【出走表（号艇順・公式データ）】
{boats_text}
{before_text}
上記の公式データのみを根拠に、競艇の予想をしてください。{line_note}

競艇の基本（必ず考慮）:
- 1号艇は最内（イン）で逃げ有利。級別・勝率・モーター2連率・コース有利を総合評価する。
- A1級・モーター2連率が高い選手・当地勝率が高い選手を重視する。

出力フォーマット:
1. 本命（◎）: 号艇と選手名・理由を1〜2文
2. 対抗（○）: 号艇と選手名・理由を1〜2文
3. 単穴（▲）: 号艇と選手名・理由を1〜2文
4. 買い目:
   - 3連単（本線2〜3点・抑え数点）
   - 3連複（数点）
   - 2連単（手堅く1〜2点）
5. ひとことコメント（堅い/荒れ予想など）

※これは公開データに基づく分析であり的中を保証するものではない旨を最後に1行添えてください。
"""


def predict(venue_query: str, rno: int | None = None,
            date_str: str | None = None, for_line: bool = False) -> str:
    """
    競艇予想を生成して返す（LINE・CLI・エージェント共用）。
    venue_query にレース番号・日付が含まれていれば自動抽出する。
    """
    resolved = resolve_stadium(venue_query)
    if not resolved:
        names = "・".join(JCD_TO_NAME.values())
        return f"競艇場が特定できませんでした。\n対応場: {names}"
    jcd, venue = resolved

    if rno is None:
        rno = parse_race_no(venue_query)
    if rno is None:
        return f"{venue}のレース番号が分かりませんでした。例:「競艇 {venue} 3R」"

    hd = date_str or parse_date(venue_query)

    try:
        boats = fetch_racelist(jcd, rno, hd)
    except Exception as e:
        return (
            f"{venue}{rno}Rの出走表を取得できませんでした（{e}）。\n"
            "日付・レース番号をご確認ください。開催がない場合もあります。"
        )

    before = fetch_beforeinfo(jcd, rno, hd)
    prompt = build_prompt(venue, rno, hd, boats, before, for_line)

    client = anthropic.Anthropic()
    response = client.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=900 if for_line else 1500,
        system=(
            "あなたは競艇（ボートレース）の予想の専門家です。"
            "提供された公式出走データのみを根拠に、客観的・論理的に予想を組み立ててください。"
            "データにない選手や数値を創作してはいけません。"
            "ギャンブルを推奨するものではなく、データ分析として回答してください。"
        ),
        messages=[{"role": "user", "content": prompt}],
    )
    return response.content[0].text


# ── CLI ─────────────────────────────────────────────────────

if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    if len(sys.argv) < 3:
        print("使い方: python kyotei.py <競艇場> <レース番号> [YYYYMMDD]")
        print("対応場:", "・".join(JCD_TO_NAME.values()))
        sys.exit(0)

    venue_arg = sys.argv[1]
    rno_arg = int(sys.argv[2])
    date_arg = sys.argv[3] if len(sys.argv) > 3 else None

    print(f"予想生成中... {venue_arg} {rno_arg}R\n")
    print("=" * 50)
    print(predict(venue_arg, rno_arg, date_arg, for_line=False))
    print("=" * 50)
