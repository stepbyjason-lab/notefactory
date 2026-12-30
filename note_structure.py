"""note_structure.py — 입력 종류 무관 계층 노트 구조 계약 및 순수 파싱·진단 헬퍼.

이 모듈은 Python 표준 라이브러리만 사용하며 `free_llm`·`note_pipe`·`sipher`·
`note_harness`·`source_kind`에 의존하지 않는다. 추후 `video-note` 등 다른 소비자가
이 파일 하나만 그대로 복사·이식해 동일한 노트 구조 계약과 검사 기준을 쓸 수 있다.

노트 뼈대 계약:
    **주제: <한 문장>**

    - **키워드**: 설명
      - **서브키워드**: 설명

- 아래 항목은 항상 바로 위 항목을 설명한다. 깊이는 제한하지 않는다.
- 주제를 잡지 못하면 노트를 내지 않고 `NO_TOPIC_SENTINEL`을 출력해 실패로 알린다.
- 깊이·키워드 개수·고정 절 이름을 숫자나 목록으로 강제하지 않는다.
"""

from __future__ import annotations

import re
from typing import Any, Mapping, Sequence

#: 원문에서 핵심 주제를 잡지 못했을 때 모델이 노트 대신 출력하는 실패 표지.
NO_TOPIC_SENTINEL = "<!-- note-status: no-topic -->"

NO_TOPIC_SENTINEL_RE = re.compile(
    r"<!--\s*note-status\s*:\s*no-topic\s*-->",
    re.IGNORECASE,
)

#: 코드펜스 여닫기(닫힌 펜스만 제거하며, 미닫힌 펜스는 EOF까지 버리지 않는다).
_OPEN_FENCE_RE = re.compile(r"^[ \t]*(?P<fence>`{3,}|~{3,})(?P<info>[^\n]*)$")

#: `**주제: <한 문장>**` 또는 `**주제**: <한 문장>` 줄.
TOPIC_LINE_RE = re.compile(
    r"^[ \t]*(?:\*\*주제[ \t]*[:：][ \t]*(?P<t1>.+?)[ \t]*\*\*|\*\*주제\*\*[ \t]*[:：][ \t]*(?P<t2>.+?))[ \t]*$"
)

#: 마크다운 제목(`#` ~ `######`).
_HEADING_RE = re.compile(r"^(?P<hashes>#{1,6})[ \t]+(?P<title>.+?)[ \t]*$")

#: 목록 줄(깊이 제한 없음 — 들여쓰기 길이 그대로 읽는다).
_BULLET_LINE_RE = re.compile(r"^(?P<indent>[ \t]*)(?:[-*+]|\d+[.)])[ \t]+(?P<content>.+)$")

#: 목록 항목 선두의 볼드 키워드(`- **키워드**: 설명`, `- **키워드:** 설명`, `- **키워드** (부가)`, `- **키워드**`).
_BOLD_KEYWORD_RE = re.compile(
    r"^\*\*(?P<keyword>[^*\n]+?)"
    r"(?:[ \t]*[:：]\*\*[ \t]*(?P<desc_in>.*)"
    r"|\*\*(?:[ \t]*[:：—–-][ \t]*(?P<desc>.*)|[ \t]*(?P<tail>.*)))$"
)

#: 일반 `키워드: 설명` 목록 줄 판별(URL의 `https://` 콜론은 제외).
_PLAIN_DESC_SEP_RE = re.compile(
    r"(?<!https)(?<!http)[ \t]*[:：][ \t]+(?P<desc>\S.*)"
    r"|[ \t]+[—–-][ \t]+(?P<desc2>\S.*)"
)

#: 메타데이터 줄로 간주해 본문·키워드·주제 집계에서 빼는 표지.
#: 본문 `**참고:**` / `- **참고**:`는 보존하고 인용 줄 `> 참고:`만 별도 처리한다.
_PROVENANCE_BOLD_LABELS = frozenset({"출처", "게시일", "작성일"})
_PROVENANCE_BOLD_LINE_RE = re.compile(
    r"^[ \t]*\*\*(?:출처|게시일|작성일)[ \t]*[:：]\*\*"
    r"|^[ \t]*\*\*(?:출처|게시일|작성일)[ \t]*\*\*[ \t]*[:：]"
)
_MISSING_ITEMS_LINE_RE = re.compile(
    r"^[ \t]*원문에서[ \t]+다루지[ \t]+않은[ \t]+사항[ \t]*[:：][ \t]*(?P<items>.*?)[ \t]*$"
)
_MISSING_ITEMS_SPLIT_RE = re.compile(r"(?:[,，](?!\d)|(?<!\d)[,，])|[;；]|[ \t]+·[ \t]+")
_LEADING_META_COMMENT_RE = re.compile(
    r"[ \t]*<!--\s*(?:source-block-density|stt-normalizations)\s*:[\s\S]*?-->",
    re.IGNORECASE,
)
_ASCII_META_LINE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*:\s*.*$")
_QUOTE_NOTE_RE = re.compile(r"^[ \t]*>[ \t]*참고\s*[:：]")

#: 입력 종류와 무관하게 재사용 가능한 계층 노트 구조 지시문 블록.
#: 특정 검체 어휘·깊이/키워드 개수 숫자·고정 절 목록을 두지 않는다.
HIERARCHICAL_STRUCTURE_CONTRACT = (
    "## 계층 노트 구조 계약 (주제 제목 · 출처 · 주제 → 키워드 → 서브키워드 → 설명)\n\n"
    "1. **주제에서 지은 제목과 출처 줄**: 원문에 핵심 주제가 잡히면 맨 위에 `# <제목>`과 "
    "`**출처:** <만든 사람> · <원래 제목(주제 제목과 다를 때)> · <원문 주소(있을 때만)> · <날짜(있을 때만)>` "
    "줄을 두고(없는 항목은 생략·창작 금지), 그 아래 `**주제: <한 문장>**`을 씁니다. "
    "제목은 원제목을 옮기지 말고 무엇에 대한 노트인지 바로 보이게 주제에서 짓습니다(번호 중복·자극 제목 금지). "
    "주제를 잡을 수 없으면 노트를 지어내지 말고 첫 줄에 정확히 "
    f"`{NO_TOPIC_SENTINEL}`를 쓰고 다음 줄에 짧은 사유만 출력하십시오.\n"
    "2. **주제 수 판정 및 들여쓴 계층**: 핵심 주제가 하나인지 여럿인지 먼저 정합니다. "
    "주제가 **하나**면 `##` 없이 `**주제: <한 문장>**`만 세우고, 독립 주제가 **여럿**이면 각 주제 블록 앞에 `## <짧은 주제 제목>`을 한 번 붙여 구분한 뒤 `**주제: <한 문장>**`을 씁니다. "
    "그 아래 `- **키워드**: 설명` → `  - **서브키워드**: 설명`으로 내려가고, 한 불릿에 서로 다른 세부 사실·조건·수치·단계가 뭉치면 "
    "갈리는 내용마다 서브키워드로 한 번 더 내립니다(깊이·줄 길이·개수 숫자 강제 없음; 아래 항목은 항상 바로 위 항목을 설명).\n"
    "3. **전수 보존 + 한자리에 모으기**: 강사·저자가 말한 내용을 대부분 받아 적어 제자리에 구조화합니다. "
    "표현을 다듬을 때 줄여도 되는 것은 되풀이된 말, 뜻이 아예 안 통하는 받아쓰기 조각, 습관적인 화자 껍데기(`강사는 ~라고 말한다`, `(강사의 견해)` 남발)뿐이며, "
    "사례(종목·예시·장면)·숫자·조건·예외·까닭(이유)과 화자 스스로 헷갈린다고 밝힌 값·수치(헷갈려 했다는 뜻과 함께)는 절대 생략·압축하지 않고 남깁니다. "
    "한 키워드의 설명·기준·예시·복사용 자료는 그 키워드 아래 한자리에 모으고 중복하지 않습니다.\n"
    "4. **독자 관점 서술 (귀속 최소화 · 오청 조각 제거 · 누락 끝 한 줄)**: "
    "노트는 영상·화자가 아니라 주제를 씁니다. 본문에 `[t=...]` 시각 표시를 쓰지 마십시오. "
    "사실·기능·방법·단계·비교 결과는 바로 쓰고, 의견·예측·개인 경험·권고를 사실과 가르는 데 꼭 필요한 자리에만 누구 말인지 짧게 밝힙니다(키워드 머리 1회; 습관적 `화자는`/`강사는` 반복과 `(강사의 견해)` 꼬리표 금지). "
    "원문에 정의·계산식이 없는 용어에 문맥을 추론해 뜻풀이를 만들어 붙이지 말고, `원문에서 다루지 않은 사항:` 끝에 적은 용어를 본문에서 다시 정의해 앞뒤가 어긋나지 않게 점검합니다. "
    "거친 구어 전언 투(`~했네 마네`), 동어반복(`~하기 위해 만든`), 전사 메모 말투(`발화 시점`)는 뜻·사례·조건을 하나도 줄이지 않고 자연스러운 문어체(`~했다는 이야기`, `당시`/`현재`, `~할 목적으로 만든`)로 다듬습니다. "
    "앞뒤 문맥으로 뜻이 정해지는 받아쓰기 오청은 바른 말로 고쳐 쓰고(깨진 원문 조각을 그대로 옮기거나 괄호로 병기하지 않음), 앞뒤 문맥으로도 뜻이 아예 안 통하는(정해지지 않는) 깨진 받아쓰기 조각(범위·순서가 깨진 숫자 조각 등)은 `(확실하지 않음)`을 달아 본문에 남기지 말고 본문에서 빼고 노트 맨 아래 `원문에서 다루지 않은 사항:` 한 줄로 모읍니다. "
    "화자 스스로 멀쩡한 숫자를 말하며 헷갈린다고 밝힌 값·수치는 깨진 받아쓰기가 아니므로 빼지 말고 그 값과 함께 화자도 헷갈려 했다는 뜻을 같이 적습니다. "
    "`(확실하지 않음)`은 틀리면 독자가 손해 보는 숫자와 고유명사·이름에만 짧게 한 번 붙이고, 꾸미는 말(형용사·부사·관형어·서술어)에는 절대 붙이지 않습니다. "
    "관심 끌기 도입, 댓글·구독 요청, 출처 중계 말투(「영상은/설명란은」), 제작·대조 흔적(`(설명란 기준)`, `(전사 기준)`, `촬영 시점`, `앞선/뒷부분`, 미확인 서술, `> 참고:`), 홍보 링크(도서 구매·강의/멤버십·구독·SNS 홍보)는 넣지 마십시오. "
    "원문 내부 발언끼리 어긋난 수치·기준은 독자의 말로 **한 문장**만 간결히 알리고, 꼭 필요한 누락 사항(정의·기준 수치·연도·연결 방법·비용)은 본문 중간에 끼우지 말고 노트 맨 끝(`## 참고 링크` 바로 앞)에 짧은 한 줄(`원문에서 다루지 않은 사항: ...`)로 모읍니다.\n"
    "5. **링크 배치**: 키워드 직결 비홍보 링크는 그 키워드 아래에 클릭 가능 형태로 두고, "
    "주제가 여럿이고 전체 공통인 링크는 노트 맨 끝 `## 참고 링크` 한자리에 둡니다(고정 `## 링크와 원문 설명`·`## 한계` 절 금지).\n"
    "6. **뼈대 예시(형식 참고용 — 단일 주제는 `##` 생략)**:\n\n"
    "```markdown\n"
    "# <주제에서 지은 제목>\n\n"
    "**출처:** <만든 사람> · <원래 제목(다를 때)> · <날짜>\n\n"
    "**주제: <대상이 무엇인지 한 문장으로>**\n\n"
    "- **<상위 키워드>**\n"
    "  - **<서브키워드>**: <원문 전체로 채운 설명·기준·예시>\n"
    "  - **<조건·한계>**: <이 키워드를 쓰는 데 꼭 필요한 조건과 제약>\n"
    "```\n"
)


