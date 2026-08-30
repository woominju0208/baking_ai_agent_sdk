"""PostgreSQL(Supabase) 저장소 및 용량/단가 파싱 유틸리티.

indexer.py(수집)와 agent.py(조회) 양쪽에서 공유해서 사용한다.
DB 연결은 환경변수 DATABASE_URL(Supabase 커넥션 문자열)로 설정한다.
"""
import os
import re

import psycopg2
import psycopg2.extras

_CAPACITY_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(kg|g|ml|l)\b", re.IGNORECASE)


def get_connection() -> psycopg2.extensions.connection:
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        raise RuntimeError(
            "DATABASE_URL 환경변수가 설정되어 있지 않습니다. .env에 Supabase 커넥션 문자열을 넣어주세요."
        )
    return psycopg2.connect(database_url)


def init_db(conn: psycopg2.extensions.connection) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS products (
                goods_no BIGINT PRIMARY KEY,
                name TEXT NOT NULL,
                price INTEGER NOT NULL,
                unit_price DOUBLE PRECISION,
                unit_type TEXT,
                url TEXT NOT NULL,
                category TEXT NOT NULL,
                sold_out BOOLEAN NOT NULL DEFAULT FALSE
            )
            """
        )
    conn.commit()


def parse_capacity(name: str):
    """상품명에서 용량을 추출해 (수량, 단위) 로 정규화한다.

    kg -> g, L -> ml 로 환산한다. 매칭 실패 시 (None, None).
    """
    match = _CAPACITY_RE.search(name)
    if not match:
        return None, None
    value = float(match.group(1))
    unit = match.group(2).lower()
    if unit == "kg":
        return value * 1000, "g"
    if unit == "l":
        return value * 1000, "ml"
    return value, unit


def compute_unit_price(price: int, name: str):
    amount, unit = parse_capacity(name)
    if not amount:
        return None, None
    return round(price / amount, 4), unit


def upsert_product(
    conn: psycopg2.extensions.connection,
    goods_no: int,
    name: str,
    price: int,
    url: str,
    category: str,
    sold_out: bool = False,
) -> None:
    unit_price, unit_type = compute_unit_price(price, name)
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO products (goods_no, name, price, unit_price, unit_type, url, category, sold_out)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (goods_no) DO UPDATE SET
                name=excluded.name,
                price=excluded.price,
                unit_price=excluded.unit_price,
                unit_type=excluded.unit_type,
                url=excluded.url,
                category=excluded.category,
                sold_out=excluded.sold_out
            """,
            (goods_no, name, price, unit_price, unit_type, url, category, sold_out),
        )


def search_products(conn: psycopg2.extensions.connection, queries: list[str], limit: int = 8) -> list[dict]:
    """queries를 순서대로 하나씩 LIKE 매칭해서, 앞쪽 검색어의 매칭 결과부터(각 검색어 안에서는
    단가 낮은 순으로) 채워 최대 limit개를 반환한다.

    품절 상품은 제외한다.

    이 함수는 주어진 문자열들을 그대로 LIKE 매칭만 한다 — 어떤 단어가 동의어인지, 복합어를
    어떻게 쪼갤지 같은 판단은 전혀 하지 않는다. 그 판단(예: "코팅용 화이트초콜릿"을
    ["코팅용 화이트초콜릿", "화이트초콜릿", "초콜릿"]로 쪼개는 것과 그 순서)은 호출하는 쪽
    (에이전트)이 queries 리스트를 채울 때 이미 끝내서 넘겨준다 (agent.py의 search_ingredient
    지시문 참고) — 그 지시문은 구체적인 표현을 앞에, 넓은 카테고리 단어를 맨 뒤에 두라고 한다.

    검색어를 전부 OR로 한 번에 묶어서 단가순 정렬하면, "치즈"처럼 넓은 범용어가 끌어온 무관한
    저가 상품들이 "마스카포네" 같은 구체적인 검색어의 진짜 관련 상품을 단가 경쟁에서 밀어내고
    limit 밖으로 몰아내는 문제가 있었다. 검색어 순서대로 단계적으로 채우면, 구체적인 검색어의
    관련 상품이 넓은 검색어의 무관한 상품보다 항상 먼저 담긴다.
    """
    results: list[dict] = []
    seen: set[str] = set()

    for term in queries:
        if len(results) >= limit:
            break
        sql = (
            "SELECT name, price, unit_price, unit_type, url, category FROM products "
            "WHERE name LIKE %s AND sold_out = FALSE "
            "ORDER BY (unit_price IS NULL) ASC, unit_price ASC, price ASC"
        )
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(sql, [f"%{term}%"])
            rows = cur.fetchall()
        for row in rows:
            if row["name"] in seen:
                continue
            seen.add(row["name"])
            results.append(dict(row))
            if len(results) >= limit:
                break

    return results
