"""사용자와 상호작용하는 CLI 에이전트.

디저트 이름을 입력받아:
  1) youtube MCP 서버(get_recipe_from_youtube)로 실제 레시피 영상의 제목/설명을 찾아
     표준 재료 목록(재료명 + 분량)을 조사하고, 실패하면 WebSearchTool로 폴백하고
  2) search_ingredient 툴로 PostgreSQL(Supabase) DB만 조회하고 (베이킹스쿨 쪽은 실시간 웹 크롤링 없음)
  3) 결과를 재료명/추천 상품/가격/링크 표로 출력한다.

실행: python agent.py 마들렌
"""
import asyncio
import os
import re
import sys

from pathlib import Path
from typing import Any

from agents import Agent, RunContextWrapper, Runner, WebSearchTool, function_tool
from agents.mcp import MCPServerStdio
from dotenv import load_dotenv

from db import get_connection, init_db, search_products

load_dotenv()

MODEL = os.environ.get("OPENAI_MODEL", "gpt-5.6-luna")
YOUTUBE_MCP_SCRIPT = str(Path(__file__).parent / "youtube_mcp_server.py")

# 시작 시 DB 스키마만 준비해둔다. 실제 조회 커넥션은 툴 호출마다 새로 연다 —
# openai-agents SDK는 동기 툴 함수를 asyncio.to_thread로 별도 스레드에서 실행하므로
# DB 커넥션을 스레드 간에 공유할 수 없다.
init_db(get_connection())


def _search_ingredient_error(ctx: RunContextWrapper[Any], error: Exception) -> str:
    print(f"[search_ingredient 오류] {type(error).__name__}: {error}", file=sys.stderr)
    return "로컬 DB 조회 중 오류가 발생했습니다. 이 재료는 결과에서 '조회 오류'로 표시하고 나머지 재료는 계속 진행하세요."


@function_tool(failure_error_function=_search_ingredient_error)
def search_ingredient(query: str) -> list[dict]:
    """PostgreSQL(Supabase) DB에서 재료명으로 상품을 검색해 단가가 낮은 순(단가 정보가 없으면 가격순)으로
    최대 8개 반환한다. 실시간 웹 크롤링은 하지 않으며, 사전에 인덱싱된 상품만 대상으로 한다.
    후보가 없으면 빈 리스트를 반환한다 (해당 카테고리가 아직 미수집일 수 있음).

    가염/무염, 토핑용/반죽용처럼 용도가 다른 변형을 필터링하지 않고 그대로 반환하므로,
    반환된 각 상품의 전체 이름(괄호 안 설명 포함)을 직접 읽고 레시피 맥락에 맞는 걸 판단해서
    골라야 한다. 반드시 단가가 가장 낮은 걸 기계적으로 고르지 말 것.

    Args:
        query: 검색할 재료명 핵심 단어. 브랜드/수식어를 뺀 짧은 한글 단어를 쓴다
            (예: "박력분", "버터", "설탕", "소금").
    """
    conn = get_connection()
    try:
        return search_products(conn, query, limit=8)
    finally:
        conn.close()