def _indent_width(indent: str) -> int:
    """들여쓰기 너비를 반환한다(탭은 스페이스 2칸으로 환산)."""
    return len(indent.expandtabs(2))


def _closed_fence_spans(lines: Sequence[str]) -> list[tuple[int, int]]:
    """닫힌(paired) 코드펜스 블록의 `(start_idx, end_idx)` 줄 범위 목록을 반환한다.

    미닫힌 펜스는 EOF까지 본문을 삼키지 않도록 포함하지 않는다.
    """
    spans: list[tuple[int, int]] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    start_idx = 0
    for idx, line in enumerate(lines):
        m = _OPEN_FENCE_RE.match(line.rstrip("\r\n"))
        if m is None:
            continue
        tok = m.group("fence")
        info = m.group("info")
        if not in_fence:
            in_fence = True
            fence_char = tok[0]
            fence_len = len(tok)
            start_idx = idx
        elif tok[0] == fence_char and len(tok) >= fence_len and not info.strip():
            spans.append((start_idx, idx + 1))
            in_fence = False
            fence_char = ""
            fence_len = 0
    return spans


_TS_BODY_TOKEN_RE = re.compile(r"\[t=[^\]]*\]")


def _find_closing_backticks(line: str, start: int, tick_len: int) -> int:
    """`start` 이후에서 길이가 정확히 `tick_len`인 닫는 백틱 run의 시작 인덱스를 반환한다."""
    n = len(line)
    needle = "`" * tick_len
    close = line.find(needle, start)
    while close != -1 and (
        (close > start and line[close - 1] == "`")
        or (close + tick_len < n and line[close + tick_len] == "`")
    ):
        close = line.find(needle, close + 1)
    return close


def _unwrap_ts_only_single_backtick_spans(line: str, sentinel: str) -> str:
    """단일 백틱 코드스팬 중 내부가 `sentinel`·공백·범위 구분자만인 것만 백틱을 벗긴다.

    인접한 일반 코드스팬(예: `` `foo` [t=00:01:02] `bar` ``)은 절대 병합하지 않는다.
    """
    only_re = re.compile(rf"^[ \t]*(?:{re.escape(sentinel)}(?:[ \t]*[~〜\-–,][ \t]*{re.escape(sentinel)})*)[ \t]*$")
    result: list[str] = []
    i = 0
    n = len(line)
    while i < n:
        if line[i] != "`":
            result.append(line[i])
            i += 1
            continue
        j = i
        while j < n and line[j] == "`":
            j += 1
        tick_len = j - i
        close = _find_closing_backticks(line, j, tick_len)
        if close == -1:
            result.append(line[i:j])
            i = j
            continue
        inner = line[j:close]
        if tick_len > 1 and sentinel in inner and "`" in inner:
            inner = _unwrap_ts_only_single_backtick_spans(inner, sentinel)
        if only_re.fullmatch(inner):
            result.append(sentinel)
        else:
            result.append(line[i : close + tick_len])
        i = close + tick_len
    return "".join(result)


def _clean_bold_pairs(text: str, sentinel: str) -> str:
    """코드스팬 밖의 `**`/`***` 토큰을 왼쪽부터 짝지어 빈 쌍 제거 및 내부 가장자리 sentinel 공백을 정리한다.

    인접 볼드(`**앞** [t=00:01] **뒤**`)는 닫는 `**`와 여는 `**`를 짝으로 구분하므로 병합되지 않으며,
    `**키워드 [t=00:01]**는`처럼 닫는 `**` 직전에 남은 sentinel 공백만 제거해 뒤 조사를 보존한다.
    이스케이프된 `\\**`는 제외하고, 앞뒤가 모두 공백·줄 경계인 독립 리터럴 `**`는 사이가 공백·sentinel뿐인
    빈 쌍일 때만 제거하며 그 외에는 리터럴로 유지한다.
    """
    if "**" not in text or sentinel not in text:
        return text
    tokens: list[tuple[int, int, bool]] = []
    i = 0
    n = len(text)
    while i < n:
        if text[i] == "`":
            j = i
            while j < n and text[j] == "`":
                j += 1
            tick_len = j - i
            close = _find_closing_backticks(text, j, tick_len)
            i = close + tick_len if close != -1 else j
            continue
        if text[i] == "*":
            j = i
            while j < n and text[j] == "*":
                j += 1
            run_len = j - i
            bs = 0
            k = i - 1
            while k >= 0 and text[k] == "\\":
                bs += 1
                k -= 1
            if bs % 2 == 0 and run_len in (2, 3):
                prev_is_space = i == 0 or text[i - 1].isspace()
                next_is_space = j == n or text[j].isspace()
                tokens.append((i, j, prev_is_space and next_is_space))
            i = j
            continue
        i += 1
    if len(tokens) < 2:
        return text

    s_esc = re.escape(sentinel)
    empty_inner_re = re.compile(rf"[ \t]*{s_esc}[ \t]*")
    close_trim_re = re.compile(rf"(?:[ \t]+{s_esc}[ \t]*|{s_esc}[ \t]+)$")
    open_trim_re = re.compile(rf"^[ \t]*{s_esc}[ \t]+")
    parts: list[str] = []
    cursor = 0
    idx = 0
    while idx < len(tokens) - 1:
        open_s, open_e, open_solo = tokens[idx]
        close_s, close_e, close_solo = tokens[idx + 1]
        open_len = open_e - open_s
        close_len = close_e - close_s
        inner = text[open_e:close_s]
        if open_solo:
            if close_solo and open_len == close_len and empty_inner_re.fullmatch(inner):
                parts.append(text[cursor:open_s])
                parts.append(sentinel)
                cursor = close_e
                idx += 2
            else:
                idx += 1
            continue
        if close_solo or open_len != close_len:
            idx += 1
            continue
        parts.append(text[cursor:open_s])
        if empty_inner_re.fullmatch(inner):
            parts.append(sentinel)
        else:
            trimmed = close_trim_re.sub("", inner)
            trimmed = open_trim_re.sub("", trimmed)
            parts.append(text[open_s:open_e])
            parts.append(trimmed)
            parts.append(text[close_s:close_e])
        cursor = close_e
        idx += 2
    parts.append(text[cursor:])
    return "".join(parts)


def strip_timestamps_from_body(note: str) -> str:
    """저장 직전 닫힌 코드펜스 밖의 `[t=...]` 시각 표시와 주변 흔적을 결정적으로 제거한다.

    검증 통계(`ts_total`·`ts_verified`·`ts_removed`)는 이 함수 호출 전에 계산되어
    `.run.json`에 보존되므로, 이 함수는 본문 텍스트만 정리한다(M20).
    """
    if not note or "[t=" not in note:
        return note
    raw_lines = note.splitlines(keepends=True)
    fence_lines: set[int] = set()
    for start, end in _closed_fence_spans(raw_lines):
        fence_lines.update(range(start, end))

    sentinel = "\x00TS_STRIP\x00"
    idx = 0
    while sentinel in note:
        sentinel = f"\x00TS_STRIP_{idx}\x00"
        idx += 1
    s_esc = re.escape(sentinel)
    chain_re = re.compile(rf"{s_esc}(?:[ \t]*(?:[~〜\-–,][ \t]*)?{s_esc})+")
    empty_paren_re = re.compile(rf"\([ \t]*{s_esc}[ \t]*\)")
    space_between_re = re.compile(rf"[ \t]+{s_esc}[ \t]+")
    space_before_punct_re = re.compile(rf"[ \t]+{s_esc}(?=[.,;:：!?，。)\]}}]|$)")
    space_after_open_re = re.compile(rf"(?<=[(\[{{])[ \t]*{s_esc}[ \t]+")
    trailing_ts_space_re = re.compile(rf"[ \t]+{s_esc}(?=[ \t]*$)")
    leading_ts_space_re = re.compile(rf"(?:^|(?<=[ \t])){s_esc}[ \t]+")

    out_lines: list[str] = []
    for line_no, raw_line in enumerate(raw_lines):
        if line_no in fence_lines or "[t=" not in raw_line:
            out_lines.append(raw_line)
            continue
        if raw_line.endswith("\r\n"):
            body, eol = raw_line[:-2], "\r\n"
        elif raw_line.endswith("\n"):
            body, eol = raw_line[:-1], "\n"
        else:
            body, eol = raw_line, ""

        indent_len = len(body) - len(body.lstrip(" \t"))
        indent, content = body[:indent_len], body[indent_len:]
        cleaned = _TS_BODY_TOKEN_RE.sub(sentinel, content)
        if "`" in cleaned:
            cleaned = _unwrap_ts_only_single_backtick_spans(cleaned, sentinel)
        for _ in range(4):
            prev = cleaned
            cleaned = chain_re.sub(sentinel, cleaned)
            if "`" in cleaned:
                cleaned = _unwrap_ts_only_single_backtick_spans(cleaned, sentinel)
            if cleaned == prev:
                break
        for _ in range(2):
            prev = cleaned
            cleaned = empty_paren_re.sub(sentinel, cleaned)
            cleaned = _clean_bold_pairs(cleaned, sentinel)
            cleaned = chain_re.sub(sentinel, cleaned)
            if cleaned == prev:
                break
        cleaned = space_before_punct_re.sub("", cleaned)
        cleaned = trailing_ts_space_re.sub("", cleaned)
        cleaned = space_between_re.sub(" ", cleaned)
        cleaned = space_after_open_re.sub("", cleaned)
        # 줄 선두나 목록 기호 직후 시각 표시 뒤 공백만 제거하고, 단어 병합 방지를 위해 본문 조사 앞 공백은 유지한다.
        cleaned = leading_ts_space_re.sub("", cleaned)
        cleaned = cleaned.replace(sentinel, "")
        # 선두 들여쓰기는 보존하고 trailing 공백만 정리한다.
        cleaned = (indent + cleaned).rstrip(" \t")
        out_lines.append(cleaned + eol)
    return "".join(out_lines)


