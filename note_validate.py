"""note_validate.py — 결정적 게이트(0토큰) 순수 함수 모음.

설계: 전사·텍스트 합성 노트의 결정적 품질 게이트 (a)~(d).

이 모듈은 LLM을 호출하지 않는다. 네트워크·파일 I/O도 하지 않는다 — 모든
핵심 함수는 문자열/파싱된 구조를 인자로 받아 문자열/구조를 반환하는 순수
함수다(호출자가 전사·노트를 어디서 읽어오는지는 이 모듈의 관심사가 아니다).

게이트 4종(`run_gates`가 순서대로 실행):
  (a) 타임스탬프 정규화 — 모든 `[t=...]` 표기를 `[t=HH:MM:SS]` 단일 형식으로 통일
  (b) 타임스탬프 실재 대조 — 전사(SRT 블록 시각/인라인 표기)에 실존하는지 ±2s
      허용 대조. 미실존 → 표기 제거 + finding 기록
  (c) 완전성 proxy — legacy는 Learning Path 섹션 수, functional은 plan topic과
      자유 `## ` 콘텐츠 헤딩의 최대-cardinality 1:1 매칭(개요 없으면 생략)
  (d) 구조 린트 — legacy는 고정 8섹션, functional은 제목 + 콘텐츠 섹션 존재

(e) 팽창률 게이트(`check_inflation_ratio`) — `run_gates`의
    일부가 아니다. `note_pipe.py::run()`이 `source_kind == "text_post"`일 때만
    하네스 실행 직후 직접 호출하는 별도 post-hoc 게이트다(원문 대비 산출물
    길이 배율 상한 판정).

모델 출력에서 실측된 타임스탬프 형식 편차:
  - deepseek(무료): `[t=32:08:849]` 같은 `MM:SS:ms`를 `:` 구분자로 오기
    (콜론 3개, 세 번째 그룹이 ms) — `note_nvidia_nim_deepseek-ai-deepseek-v4-pro.md`
  - codex-5.5: `[t=00:15:20,159]` — `HH:MM:SS,ms`(쉼표 앞 ms 명시)
    — `note_codex-5.5.md`
  - opus: `[t=00:13:43]` — `HH:MM:SS`(밀리초 없음) + 불확실 시각을
    `[t=01:55:xx? — 아래 Caveats 참조]` 형태로 남김 — `note_opus.md`

**MM:SS:ms 휴리스틱(문서화 필수 결정, 계약 §4)**: `[t=...]` 안에 콜론(:)으로
구분된 그룹이 정확히 3개일 때, 세 번째 그룹의 값으로 분기한다.
  - 세 번째 그룹 > 59 → 초 단위일 수 없으므로 밀리초로 간주하고
    `MM:SS,ms`로 해석한다(deepseek 케이스: `32:08:849` → 32분 08초 849ms).
  - 세 번째 그룹 <= 59 → 정상 초 값이므로 `HH:MM:SS`로 해석한다
    (opus/codex 케이스: `00:13:43` → 0시 13분 43초).
콜론 3그룹이면서 쉼표로 명시적 ms가 더 붙은 경우(`HH:MM:SS,ms`)는 애초에
쉼표가 구분자이므로 이 휴리스틱 분기 이전에 별도 패턴으로 먼저 매치된다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlparse, urlsplit, urlunsplit

from note_structure import (
    _HEADING_RE,
    _indent_width,
    extract_hierarchy_blocks,
    extract_hierarchy_titles,
    extract_no_topic_reason,
    extract_topic_lines,
    has_no_topic_sentinel,
    inspect_note_structure,
    parse_bold_bullet,
    parse_topic_line,
    strip_ai_supplement_boxes,
)

# ---------------------------------------------------------------------------
# 상수 / 정규식
# ---------------------------------------------------------------------------

#: 노트 구조 계약(prompts/note_synthesis.md 노트 구조 계약 블록)의 `## ` 7섹션.
#: 제목(`# <노트 제목>`, level-1) + 이 7개 = 8섹션(계약 §4 "8섹션").
REQUIRED_SECTIONS: tuple[str, ...] = (
    "TLDR",
    "Core Thesis",
    "Concept Map",
    "Learning Path",
    "Frameworks, Methods, and Decision Rules",
    "Examples and Applications",
    "Caveats and Open Questions",
)

_LEARNING_PATH_HEADING = "Learning Path"

#: SRT 블록의 타임코드 한 줄: `HH:MM:SS,ms --> HH:MM:SS,ms`. 시작 시각만 수집.
_SRT_CUE_RE = re.compile(
    r"(?P<h>\d{1,2}):(?P<m>\d{2}):(?P<s>\d{2}),(?P<ms>\d{1,3})\s*-->\s*"
    r"\d{1,2}:\d{2}:\d{2},\d{1,3}"
)

#: 전사 인라인 표기 `[MM:SS]` / `[HH:MM:SS]`(note_synthesis.md 프롬프트가
#: 문서화하는 원시 전사 타임스탬프 스타일). `[t=...]` 노트 표기와는 다른
#: 패턴이므로 별도로 매치한다.
_INLINE_TS_RE = re.compile(r"\[(?P<body>\d{1,2}(?::\d{2}){1,2})\]")

#: 노트 안의 `[t=...]` 토큰 전체(정규화 대상 원본). 대괄호 안에 `]`가 없다는
#: 전제로 non-greedy 없이 `[^\]]*`를 사용한다.
_NOTE_TS_TOKEN_RE = re.compile(r"\[t=(?P<body>[^\]]*)\]")

#: `[t=` 접두 없이 작성된 bare `[HH:MM:SS]` / `[MM:SS]` 타임스탬프 후보.
#: 위키링크(`[[...]]`)와 구분하기 위해 앞뒤 추가 대괄호를 제외한다.
_BARE_TS_TOKEN_RE = re.compile(
    r"(?<!\[)\[(?P<body>\d{1,2}:\d{2}(?::\d{2})?)\](?!\])"
)

#: 마크다운 링크(인라인·이미지·참조 링크·참조 정의) 구간 탐지용 정규식.
_MD_LINK_SPAN_RE = re.compile(
    r"!?\[[^\]]*\]\([^)\n]*\)"
    r"|!?\[[^\]]*\]\[[^\]]*\]"
    r"|^[ \t]*\[[^\]]+\]:[ \t]+\S+",
    re.MULTILINE,
)

#: 불확실 마커(opus 스타일): `xx` 플레이스홀더가 포함된 시각 표기.
#: 예: `[t=01:55:xx? — 아래 Caveats 참조]`, `[t=00:26:xx?]`.
_UNCERTAIN_MARKER_RE = re.compile(r"xx", re.IGNORECASE)

#: `HH:MM:SS,ms` 명시적 쉼표 구분 밀리초(codex 스타일).
_HMS_COMMA_MS_RE = re.compile(
    r"^(?P<h>\d{1,2}):(?P<m>\d{2}):(?P<s>\d{2}),(?P<ms>\d{1,3})$"
)

#: 콜론 3그룹(`A:B:C`) — deepseek(MM:SS:ms 오기) / opus·codex(HH:MM:SS) 공용
#: 패턴. 세 번째 그룹 값으로 실제 의미를 휴리스틱 분기한다(모듈 docstring 참조).
_THREE_COLON_GROUPS_RE = re.compile(
    r"^(?P<g1>\d{1,2}):(?P<g2>\d{1,2}):(?P<g3>\d{2,3})$"
)

#: 콜론 2그룹(`MM:SS`).
_TWO_COLON_GROUPS_RE = re.compile(r"^(?P<m>\d{1,3}):(?P<s>\d{2})$")

#: 캔버스 정규 표기 `HH:MM:SS`(정규화 결과 + 이미 정규화된 입력 판별용).
_CANONICAL_TS_RE = re.compile(r"^(?P<h>\d{2}):(?P<m>\d{2}):(?P<s>\d{2})$")

#: 정규화 이후 노트 본문에서 `[t=HH:MM:SS]`를 다시 찾기 위한 패턴(verify 단계).
_CANONICAL_TOKEN_RE = re.compile(r"\[t=(?P<h>\d{2}):(?P<m>\d{2}):(?P<s>\d{2})\]")

#: Learning Path 하위 섹션(`### `) 헤딩.
_H3_RE = re.compile(r"^### .+$", re.MULTILINE)

#: `## ` 레벨 헤딩(제목 텍스트만 캡처).
_H2_RE = re.compile(r"^## (?P<title>.+?)\s*$", re.MULTILINE)

#: `# ` 레벨(level-1) 제목 헤딩. `## `까지 매치되지 않도록 뒤에 공백이
#: `#`가 아님을 보장.
_H1_RE = re.compile(r"^# (?!#).+$", re.MULTILINE)

#: 닫힌(paired) fenced block만 제거한다. 미닫힌 여는 펜스를 EOF까지
#: 제거하지 않는 것은 의도적 회귀 방지 결정이다.
_FENCE_BLOCK_RE = re.compile(r"(?m)^\s*```.*?^\s*```", re.DOTALL)

# 원문에 그대로 써야 하는 자료가 있을 때, 요약이 그 실물을 덮어버리지 않게
# 잡는 결정론 게이트다. 프롬프트·템플릿·코드·체크리스트라는 말만 언급한 글은
# 대상이 아니다. 실제 지시문 본문이 충분한 길이로 수집됐을 때만 발동한다.
_LITERAL_ARTIFACT_LABEL_RE = re.compile(
    r"(?im)^[ \t]*(?:\*\*)?(?:프롬프트|prompt)(?:\*\*)?[ \t]*[:：][ \t]*"
)
_LITERAL_ARTIFACT_STOP_RE = re.compile(
    r"(?im)^\s*(?:더 보기|show more|편집)\s*$"
)
_LITERAL_ARTIFACT_BOUNDARY_RE = re.compile(
    r"(?m)^(?:---\s*$|\[(?:수집 상태|원문 URL|영상 정보|설명란|전사|본문|원저자 연속글|원저자 댓글|OCR 텍스트|인용 글|인용 글 OCR 텍스트)\]\s*$)"
)
_LITERAL_ARTIFACT_TRAILING_LABEL_RE = re.compile(
    r"(?m)\n\s*\n[^\n:：]{1,30}[:：]\s*\n"
)
_LITERAL_ARTIFACT_SECTION_RE = re.compile(
    r"(?im)^##\s+.*(?:프롬프트|prompt|템플릿|template|체크리스트|checklist|코드|code)"
)
_NUMBERED_ITEM_RE = re.compile(r"(?m)^\s*\d+[.)]\s+")
_LITERAL_ARTIFACT_MIN_CHARS = 160
_LITERAL_ARTIFACT_TOKEN_RE = re.compile(r"[가-힣A-Za-z]{3,}|\d{2,}")
_LITERAL_ARTIFACT_TOKEN_COVERAGE = 0.6
_SOURCE_URL_RE = re.compile(
    r"(?:https?://[^\s<>()\[\]{}\"']+|"
    r"(?<![@A-Za-z0-9.-])(?:[A-Za-z0-9-]+\.)+(?:com|org|net|dev|io|ai|co|kr)"
    r"(?=$|[^A-Za-z0-9_.-]|\.(?![A-Za-z0-9]))"
    r"(?:[:/#?][^\s<>()\[\]{}\"']*)?)",
    re.IGNORECASE,
)
_URL_SECTION_RE = re.compile(r"(?im)^##\s+.*(?:링크|url|URL|자료|repository|저장소)")
_LINK_ONLY_SECTION_RE = re.compile(r"(?im)^##\s+.*(?:링크|(?<![A-Za-z])url(?![A-Za-z]))")
_LINK_ONLY_KEYWORD_RE = re.compile(r"(?:링크|(?<![A-Za-z])url(?![A-Za-z]))", re.IGNORECASE)
_COPYABLE_ARTIFACT_SECTION_RE = re.compile(
    r"(?:프롬프트|템플릿|체크리스트|코드|명령어|스크립트|"
    r"(?<![A-Za-z])(?:prompt|template|checklist|code|command|script)s?(?![A-Za-z]))",
    re.IGNORECASE,
)
_QUOTED_REF_SECTION_RE = re.compile(r"인용\s*글\s*참고", re.IGNORECASE)
# 스스로 덤프임을 명시한 제목만 본문과 무관하게 적발한다.
_EXPLICIT_OCR_UI_DUMP_HEADING_RE = re.compile(
    r"(?:ocr\s*원문\s*표기|ui\s*덤프|화면\s*(?:캡처\s*)?(?:ocr\s*)?덤프)",
    re.IGNORECASE,
)
# 그 밖의 UI·화면 관련 제목은 본문에 화면 글자(chrome_hits)가 몰려 있을 때만 적발한다.
_OCR_UI_DUMP_HEADING_RE = re.compile(
    r"(?:"
    r"ocr\s*원문"
    r"|ui\s*(?:원문|문구|텍스트|표기|요소|버튼|메뉴)"
    r"|화면\s*(?:캡처\s*)?(?:ocr\s*)?(?:원문|버튼|메뉴|ui)"
    r"|(?:버튼|메뉴|탭|내비게이션)[^\n]{0,20}(?:목록|원문|표기|덤프|문구|캡처)"
    r"|(?:목록|원문|표기|덤프|문구|캡처)[^\n]{0,20}(?:버튼|메뉴|탭|내비게이션)"
    r")",
    re.IGNORECASE,
)
_UI_CHROME_TOKEN_RE = re.compile(
    r"(?:"
    r"sign\s*in|sign\s*up|log\s*in|log\s*out|sign\s*out"
    r"|star|fork|watch|issues|pull\s*requests?|actions|projects|security|insights|settings|code"
    r"|download|upload|copy|share|save|cancel|submit|close|menu|home|search|notifications?"
    r"|profile|follow|subscribe|like|reply|repost|bookmark|more|show\s*more|read\s*more"
    r"|edit|delete|next|back|done|apply|export|import|continue|skip|get\s*started|try\s*free"
    r"|로그인|회원\s*가입|가입\s*하기|로그아웃|더\s*보기|공유|저장|취소|확인|닫기|검색|알림|설정"
    r"|홈|메뉴|프로필|팔로우|구독|좋아요|답글|북마크|복사|다운로드|내보내기|가져오기"
    r"|새로\s*만들기|편집|삭제|업로드|파일\s*선택|뒤로|다음|완료|적용|시작\s*하기|계속"
    r")(?:\s*\d+(?:\.\d+)?[kmb]?)?",
    re.IGNORECASE,
)
_CLI_COMMAND_LINE_RE = re.compile(
    r"(?:^\$\s+\S|"
    r"\b(?:npm|pnpm|yarn|npx|pip3?|uv|git|curl|wget|python3?|node|docker|brew|apt|cd)\s+\S|"
    r"\bexport\s+[A-Za-z_][A-Za-z0-9_]*=|"
    r"\bset\s+(?:-[a-zA-Z]+|[A-Za-z_][A-Za-z0-9_]*=))"
)
_PROSE_END_RE = re.compile(
    r"(?:[.!?]$|\s+\S*(?:니다|세요|십시오|다|요|음|함|됨|임)$)"
)
_LIST_PREFIX_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_H2_LINE_RE = re.compile(r"^##\s+(?P<title>.+?)\s*$")
_UI_ROW_SEP_RE = re.compile(r"\s*[·|>›/]\s*")
_BARE_FILENAME_ENTRY_RE = re.compile(
    r"^\s*(?:[-*+]|\d+[.)])?\s*[`*_]*"
    r"(?P<name>[A-Za-z0-9._-]+\.(?:js|mjs|cjs|ts|tsx|jsx|json|ya?ml|toml|md|txt|py|rs|go|sh|bat|ps1|css|scss|html?|xml|lock|map|cfg|ini|env|csv|sql|log))"
    r"[`*_]*(?=$|\s|[—–:：-])",
    re.IGNORECASE,
)
_SOURCE_NUMBERED_ITEM_RE = re.compile(
    r"(?m)^\s*(?:#{1,6}\s*)?(?P<number>\d+)[.)]\s+(?P<body>\S.+)$"
)
_NOTE_NUMBERED_ITEM_RE = re.compile(
    r"(?m)^\s*(?:#{1,6}\s*|[-*+]\s+)?(?P<number>\d+)[.)]\s+(?P<body>\S.+)$"
)
_SOURCE_NUMBERED_MIN_ITEMS = 2

_TEXT_POST_BLOCK_LABEL_RE = re.compile(
    r"^\[(?P<label>수집 상태|본문|원저자 연속글|원저자 댓글|OCR 텍스트|인용 글|인용 글 OCR 텍스트)\]\s*$"
)
_QUOTED_BLOCK_LABELS = frozenset({"인용 글", "인용 글 OCR 텍스트"})
_PRIMARY_BODY_LABELS = frozenset({"본문", "원저자 연속글"})
_PRIMARY_SECTION_LABELS = frozenset({"수집 상태", "본문", "원저자 연속글", "원저자 댓글", "OCR 텍스트"})
_CARD_NEWS_CAPTION_MAX_CHARS = 100
_CARD_NEWS_OCR_MIN_CHARS = 40
_OPEN_FENCE_RE = re.compile(r"^[ \t]*(?P<fence>`{3,}|~{3,})(?P<info>[^\n]*)$")


def _assembled_block_headers(lines: list[str]) -> list[tuple[int, str]]:
    """코드펜스 밖의 소스 조립 구분(`---` 직후 또는 문서 첫 비공백 줄) 블록 헤더만 추린다."""
    first_non_empty = next((i for i, ln in enumerate(lines) if ln.strip()), None)
    if first_non_empty is None:
        return []
    headers: list[tuple[int, str]] = []
    prev_non_empty_idx: int | None = None
    in_fence = False
    fence_char = ""
    fence_len = 0
    for idx, line in enumerate(lines):
        if in_fence:
            stripped_fence = line.strip(" \t")
            if len(stripped_fence) >= fence_len and stripped_fence == fence_char * len(stripped_fence):
                in_fence = False
                fence_char = ""
                fence_len = 0
            continue
        fence_match = _OPEN_FENCE_RE.match(line)
        if fence_match is not None:
            fence_token = fence_match.group("fence")
            info_token = fence_match.group("info").strip()
            if not (fence_token[0] == "`" and "`" in info_token):
                in_fence = True
                fence_char = fence_token[0]
                fence_len = len(fence_token)
                prev_non_empty_idx = idx
                continue
        stripped = line.strip()
        if not stripped:
            continue
        match = _TEXT_POST_BLOCK_LABEL_RE.match(stripped)
        if match is not None:
            is_doc_start = idx == first_non_empty
            has_hr_before = prev_non_empty_idx is not None and lines[prev_non_empty_idx].strip() == "---"
            if is_doc_start or has_hr_before:
                headers.append((idx, match.group("label")))
        prev_non_empty_idx = idx
    return headers


def _trim_preceding_hr(kept_lines: list[str]) -> None:
    while kept_lines and not kept_lines[-1].strip():
        kept_lines.pop()
    if kept_lines and kept_lines[-1].strip() == "---":
        kept_lines.pop()
        while kept_lines and not kept_lines[-1].strip():
            kept_lines.pop()


def strip_quoted_source_blocks(source: str) -> str:
    """문자열 폴백: 원글 필수 보존·구조 하한 판정에서 피인용 참조 블록([인용 글]·[인용 글 OCR 텍스트])을 제외한다.

    코드펜스 내부의 표식을 무시하고, 원글 구역이 나온 뒤 조립 구분선(`---`)
    다음에 시작하는 첫 피인용 구역에서 잘라 피인용 안쪽의 가짜 `[본문]` 예시가
    피인용 링크를 되살리지 않도록 한다.
    """
    if "[인용 글" not in source:
        return source

    lines = source.splitlines()
    headers = _assembled_block_headers(lines)
    if not headers:
        return source

    cut_line: int | None = None
    for _line_idx, label in headers:
        if label in _QUOTED_BLOCK_LABELS:
            cut_line = _line_idx
            break

    if cut_line is None:
        return source

    kept_lines = list(lines[:cut_line])
    _trim_preceding_hr(kept_lines)
    return "\n".join(kept_lines)


def _block_body_char_counts(lines: list[str], headers: list[tuple[int, str]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for pos, (start_idx, label) in enumerate(headers):
        end_idx = headers[pos + 1][0] if pos + 1 < len(headers) else len(lines)
        body_lines = list(lines[start_idx + 1 : end_idx])
        if pos + 1 < len(headers):
            _trim_preceding_hr(body_lines)
        text = "\n".join(body_lines).strip()
        counts[label] = counts.get(label, 0) + len(text)
    return counts


def should_preserve_cardnews_ocr(prose_chars: int, ocr_chars: int) -> bool:
    """단문 안내 캡션(<100자) + 실질 OCR 카드뉴스(>= max(40, prose*2)) 여부."""
    return prose_chars < _CARD_NEWS_CAPTION_MAX_CHARS and ocr_chars >= max(
        _CARD_NEWS_OCR_MIN_CHARS, prose_chars * 2
    )


def strip_supplementary_ocr_blocks(source: str, *, primary_already_isolated: bool = False) -> str:
    """실질적 주 본문(`[본문]`·`[원저자 연속글]`)이 있을 때만 보조 `[OCR 텍스트]` 블록을 제외한다.

    무캡션 카드뉴스는 물론, 한 줄 안내 캡션(<100자) 뒤에 본론 역할의 실질적
    `[OCR 텍스트]`가 이어지는 카드뉴스에서는 `[OCR 텍스트]`를 원문 그대로 보존한다.
    """
    primary = source if primary_already_isolated else strip_quoted_source_blocks(source)
    if "[OCR 텍스트]" not in primary:
        return primary

    lines = primary.splitlines()
    headers = _assembled_block_headers(lines)
    if not any(label in _PRIMARY_BODY_LABELS for _idx, label in headers):
        return primary

    counts = _block_body_char_counts(lines, headers)
    prose_chars = counts.get("본문", 0) + counts.get("원저자 연속글", 0)
    ocr_chars = counts.get("OCR 텍스트", 0)
    if should_preserve_cardnews_ocr(prose_chars, ocr_chars):
        return primary

    header_map = {idx: label for idx, label in headers}
    kept_lines: list[str] = []
    skipping_ocr = False
    for idx, line in enumerate(lines):
        label = header_map.get(idx)
        if label == "OCR 텍스트":
            _trim_preceding_hr(kept_lines)
            skipping_ocr = True
            continue
        if label is not None:
            skipping_ocr = False
        if not skipping_ocr:
            kept_lines.append(line)
    return "\n".join(kept_lines)


@dataclass(frozen=True)
class Finding:
    """게이트가 남기는 단일 발견 사항.

    Attributes:
        kind: 발견 종류. "ts_normalized" | "uncertain_ts" | "ts_removed" |
            "ts_unparseable_removed" | "completeness" | "structure".
        detail: 사람이 읽을 수 있는 상세 설명(값·개수 등).
        context: 해당 발견의 주변 문맥(발췌). 없으면 빈 문자열.
    """

    kind: str
    detail: str
    context: str = ""


@dataclass(frozen=True)
class GateResult:
    """`run_gates`의 반환값 — 정규화+정제된 노트와 전체 findings·메타.

    Attributes:
        note: 게이트 4종을 모두 거친 노트 본문(정규화 + 미실존 타임스탬프 제거).
        findings: 게이트 실행 중 수집된 모든 Finding(순서 보존).
        meta: 품질메타 요약 dict. 키:
            ts_total, ts_verified, ts_removed, ts_normalized(모두 int),
            completeness(str "N/M" | None), structure_ok(bool).
    """

    note: str
    findings: list[Finding]
    meta: dict[str, object]


def _strip_fences(note: str) -> str:
    """헤딩 추출 전에 닫힌(paired) fenced block만 제거한다."""
    return _FENCE_BLOCK_RE.sub("", note)


def _seconds_from_groups(hours: int, minutes: int, seconds: int) -> int:
    return hours * 3600 + minutes * 60 + seconds


def parse_transcript_timestamps(transcript: str) -> list[int]:
    """전사 문자열에서 모든 타임스탬프 인스턴트를 초 단위로 추출한다.

    다음 두 형식을 처리한다:
      - SRT 큐 블록: `HH:MM:SS,ms --> HH:MM:SS,ms` (시작 시각만 수집)
      - 인라인 `[MM:SS]` / `[HH:MM:SS]` (note_synthesis.md가 문서화하는
        원시 전사 스타일)

    Returns:
        중복 제거·오름차순 정렬된 초 단위 리스트.
    """
    seconds_set: set[int] = set()

    for match in _SRT_CUE_RE.finditer(transcript):
        h, m, s = int(match["h"]), int(match["m"]), int(match["s"])
        seconds_set.add(_seconds_from_groups(h, m, s))

    for match in _INLINE_TS_RE.finditer(transcript):
        parts = match["body"].split(":")
        if len(parts) == 2:
            m, s = int(parts[0]), int(parts[1])
            seconds_set.add(_seconds_from_groups(0, m, s))
        elif len(parts) == 3:
            h, m, s = int(parts[0]), int(parts[1]), int(parts[2])
            seconds_set.add(_seconds_from_groups(h, m, s))

    return sorted(seconds_set)


def _classify_ts_body(body: str) -> tuple[int, int, int] | None:
    """`[t=...]` 안쪽 문자열을 (h, m, s) 튜플로 분류한다.

    파싱 불가면 None을 반환한다(호출자가 ts_unparseable_removed로 지운다).
    """
    stripped = body.strip()

    comma_match = _HMS_COMMA_MS_RE.match(stripped)
    if comma_match:
        return int(comma_match["h"]), int(comma_match["m"]), int(comma_match["s"])

    three_group_match = _THREE_COLON_GROUPS_RE.match(stripped)
    if three_group_match:
        g1, g2, g3 = (
            int(three_group_match["g1"]),
            int(three_group_match["g2"]),
            int(three_group_match["g3"]),
        )
        # MM:SS:ms 휴리스틱(모듈 docstring 참조): 세 번째 그룹 > 59 → ms로 간주.
        if g3 > 59:
            return 0, g1, g2
        return g1, g2, g3

    two_group_match = _TWO_COLON_GROUPS_RE.match(stripped)
    if two_group_match:
        return 0, int(two_group_match["m"]), int(two_group_match["s"])

    return None


def _fenced_code_spans(text: str) -> list[tuple[int, int]]:
    """닫힌(paired) 코드 펜스(```` ``` ```` / `~~~`)의 `(start, end)` 구간 목록을 반환한다."""
    spans: list[tuple[int, int]] = []
    in_fence = False
    fence_start = 0
    fence_char = ""
    fence_len = 0
    offset = 0
    for line in text.splitlines(keepends=True):
        line_end = offset + len(line)
        body = line.rstrip("\r\n")
        if in_fence:
            stripped_fence = body.strip(" \t")
            if len(stripped_fence) >= fence_len and stripped_fence == fence_char * len(stripped_fence):
                spans.append((fence_start, line_end))
                in_fence = False
                fence_char = ""
                fence_len = 0
        else:
            fence_match = _OPEN_FENCE_RE.match(body)
            if fence_match is not None:
                fence_token = fence_match.group("fence")
                info_token = fence_match.group("info").strip()
                if not (fence_token[0] == "`" and "`" in info_token):
                    in_fence = True
                    fence_start = offset
                    fence_char = fence_token[0]
                    fence_len = len(fence_token)
        offset = line_end
    return spans


def _span_overlaps_any(start: int, end: int, spans: list[tuple[int, int]]) -> bool:
    for lo, hi in spans:
        if start < hi and end > lo:
            return True
    return False


def _markdown_link_spans(
    text: str, fenced_spans: list[tuple[int, int]]
) -> list[tuple[int, int]]:
    """코드 펜스 밖의 마크다운 링크·이미지·참조 정의 `(start, end)` 구간을 수집한다."""
    return [
        (m.start(), m.end())
        for m in _MD_LINK_SPAN_RE.finditer(text)
        if not _span_overlaps_any(m.start(), m.end(), fenced_spans)
    ]


def _classify_bare_ts_body(body: str) -> tuple[int, int, int] | None:
    """bare `[HH:MM:SS]` / `[MM:SS]` 안쪽 문자열을 유효 범위 내 `(h, m, s)`로 해석한다."""
    parts = body.split(":")
    if len(parts) == 3:
        h, m, s = int(parts[0]), int(parts[1]), int(parts[2])
        if 0 <= h <= 99 and 0 <= m <= 59 and 0 <= s <= 59:
            return h, m, s
        return None
    if len(parts) == 2:
        m, s = int(parts[0]), int(parts[1])
        if 0 <= m <= 59 and 0 <= s <= 59:
            return 0, m, s
        return None
    return None


def _pick_ts_removal_sentinel(text: str) -> str:
    base = "\x00TS_REMOVED\x00"
    if base not in text:
        return base
    idx = 0
    while f"\x00TS_REMOVED_{idx}\x00" in text:
        idx += 1
    return f"\x00TS_REMOVED_{idx}\x00"


def _unwrap_empty_single_backtick_spans(text: str, sentinel: str) -> str:
    """각 줄에서 실제 짝이 맞는 단일 백틱 코드스팬 중 내부가 `sentinel`만 남은 것만 벗긴다.

    인접한 별도 코드스팬(예: `` `ChatGPT` S `Claude` ``)의 닫는 백틱과 여는 백틱을
    잘못 한 쌍으로 묶어 병합하는 오동작(F3)을 방지하기 위해 줄 단위 토큰 스캔을 사용한다.
    """
    out_lines: list[str] = []
    for line in text.splitlines(keepends=True):
        if sentinel not in line or "`" not in line:
            out_lines.append(line)
            continue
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
            close = line.find("`" * tick_len, j)
            # 같은 길이의 닫는 백틱 런(앞뒤로 추가 백틱이 붙지 않은)을 찾는다.
            while close != -1 and (
                (close > j and line[close - 1] == "`")
                or (close + tick_len < n and line[close + tick_len] == "`")
            ):
                close = line.find("`" * tick_len, close + 1)
            if close == -1:
                result.append(line[i:j])
                i = j
                continue
            inner = line[j:close]
            if tick_len == 1 and inner.strip(" \t") == sentinel:
                result.append(sentinel)
            else:
                result.append(line[i : close + tick_len])
            i = close + tick_len
        out_lines.append("".join(result))
    return "".join(out_lines)


def _cleanup_removed_ts_artifacts(text: str, sentinel: str) -> str:
    """제거된 타임스탬프 위치 주변의 빈 백틱·고아 범위 기호(`~`/`-`)·빈 괄호를 정리한다."""
    s_esc = re.escape(sentinel)
    left_range_re = re.compile(rf"(\[t=[^\]]+\]`?)[ \t]*[~〜\-–][ \t]*{s_esc}")
    right_range_re = re.compile(
        rf"{s_esc}[ \t]*[~〜\-–][ \t]*(?=`?\[t=|`?{s_esc})"
    )
    empty_paren_re = re.compile(rf"\([ \t]*{s_esc}[ \t]*\)")
    trailing_comma_re = re.compile(
        rf"(\[t=[^\]]+\]`?)[ \t]*,[ \t]*{s_esc}(?=[ \t]*(?:[.,;:!?)\]}}]|$|\n))"
    )
    space_between_re = re.compile(rf"[ \t]+{s_esc}(?=[ \t])")
    space_before_punct_re = re.compile(rf"[ \t]+{s_esc}(?=[.,;:!?)\]}}]|$|\n)")
    space_after_open_re = re.compile(rf"(?<=[(\[{{])[ \t]*{s_esc}[ \t]+")

    cleaned = _unwrap_empty_single_backtick_spans(text, sentinel)
    # 연쇄 범위(`A~S~S`, `` `S~S` ``)까지 완전히 수렴시킨다.
    for _ in range(4):
        prev = cleaned
        cleaned = left_range_re.sub(r"\1", cleaned)
        cleaned = right_range_re.sub("", cleaned)
        cleaned = _unwrap_empty_single_backtick_spans(cleaned, sentinel)
        if cleaned == prev:
            break

    cleaned = empty_paren_re.sub(sentinel, cleaned)
    cleaned = trailing_comma_re.sub(r"\1", cleaned)
    cleaned = space_between_re.sub("", cleaned)
    cleaned = space_before_punct_re.sub("", cleaned)
    cleaned = space_after_open_re.sub("", cleaned)
    return cleaned.replace(sentinel, "")


def _is_text_post_source(source: str) -> bool:
    """`[본문]`·`[수집 상태]`·`[OCR 텍스트]` 등 text_post 조립 블록이 있고 `[전사]` 블록이 없으면 True."""
    lines = source.splitlines()
    if not _assembled_block_headers(lines):
        return False
    return not any(ln.strip() == "[전사]" for ln in lines)


def normalize_timestamps(
    note: str, *, normalize_bare: bool = True
) -> tuple[str, list[Finding]]:
    """노트 안의 `[t=...]` 및(옵션) bare `[HH:MM:SS]`/`[MM:SS]` 토큰을 `[t=HH:MM:SS]`로 재작성한다.

    불확실 마커(`xx` 포함, 예: `[t=01:55:xx? ...]`)는 그대로 두고
    kind="uncertain_ts" finding만 남긴다(값을 지어내지 않는다).
    파싱 가능한 값은 재작성 후 kind="ts_normalized" finding을 남긴다.
    한 괄호에 쉼표로 이은 여러 시각(`[t=00:49:01, 00:50:07]`)은 값마다 정규화해
    `[t=HH:MM:SS, t=HH:MM:SS]`로 쓴다. 읽을 수 없는 값(`02:22:0`처럼 잘린 값)은
    추정해 채우지 않고 지운다 — kind="ts_unparseable_removed"(
    그대로 두었더니 깨진 표기가 노트에 남았다).

    `normalize_bare=True`이면 코드 펜스·마크다운 링크·위키링크 밖의
    bare `[HH:MM:SS]`/`[MM:SS]` 타임스탬프도 `[t=HH:MM:SS]`로 정규화하여 후속
    `verify_timestamps`가 동일 기준으로 검증·제거할 수 있게 한다.
    """
    findings: list[Finding] = []
    fenced_spans = _fenced_code_spans(note)

    def _replace(match: re.Match[str]) -> str:
        if _span_overlaps_any(match.start(), match.end(), fenced_spans):
            return match.group(0)
        original = match.group(0)
        body = match["body"]

        if _UNCERTAIN_MARKER_RE.search(body):
            findings.append(
                Finding(kind="uncertain_ts", detail=original, context=original)
            )
            return original

        values: list[str] = []
        for part in body.split(","):
            part = part.strip()
            part = part[2:].strip() if part.startswith("t=") else part
            parsed = _classify_ts_body(part)
            if parsed is None:
                # 창작하지 않는다 — 읽을 수 없는 값은 지우고 기록만 남긴다.
                findings.append(
                    Finding(kind="ts_unparseable_removed", detail=part, context=original)
                )
                continue
            h, m, s = parsed
            values.append(f"t={h:02d}:{m:02d}:{s:02d}")
        canonical = f"[{', '.join(values)}]" if values else ""
        if values and canonical != original:
            findings.append(
                Finding(kind="ts_normalized", detail=f"{original} -> {canonical}")
            )
        return canonical

    normalized = _NOTE_TS_TOKEN_RE.sub(_replace, note)

    if normalize_bare:
        fenced_after = _fenced_code_spans(normalized)
        link_spans = _markdown_link_spans(normalized, fenced_after)

        def _replace_bare(match: re.Match[str]) -> str:
            start, end = match.start(), match.end()
            if _span_overlaps_any(start, end, fenced_after):
                return match.group(0)
            if _span_overlaps_any(start, end, link_spans):
                return match.group(0)
            if end < len(normalized) and normalized[end] in ("(", "["):
                return match.group(0)
            parsed = _classify_bare_ts_body(match["body"])
            if parsed is None:
                return match.group(0)
            h, m, s = parsed
            canonical = f"[t={h:02d}:{m:02d}:{s:02d}]"
            findings.append(
                Finding(
                    kind="ts_normalized",
                    detail=f"{match.group(0)} -> {canonical}",
                    context="bare_ts",
                )
            )
            return canonical

        normalized = _BARE_TS_TOKEN_RE.sub(_replace_bare, normalized)

    return normalized, findings


def _context_around(text: str, start: int, end: int, radius: int = 40) -> str:
    lo = max(0, start - radius)
    hi = min(len(text), end + radius)
    return text[lo:hi]


def verify_timestamps(
    note: str, transcript_seconds: list[int], tolerance_s: int = 2
) -> tuple[str, list[Finding]]:
    """정규화된 `[t=HH:MM:SS]` 각각이 전사에 실존하는지 대조한다.

    ±tolerance_s 이내에 전사 인스턴트가 하나도 없으면 해당 표기를 노트에서
    제거하고(kind="ts_removed") 주변 40자 문맥을 기록한다. 제거된 표기 주변에
    남는 빈 백틱(`` `` ``)·고아 범위 연결 기호(`~`/`-`)·빈 괄호(`()`)도 함께
    정리한다. 코드 펜스 내부와 불확실 마커(`normalize_timestamps`가 이미
    uncertain_ts로 남긴 것)는 건드리지 않는다.
    """
    findings: list[Finding] = []
    fenced_spans = _fenced_code_spans(note)
    sentinel = _pick_ts_removal_sentinel(note)
    removed_any = False

    if not transcript_seconds:
        # 대조할 전사 시각이 아예 없으면 모든 canonical 표기가 미실존 —
        # 하지만 이는 전사 파싱 실패 가능성이 높으므로 빈 리스트를
        # "전부 제거 대상"으로 취급하지 않고, 호출자가 판단하도록 그대로
        # verify를 진행한다(빈 리스트 = 모든 대조가 실패하는 것이 맞는 동작).
        pass

    def _tolerant_match(seconds: int) -> bool:
        return any(abs(seconds - ts) <= tolerance_s for ts in transcript_seconds)

    def _replace(match: re.Match[str]) -> str:
        nonlocal removed_any
        if _span_overlaps_any(match.start(), match.end(), fenced_spans):
            return match.group(0)
        h, m, s = int(match["h"]), int(match["m"]), int(match["s"])
        seconds = _seconds_from_groups(h, m, s)
        if _tolerant_match(seconds):
            return match.group(0)

        context = _context_around(note, match.start(), match.end())
        findings.append(
            Finding(kind="ts_removed", detail=match.group(0), context=context)
        )
        removed_any = True
        return sentinel

    verified_note = _CANONICAL_TOKEN_RE.sub(_replace, note)
    if removed_any:
        verified_note = _cleanup_removed_ts_artifacts(verified_note, sentinel)
    return verified_note, findings


def _extract_learning_path_titles(note: str) -> list[str]:
    """`## Learning Path` 아래 `### ` 헤딩의 제목 텍스트만 순서대로 추출한다.

    결측 topic 이름을 계산하려면 최종 노트가 실제로 커버한
    섹션 "제목"이 필요하다(기존 `_count_learning_path_sections`는 개수만
    반환). 정확 문자열 일치가 아니라 완화 매칭(`_topic_covered`)에 쓰이므로
    여기서는 원문 그대로(strip만) 반환한다.
    """
    h2_matches = list(_H2_RE.finditer(note))
    lp_start: int | None = None
    lp_end = len(note)

    for idx, match in enumerate(h2_matches):
        if match["title"].strip() == _LEARNING_PATH_HEADING:
            lp_start = match.end()
            if idx + 1 < len(h2_matches):
                lp_end = h2_matches[idx + 1].start()
            break

    if lp_start is None:
        return []

    segment = note[lp_start:lp_end]
    return [
        h3.group(0).removeprefix("### ").strip() for h3 in _H3_RE.finditer(segment)
    ]


#: topic 커버 판정 임계. 두 제목의 토큰 집합 **Jaccard
#: 유사도**(교집합/합집합)가 이 값 이상이면 커버로 본다. 0.6은:
#:   - "결제 퍼널 최적화" vs "결제 퍼널 최적화 전략"(재서술) = 3/4 = 0.75 → 커버
#:   - "전략" vs "가격 전략 심화"(우연 1토큰 겹침) = 1/3 = 0.33 → 미커버
#:   - "첫 번째 개념" vs "두 번째 개념"(구분 토큰 하나 다름) = 2/4 = 0.5 → 미커버
#: 를 모두 올바르게 가르는 균형값이다.
_TOPIC_COVER_JACCARD_THRESHOLD = 0.6


def _normalize_topic_label(title: str) -> str:
    """topic 제목을 완화 비교용으로 정규화한다(공백 축약 + 소문자화)."""
    return re.sub(r"\s+", " ", title).strip().lower()


def _significant_tokens(title: str) -> set[str]:
    """정규화된 제목을 토큰 집합으로 분해한다.

    영문/숫자 연속과 한글 음절 연속을 토큰으로 본다. 한국어는 "첫/두/세"처럼
    1음절 토큰이 topic을 구분하는 유의 정보일 수 있으므로 길이로 버리지
    않는다 — 대신 판정을 raw substring이 아니라 Jaccard 유사도로 바꿔
    우연 매칭을 억제한다(`_topic_covered`).
    """
    normalized = _normalize_topic_label(title)
    return set(re.findall(r"[0-9a-z]+|[가-힣]+", normalized))


def _topic_covered(topic_title: str, section_titles: list[str]) -> bool:
    """`topic_title`이 최종 노트의 Learning Path 섹션 제목 중 하나로 커버됐는지
    **토큰 집합 Jaccard 유사도 임계**로 판정한다.

    기존 구현은 정규화 후 raw 양방향 substring 포함(`a in b or b in a`)을
    썼는데, 이는 두 방향 모두에서 오매칭했다:
      (a) 짧은 generic topic("전략")이 무관한 긴 섹션("가격 전략 심화")에
          우연 포함돼 실제 누락을 "커버됨"으로 숨김 → 거짓 verified=True.
      (b) 짧은 섹션 제목이 긴 topic에 포함돼 오매칭.
    LLM 생성 제목은 도메인 어휘 반복이 흔해 실전 위험이 크다.

    대신 여기서는 양쪽을 토큰 집합으로 분해하고 **Jaccard 유사도(교집합/
    합집합)가 `_TOPIC_COVER_JACCARD_THRESHOLD` 이상일 때만** 커버로 본다.
    Jaccard는 대칭적이라 "짧은 쪽/긴 쪽" 방향 편향이 없고, 우연히 흔한
    토큰 하나만 겹치는 경우(합집합이 커서 비율이 낮음)를 자연스럽게
    걸러낸다.
    """
    topic_tokens = _significant_tokens(topic_title)
    if not topic_tokens:
        return False

    for section_title in section_titles:
        section_tokens = _significant_tokens(section_title)
        if not section_tokens:
            continue
        union = topic_tokens | section_tokens
        jaccard = len(topic_tokens & section_tokens) / len(union)
        if jaccard >= _TOPIC_COVER_JACCARD_THRESHOLD:
            return True
    return False


def check_completeness(
    note: str,
    plan_topic_count: int | None,
    *,
    plan_topics: list[str] | None = None,
) -> list[Finding]:
    """`## Learning Path` 아래 `### ` 섹션 수를 개요 topics 수와 대조한다.

    `plan_topic_count`가 None이면 개요가 없다는 뜻이므로 검사를 생략한다
    ("개요 없으면 검사 생략").

    `plan_topics`가 주어지면(plan topic 이름
    리스트) 단순 개수 미달뿐 아니라 **어느 topic이 최종 노트에서 커버되지
    않았는지**까지 계산해 `Finding.detail`에 이름을 명시한다. repair 패스가
    "15/16" 같은 카운트 문자열만 받으면 무엇을 추가해야 하는지 전혀 알 수
    없다 — 이 이름 목록이 `_render_findings_for_repair`(note_harness.py)를
    거쳐 repair user message에 그대로 노출돼야 실제로 고칠 수 있다.

    `plan_topics`가 없으면(하위 호환 — 예: V0G처럼 plan 자체가 없는 경로,
    또는 개수만 아는 옛 호출자) 기존처럼 카운트 기반 detail로 폴백한다.
    """
    if plan_topic_count is None:
        return []

    section_count = _count_learning_path_sections(note)
    if section_count >= plan_topic_count:
        return []

    if not plan_topics:
        return [
            Finding(
                kind="completeness",
                detail=f"{section_count}/{plan_topic_count}",
            )
        ]

    section_titles = _extract_learning_path_titles(note)
    missing_topics = [
        title for title in plan_topics if not _topic_covered(title, section_titles)
    ]

    if not missing_topics:
        # 이름 매칭상 전부 커버됐지만 개수는 여전히 미달(예: plan_topic_count가
        # plan_topics보다 큰 특수 케이스) — 카운트 기반 detail로 폴백한다.
        return [
            Finding(
                kind="completeness",
                detail=f"{section_count}/{plan_topic_count}",
            )
        ]

    missing_list = ", ".join(missing_topics)
    return [
        Finding(
            kind="completeness",
            detail=f"{section_count}/{plan_topic_count} — 누락된 topic: {missing_list}",
        )
    ]


#: 한 topic 섹션이 담아야 할 「원문 근거 항목」의 최소 비율. plan이 뽑은
#: key_numbers·proper_nouns 중 **원문에 실제로 있는 것만** 요구 대상으로 삼고,
#: 그중 이 비율 이상이 해당 섹션 본문에 있으면 그 topic은 커버된 것으로 본다.
#: 값은 2026-08-24 실측으로 잡았다(`tools/completeness_calib.py`, 표본 12개 —
#: 최소 0.778 · 중앙 1.000). 정상 노트를 떨어뜨리지 않으면서 "헤딩만 만들고 속을
#: 비운" 회피(비율 0)는 잡는 값이다.
#:
#: **앵커(§A) 적용 후에 다시 쟀다.** 그 전 측정(표본 27개, 최소 0.857 → 0.8)은
#: 무효다 — 그때는 plan이 topic을 4·7·14개로 제멋대로 쪼갰고, 잘게 쪼갤수록 topic당
#: 요구 항목이 1~2개라 비율이 자동으로 1.0이 됐다. 개수를 소스에 고정하자 topic당
#: 항목이 늘면서 최소값이 0.857에서 0.778로 내려갔다. 흔들리는 하네스 위에서 잰
#: 고정값으로 임계를 잡으면 안 된다는 교훈이 이 자리에서도 그대로였다.
_TOPIC_CONTENT_COVER_RATIO = 0.7


#: 눈으로는 같은 글자인데 코드포인트가 다른 문장부호. 모델은 `ugc-character`를
#: `ugc‑character`(U+2011 비분리 하이픈)로 옮겨 적고, ASCII 따옴표를 활자 따옴표로
#: 바꾼다. 접어두지 않으면 **노트가 담고 있는 내용을 "안 담았다"고 판정**한다 —
#: 2026-08-24 실측에서 repair가 4회 연속 같은 지적을 못 지운 원인이 이것이었다.
#: 고칠 게 없는데 계속 지적당하니 수렴할 수가 없었다.
_PUNCT_FOLD = str.maketrans({
    chr(0x2010): "-", chr(0x2011): "-", chr(0x2012): "-", chr(0x2013): "-",
    chr(0x2014): "-", chr(0x2015): "-", chr(0x2212): "-",
    chr(0x2018): "'", chr(0x2019): "'", chr(0x201C): '"', chr(0x201D): '"',
})


def _norm_frag(text: str) -> str:
    """대조용 정규화 — 공백을 지우고, 문장부호 변형을 접고, 소문자화한다.

    공백을 지우는 이유는 원문이 줄바꿈·OCR로 쪼개져 있어도 같은 문자열로 보기
    위해서다(note_metrics의 인용 대조와 같은 규칙). 문장부호를 접는 이유는
    `_PUNCT_FOLD` 주석 참조.
    """
    return re.sub(r"\s+", "", text or "").translate(_PUNCT_FOLD).lower()


def _section_bodies(note: str) -> list[tuple[str, str]]:
    """`## `~`######` 헤딩, `**주제:**`, 볼드 키워드 하위 본문 쌍을 만든다."""
    return extract_hierarchy_blocks(note)


#: 게이트 지적의 처리 층. 실패를 한 칸으로 뭉뚱그리면 "완벽하지 않다"가
#: "노트가 없다"가 된다. 세 층으로 가른다.
#:
#:   block  내보내면 안 되는 것 — 폴백한다
#:   retry  시간 예산 안에서 고칠 것 — 예산을 다 써도 **차단으로 올라가지 않는다**
#:   flag   남아도 내보내되 표시할 것
#:
#: 형식이 좀 어긋난 노트는 "없는 노트"보다 낫다. 그래서 completeness·structure는
#: retry에 둔다 — 고쳐보되, 못 고쳤다고 산출을 버리지는 않는다.
#:
#: **block이 지금 비어 있는 것은 누락이 아니다.** 내보내면 안 되는 사유(절단·팽창·
#: 파싱 실패)는 게이트가 아니라 각자의 경로에서 이미 하드-스톱된다. 그리고 기계 창작
#: 신호는 여기 못 들어온다 — 오탐이 있기 때문이다(2026-08-24 실측: 원문 "8할"을
#: 노트가 "80%"로 환산한 것이 창작으로 잡혔다). 게이트에 넣을 수 있는 것은 오탐이
#: 없는 신호뿐이다.
GATE_FINDING_TIER: dict[str, str] = {
    "no_topic": "block",
    "ts_removed": "retry",
    "completeness": "retry",
    "structure": "retry",
    "core_artifact": "retry",
    "source_url": "retry",
    "source_enumeration": "retry",
    "ocr_ui_dump": "retry",
    "post_repair_residual": "retry",
    "post_repair_residual_suspect": "flag",
    "post_repair_source_quote_drop": "retry",
    "uncertain_ts": "flag",
    "ts_unparseable_removed": "flag",
    "ts_normalized": "flag",
    "transcript_no_timestamps": "flag",
}


def blocking_findings(findings: list[Finding]) -> list[Finding]:
    """내보내면 안 되는 지적만 골라낸다. 비어 있으면 노트를 낸다.

    표에 없는 kind는 **block으로 본다** — 새 게이트를 추가하고 층을 정하지 않았을 때
    조용히 통과시키지 않기 위해서다(fail-closed).
    """
    return [f for f in findings if GATE_FINDING_TIER.get(f.kind, "block") == "block"]


def _completeness_content(
    note: str, plan_topic_items: list[tuple[str, list[str]]], source: str
) -> list[Finding]:
    """각 topic 섹션이 **그 topic의 원문 근거 항목**을 담았는지 본다.

    제목 대조(`_completeness_functional`)는 "섹션을 만들었는가"만 잰다. 제목을
    plan 그대로 쓰게 하면 그 검사는 통과가 기정사실이 되므로, 헤딩만
    개수 맞춰 만들고 속을 비우는 회피가 열린다. 이 함수가 그 자리를 메운다 —
    "얕게 줄이기 차단" 의도를 이름이 아니라 내용으로 잰다.

    plan이 지어낸 항목은 요구 대상에서 빠진다(원문에 없는 것은 애초에 요구하지
    않는다). 그래서 plan의 창작이 게이트를 통해 노트에 강요되지 않는다.
    """
    if not plan_topic_items:
        return []

    src = _norm_frag(source)
    sections = _section_bodies(note)
    by_title: dict[str, str] = {}
    for title, body in sections:
        key = _norm_frag(title)
        if key in by_title:
            by_title[key] = f"{by_title[key]}\n{body}"
        else:
            by_title[key] = body

    short: list[str] = []
    for title, items in plan_topic_items:
        required = [x for x in items if len(_norm_frag(x)) >= 2 and _norm_frag(x) in src]
        if not required:
            continue
        body = by_title.get(_norm_frag(title))
        if body is None:
            # 제목이 안 맞으면 이 함수가 판정하지 않는다 — 그건 제목 대조의 몫이다.
            continue
        nb = _norm_frag(body)
        hit = sum(1 for x in required if _norm_frag(x) in nb)
        ratio = hit / len(required)
        if ratio < _TOPIC_CONTENT_COVER_RATIO:
            short.append(f"{title}({hit}/{len(required)})")

    if not short:
        return []
    return [
        Finding(
            kind="completeness",
            detail=("섹션이 원문 근거 항목을 충분히 담지 않았습니다 — "
                    + ", ".join(short)),
        )
    ]


def _content_titles(note: str, plan_topics: list[str]) -> list[str]:
    """topic 후보 = `**주제:**` 줄, `##`~`######` 헤딩, 볼드 키워드·서브키워드."""
    return extract_hierarchy_titles(note)


def _matched_functional_topics(note: str, plan_topics: list[str]) -> set[int]:
    """plan topic과 `## ` 제목의 최대-cardinality 1:1 매칭 인덱스 집합."""
    titles = _content_titles(_strip_fences(note), plan_topics)
    adj: dict[int, list[int]] = {}
    for ti, topic in enumerate(plan_topics):
        topic_tokens = _significant_tokens(topic)
        candidates: list[tuple[float, int]] = []
        if topic_tokens:
            for hi, title in enumerate(titles):
                section_tokens = _significant_tokens(title)
                if section_tokens:
                    jaccard = len(topic_tokens & section_tokens) / len(
                        topic_tokens | section_tokens
                    )
                    if jaccard >= _TOPIC_COVER_JACCARD_THRESHOLD:
                        candidates.append((jaccard, hi))
        candidates.sort(reverse=True)
        adj[ti] = [hi for _jaccard, hi in candidates]

    match_heading: dict[int, int] = {}

    def _augment(ti: int, seen: set[int]) -> bool:
        for hi in adj[ti]:
            if hi in seen:
                continue
            seen.add(hi)
            if hi not in match_heading or _augment(match_heading[hi], seen):
                match_heading[hi] = ti
                return True
        return False

    matched_topics: set[int] = set()
    for ti in range(len(plan_topics)):
        if _augment(ti, set()):
            matched_topics.add(ti)
    return matched_topics


def _completeness_functional(
    note: str, plan_topics: list[str]
) -> list[Finding]:
    """plan topic을 모든 `## ` 헤딩과 Kuhn 최대매칭으로 대조한다."""
    if not plan_topics:
        return []

    matched_topics = _matched_functional_topics(note, plan_topics)
    missing = [
        plan_topics[index]
        for index in range(len(plan_topics))
        if index not in matched_topics
    ]
    if missing:
        return [
            Finding(
                kind="completeness",
                detail=(
                    f"{len(plan_topics) - len(missing)}/{len(plan_topics)}"
                    f" — 누락: {', '.join(missing)}"
                ),
            )
        ]
    return []


def _count_learning_path_sections(note: str) -> int:
    """`## Learning Path` 헤딩부터 다음 `## ` 헤딩(또는 문서 끝) 사이의
    `### ` 헤딩 개수를 센다."""
    h2_matches = list(_H2_RE.finditer(note))
    lp_start: int | None = None
    lp_end = len(note)

    for idx, match in enumerate(h2_matches):
        if match["title"].strip() == _LEARNING_PATH_HEADING:
            lp_start = match.end()
            if idx + 1 < len(h2_matches):
                lp_end = h2_matches[idx + 1].start()
            break

    if lp_start is None:
        return 0

    segment = note[lp_start:lp_end]
    return len(_H3_RE.findall(segment))


def _lint_structure_legacy(note: str) -> list[Finding]:
    """8섹션(제목 1 + `## ` 7종) 존재 및 Learning Path 필드 완전성을 검사한다."""
    findings: list[Finding] = []

    if not _H1_RE.search(note):
        findings.append(
            Finding(kind="structure", detail="레벨-1 제목(`# <노트 제목>`) 누락")
        )

    present_titles = {match["title"].strip() for match in _H2_RE.finditer(note)}
    for required in REQUIRED_SECTIONS:
        if required not in present_titles:
            findings.append(
                Finding(kind="structure", detail=f"'## {required}' 섹션 누락")
            )

    findings.extend(_lint_learning_path_fields(note))
    return findings


def _lint_structure_functional(note: str) -> list[Finding]:
    """제목·주제 줄·계층 목록·실제 본문으로 문서 붕괴와 주제 미확보를 검사한다.

    `#`/`##`/`###` 제목이 없어도 `**주제: <한 문장>**`와 들여쓴 키워드·서브키워드
    목록으로 짠 노트는 정상으로 인정한다. 반면 빈 문서, 주제와 본문 설명이 없는
    단순 낱말 나열, `<!-- note-status: no-topic -->` 실패 표지는 실패 처리한다.
    """
    info = inspect_note_structure(note)
    if info["has_no_topic_sentinel"]:
        reason = str(info["no_topic_reason"] or "원문에서 핵심 주제를 잡지 못했습니다.")
        return [Finding(kind="no_topic", detail=reason)]

    findings: list[Finding] = []
    has_h1 = bool(info["has_h1"])
    h2_count = int(info["h2_count"])  # type: ignore[arg-type]
    h3_count = int(info["h3_plus_count"])  # type: ignore[arg-type]
    has_topic_line = bool(info["topic_lines"])
    body_lines: list[str] = info["body_lines"]  # type: ignore[assignment]
    all_list_lines = bool(info["all_list_lines"])
    is_structured_list = bool(info["is_structured_list"])

    if not has_h1 and not has_topic_line:
        findings.append(Finding(kind="structure", detail="제목 없음"))

    if not has_topic_line and h2_count < 1 and h3_count < 1:
        findings.append(
            Finding(
                kind="structure",
                detail=f"붕괴(섹션 0개: ## {h2_count} / ### {h3_count})",
            )
        )

    if not body_lines:
        findings.append(Finding(kind="structure", detail="본문 없음"))
    elif all_list_lines and not is_structured_list:
        findings.append(
            Finding(kind="structure", detail="무관 나열 의심(서술 본문 없음)")
        )
    return findings


def _lint_learning_path_fields(note: str) -> list[Finding]:
    """Learning Path의 각 `### ` 서브섹션에 Why/How/Traceability 필드가
    있는지 검사한다."""
    findings: list[Finding] = []

    h2_matches = list(_H2_RE.finditer(note))
    lp_start: int | None = None
    lp_end = len(note)
    for idx, match in enumerate(h2_matches):
        if match["title"].strip() == _LEARNING_PATH_HEADING:
            lp_start = match.end()
            if idx + 1 < len(h2_matches):
                lp_end = h2_matches[idx + 1].start()
            break

    if lp_start is None:
        # 섹션 자체가 없다는 findings는 이미 REQUIRED_SECTIONS 검사가 남긴다.
        return findings

    segment = note[lp_start:lp_end]
    h3_matches = list(_H3_RE.finditer(segment))
    if not h3_matches:
        return findings

    required_fields = ("**Why it matters:**", "**How to apply it:**", "**Traceability:**")
    for idx, h3 in enumerate(h3_matches):
        body_start = h3.end()
        body_end = h3_matches[idx + 1].start() if idx + 1 < len(h3_matches) else len(segment)
        body = segment[body_start:body_end]
        title = h3.group(0).removeprefix("### ").strip()

        missing = [field_name for field_name in required_fields if field_name not in body]
        if missing:
            findings.append(
                Finding(
                    kind="structure",
                    detail=f"'{title}' 섹션에 필드 누락: {', '.join(missing)}",
                )
            )

    return findings


#: text_post 팽창률 게이트 기본 임계(원문 대비 배율 상한).
_INFLATION_MAX_RATIO = 4.0

#: 초단문 원문에도 8섹션 서식 여유를 주는 floor(문자 수).
_INFLATION_MIN_CHARS = 4000


def check_inflation_ratio(
    source_text: str,
    note_text: str,
    *,
    max_ratio: float = _INFLATION_MAX_RATIO,
    min_chars: int = _INFLATION_MIN_CHARS,
) -> Finding | None:
    """`text_post` 산출물이 원문 대비 팽창 임계를 넘는지 결정적으로 판정한다.

    `run_gates`(전사 경로 4종 게이트)의 일부가 **아니다**.
    `note_pipe.py::run()`이 `source_kind == "text_post"`일 때만 하네스 실행
    직후 직접 호출하는 post-hoc 게이트다(transcript 경로는 호출 자체가 없음).

    과거 deepseek 계열이 원문 대비 6~15배 팽창(대량 창작 확정)한 것이
    임계 산정 근거다. `max(source_chars * max_ratio, min_chars)`를 초과하면
    hard fail — floor(`min_chars`)가 없으면 초단문 원문에서 정상적인 8섹션
    서식 비용까지 과차단할 위험이 있다.

    Args:
        source_text: 합성 소스 원문(text_post 경로의 `transcript` 파라미터와
            동일 — body_text+원저자 댓글+OCR 병기 문자열).
        note_text: 하네스 최종 산출물(`HarnessResult.note`).
        max_ratio: 원문 대비 배율 상한.
        min_chars: 원문이 짧아도 보장되는 최소 허용 문자 수(floor).

    Returns:
        `Finding`(`kind="invalid_source"` 또는 `kind="inflation"`) 또는
        통과 시 `None`.
    """
    if not source_text.strip():
        # source_text가 비어 있으면 배율 계산 자체가 무의미하다(0 * ratio는
        # 항상 min_chars 이하를 "통과"시켜버리는 논리적 허점.
        # 현재 호출 경로(build_text_post_source)는 빈 body_text를
        # 이미 상류에서 막지만, 이 함수는 독립 테스트 가능한 순수 함수이므로
        # 방어적으로 처리한다.
        return Finding(
            kind="invalid_source",
            detail="source_text가 비어 있거나 공백뿐입니다 — 팽창률을 계산할 수 없습니다.",
        )

    threshold = max(len(source_text) * max_ratio, min_chars)
    note_chars = len(note_text)
    if note_chars > threshold:
        return Finding(
            kind="inflation",
            detail=(
                f"산출물 {note_chars}자가 임계 {threshold:.0f}자를 초과했습니다 "
                f"(원문 {len(source_text)}자 × {max_ratio} 배율, floor {min_chars}자)."
            ),
        )
    return None


def _closed_code_fence_spans(source: str) -> list[tuple[int, int, str]]:
    """닫힌 코드펜스(``` 또는 ~~~)의 `(start, end, inner_text)` 목록을 반환한다."""
    spans: list[tuple[int, int, str]] = []
    offset = 0
    in_fence = False
    fence_char = ""
    fence_len = 0
    block_start = 0
    inner_start = 0
    for line in source.splitlines(keepends=True):
        m = _OPEN_FENCE_RE.match(line.rstrip("\r\n"))
        if m is not None:
            tok = m.group("fence")
            info = m.group("info")
            if not in_fence:
                in_fence = True
                fence_char = tok[0]
                fence_len = len(tok)
                block_start = offset
                inner_start = offset + len(line)
            elif tok[0] == fence_char and len(tok) >= fence_len and not info.strip():
                spans.append((block_start, offset + len(line), source[inner_start:offset]))
                in_fence = False
                fence_char = ""
                fence_len = 0
        offset += len(line)
    return spans


def _literal_artifact_blocks(source: str) -> list[str]:
    """수집된 원문 중 요약 대신 실물 보존이 필요한 핵심 자료 블록을 찾는다.

    `_LITERAL_ARTIFACT_START_RE` 단독 매칭은 GitHub 메뉴·일반 산문
    오탐을 유발하므로 폐기했다. 닫힌 코드펜스 내부 또는 줄머리 명시적
    `prompt:`/`프롬프트:` 라벨 직후 블록(최소 `_LITERAL_ARTIFACT_MIN_CHARS`자)만
    핵심 자료(`core_artifact`)로 인정한다.
    """
    candidates: list[tuple[int, int, str]] = []
    fence_spans = _closed_code_fence_spans(source)
    occupied: list[tuple[int, int]] = []

    for start, end, inner in fence_spans:
        occupied.append((start, end))
        cleaned = inner.strip()
        if len(cleaned) >= _LITERAL_ARTIFACT_MIN_CHARS:
            candidates.append((start, end, cleaned))

    for match in _LITERAL_ARTIFACT_LABEL_RE.finditer(source):
        label_pos = match.start()
        if any(f_start <= label_pos < f_end for f_start, f_end in occupied):
            continue
        content_start = match.end()
        tail_raw = source[content_start:]
        # 라벨 직후가 바로 코드펜스라면 이미 위 코드펜스 루프가 처리했거나 미닫힌 펜스다.
        if re.match(r"^\s*(?:`{3,}|~{3,})", tail_raw):
            continue
        leading_ws = len(tail_raw) - len(tail_raw.lstrip())
        tail_body = tail_raw[leading_ws:]
        end_offset = min(len(tail_body), 1600)
        for boundary_re in (_LITERAL_ARTIFACT_STOP_RE, _LITERAL_ARTIFACT_BOUNDARY_RE):
            stop = boundary_re.search(tail_body)
            if stop is not None and stop.start() < end_offset:
                end_offset = stop.start()
        # 프롬프트 내부 하위 라벨(`역할:`, `출력 형식:` 등) 절단을 막기 위해 최소 길이 이후에만 경계로 본다.
        stop_label = _LITERAL_ARTIFACT_TRAILING_LABEL_RE.search(
            tail_body, pos=min(_LITERAL_ARTIFACT_MIN_CHARS, len(tail_body))
        )
        if stop_label is not None and stop_label.start() < end_offset:
            end_offset = stop_label.start()
        cleaned = tail_body[:end_offset].strip()
        if len(cleaned) < _LITERAL_ARTIFACT_MIN_CHARS:
            continue
        block_end = content_start + leading_ws + end_offset
        if any(c_start <= label_pos < c_end for c_start, c_end, _ in candidates):
            continue
        candidates.append((label_pos, block_end, cleaned))

    candidates.sort(key=lambda item: item[0])
    artifacts: list[str] = []
    last_end = -1
    for start, end, text in candidates:
        if start < last_end:
            continue
        artifacts.append(text)
        last_end = end
    return artifacts


def _literal_artifact_tokens(text: str) -> set[str]:
    return {token.casefold() for token in _LITERAL_ARTIFACT_TOKEN_RE.findall(text)}


def _count_hierarchical_artifact_units(note: str, artifacts: list[str]) -> int:
    """계층 노트에서 원문 핵심 자료와 1:1 대응하는 독립 보존 블록 수를 센다(최대 이분 매칭)."""
    artifact_token_sets = [_literal_artifact_tokens(a) for a in artifacts]

    def _matched_artifact_indices(text: str) -> list[int]:
        tokens = _literal_artifact_tokens(text)
        return [
            idx
            for idx, at in enumerate(artifact_token_sets)
            if at and (len(at & tokens) / len(at)) >= _LITERAL_ARTIFACT_TOKEN_COVERAGE
        ]

    artifact_units = _literal_artifact_blocks(note)
    candidates: list[list[int]] = []
    matched_unit_texts: list[str] = []
    for unit in artifact_units:
        hits = _matched_artifact_indices(unit)
        if hits:
            candidates.append(hits)
            matched_unit_texts.append(unit)

    # 코드펜스/명시적 라벨이 없는 번호 항목으로 자료를 보존한 경우까지 독립 단위로 인정한다.
    fenced_spans = _closed_code_fence_spans(note)
    fenced_pairs = [(fs, fe) for fs, fe, _ in fenced_spans]
    numbered_matches = [
        m for m in _NUMBERED_ITEM_RE.finditer(note)
        if not _span_overlaps_any(m.start(), m.end(), fenced_pairs)
    ]
    for idx, m in enumerate(numbered_matches):
        seg_end = (
            numbered_matches[idx + 1].start()
            if idx + 1 < len(numbered_matches)
            else len(note)
        )
        seg_text = note[m.start():seg_end]
        # 이미 코드펜스/라벨 블록으로 집계된 단위가 안에 든 번호 항목은 이중 집계하지 않는다.
        if any(unit in seg_text for unit in matched_unit_texts):
            continue
        hits = _matched_artifact_indices(seg_text)
        if hits:
            candidates.append(hits)

    # 중복 수록된 동일 자료가 서로 다른 원문 자료 칸을 부풀리지 않도록 1:1 최대 이분 매칭.
    matched_art_to_unit: dict[int, int] = {}

    def _augment(unit_idx: int, visited: set[int]) -> bool:
        for art_idx in candidates[unit_idx]:
            if art_idx in visited:
                continue
            visited.add(art_idx)
            prev_unit = matched_art_to_unit.get(art_idx)
            if prev_unit is None or _augment(prev_unit, visited):
                matched_art_to_unit[art_idx] = unit_idx
                return True
        return False

    matched_count = 0
    for unit_idx in range(len(candidates)):
        if _augment(unit_idx, set()):
            matched_count += 1
    return matched_count


def check_literal_artifacts(source: str, note: str) -> tuple[list[Finding], str]:
    """핵심 지시문이 번호 붙은 원문 보존 블록으로 남았는지 확인한다.

    반환 두 번째 값은 ``covered/total`` 메타다. 대상 자료가 없으면 ``0/0``이며
    게이트는 발동하지 않는다. 자료의 일부만 수집됐을 때도 확보된 부분만 요구한다.
    누락된 전문을 지어내게 만들지 않기 위해서다.
    """
    artifacts = _literal_artifact_blocks(source)
    if not artifacts:
        return [], "0/0"

    findings: list[Finding] = []
    section = _LITERAL_ARTIFACT_SECTION_RE.search(note)
    if section is None:
        if extract_topic_lines(note):
            # 계층 노트는 고정 ## 섹션 없이도 해당 키워드 아래 독립 코드 블록/항목으로 보존할 수 있다.
            preserved_units = _count_hierarchical_artifact_units(note, artifacts)
            if preserved_units == 0:
                return [
                    Finding(
                        kind="core_artifact",
                        detail=(
                            f"원문 핵심 자료 {len(artifacts)}개를 독립 코드 블록이나 "
                            "항목으로 보존하지 않았습니다"
                        ),
                        context=artifacts[0][:180],
                    )
                ], f"0/{len(artifacts)}"
            if preserved_units < len(artifacts):
                findings.append(
                    Finding(
                        kind="core_artifact",
                        detail=(
                            f"원문 핵심 자료 {len(artifacts)}개 중 독립 보존 블록은 "
                            f"{preserved_units}개입니다"
                        ),
                        context=artifacts[0][:180],
                    )
                )
            note_tokens = _literal_artifact_tokens(note)
            covered = 0
            for index, artifact in enumerate(artifacts, start=1):
                artifact_tokens = _literal_artifact_tokens(artifact)
                shared = len(artifact_tokens & note_tokens)
                ratio = shared / len(artifact_tokens) if artifact_tokens else 1.0
                if ratio >= _LITERAL_ARTIFACT_TOKEN_COVERAGE:
                    covered += 1
                    continue
                findings.append(
                    Finding(
                        kind="core_artifact",
                        detail=(
                            f"{index}번 핵심 자료 실물 보존 부족: 중요 토큰 {shared}/"
                            f"{len(artifact_tokens)} ({ratio:.0%})"
                        ),
                        context=artifact[:180],
                    )
                )
            return findings, f"{covered}/{len(artifacts)}"
        return [
            Finding(
                kind="core_artifact",
                detail=(
                    f"원문 핵심 자료 {len(artifacts)}개를 '## 원문 프롬프트/템플릿' "
                    "섹션의 번호 목록으로 보존하지 않았습니다"
                ),
                context=artifacts[0][:180],
            )
        ], f"0/{len(artifacts)}"

    next_h2 = re.search(r"(?m)^##\s+", note[section.end():])
    section_end = section.end() + next_h2.start() if next_h2 is not None else len(note)
    section_body = note[section.end():section_end]
    numbered_count = len(_NUMBERED_ITEM_RE.findall(section_body))
    if numbered_count < len(artifacts):
        findings.append(
            Finding(
                kind="core_artifact",
                detail=(
                    f"원문 핵심 자료 {len(artifacts)}개 중 번호가 붙은 보존 항목은 "
                    f"{numbered_count}개입니다"
                ),
                context=artifacts[0][:180],
            )
        )

    note_tokens = _literal_artifact_tokens(section_body)
    covered = 0
    for index, artifact in enumerate(artifacts, start=1):
        artifact_tokens = _literal_artifact_tokens(artifact)
        shared = len(artifact_tokens & note_tokens)
        ratio = shared / len(artifact_tokens) if artifact_tokens else 1.0
        if ratio >= _LITERAL_ARTIFACT_TOKEN_COVERAGE:
            covered += 1
            continue
        findings.append(
            Finding(
                kind="core_artifact",
                detail=(
                    f"{index}번 핵심 자료 실물 보존 부족: 중요 토큰 {shared}/"
                    f"{len(artifact_tokens)} ({ratio:.0%})"
                ),
                context=artifact[:180],
            )
        )
    return findings, f"{covered}/{len(artifacts)}"


def _source_urls(text: str) -> list[str]:
    """원문 URL을 첫 등장 순서로 중복 없이 꺼낸다."""
    urls: list[str] = []
    canonical_urls: set[str] = set()
    for raw in _SOURCE_URL_RE.findall(text):
        url = raw.rstrip(".,;:!?，。`")
        canonical = _canonical_url(url)
        if url and canonical not in canonical_urls:
            urls.append(url)
            canonical_urls.add(canonical)
    return urls


def _normalize_url_host(host: str) -> str:
    """RFC 3986 원칙대로 호스트만 소문자화·IDNA 정규화한다(IPv6 대괄호 보존)."""
    if not host:
        return ""
    if host.startswith("[") and host.endswith("]"):
        return host.lower()
    lowered = host.lower()
    try:
        return lowered.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return lowered


def _canonical_url(url: str) -> str:
    """URL 비교 키를 만든다 — 선택적 http(s) scheme과 호스트만 정규화하고 경로·쿼리·프래그먼트 대소문자는 보존한다."""
    raw = url.strip()
    if not raw:
        return ""
    has_scheme = bool(re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", raw))
    is_http = bool(re.match(r"^https?://", raw, flags=re.IGNORECASE))
    is_proto_rel = raw.startswith("//")
    parse_target = raw if (has_scheme or is_proto_rel) else f"https://{raw}"
    try:
        parts = urlsplit(parse_target)
    except ValueError:
        return raw.rstrip("/")
    # urlsplit은 '\'를 경로 구분자로 보지 않아 netloc에 흡수하므로 첫 '\' 이후를 분리해 경로 대소문자를 보존한다.
    netloc_raw, bs, bs_rest = parts.netloc.partition("\\")
    userinfo, sep, hostport = netloc_raw.rpartition("@")
    if hostport.startswith("["):
        bracket_end = hostport.find("]")
        if bracket_end != -1:
            norm_hostport = (
                _normalize_url_host(hostport[: bracket_end + 1])
                + hostport[bracket_end + 1 :]
            )
        else:
            norm_hostport = hostport.lower()
    else:
        host, colon, port = hostport.partition(":")
        norm_hostport = f"{_normalize_url_host(host)}{colon}{port}"
    netloc = f"{userinfo}{sep}{norm_hostport}{bs}{bs_rest}"
    path = parts.path.rstrip("/")
    if not has_scheme or is_http:
        rebuilt = urlunsplit(("", netloc, path, parts.query, parts.fragment))
        return rebuilt[2:] if rebuilt.startswith("//") else rebuilt
    return urlunsplit((parts.scheme.lower(), netloc, path, parts.query, parts.fragment))


def _matching_url_position(text: str, source_url: str) -> tuple[int, str]:
    """Return the first textual URL equivalent to source_url, preserving its spelling."""
    target = _canonical_url(source_url)
    for match in _SOURCE_URL_RE.finditer(text):
        candidate = match.group(0).rstrip(".,;:!?，。`")
        if _canonical_url(candidate) == target:
            return match.start(), candidate
    return -1, ""


def _url_section_bodies(note: str) -> list[str]:
    """링크 섹션으로 볼 수 있는 `## ` 구간의 본문을 모두 돌려준다.

    제목 정규식은 "링크"뿐 아니라 "자료"·"저장소"도 잡는다. 노트가 그런 제목을
    여러 개 쓰면 첫 매칭이 진짜 링크 섹션이 아닐 수 있으므로 전부 모은다.
    """
    bodies: list[str] = []
    for section in _URL_SECTION_RE.finditer(note):
        next_h2 = re.search(r"(?m)^##\s+", note[section.end():])
        end = section.end() + next_h2.start() if next_h2 is not None else len(note)
        bodies.append(note[section.end():end])
    return bodies


def _explanation_below(section_body: str, line_end: int) -> str:
    """URL 줄 다음에 이어지는 같은 항목의 설명 줄을 모은다.

    빈 줄, 새 URL, 새 볼드 키워드 불릿, 주제 줄, 헤딩을 만나면 항목이 끝난 것으로 본다.
    """
    collected: list[str] = []
    for line in section_body[line_end:].splitlines()[1:]:
        stripped = line.strip()
        if (
            not stripped
            or _SOURCE_URL_RE.search(stripped)
            or parse_bold_bullet(line) is not None
            or parse_topic_line(line) is not None
            or _HEADING_RE.match(line) is not None
        ):
            break
        collected.append(stripped.lstrip("-—* ").strip())
        if len(collected) >= 3:
            break
    return " ".join(collected)


def _iter_bold_keyword_blocks_outside_fences(
    note: str, *, skip_line_indices: set[int] | None = None
) -> list[tuple[int, str, str]]:
    """닫힌 코드펜스 밖의 볼드 키워드 블록 `(줄번호, 키워드, 본문)` 목록을 반환한다."""
    lines = note.splitlines()
    fence_spans = _closed_code_fence_spans(note)
    fenced_lines: set[int] = set()
    off = 0
    for idx, raw in enumerate(note.splitlines(keepends=True)):
        if any(fs <= off < fe for fs, fe, _ in fence_spans):
            fenced_lines.add(idx)
        off += len(raw)

    blocks: list[tuple[int, str, str]] = []
    n = len(lines)
    for i, line in enumerate(lines):
        if i in fenced_lines or (skip_line_indices and i in skip_line_indices):
            continue
        parsed = parse_bold_bullet(line)
        if parsed is None:
            continue
        indent, keyword, desc = parsed
        collected = [desc] if desc else []
        for j in range(i + 1, n):
            if j in fenced_lines:
                collected.append(lines[j])
                continue
            nxt = lines[j]
            if not nxt.strip():
                collected.append("")
                continue
            if parse_topic_line(nxt) is not None or _HEADING_RE.match(nxt) is not None:
                break
            nxt_indent = _indent_width(nxt[: len(nxt) - len(nxt.lstrip(" \t"))])
            if nxt_indent <= indent:
                break
            collected.append(nxt)
        blocks.append((i, keyword, "\n".join(collected)))
    return blocks


def _find_bare_filenames_in_url_sections(note: str) -> list[tuple[str, str]]:
    """링크 전용 `## ` 섹션 및 계층 `- **참고 링크**` 키워드 아래 bare filename을 찾는다."""
    flagged: list[tuple[str, str]] = []
    seen_flagged: set[tuple[str, str]] = set()
    covered_lines: set[int] = set()

    def _scan_body(body: str) -> None:
        in_fence = False
        fence_char = ""
        fence_len = 0
        for line in body.splitlines():
            m_fence = _OPEN_FENCE_RE.match(line)
            if m_fence is not None:
                tok = m_fence.group("fence")
                info = m_fence.group("info")
                if not in_fence:
                    in_fence = True
                    fence_char = tok[0]
                    fence_len = len(tok)
                elif tok[0] == fence_char and len(tok) >= fence_len and not info.strip():
                    in_fence = False
                    fence_char = ""
                    fence_len = 0
                continue
            if in_fence:
                continue
            stripped = line.strip()
            if not stripped or _SOURCE_URL_RE.search(stripped):
                continue
            m_file = _BARE_FILENAME_ENTRY_RE.match(stripped)
            if m_file is not None:
                item = (m_file.group("name"), stripped[:180])
                if item not in seen_flagged:
                    seen_flagged.add(item)
                    flagged.append(item)

    for section in _LINK_ONLY_SECTION_RE.finditer(note):
        next_h2 = re.search(r"(?m)^##\s+", note[section.end():])
        end = section.end() + next_h2.start() if next_h2 is not None else len(note)
        start_line = note.count("\n", 0, section.start())
        end_line = note.count("\n", 0, end)
        covered_lines.update(range(start_line, end_line + 1))
        _scan_body(note[section.end():end])

    for _line_idx, keyword, body in _iter_bold_keyword_blocks_outside_fences(
        note, skip_line_indices=covered_lines
    ):
        if _LINK_ONLY_KEYWORD_RE.search(keyword):
            _scan_body(body)
    return flagged


_PROMO_MEMBERSHIP_URL_RE = re.compile(
    r"(?:^|[./])youtube\.com/(?:channel/[^/\s]+|@[^/\s]+|c/[^/\s]+)/join(?:[/?#]|$)",
    re.IGNORECASE,
)
def _is_bookstore_product_url(url: str) -> bool:
    """온라인 서점 도서 상세 페이지 URL 여부를 호스트·경로 기준으로 판정한다."""
    parsed = urlparse(url)
    if parsed.scheme.lower() not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    path = parsed.path.lower()
    if (host == "kyobobook.co.kr" or host.endswith(".kyobobook.co.kr")) and path.startswith("/detail/"):
        return True
    if (host == "yes24.com" or host.endswith(".yes24.com")) and path.startswith("/product/goods/"):
        return True
    if (host == "aladin.co.kr" or host.endswith(".aladin.co.kr")) and (
        path == "/shop/wproduct.aspx" or path.startswith("/shop/wproduct/")
    ):
        return True
    if host == "book.naver.com" and path.startswith("/bookdb/"):
        return True
    return False


_PROMO_SEGMENT_SEP_RE = re.compile(r"[|·;／,]|[ \t]+[/—–-][ \t]+")
_PROMO_URL_GLUE_SEP_RE = re.compile(r"[,;|·／](?=https?://)", re.IGNORECASE)
_PROMO_PAREN_RE = re.compile(r"[（(][^()（）]*[）)]")
# 종결구(라벨 끝 주 목적어) 기준 판정: 기술 수식어가 앞에 있어도 홍보 행동으로 끝나면 홍보,
# 홍보 수식어가 앞에 있어도 기술 문서·저장소·SDK·구현체 등으로 끝나면 기술 링크로 본다.
_PROMO_TECH_HEAD_RE = re.compile(
    r"(?:"
    r"공식\s*(?:문서|(?:기술\s*)?블로그(?:\s*(?:링크|바로가기|안내|주소))?|API(?![A-Za-z0-9])|SDK(?![A-Za-z0-9])|CLI(?![A-Za-z0-9])|가이드|매뉴얼|저장소|레포|리포)|"
    r"(?<![A-Za-z0-9])(?:API|SDK|CLI)\s*문서|"
    r"개발(?:자)?\s*문서|(?:개발(?:자)?|기술)\s*블로그(?:\s*(?:링크|바로가기|안내|주소))?|설계\s*문서|시스템\s*설계기|"
    r"(?:오픈\s*소스|코드)\s*저장소|저장소|레포|리포|"
    r"서버\s*구현(?:체)?|구현체|소스\s*코드|분석\s*도구|"
    r"라이브러리|프레임워크|"
    r"(?<![A-Za-z0-9])(?:API|SDK|CLI)"
    r")$",
    re.IGNORECASE,
)
_PROMO_BLOG_END_RE = re.compile(
    r"블로그(?:\s*(?:링크|바로가기|안내|주소))?$",
    re.IGNORECASE,
)
_PROMO_TECH_BLOG_MOD_RE = re.compile(
    r"기술|개발(?:자)?|엔지니어링|프론트엔드|백엔드|보안|리서치|아키텍처|원문|참고"
    r"|(?<![A-Za-z0-9])(?:engineering|tech|official|dev(?:eloper)?)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_PROMO_HEAD_RE = re.compile(
    r"(?:"
    r"(?:저서|책|도서)\s*(?:구매|판매|주문)(?:\s*(?:링크|안내|페이지|사이트|보기|바로가기))?|"
    r"(?:저서|책|도서)\s*(?:안내|링크|보기|바로가기)|"
    r"구매\s*(?:링크|하기|처|페이지|사이트|바로가기)|"
    r"유료\s*강의(?:\s*(?:신청|등록))?(?:\s*(?:안내|링크|페이지|바로가기))?|"
    r"수강\s*신청(?:\s*(?:안내|링크|페이지|바로가기))?|"
    r"멤버[십쉽]\s*(?:가입|신청)(?:\s*(?:링크|안내|페이지|바로가기))?|"
    r"멤버[십쉽]\s*(?:링크|안내|바로가기)|"
    r"채널\s*가입(?:\s*(?:링크|안내|페이지|바로가기))?|"
    r"후원(?:\s*(?:링크|하기|페이지|안내|계좌))?|"
    r"뉴스레터\s*(?:구독|신청)(?:\s*(?:링크|하기|페이지))?|"
    r"(?:채널\s*)?구독\s*(?:하기|링크|버튼|바로가기)|"
    r"팔로우\s*(?:하기|링크)|"
    r"(?:작가|저자|운영자|제작자|개인)\s*(?:유튜브\s*채널|블로그|SNS|인스타그램|홈페이지)(?:\s*(?:링크|바로가기|안내|주소))?|"
    r"유튜브\s*채널(?:\s*(?:링크|바로가기|구독|안내|주소))?|"
    r"블로그(?:\s*(?:링크|바로가기|안내|주소))?|"
    r"인스타그램(?:\s*(?:링크|바로가기|팔로우|안내|주소))?|"
    r"오픈\s*채팅(?:방|\s*(?:참여|입장|가입))?(?:\s*(?:링크|바로가기|안내|주소))?"
    r")(?:[,:：\s]+(?:특별판|개정판|초판|한정판|전자책|종이책|할인|특가|혜택|모집|쿠폰|이벤트|참고))*$",
    re.IGNORECASE,
)
_PROMO_URL_TOKEN_RE = re.compile(r"\x00U(\d+)\x00")
_PROMO_PUNCT_ONLY_RE = re.compile(r"[\s:：,.;—–\-/|()（）]+")


def _is_promo_label(label: str) -> bool:
    """라벨 끝(주 목적/종결구) 기준으로 홍보 링크 여부를 판정한다."""
    norm = label.rstrip(" \t:：,.;—–-|/()（）")
    if not norm:
        return False
    if _PROMO_TECH_HEAD_RE.search(norm):
        return False
    if _PROMO_BLOG_END_RE.search(norm) and _PROMO_TECH_BLOG_MOD_RE.search(norm):
        return False
    return _PROMO_HEAD_RE.search(norm) is not None


def _trimmed_source_url_matches(text: str) -> list[tuple[int, int, str]]:
    """URL 끝 문장부호와 `[,;|·／](?=https?://)`로 붙은 복수 URL 경계를 분리한 `(start, end, url)` 목록."""
    matches: list[tuple[int, int, str]] = []
    for m in _SOURCE_URL_RE.finditer(text):
        raw = m.group(0)
        offset = 0
        for part in _PROMO_URL_GLUE_SEP_RE.split(raw):
            trimmed = part.rstrip(".,;:!?，。`")
            if trimmed:
                start = m.start() + offset
                matches.append((start, start + len(trimmed), trimmed))
            offset += len(part) + 1
    return matches


def _split_segments_between_spans(
    text: str, spans: list[tuple[int, int]]
) -> list[tuple[int, int, str]]:
    """괄호 깊이 0·스팬 밖의 구분자 중 앞뒤 양쪽에 스팬이 모두 있는 경우에만 분리한다."""
    depths: list[int] = []
    depth = 0
    for ch in text:
        if ch in "(（":
            depths.append(depth)
            depth += 1
        elif ch in ")）":
            depth = max(0, depth - 1)
            depths.append(depth)
        else:
            depths.append(depth)
    cuts = [0]
    for sep_m in _PROMO_SEGMENT_SEP_RE.finditer(text):
        pos = sep_m.start()
        end = sep_m.end()
        if depths[pos] > 0:
            continue
        if any(s < end and pos < e for s, e in spans):
            continue
        has_left = any(e <= pos for _s, e in spans)
        has_right = any(s >= end for s, _e in spans)
        if not (has_left and has_right):
            continue
        cuts.append(pos)
        cuts.append(end)
    cuts.append(len(text))
    segments: list[tuple[int, int, str]] = []
    for idx in range(0, len(cuts), 2):
        seg_start = cuts[idx]
        seg_end = cuts[idx + 1]
        if seg_start < seg_end:
            segments.append((seg_start, seg_end, text[seg_start:seg_end]))
    return segments


def _split_line_segments_outside_urls(line: str) -> list[tuple[int, int, str]]:
    """괄호 깊이 0·URL 범위 밖에서 앞뒤 양쪽에 URL이 모두 있는 구분자로만 줄을 분리한다."""
    url_spans = [(s, e) for s, e, _u in _trimmed_source_url_matches(line)]
    return _split_segments_between_spans(line, url_spans)


def _extract_local_url_label(text: str, target_idx: int) -> str:
    """플레이스홀더(`\x00U{i}\x00`)가 치환된 세그먼트에서 대상 URL의 국소 라벨만 추출한다.

    - 대상 URL이 괄호 안에 있고 괄호 내부에 URL 외 실질 라벨이 있으면 괄호 내부만 판정한다
      (그 안에 복수 URL이 있으면 괄호 내부 구분자로 추가 분리).
    - 괄호 내부가 URL 단독일 때만 괄호를 벗기고 바깥 문맥을 참조한다.
    - 같은 세그먼트 안에 URL이 2개 이상 남아 있으면 인접 URL 사이 간격 소유권을 가리고,
      gap이 공백뿐이면서 앞쪽 URL이 홍보 라벨을 가졌고 뒤쪽 URL 자체 라벨이 없으면 앞 라벨을 상속한다.
    """
    target_tok = f"\x00U{target_idx}\x00"
    work = text
    while True:
        # 중첩된 비-대상 괄호(예: `(도서 구매 (특별판): <URL>)`)를 먼저 지워
        # 대상 URL을 감싸는 바깥 괄호가 드러나도록 한다.
        stripped = _PROMO_PAREN_RE.sub(
            lambda pm: pm.group(0) if target_tok in pm.group(0) else " ",
            work,
        )
        if stripped != work:
            work = stripped
            continue
        enclosing = next(
            (pm for pm in _PROMO_PAREN_RE.finditer(work) if target_tok in pm.group(0)),
            None,
        )
        if enclosing is None:
            break
        inner = enclosing.group(0)[1:-1]
        meaningful = _PROMO_PUNCT_ONLY_RE.sub("", _PROMO_URL_TOKEN_RE.sub(" ", inner))
        if meaningful:
            # 괄호 안에 실질 텍스트가 있으면 바깥 문맥을 섞지 않고 괄호 내부만 사용한다.
            work = inner
            continue
        # 괄호 내부가 URL 단독이면 괄호 문자만 제거해 바깥 라벨을 참조한다.
        work = f"{work[:enclosing.start()]} {inner} {work[enclosing.end():]}"

    # 괄호를 벗긴 뒤 내부에 복수 URL이 구분자(쉼표 등)로 나뉘어 있으면 해당 URL 세그먼트만 고른다.
    tok_spans = [(m.start(), m.end()) for m in _PROMO_URL_TOKEN_RE.finditer(work)]
    inner_segments = _split_segments_between_spans(work, tok_spans)
    for _s, _e, sub_seg in inner_segments:
        if target_tok in sub_seg:
            work = sub_seg
            break

    toks = list(_PROMO_URL_TOKEN_RE.finditer(work))
    if len(toks) <= 1:
        return _PROMO_URL_TOKEN_RE.sub(" ", work).strip()

    pos = next((i for i, tm in enumerate(toks) if tm.group(0) == target_tok), -1)
    if pos < 0:
        return ""

    # 1단계: 비공백 gap 소유권 배정(콜론 종료는 뒤 URL, 앞 왼쪽 비고 맨 뒤 라벨 있으면 앞 URL, 그 외 뒤 URL).
    left_parts: list[str] = [""] * len(toks)
    right_parts: list[str] = [""] * len(toks)
    left_parts[0] = work[: toks[0].start()]
    right_suffix = work[toks[-1].end() :]
    right_parts[-1] = right_suffix
    has_right_suffix = bool(right_suffix.strip())
    gaps: list[str] = []
    for i in range(len(toks) - 1):
        between = work[toks[i].end() : toks[i + 1].start()]
        gaps.append(between)
        stripped_between = between.strip()
        if not stripped_between:
            continue
        if stripped_between.endswith((":", "：")):
            right_or_next = True
        elif not left_parts[i].strip() and has_right_suffix:
            right_or_next = False
        else:
            right_or_next = True
        if right_or_next:
            left_parts[i + 1] = between
        else:
            right_parts[i] = between

    # 2단계: gap이 공백뿐이고 앞쪽 URL이 홍보 라벨이며 뒤쪽 URL 자체 라벨이 없으면 앞 라벨 상속.
    for i, between in enumerate(gaps):
        if between.strip():
            continue
        if left_parts[i + 1].strip() or right_parts[i + 1].strip():
            continue
        prev_label = f"{left_parts[i]} {right_parts[i]}".strip()
        if _is_promo_label(prev_label):
            left_parts[i + 1] = left_parts[i] if left_parts[i].strip() else right_parts[i]

    return f"{left_parts[pos]} {right_parts[pos]}".strip()


def _is_promotional_source_url(url: str, source: str) -> bool:
    """원문 설명란의 책 구매·멤버십 가입·뉴스레터/구독·채널 홍보 링크 여부를 판별한다.

    같은 줄에 복수 URL이 있을 때 괄호 깊이 0·양쪽 URL 조건으로 국소 세그먼트를 분리하고,
    괄호 안 URL은 괄호 내부(복수 URL 시 내부 구분자 분리, URL 단독 시 바깥 문맥)만 본다.
    라벨 판정은 끝(주 목적/종결구) 기준으로 수행한다.
    """
    if _PROMO_MEMBERSHIP_URL_RE.search(url) or _is_bookstore_product_url(url):
        return True
    target = _canonical_url(url)
    matched_verdicts: list[bool] = []
    lines = source.splitlines()
    for line_idx, line in enumerate(lines):
        segments = _split_line_segments_outside_urls(line)
        for _seg_start, _seg_end, seg in segments:
            url_matches = _trimmed_source_url_matches(seg)
            target_indices = [
                i for i, (_s, _e, raw_u) in enumerate(url_matches) if _canonical_url(raw_u) == target
            ]
            if not target_indices:
                continue
            parts: list[str] = []
            cursor = 0
            for i, (s, e, _raw_u) in enumerate(url_matches):
                parts.append(seg[cursor:s])
                parts.append(f"\x00U{i}\x00")
                cursor = e
            parts.append(seg[cursor:])
            masked = "".join(parts)
            seg_is_url_only = not _PROMO_PUNCT_ONLY_RE.sub(
                "", _PROMO_URL_TOKEN_RE.sub(" ", masked)
            )
            prev_label = ""
            if len(segments) == 1 and len(url_matches) == 1 and seg_is_url_only and line_idx > 0:
                prev_line = lines[line_idx - 1].strip()
                if prev_line and not _trimmed_source_url_matches(prev_line):
                    prev_label = prev_line
            for idx in target_indices:
                label = _extract_local_url_label(masked, idx)
                if not _PROMO_PUNCT_ONLY_RE.sub("", label) and prev_label:
                    label = prev_label
                matched_verdicts.append(_is_promo_label(label))
    return bool(matched_verdicts) and all(matched_verdicts)


def check_source_urls(source: str, note: str) -> tuple[list[Finding], str]:
    """원문 URL과 그 URL의 원문 근거 설명이 노트에 남았는지, 링크 절에 bare filename이 없는지 확인한다."""
    findings: list[Finding] = []
    for bad_name, excerpt in _find_bare_filenames_in_url_sections(note):
        findings.append(
            Finding(
                kind="source_url",
                detail=f"링크 절에 URL이 아닌 파일명({bad_name})이 포함되었습니다",
                context=excerpt,
            )
        )

    urls = _source_urls(source)
    if not urls:
        return findings, "0/0"

    sections = _url_section_bodies(note)
    if extract_topic_lines(note):
        # 계층 노트는 맨 끝 ## 참고 링크와 키워드 직결 URL이 공존할 수 있으므로
        # ## 참고 링크 유무와 무관하게 코드펜스를 제외한 본문 전체를 검색 대상으로 삼는다.
        sections = [_strip_fences(note)]
    elif not sections:
        required_urls = [u for u in urls if not _is_promotional_source_url(u, source)]
        if not required_urls:
            return findings, "0/0"
        findings.append(
            Finding(
                kind="source_url",
                detail=f"원문 URL {len(required_urls)}개를 설명과 함께 남긴 링크 섹션이 없습니다",
                context=required_urls[0],
            )
        )
        return findings, f"0/{len(required_urls)}"

    # 제목만 보고 첫 매칭을 고르면 "## 복사용 핵심 자료"처럼 URL이 없는 섹션이
    # 진짜 "## 링크와 원문 설명"보다 앞에 있을 때 0/N이 된다(2026-09-04 실측:
    # NIM Gemma 노트가 링크 섹션을 갖고도 0/3으로 떨어졌고, 재수리 2회를 돌고도
    # 같은 지적이 반복돼 예산만 소모했다). 후보 전부에서 URL을 찾는다.
    section_body = "\n".join(sections)
    covered = 0
    total = 0
    for url in urls:
        position, matched_url = _matching_url_position(section_body, url)
        if position < 0:
            # 책 구매·멤버십 가입·채널 홍보 링크를 노트가 지침에 따라 뺀 경우는 누락으로 잡지 않는다.
            if _is_promotional_source_url(url, source):
                continue
            total += 1
            findings.append(
                Finding(
                    kind="source_url",
                    detail=f"원문 URL 누락: {url}",
                    context=url,
                )
            )
            continue
        total += 1
        line_start = section_body.rfind("\n", 0, position) + 1
        line_end = section_body.find("\n", position)
        if line_end < 0:
            line_end = len(section_body)
        line = section_body[line_start:line_end]
        explanation = line.replace(matched_url, "").replace("-", "").replace("—", "").strip()
        if len(re.sub(r"[^0-9A-Za-z가-힣]", "", explanation)) < 4:
            # 설명을 URL 아래 줄에 다는 노트가 실재한다(2026-09-04 실측: NIM 5종이
            # URL 3개를 모두 싣고도 0/3으로 떨어졌다). 같은 항목에 속한 다음 줄까지
            # 본다 — 다음 URL이나 빈 줄이 나오면 그 항목은 끝난 것으로 본다.
            explanation += " " + _explanation_below(section_body, line_end)
        if len(re.sub(r"[^0-9A-Za-z가-힣]", "", explanation)) < 4:
            findings.append(
                Finding(
                    kind="source_url",
                    detail=f"원문 URL 설명 누락: {url}",
                    context=url,
                )
            )
            continue
        covered += 1
    return findings, f"{covered}/{total}"


def _h2_sections_outside_fences(note: str) -> list[tuple[int, int, str, str]]:
    """닫힌 코드펜스 밖의 `## ` 헤딩마다 `(start_line, end_line, title, body)`를 반환한다."""
    fenced_spans = _fenced_code_spans(note)
    sections: list[tuple[int, int, str, str]] = []
    cur_start: int | None = None
    cur_title: str | None = None
    cur_lines: list[str] = []
    offset = 0
    lines = note.splitlines(keepends=True)
    for line_idx, line in enumerate(lines):
        line_len = len(line)
        in_fence = _span_overlaps_any(offset, offset + line_len, fenced_spans)
        offset += line_len
        if not in_fence:
            m_h2 = _H2_LINE_RE.match(line.rstrip("\r\n"))
            if m_h2 is not None:
                if cur_title is not None and cur_start is not None:
                    sections.append((cur_start, line_idx, cur_title, "".join(cur_lines)))
                cur_start = line_idx
                cur_title = m_h2.group("title").strip()
                cur_lines = []
                continue
        if cur_title is not None:
            cur_lines.append(line)
    if cur_title is not None and cur_start is not None:
        sections.append((cur_start, len(lines), cur_title, "".join(cur_lines)))
    return sections


def _is_ui_chrome_line(text: str) -> bool:
    """단일 짧은 항목 또는 구분자(`·`, `|`, `>`, `/`)로 이어진 버튼·메뉴 줄인지 판별한다."""
    cleaned = text.strip(" `*_[]()\"'「」『』")
    if not cleaned:
        return False
    if _UI_CHROME_TOKEN_RE.fullmatch(cleaned):
        return True
    parts = [p.strip(" `*_[]()\"'「」『』") for p in _UI_ROW_SEP_RE.split(cleaned) if p.strip()]
    if len(parts) >= 2:
        matched = sum(1 for p in parts if _UI_CHROME_TOKEN_RE.fullmatch(p))
        if matched >= 2 and matched / len(parts) >= 0.5:
            return True
    return False


def _evaluate_ui_dump_block(title: str, body: str, *, label: str) -> Finding | None:
    """`## ` 절 또는 볼드 키워드 블록 하나가 OCR UI 덤프인지 판별한다."""
    # 복사용 실물(프롬프트·템플릿·코드·명령어) 블록은 OCR 출처여도 보존 대상이다.
    if _COPYABLE_ARTIFACT_SECTION_RE.search(title):
        return None

    # 스스로 덤프라고 밝힌 제목/키워드만 본문과 무관하게 적발한다.
    if _EXPLICIT_OCR_UI_DUMP_HEADING_RE.search(title):
        return Finding(
            kind="ocr_ui_dump",
            detail=(
                f"화면 캡처 UI 덤프 항목({label})이 포함되어 있습니다 — "
                "이 항목을 제거하고, 복사해 쓸 실제 프롬프트·명령어가 있으면 "
                "해당 키워드 아래 코드 블록으로 옮기며 "
                "본문 이해에 필요한 핵심 문구만 도구 설명 1줄로 녹이십시오."
            ),
            context=title,
        )

    if _QUOTED_REF_SECTION_RE.search(title):
        return None
    # 닫힌 코드펜스나 명시적 prompt:/프롬프트: 블록이 있는 항목은 복사용 자료로 보고 통과시킨다.
    if _fenced_code_spans(body):
        return None
    if _LITERAL_ARTIFACT_LABEL_RE.search(body):
        return None

    items: list[str] = []
    has_url_or_cmd = False
    for raw_line in body.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        item = _LIST_PREFIX_RE.sub("", stripped).strip()
        if not item:
            continue
        if _SOURCE_URL_RE.search(item) or _CLI_COMMAND_LINE_RE.search(item):
            has_url_or_cmd = True
            break
        items.append(item)

    if has_url_or_cmd or not items:
        return None

    short_non_prose = [
        item
        for item in items
        if (len(item) <= 36 or (len(item) <= 80 and _UI_ROW_SEP_RE.search(item)))
        and " — " not in item
        and not _PROSE_END_RE.search(item)
    ]
    chrome_hits = [item for item in short_non_prose if _is_ui_chrome_line(item)]
    has_ui_heading = _OCR_UI_DUMP_HEADING_RE.search(title) is not None
    if has_ui_heading:
        is_dump = (
            len(items) >= 2
            and len(chrome_hits) >= 2
            and len(chrome_hits) / len(items) >= 0.5
        )
    else:
        is_dump = (
            len(items) >= 4
            and len(short_non_prose) / len(items) >= 0.75
            and len(chrome_hits) >= 2
            and len(chrome_hits) / len(items) >= 0.35
        )
    if is_dump:
        return Finding(
            kind="ocr_ui_dump",
            detail=(
                f"버튼·메뉴 UI 덤프로 보이는 항목({label})이 포함되어 있습니다"
                f"(UI 문구 {len(chrome_hits)}/{len(items)}줄) — "
                "이 항목을 제거하고, 복사해 쓸 실제 프롬프트·명령어가 있으면 "
                "해당 키워드 아래 코드 블록으로 옮기며 "
                "본문 이해에 필요한 핵심 문구만 도구 설명 1줄로 녹이십시오."
            ),
            context=(title if has_ui_heading else ", ".join(chrome_hits[:5])[:180]),
        )
    return None


def check_ocr_ui_dump_sections(note: str) -> list[Finding]:
    """화면 캡처 버튼·메뉴·탭 글자를 그대로 옮긴 UI 덤프 절·계층 키워드를 적발한다.

    복사용 프롬프트·템플릿·코드·명령어 항목은 건드리지 않으며,
    스스로 덤프임을 밝힌 제목/키워드 외에는 본문에 화면 글자(chrome_hits)가 실제로 몰려 있을 때만 적발한다.
    """
    findings: list[Finding] = []
    flagged_h2_lines: set[int] = set()

    for start_line, end_line, title, body in _h2_sections_outside_fences(note):
        hit = _evaluate_ui_dump_block(title, body, label=f"'## {title}'")
        if hit is not None:
            findings.append(hit)
            # 적발된 해당 ## 절의 줄 범위만 스킵해 동일 제목의 다른 절 검사를 유지한다.
            flagged_h2_lines.update(range(start_line, end_line))

    for _line_idx, keyword, body in _iter_bold_keyword_blocks_outside_fences(
        note, skip_line_indices=flagged_h2_lines
    ):
        hit = _evaluate_ui_dump_block(keyword, body, label=f"'- **{keyword}**'")
        if hit is not None:
            findings.append(hit)
    return findings


def check_source_enumeration(source: str, note: str) -> tuple[list[Finding], str]:
    """원문이 명시한 번호 sequence가 노트에서 사라지거나 뒤집히지 않았는지 확인한다.

    항목 제목의 단어 일치는 의미 평가이지 literal 계약이 아니다. 자연스러운
    패러프레이즈를 하드 실패시키지 않고, 번호의 존재와 원문 순서만 결정론적으로
    판정한다.
    """
    source_items = [
        (match.group("number"), match.group("body").strip())
        for match in _SOURCE_NUMBERED_ITEM_RE.finditer(source)
    ]
    if len(source_items) < _SOURCE_NUMBERED_MIN_ITEMS:
        return [], "0/0"

    note_items = [
        (match.group("number"), match.start())
        for match in _NOTE_NUMBERED_ITEM_RE.finditer(note)
    ]
    findings: list[Finding] = []
    covered = 0
    previous_position = -1
    for number, body in source_items:
        later_positions = [
            position for candidate_number, position in note_items
            if candidate_number == number and position > previous_position
        ]
        if not later_positions:
            exists_elsewhere = any(candidate_number == number for candidate_number, _ in note_items)
            findings.append(
                Finding(
                    kind="source_enumeration",
                    detail=(
                        f"원문 {number}번 항목의 순서가 노트에서 뒤집혔습니다"
                        if exists_elsewhere
                        else f"원문 {number}번 항목의 번호가 노트에서 사라졌습니다"
                    ),
                    context=body[:180],
                )
            )
            continue
        previous_position = later_positions[0]
        covered += 1
    return findings, f"{covered}/{len(source_items)}"


def run_gates(
    note: str,
    transcript: str,
    plan_topic_count: int | None = None,
    *,
    plan_topics: list[str] | None = None,
    plan_topic_items: list[tuple[str, list[str]]] | None = None,
    enforce_topic_sections: bool = True,
    structure_profile: str = "legacy",
    timeline_source: str | None = None,
    primary_source_text: str | None = None,
    enumeration_source_text: str | None = None,
) -> GateResult:
    """게이트 (a)~(d)를 순서대로 실행하고 정규화+정제된 노트와 findings를 묶는다.

    실행 순서: normalize_timestamps → verify_timestamps → profile별 completeness
    → profile별 structure(정규화+검증 완료된 노트 기준).

    Args:
        plan_topic_count: 완전성 게이트 하한(개요 topics 수). None이면 검사 생략.
        plan_topics: plan topic **이름** 리스트(선택). 주어지면
            `check_completeness`가 결측 topic 이름을 finding detail에 명시한다
            (`check_completeness` 참조).
        enforce_topic_sections: False면 topic 1:1 섹션 계약을 적용하지 않는다.
            소스가 라벨 나열(D1)일 때 쓴다 — 라벨마다 섹션을 강제하면 채울 내용이
            없어 정의를 지어내게 된다(창작 유발 경로). 나열은 나열로
            두는 것이 정답이다.
        plan_topic_items: topic마다 `(제목, key_numbers+proper_nouns)` 쌍.
            주어지면 내용 기반 완전성(`_completeness_content`)을 추가로 돌린다 —
            제목 대조는 "섹션을 만들었는가", 이쪽은 "속을 채웠는가"를 잰다.
        structure_profile: `"functional"`이면 자유 `## ` 구조의 조직화·topic
            커버 게이트, 그 외에는 기존 Learning Path 게이트를 실행한다.
        timeline_source: 타임스탬프와 번호 서열을 대조할 원래 전사. 합성 소스가
            설명란 같은 다른 입력을 함께 실을 때 넘긴다 — 그 입력의 시각·번호가
            전사의 것으로 섞이지 않게 하기 위해서다. None이면 `transcript` 전체가 전사다.
    """
    if has_no_topic_sentinel(note):
        reason = extract_no_topic_reason(note)
        return GateResult(
            note=note,
            findings=[Finding(kind="no_topic", detail=reason)],
            meta={
                "no_topic": True,
                "no_topic_reason": reason,
                "ts_total": 0,
                "ts_verified": 0,
                "ts_removed": 0,
                "ts_normalized": 0,
                "ts_bare_normalized": 0,
                "transcript_ts_count": 0,
                "completeness": None,
                "structure_ok": False,
                "literal_artifacts": "0/0",
                "source_urls": "0/0",
                "source_enumeration": "0/0",
            },
        )

    findings: list[Finding] = []

    is_text_post_without_timeline = timeline_source is None and _is_text_post_source(transcript)
    transcript_seconds = (
        []
        if is_text_post_without_timeline
        else parse_transcript_timestamps(
            transcript if timeline_source is None else timeline_source
        )
    )
    normalized_note, normalize_findings = normalize_timestamps(
        note, normalize_bare=bool(transcript_seconds)
    )
    findings.extend(normalize_findings)

    normalized_fences = _fenced_code_spans(normalized_note)
    canonical_outside_fences = [
        m
        for m in _CANONICAL_TOKEN_RE.finditer(normalized_note)
        if not _span_overlaps_any(m.start(), m.end(), normalized_fences)
    ]
    # "전사에서 타임스탬프를 하나도 못 찾음"(파싱 실패/무타임스탬프 전사)과
    # "노트 타임스탬프가 전부 틀림"은 후속 조치가 다르다 — 전자를 구분 가능하게
    # meta에 전사 측 개수를 기록하고, 노트에 [t=]가 있는데 전사 측이 0이면
    # 별도 finding으로 표면화한다.
    if not transcript_seconds and canonical_outside_fences:
        findings.append(
            Finding(
                kind="transcript_no_timestamps",
                detail="전사에서 타임스탬프를 찾지 못했는데 노트에 [t=] 표기가 있음 — "
                "전사 파싱 실패 또는 무타임스탬프 전사일 수 있음(제거된 표기 해석 주의)",
                context="",
            )
        )
    verified_note, verify_findings = verify_timestamps(normalized_note, transcript_seconds)
    findings.extend(verify_findings)

    primary_transcript = (
        primary_source_text
        if primary_source_text is not None
        else strip_quoted_source_blocks(transcript)
    )
    if timeline_source is not None:
        primary_timeline = strip_quoted_source_blocks(timeline_source)
        timeline_isolated = False
    else:
        primary_timeline = primary_transcript
        timeline_isolated = primary_source_text is not None

    body_note = strip_ai_supplement_boxes(verified_note)
    if structure_profile == "functional":
        if enforce_topic_sections:
            # 제목 대조가 "섹션을 만들었는가"를, 내용 대조가 "속을 채웠는가"를 잰다.
            completeness_findings = _completeness_functional(
                body_note, plan_topics or []
            ) + _completeness_content(
                body_note, plan_topic_items or [], primary_transcript
            )
        else:
            completeness_findings = []
    else:
        completeness_findings = check_completeness(
            body_note, plan_topic_count, plan_topics=plan_topics
        )
    findings.extend(completeness_findings)

    if structure_profile == "functional":
        structure_findings = _lint_structure_functional(body_note)
    else:
        structure_findings = _lint_structure_legacy(body_note)
    findings.extend(structure_findings)

    literal_artifact_findings, literal_artifacts_meta = check_literal_artifacts(
        primary_transcript, body_note
    )
    source_url_findings, source_urls_meta = check_source_urls(primary_transcript, body_note)
    enumeration_source = (
        enumeration_source_text
        if enumeration_source_text is not None
        else strip_supplementary_ocr_blocks(
            primary_timeline, primary_already_isolated=timeline_isolated
        )
    )
    source_enumeration_findings, source_enumeration_meta = check_source_enumeration(
        enumeration_source, body_note
    )
    ocr_ui_dump_findings = check_ocr_ui_dump_sections(body_note)
    findings.extend(literal_artifact_findings)
    findings.extend(source_url_findings)
    findings.extend(source_enumeration_findings)
    findings.extend(ocr_ui_dump_findings)

    ts_normalized_count = sum(1 for f in normalize_findings if f.kind == "ts_normalized")
    ts_bare_normalized_count = sum(
        1 for f in normalize_findings if f.kind == "ts_normalized" and f.context == "bare_ts"
    )
    ts_removed_count = sum(1 for f in verify_findings if f.kind == "ts_removed")
    ts_total = len(canonical_outside_fences)
    ts_verified = ts_total - ts_removed_count

    if plan_topic_count is None:
        completeness_meta: str | None = None
    elif structure_profile == "functional":
        matched_count = len(
            _matched_functional_topics(body_note, plan_topics or [])
        )
        completeness_meta = f"{matched_count}/{plan_topic_count}"
    else:
        section_count = _count_learning_path_sections(body_note)
        completeness_meta = f"{section_count}/{plan_topic_count}"

    meta: dict[str, object] = {
        "ts_total": ts_total,
        "ts_verified": ts_verified,
        "ts_removed": ts_removed_count,
        "ts_normalized": ts_normalized_count,
        "ts_bare_normalized": ts_bare_normalized_count,
        "transcript_ts_count": len(transcript_seconds),
        "completeness": completeness_meta,
        "structure_ok": len(structure_findings) == 0,
        "literal_artifacts": literal_artifacts_meta,
        "source_urls": source_urls_meta,
        "source_enumeration": source_enumeration_meta,
    }

    return GateResult(note=verified_note, findings=findings, meta=meta)


# ---------------------------------------------------------------------------
# 숫자 한정어 관문(전사 경로 구간별)
# ---------------------------------------------------------------------------
#
# 노트 문장에 숫자가 있으면, 그 문장의 시각 ±15초 전사에서 같은 숫자를 찾아
# 전사에서 그 숫자에 붙은 한정어(단위·기간·조건·강도)가 노트 문장에 남았는지
# 본다. 다른 시각에 나온 같은 숫자와는 섞지 않는다 — 노트 시각에 가장 가까운
# 전사 줄만 쓴다. 한정어는 같은 뜻의 말끼리 묶어, 노트가 그 묶음의 어느 말이든
# 쓰면 지킨 것으로 본다(「많아봐야 3달」 → 「최대 3달」은 통과).

#: 한정어 묶음 — 일반 한국어 표현만 둔다(특정 강의 문구를 넣지 않는다). 같은 뜻의
#: 말은 한 묶음이다 — 「최소 15개」와 「15개 이상」, 「많아봐야 3달」과 「최대 3달」.
QUALIFIER_GROUPS: dict[str, tuple[str, ...]] = {
    "하루": ("하루에", "하루 ", "하루당", "매일", "일일", "날마다"),
    "주": ("매주", "일주일에", "한 주에", "주당"),
    "달": ("한 달에", "한달에", "매달", "매월", "월간"),
    "해": ("1년에", "일 년에", "한 해에", "매년", "연간"),
    "하한": ("최소", "적어도", "최저", "이상", "넘게", "넘는", "넘어", "초과"),
    "상한": ("최대", "많아봐야", "많아야", "기껏", "길어야", "이하", "미만", "안 넘", "안넘", "이내", "까지만"),
    "필수": ("무조건", "반드시", "꼭", "절대", "필수"),
    "처음": ("처음", "첫"),
    "가장": ("가장", "베스트", "제일", "최선"),
}
# 「씩」·「만에」처럼 빠져도 뜻이 거의 같은 말과, 「3달에」·「10월에」처럼 숫자 자기
# 단위와 겹치는 「달에」·「년에」는 묶음에 넣지 않는다 — 오탐으로 멀쩡한 문장을 뺀다.
_PERIOD_GROUPS = ("하루", "주", "달", "해")

QUALIFIER_WINDOW_SECONDS = 15
#: 숫자 줄 안에서는 숫자 가까이 붙은 한정어만 그 숫자 몫으로 본다 — 한정어 끝에서
#: 숫자까지 이 글자 수 안(「최소한 보는 게 한 15개」), 숫자 끝에서 한정어까지 이 글자
#: 수 안(「20% 이하」). 같은 줄 앞 절의 「절대 못 …」을 끌어오지 않으려는 것이다.
QUALIFIER_BEFORE_CHARS = 10
QUALIFIER_AFTER_CHARS = 6
#: 기간 한정어는 STT 줄이 갈려 숫자보다 한두 줄 앞에 오는 일이 잦다(「하루에 몇 개씩
#: / … / 최소 / 40개」). 숫자 줄에 자기 기간 단위가 없을 때만, 앞 이 초 안의 줄을
#: 최대 이 수만큼 보며, 그 줄의 마지막 숫자 뒤쪽만 본다(앞쪽은 그 숫자 몫이다).
# ponytail: 앞줄은 시간·줄 수로만 묶는다 — 화자가 고쳐 말한 기간(「매달이 아니죠 2-3주」)은 숫자 줄의 기간 단위로만 걸러진다. 오탐이 실측되면 절 경계로 묶는다.
QUALIFIER_LOOKBACK_SECONDS = 20
QUALIFIER_LOOKBACK_LINES = 3

_TRANSCRIPT_LINE_RE = re.compile(r"^\[(\d{1,2}:\d{2}(?::\d{2})?)\]\s*(.*)$")
_NOTE_TS_BLOCK_RE = re.compile(r"\[t=[^\]]*\]")
_NOTE_TS_RE = re.compile(r"t=(\d{1,2}:\d{2}(?::\d{2})?)")
_NUMBER_RE = re.compile(r"(?<![\d.])\d+(?:\.\d+)?(?!\d)")
_THOUSANDS_RE = re.compile(r"(?<=\d),(?=\d{3}(?!\d))")
#: 숫자 바로 뒤에 기간 단위가 붙으면(「2-3주마다」, 「3달」) 그 숫자는 스스로 기간을 말한다.
_OWN_PERIOD_AFTER_RE = re.compile(r"\s*(?:[-~]\s*\d+(?:\.\d+)?)?\s*(?:일|주|달|개월|년)")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+(?=\S)")


def _ts_seconds(value: str) -> int:
    parts = [int(p) for p in value.split(":")]
    while len(parts) < 3:
        parts.insert(0, 0)
    return parts[0] * 3600 + parts[1] * 60 + parts[2]


def _qualifier_groups_in(text: str, names: tuple[str, ...] | None = None) -> set[str]:
    return {
        name
        for name, words in QUALIFIER_GROUPS.items()
        if (names is None or name in names) and any(w in text for w in words)
    }


def _qualifiers_near_number(text: str, number: str) -> set[str]:
    found: set[str] = set()
    for num in _NUMBER_RE.finditer(text):
        if num.group() != number:
            continue
        for name, words in QUALIFIER_GROUPS.items():
            for word in words:
                for occ in re.finditer(re.escape(word), text):
                    if (
                        0 <= num.start() - occ.end() <= QUALIFIER_BEFORE_CHARS
                        or 0 <= occ.start() - num.end() <= QUALIFIER_AFTER_CHARS
                    ):
                        found.add(name)
    return found


def _note_sentences(note: str) -> list[str]:
    sentences: list[str] = []
    for line in note.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        sentences.extend(s for s in _SENTENCE_SPLIT_RE.split(line.strip()) if s)
    return sentences


def _required_qualifiers(
    lines: list[tuple[int, str]], index: int, number: str
) -> tuple[set[str], str]:
    sec, text = lines[index]
    required = _qualifiers_near_number(text, number)
    context = [text]
    own_period = any(
        num.group() == number and _OWN_PERIOD_AFTER_RE.match(text, num.end())
        for num in _NUMBER_RE.finditer(text)
    )
    if own_period:
        # 화자가 고쳐 말한 기간(「매달이 아니죠, 2-3주마다」)을 끌어오지 않는다.
        required -= set(_PERIOD_GROUPS)
    else:
        for back in range(index - 1, max(-1, index - 1 - QUALIFIER_LOOKBACK_LINES), -1):
            back_sec, back_text = lines[back]
            if sec - back_sec > QUALIFIER_LOOKBACK_SECONDS:
                break
            digits = list(_NUMBER_RE.finditer(back_text))
            tail = back_text[digits[-1].end():] if digits else back_text
            required |= _qualifier_groups_in(tail, _PERIOD_GROUPS)
            context.insert(0, back_text)
    return required, " ".join(context)


def check_number_qualifiers(note: str, transcript: str) -> list[dict[str, object]]:
    """노트 문장이 전사 숫자의 한정어를 잃었으면 그 문장을 돌려준다.

    전사가 `[HH:MM:SS] 말` 줄 형식이 아니거나 문장에 `[t=…]` 시각이 없으면
    대조할 근거가 없으므로 검사하지 않는다.
    """
    lines = [
        (_ts_seconds(m.group(1)), _THOUSANDS_RE.sub("", m.group(2)))
        for raw in transcript.splitlines()
        if (m := _TRANSCRIPT_LINE_RE.match(raw.strip()))
    ]
    if not lines:
        return []
    misses: list[dict[str, object]] = []
    for sentence in _note_sentences(note):
        times = [_ts_seconds(t) for t in _NOTE_TS_RE.findall(sentence)]
        if not times:
            continue
        body = _THOUSANDS_RE.sub("", _NOTE_TS_BLOCK_RE.sub("", sentence))
        note_groups = _qualifier_groups_in(body)
        for number in dict.fromkeys(_NUMBER_RE.findall(body)):
            candidates = [
                (min(abs(sec - t) for t in times), index)
                for index, (sec, text) in enumerate(lines)
                if min(abs(sec - t) for t in times) <= QUALIFIER_WINDOW_SECONDS
                and number in _NUMBER_RE.findall(text)
            ]
            if not candidates:
                continue
            nearest = min(dt for dt, _ in candidates)
            missing: set[str] = set()
            context: list[str] = []
            for dt, index in candidates:
                if dt != nearest:
                    continue
                required, text = _required_qualifiers(lines, index, number)
                context.append(text)
                missing |= required - note_groups
            if missing:
                misses.append({
                    "sentence": sentence,
                    "number": number,
                    "missing": sorted(missing),
                    "transcript": context,
                })
    return misses
