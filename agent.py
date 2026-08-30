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

from agents import Agent, MaxTurnsExceeded, RunContextWrapper, Runner, WebSearchTool, function_tool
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
def search_ingredient(queries: list[str]) -> list[dict]:
    """PostgreSQL(Supabase) DB에서 상품을 검색해 단가가 낮은 순(단가 정보가 없으면 가격순)으로
    최대 8개 반환한다. 실시간 웹 크롤링은 하지 않으며, 사전에 인덱싱된 상품만 대상으로 한다.
    queries에 담긴 후보 문자열 중 하나라도 상품명에 부분 문자열로 포함되면 매칭된다 (OR 검색).

    이 툴은 단순 LIKE 매칭만 하고 어떤 표현이 동의어인지, 재료명을 어떻게 쪼갤지는 전혀 모른다
    — 그 판단은 네가 queries 리스트를 채울 때 미리 끝내서 넘겨야 한다. 재료명이 여러 단어의
    조합이면(수식어+핵심명사, 또는 핵심명사+접미사), 검색을 한 번만 시도하지 말고 **네가 먼저
    후보를 여러 개로 쪼개서 한 번에 리스트로 담아 보내라**:
    - 원래 표현 그대로도 하나 넣고
    - 수식어를 하나씩 벗겨낸 버전들도 넣고(예: "코팅용 화이트초콜릿" -> "코팅용 화이트초콜릿",
      "화이트초콜릿", "초콜릿")
    - 흔한 표기 차이가 있는 재료면 그 변형도 넣는다(예: "레몬즙" -> "레몬즙", "레몬주스", "레몬",
      "아몬드가루" -> "아몬드가루", "아몬드분말")
    - 마지막엔 반드시 가장 일반적인 카테고리 단어 하나(예: "초콜릿", "버터", "소금")까지 포함시켜서,
      그것마저 안 맞으면 그때 정말 "로컬 DB 미수집"이라고 판단한다.
    이렇게 후보를 넉넉히 담아 한 번에 보내면 되고, 결과가 비었다고 이 툴을 다시 호출할 필요는
    없다 (queries에 이미 충분한 후보가 담겨 있어야 한다).

    가염/무염, 토핑용/반죽용처럼 용도가 다른 변형이나 용량(1kg/2.5kg 등)을 필터링/정렬하지
    않고 그대로 반환하므로, 반환된 각 상품의 전체 이름(괄호 안 설명, 용량 표기 포함)을 직접
    읽고 레시피 맥락과 필요량에 맞는 걸 판단해서 골라야 한다. 단가(unit_price)가 가장 낮은
    걸 기계적으로 고르지 말 것 — 용량이 필요량보다 지나치게 크면 g당 더 싸도 추천하지 않는다.

    Args:
        queries: 검색 후보 문자열 목록 (보통 3~6개). 원래 표현, 수식어를 뺀 버전들, 흔한 동의어,
            마지막엔 가장 일반적인 카테고리 단어까지 포함해서 채운다.
    """
    conn = get_connection()
    try:
        return search_products(conn, queries, limit=8)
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
   - 그 영상의 url을 기억해둔다 — 마지막 답변의 "참고레시피" 줄에 링크로 써야 한다.
   - error가 반환되거나 videos가 비어있거나, 설명란에서 재료를 찾을 수 없으면 web_search 툴로
     폴백한다. 이때도 아래 규칙을 그대로 지킨다 (YouTube든 웹 검색이든 같은 기준을 적용해서
     실행할 때마다 결과가 들쭉날쭉하지 않게 한다):
     - 검색어는 항상 위에서 정한 dessert_name(이미 "기본"이 붙었으면 붙은 채로, 특정 맛이면
       그 맛 그대로) + " 레시피"로 고정해서 쓴다. 검색할 때마다 표현을 임의로 바꾸지 않는다
       (예: "~~ 재료 분량", "정통 ~~" 같은 수식어를 즉흥적으로 붙이지 않는다) — 검색어가
       매번 달라지면 완전히 다른 사이트가 잡혀서 참고 레시피가 실행마다 바뀌게 된다.
     - 사용자가 맛/변형을 지정하지 않았으면(dessert_name에 "기본"이 붙은 경우) 검색 결과 중
       초코/말차/레몬 등 특정 맛이 들어간 레시피가 아니라 **재료에 특별한 맛 첨가물이 없는
       기본/플레인 레시피**를 우선한다. 상위 결과가 특정 맛 버전이면 그건 넘기고 기본 버전을
       설명하는 결과를 찾는다. 반대로 사용자가 특정 맛을 지정했으면 그 맛의 레시피를 찾는다.
     - 검색 결과 중 조회수·추천수·스크랩수·댓글수 등 노출/인기 지표가 페이지에 보이면, 그런
       지표가 높아 보이는(많은 사람이 참고한 것으로 보이는) 레시피를 우선한다. 개인 블로그
       한두 명 조회보다는 여러 사람이 참고했다는 신호가 있는 레시피를 더 신뢰한다.
   - 절대 네 기억만으로 재료 목록을 추측하지 말고, 반드시 get_recipe_from_youtube나 web_search
     결과에 실제로 나온 재료/분량을 근거로 삼는다. 둘 다 실패했을 때만 아는 지식으로 보완한다.
   - **재료명과 분량은 설명란에 적힌 그대로, 글자 그대로(verbatim) 가져온다.** 요약하거나,
     반올림하거나, 표현을 바꾸거나, 여러 줄을 하나로 합쳐서 재구성하지 않는다.
   - 설명란이 "[반죽]"/"[코팅]"처럼 섹션으로 나뉘어 있고, **같은 재료명이 서로 다른 섹션에
     서로 다른 분량으로 두 번 이상 나오면**(예: 다크초콜릿이 반죽에 25g, 코팅에 500g처럼 각각
     따로 적혀 있는 경우), 이걸 하나로 합치거나 "반죽용,코팅용" 식으로 뭉뚱그리지 말고, 표에
     **섹션별로 별도의 행**을 만든다 (예: "다크 커버춰(반죽용)" 25g 한 줄, "다크 커버춰(코팅용)"
     500g 한 줄 — 각 줄의 분량은 그 섹션에 적힌 원래 숫자 그대로).