def strip_closed_fences(text: str) -> str:
    """닫힌(paired) 코드펜스 블록만 제거한다.

    미닫힌 펜스는 EOF까지 본문을 삼키지 않도록 그대로 남긴다.
    """
    lines = text.splitlines(keepends=True)
    spans = _closed_fence_spans(lines)
    if not spans:
        return text
    removed: set[int] = set()
    for start, end in spans:
        removed.update(range(start, end))
    return "".join(line for idx, line in enumerate(lines) if idx not in removed)


def _find_no_topic_sentinel(text: str) -> tuple[str, int] | None:
    """선두 공백·선택적 메타 주석 직후 첫 비공백 단독 줄의 실패 표지를 찾는다.

    닫힌 코드펜스 안 예시, 인라인 백틱 안 언급, 문장 중간 포함은 실패 표지로 보지 않는다.
    반환: `(원문, 센티널 줄 끝 오프셋)` 또는 `None`.
    """
    raw = text or ""
    pos = 0
    n = len(raw)
    while pos < n:
        # 공백·빈 줄 건너뛰기
        m_ws = re.match(r"[ \t\r\n]+", raw[pos:])
        if m_ws:
            pos += m_ws.end()
            continue
        # 선택적 선두 메타 HTML 주석 건너뛰기(source-block-density / stt-normalizations)
        m_meta = _LEADING_META_COMMENT_RE.match(raw, pos)
        if m_meta:
            pos = m_meta.end()
            continue
        break
    if pos >= n:
        return None
    line_end = raw.find("\n", pos)
    if line_end < 0:
        line_end = n
    first_line = raw[pos:line_end].rstrip("\r").strip()
    if NO_TOPIC_SENTINEL_RE.fullmatch(first_line):
        return raw, line_end
    return None


def has_no_topic_sentinel(text: str) -> bool:
    """선두(선택적 메타 주석 직후) 단독 줄의 주제 미확보 실패 표지 여부를 판별한다."""
    return _find_no_topic_sentinel(text) is not None


def extract_no_topic_reason(text: str) -> str:
    """실패 표지 뒤에서 짧은 사유 문구를 추출한다(없으면 기본 사유)."""
    found = _find_no_topic_sentinel(text)
    if found is None:
        return ""
    raw, line_end = found
    for raw_line in raw[line_end:].splitlines():
        line = raw_line.strip()
        if not line or line.startswith("<!--"):
            continue
        line = re.sub(
            r"^(?:[-*+]\s+)?(?:\*\*(?:사유|이유)\s*[:：]\*\*|\*\*(?:사유|이유)\*\*\s*[:：]|(?:사유|이유)\s*[:：])\s*",
            "",
            line,
        ).strip()
        if line:
            return line[:240]
    return "원문에서 핵심 주제를 잡지 못했습니다."


def parse_topic_line(line: str) -> str | None:
    """`**주제: <한 문장>**` 줄이면 주제 문장을, 아니면 `None`을 반환한다."""
    m = TOPIC_LINE_RE.match(line.rstrip("\r\n"))
    if m is None:
        return None
    title = (m.group("t1") or m.group("t2") or "").strip()
    return title or None


def is_topic_line(line: str) -> bool:
    """주제 선언 줄 여부를 반환한다."""
    return parse_topic_line(line) is not None


def extract_topic_lines(note: str) -> list[str]:
    """닫힌 코드펜스 밖의 모든 `**주제: ...**` 문장을 순서대로 반환한다."""
    topics: list[str] = []
    for line in strip_closed_fences(note or "").splitlines():
        title = parse_topic_line(line)
        if title is not None:
            topics.append(title)
    return topics


def parse_bold_bullet(line: str) -> tuple[int, str, str] | None:
    """볼드 키워드 목록 줄이면 `(들여쓰기 너비, 키워드, 설명)`을 반환한다."""
    m_b = _BULLET_LINE_RE.match(line.rstrip("\r\n"))
    if m_b is None:
        return None
    indent = _indent_width(m_b.group("indent"))
    content = m_b.group("content").strip()
    m_k = _BOLD_KEYWORD_RE.match(content)
    if m_k is None:
        return None
    keyword = m_k.group("keyword").strip()
    if not keyword or keyword.rstrip(":：") in _PROVENANCE_BOLD_LABELS:
        return None
    raw_desc = m_k.group("desc_in") if m_k.group("desc_in") is not None else m_k.group("desc")
    desc = (raw_desc if raw_desc is not None else (m_k.group("tail") or "")).strip()
    return indent, keyword, desc


def _bullet_has_description(content: str) -> bool:
    """목록 항목 안에 키워드·설명 구분자 뒤 실제 설명 텍스트가 있는지 판별한다."""
    m_k = _BOLD_KEYWORD_RE.match(content)
    if m_k is not None:
        raw_desc = m_k.group("desc_in") if m_k.group("desc_in") is not None else m_k.group("desc")
        desc = (raw_desc or "").strip()
        if desc:
            return True
    m_p = _PLAIN_DESC_SEP_RE.search(content)
    if m_p is not None:
        return bool((m_p.group("desc") or m_p.group("desc2") or "").strip())
    return False


def extract_hierarchy_titles(note: str) -> list[str]:
    """제목 대조용 후보를 추출한다(`**주제:**`, `##`~`######`, 볼드 키워드·서브키워드)."""
    titles: list[str] = []
    for raw_line in strip_closed_fences(note or "").splitlines():
        topic = parse_topic_line(raw_line)
        if topic is not None:
            titles.append(topic)
            continue
        m_h = _HEADING_RE.match(raw_line.rstrip("\r\n"))
        if m_h is not None and len(m_h.group("hashes")) >= 2:
            title = m_h.group("title").strip()
            if title:
                titles.append(title)
            continue
        parsed = parse_bold_bullet(raw_line)
        if parsed is not None:
            _indent, keyword, _desc = parsed
            titles.append(keyword)
    return titles


def extract_hierarchy_blocks(note: str) -> list[tuple[str, str]]:
    """내용 완전성 대조용 `(제목, 하위 본문)` 목록을 추출한다.

    경계 판별(주제·헤딩·볼드 불릿·들여쓰기)은 닫힌 코드펜스 밖에서만 수행하며,
    본문 수집 시에는 닫힌 코드펜스 내부 줄(`--timeout 42` 등)을 그대로 보존한다.
    """
    lines = (note or "").splitlines()
    fence_spans = _closed_fence_spans(lines)
    fence_by_start = {s: e for s, e in fence_spans}
    fence_lines: set[int] = set()
    for s, e in fence_spans:
        fence_lines.update(range(s, e))

    blocks: list[tuple[str, str]] = []
    n = len(lines)

    for i, raw_line in enumerate(lines):
        if i in fence_lines:
            continue
        line = raw_line.rstrip("\r\n")
        topic = parse_topic_line(line)
        if topic is not None:
            end = n
            for j in range(i + 1, n):
                if j in fence_lines:
                    continue
                nxt = lines[j].rstrip("\r\n")
                if parse_topic_line(nxt) is not None:
                    end = j
                    break
                m_nh = _HEADING_RE.match(nxt)
                if m_nh is not None and len(m_nh.group("hashes")) <= 2:
                    end = j
                    break
            blocks.append((topic, "\n".join(lines[i + 1 : end])))
            continue

        m_h = _HEADING_RE.match(line)
        if m_h is not None and len(m_h.group("hashes")) >= 2:
            level = len(m_h.group("hashes"))
            title = m_h.group("title").strip()
            end = n
            for j in range(i + 1, n):
                if j in fence_lines:
                    continue
                m_nh = _HEADING_RE.match(lines[j].rstrip("\r\n"))
                if m_nh is not None and len(m_nh.group("hashes")) <= level:
                    end = j
                    break
            blocks.append((title, "\n".join(lines[i + 1 : end])))
            continue

        parsed = parse_bold_bullet(line)
        if parsed is not None:
            indent, keyword, desc = parsed
            collected = [desc] if desc else []
            has_indented_child = False
            j = i + 1
            while j < n:
                if j in fence_by_start:
                    span_end = fence_by_start[j]
                    open_line = lines[j].rstrip("\r\n")
                    open_indent = _indent_width(open_line[: len(open_line) - len(open_line.lstrip(" \t"))])
                    if _fence_belongs_to_parent(
                        open_indent,
                        indent,
                        parent_is_bold=True,
                        has_indented_child=has_indented_child,
                    ):
                        collected.extend(lines[j:span_end])
                        if open_indent > indent:
                            has_indented_child = True
                        j = span_end
                        continue
                    break
                nxt = lines[j].rstrip("\r\n")
                stripped = nxt.strip()
                if not stripped:
                    collected.append("")
                    j += 1
                    continue
                if parse_topic_line(nxt) is not None or _HEADING_RE.match(nxt) is not None:
                    break
                m_nb = _BULLET_LINE_RE.match(nxt)
                if m_nb is not None:
                    nxt_indent = _indent_width(m_nb.group("indent"))
                    if nxt_indent <= indent:
                        break
                    has_indented_child = True
                    collected.append(nxt)
                    j += 1
                    continue
                nxt_indent = _indent_width(nxt[: len(nxt) - len(nxt.lstrip(" \t"))])
                if nxt_indent <= indent:
                    break
                has_indented_child = True
                collected.append(nxt)
                j += 1
            blocks.append((keyword, "\n".join(collected).strip()))

    return blocks


#: 목록 줄 안에 실제 서술 문장(마침표로 끝나는 서술어 등)이 있는지 판별.
_PROSE_BULLET_RE = re.compile(r"(?:다|요|음|함|됨|임|니다|세요|십시오)[.!?](?:\s*\[t=[^\]]*\])?\s*$")

#: 구조 역할 판별용 URL·인라인 코드/명령어 패턴(stdlib 전용, 외부 의존 없음).
_URL_BULLET_RE = re.compile(
    r"(?:https?://\S+|"
    r"(?<![@A-Za-z0-9.-])(?:[A-Za-z0-9-]+\.)+(?:com|org|net|dev|io|ai|co|kr)"
    r"(?=$|[^A-Za-z0-9_.-]|\.(?![A-Za-z0-9]))(?:[:/#?]\S*)?)",
    re.IGNORECASE,
)
_INLINE_CODE_BULLET_RE = re.compile(r"`[^`\n]+`")


