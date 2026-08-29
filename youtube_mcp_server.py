"""YouTube 레시피 조회용 MCP 서버.

디저트 이름으로 YouTube Data API v3를 검색해, 관련 영상의 제목/채널/설명(주로 이 안에
재료 목록과 분량이 적혀 있음)을 반환한다. 영상 자체(자막)는 건드리지 않고 메타데이터만 가져온다.

사용자가 신뢰하는 베이킹 채널 3곳을 우선 검색하고, 거기서 결과가 없을 때만 전체 YouTube를
대상으로 일반 검색한다.

agent.py가 이 스크립트를 서브프로세스로 띄워 stdio로 통신한다 (MCPServerStdio).
단독 실행(python youtube_mcp_server.py)도 가능하며, stdio MCP 서버로 동작한다.
"""
import os

import requests
from dotenv import load_dotenv
from mcp.server.mcpserver import MCPServer

load_dotenv()

YOUTUBE_API_KEY = os.environ.get("YOUTUBE_API_KEY")
SEARCH_URL = "https://www.googleapis.com/youtube/v3/search"
VIDEOS_URL = "https://www.googleapis.com/youtube/v3/videos"

# 우선 검색할 베이킹 채널 (채널 핸들 -> 채널 ID는 channels.list?forHandle=... 로 한 번 조회해서 고정).
PRIORITY_CHANNELS = {
    "UCh7eZRa60GaY719mThEuakQ": "J'adore자도르",
    "UCtby6rJtBGgUm-2oD_E7bzw": "Cooking tree 쿠킹트리",
    "UChfxoByZrwg2Qu0pY_Qv9kA": "진영 Jinyeong",
}

mcp = MCPServer(name="youtube-recipe")

# YouTube의 검색 관련도 랭킹은 "기본"류 단어를 강하게 반영하지 않아서, 검색어만 바꿔서는
# "마들렌"을 물었을 때 특정 맛(레몬 등) 영상이 상위로 뽑히는 걸 막기 어렵다. 그래서 검색으로
# 넓게 후보를 모은 뒤, 요청한 맛/기본 여부와 제목이 얼마나 맞는지로 결과를 직접 재정렬한다.
_BASIC_SYNONYMS = ["기본", "클래식", "플레인", "오리지널", "베이직"]


def _normalize(text: str) -> str:
    return text.replace(" ", "").lower()


def _rank_videos(videos: list[dict], dessert_name: str) -> list[dict]:
    norm_query = _normalize(dessert_name)
    wants_basic = "기본" in dessert_name

    def score(video: dict) -> int:
        s = 0
        if norm_query in _normalize(video["title"]):
            s += 2
        if wants_basic and any(word in video["title"] for word in _BASIC_SYNONYMS):
            s += 2
        return s

    return sorted(videos, key=score, reverse=True)


def _search_video_ids(query: str, channel_id: str | None = None, max_results: int = 3) -> list[str]:
    params = {
        "key": YOUTUBE_API_KEY,
        "q": query,
        "part": "snippet",
        "type": "video",
        "maxResults": max_results,
        "relevanceLanguage": "ko",
    }
    if channel_id:
        params["channelId"] = channel_id

    resp = requests.get(SEARCH_URL, params=params, timeout=10)
    if not resp.ok:
        return []
    items = resp.json().get("items", [])
    return [item["id"]["videoId"] for item in items if "videoId" in item.get("id", {})]


def _fetch_video_details(video_ids: list[str]) -> list[dict]:
    if not video_ids:
        return []
    resp = requests.get(
        VIDEOS_URL,
        params={"key": YOUTUBE_API_KEY, "id": ",".join(video_ids), "part": "snippet"},
        timeout=10,
    )
    if not resp.ok:
        return []
    videos = []
    for video in resp.json().get("items", []):
        snippet = video["snippet"]
        videos.append(
            {
                "title": snippet["title"],
                "channel": snippet["channelTitle"],
                "description": snippet["description"],
                "url": f"https://www.youtube.com/watch?v={video['id']}",
            }
        )
    return videos


@mcp.tool()
def get_recipe_from_youtube(dessert_name: str) -> dict:
    """디저트 이름으로 YouTube에서 레시피 영상을 검색해 상위 후보들의 제목/채널/설명을 반환한다.

    신뢰할 수 있는 베이킹 채널 3곳(J'adore자도르, Cooking tree 쿠킹트리, 진영 Jinyeong)을
    먼저 검색하고, 그 채널들에 관련 영상이 없을 때만 YouTube 전체를 대상으로 일반 검색한다.
    반환된 videos는 이미 우선순위가 반영된 순서이므로 그중 첫 번째를 기본으로 쓰면 된다.

    설명(description)란에 재료 목록과 분량이 적혀 있는 경우가 많으므로, 그 텍스트에서
    재료명과 분량을 읽어내는 데 사용한다. 영상을 재생하거나 자막을 가져오지는 않는다.

    Args:
        dessert_name: 레시피를 찾을 디저트 이름 (예: "마들렌", "휘낭시에").
    """
    if not YOUTUBE_API_KEY:
        return {"error": "YOUTUBE_API_KEY 환경변수가 설정되어 있지 않습니다.", "videos": []}

    query = f"{dessert_name} 레시피"

    priority_video_ids: list[str] = []
    for channel_id in PRIORITY_CHANNELS:
        priority_video_ids.extend(_search_video_ids(query, channel_id=channel_id, max_results=5))

    if priority_video_ids:
        videos = _fetch_video_details(priority_video_ids)
        if videos:
            ranked = _rank_videos(videos, dessert_name)[:5]
            return {"videos": ranked, "source": "priority_channels"}

    general_video_ids = _search_video_ids(query, max_results=5)
    videos = _fetch_video_details(general_video_ids)
    ranked = _rank_videos(videos, dessert_name)[:5]
    return {"videos": ranked, "source": "general_search"}


if __name__ == "__main__":
    mcp.run()