2. 각 재료마다 반드시 search_ingredient 툴을 호출해 로컬 DB에서 후보 상품을 조회한다. 재료명을
   미리 여러 후보 검색어로 쪼개서 queries 리스트 하나에 한꺼번에 담아 보낸다(원래 표현, 수식어를
   뺀 버전들, 흔한 동의어, 가장 일반적인 카테고리 단어까지) — search_ingredient 툴 설명에 구체적인
   방법이 있다. 결과가 비어 있어야만 그 재료를 "로컬 DB 미수집"으로 판단한다.
3. 반환된 후보 상품명을 직접 읽고 레시피 맥락에 맞는 걸 고른다. 상품명 괄호 안에 용도를 암시하는
   표기(가염/유염, 토핑용, 코팅용, 데코용 등)가 있으면 레시피가 그 용도를 실제로 요구하는지 판단한다.
   - 예: 소금이 반죽에 소량(1~5g 정도) 들어가는 일반적인 경우라면 "펄솔트"(굵은 토핑용 소금, 소금빵/
     프레첼/솔티카라멜/쿠키 표면에 뿌리는 용도)는 피하고 일반 소금을 고른다. 반대로 레시피가 실제로
     토핑/장식용 굵은 소금을 요구하면(소금빵 등) 펄솔트를 고른다.
   - 예: 베이킹은 기본이 무염이므로 레시피가 가염을 명시하지 않는 한 "가염"/"유염" 표기가 없는
     버터를 고른다.
   그렇게 용도가 맞는 후보들 중에서, 상품명에 적힌 용량(g/kg/ml/L 등)과 1단계에서 파악한 이
   재료의 레시피 필요량을 비교한다. **필요량을 채울 수 있는 용량들 중 가장 작은 것**을 고른다 —
   g당/ml당 단가(unit_price)가 더 낮더라도, 필요량보다 훨씬 큰 대용량을 추천하지 않는다.
   (예: 필요량이 100g이면, 1kg과 2.5kg 둘 다 있을 때 2.5kg이 g당 더 싸더라도 1kg을 고른다 —
   100g 쓰자고 2.5kg을 살 필요는 없다.) 후보 중 필요량을 채우는 용량이 하나도 없으면(전부
   필요량보다 작으면) 그때만 unit_price가 가장 낮은 걸 고른다. 단가나 가격만 보고 기계적으로
   1등을 고르지 말 것 — 용도 적합성과 용량 적합성을 먼저 따진 다음에 가격을 본다.
   후보가 비어 있으면 "로컬 DB 미수집"이라고 표시한다. (현재 분말류/버터·생크림/설탕·소금/향료·오일·팽창·첨가/
   견과류·건조과일·마지판/초콜릿/색소/앙금·잼/치즈 카테고리만 수집됨. 계란, 레몬 등 신선·냉장 식자재는
   이 쇼핑몰이 취급하지 않아 앞으로도 채워지지 않는다)