def _fence_belongs_to_parent(
    open_indent: int,
    parent_indent: int,
    *,
    parent_is_bold: bool,
    has_indented_child: bool = False,
) -> bool:
    """코드펜스 시작 줄이 부모 항목에 귀속되는지 일관되게 판별한다.

    들여쓰기가 더 깊은 펜스는 모든 부모에 귀속하고, 동일 인덴트의 펜스는
    아직 들여쓴 자식 줄이 없는 직전 볼드 키워드(`- **키워드**`) 바로 아래일 때만
    그 항목의 본문 펜스로 취급한다(들여쓴 자식 뒤 인덴트 0 펜스는 형제로 분리).
    """
    return open_indent > parent_indent or (
        parent_is_bold and open_indent == parent_indent and not has_indented_child
    )


def inspect_note_structure(note: str) -> dict[str, object]:
    """노트의 계층·헤딩·목록·주제 실패 표지 상태를 순수하게 진단한다."""
    raw_note = note or ""
    raw_lines = raw_note.splitlines()
    fence_spans = _closed_fence_spans(raw_lines)
    fence_by_start = {s: e for s, e in fence_spans}
    nonempty_fence_starts = {
        s for s, e in fence_spans if "\n".join(raw_lines[s + 1 : e - 1]).strip()
    }
    has_nonempty_closed_fence = bool(nonempty_fence_starts)
    has_no_topic = has_no_topic_sentinel(raw_note)
    no_topic_reason = extract_no_topic_reason(raw_note) if has_no_topic else ""

    has_h1 = False
    h2_count = 0
    h3_plus_count = 0
    topic_lines: list[str] = []
    bold_keyword_count = 0
    described_bullet_count = 0
    nested_bullet_count = 0
    prose_bullet_count = 0
    body_lines: list[str] = []
    prev_bullet_indents: list[int] = []
    all_bullets: list[dict[str, object]] = []
    bullet_stack: list[dict[str, object]] = []

    idx = 0
    n = len(raw_lines)
    while idx < n:
        if idx in fence_by_start:
            end_idx = fence_by_start[idx]
            if bullet_stack:
                open_line = raw_lines[idx].rstrip("\r\n")
                fence_indent = _indent_width(
                    open_line[: len(open_line) - len(open_line.lstrip(" \t"))]
                )
                # 단일 while 루프로 _fence_belongs_to_parent(들여쓴 자식 여부 포함)를 재검사해
                # 비볼드 자식 뒤 같은 인덴트 펜스가 조상 볼드 부모에 정상 귀속되고, 들여쓴 자식 뒤 동인덴트 펜스는 분리된다.
                while bullet_stack and not _fence_belongs_to_parent(
                    fence_indent,
                    int(bullet_stack[-1]["indent"]),  # type: ignore[arg-type]
                    parent_is_bold=bool(bullet_stack[-1]["is_bold"]),
                    has_indented_child=bool(bullet_stack[-1]["has_indented_child"]),
                ):
                    bullet_stack.pop()
                if bullet_stack:
                    bullet_stack[-1]["has_child"] = True
                    if fence_indent > int(bullet_stack[-1]["indent"]):  # type: ignore[arg-type]
                        bullet_stack[-1]["has_indented_child"] = True
                    if idx in nonempty_fence_starts:
                        bullet_stack[-1]["has_nonempty_fence"] = True
                        bullet_stack[-1]["subtree_useful"] = True
            idx = end_idx
            continue

        line = raw_lines[idx].rstrip("\r\n")
        idx += 1
        stripped = line.strip()
        if not stripped or stripped in {"<!--", "-->"} or stripped.startswith("```"):
            continue
        if has_no_topic and NO_TOPIC_SENTINEL_RE.fullmatch(stripped):
            continue
        if _QUOTE_NOTE_RE.match(line):
            continue

        topic = parse_topic_line(line)
        if topic is not None:
            topic_lines.append(topic)
            prev_bullet_indents.clear()
            bullet_stack.clear()
            continue

        m_h = _HEADING_RE.match(line)
        if m_h is not None:
            lvl = len(m_h.group("hashes"))
            if lvl == 1:
                has_h1 = True
            elif lvl == 2:
                h2_count += 1
            else:
                h3_plus_count += 1
            prev_bullet_indents.clear()
            bullet_stack.clear()
            continue

        if _PROVENANCE_BOLD_LINE_RE.match(line) or _ASCII_META_LINE_RE.match(stripped):
            continue

        body_lines.append(stripped)

        m_b = _BULLET_LINE_RE.match(line)
        if m_b is not None:
            content = m_b.group("content").strip()
            indent = _indent_width(m_b.group("indent"))
            if prev_bullet_indents and indent > min(prev_bullet_indents):
                nested_bullet_count += 1
            prev_bullet_indents.append(indent)
            is_bold = parse_bold_bullet(line) is not None
            if is_bold:
                bold_keyword_count += 1
            has_desc = _bullet_has_description(content)
            has_prose = bool(_PROSE_BULLET_RE.search(content))
            has_url = _URL_BULLET_RE.search(content) is not None
            has_inline_cmd = _INLINE_CODE_BULLET_RE.search(content) is not None
            if has_desc:
                described_bullet_count += 1
            if has_prose:
                prose_bullet_count += 1
            while bullet_stack and int(bullet_stack[-1]["indent"]) >= indent:  # type: ignore[arg-type]
                bullet_stack.pop()
            parent_idx: int | None = None
            if bullet_stack:
                parent_idx = int(bullet_stack[-1]["idx"])  # type: ignore[arg-type]
                bullet_stack[-1]["has_child"] = True
                bullet_stack[-1]["has_indented_child"] = True
            node: dict[str, object] = {
                "idx": len(all_bullets),
                "indent": indent,
                "parent_idx": parent_idx,
                "is_bold": is_bold,
                "is_explained": has_desc or has_prose,
                "has_url": has_url,
                "has_inline_cmd": has_inline_cmd,
                "has_nonempty_fence": False,
                "has_child": False,
                "has_indented_child": False,
                "has_explained_ancestor": False,
                "subtree_useful": has_desc or has_prose or has_url or has_inline_cmd,
            }
            bullet_stack.append(node)
            all_bullets.append(node)
        else:
            line_indent = _indent_width(line[: len(line) - len(line.lstrip(" \t"))])
            while bullet_stack and int(bullet_stack[-1]["indent"]) >= line_indent:  # type: ignore[arg-type]
                bullet_stack.pop()
            if bullet_stack:
                bullet_stack[-1]["has_child"] = True
                bullet_stack[-1]["has_indented_child"] = True
            prev_bullet_indents.clear()

    # 부모→자식으로 설명 보유 여부를 내려보내고, 자식→부모로 유용 콘텐츠 보유 여부를 올린다.
    for node in all_bullets:
        p_idx = node["parent_idx"]
        if p_idx is not None:
            parent = all_bullets[int(p_idx)]  # type: ignore[arg-type]
            node["has_explained_ancestor"] = bool(
                parent["is_explained"] or parent["has_explained_ancestor"]
            )
    for node in reversed(all_bullets):
        p_idx = node["parent_idx"]
        if p_idx is not None and node["subtree_useful"]:
            all_bullets[int(p_idx)]["subtree_useful"] = True  # type: ignore[arg-type]

    all_list_lines = bool(body_lines) and all(
        _BULLET_LINE_RE.match(line) is not None for line in body_lines
    )
    leaf_bullets = [b for b in all_bullets if not b["has_child"]]
    total_leaf_count = len(leaf_bullets)
    bare_leaf_count = sum(1 for b in leaf_bullets if not b["is_explained"])
    # 구조 역할 기준 판정(비율 숫자 강제 없음):
    # - URL·인라인 코드/명령어·비공백 펜스·설명 있는 조상 하위 항목은 bare 오탐에서 제외한다.
    # - 최상위 무설명 고아 낱말 또는 유용한 콘텐츠(설명/URL/명령어/비공백 펜스)가
    #   전혀 없는 중첩 낱말 나열 컨테이너 하위 항목만 차단한다.
    has_bare_orphan = False
    for node in leaf_bullets:
        is_substantive = bool(
            node["is_explained"]
            or node["has_url"]
            or node["has_inline_cmd"]
            or node["has_nonempty_fence"]
            or node["has_explained_ancestor"]
        )
        if is_substantive:
            continue
        p_idx = node["parent_idx"]
        if p_idx is None:
            has_bare_orphan = True
            break
        if not all_bullets[int(p_idx)]["subtree_useful"]:  # type: ignore[arg-type]
            has_bare_orphan = True
            break

    has_structural_anchor = (
        has_h1 or h2_count >= 1 or h3_plus_count >= 1 or bool(topic_lines)
    )
    has_url_bullet = any(bool(b["has_url"]) for b in all_bullets)
    has_inline_cmd_bullet = any(bool(b["has_inline_cmd"]) for b in all_bullets)
    is_structured_list = (not has_bare_orphan) and (
        (
            bold_keyword_count >= 1
            and (
                described_bullet_count >= 1
                or has_nonempty_closed_fence
                or has_url_bullet
                or has_inline_cmd_bullet
            )
        )
        or (
            nested_bullet_count >= 1
            and (
                described_bullet_count >= 1
                or prose_bullet_count >= 1
                or has_url_bullet
                or has_inline_cmd_bullet
            )
        )
        or (
            (prose_bullet_count >= 1 or has_url_bullet or has_inline_cmd_bullet)
            and has_structural_anchor
        )
    )
    return {
        "has_no_topic_sentinel": has_no_topic,
        "no_topic_reason": no_topic_reason,
        "has_h1": has_h1,
        "h2_count": h2_count,
        "h3_plus_count": h3_plus_count,
        "topic_lines": topic_lines,
        "bold_keyword_count": bold_keyword_count,
        "described_bullet_count": described_bullet_count,
        "nested_bullet_count": nested_bullet_count,
        "prose_bullet_count": prose_bullet_count,
        "has_nonempty_closed_fence": has_nonempty_closed_fence,
        "bare_leaf_count": bare_leaf_count,
        "total_leaf_count": total_leaf_count,
        "has_bare_orphan": has_bare_orphan,
        "body_lines": body_lines,
        "all_list_lines": all_list_lines,
        "is_structured_list": is_structured_list,
    }


def _norm_key(text: str) -> str:
    return re.sub(r"\s+", "", (text or "").strip()).lower()


def _trim_outer_blanks(lines: list[str]) -> list[str]:
    start = 0
    end = len(lines)
    while start < end and not lines[start].strip():
        start += 1
    while end > start and not lines[end - 1].strip():
        end -= 1
    return lines[start:end]


