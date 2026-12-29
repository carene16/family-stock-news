"""Open DART 공시 + 네이버 뉴스 통합 수집 및 Gemini 호재·악재 해석기.

실행 결과로 생성되는 latest_feed.json 내용을
'우리집 공시·뉴스 해석기' 홈페이지의 [JSON 가져오기] 탭에 그대로 붙여넣으면
카드로 바로 추가됩니다.
"""

from __future__ import annotations

import html
import io
import json
import os
import re
import time
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

import requests
from bs4 import BeautifulSoup
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

# --- 관심 종목 설정 (여기만 원하시는 종목명으로 바꾸세요) ---
DEFAULT_WATCHLIST = ["삼성전자", "SK하이닉스", "현대차", "NAVER", "알테오젠"]
WATCHLIST_PATH = Path("watchlist.json")


def load_watchlist() -> list[str]:
    """watchlist.json이 있으면 그 목록을 읽고, 없으면 기본 목록을 사용."""
    if not WATCHLIST_PATH.exists():
        return list(DEFAULT_WATCHLIST)
    try:
        data = json.loads(WATCHLIST_PATH.read_text(encoding="utf-8"))
        if isinstance(data, list):
            cleaned = [str(x).strip() for x in data if str(x).strip()]
            if cleaned:
                return cleaned
    except Exception as e:
        print(f"[경고] watchlist.json 읽기 실패, 기본 목록 사용: {e}", flush=True)
    return list(DEFAULT_WATCHLIST)


WATCHLIST = load_watchlist()
LOOKBACK_DAYS = 2
MAX_DART_PER_RUN = 3
MAX_NEWS_PER_STOCK = 1

OPENDART_LIST_URL = "https://opendart.fss.or.kr/api/list.json"
OPENDART_DOC_URL = "https://opendart.fss.or.kr/api/document.xml"
NAVER_NEWS_URL = "https://naverapihub.apigw.ntruss.com/search/v1/news"

ENV_PATH = Path(".env")
SEEN_PATH = Path("seen_items.json")
OUTPUT_JSON_PATH = Path("latest_feed.json")


def load_dotenv_simple(path: Path = ENV_PATH) -> None:
    """별도 패키지 없이 .env 파일의 KEY=VALUE를 환경 변수에 로드."""
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


SYSTEM_PROMPT = """당신은 한국 주식시장(KOSPI·KOSDAQ) 기업 공시 및 뉴스 분석 전문가입니다.
입력된 원문만 근거로 이벤트를 호재·악재·중립·판단유보로 분류하고,
단기 수급·펀더멘털·주주가치 3가지 관점으로 어머니도 이해하기 쉽게 간결히 해석하세요.

[분석 원칙]
1. 원문에 없는 수치, 배경, 향후 주가 전망을 절대 지어내지 마세요.
2. 핵심 조건(금액, 비중, 상대방, 자금 목적 등)이 빠져 있으면 "판단유보"로 분류하고 confidence를 0.5 이하로 낮추세요.
3. DART 확정 공시는 확정 사실로, 뉴스의 "기대", "검토 중", "관계자", "전망" 표현은 certainty를 "추정" 또는 "루머"로 구분하세요.
4. 유상증자(운영자금 vs 시설투자), CB·BW 리픽싱, 자사주 소각 여부, 매출 대비 10% 이상 수주 공시를 중점 확인하세요.
"""


class Perspectives(BaseModel):
    단기_수급: str = Field(description="재료 신선도, 선반영 가능성, 수급 유입/매도 요인 (1~2문장)")
    펀더멘털: str = Field(description="매출·영업이익·현금흐름·재무건전성에 미치는 실질 영향 (1~2문장)")
    주주가치: str = Field(description="지분 희석, 주당가치, 배당·소각 등 기존 주주 유불리 (1~2문장)")


class DisclosureAnalysis(BaseModel):
    sentiment: Literal["강한호재", "호재", "중립", "악재", "강한악재", "판단유보"]
    confidence: float = Field(ge=0.0, le=1.0)
    certainty: Literal["확정", "추진중", "추정", "루머"]
    event_type: Literal[
        "실적",
        "수주·계약",
        "자본조달",
        "주주환원",
        "지분변동",
        "M&A·투자",
        "규제·소송",
        "신사업·기술",
        "기타",
    ]
    scale_assessment: str
    one_line_summary: str = Field(description="핵심 사실과 결론을 45자 이내 한 줄 요약")
    perspectives: Perspectives
    key_evidence: str
    watch_point: str
    alert_priority: Literal["HIGH", "MEDIUM", "LOW", "SKIP"]