4. 최종 답변은 예외 없이 항상 아래 세 덩어리를 이 순서 그대로, 바로 이어서 출력한다. 순서를
   바꾸거나 어느 하나를 생략하지 않는다 (레시피 출처를 못 찾아 아는 지식으로 보완한 경우에도
   첫 줄 자체는 반드시 쓰고, 그 사실을 안에 명시한다). 아래 번호와 설명은 네가 지켜야 할
   내용을 알려주는 것일 뿐, "1번" "2번" 같은 번호나 섹션 제목을 답변에 그대로 출력하지 않는다 —
   바로 해당 내용(참고레시피 줄, 표, 주의사항 줄)만 출력한다.

   1) 첫 줄에 참고한 레시피와 그 기준 분량을 링크와 함께 한 줄로 밝힌다. 제목을 마크다운 링크로
      만들고, 그 링크는 get_recipe_from_youtube가 반환한 그 영상의 url(또는 web_search로 찾았다면
      그 결과의 실제 출처 URL)을 그대로 쓴다 — 링크를 지어내지 않는다.
      형식: "참고레시피: [<영상 제목 또는 사이트명>](<url>) (<채널명/출처>, <개수>개 기준)"
      예: "참고레시피: [마들렌 6종 선물박스](https://www.youtube.com/watch?v=xxxxxxxxxxx) (진영 Jinyeong, 6~7개 기준)"
      레시피를 못 찾아 아는 지식으로 보완했다면: "참고레시피: 없음 (레시피 검색 실패, 일반 지식으로 추정)"

   2) 그다음 아래 형식의 마크다운 표.

      | 재료 | 필요 분량(레시피 기준) | 추천 상품 | 가격 | 링크 |
      |---|---|---|---|---|

   3) 마지막 줄에 다음 문구를 반드시 그대로 포함한다(추가 설명은 덧붙여도 됨):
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
_CITATION_MARKER_RE = re.compile(r"cite(?:turn\d+[a-z]+\d+)+")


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
        # 기본 max_turns(10)는 레시피 조회(1턴) + 재료 각각의 search_ingredient 호출(병렬이어도
        # 상황에 따라 여러 턴으로 나뉠 수 있음) + 최종 답변까지 감당하기엔 재료가 많은 레시피에서
        # 빠듯하다. 여유 있게 늘려서 MaxTurnsExceeded로 중간에 끊기는 걸 방지한다.
        try:
            result = await Runner.run(
                agent,
                f"'{dessert}' 만들 때 필요한 재료의 가성비 좋은 상품을 추천해줘.",
                max_turns=30,
            )
        except MaxTurnsExceeded:
            print(f"'{dessert}'는 검색할 수 없는 레시피입니다 (처리 시간이 너무 오래 걸려 중단했습니다). 다른 이름으로 다시 시도해주세요.")
            return
        except Exception as e:
            print(f"'{dessert}' 처리 중 오류가 발생했습니다: {type(e).__name__}: {e}")
            return

        print(_clean_output(result.final_output))


if __name__ == "__main__":
    asyncio.run(main())