def _collect_child_lines(
    lines: list[str],
    start_idx: int,
    parent_indent: int,
    fence_by_start: dict[int, int],
    *,
    parent_is_bold: bool = False,
) -> tuple[list[str], int]:
    """부모 항목(`parent_indent`)의 하위 줄과 귀속 코드펜스를 수집하고 뒤쪽 빈 줄은 호출자에 되돌린다."""
    children: list[str] = []
    has_indented_child = False
    j = start_idx
    n = len(lines)
    while j < n:
        if j in fence_by_start:
            span_end = fence_by_start[j]
            open_line = lines[j].rstrip("\r\n")
            open_indent = _indent_width(open_line[: len(open_line) - len(open_line.lstrip(" \t"))])
            if _fence_belongs_to_parent(
                open_indent,
                parent_indent,
                parent_is_bold=parent_is_bold,
                has_indented_child=has_indented_child,
            ):
                children.extend(lines[j:span_end])
                if open_indent > parent_indent:
                    has_indented_child = True
                j = span_end
                continue
            break
        cur = lines[j]
        if not cur.strip():
            children.append("")
            j += 1
            continue
        cur_indent = _indent_width(cur[: len(cur) - len(cur.lstrip(" \t"))])
        if cur_indent <= parent_indent:
            break
        has_indented_child = True
        children.append(cur.rstrip())
        j += 1
    # 컨테이너 뒤 trailing 빈 줄은 소비하지 않고 되돌려 다음 형제 앞 빈 줄 1개를 보존한다.
    trailing = 0
    while children and not children[-1].strip():
        children.pop()
        trailing += 1
    j -= trailing
    return _trim_outer_blanks(children), j


def _merge_structured_blocks(lines: list[str]) -> list[str]:
    """주제 내부의 블록 경계·코드펜스·들여쓰기를 보존하며 중복 블록만 병합한다.

    - 닫힌 코드펜스 내부 줄과 여닫힘 펜스 줄은 절대 중복 제거하거나 쪼개지 않는다.
    - 같은 부모 아래 설명 없는 동일 볼드 키워드 헤더(`- **실행 과정**`)는 하위 항목을
      그 헤더 아래로 재귀 병합해 귀속 붕괴를 막는다.
    - 설명이 붙은 볼드 항목·일반 불릿·문단은 같은 부모 아래 블록 전체가 완전히 같을 때만
      중복 제거한다.
    """
    fence_spans = _closed_fence_spans(lines)
    fence_by_start = {s: e for s, e in fence_spans}

    nodes: list[dict[str, Any]] = []
    container_index: dict[tuple[int, str], int] = {}
    seen_blocks: set[tuple[str, ...]] = set()

    i = 0
    n = len(lines)
    pending_blank = False
    while i < n:
        if i in fence_by_start:
            span_end = fence_by_start[i]
            fence_lines = list(lines[i:span_end])
            sig = ("fence", *fence_lines)
            if sig not in seen_blocks:
                seen_blocks.add(sig)
                nodes.append(
                    {
                        "kind": "fence",
                        "lines": fence_lines,
                        "blank_before": bool(nodes) and pending_blank,
                    }
                )
            pending_blank = False
            i = span_end
            continue

        raw_line = lines[i]
        if not raw_line.strip():
            pending_blank = True
            i += 1
            continue

        line = raw_line.rstrip()
        parsed_b = parse_bold_bullet(line)
        if parsed_b is not None:
            indent, keyword, desc = parsed_b
            children, next_i = _collect_child_lines(
                lines, i + 1, indent, fence_by_start, parent_is_bold=True
            )
            if desc == "":
                key = (indent, _norm_key(keyword))
                if key in container_index:
                    target = nodes[container_index[key]]
                    if children:
                        if target["children"] and pending_blank:
                            target["children"].append("")
                        target["children"].extend(children)
                else:
                    container_index[key] = len(nodes)
                    nodes.append(
                        {
                            "kind": "bold_container",
                            "header": line,
                            "children": list(children),
                            "blank_before": bool(nodes) and pending_blank,
                        }
                    )
            else:
                sig = ("bold_leaf", line, *children)
                if sig not in seen_blocks:
                    seen_blocks.add(sig)
                    nodes.append(
                        {
                            "kind": "block",
                            "lines": [line, *children],
                            "blank_before": bool(nodes) and pending_blank,
                        }
                    )
            pending_blank = False
            i = next_i
            continue

        m_b = _BULLET_LINE_RE.match(line)
        if m_b is not None:
            indent = _indent_width(m_b.group("indent"))
            children, next_i = _collect_child_lines(lines, i + 1, indent, fence_by_start)
            sig = ("bullet", line, *children)
            if sig not in seen_blocks:
                seen_blocks.add(sig)
                nodes.append(
                    {
                        "kind": "block",
                        "lines": [line, *children],
                        "blank_before": bool(nodes) and pending_blank,
                    }
                )
            pending_blank = False
            i = next_i
            continue

        line_indent = _indent_width(line[: len(line) - len(line.lstrip(" \t"))])
        children, next_i = _collect_child_lines(lines, i + 1, line_indent, fence_by_start)
        sig = ("other", line, *children)
        if sig not in seen_blocks:
            seen_blocks.add(sig)
            nodes.append(
                {
                    "kind": "block",
                    "lines": [line, *children],
                    "blank_before": bool(nodes) and pending_blank,
                }
            )
        pending_blank = False
        i = next_i

    out: list[str] = []
    for node in nodes:
        if node["blank_before"] and out and out[-1] != "":
            out.append("")
        if node["kind"] == "bold_container":
            out.append(node["header"])
            if node["children"]:
                out.extend(_merge_structured_blocks(node["children"]))
        else:
            out.extend(node["lines"])
    return _trim_outer_blanks(out)


def _short_topic_heading(title: str, *, max_len: int = 40) -> str:
    """복수 주제 구분용 `## <짧은 주제 제목>`을 주제 문장에서 간결히 다듬는다."""
    cleaned = re.sub(r"\s+", " ", (title or "").strip()).strip(" *")
    cleaned = cleaned.rstrip(".。:：,，;；")
    if len(cleaned) <= max_len:
        return cleaned
    for sep in (" — ", " – ", " - ", ": ", "：", ". ", ", "):
        head = cleaned.split(sep, 1)[0].strip().rstrip(".。:：,，;；")
        if 4 <= len(head) <= max_len:
            return head
    cut = cleaned[:max_len].rstrip()
    if " " in cut:
        word_cut = cut.rsplit(" ", 1)[0].rstrip(",，·/(")
        if len(word_cut) >= 4:
            return word_cut
    return cut


def _extract_missing_items_lines(lines: Sequence[str]) -> tuple[list[str], list[str]]:
    """닫힌 코드펜스 밖의 단독 `원문에서 다루지 않은 사항:` 줄을 분리해 항목 목록으로 반환한다."""
    fence_spans = _closed_fence_spans(lines)
    fenced_idx: set[int] = set()
    for s, e in fence_spans:
        fenced_idx.update(range(s, e))
    kept: list[str] = []
    items: list[str] = []
    for idx, ln in enumerate(lines):
        if idx not in fenced_idx:
            m = _MISSING_ITEMS_LINE_RE.match(ln)
            if m is not None:
                raw_items = m.group("items").strip()
                for part in _MISSING_ITEMS_SPLIT_RE.split(raw_items):
                    item = part.strip()
                    if item:
                        items.append(item)
                continue
        kept.append(ln)
    return kept, items


def _strip_empty_legacy_meta_headers(lines: list[str]) -> list[str]:
    """자식 내용 줄이 없는 레거시 메타 헤더(`- **조건·한계**`, `- **참고 링크**`) 단독 항목을 생략한다."""
    out: list[str] = []
    i = 0
    n = len(lines)
    while i < n:
        if lines[i].strip() in ("- **조건·한계**", "- **참고 링크**"):
            j = i + 1
            children: list[str] = []
            while j < n:
                cur = lines[j]
                if not cur.strip():
                    children.append(cur)
                    j += 1
                    continue
                if _indent_width(cur[: len(cur) - len(cur.lstrip(" \t"))]) > 0:
                    children.append(cur)
                    j += 1
                    continue
                break
            if any(c.strip() for c in children):
                out.append(lines[i])
                out.extend(children)
            i = j
            continue
        out.append(lines[i])
        i += 1
    return _trim_outer_blanks(out)


