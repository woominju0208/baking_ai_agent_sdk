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


# 상품명 표기가 사용자가 흔히 쓰는 재료 표현과 다른 경우가 있어(예: "아몬드가루" <-> 실제 상품명 "아몬드분말"),
# LIKE 매칭이 빗나가지 않도록 자주 섞여 쓰이는 표기를 함께 검색한다.
_SYNONYM_PAIRS = [("가루", "분말"), ("생크림", "휘핑크림")]


def _expand_synonyms(term: str) -> list[str]:
    variants = {term}
    for a, b in _SYNONYM_PAIRS:
        if a in term:
            variants.add(term.replace(a, b))
        if b in term:
            variants.add(term.replace(b, a))
    return list(variants)


def search_products(conn: psycopg2.extensions.connection, query: str, limit: int = 5) -> list[dict]:
    """상품명 LIKE 검색 후 단가(단가 없는 상품은 후순위) -> 가격 순으로 정렬해 반환한다.

    품절 상품은 결과에서 아예 제외한다 — 대신 다음으로 단가가 낮은 재고 있는 상품이
    자연스럽게 그 자리를 채운다.

    베이킹에서는 가염 재료(버터 등)가 명시적으로 요청되지 않는 한 기본적으로 배제한다.
    상품명 태그 관례상 "(가염)"이 붙지 않은 상품은 사실상 무염이므로, "무염"을 요구하는 대신
    "가염"이 명시된 상품만 걸러내는 방식이 더 정확하다.
    """
    wants_salted = "가염" in query or "유염" in query
    # "가염버터"처럼 붙여 쓰면 상품명("...버터250g(가염)")과 연속된 문자열이 아니어서
    # LIKE 매칭이 실패하므로, 명시적으로 요청된 경우 소금 키워드는 떼고 핵심어로만 검색한다.
    search_term = query.replace("가염", "").replace("유염", "").strip() if wants_salted else query
    search_term = search_term or query

    search_terms = _expand_synonyms(search_term)
    like_clause = " OR ".join(["name LIKE %s"] * len(search_terms))
    sql = f"SELECT name, price, unit_price, unit_type, url, category FROM products WHERE ({like_clause}) AND sold_out = FALSE"
    params: list = [f"%{t}%" for t in search_terms]

    if not wants_salted:
        # psycopg2는 %s 자리표시자를 쓰므로 리터럴 '%가염%'을 SQL 문자열에 직접 박으면 안 되고
        # 반드시 파라미터로 바인딩해야 한다 (직접 박으면 '%' 문자가 포맷 문자로 오인돼 깨진다).
        sql += " AND name NOT LIKE %s AND name NOT LIKE %s"
        params.extend(["%가염%", "%유염%"])

    sql += " ORDER BY (unit_price IS NULL) ASC, unit_price ASC, price ASC LIMIT %s"
    params.append(limit)

    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(sql, params)
        rows = cur.fetchall()
    return [dict(row) for row in rows]