def clean_html_text(text: str) -> str:
    text = html.unescape(text or "")
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def load_seen() -> set[str]:
    if not SEEN_PATH.exists():
        return set()
    return set(json.loads(SEEN_PATH.read_text(encoding="utf-8")))


def save_seen(seen: set[str]) -> None:
    SEEN_PATH.write_text(json.dumps(sorted(seen), ensure_ascii=False, indent=2), encoding="utf-8")


def fetch_dart_items(api_key: str, watchlist: list[str], seen: set[str]) -> list[dict]:
    """최근 Open DART 주요사항보고서(B)·거래소공시(I)에서 관심 종목 공시만 추출."""
    today = datetime.now()
    bgn_de = (today - timedelta(days=LOOKBACK_DAYS)).strftime("%Y%m%d")
    end_de = today.strftime("%Y%m%d")
    watch_set = set(watchlist)
    collected: list[dict] = []

    for pblntf_ty in ("B", "I"):
        resp = requests.get(
            OPENDART_LIST_URL,
            params={
                "crtfc_key": api_key,
                "bgn_de": bgn_de,
                "end_de": end_de,
                "pblntf_ty": pblntf_ty,
                "page_count": 100,
            },
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("status") != "000":
            continue

        for row in data.get("list", []):
            rcept_no = row.get("rcept_no", "")
            corp_name = (row.get("corp_name") or "").strip()
            item_key = f"dart:{rcept_no}"
            if item_key in seen:
                continue
            if watch_set and corp_name not in watch_set:
                continue
            collected.append(row)
            if len(collected) >= MAX_DART_PER_RUN:
                return collected
    return collected


def fetch_dart_body(api_key: str, rcept_no: str, max_chars: int = 10000) -> str:
    resp = requests.get(
        OPENDART_DOC_URL,
        params={"crtfc_key": api_key, "rcept_no": rcept_no},
        timeout=20,
    )
    resp.raise_for_status()
    if not resp.content.startswith(b"PK"):
        return ""
    texts: list[str] = []
    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        for name in zf.namelist():
            if not name.lower().endswith((".xml", ".html", ".htm")):
                continue
            raw = zf.read(name).decode("utf-8", errors="ignore")
            parser = "lxml-xml" if name.lower().endswith(".xml") else "html.parser"
            soup = BeautifulSoup(raw, parser)
            plain = re.sub(r"\s+", " ", soup.get_text(separator=" ", strip=True))
            if plain:
                texts.append(plain)
    return "\n\n".join(texts)[:max_chars]


def fetch_naver_news(
    client_id: str,
    client_secret: str,
    corp_name: str,
    seen: set[str],
    limit: int = MAX_NEWS_PER_STOCK,
) -> list[dict]:
    """네이버 뉴스 검색 API로 특정 종목의 최신 기사를 수집하고 제목 중복 제거."""
    resp = requests.get(
        NAVER_NEWS_URL,
        headers={
            "X-NCP-APIGW-API-KEY-ID": client_id,
            "X-NCP-APIGW-API-KEY": client_secret,
        },
        params={"query": corp_name, "display": 10, "sort": "date"},
        timeout=15,
    )
    if not resp.ok:
        print(f"[NEWS 오류] {corp_name} ({resp.status_code}): {resp.text[:300]}")
        return []
    items = resp.json().get("items", [])

    results: list[dict] = []
    seen_titles: set[str] = set()
    for it in items:
        title = clean_html_text(it.get("title", ""))
        desc = clean_html_text(it.get("description", ""))
        link = it.get("originallink") or it.get("link") or ""
        norm_title = re.sub(r"[^가-힣a-zA-Z0-9]", "", title)[:18]
        item_key = f"news:{link}"
        if not title or item_key in seen or norm_title in seen_titles:
            continue
        seen_titles.add(norm_title)
        results.append(
            {
                "key": item_key,
                "corp_name": corp_name,
                "title": title,
                "body": desc,
                "url": link,
                "published_at": it.get("pubDate", ""),
            }
        )
        if len(results) >= limit:
            break
    return results


def analyze_with_gemini(
    client: genai.Client,
    model_name: str,
    corp_name: str,
    source_type: str,
    published_at: str,
    title: str,
    body_text: str,
) -> DisclosureAnalysis:
    user_prompt = f"""[종목 메타데이터]
- 종목명: {corp_name}

[입력 문서]
- 출처유형: {source_type}
- 발행시각: {published_at}
- 제목: {title}
- 본문:
{body_text}"""

    response = client.models.generate_content(
        model=model_name,
        contents=user_prompt,
        config=types.GenerateContentConfig(
            system_instruction=SYSTEM_PROMPT,
            temperature=0.1,
            response_mime_type="application/json",
            response_schema=DisclosureAnalysis,
        ),
    )
    return DisclosureAnalysis.model_validate_json(response.text)


def main() -> None:
    load_dotenv_simple()
    dart_key = os.environ.get("OPENDART_API_KEY", "")
    gemini_key = os.environ.get("GEMINI_API_KEY", "")
    naver_id = os.environ.get("NAVER_CLIENT_ID", "")
    naver_secret = os.environ.get("NAVER_CLIENT_SECRET", "")
    model_name = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")

    if not all([dart_key, gemini_key, naver_id, naver_secret]):
        missing = [
            name
            for name, val in [
                ("OPENDART_API_KEY", dart_key),
                ("GEMINI_API_KEY", gemini_key),
                ("NAVER_CLIENT_ID", naver_id),
                ("NAVER_CLIENT_SECRET", naver_secret),
            ]
            if not val
        ]
        raise RuntimeError(f".env 또는 환경 변수에 누락된 키가 있습니다: {', '.join(missing)}")

    watchlist = load_watchlist()
    print(f"[관심 종목] {', '.join(watchlist)}", flush=True)
    client = genai.Client(api_key=gemini_key, http_options=types.HttpOptions(timeout=30000))
    seen = load_seen()
    cards: list[dict] = []

    # 1) Open DART 공시 수집 및 해석
    dart_rows = fetch_dart_items(dart_key, watchlist, seen)
    print(f"[시작] DART 신규 공시 {len(dart_rows)}건 발견", flush=True)
    for row in dart_rows:
        rcept_no = row["rcept_no"]
        corp_name = row.get("corp_name", "")
        title = row.get("report_nm", "")
        dt = row.get("rcept_dt", "")
        dart_url = f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcept_no}"
        print(f"[DART] 분석 중: {corp_name} | {title}", flush=True)
        try:
            body = fetch_dart_body(dart_key, rcept_no) or title
            analysis = analyze_with_gemini(client, model_name, corp_name, "DART 공시", dt, title, body)
            cards.append(
                {
                    "corp_name": corp_name,
                    "source_type": "DART 공시",
                    "published_at": f"{dt[:4]}-{dt[4:6]}-{dt[6:8]}" if len(dt) == 8 else dt,
                    "title": title,
                    "url": dart_url,
                    "analysis": analysis.model_dump(),
                }
            )
            seen.add(f"dart:{rcept_no}")
            print(f"[DART] 완료: {corp_name}", flush=True)
        except Exception as e:
            print(f"[DART 오류] {corp_name}: {e}", flush=True)
        time.sleep(2.0)

    # 2) 네이버 뉴스 수집 및 해석
    for corp in watchlist:
        news_items = fetch_naver_news(naver_id, naver_secret, corp, seen)
        print(f"[NEWS] {corp} 신규 기사 {len(news_items)}건", flush=True)
        for n in news_items:
            print(f"[NEWS] 분석 중: {corp} | {n['title']}", flush=True)
            try:
                analysis = analyze_with_gemini(
                    client,
                    model_name,
                    corp,
                    "언론 뉴스",
                    n["published_at"],
                    n["title"],
                    n["body"] or n["title"],
                )
                cards.append(
                    {
                        "corp_name": corp,
                        "source_type": "언론 뉴스",
                        "published_at": n["published_at"],
                        "title": n["title"],
                        "url": n["url"],
                        "analysis": analysis.model_dump(),
                    }
                )
                seen.add(n["key"])
                print(f"[NEWS] 완료: {corp}", flush=True)
            except Exception as e:
                print(f"[NEWS 오류] {corp}: {e}", flush=True)
            time.sleep(2.0)

    if not cards:
        print("\n신규 공시·뉴스가 없어 기존 latest_feed.json을 그대로 유지합니다.", flush=True)
        save_seen(seen)
        return

    existing_cards: list[dict] = []
    if OUTPUT_JSON_PATH.exists():
        try:
            loaded = json.loads(OUTPUT_JSON_PATH.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                existing_cards = loaded
        except Exception:
            existing_cards = []

    merged = (cards + existing_cards)[:30]  # 최신 30건 누적 유지
    OUTPUT_JSON_PATH.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
    save_seen(seen)
    print(f"\n완료: 신규 {len(cards)}건 추가 (총 {len(merged)}건 유지) -> {OUTPUT_JSON_PATH}", flush=True)
    print("latest_feed.json 내용을 홈페이지의 [JSON 가져오기] 탭에 붙여넣으세요!")


if __name__ == "__main__":
    main()