def _parse_topic_blocks_full(
    note: str,
) -> tuple[list[str], list[tuple[str | None, list[str]]], list[str], list[str], dict[str, str]]:
    """노트에서 머리말, 주제 블록, 레거시 메타 줄, 공통 `## 참고 링크` 줄, 주제별 `##` 제목 맵을 분리한다.

    `**주제: ...**` 바로 앞(빈 줄만 사이에 둔) 일반 `## <짧은 주제 제목>`은 해당 주제와
    연결해 `topic_headings`에 보존한다. 레거시 `## 링크와 원문 설명`·`## 한계...` 절은
    바로 다음 비공백 줄이 `**주제: ...**`일 때만 주제 제목으로 보존하고, 그 외에는
    내용 키워드로 전환한다(자식 내용 줄이 없는 빈 레거시 절은 생략).
    """
    head: list[str] = []
    blocks: list[tuple[str | None, list[str]]] = []
    legacy_meta_lines: list[str] = []
    common_link_lines: list[str] = []
    topic_headings: dict[str, str] = {}
    cur_title: str | None = None
    cur_lines: list[str] = []
    pending_topic_heading: str | None = None
    pending_had_blank = False
    pending_legacy_kw: str | None = None
    pending_legacy_body: list[str] = []
    has_topics = bool(extract_topic_lines(note))
    raw_lines = (note or "").strip().splitlines()

    def _next_nonblank_is_topic(start_idx: int) -> bool:
        for k in range(start_idx, len(raw_lines)):
            nxt = raw_lines[k]
            if not nxt.strip():
                continue
            return parse_topic_line(nxt) is not None
        return False

    def _flush_pending_heading() -> None:
        nonlocal pending_topic_heading, pending_had_blank
        if pending_topic_heading is not None:
            cur_lines.append(f"## {pending_topic_heading}")
            if pending_had_blank:
                cur_lines.append("")
            pending_topic_heading = None
            pending_had_blank = False

    def _flush_legacy_meta() -> None:
        nonlocal pending_legacy_kw, pending_legacy_body
        if pending_legacy_kw is not None and any(ln.strip() for ln in pending_legacy_body):
            if legacy_meta_lines:
                legacy_meta_lines.append("")
            legacy_meta_lines.append(f"- **{pending_legacy_kw}**")
            legacy_meta_lines.extend(pending_legacy_body)
        pending_legacy_kw = None
        pending_legacy_body = []

    def _flush() -> None:
        nonlocal cur_lines
        if cur_title is not None or any(ln.strip() for ln in cur_lines):
            blocks.append((cur_title, cur_lines))
        cur_lines = []

    in_fence = False
    fence_char = ""
    fence_len = 0
    in_common_links = False
    for idx, raw_line in enumerate(raw_lines):
        m_f = _OPEN_FENCE_RE.match(raw_line)
        if m_f is not None:
            tok = m_f.group("fence")
            info = m_f.group("info")
            was_in_fence = in_fence
            if not in_fence:
                in_fence = True
                fence_char = tok[0]
                fence_len = len(tok)
            elif tok[0] == fence_char and len(tok) >= fence_len and not info.strip():
                in_fence = False
                fence_char = ""
                fence_len = 0
            open_indent = _indent_width(raw_line[: len(raw_line) - len(raw_line.lstrip(" \t"))])
            if has_topics and in_common_links and not was_in_fence and open_indent == 0:
                in_common_links = False
            if in_common_links:
                common_link_lines.append(raw_line)
            elif pending_legacy_kw is not None:
                pending_legacy_body.append("  " + raw_line)
            else:
                _flush_pending_heading()
                cur_lines.append(raw_line)
            continue

        if not in_fence:
            if NO_TOPIC_SENTINEL_RE.fullmatch(raw_line.strip()):
                continue
            if raw_line.startswith("# ") or _PROVENANCE_BOLD_LINE_RE.match(raw_line):
                _flush_pending_heading()
                head.append(raw_line)
                continue
            topic = parse_topic_line(raw_line)
            if topic is not None:
                _flush_legacy_meta()
                in_common_links = False
                attached_heading = pending_topic_heading
                pending_topic_heading = None
                pending_had_blank = False
                _flush()
                cur_title = topic
                if attached_heading:
                    topic_headings.setdefault(_norm_key(topic), attached_heading)
                continue
            if raw_line.startswith("## "):
                heading = raw_line[3:].strip()
                if heading == "참고 링크":
                    _flush_pending_heading()
                    _flush_legacy_meta()
                    in_common_links = True
                    continue
                in_common_links = False
                if heading == "링크와 원문 설명" and not _next_nonblank_is_topic(idx + 1):
                    _flush_pending_heading()
                    _flush_legacy_meta()
                    pending_legacy_kw = "참고 링크"
                    continue
                if heading.startswith("한계") and not _next_nonblank_is_topic(idx + 1):
                    _flush_pending_heading()
                    _flush_legacy_meta()
                    pending_legacy_kw = "조건·한계"
                    continue
                if not has_topics:
                    _flush_legacy_meta()
                    _flush()
                    cur_title = heading
                    continue
                _flush_pending_heading()
                _flush_legacy_meta()
                pending_topic_heading = heading
                pending_had_blank = False
                continue
            if not raw_line.strip() and pending_topic_heading is not None:
                pending_had_blank = True
                continue
        if in_common_links:
            if raw_line.strip():
                common_link_lines.append(raw_line)
        elif pending_legacy_kw is not None:
            if raw_line.strip():
                pending_legacy_body.append(f"  {raw_line}")
        else:
            _flush_pending_heading()
            cur_lines.append(raw_line)

    _flush_pending_heading()
    _flush_legacy_meta()
    _flush()
    return head, blocks, legacy_meta_lines, common_link_lines, topic_headings


def _parse_topic_blocks_with_legacy(
    note: str,
) -> tuple[list[str], list[tuple[str | None, list[str]]], list[str], list[str]]:
    """노트에서 머리말, 주제 블록, 레거시 `## 링크/한계` 전환 줄, 노트 끝 공통 `## 참고 링크` 줄을 분리한다.

    정상 계층 노트(`**주제: ...**` 포함)의 주제 안 `- **참고 링크**`·`- **조건·한계**`는
    원래 주제 블록 안에 그대로 두고, 노트 끝 공통 `## 참고 링크` 구역만 `common_link_lines`로
    분리해 마지막 주제에 흡수되지 않고 노트 끝 한자리에 유지한다.
    """
    head, blocks, legacy_meta_lines, common_link_lines, _topic_headings = (
        _parse_topic_blocks_full(note)
    )
    return head, blocks, legacy_meta_lines, common_link_lines


def parse_topic_blocks(note: str) -> tuple[list[str], list[tuple[str | None, list[str]]]]:
    """노트에서 머리말(`# `/`**출처:**`)과 주제 블록 목록을 추출한다.

    `**주제: ...**` 줄이 있으면 주제 제목별로, 없으면 `## ` 절 제목별로 블록을 나눈다.
    레거시 `## 링크와 원문 설명` · `## 한계...` 절은 주제 이름으로 승격하지 않고
    내용 키워드(`- **참고 링크**`, `- **조건·한계**`)로 전환해 보존한다.
    """
    head, blocks, legacy_meta_lines, common_link_lines = _parse_topic_blocks_with_legacy(note)
    if legacy_meta_lines:
        blocks.append((None, legacy_meta_lines))
    if common_link_lines:
        blocks.append((None, ["## 참고 링크", *common_link_lines]))
    return head, blocks


def merge_hierarchical_notes(notes: Sequence[str], *, leak_stripper: Any = None) -> str:
    """여러 구간 노트를 시간순 구간 제목·고정 링크/한계 절 없이 주제 계층으로 병합한다.

    - 모든 구간이 `NO_TOPIC_SENTINEL`이면 실패 표지를 그대로 보존해 호출자가 실패로 알리게 한다.
    - 동일 `**주제:**` 제목은 한 블록 아래로 모으고, 서로 다른 주제는 각각 보존한다.
    - 병합 결과 주제가 2개 이상이면 각 주제 앞에 `## <짧은 주제 제목>`을 중복 없이 1회씩
      붙이고(기존 제목 우선, 없으면 짧은 주제 제목 생성), 주제가 1개면 `##` 없이 출력한다.
    - 주제 경계를 넘어 주제 내부 `- **참고 링크**`/`- **조건·한계**`를 전역 이동하지 않고,
      노트 끝 공통 `## 참고 링크` 구역만 모든 주제 뒤 노트 끝 한자리에 모아 중복을 제거한다.
    - 들여쓰기 깊이(키워드·서브키워드)와 코드펜스 본문은 그대로 유지한다.
    """
    valid_notes = [n for n in notes if not has_no_topic_sentinel(n)]
    if not valid_notes:
        reasons = [extract_no_topic_reason(n) for n in notes if has_no_topic_sentinel(n)]
        reason = next((r for r in reasons if r), "원문에서 핵심 주제를 잡지 못했습니다.")
        return f"{NO_TOPIC_SENTINEL}\n사유: {reason}\n"

    head: list[str] = []
    merged_order: list[str] = []
    merged_bodies: dict[str, tuple[str, list[str]]] = {}
    merged_headings: dict[str, str] = {}
    orphan_lines: list[str] = []
    legacy_meta_lines: list[str] = []
    common_link_lines: list[str] = []
    missing_items: list[str] = []

    for index, note in enumerate(valid_notes):
        note_head, blocks, note_legacy_meta, note_common_links, note_topic_headings = (
            _parse_topic_blocks_full(note)
        )
        if index == 0:
            head.extend(note_head)
        for tkey, heading in note_topic_headings.items():
            if heading:
                merged_headings.setdefault(tkey, heading)
        for title, body_lines in blocks:
            cleaned_lines = leak_stripper(body_lines)[0] if leak_stripper is not None else list(body_lines)
            cleaned_lines, note_missing = _extract_missing_items_lines(cleaned_lines)
            missing_items.extend(note_missing)
            if title is None:
                if orphan_lines and any(ln.strip() for ln in cleaned_lines):
                    orphan_lines.append("")
                orphan_lines.extend(cleaned_lines)
                continue
            key = _norm_key(title)
            if key not in merged_bodies:
                merged_order.append(key)
                merged_bodies[key] = (title, [])
            if merged_bodies[key][1] and any(ln.strip() for ln in cleaned_lines):
                merged_bodies[key][1].append("")
            merged_bodies[key][1].extend(cleaned_lines)
        if note_legacy_meta:
            cleaned_legacy = (
                leak_stripper(note_legacy_meta)[0]
                if leak_stripper is not None
                else list(note_legacy_meta)
            )
            cleaned_legacy, legacy_missing = _extract_missing_items_lines(cleaned_legacy)
            missing_items.extend(legacy_missing)
            if legacy_meta_lines and any(ln.strip() for ln in cleaned_legacy):
                legacy_meta_lines.append("")
            legacy_meta_lines.extend(cleaned_legacy)
        if note_common_links:
            cleaned_common = (
                leak_stripper(note_common_links)[0]
                if leak_stripper is not None
                else list(note_common_links)
            )
            cleaned_common, common_missing = _extract_missing_items_lines(cleaned_common)
            missing_items.extend(common_missing)
            cleaned_common = _trim_outer_blanks(cleaned_common)
            if cleaned_common:
                common_link_lines.extend(cleaned_common)

    out: list[str] = []
    if head:
        out.extend(head)
    if orphan_lines:
        merged_orphan = _merge_structured_blocks(orphan_lines)
        if merged_orphan:
            if out:
                out.append("")
            out.extend(merged_orphan)
    multi_topic = len(merged_order) >= 2
    for key in merged_order:
        title, raw_body = merged_bodies[key]
        body = _merge_structured_blocks(raw_body)
        if out:
            out.append("")
        if multi_topic:
            heading = merged_headings.get(key) or _short_topic_heading(title)
            out.append(f"## {heading}")
            out.append("")
        out.append(f"**주제: {title}**")
        if body:
            out.append("")
            out.extend(body)
    if legacy_meta_lines:
        merged_legacy = _strip_empty_legacy_meta_headers(
            _merge_structured_blocks(legacy_meta_lines)
        )
        if merged_legacy:
            if out:
                out.append("")
            out.extend(merged_legacy)
    if missing_items:
        deduped_missing: list[str] = []
        seen_missing: set[str] = set()
        for item in missing_items:
            mkey = _norm_key(item)
            if mkey and mkey not in seen_missing:
                seen_missing.add(mkey)
                deduped_missing.append(item)
        if deduped_missing:
            if out:
                out.append("")
            out.append(f"원문에서 다루지 않은 사항: {', '.join(deduped_missing)}")
    if common_link_lines:
        merged_common = _merge_structured_blocks(common_link_lines)
        if merged_common:
            if out:
                out.append("")
            out.append("## 참고 링크")
            out.append("")
            out.extend(merged_common)

    return ("\n".join(out).strip() + "\n") if out else ""


def collect_plan_topic_keywords(topic: Mapping[str, Any]) -> list[str]:
    """계층 plan topic dict 안의 모든 중첩 키워드(깊이 무제한)의 수치·고유명사를 수집한다."""
    items: list[str] = []

    def _walk(node: Mapping[str, Any]) -> None:
        for field in ("key_numbers", "proper_nouns"):
            vals = node.get(field)
            if isinstance(vals, list):
                for v in vals:
                    if isinstance(v, str) and v.strip():
                        items.append(v.strip())
        for child_key in ("keywords", "subkeywords", "children"):
            children = node.get(child_key)
            if isinstance(children, list):
                for child in children:
                    if isinstance(child, Mapping):
                        _walk(child)

    _walk(topic)
    return list(dict.fromkeys(items))


