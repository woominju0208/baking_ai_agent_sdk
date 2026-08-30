"""오프라인 인덱서 (배치 스크립트, 에이전트 아님).

bakingschool.co.kr 의 재료 카테고리 페이지를 robots.txt 규칙을 지키며 크롤링해
상품명/할인가/링크/카테고리를 PostgreSQL(Supabase)에 저장한다.

robots.txt: Disallow /application, /system, /include | Crawl-delay: 60
-> 카테고리 요청 사이마다 60초 대기.

실행: python indexer.py
"""
import re
import time
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv

from db import get_connection, init_db, upsert_product

load_dotenv()

BASE_URL = "https://www.bakingschool.co.kr"
CRAWL_DELAY_SECONDS = 60
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; BakingAgentIndexer/0.1)"}
DISALLOWED_PREFIXES = ("/application", "/system", "/include")

# MVP 범위: depth-1 카테고리 11개. 각 페이지에 하위 서브카테고리 상품이 모두 포함된다.
# 계란/레몬 등 신선·냉장 식자재는 이 쇼핑몰 자체가 취급하지 않아 카테고리가 존재하지 않는다.
CATEGORIES = {
    "분말류": "246000161",
    "버터/생크림": "246000164",
    "설탕/소금": "246000188",
    "향료/오일/팽창/첨가": "246000194",
    "견과류/건조과일/마지판": "246000191",  # 아몬드가루(아몬드분말)가 이 카테고리 하위(견과류>아몬드)에 있음
    "초콜릿종류": "246000368",
    "색소": "246000229",
    "앙금/잼/퓨레/통조림/소스": "246000192",
    "치즈/연유/분유/기타유가공": "246000645",
    "오란다/스틱과자/반제품": "246000214",
    "디자인재료": "246000193",  # 하위: 데코/토핑, 응고제/증점제/광택제
}


def _assert_allowed(path: str) -> None:
    if path.startswith(DISALLOWED_PREFIXES):
        raise ValueError(f"robots.txt 에 의해 접근이 금지된 경로입니다: {path}")


def fetch_category_html(gc_no: str) -> str:
    path = f"/shop/goods/goods_list/gc_no/{gc_no}"
    _assert_allowed(path)
    resp = requests.get(BASE_URL + path, headers=HEADERS, timeout=15)
    resp.raise_for_status()
    resp.encoding = resp.apparent_encoding
    return resp.text


def parse_products(html: str, category: str) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    products = []

    for cell in soup.select("td.goods_list"):
        name_link = cell.select_one(".goods_name_wrapper a[title]")
        if not name_link:
            continue

        href = name_link.get("href", "")
        goods_no_match = re.search(r"goods_no/(\d+)", href)
        if not goods_no_match:
            continue

        final_price_el = cell.select_one(".final_goods_price")
        if not final_price_el:
            continue
        price_text = final_price_el.get_text(strip=True).replace(",", "")
        if not price_text.isdigit():
            continue

        sold_out = cell.select_one(".bt_cart_sold_out") is not None

        products.append(
            {
                "goods_no": int(goods_no_match.group(1)),
                "name": name_link["title"].strip(),
                "price": int(price_text),
                "url": urljoin(BASE_URL, href),
                "category": category,
                "sold_out": sold_out,
            }
        )

    return products


def run(categories: dict[str, str] | None = None) -> None:
    categories = categories or CATEGORIES
    conn = get_connection()
    init_db(conn)

    items = list(categories.items())
    for i, (category_name, gc_no) in enumerate(items):
        print(f"[{category_name}] 카테고리 수집 중 (gc_no={gc_no})...")
        html = fetch_category_html(gc_no)
        products = parse_products(html, category_name)

        for product in products:
            upsert_product(conn, **product)
        conn.commit()
        print(f"  -> {len(products)}개 상품 저장 완료")

        if i < len(items) - 1:
            print(f"  -> robots.txt Crawl-delay 준수: {CRAWL_DELAY_SECONDS}초 대기")
            time.sleep(CRAWL_DELAY_SECONDS)

    conn.close()
    print("인덱싱 완료.")


if __name__ == "__main__":
    run()