INSTRUCTIONS = """\
너는 베이킹 재료 가성비 추천 에이전트다. 사용자가 디저트/제품 이름만 입력하면 다음을 수행한다.

1. 먼저 get_recipe_from_youtube 툴로 레시피를 찾는다. 사용자가 입력한 이름에 맛/변형이 이미
   포함돼 있으면(예: "레몬마들렌", "초코마들렌") dessert_name에 그 이름을 그대로 넘긴다.
   반대로 사용자가 맛/변형 없이 디저트 종류만 입력했으면(예: "마들렌") dessert_name에 "기본"을
   덧붙여서 넘긴다(예: "기본 마들렌") — 특정 맛이 아니라 기본/클래식 버전을 우선 찾기 위함이다.
   반환된 영상들의 description(설명란) 텍스트를 읽어서 재료명과 분량을 뽑아낸다 (설명란에 재료
   목록이 적혀있는 경우가 많다). 영상을 재생하거나 자막을 볼 필요는 없다.
   - 여러 영상의 설명에 재료가 나오면, 사용자가 요청한 맛/변형(또는 기본)과 가장 가까운 것을 고른다.
   - error가 반환되거나 videos가 비어있거나, 설명란에서 재료를 찾을 수 없으면 web_search 툴로
     "{디저트명} 레시피"를 검색해 폴백한다.
   - 절대 네 기억만으로 재료 목록을 추측하지 말고, 반드시 get_recipe_from_youtube나 web_search
     결과에 실제로 나온 재료/분량을 근거로 삼는다. 둘 다 실패했을 때만 아는 지식으로 보완한다.
2. 각 재료마다 반드시 search_ingredient 툴을 호출해 로컬 DB에서 후보 상품을 조회한다.
   검색어는 재료명에서 브랜드/수식어를 뺀 핵심 단어(예: "박력분", "버터", "베이킹파우더")로 짧게 입력한다.
3. 반환된 후보 상품명을 직접 읽고 레시피 맥락에 맞는 걸 고른다. 상품명 괄호 안에 용도를 암시하는
   표기(가염/유염, 토핑용, 코팅용, 데코용 등)가 있으면 레시피가 그 용도를 실제로 요구하는지 판단한다.
   - 예: 소금이 반죽에 소량(1~5g 정도) 들어가는 일반적인 경우라면 "펄솔트"(굵은 토핑용 소금, 소금빵/
     프레첼/솔티카라멜/쿠키 표면에 뿌리는 용도)는 피하고 일반 소금을 고른다. 반대로 레시피가 실제로
     토핑/장식용 굵은 소금을 요구하면(소금빵 등) 펄솔트를 고른다.
   - 예: 베이킹은 기본이 무염이므로 레시피가 가염을 명시하지 않는 한 "가염"/"유염" 표기가 없는
     버터를 고른다.
   그렇게 용도가 맞는 후보들 중에서 unit_price(단가)가 가장 낮은 것을 추천한다. unit_price가
   모두 없으면 price(가격)가 가장 낮은 상품을 추천한다. 단가만 보고 기계적으로 1등을 고르지 말 것.
   후보가 비어 있으면 "로컬 DB 미수집"이라고 표시한다. (현재 분말류/버터·생크림/설탕·소금/향료·오일·팽창·첨가/
   견과류·건조과일·마지판/초콜릿/색소/앙금·잼/치즈 카테고리만 수집됨. 계란, 레몬 등 신선·냉장 식자재는
   이 쇼핑몰이 취급하지 않아 앞으로도 채워지지 않는다)
4. 마지막에 아래 형식의 마크다운 표로 결과를 출력한다.

   | 재료 | 필요 분량(레시피 기준) | 추천 상품 | 가격 | 링크 |
   |---|---|---|---|---|

5. 표 위나 아래에 참고한 레시피 출처(영상 제목/채널명 또는 사이트명)를 짧게 언급하고, 다음 안내 문구를
   반드시 덧붙인다:
   "※ 분량은 참고한 레시피 기준값이며, 출처나 조리법에 따라 실제와 다를 수 있습니다."
"""


def build_agent(youtube_server: MCPServerStdio) -> Agent:
    return Agent(
        name="BakingIngredientAdvisor",
        instructions=INSTRUCTIONS,
        tools=[WebSearchTool(), search_ingredient],
        mcp_servers=[youtube_server],
        model=MODEL,
    )


# WebSearchTool 결과에 모델이 가끔 내부 인용 마커를 사람이 읽는 텍스트에 그대로 흘려보낼 때가 있어
# (마크다운 링크로 정리하지 않고), 출력 직전에 걸러낸다. 실제로는 "citeturn0search0"처럼 보이지만
# 그 사이사이에 눈에 안 보이는 유니코드 Private Use Area 문자(U+E000~U+F8FF)가 섞여 있어서
# 먼저 그 문자들을 지운 뒤에 남은 "cite...turn0search0..." 패턴을 지운다.
_PUA_RE = re.compile(r"[-]")
_CITATION_MARKER_RE = re.compile(r"cite(?:turn\d+(?:search|news)\d+)+")


def _clean_output(text: str) -> str:
    text = _PUA_RE.sub("", text)
    return _CITATION_MARKER_RE.sub("", text)


async def main() -> None:
    if not os.environ.get("OPENAI_API_KEY"):
        print("OPENAI_API_KEY 환경변수가 설정되어 있지 않습니다. .env 파일을 확인하세요.")
        sys.exit(1)

    dessert = " ".join(sys.argv[1:]).strip()
    if not dessert:
        dessert = input("만들고 싶은 디저트 이름을 입력하세요 (예: 마들렌): ").strip()
    if not dessert:
        print("디저트 이름이 필요합니다.")
        sys.exit(1)

    async with MCPServerStdio(
        name="youtube-recipe",
        params={"command": sys.executable, "args": [YOUTUBE_MCP_SCRIPT]},
    ) as youtube_server:
        agent = build_agent(youtube_server)
        result = await Runner.run(agent, f"'{dessert}' 만들 때 필요한 재료의 가성비 좋은 상품을 추천해줘.")
        print(_clean_output(result.final_output))


if __name__ == "__main__":
    asyncio.run(main())