#: AI 보충 상자 정본 헤더(본문과 별도 구역으로 분리해 원문 대조·기계 검사 오탐을 막는다).
AI_SUPPLEMENT_HEADER = "> [!info] AI 보충 — 강의에 없는 내용"

_AI_SUPPLEMENT_VARIANT_RE = re.compile(
    r"^[ \t]*>[ \t]*\[!info\][ \t]*AI[ \t]*보충",
    re.IGNORECASE,
)
_AI_SUPPLEMENT_REFERENCE_STOP_RE = re.compile(r"^[ \t]*>[ \t]*참고\s*[:：]")
_AI_SUPPLEMENT_SOURCE_RE = re.compile(r"(?:출처|근거|공식)|https?://")
_AI_SUPPLEMENT_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_AI_DATE_CORE = (
    r"(?<!\d)20\d{2}"
    r"(?:[-./](?:0?[1-9]|1[0-2])(?:[-./](?:0?[1-9]|[12]\d|3[01]))?"
    r"|년(?:\s*(?:0?[1-9]|1[0-2])월(?:\s*(?:0?[1-9]|[12]\d|3[01])일)?)?)"
    r"(?!\d|[-./]\d|\s*\d+\s*[월일]|대|\s*\(?(?:설립|창립|출범|출시|도입|제정|개정|이후))"
)
_AI_SUPPLEMENT_DATE_CONTEXT_RE = re.compile(
    rf"(?:출처|근거|공식|기준|확인|시행|발표).{{0,60}}?{_AI_DATE_CORE}"
    rf"|{_AI_DATE_CORE}.{{0,25}}?(?:기준|확인|시행|발표|출처|근거|공식)"
)
_AI_NUM_CORE = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
_AI_KR_SCALE = r"[조억만천백십]"
_AI_KR_COMPOUND_CURRENCY = (
    rf"{_AI_NUM_CORE}[ \t]*{_AI_KR_SCALE}"
    rf"(?:[ \t]*(?:{_AI_NUM_CORE}[ \t]*)?{_AI_KR_SCALE})*"
    rf"(?:[ \t]*{_AI_NUM_CORE})?[ \t]*원"
)
_AI_KR_COMPOUND_CURRENCY_RE = re.compile(_AI_KR_COMPOUND_CURRENCY)
_AI_SUPPLEMENT_VOLATILE_NUM_RE = re.compile(
    rf"(?:[$₩][ \t]*{_AI_NUM_CORE}"
    rf"|{_AI_KR_COMPOUND_CURRENCY}"
    rf"|{_AI_NUM_CORE}[ \t]*(?:%|퍼센트|천만원|천원|만원|억원|원|달러|엔|유로|USD|KRW))",
    re.IGNORECASE,
)
_AI_SUPPLEMENT_CLAUSE_SPLIT_RE = re.compile(
    r"(?:[;；]\s*|(?<!\d)\.(?!\d)\s+(?![\(\[]\s*[^)\]]{0,40}(?:출처|근거|공식|https?://)|https?://))"
)
_EMPTY_UNDEFINED_TERM_LINE_RE = re.compile(
    r"^(?:[-*]\s+)?(?:\*\*[^*\n]+\*\*\s*[:：]\s*)?[\"'\u201c\u2018]?강사가 정의를 밝히지 않은 용어[\"'\u201d\u2019]?[.。]?$"
)


def is_empty_undefined_term_supplement_box(body: str) -> bool:
    """보충 상자 본문이 `강사가 정의를 밝히지 않은 용어` 단독 무정보 문구인지 판정한다."""
    if not body:
        return False
    content_lines: list[str] = []
    for raw_line in body.splitlines():
        line = re.sub(r"^[ \t]*>[ \t]?", "", raw_line).strip()
        if line:
            content_lines.append(line)
    if not content_lines:
        return False
    return all(_EMPTY_UNDEFINED_TERM_LINE_RE.match(line) for line in content_lines)


def _has_ai_supplement_date_context(text: str) -> bool:
    """URL 경로 안 연월을 마스킹한 뒤 날짜 문맥 여부를 판정한다."""
    masked = _AI_SUPPLEMENT_URL_RE.sub(" ", text or "")
    return bool(_AI_SUPPLEMENT_DATE_CONTEXT_RE.search(masked))


def _normalize_ai_supplement_num_text(text: str) -> str:
    """천단위 콤마와 숫자·복합 한국어 화폐 단위 사이 공백만 정규화해 비연관 숫자 병합을 방지한다."""
    norm = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", text or "")
    norm = _AI_KR_COMPOUND_CURRENCY_RE.sub(
        lambda m: re.sub(r"[ \t]+", "", m.group(0)),
        norm,
    )
    norm = re.sub(
        r"(?<=\d)[ \t]+(?=(?:%|퍼센트|천만원|천원|만원|억원|원|달러|엔|유로|USD|KRW))",
        "",
        norm,
        flags=re.IGNORECASE,
    )
    norm = re.sub(r"(?<=[$₩])[ \t]+(?=\d)", "", norm)
    return norm.casefold()


_AI_SUPPLEMENT_LIST_MARKER_RE = re.compile(
    r"^(?P<indent>[ \t]*)(?P<marker>(?:[-*+]|\d{1,9}[.)]))(?P<after>[ \t]+)"
)
_AI_SUPPLEMENT_THEMATIC_BREAK_RE = re.compile(
    r"^[ \t]*(?:(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})$"
)
_AI_SUPPLEMENT_ATX_HEADING_RE = re.compile(r"^[ ]{0,3}#{1,6}(?:[ \t]|$)")


def _leading_indent_width(text: str, *, start_col: int = 0) -> int:
    """선행 공백·탭의 CommonMark 4칸 탭스톱 기준 표시 폭을 계산한다."""
    col = start_col
    for ch in text:
        if ch == " ":
            col += 1
        elif ch == "\t":
            col += 4 - (col % 4)
        else:
            break
    return col - start_col


def _ai_supplement_box_spans(lines: Sequence[str]) -> list[tuple[int, int]]:
    """닫힌 코드펜스 밖의 `AI_SUPPLEMENT_HEADER` 인용 블록 `(start_idx, end_idx)` 목록을 반환한다."""
    fence_lines: set[int] = set()
    for start, end in _closed_fence_spans(lines):
        fence_lines.update(range(start, end))

    spans: list[tuple[int, int]] = []
    idx = 0
    n = len(lines)
    while idx < n:
        if idx in fence_lines:
            idx += 1
            continue
        stripped = lines[idx].rstrip("\r\n").strip()
        if stripped != AI_SUPPLEMENT_HEADER:
            idx += 1
            continue
        end = idx + 1
        while end < n and end not in fence_lines:
            nxt_raw = lines[end].rstrip("\r\n")
            if not nxt_raw.lstrip().startswith(">"):
                break
            if nxt_raw.strip() == AI_SUPPLEMENT_HEADER:
                break
            if _AI_SUPPLEMENT_REFERENCE_STOP_RE.match(nxt_raw):
                break
            end += 1
        spans.append((idx, end))
        idx = end
    return spans


def _remove_line_spans(note: str, spans: Sequence[tuple[int, int]]) -> str:
    """`spans`에 속한 줄을 제거하고, 닫힌 코드펜스 밖에서 제거 경계에 인접한 과다 빈 줄만 병합한다."""
    if not note or not spans:
        return note
    raw_lines = note.splitlines(keepends=True)
    removed: set[int] = set()
    for start, end in spans:
        removed.update(range(start, end))
    kept_pairs = [(idx, line) for idx, line in enumerate(raw_lines) if idx not in removed]
    kept_lines = [line for _idx, line in kept_pairs]
    fence_lines: set[int] = set()
    for start, end in _closed_fence_spans(kept_lines):
        fence_lines.update(range(start, end))
    out: list[str] = []
    idx = 0
    n = len(kept_pairs)
    while idx < n:
        if idx in fence_lines or kept_pairs[idx][1] not in ("\n", "\r\n"):
            out.append(kept_pairs[idx][1])
            idx += 1
            continue
        run_end = idx + 1
        while (
            run_end < n
            and run_end not in fence_lines
            and kept_pairs[run_end][1] in ("\n", "\r\n")
        ):
            run_end += 1
        if run_end - idx >= 2:
            touches_removed = (
                (kept_pairs[idx][0] - 1) in removed
                or (kept_pairs[run_end - 1][0] + 1) in removed
                or any(
                    kept_pairs[j + 1][0] - kept_pairs[j][0] > 1
                    for j in range(idx, run_end - 1)
                )
            )
            if touches_removed:
                out.append(kept_pairs[idx][1])
            else:
                out.extend(kept_pairs[j][1] for j in range(idx, run_end))
        else:
            out.append(kept_pairs[idx][1])
        idx = run_end
    return "".join(out)


def align_ai_supplement_box_indentation(note: str) -> str:
    """닫힌 코드펜스 밖 AI 보충 상자를 직전 목록 항목 내용 시작 칸에 맞춰 정렬한다.

    목록 밖이면 맨 앞 칸(0칸)에 두고, 본문 줄과 상자 내부 텍스트·개행 형식은 건드리지 않는다.
    """
    if not note or AI_SUPPLEMENT_HEADER not in note:
        return note
    raw_lines = note.splitlines(keepends=True)
    spans = _ai_supplement_box_spans(raw_lines)
    if not spans:
        return note

    span_by_start = {start: end for start, end in spans}
    fence_lines: set[int] = set()
    for start, end in _closed_fence_spans(raw_lines):
        fence_lines.update(range(start, end))

    out: list[str] = []
    # (marker_col, content_col, is_ordered)
    list_stack: list[tuple[int, int, bool]] = []
    in_paragraph = False
    idx = 0
    n = len(raw_lines)
    while idx < n:
        if idx in span_by_start:
            end = span_by_start[idx]
            target_indent = " " * (list_stack[-1][1] if list_stack else 0)
            for j in range(idx, end):
                raw_line = raw_lines[j]
                eol = (
                    "\r\n"
                    if raw_line.endswith("\r\n")
                    else ("\n" if raw_line.endswith("\n") else "")
                )
                body = raw_line[: len(raw_line) - len(eol)] if eol else raw_line
                out.append(f"{target_indent}{body.lstrip(' \t')}{eol}")
            # 주의: 상자 앞 빈 줄이 없는 직전 인용문과의 CommonMark 병합 및
            # `_AI_SUPPLEMENT_REFERENCE_STOP_RE`로 제외된 본문 줄은 본문 무변경 불변식을 우선한다.
            in_paragraph = False
            idx = end
            continue

        raw_line = raw_lines[idx]
        out.append(raw_line)
        if idx in fence_lines:
            in_paragraph = False
            idx += 1
            continue

        line_no_eol = raw_line.rstrip("\r\n")
        if not line_no_eol.strip():
            in_paragraph = False
            idx += 1
            continue

        ind = _leading_indent_width(line_no_eol)
        base_col = list_stack[-1][1] if list_stack else 0
        # CommonMark: 현재 컨테이너 내용 칸 기준 4칸 이상 들여 쓴 줄은 코드블록이므로 마커·제목에서 제외한다.
        if ind >= base_col + 4:
            in_paragraph = False
            idx += 1
            continue

        is_thematic_break = bool(_AI_SUPPLEMENT_THEMATIC_BREAK_RE.match(line_no_eol))
        marker_match = (
            None
            if is_thematic_break
            else _AI_SUPPLEMENT_LIST_MARKER_RE.match(line_no_eol)
        )
        if marker_match is not None:
            marker = marker_match.group("marker")
            is_ordered = marker[0].isdigit()
            is_non_one_ordered = is_ordered and int(marker[:-1]) != 1
            # CommonMark §5.2: 문단 직후 비-1 시작 순서 마커는 같은 레벨에 열린 순서 목록이 없을 때 문단 연속이다.
            has_same_level_ordered = any(
                mc == ind and is_ord for mc, _cc, is_ord in list_stack
            )
            if in_paragraph and is_non_one_ordered and not has_same_level_ordered:
                while list_stack and ind < list_stack[-1][1]:
                    list_stack.pop()
                in_paragraph = True
            else:
                while list_stack and list_stack[-1][1] > ind:
                    list_stack.pop()
                after = marker_match.group("after")
                after_start = ind + len(marker)
                after_width = _leading_indent_width(after, start_col=after_start)
                content_col = after_start + (after_width if after_width <= 4 else 1)
                list_stack.append((ind, content_col, is_ordered))
                in_paragraph = bool(line_no_eol[after_start + len(after) :].strip())
        elif _AI_SUPPLEMENT_ATX_HEADING_RE.match(line_no_eol) or is_thematic_break:
            # 목록 내부 ATX 제목(ind >= content_col)은 목록을 유지하고 상위/목록 밖 제목·수평선만 pop한다.
            while list_stack and ind < list_stack[-1][1]:
                list_stack.pop()
            in_paragraph = False
        else:
            while list_stack and ind < list_stack[-1][1]:
                list_stack.pop()
            in_paragraph = not line_no_eol.lstrip(" \t").startswith(">")
        idx += 1
    return "".join(out)


def strip_ai_supplement_boxes(note: str) -> str:
    """닫힌 코드펜스 밖의 `AI_SUPPLEMENT_HEADER` 인용 블록을 제거해 본문만 반환한다."""
    if not note or AI_SUPPLEMENT_HEADER not in note:
        return note
    raw_lines = note.splitlines(keepends=True)
    spans = _ai_supplement_box_spans(raw_lines)
    return _remove_line_spans(note, spans)


def remove_ai_supplement_boxes_by_index(note: str, indices: Sequence[int]) -> str:
    """0-based `indices`에 해당하는 `AI_SUPPLEMENT_HEADER` 상자만 제거해 반환한다."""
    if not note or not indices or AI_SUPPLEMENT_HEADER not in note:
        return note
    raw_lines = note.splitlines(keepends=True)
    spans = _ai_supplement_box_spans(raw_lines)
    target = {idx for idx in indices if 0 <= idx < len(spans)}
    if not target:
        return note
    selected = [span for i, span in enumerate(spans) if i in target]
    return _remove_line_spans(note, selected)


def replace_ai_supplement_boxes_by_index(note: str, replacements: Mapping[int, str]) -> str:
    """0-based `replacements`에 지정된 `AI_SUPPLEMENT_HEADER` 상자의 본문 줄만 치환한다.

    기존 상자 헤더(선행 들여쓰기·개행 형식 포함)와 주변 본문은 단 한 글자도 바꾸지 않는다.
    """
    if not note or not replacements or AI_SUPPLEMENT_HEADER not in note:
        return note
    raw_lines = note.splitlines(keepends=True)
    spans = _ai_supplement_box_spans(raw_lines)
    valid_map: dict[int, str] = {
        int(idx): str(body)
        for idx, body in replacements.items()
        if isinstance(idx, int) and not isinstance(idx, bool) and 0 <= idx < len(spans)
    }
    if not valid_map:
        return note

    # 뒤에서부터 치환해 앞선 span 인덱스가 흔들리지 않도록 유지한다.
    header_body = re.sub(r"^[ \t]*>[ \t]?", "", AI_SUPPLEMENT_HEADER).strip()
    out_lines = list(raw_lines)
    for box_idx in sorted(valid_map.keys(), reverse=True):
        start, end = spans[box_idx]
        header_line = raw_lines[start]
        eol = "\r\n" if header_line.endswith("\r\n") else ("\n" if header_line.endswith("\n") else "")
        line_eol = eol or "\n"
        hdr_no_eol = header_line[: len(header_line) - len(eol)] if eol else header_line
        indent = hdr_no_eol[: len(hdr_no_eol) - len(hdr_no_eol.lstrip(" \t"))]
        body_text = valid_map[box_idx].replace("\r\n", "\n").replace("\r", "\n").strip("\n")
        new_body_lines: list[str] = []
        for raw_bline in body_text.splitlines():
            cleaned = re.sub(r"^[ \t]*>[ \t]?", "", raw_bline).rstrip()
            if raw_bline.strip() == AI_SUPPLEMENT_HEADER or cleaned.strip() == header_body:
                continue
            if not cleaned.strip():
                new_body_lines.append(f"{indent}>{line_eol}")
            else:
                new_body_lines.append(f"{indent}> {cleaned}{line_eol}")
        # 본문이 비어 있으면 상자를 건드리지 않고 호출부가 제거 여부를 결정한다.
        if not new_body_lines:
            continue
        # 기존 상자가 헤더만 있고 개행 없이 EOF로 끝나면 본문이 헤더 줄에 붙지 않게 개행을 보탠다.
        if end == start + 1 and not eol:
            out_lines[start] = f"{header_line}{line_eol}"
        # 마지막 본문 줄은 기존 상자의 마지막 줄 개행 유무를 그대로 보존한다.
        if end > start + 1:
            last_orig = raw_lines[end - 1]
            if not last_orig.endswith(("\n", "\r\n")) and new_body_lines[-1].endswith(("\n", "\r\n")):
                new_body_lines[-1] = new_body_lines[-1].rstrip("\r\n")
        elif not eol and new_body_lines[-1].endswith(("\n", "\r\n")):
            new_body_lines[-1] = new_body_lines[-1].rstrip("\r\n")
        out_lines[start + 1 : end] = new_body_lines
    return "".join(out_lines)


def extract_ai_supplement_boxes(note: str) -> list[dict[str, Any]]:
    """닫힌 코드펜스 밖의 `AI_SUPPLEMENT_HEADER` 상자 목록을 추출한다."""
    if not note or AI_SUPPLEMENT_HEADER not in note:
        return []
    raw_lines = note.splitlines(keepends=True)
    boxes: list[dict[str, Any]] = []
    for start, end in _ai_supplement_box_spans(raw_lines):
        body_lines = [
            re.sub(r"^[ \t]*>[ \t]?", "", line.rstrip("\r\n"))
            for line in raw_lines[start + 1 : end]
        ]
        body = "\n".join(body_lines).strip()
        has_source = bool(_AI_SUPPLEMENT_SOURCE_RE.search(body))
        has_date = _has_ai_supplement_date_context(body)
        boxes.append(
            {
                "header": AI_SUPPLEMENT_HEADER,
                "body": body,
                "line_start": start + 1,
                "has_source": has_source,
                "has_date": has_date,
                "has_source_and_date": has_source and has_date,
                "has_source_or_date": has_source or has_date,
            }
        )
    return boxes


def validate_ai_supplement_boxes(note: str, *, source_text: str | None = None) -> list[str]:
    """AI 보충 상자 형식 및 출처·날짜 없는 바뀌는 수치 경고를 반환한다."""
    if not note:
        return []
    raw_lines = note.splitlines(keepends=True)
    fence_lines: set[int] = set()
    for start, end in _closed_fence_spans(raw_lines):
        fence_lines.update(range(start, end))

    warnings: list[str] = []
    # ① 비표준 `[!info] AI 보충` 변형·통합 헤더 탐지
    for idx, raw_line in enumerate(raw_lines):
        if idx in fence_lines:
            continue
        line = raw_line.rstrip("\r\n")
        if _AI_SUPPLEMENT_VARIANT_RE.match(line) and line.strip() != AI_SUPPLEMENT_HEADER:
            warnings.append(
                f"L{idx + 1}: 표준 헤더('{AI_SUPPLEMENT_HEADER}')가 아닌 AI 보충 표시입니다: {line.strip()[:80]}"
            )

    # ② 원문과 다른 바뀔 수 있는 수치(%/원/외화 등)는 수치가 등장한 개별 줄·절 단위로 출처·날짜 확인
    ref_text = source_text if source_text is not None else strip_ai_supplement_boxes(note)
    ref_norm = _normalize_ai_supplement_num_text(ref_text)
    for box in extract_ai_supplement_boxes(note):
        body = str(box["body"])
        seen_unsourced_nums: set[str] = set()
        for line in body.splitlines():
            if not line.strip():
                continue
            clauses = [c.strip() for c in _AI_SUPPLEMENT_CLAUSE_SPLIT_RE.split(line) if c.strip()]
            for clause in clauses:
                has_source = bool(_AI_SUPPLEMENT_SOURCE_RE.search(clause))
                has_date = _has_ai_supplement_date_context(clause)
                if has_source and has_date:
                    continue
                for match in _AI_SUPPLEMENT_VOLATILE_NUM_RE.finditer(clause):
                    tok = match.group(0).strip()
                    tok_norm = _normalize_ai_supplement_num_text(tok)
                    if tok_norm in seen_unsourced_nums:
                        continue
                    left_guard = (
                        r"(?<![0-9.,조억만천백십])"
                        if tok_norm.endswith("원")
                        else r"(?<![0-9.,])"
                    )
                    tok_boundary_re = re.compile(
                        rf"{left_guard}{re.escape(tok_norm)}(?![0-9]|[.,]\d)"
                    )
                    if tok_boundary_re.search(ref_norm):
                        continue
                    seen_unsourced_nums.add(tok_norm)
                    warnings.append(
                        f"L{box['line_start']}: 원문과 다른 바뀔 수 있는 수치({tok})에 출처·날짜(YYYY)가 없습니다."
                    )
    return warnings
