"""note_harness.py — 패스 오케스트레이션(Plan → Synthesis → Gates → Critic → Repair).

설계: 전사·텍스트 합성 하네스 파이프라인(
generate_fn/critic_fn 팩토리 승격 + truncation 가드) · 설계:
파이프라인 ①~⑥).

이 모듈은 모델 무관이다 — `generate_fn`/`critic_fn` 콜러블을 주입받을 뿐,
provider(free_llm.py 등) 구체 타입을 임포트하지 않는다(계약 §4 "모델 무관"
원칙). 호출자(예: `poc/run_sweep.py`, `note_pipe.py`)가 free_llm.generate()가
반환하는 dict-shaped 응답을 만들어 넘긴다.

`make_generate_fn`/`make_free_critic_fn`(모듈 하단)은 이 모듈의 공용 팩토리다 — **client를 duck-type 파라미터로만
받는다**(`generate(prompt, *, system_prompt, stream=True) -> dict` 형태를
만족하는 아무 객체나 가능). 이 파일은 어떤 이유로도 `free_llm`을 임포트하지
않는다 — 위반 시 모델-무관 경계가 깨진다.

## 공개 API

    run_harness(
        transcript: str,
        generate_fn: Callable[..., dict],
        *,
        plan: bool = False,
        critic_fn: Callable[[str, str], dict] | None = None,
        repair_budget: int = 0,
        initial_note: str | None = None,
        prompts_dir: Path = DEFAULT_PROMPTS_DIR,
    ) -> HarnessResult

- `generate_fn(prompt: str, *, system_prompt: str) -> dict` — free_llm.generate()
  형태 dict(최소 `text` 키. `usage`/`finish_reason`/`truncated_suspected` 등은
  있으면 토큰 집계·경고에 활용, 없어도 동작).
- `critic_fn(transcript: str, note: str) -> dict` — `{"findings": [...],
  "usage": dict|None, "source": str}`. None이면 critic 패스를 건너뛴다.
- `initial_note`가 주어지면 plan+synthesis를 건너뛰고 게이트부터 시작한다
  (V0+G/V2/V3처럼 기존 노트에서 파생하는 변형용, 계약 §5).

## 파이프라인 요약

Plan(토글) → Synthesis(생략 시 initial_note로 대체) → 게이트(항상, 0토큰)
→ Critic(토글) → 조건부 Repair(게이트/critic이 트리거성 finding을 냈을 때만,
예산 `repair_budget`회) → 재게이트 → 품질메타 조립.

**Repair 트리거 규칙(계약 §4)**: `ts_removed`·`completeness`·`structure`
kind의 finding, 또는 critic finding이 있으면 repair 발화. `ts_normalized`·
`uncertain_ts` 단독으로는 트리거하지 않는다 — 정규화는 이미 노트 본문에
적용된 상태이므로 재작성이 필요 없다.

**메시지 배열 규약(캐싱 친화)**: 모든 LLM 패스의 user 메시지는
전사를 동일 바이트 prefix로 시작한다 — `전사 → (패스별 추가)` 순서.

**Critic 재실행 없음**: repair 이후 게이트는 재실행하지만 critic은 1회만
호출한다(repair가 critic finding을 신뢰하고 고치고, 게이트가 재검증한다).

**품질메타 헤더**: `render_note_with_meta()`가 단일 선두 HTML 주석 블록으로
조립한다 — `poc/prepare_blind_set.strip_provider_traces`의 `count=1` 선두
블록 스트립과 호환.
"""

from __future__ import annotations

from bisect import bisect_left
import difflib
import json
import hashlib
import logging
import re
import statistics
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from note_structure import (
    NO_TOPIC_SENTINEL,
    collect_plan_topic_keywords,
    extract_no_topic_reason,
    has_no_topic_sentinel,
    parse_bold_bullet,
    parse_topic_line,
    strip_ai_supplement_boxes,
)
from note_validate import (
    Finding,
    run_gates,
    strip_quoted_source_blocks,
    strip_supplementary_ocr_blocks,
)

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parent
DEFAULT_PROMPTS_DIR = REPO_ROOT / "prompts"
TEXT_PROMPTS_DIR = DEFAULT_PROMPTS_DIR / "text"

_SYNTHESIS_PROMPT_NAME = "note_synthesis.md"
_PLAN_PROMPT_NAME = "harness/plan.md"
_SYNTHESIS_WITH_PLAN_PROMPT_NAME = "harness/synthesis_with_plan.md"
_CRITIC_PROMPT_NAME = "harness/critic.md"
_REPAIR_PROMPT_NAME = "harness/repair.md"

#: JSON 파싱 전 방어적으로 벗겨낼 코드펜스(```json ... ``` 또는 ``` ... ```).
_FENCE_RE = re.compile(
    r"^```(?:json)?\s*\n(?P<body>.*?)\n```\s*$", re.DOTALL | re.IGNORECASE
)

#: repair를 트리거하는 finding kind(계약 §4). ts_normalized/uncertain_ts는
#: 제외 — 정규화는 이미 노트 본문에 반영됐고, 불확실 마커는 값을 지어낼 수
#: 없어 repair로 고칠 수 있는 종류가 아니다.
_REPAIR_TRIGGER_GATE_KINDS = frozenset(
    {
        "ts_removed",
        "completeness",
        "structure",
        "core_artifact",
        "source_url",
        "source_enumeration",
        "ocr_ui_dump",
        "post_repair_residual",
        "post_repair_source_quote_drop",
    }
)

#: usage가 없을 때 문자수 기반 추정 비율(계약 §3 "chars/4 폴백").
_ESTIMATE_CHARS_PER_TOKEN = 4

#: critic usage를 프리미엄 버킷으로 분류하는 source 접두어(계약 §4 V3 2단계
#: 실행 — agent_report:opus 같은 source 문자열).
_PREMIUM_SOURCE_PREFIXES = ("premium", "opus", "agent_report")

# text_post candidate prompt가 첫 줄에 내보내는 비렌더 계측 표식. 합성 본문에서
# 즉시 제거하고 HarnessResult.meta로 옮겨 단일 선두 HTML 메타 블록 계약을 지킨다.
_SOURCE_BLOCK_DENSITY_RE = re.compile(
    r"^\s*<!--\s*source-block-density:\s*"
    r"body=(?P<body>D[123]|NA)\s*[;,]\s*"
    r"author_comments=(?P<author_comments>D[123]|NA)\s*[;,]\s*"
    r"ocr=(?P<ocr>D[123]|NA)"
    r"(?:\s*[;,]\s*[a-z_]+=(?:D[123]|NA))*\s*;?\s*-->\s*",
    re.IGNORECASE,
)

# 2단 STT 정규화: 본문에서 확정 교정한 표기 짝을 비렌더 주석으로 받아
# 본문에서 즉시 제거하고 HarnessResult.meta -> .run.json으로 이관한다.
_STT_NORMALIZATIONS_COMMENT_RE = re.compile(
    r"<!--\s*stt-normalizations:\s*(?P<payload>.*?)\s*-->",
    re.IGNORECASE | re.DOTALL,
)
_STT_FENCE_LINE_RE = re.compile(r"^[ \t]*(?P<fence>`{3,}|~{3,})(?P<info>[^\n]*)$")


def extract_stt_normalizations(note: str) -> tuple[str, list[dict[str, str]]]:
    """코드펜스 밖의 `<!-- stt-normalizations: [...] -->` 주석을 제거하고 표기 짝을 반환한다."""
    out_chunks: list[str] = []
    non_fence_buf: list[str] = []
    fence_buf: list[str] = []
    extracted: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    any_removed = False

    def _flush_non_fence() -> None:
        nonlocal any_removed
        if not non_fence_buf:
            return
        chunk = "".join(non_fence_buf)
        non_fence_buf.clear()

        def _replace(match: re.Match[str]) -> str:
            raw_payload = match.group("payload").strip()
            if raw_payload:
                try:
                    parsed = json.loads(raw_payload)
                except json.JSONDecodeError as exc:
                    logger.warning("stt-normalizations 주석 JSON 파싱 실패(무시): %s", exc)
                else:
                    if isinstance(parsed, list):
                        for item in parsed:
                            if not isinstance(item, Mapping):
                                continue
                            raw_term = item.get("raw")
                            norm_term = item.get("normalized")
                            if (
                                isinstance(raw_term, str)
                                and raw_term.strip()
                                and isinstance(norm_term, str)
                                and norm_term.strip()
                            ):
                                key = (raw_term.strip(), norm_term.strip())
                                if key not in seen:
                                    seen.add(key)
                                    entry: dict[str, str] = {
                                        "raw": key[0],
                                        "normalized": key[1],
                                    }
                                    basis = item.get("basis")
                                    if isinstance(basis, str) and basis.strip():
                                        entry["basis"] = basis.strip()
                                    extracted.append(entry)
                    else:
                        logger.warning("stt-normalizations 주석은 JSON 배열이어야 합니다(무시).")
            return ""

        cleaned, count = _STT_NORMALIZATIONS_COMMENT_RE.subn(_replace, chunk)
        if count > 0:
            any_removed = True
            # 코드펜스 바깥(주석이 제거된 non-fence 조각)에서만 과다 빈 줄을 정리한다.
            cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
        out_chunks.append(cleaned)

    in_fence = False
    fence_char = ""
    fence_len = 0
    for line in note.splitlines(keepends=True):
        m = _STT_FENCE_LINE_RE.match(line.rstrip("\r\n"))
        if m is not None:
            tok = m.group("fence")
            info = m.group("info")
            if not in_fence:
                _flush_non_fence()
                in_fence = True
                fence_char = tok[0]
                fence_len = len(tok)
                fence_buf = [line]
                continue
            if tok[0] == fence_char and len(tok) >= fence_len and not info.strip():
                fence_buf.append(line)
                out_chunks.extend(fence_buf)
                fence_buf = []
                in_fence = False
                fence_char = ""
                fence_len = 0
                continue
        if in_fence:
            fence_buf.append(line)
        else:
            non_fence_buf.append(line)
    # 미닫힌 펜스는 펜스로 보지 않고 non-fence로 처리해 말미 주석 누출을 막는다.
    if fence_buf:
        non_fence_buf.extend(fence_buf)
        fence_buf = []
    _flush_non_fence()

    if not any_removed:
        return note, []
    result_note = "".join(out_chunks)
    result_note = result_note.rstrip() + ("\n" if note.endswith("\n") else "")
    return result_note, extracted


def _merge_stt_normalizations(
    existing: Sequence[dict[str, str]],
    incoming: Sequence[dict[str, str]],
) -> list[dict[str, str]]:
    merged: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in (*existing, *incoming):
        raw_term = str(item.get("raw") or "").strip()
        norm_term = str(item.get("normalized") or "").strip()
        if not raw_term or not norm_term:
            continue
        key = (raw_term, norm_term)
        if key in seen:
            continue
        seen.add(key)
        merged.append(dict(item))
    return merged

_COVERAGE_TOKEN_RE = re.compile(r"[가-힣A-Za-z]+|\d+(?:[.,]\d+)*")

# grammar lens. korean-grammar-checker의 SKILL/rules/common-errors에서
# 기계 판정 가능한 규칙만 옮겼다. 세 번째 필드는 선택지형 확신도이며, 어느
# finding도 노트를 수정하거나 verified/gate 값을 바꾸지 않는다.
_GRAMMAR_RULES: tuple[
    tuple[str, re.Pattern[str], str, str, str], ...
] = (
    (
        "duplicated-particle",
        # '이가/가이'는 '차이가/가이드' 같은 정상 어절 내부에서도 생겨 제외한다.
        re.compile(r"(?:은는|는은|을를|를을|과와|와과|으로로|에서에서)"),
        "✅ 확실한 오류",
        "서로 다른 조사 또는 같은 조사가 연속되어 문장 성분 연결이 어색함",
        "korean-grammar-checker/common-errors:조사 사용 오류",
    ),
    (
        "duplicated-ending",
        re.compile(r"(?:합니다|됩니다|있습니다|없습니다){2,}"),
        "✅ 확실한 오류",
        "서술 종결어미가 붙어서 반복됨",
        "korean-grammar-checker/rules:문법 구조 규칙",
    ),
    ("spelling-doeyo", re.compile(r"되요"), "✅ 확실한 오류", "'되어요'의 준말은 '돼요'임", "korean-grammar-checker/common-errors:되/돼"),
    ("spelling-dwaet", re.compile(r"됬(?:어|다|습니다|어요)"), "✅ 확실한 오류", "'되었-'의 준말은 '됐-'임", "korean-grammar-checker/common-errors:되/돼"),
    ("spelling-saisiot-examples", re.compile(r"(?<![가-힣])(?:나무잎|차잔)(?=$|[\s,.;:!?\)\]]|[은는이가을를도과와])"), "✅ 확실한 오류", "문서 예시의 합성어에는 사이시옷을 써서 '나뭇잎·찻잔'으로 적음", "korean-grammar-checker/rules:사이시옷"),
    ("spelling-adjective-neunji", re.compile(r"(?:좋|많)는지"), "✅ 확실한 오류", "형용사 '좋다·많다'에는 '-ㄴ지'가 결합함", "korean-grammar-checker/common-errors:-ㄴ지/-는지"),
    ("spelling-lge", re.compile(r"하를게(?:요)?"), "✅ 확실한 오류", "의지·약속의 어미는 '-ㄹ게'이므로 '할게(요)'로 적음", "korean-grammar-checker/common-errors:-ㄹ게/-를게"),
    ("spelling-an-anh", re.compile(r"(?:(?:하지|좋지|먹지|가지)\s+안(?:다|아요|습니다)|않\s+(?:해|가)(?:요)?|좋지\s+안아요)"), "✅ 확실한 오류", "부사 '안'과 보조 용언 '-지 않다'를 구분해야 함", "korean-grammar-checker/common-errors:안/않"),
    ("spelling-wen-waen", re.compile(r"(?<![가-힣])(?:왠(?!지)|웬지)"), "✅ 확실한 오류", "'왠'은 거의 '왠지'에만 쓰고, 그 밖에는 '웬'을 씀", "korean-grammar-checker/common-errors:웬/왠"),
    ("spacing-dependent-su", re.compile(r"[가-힣]+(?:ㄹ|을)수(?:있|없)"), "✅ 확실한 오류", "의존 명사 '수'는 앞말과 띄어 씀", "korean-grammar-checker/rules:의존명사"),
    ("spacing-dependent-geot", re.compile(r"(?:하는|되는|좋은|갈|볼)것(?:은|이|을|이다|입니다)?"), "✅ 확실한 오류", "의존 명사 '것'은 앞말과 띄어 씀", "korean-grammar-checker/rules:의존명사"),
    ("spacing-dependent-mankeum", re.compile(r"(?:할|먹을|될)만큼"), "✅ 확실한 오류", "의존 명사 '만큼'은 앞말과 띄어 씀", "korean-grammar-checker/rules:의존명사"),
    ("spacing-dependent-ppun", re.compile(r"(?:갈|할|볼)뿐(?:이다|입니다|이었다)?"), "✅ 확실한 오류", "의존 명사 '뿐'은 앞말과 띄어 씀", "korean-grammar-checker/rules:의존명사"),
    ("spacing-dependent-jul", re.compile(r"(?:할|먹을|갈)줄\s*(?:알|모르)"), "✅ 확실한 오류", "의존 명사 '줄'은 앞말과 띄어 씀", "korean-grammar-checker/common-errors:의존명사"),
    ("particle-eul-reul", re.compile(r"(?:사과을|차을|책를|밥를)"), "✅ 확실한 오류", "받침 유무에 맞지 않는 목적격 조사가 쓰임", "korean-grammar-checker/common-errors:-을/를"),
    ("particle-i-ga", re.compile(r"(?:사과이|책가|밥가)"), "✅ 확실한 오류", "받침 유무에 맞지 않는 주격 조사가 쓰임", "korean-grammar-checker/common-errors:-이/가"),
    ("particle-eun-neun", re.compile(r"(?:사과은|책는|밥는)"), "✅ 확실한 오류", "받침 유무에 맞지 않는 보조사가 쓰임", "korean-grammar-checker/common-errors:-은/는"),
    ("particle-wa-gwa", re.compile(r"(?:사과과|책와|밥와)"), "✅ 확실한 오류", "받침 유무에 맞지 않는 접속 조사가 쓰임", "korean-grammar-checker/common-errors:-와/과"),
    ("ending-eupnida", re.compile(r"(?:먹읍니다|있읍니다)"), "✅ 확실한 오류", "현대 표준어 종결형은 '-습니다'임", "korean-grammar-checker/common-errors:-ㅂ니다/습니다"),
    ("ending-a-eoyo-examples", re.compile(r"(?:가아요|서어요|하아요|오아요)"), "✅ 확실한 오류", "문서에 명시된 '-아요/-어요' 축약 활용이 잘못됨", "korean-grammar-checker/common-errors:-아요/-어요"),
    # 문서 예시 중 '그 가'는 정상 구절 '그 가설/가치'를 오탐하므로 제외한다.
    ("spacing-particle-examples", re.compile(r"(?:나\s+는|너\s+를|집\s+에서)"), "✅ 확실한 오류", "조사는 앞말에 붙여 씀", "korean-grammar-checker/rules:조사 띄어쓰기"),
    ("spacing-adverb-examples", re.compile(r"(?:매우좋다|너무나빨리|정말로좋다)"), "✅ 확실한 오류", "부사는 뒤의 용언과 띄어 씀", "korean-grammar-checker/common-errors:부사 오류"),
    ("subject-predicate-accord", re.compile(r"(?:장점|단점|특징|문제점|핵심)(?:은|는)\s+[^.!?\n]{2,80}(?:[가-힣]+\s+수\s+있(?:다|습니다)|필요(?:하|합니)다)"), "⚠️ 권장", "명사형 주어와 가능·필요 서술어의 호응을 확인해야 함", "korean-grammar-checker/rules:주어와 서술어 호응"),
    ("spacing-auxiliary-juda", re.compile(r"[가-힣]+(?:해|하여|어|아)주세요"), "⚠️ 권장", "격식체에서는 보조 용언 '주다'를 띄어 쓰는 표기를 권장함", "korean-grammar-checker/rules:보조용언"),
    ("punctuation-exclamation", re.compile(r"!{2,}"), "💡 제안", "격식 문서에서는 느낌표 반복을 줄일 수 있음", "korean-grammar-checker/rules:느낌표"),
    ("punctuation-subject-comma", re.compile(r"^(?:나는|저는|우리는|이것은|이 기능은),"), "💡 제안", "한국어의 짧은 주제부 뒤 쉼표는 대개 생략 가능함", "korean-grammar-checker/common-errors:과도한 쉼표"),
)

# 형태·의미·문체 판단 없이는 안전하게 확정할 수 없는 grammar 규칙. 새 추론을
# 호출하지 않고, 이미 실행된 critic이 lens와 이 ID를 명시한 경우에만 결속한다.
_GRAMMAR_CONTEXT_RULE_LEVELS = {
    "grammar-saisiot-context": "✅ 확실한 오류",
    "grammar-contracted-form": "✅ 확실한 오류",
    "grammar-foreign-word": "⚠️ 권장",
    "grammar-duum-law": "✅ 확실한 오류",
    "grammar-nji-ending": "✅ 확실한 오류",
    "grammar-deon-deun": "✅ 확실한 오류",
    "grammar-rosseo-roseo": "✅ 확실한 오류",
    "grammar-an-anh": "✅ 확실한 오류",
    "grammar-eotteoke-eotteokhae": "✅ 확실한 오류",
    "grammar-dependent-noun": "✅ 확실한 오류",
    "grammar-auxiliary-verb": "⚠️ 권장",
    "grammar-unit-noun": "⚠️ 권장",
    "grammar-compound-word": "⚠️ 권장",
    "grammar-particle-spacing": "✅ 확실한 오류",
    "grammar-tense-agreement": "✅ 확실한 오류",
    "grammar-subject-predicate-agreement": "⚠️ 권장",
    "grammar-double-negative": "⚠️ 권장",
    "grammar-particle-selection": "✅ 확실한 오류",
    "grammar-honorific-consistency": "⚠️ 권장",
    "grammar-ending-selection": "✅ 확실한 오류",
    "grammar-punctuation-comma": "💡 제안",
    "grammar-punctuation-period": "💡 제안",
    "grammar-punctuation-question": "💡 제안",
    "grammar-punctuation-quotes": "✅ 확실한 오류",
    "grammar-punctuation-middle-dot": "⚠️ 권장",
}
_GRAMMAR_CONTEXT_RULE_IDS = frozenset(_GRAMMAR_CONTEXT_RULE_LEVELS)

# im-not-ai/humanize-korean ai-tell-taxonomy v2.0의 active pattern ID 70개를
# 그대로 보존한다(A-17은 정본 자체가 hold라 제외). 아래 정규식/metric으로
# 안전하게 판정할 수 없는 ID는 _HUMANIZER_CONTEXT_RULE_IDS에 남겨 기존 critic
# 결과가 명시적으로 해당 lens/rule을 반환할 때만 보조 결속한다.
_HUMANIZER_RULE_CATALOG: dict[str, tuple[str, ...]] = {
    "A": tuple(f"A-{i}" for i in (*range(1, 17), 18, 19)),
    "B": tuple(f"B-{i}" for i in range(1, 5)),
    "C": tuple(f"C-{i}" for i in range(1, 13)),
    "D": tuple(f"D-{i}" for i in range(1, 8)),
    "E": tuple(f"E-{i}" for i in range(1, 8)),
    "F": tuple(f"F-{i}" for i in range(1, 6)),
    "G": tuple(f"G-{i}" for i in range(1, 4)),
    "H": tuple(f"H-{i}" for i in range(1, 5)),
    "I": tuple(f"I-{i}" for i in range(1, 7)),
    "J": tuple(f"J-{i}" for i in range(1, 5)),
}
_HUMANIZER_CONTEXT_RULE_IDS = frozenset(
    {"A-13", "A-15", "A-18", "B-3", "C-4", "C-6", "C-8", "D-5", "E-6", "E-7", "F-2", "J-2", "J-4"}
)

# rule_id, pattern, 최소 출현 수, taxonomy severity, reason. 문서 단위 임계는
# 정본의 threshold를 보수적으로 따른다. DOTALL 패턴도 finding 위치를 남긴다.
_HUMANIZER_REGEX_RULES: tuple[
    tuple[str, re.Pattern[str], int, str, str], ...
] = (
    ("A-1", re.compile(r"에\s*대해(?:서|서는|서도)?"), 1, "S1", "'~에 대해' 번역투"),
    ("A-2", re.compile(r"[을를]\s*통해(?:서|서는|서도)?"), 1, "S1", "'~를 통해' 번역투"),
    ("A-3", re.compile(r"에\s*있어(?:서)?"), 1, "S1", "'~에 있어서' 번역투"),
    ("A-4", re.compile(r"(?:다는|라는)\s*점에서"), 3, "S2", "'~라는 점에서' 반복"),
    ("A-5", re.compile(r"(?:와|과)\s*관련(?:하여|된)"), 3, "S2", "'~와 관련하여' 반복"),
    ("A-6", re.compile(r"(?:에\s*기반하여|을\s*바탕으로)"), 3, "S2", "근거 표현 번역투 반복"),
    ("A-7", re.compile(r"(?:가지고\s*있|회의를\s*가졌|결정을\s*만들었)"), 1, "S1", "have/make light-verb 직역"),
    ("A-8", re.compile(r"(?:되어진|하여진|지게\s*된다)"), 1, "S1", "이중 피동 표현"),
    ("A-9", re.compile(r"에\s*의해"), 3, "S2", "영어식 by-passive 반복"),
    ("A-10", re.compile(r"(?:할|될|볼|높일|줄일)\s*수\s*있"), 3, "S2", "가능형 서술 반복"),
    ("A-11", re.compile(r"[을를]\s*위해"), 3, "S2", "목적절 '~을 위해' 반복"),
    ("A-12", re.compile(r"(?:만들어지|이루어지)"), 3, "S2", "자동 피동 반복"),
    ("A-14", re.compile(r"^\s*그리고\b", re.MULTILINE), 3, "S2", "문두 '그리고' 반복"),
    ("A-16", re.compile(r"(?:그는|그녀는|그들은|그의|그녀의)"), 3, "S1", "영어 대명사 직역 밀도"),
    ("A-19", re.compile(r"(?:에서의|에로의|으로의|에의|으로부터의|로부터의)"), 3, "S2", "이중 조사 결합 반복"),
    ("B-1", re.compile(r"[가-힣]{2,}\s*\([A-Za-z][A-Za-z0-9 -]{1,24}\)"), 3, "S2", "영어 괄호 병기 반복"),
    ("B-2", re.compile(r"\b(?:framework|leverage|seamless|robust|scalable|holistic)\b", re.IGNORECASE), 1, "S2", "번역 가능한 영어 용어 잔존"),
    ("B-4", re.compile(r"(?:라고\s*알려진|로\s*일컬어지는)"), 1, "S3", "known-as 직역"),
    ("C-1", re.compile(r"첫째[,.\s].*?둘째[,.\s].*?셋째[,.\s]", re.DOTALL), 1, "S1", "기계적 3단 병렬 열거"),
    ("C-2", re.compile(r"^(?:\s*[-*+]\s+[^\n]+\n){3,}", re.MULTILINE), 1, "S2", "연속 불릿 블록"),
    ("C-3", re.compile(r"^#{2,}\s*(?:도입|서론|본론|결론)\s*$", re.MULTILINE), 2, "S2", "도식적 섹션 헤딩 반복"),
    ("C-5", re.compile(r"[✅🚀💡⚠️📊❌👇]"), 3, "S1", "이모지 장식 반복"),
    ("C-7", re.compile(r"^\s*(?:먼저|반면|결국|첫째|둘째|마지막으로)\b", re.MULTILINE), 3, "S2", "기계적 문단 전환 3단 공식"),
    ("C-9", re.compile(r"\b1\).*?\b2\).*?\b3\)", re.DOTALL), 1, "S2", "숫자 괄호 3단 인덱싱"),
    ("C-10", re.compile(r"^#{2,}\s+[^\n:]{1,40}:\s*[^\n]+$", re.MULTILINE), 2, "S2", "콜론 부제 헤딩 반복"),
    ("C-11", re.compile(r"(?:고|며|지만|면서|아서|어서|는데),"), 3, "S2", "연결어미 직후 쉼표 반복"),
    ("D-1", re.compile(r"(?:결론적으로|요약하면|종합하면|정리하자면|라고\s*(?:할|볼)\s*수\s*있다|라\s*하겠다|에\s*다름\s*아니다|이를\s*통해|그러므로)"), 1, "S1", "AI 결산·요약 상투구"),
    ("D-2", re.compile(r"(?:매우\s*중요하다|반드시\s*기억해야|시사하는\s*바가\s*크|주목할\s*만하|간과할\s*수\s*없|무시할\s*수\s*없|지평을\s*연|방점을\s*찍)"), 1, "S1", "의의·중요성 과장"),
    ("D-3", re.compile(r"(?:크게\s*세\s*가지로|다음과\s*같은\s*특징|다음과\s*같이\s*요약)"), 1, "S1", "열거 도입 상투구"),
    ("D-4", re.compile(r"(?:혁신적인|획기적인|전례\s*없는|압도적|막강한|폭발적|파격적|대대적|새로운\s*장을\s*열|시대가\s*도래)"), 1, "S1", "AI hype 어휘"),
    ("D-6", re.compile(r"(?:해야\s*할\s*때입니다|나아갈\s*시점입니다|할\s*순간입니다)"), 1, "S2", "완결 공식형 결말"),
    ("D-7", re.compile(r"(?:['\"가-힣A-Za-z ]{2,30}에서\s*['\"가-힣A-Za-z ]{2,30}(?:으)?로|['\"가-힣A-Za-z ]{2,30}(?:을|를)\s*넘어\s*['\"가-힣A-Za-z ]{2,30}(?:으)?로)"), 2, "S2", "'X에서 Y로' 변환 공식 반복"),
    ("F-1", re.compile(r"\b(?:매우|정말|진짜로|대단히|극히)\b"), 3, "S2", "정도부사 반복"),
    ("F-3", re.compile(r"(?:역할과\s*기능|의미와\s*가치|로서의\s*역할과\s*기능)"), 1, "S2", "기능·역할 중복구"),
    ("F-4", re.compile(r"[가-힣A-Za-z]+(?:성|적|화)\b"), 13, "S2", "명사화 접미사 밀도"),
    ("F-5", re.compile(r"[가-힣A-Za-z]+적\s+[가-힣A-Za-z]+"), 3, "S2", "'~적 N' 추상어 체인"),
    ("G-1", re.compile(r"(?:할\s*수\s*있을\s*것으로\s*보인다|인\s*것으로\s*판단된다|라고\s*여겨진다|인\s*듯하다)"), 1, "S2", "추측·관측형 종결"),
    ("G-2", re.compile(r"(?:가능성이\s*있을\s*수\s*있|보여질\s*수\s*있)"), 1, "S2", "이중·삼중 완곡"),
    ("G-3", re.compile(r"(?:양쪽\s*모두|두\s*가지\s*모두|장점도\s*있지만|신중하게|균형)"), 5, "S2", "안전 균형 lexicon 밀도"),
    ("H-1", re.compile(r"^\s*(?:또한|따라서|즉|나아가|아울러|게다가|더욱이)\b", re.MULTILINE), 3, "S2", "문두 접속사 반복"),
    ("H-2", re.compile(r"^\s*(?:하지만|그러나)\b", re.MULTILINE), 3, "S2", "역접 접속사 반복"),
    ("H-3", re.compile(r"(?:이는\s+[^.!?\n]{1,40}(?:의미|뜻)|이\s*점에서|이\s*관점에서|이\s*말은)"), 2, "S2", "지시·메타 진입 반복"),
    ("H-4", re.compile(r"(?:^|[.!?]\s*)즉\b"), 3, "S2", "재정의 접속사 '즉' 반복"),
    ("I-1", re.compile(r"(?:것이다|것입니다)"), 3, "S2", "'것이다' 종결 반복"),
    ("I-2", re.compile(r"(?:주목할\s*점은|나아갈\s*바는|할\s*수가\s*있|하는\s*데에|는\s*점에\s*있)"), 2, "S2", "형식·의존 명사 반복"),
    ("I-3", re.compile(r"(?:다는\s*것이다|라는\s*것이다|다는\s*뜻이다|다는\s*점이다)"), 3, "S2", "형식명사 결산 반복"),
    ("I-4", re.compile(r"(?:할\s*필요가\s*있|해야\s*(?:한다|합니다))"), 6, "S2", "권고형 결말 반복"),
    ("I-5", re.compile(r"[가-힣A-Za-z]+(?:이|가)\s*필요하다"), 3, "S2", "추상적 필요 서술 반복"),
    ("I-6", re.compile(r"[가-힣A-Za-z]+\s*능력"), 3, "S2", "'~능력' 추상명사 연쇄"),
    ("J-1", re.compile(r"\*\*[^*\n]+\*\*"), 6, "S2", "본문 볼드 장식 과다"),
    ("J-3", re.compile(r"—"), 3, "S2", "em-dash 장식 반복"),
)
_HUMANIZER_METRIC_RULE_IDS = frozenset({"C-12", "E-1", "E-2", "E-3", "E-4", "E-5"})
_HUMANIZER_ACTIVE_RULE_IDS = frozenset(
    rule_id for ids in _HUMANIZER_RULE_CATALOG.values() for rule_id in ids
)
_HUMANIZER_EXECUTABLE_RULE_IDS = frozenset(
    rule_id for rule_id, *_ in _HUMANIZER_REGEX_RULES
) | _HUMANIZER_METRIC_RULE_IDS
assert _HUMANIZER_ACTIVE_RULE_IDS == (
    _HUMANIZER_EXECUTABLE_RULE_IDS | _HUMANIZER_CONTEXT_RULE_IDS
), "humanizer taxonomy 이식 목록에 누락/중복 ID가 있습니다"


class HarnessError(RuntimeError):
    """하네스 패스가 복구 불가능하게 실패했을 때 발생(예: plan JSON 파싱 실패
    1회 재시도 후에도 실패). 호출자(스윕 러너)가 변형 단위로 catch한다."""


class TruncationSuspectedError(HarnessError):
    """생성/critic 응답이 잘린 정황(truncated_suspected=True)으로 하드-스톱될 때
    발생(truncation 가드).

    `HarnessError`의 서브클래스이므로 기존 `except HarnessError` 호출자는
    변경 없이 계속 catch한다 — 다만 호출자가 원인을 구분하고 싶을 때(예:
    note_pipe.py가 TruncatedNoteError vs NotePipeError로 정직하게 라벨링)는
    이 구체 타입으로 먼저 catch할 수 있다. `make_generate_fn`/
    `make_free_critic_fn`의 truncation 하드-스톱이 이 예외를 raise한다 —
    plan/critic JSON 파싱 실패 같은 non-truncation 실패는 여전히 base
    `HarnessError`로 남아, "truncated"라는 단어가 진짜 truncation이 아닌
    실패에도 붙는 부정직한 라벨링을 피한다."""


@dataclass(frozen=True)
class PassUsage:
    """패스 1회의 토큰 사용량 기록.

    Attributes:
        pass_name: "plan" | "synthesis" | "critic" | "repair" 등.
        usage: provider가 보고한 usage dict(원본 그대로) 또는 None.
        estimated: True면 usage가 chars/4 추정치(estimated_tokens)로 대체됨.
        estimated_tokens: estimated=True일 때만 의미 있는 추정 토큰 수.
        premium: True면 프리미엄(유료) 토큰 버킷, False면 무료 버킷.
    """

    pass_name: str
    usage: dict | None
    estimated: bool
    estimated_tokens: int | None
    premium: bool = False
    role: str = "writer"
    requested_provider: str | None = None
    requested_model: str | None = None
    actual_provider: str | None = None
    actual_model: str | None = None
    billing_tier: str = "unknown"


class EditKind(str, Enum):
    """허용 편집 단위. GRPO/학습 상태는 의도적으로 포함하지 않는다."""

    CREATE = "Create"
    UPDATE = "Update"
    MERGE = "Merge"
    PRUNE = "Prune"
    NOOP = "Noop"


@dataclass(frozen=True)
class EditEvaluationArtifact:
    """같은 task와 dual-frontier gold로 채점된 편집 전/후 artifact 요약."""

    artifact_id: str
    task_id: str
    gold_frontier_ids: tuple[str, str]
    fabrication_count: int
    coverage: float
    coverage_input_sha256: str


@dataclass(frozen=True)
class EditRewardDecision:
    """rollback reward의 재현 가능한 판정."""

    edit_id: str
    edit_kind: EditKind
    before_artifact_id: str
    after_artifact_id: str
    reward_vector: tuple[int, float]
    regeneration_band: float
    disposition: str
    rollback: bool
    dead_instruction: bool = False
    reason: str = ""


@dataclass(frozen=True)
class CopyQualityFinding:
    """세 렌즈 중 하나의 report-only finding."""

    lens: str
    rule_id: str
    level: str
    line: int
    excerpt: str
    reason: str
    source_ref: str


@dataclass(frozen=True)
class SourceClaimMapping:
    """노트 claim과 근거가 겹친 source block의 결정론적 매핑."""

    claim_id: str
    line: int
    claim: str
    source_block_ids: tuple[str, ...]
    matched_tokens: tuple[str, ...]


@dataclass
class HarnessResult:
    """`run_harness`의 반환값.

    Attributes:
        note: 최종 노트 본문(품질메타 헤더 미포함 — `render_note_with_meta`가
            별도로 헤더를 붙인다).
        meta: 품질메타 요약 dict(게이트 meta + passes_run + verified 등).
        findings: 최종(재게이트 이후) findings 리스트.
        tokens: 토큰 집계 dict — `{"passes": [...], "total_known": int,
            "free_total": int, "premium_total": int}`.
        verified: True면 남은 트리거성 finding이 없음(repair 예산 소진 후에도
            남아 있으면 False).
        passes_run: 실행된 패스 이름 순서 리스트(예: ["plan", "synthesis",
            "gate", "critic", "repair", "gate"]).
    """

    note: str
    meta: dict[str, object]
    findings: list[Finding]
    tokens: dict[str, object]
    verified: bool
    passes_run: list[str] = field(default_factory=list)


def _strip_fence(text: str) -> str:
    """방어적 코드펜스 스트립. 펜스가 없으면 원문을 그대로 strip해 반환."""
    stripped = text.strip()
    match = _FENCE_RE.match(stripped)
    if match:
        return match["body"].strip()
    return stripped


def extract_json_object(text: str) -> str:
    """모델 응답에서 최상위 JSON 객체만 꺼낸다.

    코드펜스로 감싸는 모델이 있고, 지시문을 복창한 뒤 JSON을 붙이는 모델도 있다
    (2026-09-05 실측: 같은 gemma-4-31b가 NIM 경유로는 ```json 펜스를, Gemini API
    직결로는 "* Task: Grounding Critic..." 서두를 앞에 달았다). 펜스만 벗기면
    후자가 `line 1 column 1`로 실패해, 유효한 JSON을 낸 모델이 능력 미달로
    잘못 판정된다.

    중괄호 균형을 세어 첫 객체의 끝을 찾는다. 문자열 안의 중괄호와 이스케이프는
    세지 않는다.
    """
    body = _strip_fence(text)
    start = body.find("{")
    if start < 0:
        return body
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(body)):
        char = body[index]
        if escaped:
            escaped = False
            continue
        if char == "\\" and in_string:
            escaped = True
            continue
        if char == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return body[start:index + 1]
    return body


def coverage_input_tokens(text: str) -> frozenset[str]:
    """coverage에 넘길 내용 토큰 집합.

    report 토글의 비간섭을 검증하기 위한 공개 순수 함수다. report는 이
    집합을 읽기만 하며 원문이나 노트를 바꾸지 않는다.
    """

    return frozenset(token.casefold() for token in _COVERAGE_TOKEN_RE.findall(text))


def coverage_input_sha256(text: str) -> str:
    """정렬된 coverage 입력 토큰 집합의 안정적 SHA-256."""

    canonical = "\n".join(sorted(coverage_input_tokens(text))).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _line_for_offset(text: str, offset: int) -> int:
    return text.count("\n", 0, max(0, offset)) + 1


def _match_excerpt(text: str, match: re.Match[str]) -> str:
    start = max(0, match.start() - 32)
    end = min(len(text), match.end() + 32)
    return re.sub(r"\s+", " ", text[start:end]).strip()


def _humanizer_level(severity: str) -> str:
    # AI 티는 맞춤법 오류가 아니다. S1도 강한 권장으로만 보고한다.
    return "⚠️ 권장" if severity == "S1" else "💡 제안"


def report_grammar(note: str) -> list[CopyQualityFinding]:
    """비문·맞춤법 lens만 보고한다. humanizer/source 판정은 섞지 않는다."""

    findings: list[CopyQualityFinding] = []
    in_fence = False
    for line_no, raw_line in enumerate(note.splitlines(), start=1):
        stripped = raw_line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence or not stripped or stripped.startswith(("#", "<!--")):
            continue
        for rule_id, pattern, level, reason, source_ref in _GRAMMAR_RULES:
            match = pattern.search(stripped)
            if match is None:
                continue
            findings.append(
                CopyQualityFinding(
                    lens="grammar",
                    rule_id=rule_id,
                    level=level,
                    line=line_no,
                    excerpt=_match_excerpt(stripped, match),
                    reason=reason,
                    source_ref=source_ref,
                )
            )
    return findings


def report_sentence_quality(note: str) -> list[CopyQualityFinding]:
    """이전 API 호환용 grammar-only 별칭. 세 렌즈 합산 함수가 아니다."""

    return report_grammar(note)


def _sentence_spans(text: str) -> list[tuple[int, str]]:
    spans: list[tuple[int, str]] = []
    for match in re.finditer(r"[^.!?\n]+(?:[.!?]+|$)", text):
        sentence = re.sub(r"\s+", " ", match.group(0)).strip()
        if len(sentence) >= 8 and not sentence.startswith(("#", "<!--")):
            spans.append((match.start(), sentence))
    return spans


def _metric_finding(
    note: str, rule_id: str, reason: str, excerpt: str, *, severity: str = "S2"
) -> CopyQualityFinding:
    offset = note.find(excerpt)
    return CopyQualityFinding(
        lens="humanizer",
        rule_id=rule_id,
        level=_humanizer_level(severity),
        line=_line_for_offset(note, max(0, offset)),
        excerpt=re.sub(r"\s+", " ", excerpt)[:120],
        reason=reason,
        source_ref=f"im-not-ai/humanize-korean ai-tell-taxonomy:{rule_id}",
    )


def _report_humanizer_metrics(note: str) -> list[CopyQualityFinding]:
    findings: list[CopyQualityFinding] = []
    sentences = _sentence_spans(note)
    sentence_texts = [sentence for _, sentence in sentences]
    if len(sentence_texts) >= 5:
        comma_ratio = sum("," in sentence for sentence in sentence_texts) / len(sentence_texts)
        if comma_ratio > 0.5:
            findings.append(_metric_finding(note, "C-12", f"쉼표 포함 문장 비율 {comma_ratio:.0%} > 50%", sentence_texts[0]))

        lengths = [len(re.sub(r"\s+", "", sentence)) for sentence in sentence_texts]
        if statistics.pstdev(lengths) < 8 and 20 <= statistics.mean(lengths) <= 60:
            findings.append(_metric_finding(note, "E-1", f"문장 길이 표준편차 {statistics.pstdev(lengths):.1f} < 8", sentence_texts[0]))

        endings = []
        for sentence in sentence_texts:
            match = re.search(r"(입니다|습니다|한다|된다|이다|있다|없다)[.!?]*$", sentence)
            endings.append(match.group(1) if match else "")
        for idx in range(max(0, len(endings) - 3)):
            if endings[idx] and len(set(endings[idx:idx + 4])) == 1:
                findings.append(_metric_finding(note, "E-2", f"같은 종결어미 '{endings[idx]}'가 4문장 연속됨", sentence_texts[idx]))
                break

        complex_count = sum(
            bool(re.search(r"(?:고|며|지만|면서|는데|어서|아서|하면|하는)\b", sentence))
            for sentence in sentence_texts
        )
        if complex_count / len(sentence_texts) < 0.25:
            findings.append(_metric_finding(note, "E-4", f"복문·중문 신호 문장 비율 {complex_count / len(sentence_texts):.0%} < 25%", sentence_texts[0]))

    paragraphs = [p for p in re.split(r"\n\s*\n", note) if p.strip() and not p.lstrip().startswith("#")]
    paragraph_counts = [len(_sentence_spans(p)) for p in paragraphs]
    nonzero_counts = [count for count in paragraph_counts if count]
    if len(nonzero_counts) >= 3 and all(3 <= count <= 4 for count in nonzero_counts):
        findings.append(_metric_finding(note, "E-3", "모든 prose 문단이 3~4문장으로 균일함", paragraphs[0]))

    comma_segments = [segment.strip() for sentence in sentence_texts for segment in sentence.split(",")]
    if len(comma_segments) >= 4:
        word_lengths = [len(segment.split()) for segment in comma_segments if segment]
        if word_lengths and statistics.mean(word_lengths) > 7:
            findings.append(_metric_finding(note, "E-5", f"쉼표 분절 평균 {statistics.mean(word_lengths):.1f}어절 > 7", comma_segments[0]))
    return findings


def report_humanizer(note: str) -> list[CopyQualityFinding]:
    """10대 taxonomy의 실행 가능 규칙을 적용한다. 문장을 다시 쓰지 않는다."""

    findings: list[CopyQualityFinding] = []
    for rule_id, pattern, threshold, severity, reason in _HUMANIZER_REGEX_RULES:
        matches = list(pattern.finditer(note))
        if len(matches) < threshold:
            continue
        for match in matches[:3]:
            findings.append(
                CopyQualityFinding(
                    lens="humanizer",
                    rule_id=rule_id,
                    level=_humanizer_level(severity),
                    line=_line_for_offset(note, match.start()),
                    excerpt=_match_excerpt(note, match),
                    reason=f"{reason} (문서 {len(matches)}회; 임계 {threshold}회)",
                    source_ref=f"im-not-ai/humanize-korean ai-tell-taxonomy:{rule_id}",
                )
            )
    findings.extend(_report_humanizer_metrics(note))
    return findings


_SOURCE_BLOCK_LABELS = {
    "본문": "body",
    "원저자 연속글": "author_thread",
    "원저자 댓글": "author_comments",
    "OCR 텍스트": "ocr",
    "인용 글": "quoted",
    "인용 글 OCR 텍스트": "quoted_ocr",
}
_SOURCE_LABEL_RE = re.compile(
    r"^\[(?P<label>본문|원저자 연속글|원저자 댓글|OCR 텍스트|인용 글|인용 글 OCR 텍스트)\]\s*$"
)
_SOURCE_FIDELITY_EXECUTABLE_RULE_IDS = frozenset(
    {
        "SF-1-unsupported-claim",
        "SF-2-quantifier-strengthening",
        "SF-3-polarity-reversal",
        "SF-4-assertion-level-change",
    }
)
_SOURCE_FIDELITY_CONTEXT_RULE_IDS = frozenset(
    {
        "SF-5-causal-reversal",
        "SF-A2-self-contradiction",
        "SF-A3-false-causality",
        "SF-A9-source-traceability",
    }
)
_STRONG_QUANTIFIER_RE = re.compile(
    r"(?:모든|전부|항상|모두)(?=$|[\s,.;:!?\)\]\"'”]|[은는이가을를도만])"
)
_WEAK_QUANTIFIER_RE = re.compile(
    r"(?:대부분|일부|상당수)(?=$|[\s,.;:!?\)\]\"'”]|[은는이가을를도만])"
)
_HEDGE_RE = re.compile(
    r"(?:인\s*듯(?:하(?:다|며|고|지만|다)|합니다)?|"
    r"(?:으)?로\s+보(?:인|입니|였|이)|"
    r"것으로\s+(?:보(?:인|입니|였|이)|추정)|"
    r"추정(?:된|되|하)|추측(?:된|되|하)|가능성이\s+있)"
)
_ASSERTIVE_END_RE = re.compile(
    r"(?:이다|입니다|한다|합니다|된다|됩니다|있다|있습니다|없다|없습니다)[.!?]*$"
)
_COMPARISON_RE = re.compile(
    r"(?P<number>\d[\d,.]*)\s*(?:[%가-힣]{0,8}\s*)?(?P<operator>이상|미만)"
)
_CLAIM_STOPWORDS = frozenset(
    {"그리고", "그러나", "하지만", "또한", "이는", "이것은", "대한", "통해", "있다", "있는", "합니다", "됩니다", "입니다", "것이다", "같은", "위한", "해당", "본문", "설명", "내용"}
)


def _normalize_claim_token(token: str) -> str:
    value = token.casefold()
    if re.fullmatch(r"[가-힣]+", value):
        for suffix in ("으로부터", "에서는", "에게서", "으로", "에서", "에게", "까지", "부터", "처럼", "보다", "입니다", "한다", "했다", "된다", "하고", "하며", "은", "는", "이", "가", "을", "를", "와", "과", "도", "만"):
            if value.endswith(suffix) and len(value) >= len(suffix) + 2:
                value = value[:-len(suffix)]
                break
    return value


def _content_tokens(text: str) -> frozenset[str]:
    tokens = {_normalize_claim_token(token) for token in _COVERAGE_TOKEN_RE.findall(text)}
    return frozenset(token for token in tokens if len(token) >= 2 and token not in _CLAIM_STOPWORDS)


_FIDELITY_MARKER_FRAGMENTS = (
    "모든",
    "전부",
    "항상",
    "모두",
    "대부분",
    "일부",
    "상당수",
    "가능",
    "불가",
    "이상",
    "미만",
    "듯",
    "보인다",
    "보입니다",
    "추정",
    "추측",
)

# prompts/text/note_synthesis.md의 [근거 조건] 정본. 유사 표현은 일부러
# 허용하지 않는다. sentinel 형식 위반은 source fidelity가 아닌 별도 축이다.
_FIDELITY_SENTINELS = (
    "텍스트 글에 명시된 이유 없음",
    "구체적 절차 미제시",
)
_FIDELITY_SOURCE_REFERENCE_RE = re.compile(
    r"(?:본문|원저자\s*(?:댓글|연속글)|댓글|인용\s*글(?:\s*OCR(?:\s*텍스트)?)?|(?:D\d+\s*)?OCR|텍스트\s*글|원문)",
    re.IGNORECASE,
)
_FIDELITY_META_SCAFFOLD_FRAGMENTS = (
    "항목",
    "일부",
    "끝부분",
    "강조",
    "정리",
    "흐름",
    "다음",
    "같다",
    "관련",
    "아래",
    "목록",
    "보존",
)
_FIDELITY_META_CONTENT_TOKEN_LIMIT = 3
_LATIN_TERM_RE = re.compile(r"[A-Za-z][A-Za-z0-9._-]{2,}")


def _fidelity_alignment_tokens(text: str) -> frozenset[str]:
    """대조 표지 자체를 빼고 두 문장이 같은 대상을 말하는지 보수적으로 맞춘다."""

    return frozenset(
        token
        for token in _content_tokens(text)
        if not any(fragment in token for fragment in _FIDELITY_MARKER_FRAGMENTS)
    )


def _is_exact_fidelity_sentinel(text: str) -> bool:
    """레이블은 허용하되 sentinel 본문은 production prompt와 정확히 맞춘다."""

    value = text.strip().rstrip(".!?").strip()
    if value in _FIDELITY_SENTINELS:
        return True
    if ":" not in value and "：" not in value:
        return False
    payload = re.split(r"[:：]", value, maxsplit=1)[1].strip()
    return any(
        payload == sentinel or payload == f"텍스트 글에 {sentinel}"
        for sentinel in _FIDELITY_SENTINELS
    )


def _is_fidelity_source_meta(text: str) -> bool:
    """출처 참조를 걷어냈을 때 내용이 없는 인용·부재·처리 메타만 제외한다."""

    if _FIDELITY_SOURCE_REFERENCE_RE.search(text) is None:
        return False

    without_references = _FIDELITY_SOURCE_REFERENCE_RE.sub(" ", text)
    raw_tokens = _content_tokens(without_references)
    scaffold_fragments = {
        fragment
        for fragment in _FIDELITY_META_SCAFFOLD_FRAGMENTS
        if any(fragment in token for token in raw_tokens)
    }
    residual_tokens = {
        token
        for token in raw_tokens
        if not any(
            fragment in token for fragment in _FIDELITY_META_SCAFFOLD_FRAGMENTS
        )
    }
    if not residual_tokens or (
        len(scaffold_fragments) >= 2
        and len(residual_tokens) < _FIDELITY_META_CONTENT_TOKEN_LIMIT
    ):
        return True

    # "정의/설명/언급/제시가 소스에 따로 없다"는 내용 주장이 아니라
    # source scope의 부재 공시다. 임의 sentinel 유사문구를 허용하지 않고,
    # 출처 참조와 부재 서술이 함께 있을 때만 이 경로를 탄다.
    absence_disclosure = re.search(
        r"(?:정의|설명|언급|제시).*(?:따로|별도로).*(?:하지\s*않|없)",
        text,
    ) or re.search(
        r"(?:따로|별도로).*(?:정의|설명|언급|제시).*(?:하지\s*않|없)",
        text,
    )
    if absence_disclosure:
        return True

    # 원문을 보존하면서 새 기능·인과로 해석하지 않겠다는 문장은 노트의
    # 자기 처리 방침이다. 두 동작을 모두 요구해 실제 OCR 내용 진술과 구분한다.
    preserves_source = re.search(
        r"원문.{0,12}(?:순서대로\s*)?(?:보존|인용|전재|옮기)", text
    )
    rejects_inference = re.search(
        r"(?:별도|새로운).{0,16}(?:기능|인과).{0,16}"
        r"(?:해석|추론).{0,12}(?:하지\s*않|않는|금지)",
        text,
    )
    return bool(preserves_source and rejects_inference)


def _rare_source_latin_terms(source: str) -> frozenset[str]:
    counts: dict[str, int] = {}
    for term in _LATIN_TERM_RE.findall(source):
        normalized = term.casefold()
        counts[normalized] = counts.get(normalized, 0) + 1
    return frozenset(term for term, count in counts.items() if count == 1)


def _short_claim_rare_term_evidence(
    claim: str,
    source_block: str,
    rare_source_latin: frozenset[str],
) -> frozenset[str]:
    """짧은 `레이블: 값`에서 희귀 라틴어와 같은 문장의 한국어 단서를 확인한다."""

    if not rare_source_latin or not re.search(r"[:：]", claim):
        return frozenset()
    if len(_content_tokens(claim)) > 3:
        return frozenset()
    claim_latin = {term.casefold() for term in _LATIN_TERM_RE.findall(claim)}
    rare_matches = claim_latin & rare_source_latin
    if not rare_matches:
        return frozenset()

    korean_clues = {
        _normalize_claim_token(token)
        for token in re.findall(r"[가-힣]+", claim)
        if len(_normalize_claim_token(token)) >= 2
        and _normalize_claim_token(token) not in _CLAIM_STOPWORDS
    }
    for _, sentence in _sentence_spans(source_block):
        sentence_latin = {
            term.casefold() for term in _LATIN_TERM_RE.findall(sentence)
        }
        anchored_terms = rare_matches & sentence_latin
        if anchored_terms and any(clue in sentence for clue in korean_clues):
            return frozenset(anchored_terms)
    return frozenset()


def _source_sentence_records(
    blocks: list[tuple[str, str]],
) -> list[tuple[str, str, frozenset[str]]]:
    records: list[tuple[str, str, frozenset[str]]] = []
    for block_id, text in blocks:
        for _, sentence in _sentence_spans(text):
            tokens = _fidelity_alignment_tokens(sentence)
            if len(tokens) >= 2:
                records.append((block_id, sentence, tokens))
    return records


def _aligned_source_sentences(
    claim: str, records: list[tuple[str, str, frozenset[str]]]
) -> list[tuple[str, str]]:
    """내용 토큰 2개 이상·짧은 쪽의 절반 이상이 겹치는 최상위 문장만 반환."""

    claim_tokens = _fidelity_alignment_tokens(claim)
    if len(claim_tokens) < 2:
        return []
    candidates: list[tuple[int, str, str]] = []
    for block_id, sentence, source_tokens in records:
        overlap = len(claim_tokens & source_tokens)
        if overlap < 2 or overlap * 2 < min(len(claim_tokens), len(source_tokens)):
            continue
        candidates.append((overlap, block_id, sentence))
    if not candidates:
        return []
    best_overlap = max(item[0] for item in candidates)
    return [(block_id, sentence) for overlap, block_id, sentence in candidates if overlap == best_overlap]


def _possibility_polarity(text: str) -> str | None:
    negative = bool(
        re.search(
            r"(?:불가능|할\s+수\s+없|가능하지\s+않|불가(?=$|[\s,.;:!?\)\]]|[하했한]))",
            text,
        )
    )
    positive = bool(
        re.search(
            r"(?:할\s+수\s+있|(?<!불)가능(?!하지\s+않)(?:하|했|한|합니|성|$))",
            text,
        )
    )
    if negative == positive:
        return None
    return "negative" if negative else "positive"


def _comparison_polarities(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    conflicts: set[str] = set()
    for match in _COMPARISON_RE.finditer(text):
        number = match.group("number").replace(",", "")
        operator = match.group("operator")
        if number in values and values[number] != operator:
            conflicts.add(number)
        values[number] = operator
    return {number: operator for number, operator in values.items() if number not in conflicts}


def _source_comparison_finding(
    *,
    rule_id: str,
    line_no: int,
    claim: str,
    block_id: str,
    source_sentence: str,
    reason: str,
    source_ref: str,
) -> CopyQualityFinding:
    return CopyQualityFinding(
        lens="source_fidelity",
        rule_id=rule_id,
        level="⚠️ 권장",
        line=line_no,
        excerpt=claim[:120],
        reason=f"{reason}; source {block_id}: {source_sentence[:100]}",
        source_ref=source_ref,
    )


def _report_source_meaning_changes(
    line_no: int,
    claim: str,
    aligned: list[tuple[str, str]],
) -> list[CopyQualityFinding]:
    """명시적 표지의 방향만 비교한다. 일반 의미 판정은 context-only로 남긴다."""

    findings: list[CopyQualityFinding] = []

    note_strong = tuple(_STRONG_QUANTIFIER_RE.findall(claim))
    if note_strong and not any(_STRONG_QUANTIFIER_RE.search(sentence) for _, sentence in aligned):
        weaker = next(
            ((block_id, sentence) for block_id, sentence in aligned if _WEAK_QUANTIFIER_RE.search(sentence)),
            None,
        )
        if weaker is not None:
            findings.append(
                _source_comparison_finding(
                    rule_id="SF-2-quantifier-strengthening",
                    line_no=line_no,
                    claim=claim,
                    block_id=weaker[0],
                    source_sentence=weaker[1],
                    reason=f"소스의 약한 양화를 노트가 강한 양화({', '.join(note_strong)})로 바꾼 후보",
                    source_ref="content-fidelity-auditor checklist 10:양화·한정",
                )
            )

    note_possibility = _possibility_polarity(claim)
    if note_possibility is not None:
        source_states = [
            (block_id, sentence, _possibility_polarity(sentence))
            for block_id, sentence in aligned
        ]
        if not any(state == note_possibility for _, _, state in source_states):
            opposite = next(
                ((block_id, sentence) for block_id, sentence, state in source_states if state is not None and state != note_possibility),
                None,
            )
            if opposite is not None:
                findings.append(
                    _source_comparison_finding(
                        rule_id="SF-3-polarity-reversal",
                        line_no=line_no,
                        claim=claim,
                        block_id=opposite[0],
                        source_sentence=opposite[1],
                        reason="가능/불가능 극성이 소스와 반대인 후보",
                        source_ref="content-fidelity-auditor checklist 11:긍정·부정 극성",
                    )
                )

    note_comparisons = _comparison_polarities(claim)
    for number, note_operator in note_comparisons.items():
        source_comparisons = [
            (block_id, sentence, _comparison_polarities(sentence).get(number))
            for block_id, sentence in aligned
        ]
        if any(operator == note_operator for _, _, operator in source_comparisons):
            continue
        opposite = next(
            (
                (block_id, sentence, operator)
                for block_id, sentence, operator in source_comparisons
                if operator is not None and operator != note_operator
            ),
            None,
        )
        if opposite is not None:
            findings.append(
                _source_comparison_finding(
                    rule_id="SF-3-polarity-reversal",
                    line_no=line_no,
                    claim=claim,
                    block_id=opposite[0],
                    source_sentence=opposite[1],
                    reason=f"같은 수치 {number}의 경계가 {opposite[2]}→{note_operator}으로 반전된 후보",
                    source_ref="content-fidelity-auditor checklist 7·11:주장 방향·극성",
                )
            )

    if _ASSERTIVE_END_RE.search(claim) and not _HEDGE_RE.search(claim):
        if not any(not _HEDGE_RE.search(sentence) for _, sentence in aligned):
            hedged = next(
                ((block_id, sentence) for block_id, sentence in aligned if _HEDGE_RE.search(sentence)),
                None,
            )
            if hedged is not None:
                findings.append(
                    _source_comparison_finding(
                        rule_id="SF-4-assertion-level-change",
                        line_no=line_no,
                        claim=claim,
                        block_id=hedged[0],
                        source_sentence=hedged[1],
                        reason="소스의 추측·관측 표현이 노트에서 단정으로 바뀐 후보",
                        source_ref="content-fidelity-auditor checklist 7·10:주장 층위",
                    )
                )
    return findings


def _parse_source_blocks(source: str) -> list[tuple[str, str]]:
    blocks: list[tuple[str, str]] = []
    current_id = "source:1"
    current_lines: list[str] = []
    counts: dict[str, int] = {}
    saw_label = False
    for raw_line in source.splitlines():
        match = _SOURCE_LABEL_RE.match(raw_line.strip())
        if match is None:
            current_lines.append(raw_line)
            continue
        if current_lines and (not saw_label or "".join(current_lines).strip()):
            blocks.append((current_id, "\n".join(current_lines).strip()))
        saw_label = True
        base = _SOURCE_BLOCK_LABELS[match.group("label")]
        counts[base] = counts.get(base, 0) + 1
        current_id = f"{base}:{counts[base]}"
        current_lines = []
    if current_lines or not blocks:
        blocks.append((current_id, "\n".join(current_lines).strip()))
    if saw_label:
        blocks = [block for block in blocks if block[0] != "source:1" or block[1]]
    return blocks


def _extract_note_claims(note: str) -> list[tuple[int, str]]:
    claims: list[tuple[int, str]] = []
    in_fence = False
    in_html_comment = False
    for line_no, raw_line in enumerate(note.splitlines(), start=1):
        line = raw_line
        if in_html_comment:
            if "-->" not in line:
                continue
            line = line.split("-->", 1)[1]
            in_html_comment = False
        while "<!--" in line:
            before, after = line.split("<!--", 1)
            if "-->" not in after:
                line = before
                in_html_comment = True
                break
            line = before + after.split("-->", 1)[1]
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence or not stripped or stripped.startswith(("#", "**출처:**")):
            continue
        prose = re.sub(r"^\s*(?:[-*+]\s+|\d+[.)]\s+)", "", stripped)
        prose = re.sub(r"[*_`]+", "", prose)
        for _, sentence in _sentence_spans(prose):
            if (
                len(_content_tokens(sentence)) >= 3
                and not _is_exact_fidelity_sentinel(sentence)
                and not _is_fidelity_source_meta(sentence)
            ):
                claims.append((line_no, sentence))
    return claims


def report_source_fidelity(
    source: str, note: str
) -> tuple[list[SourceClaimMapping], list[CopyQualityFinding]]:
    """외부 웹 없이 claim의 lexical 근거와 보수적 의미변형 표지를 대조한다."""

    blocks = _parse_source_blocks(source)
    block_tokens = {block_id: _content_tokens(text) for block_id, text in blocks}
    block_text = dict(blocks)
    rare_source_latin = _rare_source_latin_terms(source)
    source_sentences = _source_sentence_records(blocks)
    mappings: list[SourceClaimMapping] = []
    findings: list[CopyQualityFinding] = []
    for index, (line_no, claim) in enumerate(_extract_note_claims(note), start=1):
        claim_tokens = _content_tokens(claim)
        # 한 단어 우연 일치는 근거로 세지 않는다. 짧은 claim도 최소 두 개의
        # 내용 토큰이 같은 block에 있어야 매핑한다.
        threshold = max(2, (len(claim_tokens) + 4) // 5)
        evidence: list[tuple[str, frozenset[str]]] = []
        for block_id, tokens in block_tokens.items():
            overlap = claim_tokens & tokens
            if len(overlap) >= threshold:
                evidence.append((block_id, overlap))
                continue
            rare_term_evidence = _short_claim_rare_term_evidence(
                claim, block_text[block_id], rare_source_latin
            )
            if rare_term_evidence:
                evidence.append((block_id, overlap | rare_term_evidence))
        matched_tokens = tuple(sorted({token for _, overlap in evidence for token in overlap}))
        block_ids = tuple(block_id for block_id, _ in evidence)
        claim_id = f"claim-{index:03d}"
        mappings.append(
            SourceClaimMapping(
                claim_id=claim_id,
                line=line_no,
                claim=claim,
                source_block_ids=block_ids,
                matched_tokens=matched_tokens,
            )
        )
        aligned = _aligned_source_sentences(claim, source_sentences)
        if aligned:
            findings.extend(_report_source_meaning_changes(line_no, claim, aligned))
        if block_ids:
            continue
        findings.append(
            CopyQualityFinding(
                lens="source_fidelity",
                rule_id="SF-1-unsupported-claim",
                level="⚠️ 권장",
                line=line_no,
                excerpt=claim[:120],
                reason="노트 claim과 충분히 겹치는 source block 근거 토큰을 찾지 못함",
                source_ref="NoteFactory source-block comparison",
            )
        )
    return mappings, findings


def _finding_to_dict(finding: CopyQualityFinding) -> dict[str, object]:
    return {
        "lens": finding.lens,
        "rule_id": finding.rule_id,
        "level": finding.level,
        "line": finding.line,
        "excerpt": finding.excerpt,
        "reason": finding.reason,
        "source_ref": finding.source_ref,
    }


_VALID_FREE_CRITIC_VERDICTS = frozenset(
    {"ungrounded", "unsupported", "fabricated", "uncertain"}
)
_VALID_CRITIC_LENSES = frozenset({"source_fidelity", "grammar", "humanizer"})
_ALWAYS_BLOCKING_DEFECT_TYPES = frozenset(
    {"omission", "pure_fabrication", "misattribution"}
)


def _is_blocking_critic_finding(item: Mapping[str, Any]) -> bool:
    """Critic finding이 `verified=False` 차단 및 반복 정지 대상인지 판정한다.

    - `omission`·`pure_fabrication`·`misattribution`은 `blocking=False`로 와도 항상 차단(True).
    - 그 외(`contradiction_or_distortion`·`overgeneralization` 등)는 명시적으로
      `blocking is False`일 때만 비차단(False), 필드 누락·True·기타 값은 fail-closed 차단(True).
    """
    defect_type = str(item.get("defect_type") or "").strip().lower()
    if defect_type in _ALWAYS_BLOCKING_DEFECT_TYPES:
        return True
    return item.get("blocking") is not False


def _to_semantic_claim_entry(item: Mapping[str, Any]) -> dict[str, str]:
    entry = {
        "claim": str(item.get("claim") or "").strip(),
        "defect_type": str(item.get("defect_type") or "").strip(),
        "evidence": str(item.get("evidence") or "").strip(),
        "source_quote": str(item.get("source_quote") or "").strip(),
    }
    anchor_quote = str(item.get("anchor_quote") or "").strip()
    if anchor_quote:
        entry["anchor_quote"] = anchor_quote
    return entry


def _to_non_blocking_style_note(item: Mapping[str, Any]) -> dict[str, Any]:
    entry: dict[str, Any] = dict(_to_semantic_claim_entry(item))
    entry["blocking"] = False
    return entry


def _normalize_critic_lens(raw_lens: object) -> str:
    return str(raw_lens or "").strip().replace("-", "_").lower()


def _is_source_fidelity_critic_finding(raw: object) -> bool:
    if not isinstance(raw, dict):
        return False
    return _normalize_critic_lens(raw.get("lens")) in {"", "source_fidelity"}


def _validate_free_critic_findings(
    findings: object,
    *,
    dropped_out: list[dict[str, Any]] | None = None,
) -> list[dict]:
    if not isinstance(findings, list):
        raise ValueError("critic JSON findings는 리스트여야 합니다")
    valid: list[dict] = []
    dropped_local: list[dict[str, Any]] = []
    for idx, item in enumerate(findings):
        reason: str | None = None
        if not isinstance(item, dict):
            reason = "not_dict"
        elif not isinstance(item.get("claim"), str) or not isinstance(item.get("evidence"), str):
            missing = [k for k in ("claim", "evidence") if not isinstance(item.get(k), str)]
            reason = f"missing_or_non_str:{','.join(missing)}"
        else:
            raw_lens = item.get("lens")
            if raw_lens is not None:
                if not isinstance(raw_lens, str):
                    reason = "invalid_lens_type"
                else:
                    normalized_lens = _normalize_critic_lens(raw_lens)
                    if normalized_lens not in _VALID_CRITIC_LENSES:
                        reason = f"invalid_lens:{repr(raw_lens)[:200]}"
            else:
                normalized_lens = ""
            if reason is None:
                raw_rule_id = item.get("rule_id")
                if raw_rule_id is not None and not isinstance(raw_rule_id, str):
                    reason = "invalid_rule_id_type"
            if reason is None:
                verdict = item.get("verdict")
                if not normalized_lens or normalized_lens == "source_fidelity":
                    if not isinstance(verdict, str) or verdict.lower() not in _VALID_FREE_CRITIC_VERDICTS:
                        reason = f"invalid_verdict:{repr(verdict)[:200]}"
                elif verdict is not None and (
                    not isinstance(verdict, str) or verdict.lower() not in _VALID_FREE_CRITIC_VERDICTS
                ):
                    reason = f"invalid_verdict:{repr(verdict)[:200]}"
            if reason is None:
                # Stage 2 선택 필드(defect_type/source_quote/anchor_quote): 레거시 3필드 mock과
                # 100% 하위호환을 유지하기 위해 키가 존재하고 None이 아닐 때만 문자열 타입만 검증한다.
                for opt_key in ("defect_type", "source_quote", "anchor_quote"):
                    opt_val = item.get(opt_key)
                    if opt_val is not None and not isinstance(opt_val, str):
                        reason = f"invalid_{opt_key}_type"
                        break
        if reason is not None:
            drop_entry: dict[str, Any] = {"index": idx, "reason": reason}
            if isinstance(item, dict) and isinstance(item.get("claim"), str):
                drop_entry["claim"] = item["claim"][:200]
            dropped_local.append(drop_entry)
            continue
        # 내부 승격 전용 플래그는 모델 응답에서 항상 제거해 위조 통과를 차단한다.
        item.pop("causal_check_promoted", None)
        valid.append(item)
    if findings and not valid:
        # 전건 무효 응답은 빈 통과(findings=[])로 위장하지 않고 재시도/실패(fail-closed) 처리한다.
        raise ValueError(
            f"critic findings {len(findings)}건이 모두 형식/필수 키 검증에 실패했습니다: "
            f"{dropped_local}"
        )
    if dropped_out is not None and dropped_local:
        dropped_out.extend(dropped_local)
    return valid


def _promote_unsupported_causal_checks(
    source_text: str,
    note_text: str,
    findings: Sequence[Mapping[str, Any]],
    causal_checks: object,
) -> list[dict[str, Any]]:
    """`causal_checks`에서 근거가 없거나 원문 인용이 미실재인 항목을 `blocking=True` finding으로 승격한다.

    - `causal_checks`가 list가 아니거나 비어 있으면 `findings` 복사본만 반환한다.
    - `claim`이 노트에 실제로 존재할 때만 승격하며, 같은 정규화 `claim` 또는 크게 겹치는
      노트 원문 span이 이미 있으면 중복 추가하지 않는다.
    - `supported is True`이면 `source_quote` 검증 결과와 무관하게 자동 승격하지 않는다(오탐 방지).
    """
    result = [dict(item) for item in findings if isinstance(item, Mapping)]
    if not isinstance(causal_checks, list) or not causal_checks:
        return result

    source_body_compact = normalize_grounding_compact(
        _split_collection_status_and_body(source_text)[1]
    )
    note_index = _build_compact_with_offsets(note_text)
    seen_claim_keys: set[str] = set()
    seen_claim_spans: list[tuple[int, int]] = []
    for item in result:
        # 실제로 blocking=True 차단에 기여할 수 있는 유효한 source_fidelity ungrounded finding만 등록한다.
        if not (
            _is_source_fidelity_critic_finding(item)
            and str(item.get("verdict") or "").strip().lower() in _UNGROUNDED_VERDICTS
            and _is_blocking_critic_finding(item)
        ):
            continue
        claim_text = str(item.get("claim") or "")
        claim_key = normalize_grounding_compact(claim_text)
        if not claim_key:
            continue
        defect_type = str(item.get("defect_type") or "").strip().lower()
        if defect_type not in VALID_CRITIC_DEFECT_TYPES:
            continue
        # 동일 claim_key 중복 승격 방지는 source_quote 실재 여부와 무관하게 유지한다.
        seen_claim_keys.add(claim_key)
        # 미검증(인용이 원문 본문에 미실재이거나 빈/짧은 인용) finding은 span 겹침으로 하위 1문장
        # causal_check 승격을 억제하지 않는다. omission은 노트에 없는 누락 주장이므로 span 억제에서 제외한다.
        if defect_type == "omission":
            continue
        if defect_type == "pure_fabrication":
            raw_anchor = str(item.get("anchor_quote") or "").strip()
            raw_src = str(item.get("source_quote") or "").strip()
            q_text = raw_anchor or raw_src
        else:
            q_text = str(item.get("source_quote") or "").strip()
        q_compact = normalize_grounding_compact(q_text)
        quote_verified_in_source = (
            len(q_compact) >= MIN_GROUNDING_QUOTE_COMPACT_CHARS
            and q_compact in source_body_compact
        )
        if item.get("causal_check_promoted") is True or quote_verified_in_source:
            existing_span = _find_claim_span_in_note(note_text, claim_text, _note_index=note_index)
            if existing_span is not None:
                seen_claim_spans.append(existing_span)

    for entry in causal_checks:
        if not isinstance(entry, Mapping):
            continue
        claim = str(entry.get("claim") or "").strip()
        if not claim:
            continue
        claim_compact = normalize_grounding_compact(claim)
        if len(claim_compact) < MIN_GROUNDING_QUOTE_COMPACT_CHARS:
            continue
        claim_span = _find_claim_span_in_note(note_text, claim, _note_index=note_index)
        if claim_span is None:
            continue
        if claim_compact in seen_claim_keys or any(
            _spans_overlap_substantially(claim_span, seen_span)
            for seen_span in seen_claim_spans
        ):
            continue

        supported = entry.get("supported")
        source_quote = str(entry.get("source_quote") or "").strip()
        quote_compact = normalize_grounding_compact(source_quote)
        if supported is True:
            continue

        reason_phrase = str(entry.get("reason_phrase") or "").strip()
        if supported is False:
            reason_detail = "원문에서 해당 까닭·목적·대비의 근거를 찾지 못했습니다."
        elif not source_quote:
            reason_detail = "까닭·목적·대비를 뒷받침하는 원문 인용이 비어 있습니다."
        elif len(quote_compact) < MIN_GROUNDING_QUOTE_COMPACT_CHARS:
            reason_detail = "까닭·목적·대비 원문 인용이 너무 짧아 검증할 수 없습니다."
        else:
            reason_detail = "제시된 까닭·목적·대비 원문 인용이 입력 원문에 존재하지 않습니다."
        evidence = (
            f"causal_checks 자동 승격 ({reason_phrase}): {reason_detail}"
            if reason_phrase
            else f"causal_checks 자동 승격: {reason_detail}"
        )
        result.append(
            {
                "claim": claim,
                "verdict": "ungrounded",
                "defect_type": "pure_fabrication",
                "blocking": True,
                "source_quote": "",
                "anchor_quote": "",
                "evidence": evidence,
                "causal_check_promoted": True,
            }
        )
        seen_claim_keys.add(claim_compact)
        seen_claim_spans.append(claim_span)

    return result


# ---------------------------------------------------------------------------
# Stage 2 ③ — 결정적 Python 근거 검증기 (표준 라이브러리 전용, 외부 모듈 미참조)
# ---------------------------------------------------------------------------

MIN_GROUNDING_QUOTE_COMPACT_CHARS = 6
VALID_CRITIC_DEFECT_TYPES = frozenset(
    {
        "contradiction_or_distortion",
        "overgeneralization",
        "misattribution",
        "pure_fabrication",
        "omission",
    }
)
_UNGROUNDED_VERDICTS = frozenset({"ungrounded", "unsupported", "fabricated"})
# 시:분:초(최대 3자리 시 지원, SRT 밀리초 및 --> 화살표 범위 포함) 표기 제거용.
_GROUNDING_TIMESTAMP_RE = re.compile(
    r"\[?(?:t=)?\d{1,3}:\d{2}(?::\d{2})?(?:[.,]\d{1,3})?(?:\s*-->\s*(?:t=)?\d{1,3}:\d{2}(?::\d{2})?(?:[.,]\d{1,3})?)?\]?",
    re.IGNORECASE,
)
_GROUNDING_NON_WORD_RE = re.compile(r"[^0-9A-Za-z가-힣]+")
_GROUNDING_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")

_COLLECTION_STATUS_META_KEYWORDS = (
    "수집",
    "ocr",
    "문자 인식",
    "댓글",
    "전사",
    "자막",
    "이미지",
    "연속글",
    "원저자",
    "수집 상태",
    "상태 미보고",
    "수집 한계",
    "수집한계",
    "수집 도구",
    "수집 여부",
    "부분 수집",
)
_COLLECTION_CHANNEL_GROUPS = (
    ("ocr", "이미지", "문자 인식"),
    ("댓글",),
    ("전사", "자막"),
    ("연속글", "원저자"),
)
_COLLECTION_STATUS_LIMIT_TERMS = (
    "미수집",
    "수집되지 않",
    "수집 안",
    "수집 못",
    "수집되지 못",
    "일부만",
    "부분 수집",
    "부분적",
    "상태 미보고",
    "미보고",
    "확인 불가",
    "확인할 수 없",
    "포함되지 않",
    "제공되지 않",
    "한계",
    "누락",
    "실패",
    "부재",
    "없어",
    "없음",
    "미제공",
    "미포함",
    "제한",
    "안 됨",
    "안됨",
    "none",
    "partial",
    "missing",
    "failed",
    "unavailable",
    "not_collected",
    "not collected",
    "unreported",
    "잘림",
    "일부 수집 상태",
    "수집하지",
    "전사하지",
    "내려받지 못",
    "보고하지 않",
    "보고되지 않",
    "가져오지 못",
    "건수 미확인",
    "끄고 수집",
    "첫 댓글만",
    "원인 미상",
    "구분 불가",
    "구분하지 못",
    "특정할 수 없",
    "해석할 수 없",
    "가려내지 못",
    "분리하지 못",
    "시도하지 않",
    "완료되지 않",
    "형식이 올바르지 않",
    "결과가 오지 않",
    "목록이 오지 않",
    "노트에 들어 있지 않",
    "상태를 알 수 없",
    "여부를 알 수 없",
    "작성자를 알 수 없",
    "건 적음",
    "댓글이 적음",
    "더 있을 수 있",
    "결손",
)
_COLLECTION_LINE_LIMIT_TERMS = _COLLECTION_STATUS_LIMIT_TERMS + (
    "일부",
    "적음",
    "오지 않",
    "알 수 없",
    "올바르지 않",
    "들어 있지 않",
    "더 있을 수",
    "없거나",
)
_COLLECTION_STATUS_UNREPORTED_CLAIM_TERMS = (
    "보고되지 않",
    "보고되지",
    "상태 미보고",
    "미보고",
    "건수 미확인",
    "미확인",
    "unreported",
)
_COLLECTION_STATUS_COMPLETE_CLAIM_TERMS = (
    "모두 수집",
    "전부 수집",
    "전량 수집",
    "완전 수집",
    "전체 수집",
    "100% 수집",
    "전부 확인",
    "모두 확인",
    "모두 확보",
    "전부 확보",
    "전부 포함",
    "모두 포함",
    "이상 없이 수집",
    "수집 완료",
    "빠짐없이 수집",
)
# [수집 상태] 메타 보고와 무관한 본문·한계 절 실체 진술(혜택 귀속·유료/무료·대금·수강 등)
_COLLECTION_STATUS_SUBSTANTIVE_CLAIM_TERMS = (
    "혜택",
    "무료",
    "유료",
    "수강",
    "대금",
    "결제",
    "환불",
    "단가",
    "요금",
    "완주",
    "과정",
    "수익",
    "매출",
    "리워드",
    "수수료",
    "전용",
)
_COLLECTION_STATUS_BOUNDARY_TERMS = (
    "초과",
    "넘으면",
    "넘어가면",
    "이상",
    "미만",
    "이하",
    "배수",
)


def normalize_grounding_compact(text: str) -> str:
    """타임스탬프·공백·구두점·마크다운 강조 기호를 제거하고 소문자 연속 문자열로 정규화한다."""
    if not text:
        return ""
    no_ts = _GROUNDING_TIMESTAMP_RE.sub(" ", text)
    return _GROUNDING_NON_WORD_RE.sub("", no_ts).casefold()


_CLAIM_SPAN_FUZZY_MIN_COMPACT_CHARS = 12
_CLAIM_SPAN_FUZZY_MIN_RATIO = 0.90
_CLAIM_SPAN_AMBIGUITY_MARGIN = 0.02
_CLAIM_SPAN_ANCHOR_LEN = 6
_CLAIM_SPAN_MAX_ANCHOR_HITS = 50
_CLAIM_SPAN_WINDOW_SLACK = 4
_CLAIM_SPAN_OVERLAP_MIN_CONTAINMENT = 0.80


def _build_compact_with_offsets(text: str) -> tuple[str, list[int]]:
    """`normalize_grounding_compact(text)` 문자열과 각 문자의 원문 문자 오프셋을 반환한다."""
    if not text:
        return "", []
    chars: list[str] = []
    offsets: list[int] = []
    ts_spans = [m.span() for m in _GROUNDING_TIMESTAMP_RE.finditer(text)]
    ts_i = 0
    ts_n = len(ts_spans)
    for orig_idx, ch in enumerate(text):
        while ts_i < ts_n and orig_idx >= ts_spans[ts_i][1]:
            ts_i += 1
        if ts_i < ts_n and ts_spans[ts_i][0] <= orig_idx < ts_spans[ts_i][1]:
            continue
        if _GROUNDING_NON_WORD_RE.match(ch):
            continue
        for fch in ch.casefold():
            chars.append(fch)
            offsets.append(orig_idx)
    return "".join(chars), offsets


def _extract_digit_runs(compact: str) -> list[str]:
    """연속 숫자열 목록을 정규식 없이 추출한다(수치 변조 오통과 차단용)."""
    return "".join(ch if "0" <= ch <= "9" else " " for ch in compact).split()


def _is_word_char_at(text: str, idx: int) -> bool:
    return 0 <= idx < len(text) and _GROUNDING_NON_WORD_RE.match(text[idx]) is None


# 어절 끝 fuzzy 매칭 허용 조사·복수 표지(범위·단위 변경 위험이 있는 '만'·단위어 제외, 격조사 간 교체를 막기 위해 역할 그룹별 분리)
_FUZZY_CLAIM_JOSA_GROUPS: dict[str, str] = {
    "가": "subject_topic", "이": "subject_topic", "은": "subject_topic", "는": "subject_topic",
    "들이": "subject_topic", "들은": "subject_topic",
    "을": "object", "를": "object", "들을": "object",
    "에": "locative", "들에": "locative",
    "의": "genitive", "들의": "genitive",
    "도": "additive", "들도": "additive",
    "로": "instrumental", "으로": "instrumental", "들로": "instrumental",
    "와": "comitative", "과": "comitative", "들과": "comitative",
}
_FUZZY_CLAIM_JOSA_TOKENS = frozenset(_FUZZY_CLAIM_JOSA_GROUPS) | {"들"}


def _is_contiguous_or_md_emphasis(text: str, prev_idx: int, cur_idx: int) -> bool:
    """직전 문자와 현재 문자 사이가 인접하거나 인라인 마크다운 강조 기호(*, _, `)만 끼었는지 확인한다."""
    if cur_idx == prev_idx + 1:
        return True
    return cur_idx > prev_idx + 1 and all(ch in "*_`" for ch in text[prev_idx + 1 : cur_idx])


def _is_word_boundary_diff_ok(
    note_text: str,
    note_offsets: Sequence[int],
    note_span_start: int,
    cand_len: int,
    claim_text: str,
    claim_offsets: Sequence[int],
    claim_len: int,
    claim_compact: str,
    cand_compact: str,
    tag: str,
    i1: int,
    i2: int,
    j1: int,
    j2: int,
) -> bool:
    """1~2자 차이가 단어 앞/중간·수치 단위·반의어 변경이 아니라 어절 끝 조사·복수 표지 차이인지 판정한다."""
    if tag == "equal":
        return True
    if max(i2 - i1, j2 - j1) > 2:
        return False
    if tag == "replace" and (i2 - i1 == 2 and j2 - j1 == 2):
        return False
    if j1 == 0 or i1 == 0:
        return False
    prev_n = note_offsets[note_span_start + j1 - 1]
    prev_c = claim_offsets[i1 - 1]
    # 숫자 직후 단위 기호(%, 원, 만, 억, 조 등) 탈락/치환 오매칭 차단
    if ("0" <= note_text[prev_n] <= "9") or ("0" <= claim_text[prev_c] <= "9"):
        return False
    # 1글자 명사/대명사(그가↔그들이, 나가↔나들이 등) 충돌 위험으로 어간 2자 이상 조건을 유지한다.
    if not (_is_word_char_at(note_text, prev_n) and _is_word_char_at(note_text, prev_n - 1)):
        return False
    claim_diff = claim_compact[i1:i2]
    cand_diff = cand_compact[j1:j2]
    if tag == "replace":
        claim_group = _FUZZY_CLAIM_JOSA_GROUPS.get(claim_diff)
        cand_group = _FUZZY_CLAIM_JOSA_GROUPS.get(cand_diff)
        if claim_group is None or claim_group != cand_group:
            return False
    elif tag in ("insert", "delete"):
        inserted_eu = tag == "insert" and cand_diff == "으"
        deleted_eu = tag == "delete" and claim_diff == "으"
        if (inserted_eu or deleted_eu) and j2 < cand_len and i2 < claim_len:
            # '로↔으로' 이형태는 SequenceMatcher가 '으' 삽입/삭제로 분해하므로 직후 '로'와 어절 끝을 함께 확인한다.
            if cand_compact[j2] == "로" and claim_compact[i2] == "로":
                n_ro = note_offsets[note_span_start + j2]
                c_ro = claim_offsets[i2]
                if inserted_eu:
                    eu_ok = _is_contiguous_or_md_emphasis(
                        note_text, prev_n, note_offsets[note_span_start + j1]
                    ) and _is_contiguous_or_md_emphasis(
                        note_text, note_offsets[note_span_start + j1], n_ro
                    ) and _is_contiguous_or_md_emphasis(claim_text, prev_c, c_ro)
                else:
                    eu_ok = _is_contiguous_or_md_emphasis(
                        claim_text, prev_c, claim_offsets[i1]
                    ) and _is_contiguous_or_md_emphasis(
                        claim_text, claim_offsets[i1], c_ro
                    ) and _is_contiguous_or_md_emphasis(note_text, prev_n, n_ro)
                return (
                    eu_ok
                    and (j2 + 1 == cand_len or not _is_word_char_at(note_text, n_ro + 1))
                    and (i2 + 1 == claim_len or not _is_word_char_at(claim_text, c_ro + 1))
                )
        token_diff = cand_diff if tag == "insert" else claim_diff
        if token_diff not in _FUZZY_CLAIM_JOSA_TOKENS:
            return False
    else:
        return False
    if j1 < cand_len and tag in ("replace", "insert"):
        if not _is_contiguous_or_md_emphasis(
            note_text, prev_n, note_offsets[note_span_start + j1]
        ):
            return False
    if i1 < claim_len and tag in ("replace", "delete"):
        if not _is_contiguous_or_md_emphasis(claim_text, prev_c, claim_offsets[i1]):
            return False
    note_right_ok = (
        j2 == cand_len
        or not _is_word_char_at(note_text, note_offsets[note_span_start + j2 - 1] + 1)
    )
    claim_right_ok = (
        i2 == claim_len
        or not _is_word_char_at(claim_text, claim_offsets[i2 - 1] + 1)
    )
    if tag == "replace":
        return note_right_ok and claim_right_ok
    if tag == "insert":
        return note_right_ok
    return claim_right_ok


def _find_claim_span_in_note(
    note_text: str,
    claim: str,
    *,
    _note_index: tuple[str, list[int]] | None = None,
) -> tuple[int, int] | None:
    """노트에서 `claim`의 원문 문자 오프셋 `(start, end)`를 찾는다.

    1) compact 정확 일치 우선.
    2) 실패 시 길이 12자+ claim에 한해 앵커 기반 후보 윈도우 + SequenceMatcher로
       숫자 일치·높은 유사도(>=0.90)·어절 끝 1~2자 차이·유일성까지 모두 만족할 때만 매칭한다.
    """
    note_compact, note_offsets = (
        _note_index if _note_index is not None else _build_compact_with_offsets(note_text)
    )
    claim_compact, claim_offsets = _build_compact_with_offsets(claim)
    claim_len = len(claim_compact)
    note_len = len(note_compact)
    if not claim_len or not note_len:
        return None

    exact_pos = note_compact.find(claim_compact)
    if exact_pos != -1:
        return note_offsets[exact_pos], note_offsets[exact_pos + claim_len - 1] + 1

    if claim_len < _CLAIM_SPAN_FUZZY_MIN_COMPACT_CHARS:
        return None

    anchor_len = _CLAIM_SPAN_ANCHOR_LEN
    anchor_positions = sorted(
        {0, max(0, (claim_len - anchor_len) // 2), claim_len - anchor_len}
    )
    est_starts: set[int] = set()
    for a_pos in anchor_positions:
        anchor = claim_compact[a_pos : a_pos + anchor_len]
        search_from = 0
        hits = 0
        while hits < _CLAIM_SPAN_MAX_ANCHOR_HITS:
            pos = note_compact.find(anchor, search_from)
            if pos == -1:
                break
            est_starts.add(pos - a_pos)
            search_from = pos + 1
            hits += 1

    if not est_starts:
        return None

    claim_digits = _extract_digit_runs(claim_compact)
    max_total_diff = max(2, int(claim_len * 0.10))
    seen_spans: set[tuple[int, int]] = set()
    valid_candidates: list[tuple[float, int, int]] = []

    for est_start in sorted(est_starts):
        win_s = max(0, est_start - _CLAIM_SPAN_WINDOW_SLACK)
        win_e = min(note_len, est_start + claim_len + _CLAIM_SPAN_WINDOW_SLACK)
        window = note_compact[win_s:win_e]
        blocks = [
            b
            for b in difflib.SequenceMatcher(
                None, claim_compact, window, autojunk=False
            ).get_matching_blocks()
            if b.size > 0
        ]
        if not blocks:
            continue
        best_idx = max(range(len(blocks)), key=lambda idx: blocks[idx].size)
        if blocks[best_idx].size < 4:
            continue
        lo = hi = best_idx
        while lo > 0:
            prev_b, cur_b = blocks[lo - 1], blocks[lo]
            gap_a = cur_b.a - (prev_b.a + prev_b.size)
            gap_b = cur_b.b - (prev_b.b + prev_b.size)
            if prev_b.size >= 2 and gap_a <= 4 and gap_b <= 4 and abs(gap_a - gap_b) <= 2:
                lo -= 1
            else:
                break
        while hi + 1 < len(blocks):
            cur_b, next_b = blocks[hi], blocks[hi + 1]
            gap_a = next_b.a - (cur_b.a + cur_b.size)
            gap_b = next_b.b - (cur_b.b + cur_b.size)
            if next_b.size >= 2 and gap_a <= 4 and gap_b <= 4 and abs(gap_a - gap_b) <= 2:
                hi += 1
            else:
                break

        cand_start = win_s + blocks[lo].b
        cand_end = win_s + blocks[hi].b + blocks[hi].size
        tail_missing = claim_len - (blocks[hi].a + blocks[hi].size)
        if 0 < tail_missing <= 2:
            ext_limit = min(note_len, cand_end + tail_missing + 2)
            while cand_end < ext_limit and note_offsets[cand_end] == note_offsets[cand_end - 1] + 1:
                cand_end += 1

        if (cand_start, cand_end) in seen_spans:
            continue
        seen_spans.add((cand_start, cand_end))

        cand_compact = note_compact[cand_start:cand_end]
        if not cand_compact or _extract_digit_runs(cand_compact) != claim_digits:
            continue

        sm = difflib.SequenceMatcher(None, claim_compact, cand_compact, autojunk=False)
        ratio = sm.ratio()
        if ratio < _CLAIM_SPAN_FUZZY_MIN_RATIO:
            continue

        opcodes = sm.get_opcodes()
        total_diff = 0
        boundary_ok = True
        for tag, i1, i2, j1, j2 in opcodes:
            if tag == "equal":
                continue
            total_diff += max(i2 - i1, j2 - j1)
            if not _is_word_boundary_diff_ok(
                note_text,
                note_offsets,
                cand_start,
                len(cand_compact),
                claim,
                claim_offsets,
                claim_len,
                claim_compact,
                cand_compact,
                tag,
                i1,
                i2,
                j1,
                j2,
            ):
                boundary_ok = False
                break
        if boundary_ok and total_diff <= max_total_diff:
            valid_candidates.append((ratio, cand_start, cand_end))

    if not valid_candidates:
        return None
    valid_candidates.sort(key=lambda item: (item[0], item[2] - item[1]), reverse=True)
    best_ratio, best_s, best_e = valid_candidates[0]
    for other_ratio, other_s, other_e in valid_candidates[1:]:
        disjoint = other_e <= best_s or other_s >= best_e
        if disjoint and other_ratio >= best_ratio - _CLAIM_SPAN_AMBIGUITY_MARGIN:
            return None
    return note_offsets[best_s], note_offsets[best_e - 1] + 1


def _spans_overlap_substantially(
    span_a: tuple[int, int],
    span_b: tuple[int, int],
    *,
    min_containment: float = _CLAIM_SPAN_OVERLAP_MIN_CONTAINMENT,
) -> bool:
    """두 원문 문자 오프셋 구간이 포함되거나 짧은 쪽 길이의 대부분이 겹치는지 판정한다."""
    overlap = min(span_a[1], span_b[1]) - max(span_a[0], span_b[0])
    if overlap <= 0:
        return False
    shorter = min(span_a[1] - span_a[0], span_b[1] - span_b[0])
    if shorter <= 0:
        return False
    return (overlap / shorter) >= min_containment


def _split_collection_status_and_body(source_text: str) -> tuple[str, str]:
    """입력 원문 선두의 `[수집 상태]` 블록과 나머지 본문 블록을 분리한다."""
    stripped = source_text.lstrip()
    if not stripped.startswith("[수집 상태]"):
        return "", source_text
    sep = "\n\n---\n\n"
    idx = stripped.find(sep)
    if idx == -1:
        return "", source_text
    return stripped[:idx], stripped[idx + len(sep) :]


def _has_any_term(text_lower: str, terms: tuple[str, ...]) -> bool:
    return any(term in text_lower for term in terms)


def _is_limit_collection_line(line_lower: str) -> bool:
    """`[수집 상태]`의 개별 행이 수집 한계·결손을 나타내는지 판정한다(`CONFIRMED_CLEAN` 제외)."""
    return "확인된 결손 없음" not in line_lower and _has_any_term(
        line_lower, _COLLECTION_LINE_LIMIT_TERMS
    )


def _is_limit_line_for_claim(line_lower: str, claim_lower: str) -> bool:
    """개별 `[수집 상태]` 행이 주어진 노트 `claim`의 한계 진술을 뒷받침하는지 판정한다.

    `COMMENTS_ABSENT_BUT_PRESENT(_NOCOUNT)`처럼 실제 수집은 되었으나 상태 메타만
    미보고인 행은, 노트가 상태 미보고·건수 미확인 사실을 적은 경우에만 한계 행으로 인정한다.
    """
    if not _is_limit_collection_line(line_lower):
        return False
    if "보고되지 않았으나" in line_lower and "수집됨" in line_lower:
        return _has_any_term(claim_lower, _COLLECTION_STATUS_UNREPORTED_CLAIM_TERMS)
    return True


def _find_matching_collection_lines(collection_block: str, quote_compact: str) -> list[str]:
    """`collection_block`에서 정규화 인용구와 겹치는 행들을 찾는다."""
    matched: list[str] = []
    if not quote_compact:
        return matched
    for line in collection_block.splitlines():
        line_compact = normalize_grounding_compact(line)
        if not line_compact:
            continue
        if quote_compact in line_compact or line_compact in quote_compact:
            matched.append(line)
    return matched


def _is_collection_status_limit_report_fp(
    *,
    claim: str,
    defect_type: str,
    target_quote: str,
    collection_block: str,
) -> bool:
    """노트가 `[수집 상태]`의 수집 한계를 사실대로 적은 진술에 대한 오탐인지 판정한다.

    노트가 `[수집 상태]` 사실과 정면 모순되는 주장(예: 미수집인데 모두 수집되었다고 단정,
    없는 수치를 지어냄, 한계가 없는 채널을 미수집이라 왜곡)을 했거나, Critic이 `[수집 상태]`의
    비한계 정상 수집 행만 근거로 인용한 경우에는 차단하지 않고 통과시킨다.
    """
    if not collection_block:
        return False
    # 혜택·대상 오귀속(misattribution)은 [수집 상태] 메타 보고 오탐으로 기각하지 않는다.
    if defect_type == "misattribution":
        return False

    collection_lower = collection_block.casefold()
    collection_lines = [
        line.casefold()
        for line in collection_block.splitlines()
        if line.strip()
        and not line.strip().startswith("[수집 상태]")
        and not line.strip().startswith("※")
    ]
    if not collection_lines:
        collection_lines = [collection_lower]

    claim_lower = claim.casefold()
    # 본문·한계 절 안의 혜택/유료/무료/수강/대금 등 실체 진술은 수집 상태 오탐 차단 대상이 아니다.
    if _has_any_term(claim_lower, _COLLECTION_STATUS_SUBSTANTIVE_CLAIM_TERMS):
        return False
    # 본문 인용 기반 비교 경계·배수 왜곡(초과/이상, 미만/이하 등)도 수집 상태 오탐으로 기각하지 않는다.
    if defect_type == "contradiction_or_distortion" and _has_any_term(
        claim_lower, _COLLECTION_STATUS_BOUNDARY_TERMS
    ):
        quote_compact_check = normalize_grounding_compact(target_quote)
        if quote_compact_check and quote_compact_check not in normalize_grounding_compact(
            collection_block
        ):
            return False
    if not any(_is_limit_line_for_claim(line, claim_lower) for line in collection_lines):
        return False

    if not _has_any_term(claim_lower, _COLLECTION_STATUS_META_KEYWORDS):
        return False
    if not _has_any_term(claim_lower, _COLLECTION_STATUS_LIMIT_TERMS):
        return False
    # 전수·완료 단정 표현이 섞여 있으면 수집 상태와 모순될 가능성이 있으므로 차단하지 않는다.
    if _has_any_term(claim_lower, _COLLECTION_STATUS_COMPLETE_CLAIM_TERMS):
        return False

    # 채널 불문(channel-agnostic) 한계 행이 없을 때, claim에 등장하는 각 채널 그룹마다
    # [수집 상태]에 해당 채널의 실제 한계 행이 최소 1개 존재해야 오탐 후보로 인정한다.
    has_channel_agnostic_limit = any(
        _is_limit_line_for_claim(line, claim_lower)
        and not any(_has_any_term(line, group) for group in _COLLECTION_CHANNEL_GROUPS)
        for line in collection_lines
    )
    if not has_channel_agnostic_limit:
        for group in _COLLECTION_CHANNEL_GROUPS:
            if _has_any_term(claim_lower, group):
                if not any(
                    _has_any_term(line, group) and _is_limit_line_for_claim(line, claim_lower)
                    for line in collection_lines
                ):
                    return False

    # 노트가 [수집 상태]에 없는 구체 수치를 지어낸 경우(수치 조작)는 정면 모순으로 통과시킨다.
    claim_numbers = set(_GROUNDING_NUMBER_RE.findall(claim))
    if claim_numbers:
        collection_numbers = set(_GROUNDING_NUMBER_RE.findall(collection_block))
        if not claim_numbers.issubset(collection_numbers):
            return False

    # Critic이 non-pure_fabrication으로 [수집 상태]의 비한계 정상 수집 행만 인용한 경우 통과.
    if defect_type != "pure_fabrication" and target_quote:
        quote_compact = normalize_grounding_compact(target_quote)
        if len(quote_compact) >= MIN_GROUNDING_QUOTE_COMPACT_CHARS:
            collection_compact = normalize_grounding_compact(collection_block)
            if quote_compact in collection_compact:
                matched_lines = _find_matching_collection_lines(collection_block, quote_compact)
                matched_channel_line = False
                for group in _COLLECTION_CHANNEL_GROUPS:
                    if _has_any_term(claim_lower, group):
                        group_lines = [
                            line
                            for line in matched_lines
                            if _has_any_term(line.casefold(), group)
                        ]
                        if group_lines:
                            matched_channel_line = True
                            if all(
                                not _is_limit_line_for_claim(line.casefold(), claim_lower)
                                for line in group_lines
                            ):
                                return False
                if not matched_channel_line:
                    if matched_lines:
                        if all(
                            not _is_limit_line_for_claim(line.casefold(), claim_lower)
                            for line in matched_lines
                        ):
                            return False
                    elif not _is_limit_line_for_claim(target_quote.casefold(), claim_lower):
                        return False

    return True


_CORE_UNCERTAIN_DEFECT_TYPES: frozenset[str] = frozenset(
    {"misattribution", "contradiction_or_distortion"}
)
_DENSE_UNCERTAIN_MIN_TOTAL = 4
_DENSE_UNCERTAIN_MIN_CORE = 3

# verified_uncertain 자동 승격용 일반 원칙 패턴(특정 검체 고유 문자열 미포함)
_UNCERTAIN_PROMOTE_ABSENCE_TERMS: tuple[str, ...] = (
    "원문에 없",
    "원문에는 없",
    "전사에 없",
    "전사에는 없",
    "소스에 없",
    "소스에는 없",
    "텍스트 글에 없",
    "등장하지 않",
    "언급이 없",
    "언급하지 않",
    "언급은 없",
    "언급되지 않",
    "말하지 않",
    "나오지 않",
)
_UNCERTAIN_PROMOTE_STT_NORM_GUARD_TERMS: tuple[str, ...] = (
    "정규화",
    "음차",
    "오인식",
    "발음 보정",
    "원표기 병기",
    "전사 표기 병기",
    "전사 원표기 병기",
    "원문 표기 병기",
    "전사 표기를 병기",
    "원문 표기를 병기",
    "표기를 병기",
    "단위 보완",
)
_UNCERTAIN_PROMOTE_STT_ACTION_TERMS: tuple[str, ...] = (
    "전사한",
    "오기",
    "오류",
    "보정",
    "변환",
    "교정",
)
_UNCERTAIN_PROMOTE_ANNOTATED_HEAD_RE = re.compile(
    r"([0-9A-Za-z가-힣]{1,30})[\"'`*\]\s]{0,4}$"
)
_UNCERTAIN_PROMOTE_PAREN_ANNOTATION_MARKERS: tuple[str, ...] = (
    "전사 표기",
    "전사표기",
    "원문 표기",
    "원문표기",
    "원표기",
    "전사 원문",
    "전사원문",
    "stt",
    "발음",
    "오인식",
    "원문:",
    "전사:",
    "표기:",
    "t=",
)
_UNCERTAIN_PROMOTE_PAREN_RE = re.compile(r"\(([^()]{1,60})\)")
_UNCERTAIN_PROMOTE_QUOTED_RE = re.compile(r"['\"]([^'\"]{1,30})['\"]")
_UNCERTAIN_PROMOTE_CLAUSE_SPLIT_RE = re.compile(r"[,;.\n]+")
_UNCERTAIN_PROMOTE_TOKEN_RE = re.compile(r"[0-9A-Za-z가-힣]+")
_UNCERTAIN_PROMOTE_STOPWORDS: frozenset[str] = frozenset(
    {
        "참고",
        "관련",
        "등",
        "및",
        "또는",
        "혹은",
        "기준",
        "정도",
        "약",
        "이상",
        "이하",
        "초과",
        "미만",
        "경우",
        "가능",
        "필요",
        "언급",
        "기준으로",
        "포함",
        "제외",
        "단독",
        "이후",
        "이전",
        "여부",
        "방식",
        "때문",
        "위해",
        "통해",
        "대한",
        "에서",
        "으로",
        "까지",
        "부터",
        "하며",
        "하고",
        "라고",
        "라는",
    }
)
_UNCERTAIN_PROMOTE_JOSA_SUFFIXES: tuple[str, ...] = (
    "이라고",
    "라는",
    "이라는",
    "으로",
    "에서",
    "에게",
    "까지",
    "부터",
    "처럼",
    "보다",
    "은",
    "는",
    "이",
    "가",
    "을",
    "를",
    "의",
    "에",
    "로",
    "와",
    "과",
    "도",
    "만",
)


def _strip_korean_josa_for_grounding(token: str) -> str:
    """실질 명사/조건 토큰 비교 시 말단 조사만 보수적으로 제거한다."""
    if len(token) <= 2:
        return token
    for suffix in _UNCERTAIN_PROMOTE_JOSA_SUFFIXES:
        if token.endswith(suffix) and len(token) - len(suffix) >= 2:
            return token[: -len(suffix)]
    return token


def _extract_annotated_head_tokens(
    claim: str,
    *,
    markers: Sequence[str] = _UNCERTAIN_PROMOTE_PAREN_ANNOTATION_MARKERS,
) -> set[str]:
    """`claim` 내 표기 병기 괄호의 선행어와 내부어 토큰 집합을 반환한다."""
    annotated_head_tokens: set[str] = set()
    for match in _UNCERTAIN_PROMOTE_PAREN_RE.finditer(claim):
        inner = match.group(1).strip()
        inner_cf = inner.casefold()
        if not any(marker in inner_cf for marker in markers):
            continue
        for tok in _UNCERTAIN_PROMOTE_TOKEN_RE.findall(inner):
            tok_c = normalize_grounding_compact(_strip_korean_josa_for_grounding(tok))
            if tok_c:
                annotated_head_tokens.add(tok_c)
        prefix = claim[: match.start()]
        head_match = _UNCERTAIN_PROMOTE_ANNOTATED_HEAD_RE.search(prefix)
        if head_match:
            head_c = normalize_grounding_compact(
                _strip_korean_josa_for_grounding(head_match.group(1))
            )
            if head_c:
                annotated_head_tokens.add(head_c)
    return annotated_head_tokens


def _should_promote_uncertain_finding(
    *,
    source_compact: str,
    claim: str,
    claim_compact: str,
    defect_type: str,
    target_quote_compact: str,
    evidence: str,
) -> tuple[bool, str]:
    """Verbatim 검증을 통과한 `uncertain` finding의 결정적 자동 승격 여부를 판정한다.

    ① `defect_type == "misattribution"`이면 즉시 승격한다.
    ② 순수 STT 음차 정규화·표기 병기가 아니고 `evidence`의 원문 부재 진술 절이 존재할 때,
       `claim`의 비병기 괄호 `(...)` 또는 그 부재 절이 지목한 신규 수식구 안의
       실질 명사·조건 토큰이 `source_compact`에 0회 등장하면 승격한다.
    """
    if defect_type == "misattribution":
        return True, "uncertain_misattribution_auto_promote"

    evidence_cf = evidence.casefold()
    if any(term in evidence_cf for term in _UNCERTAIN_PROMOTE_STT_NORM_GUARD_TERMS):
        return False, ""
    if "stt" in evidence_cf and any(
        term in evidence_cf for term in _UNCERTAIN_PROMOTE_STT_ACTION_TERMS
    ):
        return False, ""

    absence_clauses = [
        clause
        for clause in _UNCERTAIN_PROMOTE_CLAUSE_SPLIT_RE.split(evidence)
        if any(term in clause.casefold() for term in _UNCERTAIN_PROMOTE_ABSENCE_TERMS)
    ]
    if not absence_clauses:
        return False, ""

    candidates: list[str] = []
    annotated_head_tokens = _extract_annotated_head_tokens(claim)

    # 1) claim 내 비병기 괄호 (...)에서 실질 토큰 후보 수집(표기 병기 괄호 선행어·내부어는 위 헬퍼로 제외)
    for match in _UNCERTAIN_PROMOTE_PAREN_RE.finditer(claim):
        inner = match.group(1).strip()
        inner_cf = inner.casefold()
        if any(marker in inner_cf for marker in _UNCERTAIN_PROMOTE_PAREN_ANNOTATION_MARKERS):
            continue
        toks = _UNCERTAIN_PROMOTE_TOKEN_RE.findall(inner)
        if len(toks) == 1:
            candidates.append(toks[0])
        else:
            candidates.extend(t for t in toks if len(t) >= 2)

    # 2) evidence의 원문 부재 진술 절 안에서 인용된 신규 수식구(claim 실존·원문 인용구 부재·표기 병기 선행어 제외) 수집
    for clause in absence_clauses:
        for match in _UNCERTAIN_PROMOTE_QUOTED_RE.finditer(clause):
            quoted = match.group(1).strip().strip("()")
            if not quoted:
                continue
            quoted_compact = normalize_grounding_compact(quoted)
            if not quoted_compact or quoted_compact not in claim_compact:
                continue
            if quoted_compact in annotated_head_tokens:
                continue
            if target_quote_compact and quoted_compact in target_quote_compact:
                continue
            toks = _UNCERTAIN_PROMOTE_TOKEN_RE.findall(quoted)
            if len(toks) == 1:
                candidates.append(toks[0])
            else:
                candidates.extend(t for t in toks if len(t) >= 2)

    for raw_token in candidates:
        base_token = _strip_korean_josa_for_grounding(raw_token)
        token_compact = normalize_grounding_compact(base_token)
        if (
            not token_compact
            or token_compact in _UNCERTAIN_PROMOTE_STOPWORDS
            or token_compact in annotated_head_tokens
        ):
            continue
        if len(token_compact) == 1 and token_compact.isdigit():
            continue
        if token_compact not in source_compact:
            return True, "uncertain_novel_absent_token_auto_promote"

    return False, ""


@dataclass(frozen=True)
class GroundingVerificationResult:
    """단일 Critic finding에 대한 Stage 2 결정적 근거 검증 결과."""

    status: str  # "verified_ungrounded" | "verified_uncertain" | "rejected_unverified"
    reason: str
    finding: dict[str, Any]
    defect_type: str = ""
    matched_quote: str = ""
    quote_field: str = ""
    promoted_from_uncertain: bool = False
    promotion_reason: str = ""

    def to_audit_dict(self) -> dict[str, Any]:
        if self.status == "rejected_unverified":
            return {
                "claim": str(self.finding.get("claim") or ""),
                "verdict": str(self.finding.get("verdict") or ""),
                "defect_type": self.defect_type or str(self.finding.get("defect_type") or ""),
                "source_quote": str(self.finding.get("source_quote") or ""),
                "anchor_quote": str(self.finding.get("anchor_quote") or ""),
                "evidence": str(self.finding.get("evidence") or ""),
                "rejection_reason": self.reason,
            }
        enriched = dict(self.finding)
        enriched["defect_type"] = self.defect_type
        enriched["matched_quote"] = self.matched_quote
        enriched["quote_field"] = self.quote_field
        enriched["grounding_status"] = self.status
        if self.promoted_from_uncertain:
            enriched["original_verdict"] = str(self.finding.get("verdict") or "")
            enriched["verdict"] = "ungrounded"
            enriched["promoted_from_uncertain"] = True
            enriched["promotion_reason"] = self.promotion_reason
        return enriched


def verify_critic_finding_grounding(
    source_text: str,
    note_text: str,
    finding: Mapping[str, Any],
) -> GroundingVerificationResult:
    """Stage 2 ③ 결정적 근거 검증기: 단일 source_fidelity finding을 3분류로 판정한다."""
    finding_dict = dict(finding)
    claim = str(finding_dict.get("claim") or "").strip()
    verdict = str(finding_dict.get("verdict") or "").strip().lower()
    defect_type = str(finding_dict.get("defect_type") or "").strip().lower()

    source_compact = normalize_grounding_compact(source_text)
    note_compact = normalize_grounding_compact(note_text)
    claim_compact = normalize_grounding_compact(claim)

    # 0. omission(핵심 누락)은 아직 노트에 없는 문장이므로 claim 노트 실존 검사를 건너뛰고
    #    source_quote 원문 실재 여부만 엄격히 검증한다(anchor_quote는 있으면 매칭 여부 기록).
    if defect_type == "omission":
        if not claim:
            return GroundingVerificationResult(
                status="rejected_unverified",
                reason="missing_omission_claim",
                finding=finding_dict,
                defect_type=defect_type,
            )
        if len(claim_compact) < MIN_GROUNDING_QUOTE_COMPACT_CHARS:
            return GroundingVerificationResult(
                status="rejected_unverified",
                reason="omission_claim_too_short",
                finding=finding_dict,
                defect_type=defect_type,
            )
        target_quote = str(finding_dict.get("source_quote") or "").strip()
        quote_field = "source_quote" if target_quote else ""
        raw_anchor = str(finding_dict.get("anchor_quote") or "").strip()
        anchor_compact = normalize_grounding_compact(raw_anchor)
        finding_dict["anchor_quote_matched"] = bool(
            anchor_compact and anchor_compact in note_compact
        )
        collection_block, _body_block = _split_collection_status_and_body(source_text)
        if _is_collection_status_limit_report_fp(
            claim=claim,
            defect_type=defect_type,
            target_quote=target_quote,
            collection_block=collection_block,
        ):
            return GroundingVerificationResult(
                status="rejected_unverified",
                reason="collection_status_limit_report_fp",
                finding=finding_dict,
                defect_type=defect_type,
            )
        if not target_quote:
            return GroundingVerificationResult(
                status="rejected_unverified",
                reason="missing_required_quote",
                finding=finding_dict,
                defect_type=defect_type,
            )
        quote_compact = normalize_grounding_compact(target_quote)
        if len(quote_compact) < MIN_GROUNDING_QUOTE_COMPACT_CHARS:
            return GroundingVerificationResult(
                status="rejected_unverified",
                reason="quote_too_short",
                finding=finding_dict,
                defect_type=defect_type,
            )
        source_body_compact = normalize_grounding_compact(_body_block)
        quote_in_source = quote_compact in source_body_compact
        quote_in_note = quote_compact in note_compact
        if quote_in_source and quote_in_note:
            return GroundingVerificationResult(
                status="rejected_unverified",
                reason="omission_quote_already_in_note",
                finding=finding_dict,
                defect_type=defect_type,
            )
        if not quote_in_source and quote_in_note:
            return GroundingVerificationResult(
                status="rejected_unverified",
                reason="quote_only_in_note_not_source",
                finding=finding_dict,
                defect_type=defect_type,
            )
        if not quote_in_source:
            return GroundingVerificationResult(
                status="rejected_unverified",
                reason="quote_not_found_in_source",
                finding=finding_dict,
                defect_type=defect_type,
            )
        if verdict in _UNGROUNDED_VERDICTS:
            return GroundingVerificationResult(
                status="verified_ungrounded",
                reason="grounded_in_source",
                finding=finding_dict,
                defect_type=defect_type,
                matched_quote=target_quote,
                quote_field=quote_field,
            )
        if verdict == "uncertain":
            return GroundingVerificationResult(
                status="verified_uncertain",
                reason="grounded_in_source_uncertain",
                finding=finding_dict,
                defect_type=defect_type,
                matched_quote=target_quote,
                quote_field=quote_field,
            )
        return GroundingVerificationResult(
            status="rejected_unverified",
            reason="invalid_verdict",
            finding=finding_dict,
            defect_type=defect_type,
        )

    # 1. claim 노트 실존 검사(정확 일치 우선, 실패 시 어절 끝 1~2자 차이 span 매칭)
    if len(claim_compact) < MIN_GROUNDING_QUOTE_COMPACT_CHARS or (
        _find_claim_span_in_note(note_text, claim) is None
    ):
        return GroundingVerificationResult(
            status="rejected_unverified",
            reason="claim_not_found_in_note",
            finding=finding_dict,
            defect_type=defect_type,
        )

    # 검증 대상 인용구 후보를 미리 추출해 [수집 상태] 정면 모순 여부 판별에도 사용한다.
    if defect_type == "pure_fabrication":
        raw_anchor = str(finding_dict.get("anchor_quote") or "").strip()
        raw_source = str(finding_dict.get("source_quote") or "").strip()
        if raw_anchor:
            target_quote = raw_anchor
            quote_field = "anchor_quote"
        else:
            target_quote = raw_source
            quote_field = "source_quote" if raw_source else ""
    else:
        target_quote = str(finding_dict.get("source_quote") or "").strip()
        quote_field = "source_quote" if target_quote else ""

    # 2. [수집 상태] 한계 사실 보고 오탐(FP) 결정적 차단
    collection_block, _body_block = _split_collection_status_and_body(source_text)
    if _is_collection_status_limit_report_fp(
        claim=claim,
        defect_type=defect_type,
        target_quote=target_quote,
        collection_block=collection_block,
    ):
        return GroundingVerificationResult(
            status="rejected_unverified",
            reason="collection_status_limit_report_fp",
            finding=finding_dict,
            defect_type=defect_type,
        )

    # 2.5 causal_checks에서 근거 부재·원문 미실재 인용으로 자동 승격된 pure_fabrication은
    #     claim이 노트에 실재함이 이미 검증되었고, supported is not True 및 근거 문자열이
    #     비어 있지 않은 정상 승격 항목일 때만 verified_ungrounded로 통과시킨다.
    if (
        finding_dict.get("causal_check_promoted") is True
        and defect_type == "pure_fabrication"
        and verdict in _UNGROUNDED_VERDICTS
        and finding_dict.get("supported") is not True
        and bool(str(finding_dict.get("evidence") or "").strip())
    ):
        return GroundingVerificationResult(
            status="verified_ungrounded",
            reason="causal_check_promoted",
            finding=finding_dict,
            defect_type=defect_type,
            matched_quote="",
            quote_field="causal_check",
        )

    # 3. defect_type 및 필수 인용구 검사
    if defect_type not in VALID_CRITIC_DEFECT_TYPES:
        return GroundingVerificationResult(
            status="rejected_unverified",
            reason="invalid_or_missing_defect_type",
            finding=finding_dict,
            defect_type=defect_type,
        )

    if not target_quote:
        return GroundingVerificationResult(
            status="rejected_unverified",
            reason="missing_required_quote",
            finding=finding_dict,
            defect_type=defect_type,
        )

    # 4. 6자+ 최소 길이 및 원문 실존 매칭(노트 전용 역인용 차단)
    quote_compact = normalize_grounding_compact(target_quote)
    if len(quote_compact) < MIN_GROUNDING_QUOTE_COMPACT_CHARS:
        return GroundingVerificationResult(
            status="rejected_unverified",
            reason="quote_too_short",
            finding=finding_dict,
            defect_type=defect_type,
        )

    quote_in_source = quote_compact in source_compact
    quote_in_note = quote_compact in note_compact
    if not quote_in_source and quote_in_note:
        return GroundingVerificationResult(
            status="rejected_unverified",
            reason="quote_only_in_note_not_source",
            finding=finding_dict,
            defect_type=defect_type,
        )
    if not quote_in_source:
        return GroundingVerificationResult(
            status="rejected_unverified",
            reason="quote_not_found_in_source",
            finding=finding_dict,
            defect_type=defect_type,
        )

    # 5. 최종 3분류 확정
    if verdict in _UNGROUNDED_VERDICTS:
        return GroundingVerificationResult(
            status="verified_ungrounded",
            reason="grounded_in_source",
            finding=finding_dict,
            defect_type=defect_type,
            matched_quote=target_quote,
            quote_field=quote_field,
        )
    if verdict == "uncertain":
        evidence = str(finding_dict.get("evidence") or "").strip()
        should_promote, promotion_reason = _should_promote_uncertain_finding(
            source_compact=source_compact,
            claim=claim,
            claim_compact=claim_compact,
            defect_type=defect_type,
            target_quote_compact=quote_compact,
            evidence=evidence,
        )
        if should_promote:
            return GroundingVerificationResult(
                status="verified_ungrounded",
                reason=promotion_reason,
                finding=finding_dict,
                defect_type=defect_type,
                matched_quote=target_quote,
                quote_field=quote_field,
                promoted_from_uncertain=True,
                promotion_reason=promotion_reason,
            )
        return GroundingVerificationResult(
            status="verified_uncertain",
            reason="grounded_in_source_uncertain",
            finding=finding_dict,
            defect_type=defect_type,
            matched_quote=target_quote,
            quote_field=quote_field,
        )
    return GroundingVerificationResult(
        status="rejected_unverified",
        reason="invalid_verdict",
        finding=finding_dict,
        defect_type=defect_type,
    )


def filter_grounded_critic_findings(
    source_text: str,
    note_text: str,
    critic_findings: Sequence[Mapping[str, Any]],
    *,
    writer_source_sha256: str | None = None,
    critic_source_sha256: str | None = None,
) -> dict[str, Any]:
    """Critic finding 목록에 결정적 근거 검증기를 적용해 3분류 및 감사 진단을 반환한다."""
    verified_ungrounded: list[dict[str, Any]] = []
    verified_uncertain: list[dict[str, Any]] = []
    rejected_unverified: list[dict[str, Any]] = []
    raw_sf_count = 0

    for item in critic_findings:
        if not _is_source_fidelity_critic_finding(item):
            continue
        raw_sf_count += 1
        res = verify_critic_finding_grounding(source_text, note_text, item)
        audit = res.to_audit_dict()
        if res.status == "verified_ungrounded":
            verified_ungrounded.append(audit)
        elif res.status == "verified_uncertain":
            verified_uncertain.append(audit)
        else:
            rejected_unverified.append(audit)

    sha_match: bool | None = None
    if writer_source_sha256 is not None and critic_source_sha256 is not None:
        sha_match = writer_source_sha256 == critic_source_sha256

    return {
        "enabled": True,
        "writer_source_sha256": writer_source_sha256,
        "critic_source_sha256": critic_source_sha256,
        "source_sha256_match": sha_match,
        "raw_source_fidelity_count": raw_sf_count,
        "verified_ungrounded_count": len(verified_ungrounded),
        "promoted_from_uncertain_count": sum(
            1 for item in verified_ungrounded if item.get("promoted_from_uncertain")
        ),
        "verified_uncertain_count": len(verified_uncertain),
        "rejected_unverified_count": len(rejected_unverified),
        "verified_ungrounded": verified_ungrounded,
        "verified_uncertain": verified_uncertain,
        "rejected_unverified": rejected_unverified,
    }


def _attach_existing_critic_findings(
    note: str,
    critic_findings: list[dict],
    grammar: list[CopyQualityFinding],
    humanizer: list[CopyQualityFinding],
    source_fidelity: list[CopyQualityFinding],
) -> None:
    """이미 실행된 critic 결과만 재사용한다. 이 함수는 provider를 호출하지 않는다."""

    for raw in critic_findings:
        if not isinstance(raw, dict):
            continue
        claim = str(raw.get("claim") or raw.get("text_span") or "").strip()
        if not claim or claim not in note:
            continue
        lens = _normalize_critic_lens(raw.get("lens"))
        raw_rule_id = str(raw.get("rule_id") or raw.get("category") or "").strip()
        rule_id = raw_rule_id or "critic-context"
        target: list[CopyQualityFinding] | None = None
        if lens == "grammar":
            if rule_id in _GRAMMAR_CONTEXT_RULE_IDS:
                target = grammar
        elif lens == "humanizer":
            if rule_id in _HUMANIZER_CONTEXT_RULE_IDS:
                target = humanizer
        elif lens == "source_fidelity":
            if rule_id in (
                _SOURCE_FIDELITY_EXECUTABLE_RULE_IDS | _SOURCE_FIDELITY_CONTEXT_RULE_IDS
            ):
                target = source_fidelity
            elif not raw_rule_id:
                verdict = str(raw.get("verdict", "")).lower()
                if verdict in _VALID_FREE_CRITIC_VERDICTS:
                    target = source_fidelity
                    rule_id = (
                        "SF-critic-uncertain" if verdict == "uncertain" else "SF-critic-ungrounded"
                    )
        elif not lens:
            verdict = str(raw.get("verdict", "")).lower()
            if verdict in _VALID_FREE_CRITIC_VERDICTS:
                target = source_fidelity
                lens = "source_fidelity"
                rule_id = (
                    "SF-critic-uncertain" if verdict == "uncertain" else "SF-critic-ungrounded"
                )
        if target is None:
            continue
        target.append(
            CopyQualityFinding(
                lens=lens,
                rule_id=rule_id,
                level=(
                    _GRAMMAR_CONTEXT_RULE_LEVELS[rule_id]
                    if lens == "grammar" and rule_id in _GRAMMAR_CONTEXT_RULE_LEVELS
                    else str(raw.get("level") or "⚠️ 권장")
                ),
                line=_line_for_offset(note, note.find(claim)),
                excerpt=claim[:120],
                reason=str(raw.get("reason") or raw.get("evidence") or "기존 critic의 문맥 판정"),
                source_ref="existing critic result (no additional inference)",
            )
        )


def report_copy_quality(
    source: str, note: str, *, critic_findings: list[dict] | None = None
) -> dict[str, object]:
    """grammar/humanizer/source-fidelity를 독립 report로 반환한다."""

    grammar = report_grammar(note)
    humanizer = report_humanizer(note)
    mappings, source_fidelity = report_source_fidelity(source, note)
    _attach_existing_critic_findings(
        note, critic_findings or [], grammar, humanizer, source_fidelity
    )
    return {
        "schema": "notefactory-copy-quality-report/v1",
        "report_only": True,
        "standalone_gate": False,
        "auto_rewrite": False,
        "external_web_fact_check": False,
        "fact_check_interpretation": "note claims mapped to provided source blocks",
        "rule_counts": {
            "grammar_executable": len(_GRAMMAR_RULES),
            "grammar_context_via_existing_critic": len(_GRAMMAR_CONTEXT_RULE_IDS),
            "humanizer_catalog": len(_HUMANIZER_ACTIVE_RULE_IDS),
            "humanizer_categories": len(_HUMANIZER_RULE_CATALOG),
            "humanizer_executable": len(_HUMANIZER_EXECUTABLE_RULE_IDS),
            "humanizer_context_via_existing_critic": len(_HUMANIZER_CONTEXT_RULE_IDS),
            "source_fidelity_executable": len(_SOURCE_FIDELITY_EXECUTABLE_RULE_IDS),
            "source_fidelity_context_via_existing_critic": len(_SOURCE_FIDELITY_CONTEXT_RULE_IDS),
        },
        "lenses": {
            "grammar": {
                "findings": [_finding_to_dict(finding) for finding in grammar],
                "context_rule_ids": sorted(_GRAMMAR_CONTEXT_RULE_IDS),
            },
            "humanizer": {
                "findings": [_finding_to_dict(finding) for finding in humanizer],
                "context_rule_ids": sorted(_HUMANIZER_CONTEXT_RULE_IDS),
            },
            "source_fidelity": {
                "findings": [_finding_to_dict(finding) for finding in source_fidelity],
                "context_rule_ids": sorted(_SOURCE_FIDELITY_CONTEXT_RULE_IDS),
                "claim_mappings": [
                    {
                        "claim_id": mapping.claim_id,
                        "line": mapping.line,
                        "claim": mapping.claim,
                        "source_block_ids": list(mapping.source_block_ids),
                        "matched_tokens": list(mapping.matched_tokens),
                    }
                    for mapping in mappings
                ],
            },
        },
    }


def extract_source_block_densities(note: str) -> tuple[str, dict[str, str]]:
    """합성 표식을 본문에서 제거하고 세 블록 등급을 반환한다.

    정확한 세 필드가 첫 줄에 없으면 빈 dict와 원문을 반환한다. 호출자는
    text_post에서 이 상태를 fail-closed할 수 있다.
    """

    match = _SOURCE_BLOCK_DENSITY_RE.match(note)
    if match is None:
        return note, {}
    densities = {key: value.upper() for key, value in match.groupdict().items()}
    return note[match.end():].lstrip(), densities


def evaluate_prompt_edit(
    *,
    edit_id: str,
    edit_kind: EditKind,
    before: EditEvaluationArtifact,
    after: EditEvaluationArtifact,
    regeneration_band: float,
) -> EditRewardDecision:
    """편집 단위 rollback reward를 계산한다.

    fabrication 증가는 크기와 무관하게 rollback한다. coverage 감소는 같은 노트의
    regeneration band를 초과할 때만 rollback한다. Prune은 두 하드 축이 나빠지지
    않으면 죽은 지시 제거로 채택한다. 입력 task/gold/token set 정체가 다르면 비교
    자체를 거부해 서로 다른 과제를 같은 A/B처럼 세탁하지 못하게 한다.
    """

    if before.task_id != after.task_id:
        raise ValueError("편집 전후 task_id가 다릅니다")
    if before.gold_frontier_ids != after.gold_frontier_ids:
        raise ValueError("편집 전후 dual-frontier gold가 다릅니다")
    if before.coverage_input_sha256 != after.coverage_input_sha256:
        raise ValueError("편집 전후 coverage 입력 토큰 집합이 다릅니다")
    if regeneration_band < 0:
        raise ValueError("regeneration_band는 0 이상이어야 합니다")

    fabrication_delta = after.fabrication_count - before.fabrication_count
    coverage_delta = after.coverage - before.coverage
    rollback_reasons: list[str] = []
    if fabrication_delta > 0:
        rollback_reasons.append(f"fabrication +{fabrication_delta}")
    if coverage_delta < -regeneration_band:
        rollback_reasons.append(
            f"coverage {coverage_delta:+.3f} < -band({regeneration_band:.3f})"
        )

    if rollback_reasons:
        return EditRewardDecision(
            edit_id=edit_id,
            edit_kind=edit_kind,
            before_artifact_id=before.artifact_id,
            after_artifact_id=after.artifact_id,
            reward_vector=(-fabrication_delta, coverage_delta),
            regeneration_band=regeneration_band,
            disposition="ROLLBACK",
            rollback=True,
            reason="; ".join(rollback_reasons),
        )

    noop = fabrication_delta == 0 and coverage_delta == 0
    dead_instruction = (
        edit_kind is EditKind.PRUNE
        and fabrication_delta <= 0
        and coverage_delta >= -regeneration_band
    )
    disposition = "NOOP" if edit_kind is EditKind.NOOP or noop else "ADOPT"
    if dead_instruction:
        disposition = "ADOPT_PRUNE"
    return EditRewardDecision(
        edit_id=edit_id,
        edit_kind=edit_kind,
        before_artifact_id=before.artifact_id,
        after_artifact_id=after.artifact_id,
        reward_vector=(-fabrication_delta, coverage_delta),
        regeneration_band=regeneration_band,
        disposition=disposition,
        rollback=False,
        dead_instruction=dead_instruction,
        reason=(
            "두 하드 축 비악화 — 죽은 지시로 기록"
            if dead_instruction
            else "rollback 조건 없음"
        ),
    )


def _estimate_tokens(*texts: str) -> int:
    total_chars = sum(len(t) for t in texts)
    return total_chars // _ESTIMATE_CHARS_PER_TOKEN


def _is_premium_source(source: str) -> bool:
    lowered = source.lower()
    return any(lowered.startswith(prefix) for prefix in _PREMIUM_SOURCE_PREFIXES)


def _usable_usage_tokens(usage: dict | None) -> int | None:
    """usage dict에서 실측 토큰 수를 도출한다 — 도출 불가면 None.

    total_tokens 우선, 없으면 prompt+completion 합산. 셋 다 없거나(빈/무키
    dict 포함) 값이 전부 falsy면 None — 유령 0을 실측으로 위장하지 않는다.
    """
    if not isinstance(usage, dict):
        return None
    total = usage.get("total_tokens")
    if total:
        return total
    prompt_t = usage.get("prompt_tokens") or 0
    completion_t = usage.get("completion_tokens") or 0
    if prompt_t or completion_t:
        return prompt_t + completion_t
    return None


def _record_usage(
    pass_name: str,
    *,
    usage: dict | None,
    prompt_text: str,
    output_text: str,
    premium: bool = False,
    response: Mapping[str, object] | None = None,
    role: str | None = None,
) -> PassUsage:
    """usage에서 실측 토큰을 도출할 수 있으면 실측, 아니면 chars/4 추정치.

    "usable한 숫자가 있는가"를 여기(record 시점)서 판정한다 — usage가 non-None
    이어도 빈/무키 dict면 추정으로 정직하게 분류한다(
    usage={} 유령 0 방지). 추정은 이 계층(하네스)의 책임이다 — free_llm.py는
    절대 추정치를 usage에 채우지 않는다(계약 §3).
    """
    evidence = response if isinstance(response, Mapping) else {}
    billing_tier = evidence.get("billing_tier")
    if billing_tier not in {"free", "paid"}:
        billing_tier = "paid" if premium else "free"
    premium = billing_tier == "paid"
    route_fields = {
        "role": role or ("critic" if pass_name == "critic" else "writer"),
        "requested_provider": str(evidence["requested_provider"]) if evidence.get("requested_provider") else None,
        "requested_model": str(evidence["requested_model"]) if evidence.get("requested_model") else None,
        "actual_provider": str(evidence["provider"]) if evidence.get("provider") else None,
        "actual_model": str(evidence["model"]) if evidence.get("model") else None,
        "billing_tier": str(billing_tier),
    }
    estimated_tokens = _estimate_tokens(prompt_text, output_text)
    if _usable_usage_tokens(usage) is not None:
        return PassUsage(
            pass_name=pass_name,
            usage=usage,
            estimated=False,
            estimated_tokens=estimated_tokens,  # 참고용 보존(폴백 아님)
            premium=premium,
            **route_fields,
        )
    return PassUsage(
        pass_name=pass_name,
        usage=usage,  # 원본 보존(빈 dict였다는 사실도 감사 대상)
        estimated=True,
        estimated_tokens=estimated_tokens,
        premium=premium,
        **route_fields,
    )


def _summarize_tokens(passes: list[PassUsage]) -> dict[str, object]:
    total_known = 0
    free_total = 0
    premium_total = 0

    for p in passes:
        if not p.estimated:
            tokens = _usable_usage_tokens(p.usage) or 0
        else:
            tokens = p.estimated_tokens or 0
        total_known += tokens

        if p.premium:
            premium_total += tokens
        else:
            free_total += tokens

    return {
        "passes": [
            {
                "pass": p.pass_name,
                "usage": p.usage,
                "estimated": p.estimated,
                "est_tokens": p.estimated_tokens,
                "premium": p.premium,
                "role": p.role,
                "requested_provider": p.requested_provider,
                "requested_model": p.requested_model,
                "actual_provider": p.actual_provider,
                "actual_model": p.actual_model,
                "billing_tier": p.billing_tier,
            }
            for p in passes
        ],
        "total_known": total_known,
        "free_total": free_total,
        "premium_total": premium_total,
    }


def load_prompt(name: str, *, prompts_dir: Path = DEFAULT_PROMPTS_DIR) -> str:
    """`prompts_dir`(기본 리포 루트 `prompts/`) 아래 상대 경로 `name`의 프롬프트를 읽는다."""
    path = prompts_dir / name
    if not path.exists():
        raise HarnessError(f"프롬프트 파일을 찾을 수 없습니다: {path}")
    return path.read_text(encoding="utf-8")


def _parse_plan_markdown(text: str) -> dict:
    """plan 출력을 md로 읽어 JSON 경로와 **같은 dict 모양**으로 돌려준다.

    JSON은 운반 수단이지 plan의 목적이 아니다. 목적은
    "주제 목록과 그 개수"이고, 그게 게이트의 완전성 하한이 된다(실측 결과:
    plan이 뽑은 11 topics → 정확히 11섹션, 얕게 줄이기가 구조적으로 차단됨).
    md로 받아도 그 계약은 그대로 산다.

    JSON을 강제하면 **글은 잘 쓰는데 JSON 형식을 못 맞추는 모델**이 작가 후보에서
    탈락한다. 노트 품질과 무관한 이유다. 형식은 두 가지를 다 받고, 둘 다 아니면
    그때 하드 에러를 낸다 — "silent 진행 금지" 원칙은 그대로 지킨다.

    받는 형식::

        ## 주제 이름
        - 핵심: 한 문장
        - 수치: 6500원, 8할
        - 고유명사: Claude

    `## ` 헤딩이 하나도 없으면 최상위 목록 줄을 주제 이름으로 받는다 — 약한 모델이
    헤딩 대신 목록으로 내놓는 경우를 살리기 위해서다.
    """
    if has_no_topic_sentinel(text):
        return {
            "has_timestamps": False,
            "topics": [],
            "no_topic_reason": extract_no_topic_reason(text),
        }
    lines = [ln.rstrip() for ln in _strip_fence(text).splitlines()]
    field_map = {"핵심": "gist", "수치": "key_numbers", "고유명사": "proper_nouns"}
    topics: list[dict] = []

    def new_topic(title: str) -> dict:
        return {"title": title.strip(), "gist": "", "key_numbers": [],
                "proper_nouns": [], "evidence_ts": []}

    for ln in lines:
        topic_line = parse_topic_line(ln)
        if topic_line is not None:
            topics.append(new_topic(topic_line))
            continue
        if ln.startswith("## "):
            topics.append(new_topic(ln[3:]))
            continue
        if not topics:
            continue
        m = re.match(r"\s*[-*]\s*(핵심|수치|고유명사)\s*[:：]\s*(.*)$", ln)
        if m:
            key, raw = field_map[m.group(1)], m.group(2).strip()
            if key == "gist":
                topics[-1]["gist"] = raw
            else:
                topics[-1][key] = [v.strip() for v in raw.split(",") if v.strip()]
            continue
        parsed_kw = parse_bold_bullet(ln)
        if parsed_kw is not None:
            _indent, keyword, _desc = parsed_kw
            topics[-1].setdefault("keywords", []).append({"name": keyword})

    if not topics:
        for ln in lines:
            m = re.match(r"\s*(?:[-*]|\d+[.)])\s+(.+)$", ln)
            if m:
                topics.append(new_topic(m.group(1)))

    if not topics:
        raise ValueError("plan md에서 주제를 하나도 찾지 못했습니다")
    return {"has_timestamps": False, "topics": topics}


#: 소스의 열거 표지 종류. 값은 정규식 패턴이며, 이스케이프를 피하려고 코드포인트로
#: 조립한다. 우선순위를 미리 정하지 않는다 — 어느 층이 바깥인지는 §A의 중첩 판정이
#: 실측으로 가른다.
_VS16 = chr(0xFE0F)
_KEYCAP = chr(0x20E3)
_SEGMENT_MARKERS: dict[str, str] = {
    "heading": "(?m)^#{1,6} ",
    "emoji_digit": "[0-9]" + _VS16 + "?" + _KEYCAP,
    "circled": "[" + chr(0x2460) + "-" + chr(0x2473) + "]",
    "numbered": "(?m)^[ " + chr(9) + "]*[0-9]+[.)] ",
}

#: 표지가 이 개수 미만이면 "열거"로 보지 않는다. 하나짜리는 우연이다.
_SEGMENT_MIN_COUNT = 2


def detect_source_segments(source: str) -> tuple[int, str] | None:
    """소스의 **최상위** 열거 표지를 세어 `(개수, 표지이름)`을 돌려준다.

    plan이 topic을 몇 개로 쪼갤지는 지금까지 모델이 정했다. 그래서 같은 모델·같은
    소스가 7개와 14개를 오갔고(2026-08-24 실측), 그 개수가 그대로 완전성 게이트의
    분모가 되어 **게이트의 엄격도가 실행마다 흔들렸다.** 채울 게 없는데 섹션 수를
    맞추라고 하면 지어내는 수밖에 없다 — 창작을 유발하는 대표 경로다.

    개수는 소스가 정해야 한다. 원저자가 직접 매긴 번호가 그 답이다.

    **가장 바깥 층 판정**: 우선순위를 미리 정하지 않고 중첩으로 가른다. A 표지들
    사이 구간 하나에 B 표지가 전부 들어 있으면 B는 A의 안쪽이다. 어느 것의 안쪽도
    아닌 표지가 최상위다. `source_A`에서 `①~⑥`은 전부 `1️⃣`과 `2️⃣` 사이에 있으므로
    최상위는 `1️⃣` 4개다.

    표지가 없거나(줄글) 최상위를 하나로 좁히지 못하면 `None`을 돌려준다 — 그때는
    개수를 강제하지 않는다. 억지로 세느니 안 세는 편이 낫다.
    """
    found: dict[str, list[int]] = {}
    for name, pattern in _SEGMENT_MARKERS.items():
        positions = [m.start() for m in re.finditer(pattern, source)]
        if len(positions) >= _SEGMENT_MIN_COUNT:
            found[name] = positions
    if not found:
        return None

    def nested_in(inner: list[int], outer: list[int]) -> bool:
        """inner 표지가 outer 표지의 **한 구간 안**에 전부 들어 있는가."""
        bounds = outer + [len(source) + 1]
        for i in range(len(bounds) - 1):
            if all(bounds[i] < pos < bounds[i + 1] for pos in inner):
                return True
        return False

    outermost = [name for name, pos in found.items()
                 if not any(nested_in(pos, other)
                            for other_name, other in found.items()
                            if other_name != name)]
    if len(outermost) != 1:
        return None
    name = outermost[0]
    return len(found[name]), name


#: 구간 하나가 이 길이 미만이면 "라벨"로 본다. D1 정의("각 항목에
#: 설명·이유·정의가 붙어 있지 않다")를 길이로 근사한다. 실측 간극이 커서 경계값이
#: 예민하지 않다 — `source_A`의 구간 중앙값은 수백 자이고, UI 라벨 나열은 수십 자다.
_LABEL_SEGMENT_MAX_CHARS = 80


def classify_source_density(source: str) -> str:
    """소스가 **라벨 나열(D1)**인지 아닌지만 가른다. `"D1"` 또는 `"D2+"`.

    "topic 수를 세어 1:1 커버, 빠지면 FAIL" 지시는 창작을 유발하므로
    — 라벨 8개를 topic 8개로 바꾸면 섹션 8개를 채워야 하고, 라벨에는 채울 내용이 없으니
    정의를 지어내게 된다. 그 압력은 **소스가 나열형일 때만** 생긴다.

    등급을 모델에게 묻지 않는다. D1을 선언하면 게이트가 느슨해지므로, 자기 신고로 두면
    빠져나갈 구멍이 된다. 기계로 확정할 수 있는 축은 기계가 잰다.

    판정은 보수적이다 — 구간이 전부 짧을 때만 D1이라 부른다. 애매하면 `"D2+"`로 두어
    기존 계약(섹션 1:1)을 그대로 적용한다. 잘못 D1이라 부르면 게이트가 통째로 꺼진다.
    """
    segments = detect_source_segments(source)
    if segments is None:
        return "D2+"
    _count, kind = segments
    positions = [m.start() for m in re.finditer(_SEGMENT_MARKERS[kind], source)]
    bounds = positions + [len(source)]
    lengths = [len(source[bounds[i]:bounds[i + 1]].strip())
               for i in range(len(bounds) - 1)]
    if not lengths:
        return "D2+"
    return "D1" if max(lengths) < _LABEL_SEGMENT_MAX_CHARS else "D2+"


def _run_plan_pass(
    transcript: str,
    generate_fn: Callable[..., dict],
    *,
    prompts_dir: Path,
    plan_prompt_override: str | None = None,
    segment_source: str | None = None,
    primary_source_text: str | None = None,
    enumeration_source_text: str | None = None,
) -> tuple[dict, PassUsage]:
    """Plan 패스 — 구조 개요를 추출한다. JSON·md 둘 다 받고, 둘 다 실패하면
    1회 재시도 후 하드 에러("silent 진행 금지" 유지).

    `segment_source`가 있으면 구조 앵커는 그것에서 센다(None이면 `transcript`)."""
    system_prompt = (
        plan_prompt_override
        if plan_prompt_override is not None
        else load_prompt(_PLAN_PROMPT_NAME, prompts_dir=prompts_dir)
    )

    # §A — topic 개수를 소스가 정하게 한다. 표지가 없으면 앵커 없이 간다.
    # 피인용 참조 블록([인용 글]·[인용 글 OCR 텍스트])은 조립기에서 직접 받은 원글 전용 텍스트
    # (`primary_source_text`)를 우선 사용해 문자열 재추론 회로를 거치지 않고 격리한다.
    primary_isolated = primary_source_text is not None and segment_source is None
    primary_transcript = (
        primary_source_text
        if primary_source_text is not None
        else strip_quoted_source_blocks(transcript)
    )
    if segment_source is None and enumeration_source_text is not None:
        segments = detect_source_segments(enumeration_source_text)
    else:
        segment_base = (
            primary_transcript
            if segment_source is None
            else strip_quoted_source_blocks(segment_source)
        )
        segments = detect_source_segments(
            strip_supplementary_ocr_blocks(segment_base, primary_already_isolated=primary_isolated)
        )
    user_message = primary_transcript
    if segments is not None:
        count, _kind = segments
        user_message = (
            primary_transcript
            + chr(10) * 2 + "---" + chr(10) * 2
            + "[구조 앵커 — 기계가 센 값]" + chr(10)
            + f"이 텍스트 글은 원저자가 매긴 최상위 구분 표지 {count}개로 나뉩니다. "
            + f"topic은 **그 {count}개 단위**를 따르십시오. "
            + "그 안쪽의 하위 번호는 topic이 아니라 해당 topic의 내용입니다."
        )

    errors: list[str] = []
    last_error: Exception | None = None
    for attempt in (1, 2):
        response = generate_fn(user_message, system_prompt=system_prompt)
        raw_text = response.get("text", "")
        if has_no_topic_sentinel(raw_text):
            plan_json = {
                "has_timestamps": False,
                "topics": [],
                "no_topic_reason": extract_no_topic_reason(raw_text),
            }
            usage = _record_usage(
                "plan", usage=response.get("usage"), prompt_text=user_message + system_prompt,
                output_text=raw_text, response=response,
            )
            return plan_json, usage
        try:
            try:
                plan_json = json.loads(extract_json_object(raw_text))
            except json.JSONDecodeError:
                # JSON이 아니면 md로 읽는다 — 운반 형식이 둘일 뿐 계약은 같다.
                plan_json = _parse_plan_markdown(raw_text)
            # 유효 JSON이어도 형상이 계약(dict + topics 리스트)과 다르면 파싱 실패와
            # 동일 취급한다(AttributeError raw traceback 방지).
            if not isinstance(plan_json, dict) or not isinstance(
                plan_json.get("topics"), list
            ):
                raise ValueError(
                    f"plan 형상이 계약과 다릅니다(dict+topics 리스트 필요): "
                    f"{type(plan_json).__name__}"
                )
        except (json.JSONDecodeError, ValueError) as exc:
            last_error = exc
            errors.append(f"시도 {attempt}: {exc}")
            logger.warning(
                "plan 패스 JSON 파싱/형상 실패(시도 %d/2): %s", attempt, exc
            )
            continue

        usage = _record_usage(
            "plan", usage=response.get("usage"), prompt_text=user_message + system_prompt,
            output_text=raw_text, response=response,
        )
        return plan_json, usage

    raise HarnessError(
        "plan 패스 파싱이 재시도(1회) 후에도 실패했습니다(JSON·md 둘 다): "
        + " / ".join(errors)
    ) from last_error


def _build_synthesis_system_prompt(
    *,
    plan: dict | None,
    prompts_dir: Path,
    synthesis_prompt_override: str | None = None,
    synthesis_with_plan_prompt_override: str | None = None,
) -> str:
    base = (
        synthesis_prompt_override
        if synthesis_prompt_override is not None
        else load_prompt(_SYNTHESIS_PROMPT_NAME, prompts_dir=prompts_dir)
    )
    if plan is None:
        return base
    addendum = (
        synthesis_with_plan_prompt_override
        if synthesis_with_plan_prompt_override is not None
        else load_prompt(_SYNTHESIS_WITH_PLAN_PROMPT_NAME, prompts_dir=prompts_dir)
    )
    return base + "\n\n" + addendum


def _run_synthesis_pass(
    transcript: str,
    generate_fn: Callable[..., dict],
    *,
    plan: dict | None,
    prompts_dir: Path,
    structure_profile: str,
    synthesis_prompt_override: str | None = None,
    synthesis_with_plan_prompt_override: str | None = None,
    source_contract_prompt: str | None = None,
) -> tuple[str, PassUsage]:
    """Synthesis 패스. user 메시지는 전사가 항상 첫 prefix(캐싱 친화 규약)."""
    system_prompt = _build_synthesis_system_prompt(
        plan=plan,
        prompts_dir=prompts_dir,
        synthesis_prompt_override=synthesis_prompt_override,
        synthesis_with_plan_prompt_override=synthesis_with_plan_prompt_override,
    )
    if source_contract_prompt:
        system_prompt = f"{system_prompt}\n\n{source_contract_prompt}"

    user_message = transcript
    if plan is not None:
        plan_json_text = json.dumps(plan, ensure_ascii=False, indent=2)
        plan_contract_label = (
            "[구조 개요(plan JSON) — plan topic 커버 계약]"
            if structure_profile == "functional"
            else "[구조 개요(plan JSON) — Learning Path 섹션 수 하한 계약]"
        )
        user_message = (
            f"{transcript}\n\n---\n\n"
            f"{plan_contract_label}\n"
            f"{plan_json_text}"
        )

    response = generate_fn(user_message, system_prompt=system_prompt)
    raw_note = _strip_fence(response.get("text", ""))
    usage = _record_usage(
        "synthesis",
        usage=response.get("usage"),
        prompt_text=user_message + system_prompt,
        output_text=raw_note,
        response=response,
    )
    return raw_note, usage


def _repair_findings_trigger(gate_findings: list[Finding], critic_findings: list[dict]) -> bool:
    """repair를 발화시킬 트리거성 finding이 있는지 판정한다(계약 §4)."""
    has_gate_trigger = any(f.kind in _REPAIR_TRIGGER_GATE_KINDS for f in gate_findings)
    has_critic_trigger = any(_is_source_fidelity_critic_finding(cf) for cf in critic_findings)
    return has_gate_trigger or has_critic_trigger


def _render_critic_findings_lines(critic_findings: Sequence[Mapping[str, Any]]) -> list[str]:
    """source_fidelity 계열 Critic finding 목록을 Repair 프롬프트 항목 줄로 포맷한다."""
    lines: list[str] = []
    for cf in critic_findings:
        if not _is_source_fidelity_critic_finding(cf):
            continue
        claim = cf.get("claim", "")
        verdict = cf.get("verdict", "")
        evidence = cf.get("evidence", "")
        defect_type = str(cf.get("defect_type") or "").strip()
        quote = str(
            cf.get("matched_quote") or cf.get("source_quote") or cf.get("anchor_quote") or ""
        ).strip()
        if defect_type or quote:
            tag = f"critic:{verdict}/{defect_type}" if defect_type else f"critic:{verdict}"
            quote_part = f' (원문 근거 인용: "{quote}")' if quote else ""
            anchor = str(cf.get("anchor_quote") or "").strip()
            anchor_part = (
                f' (삽입 위치 인접 문장: "{anchor}")'
                if defect_type == "omission"
                and anchor
                and cf.get("anchor_quote_matched") is not False
                else ""
            )
            lines.append(f"- [{tag}] {claim} — {evidence}{quote_part}{anchor_part}")
        else:
            lines.append(f"- [critic:{verdict}] {claim} — {evidence}")
    return lines


def _render_findings_for_repair(gate_findings: list[Finding], critic_findings: list[dict]) -> str:
    lines: list[str] = []
    for f in gate_findings:
        if f.kind not in _REPAIR_TRIGGER_GATE_KINDS:
            continue
        context_part = f" (문맥: {f.context})" if f.context else ""
        lines.append(f"- [{f.kind}] {f.detail}{context_part}")
    lines.extend(_render_critic_findings_lines(critic_findings))
    return "\n".join(lines)


_RESIDUAL_QUOTED_RE = re.compile(
    r"'([^'\n]{2,40})'|\"([^\"\n]{2,40})\"|‘([^’\n]{2,40})’|“([^”\n]{2,40})”|`([^`\n]{2,40})`"
)
# F1/F2/F7 통합 정합: evidence 부재 판정과 노트 부재 진술 예외가 동일한 구조적 부재 술어 정규식을 공유한다.
_RESIDUAL_ABSENCE_TERMS: tuple[str, ...] = _UNCERTAIN_PROMOTE_ABSENCE_TERMS + (
    "존재하지 않",
    "표기되지 않",
    "명시되지 않",
    "확인되지 않",
    "확인할 수 없",
    "찾을 수 없",
    "등장하지 않",
    "근거가 없",
    "근거는 없",
    "근거 없음",
    "미언급",
    "원문 부재",
    "전사 부재",
    "언급 없음",
    "언급은 없음",
)
_RESIDUAL_UNLISTED_TAIL_RE = re.compile(
    r"미(?:명시|확인|기재)(?:됨|임|이다|입니다|상태)?(?:\s*\[t=[^\]]+\])*\s*[.!?]?\s*$"
)
_RESIDUAL_ABSENCE_PREDICATE_RE = re.compile(
    r"(?:(?:원문|전사|소스|텍스트\s*글)[^\n.,;()]{0,24}(?:없(?:다|음|고|으며|는|으나|었|을)|않(?:다|음|고|으며|는|으나|았|었)|미언급|부재))"
    r"|(?:(?:언급|등장|존재|표기|명시|확인|발견|사용|쓰이|제시|포함)(?:되지\s*않|하지\s*않|할\s*수\s*없|이\s*없|은\s*없|된\s*바\s*없))"
    r"|(?:언급\s*(?:[이은는]\s*)?없)"
    r"|(?:근거(?:를\s*찾을\s*수|[가은는])?\s*없)"
)
_RESIDUAL_DISCLAIMER_TERMS: tuple[str, ...] = _RESIDUAL_ABSENCE_TERMS
# F2/F9: 타임스탬프 표기(`t=`)는 normalize_grounding_compact가 개별 제거하므로 병기 괄호 마커에서 제외한다.
_RESIDUAL_PAREN_ANNOTATION_MARKERS: tuple[str, ...] = tuple(
    marker
    for marker in _UNCERTAIN_PROMOTE_PAREN_ANNOTATION_MARKERS
    if marker != "t="
)
# 쉼표(1~3자리 뒤 3자리 숫자 천 단위 쉼표만 보호, `1234,567`은 분리) 및 대조·전환 연결어미 뒤 공백으로 국소 절 분리.
_RESIDUAL_CLAUSE_BOUNDARY_RE = re.compile(
    r"(?<=[.!?])\s+|[;\n]+|(?<!\d),|(?<=\d{4}),|,(?!\d{3}(?!\d))|(?<=[가-힣](?:지만|으나|는데))\s+"
)
_RESIDUAL_NON_NOMINAL_STOPWORDS: frozenset[str] = _UNCERTAIN_PROMOTE_STOPWORDS | frozenset(
    {
        "조건",
        "방식",
        "내용",
        "설명",
        "구분",
        "사례",
        "부분",
        "항목",
        "표기",
        "표현",
        "용어",
        "명칭",
    }
)
_RESIDUAL_SUMMARY_HEADING_RE = re.compile(r"(?:tldr|요약|개요)", re.IGNORECASE)
_RESIDUAL_CAVEAT_HEADING_RE = re.compile(r"(?:caveat|한계|주의|미해결|열린\s*질문)", re.IGNORECASE)
_RESIDUAL_VERBATIM_MIN_COMPACT_CHARS = 24
_RESIDUAL_SOURCE_COOCCUR_WINDOW = 40
_RESIDUAL_NOTE_COOCCUR_WINDOW = 15
_DROP_MIN_SHARED_TOKENS = 2
_DROP_MIN_MISSING_TOKENS = 2
_DROP_MIN_RETAINED_RATIO = 0.5
# 절반 이하 잔존(>= 50% 유실)도 핵심 조건/수식어 탈락으로 차단한다.
_DROP_HANGUL_STEM_RE = re.compile(r"^[가-힣]+$")
_DROP_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")
_DROP_NUM_UNIT_RE = re.compile(r"^(\d+(?:\.\d+)?)([%A-Za-z가-힣]{0,2})")
_DROP_VALID_DEFECT_TYPES: frozenset[str] = frozenset(
    {"contradiction_or_distortion", "overgeneralization", "misattribution"}
)
_DROP_NEGATED_SUFFIX_PREFIXES: tuple[str, ...] = (
    "되지",
    "적이지",
    "하지",
    "않",
    "못",
    "없",
    "아니",
)
_DROP_REMOVAL_DECL_RE = re.compile(
    r"(?:삭제|제거|제외|생략|폐기|철회|지움|지웠|뺐)\s*(?:됨|됐|되었|함|했|하였|음|처리)"
)


def _repair_drop_tokens(text: str) -> list[str]:
    """수리 전후 원문 사실 보존 대조용 실질 토큰을 순서대로 중복 제거해 추출한다."""
    out: list[str] = []
    seen: set[str] = set()
    for raw_tok in _UNCERTAIN_PROMOTE_TOKEN_RE.findall(text):
        base = _strip_korean_josa_for_grounding(raw_tok)
        tok = normalize_grounding_compact(base)
        if not tok or tok in seen:
            continue
        if len(tok) < 2 and not any(ch.isdigit() for ch in tok):
            continue
        if tok in _RESIDUAL_NON_NOMINAL_STOPWORDS:
            continue
        seen.add(tok)
        out.append(tok)
    return out


def _drop_num_unit_key(tok: str) -> tuple[str, str] | None:
    """숫자 포함 토큰의 `(숫자, 단위 접두 최대 2자)` 키를 뽑는다."""
    m = _DROP_NUM_UNIT_RE.match(tok)
    if not m:
        return None
    return (m.group(1), m.group(2))


def _drop_token_in_set(
    tok: str, token_set: set[str], num_unit_set: set[tuple[str, str]]
) -> bool:
    """토큰 경계 기준으로 본문 잔존 여부를 판정한다(부분문자열·접두 부정·단위 치환 오판 차단)."""
    if tok in token_set:
        return True
    key = _drop_num_unit_key(tok)
    if key is not None:
        return key in num_unit_set
    if len(tok) >= 3 and _DROP_HANGUL_STEM_RE.match(tok):
        stem = tok[:-1]
        for cand in token_set:
            if not cand.startswith(stem):
                continue
            suffix = cand[len(stem):]
            if suffix.startswith(_DROP_NEGATED_SUFFIX_PREFIXES):
                continue
            if stem.endswith(("하", "되")) and suffix == "지":
                continue
            return True
    return False


def _drop_note_token_sets(
    note_text: str,
    *,
    strip_caveat_removals: bool,
    baseline_lines: set[str] | None = None,
) -> tuple[set[str], set[tuple[str, str]]]:
    """코드펜스를 제외한 노트 본문에서 경계 토큰 집합과 숫자+단위 키 집합을 추출한다."""
    kept_lines: list[str] = []
    for _ln, sec, raw_line in _iter_non_fenced_note_lines(note_text):
        stripped = raw_line.strip()
        if strip_caveat_removals:
            # 수리 전부터 있던 정상 줄은 보존으로 두고, 새로 추가/수정된 삭제·부재 선언 줄은
            # 절 분리 없이 전체를 제외한다(`detect_post_repair_residual`의 절 분리는 유지).
            is_existing_line = baseline_lines is not None and stripped in baseline_lines
            if not is_existing_line:
                if _DROP_REMOVAL_DECL_RE.search(stripped):
                    continue
                if _has_absence_disclaimer(stripped):
                    continue
            cleaned = stripped if is_existing_line else _strip_absence_disclaimer_clauses(raw_line)
            if not cleaned.strip():
                continue
            kept_lines.append(cleaned)
        else:
            kept_lines.append(raw_line)
    joined = " ".join(kept_lines)
    tokens = set(_repair_drop_tokens(joined))
    num_units = {
        key
        for tok in tokens
        if (key := _drop_num_unit_key(tok)) is not None
    }
    return tokens, num_units


def detect_post_repair_source_quote_drops(
    source_text: str,
    baseline_note: str,
    repaired_note: str,
    findings: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """수리 전 노트에 실려 있던 원문 실재 사실이 수리 후 통째로 사라졌는지 결정적(0 LLM)으로 점검한다.

    검체 특화 어휘·정규식 없이 일반 원칙만 적용한다:
      - `defect_type`은 `contradiction_or_distortion`·`overgeneralization`·`misattribution`만 대상
        (`pure_fabrication`·누락·비정상 값 제외).
      - `[수집 상태]` 선두 메타 블록을 제외한 본문에서 `MIN_GROUNDING_QUOTE_COMPACT_CHARS`(6자) 이상
        실재하는 `source_quote`만 대상으로 삼는다.
      - 토큰 경계 일치(3자 이상 한글은 부정 접미가 아닌 접두 활용만 허용, 숫자는 `(숫자, 단위)` 일치)로
        반대뜻 치환·단위 치환·교차 맥락 숫자 오판을 차단하고, 수리 후 새로 추가된 삭제·부재 선언 줄은
        보존으로 세지 않는다(수리 전부터 있던 정상 줄은 보존).
      - `shared`가 2개 이상일 때(① 유실 2개 이상 + 보존율 0.5 이하, 또는 ② `shared` 숫자 토큰
        완전 소실) 유실로 보고한다.
    """
    if not baseline_note or not findings:
        return []
    _collection_block, body_block = _split_collection_status_and_body(source_text)
    source_compact = normalize_grounding_compact(body_block)
    baseline_lines = {
        raw_line.strip()
        for _ln, _sec, raw_line in _iter_non_fenced_note_lines(baseline_note)
        if raw_line.strip()
    }
    baseline_tokens, baseline_num_units = _drop_note_token_sets(
        baseline_note, strip_caveat_removals=False
    )
    repaired_tokens, repaired_num_units = _drop_note_token_sets(
        repaired_note, strip_caveat_removals=True, baseline_lines=baseline_lines
    )
    if not source_compact or not baseline_tokens:
        return []

    drops: list[dict[str, Any]] = []
    for idx, item in enumerate(findings):
        if not isinstance(item, Mapping):
            continue
        if not _is_source_fidelity_critic_finding(item):
            continue
        defect_type = str(item.get("defect_type") or "").strip().lower()
        if defect_type not in _DROP_VALID_DEFECT_TYPES:
            continue
        source_quote = str(item.get("matched_quote") or item.get("source_quote") or "").strip()
        quote_compact = normalize_grounding_compact(source_quote)
        if (
            len(quote_compact) < MIN_GROUNDING_QUOTE_COMPACT_CHARS
            or quote_compact not in source_compact
        ):
            continue
        claim = str(item.get("claim") or "").strip()
        if not claim:
            continue
        quote_tokens = set(_repair_drop_tokens(source_quote))
        quote_num_units = {
            key
            for tok in quote_tokens
            if (key := _drop_num_unit_key(tok)) is not None
        }
        shared = [
            tok
            for tok in _repair_drop_tokens(claim)
            if _drop_token_in_set(tok, quote_tokens, quote_num_units)
            and _drop_token_in_set(tok, baseline_tokens, baseline_num_units)
        ]
        if len(shared) < _DROP_MIN_SHARED_TOKENS:
            continue
        missing = [
            tok
            for tok in shared
            if not _drop_token_in_set(tok, repaired_tokens, repaired_num_units)
        ]
        missing_numeric = [tok for tok in missing if _DROP_NUMBER_RE.search(tok)]
        retained_ratio = (len(shared) - len(missing)) / len(shared)
        if (
            len(missing) >= _DROP_MIN_MISSING_TOKENS
            and retained_ratio <= _DROP_MIN_RETAINED_RATIO
        ) or bool(missing_numeric):
            drops.append(
                {
                    "finding_index": idx,
                    "defect_type": defect_type,
                    "claim": claim,
                    "source_quote": source_quote,
                    "shared_tokens": shared,
                    "missing_tokens": missing,
                    "missing_numeric_tokens": missing_numeric,
                    "retained_ratio": round(retained_ratio, 3),
                }
            )
    return drops


def _has_absence_disclaimer(text: str) -> bool:
    """텍스트(괄호/절)가 원문 부재·미언급을 구조적으로 서술하는지 판정한다(F1/F7)."""
    text_cf = text.casefold()
    if any(term in text_cf for term in _RESIDUAL_DISCLAIMER_TERMS):
        return True
    return _RESIDUAL_ABSENCE_PREDICATE_RE.search(text) is not None


def _strip_source_notation_parens(text: str) -> str:
    """명시적 원문·전사 표기 병기 괄호(`(전사 표기: ...)`, `(원문 표기: ...)`)와
    부재 진술 괄호(`(세부 조건은 언급되지 않음)`)만 국소 제거한다.

    `[t=...]`만 포함된 일반 괄호(`(허위 명칭 [t=00:20:00])`)는 제거하지 않아
    괄호 안 잔존 결함이 가려지지 않도록 한다(F2).
    """

    def _drop_if_annotation_or_disclaimer(match: re.Match[str]) -> str:
        inner = match.group(1)
        inner_cf = inner.casefold()
        if any(marker in inner_cf for marker in _RESIDUAL_PAREN_ANNOTATION_MARKERS):
            return ""
        if _has_absence_disclaimer(inner) or _RESIDUAL_UNLISTED_TAIL_RE.search(inner) is not None:
            return ""
        return match.group(0)

    return _UNCERTAIN_PROMOTE_PAREN_RE.sub(_drop_if_annotation_or_disclaimer, text)


def _strip_absence_disclaimer_clauses(line: str) -> str:
    """줄 전체를 면제하지 않고, 원문 부재 진술이 직접 걸린 괄호·명시적 부재 절만 국소 제외한다.

    인용/보고 대조 절 및 인접 절 쌍 `prefix` 보존 예외는 두지 않는다(자연어 우회 차단,
    원안 엄격 차단 복귀).
    괄호 밖 `미명시/미확인/미기재` 종결 절은 검출 단계에서 삭제하지 않고,
    분류 단계(`classify_post_repair_residual`)에서 미수리 `claim` 여부를 최우선 판정한다(안 A).
    """
    without_parens = _strip_source_notation_parens(line)
    kept_clauses: list[str] = []
    for clause in _RESIDUAL_CLAUSE_BOUNDARY_RE.split(without_parens):
        clause_stripped = clause.strip()
        if not clause_stripped:
            continue
        if _has_absence_disclaimer(clause_stripped):
            continue
        kept_clauses.append(clause_stripped)
    return " ".join(kept_clauses)


def _tokens_cooccur_in_window(compact: str, left: str, right: str, window: int) -> bool:
    """두 정규화 토큰이 `compact` 문자열 안에서 `window`자 이내에 공기하는지 확인한다."""
    if not left or not right or left not in compact or right not in compact:
        return False
    left_starts = [m.start() for m in re.finditer(re.escape(left), compact)]
    right_starts = [m.start() for m in re.finditer(re.escape(right), compact)]
    for li in left_starts:
        l_end = li + len(left)
        for ri in right_starts:
            r_end = ri + len(right)
            dist = max(0, ri - l_end) if ri >= l_end else max(0, li - r_end)
            if dist <= window:
                return True
    return False


def _tokens_cooccur_in_source_sentences(
    source_text: str, left: str, right: str, window: int
) -> bool:
    """원문 문장 경계(`.!?` 또는 빈 줄) 안에서 두 토큰이 `window`자 이내에 공기하는지 확인한다.

    무구두점 STT 전사에서는 줄바꿈이 문장 중간에 들어갈 수 있으므로, 마침표/물음표/느낌표나
    빈 줄로 끝나지 않은 연속 2줄까지만 하나의 발화 단위로 이어서 대조한다.
    """
    if not left or not right:
        return False
    source_compact = normalize_grounding_compact(source_text)
    if left not in source_compact or right not in source_compact:
        return False

    raw_lines = source_text.splitlines()
    segments: list[str] = []
    for idx, line in enumerate(raw_lines):
        stripped = line.strip()
        if not stripped:
            continue
        # 한 줄 안에 문장 종결 부호가 여러 개 있으면 문장별로 분리
        parts = [p.strip() for p in re.split(r"[.!?]+", stripped) if p.strip()]
        segments.extend(parts)
        # 마침표/물음표/느낌표 없이 끊긴 무구두점 STT 줄만 바로 다음 줄과 2줄 창 결합
        if (
            not re.search(r"[.!?]\s*$", stripped)
            and idx + 1 < len(raw_lines)
            and raw_lines[idx + 1].strip()
        ):
            next_first = re.split(r"[.!?]+", raw_lines[idx + 1].strip(), maxsplit=1)[0].strip()
            if parts and next_first:
                segments.append(f"{parts[-1]} {next_first}")

    for seg in segments:
        seg_compact = normalize_grounding_compact(seg)
        if _tokens_cooccur_in_window(seg_compact, left, right, window):
            return True
    return False


def _iter_non_fenced_note_lines(note: str) -> list[tuple[int, str, str]]:
    """코드 펜스 밖의 `(1-based line_no, section_kind, raw_line)` 목록을 반환한다."""
    rows: list[tuple[int, str, str]] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    current_section = "body"

    for line_no, raw_line in enumerate(note.splitlines(), start=1):
        stripped = raw_line.strip()
        fence_m = _LONG_DOC_CODE_FENCE_RE.match(raw_line)
        if in_fence:
            if (
                fence_m is not None
                and fence_m.group(1)[0] == fence_char
                and len(stripped) >= fence_len
                and stripped == fence_char * len(stripped)
            ):
                in_fence = False
                fence_char = ""
                fence_len = 0
            continue
        if fence_m is not None:
            marker = fence_m.group(1)
            tail = raw_line[fence_m.end() :].strip()
            if not (marker[0] == "`" and "`" in tail):
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
                continue

        if not stripped:
            continue
        if stripped.startswith("#"):
            heading_text = stripped.lstrip("#").strip()
            if stripped.startswith("## "):
                if _RESIDUAL_SUMMARY_HEADING_RE.search(heading_text):
                    current_section = "summary"
                elif _RESIDUAL_CAVEAT_HEADING_RE.search(heading_text):
                    current_section = "caveat"
                else:
                    current_section = "body"
            rows.append((line_no, "heading", raw_line))
        else:
            rows.append((line_no, current_section, raw_line))
    return rows


_RESIDUAL_HTML_TAG_RE = re.compile(
    r"</?(?:b|i|em|strong|code|mark|span|u|s|del|ins)\b[^>]*>", re.IGNORECASE
)
_RESIDUAL_BR_TAG_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)
_RESIDUAL_WORD_SPLIT_PUNCT_RE = re.compile(r"[·•/—–()\[\]]")
_RESIDUAL_WRAP_MARK_RE = re.compile(r"~~|[*_`\'\"「」『』‘’“”]")


def _normalize_residual_ws(text: str) -> str:
    """잔존 검출용 단일 기호 정규화 규칙(어절 경계 보존).

    - `<br>` 태그와 어절 나눔 기호(`·•/—–()[]`)는 공백 `" "`으로 치환한다.
    - 실제 HTML 인라인 서식 태그와 감싸기 강조·따옴표는 `""`로 제거해 꺾쇠 제목 등은 보존한다.
    """
    no_ts = _GROUNDING_TIMESTAMP_RE.sub(" ", text)
    with_br_space = _RESIDUAL_BR_TAG_RE.sub(" ", no_ts)
    no_html = _RESIDUAL_HTML_TAG_RE.sub("", with_br_space)
    split_words = _RESIDUAL_WORD_SPLIT_PUNCT_RE.sub(" ", no_html)
    no_wrap = _RESIDUAL_WRAP_MARK_RE.sub("", split_words)
    return no_wrap.casefold()


def _single_token_matches_contiguous(
    target_compact: str,
    cleaned_ws: str,
    cleaned_compact: str,
) -> bool:
    """단일 어절 토큰 매칭(`_normalize_residual_ws` 단일 규칙 공유).

    교차 어절 공백 제거 오탐 차단은 길이 3자 이하 짧은 토큰에만 적용하고,
    4자 이상(`'생성형AI'`, `'무료입니다'` 등)은 `cleaned_compact` 매칭을 허용한다.
    """
    if target_compact not in cleaned_compact:
        return False
    if len(target_compact) <= 3:
        return target_compact in _normalize_residual_ws(cleaned_ws)
    return True


def detect_post_repair_residual_claims(
    source_text: str,
    repaired_note: str,
    verified_ungrounded_findings: Sequence[Mapping[str, Any]],
    *,
    safe_advisory_only: bool = False,
) -> list[dict[str, Any]]:
    """Repair 직후 원문 미존재로 지적된 `verified_ungrounded` 핵심 구문·조합이 수리된 노트에
    명시적 원문 표기 병기/부재 진술 예외 없이 그대로 잔존하는지 결정적(0 LLM)으로 점검한다.

    검사 축(모두 일반 원칙 기반, 검체 고유 문자열 하드코딩 없음):
      1) `absent_phrase`: `evidence`의 원문 부재 절에 인용된(또는 `claim`의 비병기 괄호 속)
         원문 미존재 구문이 수리 노트의 소제목·요약·본문·한계 절에 그대로 잔존.
      2) `absent_token`: 숫자 미포함 명사형 금지 구문 중 원문 `source_compact`에 0회 등장하는
         실질 토큰이 수리 노트에 잔존.
      3) `absent_cooccurrence`: 숫자 미포함 복합 금지 구문의 인접 토큰 쌍 `(a, b)`가 원문에서
         근접 공기하지 않는데 수리 노트 동일 줄(예: 소제목)에 근접 공기한 채 잔존.
      4) `verbatim_claim_unchanged`: 길이 24자 이상의 지적 `claim` 원문이 수리 노트에 그대로 잔존.

    `safe_advisory_only=True`일 때는 실제 Repair에 투입된 `advisory_uncertain_findings`를
    대상으로 오탐 방지를 위해 STT 음차 정규화 항목을 제외하고, `verbatim_claim_unchanged` 및
    표기 병기 괄호가 없는 `claim`의 `absent_phrase`만 선택 검사한다(안 A 트레이드오프:
    병기 괄호 `claim`은 `absent_phrase` 생략, `verbatim_claim_unchanged` 검사는 유지).
    """
    if not repaired_note or not verified_ungrounded_findings:
        return []

    source_compact = normalize_grounding_compact(source_text)
    raw_rows = _iter_non_fenced_note_lines(strip_ai_supplement_boxes(repaired_note))
    prepared_lines: list[tuple[int, str, str, str, str]] = []
    for line_no, section_kind, raw_line in raw_rows:
        cleaned_line = _strip_absence_disclaimer_clauses(raw_line)
        cleaned_ws = _normalize_residual_ws(cleaned_line)
        cleaned_compact = normalize_grounding_compact(cleaned_ws)
        if not cleaned_compact:
            continue
        prepared_lines.append((line_no, section_kind, raw_line, cleaned_ws, cleaned_compact))

    residuals: list[dict[str, Any]] = []
    seen_keys: set[tuple[int, str, str, int]] = set()

    def _emit(
        finding_idx: int,
        match_kind: str,
        target: str,
        line_no: int,
        section_kind: str,
        raw_line: str,
        claim: str,
        evidence: str,
    ) -> None:
        key = (finding_idx, match_kind, target, line_no)
        if key in seen_keys:
            return
        seen_keys.add(key)
        residuals.append(
            {
                "finding_index": finding_idx,
                "match_kind": match_kind,
                "target": target,
                "line": line_no,
                "section_kind": section_kind,
                "excerpt": raw_line.strip()[:160],
                "claim": claim,
                "evidence": evidence,
            }
        )

    for idx, item in enumerate(verified_ungrounded_findings):
        if not isinstance(item, Mapping):
            continue
        if not _is_source_fidelity_critic_finding(item):
            continue
        # omission(핵심 누락)은 아직 노트에 없던 문장을 보강하라는 지적이므로 잔존 검사 대상에서 제외한다.
        if str(item.get("defect_type") or "").strip().lower() == "omission":
            continue
        claim = str(item.get("claim") or "").strip()
        evidence = str(item.get("evidence") or "").strip()
        quote = str(
            item.get("matched_quote")
            or item.get("source_quote")
            or item.get("anchor_quote")
            or ""
        ).strip()
        claim_compact = normalize_grounding_compact(claim)
        quote_compact = normalize_grounding_compact(quote)
        if not claim_compact:
            continue
        if safe_advisory_only:
            evidence_cf = evidence.casefold()
            if any(term in evidence_cf for term in _UNCERTAIN_PROMOTE_STT_NORM_GUARD_TERMS):
                continue
            if "stt" in evidence_cf and any(
                term in evidence_cf for term in _UNCERTAIN_PROMOTE_STT_ACTION_TERMS
            ):
                continue

        # 1) 미수정 원문 claim 그대로 잔존 점검
        if len(claim_compact) >= _RESIDUAL_VERBATIM_MIN_COMPACT_CHARS:
            for line_no, section_kind, raw_line, _cleaned_ws, cleaned_compact in prepared_lines:
                if claim_compact in cleaned_compact:
                    _emit(
                        idx,
                        "verbatim_claim_unchanged",
                        claim[:60],
                        line_no,
                        section_kind,
                        raw_line,
                        claim,
                        evidence,
                    )
                    break

        # 안 A: safe_advisory_only에서 claim 내 표기 병기 괄호가 있으면 absent_phrase 단계를 생략한다.
        if safe_advisory_only and any(
            any(
                marker in pm.group(1).casefold()
                for marker in _RESIDUAL_PAREN_ANNOTATION_MARKERS
            )
            for pm in _UNCERTAIN_PROMOTE_PAREN_RE.finditer(claim)
        ):
            continue

        # 2) evidence 원문 부재 절에서 금지 구문·토큰·미공기 쌍 추출
        absence_clauses = [
            clause
            for clause in _UNCERTAIN_PROMOTE_CLAUSE_SPLIT_RE.split(evidence)
            if _has_absence_disclaimer(clause)
        ]
        if not absence_clauses:
            continue

        candidate_phrases: list[str] = []
        seen_phrases: set[str] = set()
        for clause in absence_clauses:
            for m in _RESIDUAL_QUOTED_RE.finditer(clause):
                quoted = next((g for g in m.groups() if g is not None), "").strip().strip("()")
                qc = normalize_grounding_compact(quoted)
                if not qc or qc in seen_phrases:
                    continue
                if qc not in claim_compact or qc in source_compact:
                    continue
                if quote_compact and qc in quote_compact:
                    continue
                seen_phrases.add(qc)
                candidate_phrases.append(quoted)

        # claim 내 비병기 괄호 속 원문 0회 등장 신규 토큰은 evidence 원문 부재 절이 직접 지목한 경우만 수집(F9: t= 제외)
        absence_clauses_compact = normalize_grounding_compact(" ".join(absence_clauses))
        for pm in _UNCERTAIN_PROMOTE_PAREN_RE.finditer(claim):
            inner = pm.group(1).strip()
            if any(
                marker in inner.casefold()
                for marker in _RESIDUAL_PAREN_ANNOTATION_MARKERS
            ):
                continue
            for tok in _UNCERTAIN_PROMOTE_TOKEN_RE.findall(inner):
                if len(tok) < 2 or tok.isdigit():
                    continue
                tc = normalize_grounding_compact(_strip_korean_josa_for_grounding(tok))
                if (
                    not tc
                    or tc not in absence_clauses_compact
                    or tc in _RESIDUAL_NON_NOMINAL_STOPWORDS
                    or tc in source_compact
                    or tc in seen_phrases
                ):
                    continue
                seen_phrases.add(tc)
                candidate_phrases.append(tok)

        for phrase in candidate_phrases:
            phrase_compact = normalize_grounding_compact(phrase)
            is_single_token_phrase = (
                bool(phrase_compact) and phrase_compact == phrase.strip().casefold()
            )
            phrase_matched = False
            for line_no, section_kind, raw_line, cleaned_ws, cleaned_compact in prepared_lines:
                phrase_hit = (
                    _single_token_matches_contiguous(
                        phrase_compact, cleaned_ws, cleaned_compact
                    )
                    if is_single_token_phrase
                    else phrase_compact in cleaned_compact
                )
                if phrase_hit:
                    _emit(
                        idx,
                        "absent_phrase",
                        phrase,
                        line_no,
                        section_kind,
                        raw_line,
                        claim,
                        evidence,
                    )
                    phrase_matched = True
                    break

            # safe_advisory_only 모드에서는 오탐 방지를 위해 absent_phrase·verbatim_claim_unchanged만 검사
            if safe_advisory_only:
                continue

            # 숫자·비율 왜곡 구문('5% 하락' 등)은 개별 동사/일반어 오탐 방지를 위해 토큰 분해 제외
            if re.search(r"\d", phrase):
                continue

            tokens: list[str] = []
            for raw_tok in _UNCERTAIN_PROMOTE_TOKEN_RE.findall(phrase):
                base_tok = _strip_korean_josa_for_grounding(raw_tok)
                tok_c = normalize_grounding_compact(base_tok)
                if (
                    len(tok_c) >= 2
                    and not tok_c.isdigit()
                    and tok_c not in _RESIDUAL_NON_NOMINAL_STOPWORDS
                ):
                    tokens.append(tok_c)

            if not phrase_matched:
                for tok_c in tokens:
                    if tok_c == phrase_compact or tok_c in source_compact:
                        continue
                    for (
                        line_no,
                        section_kind,
                        raw_line,
                        cleaned_ws,
                        cleaned_compact,
                    ) in prepared_lines:
                        if _single_token_matches_contiguous(
                            tok_c, cleaned_ws, cleaned_compact
                        ):
                            _emit(
                                idx,
                                "absent_token",
                                tok_c,
                                line_no,
                                section_kind,
                                raw_line,
                                claim,
                                evidence,
                            )
                            break

            for left_tok, right_tok in zip(tokens, tokens[1:]):
                if left_tok == right_tok:
                    continue
                if _tokens_cooccur_in_source_sentences(
                    source_text, left_tok, right_tok, _RESIDUAL_SOURCE_COOCCUR_WINDOW
                ):
                    continue
                for (
                    line_no,
                    section_kind,
                    raw_line,
                    _cleaned_ws,
                    cleaned_compact,
                ) in prepared_lines:
                    if phrase_compact in cleaned_compact:
                        continue
                    if _tokens_cooccur_in_window(
                        cleaned_compact, left_tok, right_tok, _RESIDUAL_NOTE_COOCCUR_WINDOW
                    ):
                        _emit(
                            idx,
                            "absent_cooccurrence",
                            f"{left_tok}+{right_tok}",
                            line_no,
                            section_kind,
                            raw_line,
                            claim,
                            evidence,
                        )
                        break

    return residuals


_RESIDUAL_SENTENCE_SPLIT_RE = re.compile(r"[;.!?\n]+")
_RESIDUAL_BOLD_LABEL_RE = re.compile(r"\*\*([^*\n]+?):\*\*|\*\*([^*\n]+?)\*\*\s*:")
_RESIDUAL_LIST_LABEL_RE = re.compile(
    r"^\s*(?:[-*+]|\d+[.)])\s*(?:\*\*)?([^:\n;.!?*]{1,40}?)(?:\*\*)?\s*:"
)
_RESIDUAL_VERB_STEM_TAIL_RE = re.compile(
    r"(?:한다|했다|하는|하며|하고|하면|된다|됐다|되는|되며|되고|되면|할|한|함)"
)


def _is_target_in_item_label(line: str, target_c: str) -> bool:
    """`target_c`가 볼드 항목명(`**...target...:**` / `**...target...**:`) 또는
    목록 항목명(`- target:`) 자리에 위치하는지 확인한다."""
    if not line or not target_c:
        return False
    for m in _RESIDUAL_BOLD_LABEL_RE.finditer(line):
        label = m.group(1) if m.group(1) is not None else m.group(2)
        if target_c in normalize_grounding_compact(label):
            return True
    list_m = _RESIDUAL_LIST_LABEL_RE.match(line)
    if list_m is not None:
        label_c = normalize_grounding_compact(_strip_korean_josa_for_grounding(list_m.group(1)))
        if label_c == target_c:
            return True
    return False


def _split_local_clauses_for_target(line: str, target_c: str) -> list[str]:
    """문장 종결·줄바꿈으로 먼저 나눈 뒤, 콜론(`:`) 앞 항목명이 `target_c`를 포함하면
    그 콜론은 자르지 않고 뒤 본문 내용까지 같은 절로 묶어 반환한다."""
    clauses: list[str] = []
    for sentence in _RESIDUAL_SENTENCE_SPLIT_RE.split(line):
        if not sentence.strip():
            continue
        parts = sentence.split(":")
        if len(parts) == 1:
            clauses.append(sentence)
            continue
        idx = 0
        while idx < len(parts):
            merged = parts[idx]
            while (
                idx + 1 < len(parts)
                and target_c in normalize_grounding_compact(parts[idx])
            ):
                idx += 1
                merged = f"{merged}:{parts[idx]}"
            clauses.append(merged)
            idx += 1
    return clauses


def _has_local_clause_claim_overlap(
    line_for_check: str,
    claim: str,
    target_c: str,
) -> bool | None:
    """`target_c`가 매칭된 국소 절에 `claim`의 다른 내용 토큰이 겹치는지 판정한다.

    판정할 매칭 절이나 비교할 다른 내용 토큰이 없으면 `None`(강등 금지 신호)을 반환한다.
    """
    claim_other_tokens: list[str] = []
    seen_tok: set[str] = set()
    for raw_tok in _UNCERTAIN_PROMOTE_TOKEN_RE.findall(claim):
        tok_c = normalize_grounding_compact(_strip_korean_josa_for_grounding(raw_tok))
        if (
            len(tok_c) < 2
            or tok_c.isdigit()
            or tok_c in _RESIDUAL_NON_NOMINAL_STOPWORDS
            or tok_c == target_c
            or target_c in tok_c
            or tok_c in seen_tok
        ):
            continue
        seen_tok.add(tok_c)
        claim_other_tokens.append(tok_c)

    matched_clauses = [
        clause
        for clause in _split_local_clauses_for_target(line_for_check, target_c)
        if target_c in normalize_grounding_compact(clause)
    ]
    if not matched_clauses or not claim_other_tokens:
        return None
    return any(
        tok_c in normalize_grounding_compact(clause)
        for clause in matched_clauses
        for tok_c in claim_other_tokens
    )


def classify_post_repair_residual(
    item: Mapping[str, Any],
    *,
    raw_line: str = "",
) -> str:
    """`detect_post_repair_residual_claims` 적발 항목을 결정적 구조 규칙만으로
    확실(`"confirmed"`, `verified=False`)과 잠정 의심(`"suspect"`, 비차단 `flag`)으로 나눈다.

    항목은 절대 삭제하지 않으며, 단어 목록·검체 고유명사 하드코딩 없이 다음 3축만 사용한다:
      - S1: `body` 구간의 `absent_cooccurrence` (`heading`/`summary`는 `confirmed` 유지).
      - S2: `body`/`caveat` 구간의 단일 어절 `absent_phrase`가 `claim`에서 독립 어절/조사·서술격
        결합 없이 용언 활용 어미가 붙은 어간 조각으로만 등장하고, `raw_line` 국소 절에 `claim`의
        다른 내용 토큰이 0개 겹치는 경우(`heading`/`summary`·미수리 줄은 `confirmed` 유지).
      - S3: `body`/`caveat` 구간의 `absent_token` 또는 단일 어절 `absent_phrase` 중
        (a) 볼드/목록 항목명(`**...target...:**` / `- target:`) 자리가 아니고, `raw_line`에서
            `target`이 매칭된 국소 절(콜론 앞 항목명이 `target`을 포함하면 뒤 본문과 병합)에
            `claim`의 다른 내용 토큰이 0개 겹치는 경우, 또는
        (b) (`body` 구간 `absent_token` 한정) `target`은 `evidence` 부재 절의 단독 인용구가 아니고,
            같은 부재 절이 `target`을 포함한 다어절 인용구와 그 안의 다른 단일 토큰을 단독 인용구로
            지목했으며 그 토큰이 해당 줄에서 제거된 경우.
    """
    match_kind = str(item.get("match_kind") or "")
    section_kind = str(item.get("section_kind") or "")
    target = str(item.get("target") or "").strip()
    claim = str(item.get("claim") or "").strip()
    evidence = str(item.get("evidence") or "").strip()
    line_for_check = raw_line if raw_line else str(item.get("excerpt") or "")

    # 지적된 claim이 현재 줄에 실질적으로 그대로 남아 있으면 길이·위치·꼬리 부재 진술과 무관하게 confirmed 유지
    claim_c = normalize_grounding_compact(_strip_source_notation_parens(claim))
    line_c = normalize_grounding_compact(_strip_source_notation_parens(line_for_check))
    if claim_c and claim_c in line_c:
        return "confirmed"

    # 안 A(N1/N2): 미수리 claim 원문이 줄에 없고 괄호 밖 문장 끝이 `미명시/미확인/미기재` 부재 종결이면
    # (`가능성`/`추정` 재주장이 섞이지 않은 경우) 항목을 삭제하지 않고 비차단 `suspect`로 노출한다.
    unlisted_check = _strip_source_notation_parens(line_for_check)
    if (
        _RESIDUAL_UNLISTED_TAIL_RE.search(unlisted_check) is not None
        and "가능성" not in unlisted_check
        and "추정" not in unlisted_check
    ):
        return "suspect"

    # S1: body 구간의 absent_cooccurrence (heading/summary 미공기는 confirmed 보존)
    if match_kind == "absent_cooccurrence" and section_kind == "body":
        return "suspect"

    target_c = normalize_grounding_compact(_strip_korean_josa_for_grounding(target))

    # S2: body/caveat 구간의 단일 어절 absent_phrase가 claim 안에서 용언 어미가 붙은
    # 어간 조각으로만 등장하고, raw_line 국소 절에 claim의 다른 내용 토큰이 0개 겹침
    if (
        match_kind == "absent_phrase"
        and section_kind in {"body", "caveat"}
        and len(target) >= 2
        and not re.search(r"\s", target)
        and target_c
    ):
        escaped = re.escape(target)
        occ_tokens = re.findall(rf"[0-9A-Za-z가-힣]*{escaped}[0-9A-Za-z가-힣]*", claim)
        if occ_tokens and all(
            tok.startswith(target)
            and tok != target
            and _RESIDUAL_VERB_STEM_TAIL_RE.fullmatch(tok[len(target) :]) is not None
            for tok in occ_tokens
        ):
            if _has_local_clause_claim_overlap(line_for_check, claim, target_c) is False:
                return "suspect"

    # S3: body/caveat 구간의 absent_token·단일 어절 absent_phrase 우연/파생 매칭
    is_single_word_absent_phrase = (
        match_kind == "absent_phrase"
        and len(target_c) >= 2
        and not re.search(r"\s", target)
    )
    if section_kind in {"body", "caveat"} and (
        match_kind == "absent_token" or is_single_word_absent_phrase
    ):
        if not target_c:
            return "confirmed"

        # S3-a: 볼드/목록 항목명 자리는 무조건 confirmed 유지, 그 외에는 국소 절 0-겹침 시 suspect
        if not _is_target_in_item_label(line_for_check, target_c):
            if _has_local_clause_claim_overlap(line_for_check, claim, target_c) is False:
                return "suspect"

        # S3-b: evidence 부재 절의 단독 인용 핵심 토큰이 이미 해당 줄에서 제거된 파생 토큰(body absent_token 한정)
        if match_kind == "absent_token" and section_kind == "body":
            absence_clauses = [
                clause
                for clause in _UNCERTAIN_PROMOTE_CLAUSE_SPLIT_RE.split(evidence)
                if _has_absence_disclaimer(clause)
            ]
            single_tok_quotes: set[str] = set()
            multi_tok_phrases: list[list[str]] = []
            for clause in absence_clauses:
                for m in _RESIDUAL_QUOTED_RE.finditer(clause):
                    quoted = next((g for g in m.groups() if g is not None), "").strip().strip("()")
                    toks = [
                        normalize_grounding_compact(_strip_korean_josa_for_grounding(t))
                        for t in _UNCERTAIN_PROMOTE_TOKEN_RE.findall(quoted)
                    ]
                    toks = [t for t in toks if len(t) >= 2 and not t.isdigit()]
                    if len(toks) == 1:
                        single_tok_quotes.add(toks[0])
                    elif len(toks) >= 2:
                        multi_tok_phrases.append(toks)

            line_compact = normalize_grounding_compact(line_for_check)
            if target_c not in single_tok_quotes:
                for p_toks in multi_tok_phrases:
                    if target_c not in p_toks:
                        continue
                    other_singles = [
                        k for k in p_toks if k != target_c and k in single_tok_quotes
                    ]
                    if other_singles and all(k not in line_compact for k in other_singles):
                        return "suspect"

    return "confirmed"


def _extract_changed_note_lines(before_note: str, after_note: str) -> list[str]:
    """수리 전후 본문을 비교해 새로 바뀌거나 추가된 비어 있지 않은 줄 목록을 반환한다."""
    before_lines = before_note.splitlines()
    after_lines = after_note.splitlines()
    matcher = difflib.SequenceMatcher(None, before_lines, after_lines)
    changed: list[str] = []
    seen: set[str] = set()
    for tag, _i1, _i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        for line in after_lines[j1:j2]:
            stripped = line.strip()
            if not stripped or stripped in seen:
                continue
            seen.add(stripped)
            changed.append(line)
    return changed


def _render_targeted_residual_instructions(
    claims: Sequence[Mapping[str, Any]],
) -> str:
    """남은 지적 문장별 타깃 최종 수리 지시문을 조립한다."""
    lines: list[str] = []
    for idx, item in enumerate(claims, start=1):
        claim_text = str(item.get("claim") or "").strip()
        defect_type = str(item.get("defect_type") or "").strip() or "ungrounded"
        evidence = str(item.get("evidence") or "").strip()
        source_quote = str(item.get("source_quote") or "").strip()
        anchor_quote = str(item.get("anchor_quote") or "").strip()

        header = f"{idx}. [{defect_type}] 대상 문장: {claim_text}"
        detail_lines = [header]
        if evidence:
            detail_lines.append(f"   - 지적 사유: {evidence}")
        if source_quote:
            detail_lines.append(f'   - 원문 근거 구절: "{source_quote}"')
            if defect_type.lower() == "omission" and anchor_quote:
                detail_lines.append(f'   - 삽입 위치 인접 문장: "{anchor_quote}"')
                detail_lines.append(
                    "   - 수리 지시: 위 원문 근거 구절의 누락 사실만 삽입 위치 인접 문장 부근에 "
                    "원문 표현대로 정확히 반영하십시오. 전체 노트의 다른 문장은 한 글자도 바꾸지 마십시오."
                )
            else:
                detail_lines.append(
                    "   - 수리 지시: 위 대상 문장만 원문 근거 구절과 정확히 일치하도록 바로잡으십시오. "
                    "전체 노트의 다른 문장은 한 글자도 바꾸지 마십시오."
                )
        else:
            if anchor_quote:
                detail_lines.append(f'   - 관련 원문 인접 구절: "{anchor_quote}"')
            detail_lines.append(
                "   - 수리 지시: 위 대상 문장에서 원문에 없는 틀린 부분(미근거 까닭·창작 절 등)만 빼고, "
                "빠진/미확인 내용은 노트 맨 아래 `원문에서 다루지 않은 사항:` 줄(기존 줄이 있으면 "
                "합쳐서 한 줄로)에 짧게 적으십시오. 전체 노트의 다른 문장은 한 글자도 바꾸지 마십시오."
            )
        lines.append("\n".join(detail_lines))
    return "\n".join(lines)


def _merge_non_blocking_style_notes(
    existing: Sequence[Mapping[str, Any]],
    incoming: Sequence[Mapping[str, Any]],
    *,
    exclude_claim_keys: frozenset[str] = frozenset(),
) -> list[dict[str, Any]]:
    """비차단 스타일 노트를 claim 정규화 키 기준으로 중복 없이 병합한다."""
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in existing:
        entry = _to_non_blocking_style_note(item)
        key = normalize_grounding_compact(str(entry.get("claim") or ""))
        if key and (key in exclude_claim_keys or key in seen):
            continue
        if key:
            seen.add(key)
        merged.append(entry)
    for item in incoming:
        entry = _to_non_blocking_style_note(item)
        key = normalize_grounding_compact(str(entry.get("claim") or ""))
        if key and key in seen:
            continue
        if key:
            seen.add(key)
        merged.append(entry)
    return merged


def finalize_residual_claims_targeted(
    transcript: str,
    note: str,
    residual_claims: Sequence[Mapping[str, Any]],
    *,
    repair_generate_fn: Callable[..., dict],
    critic_fn: Callable[[str, str], dict],
    prompts_dir: Path = DEFAULT_PROMPTS_DIR,
    source_contract_prompt: str | None = None,
    enable_grounded_critic_filter: bool = True,
    writer_source_sha256: str = "",
    critic_source_sha256: str = "",
) -> dict[str, Any]:
    """회차 소진·반복 정지 후 남은 지적 문장만 1회 타깃 수리하고 타깃 1회 대조한다.

    저장본 재실증 스크립트와 `run_harness`가 동일한 프로덕션 함수를 호출하도록 분리한다.
    타깃 대조에서 `blocking=True` 미근거 지적이 1건이라도 남거나 수리·대조가 실패/소진되면
    반드시 `all_passed=False`를 반환한다(fail-closed).
    """
    claims = [
        dict(item)
        for item in residual_claims
        if isinstance(item, Mapping) and str(item.get("claim") or "").strip()
    ]
    if not claims:
        return {
            "ran": False,
            "status": "no_residual_claims",
            "note": note,
            "note_valid": True,
            "all_passed": True,
            "input_claims_count": 0,
            "remaining_blocking_count": 0,
            "remaining_blocking_claims": [],
            "verify_blocking_vu": [],
            "verify_non_blocking_vu": [],
            "non_blocking_style_notes": [],
            "changed_lines": [],
            "targeted_slice_note": "",
            "repair_usage": None,
            "verify_usage": None,
            "verify_source": "",
            "source_block_densities": {},
            "stt_normalizations": [],
            "dropped_invalid_findings": [],
        }

    eff_writer_sha = writer_source_sha256 or hashlib.sha256(
        transcript.encode("utf-8")
    ).hexdigest()
    eff_critic_sha = critic_source_sha256 or eff_writer_sha
    fallback_blocking_entries = [_to_semantic_claim_entry(item) for item in claims]

    system_prompt = load_prompt(_REPAIR_PROMPT_NAME, prompts_dir=prompts_dir)
    if source_contract_prompt:
        system_prompt = f"{system_prompt}\n\n{source_contract_prompt}"
    instructions_block = _render_targeted_residual_instructions(claims)
    user_message = (
        f"{transcript}\n\n---\n\n"
        f"[현재 노트]\n{note}\n\n---\n\n"
        "[타깃 최종 수리 대상 (아래 문장들만 수정하고 나머지 문장은 한 글자도 바꾸지 마십시오)]\n"
        f"{instructions_block}"
    )

    try:
        repair_response = repair_generate_fn(user_message, system_prompt=system_prompt)
    except RepairSkippedError as exc:
        return {
            "ran": False,
            "status": "skipped",
            "skip_reason": exc.reason or "quota_exhausted",
            "note": note,
            "note_valid": False,
            "all_passed": False,
            "input_claims_count": len(claims),
            "remaining_blocking_count": len(fallback_blocking_entries),
            "remaining_blocking_claims": fallback_blocking_entries,
            "verify_blocking_vu": [],
            "verify_non_blocking_vu": [],
            "non_blocking_style_notes": [],
            "changed_lines": [],
            "targeted_slice_note": "",
            "repair_usage": None,
            "verify_usage": None,
            "verify_source": "",
            "source_block_densities": {},
            "stt_normalizations": [],
        }

    if not isinstance(repair_response, Mapping):
        return {
            "ran": False,
            "status": "skipped",
            "skip_reason": "empty_or_truncated_response",
            "note": note,
            "note_valid": False,
            "all_passed": False,
            "input_claims_count": len(claims),
            "remaining_blocking_count": len(fallback_blocking_entries),
            "remaining_blocking_claims": fallback_blocking_entries,
            "verify_blocking_vu": [],
            "verify_non_blocking_vu": [],
            "non_blocking_style_notes": [],
            "changed_lines": [],
            "targeted_slice_note": "",
            "repair_usage": None,
            "verify_usage": None,
            "verify_source": "",
            "source_block_densities": {},
            "stt_normalizations": [],
        }

    raw_repaired = _strip_fence(str(repair_response.get("text") or ""))
    repaired_note, repaired_densities = extract_source_block_densities(raw_repaired)
    repaired_note, repaired_stt = extract_stt_normalizations(repaired_note)
    repair_usage = _record_usage(
        "targeted_repair",
        usage=repair_response.get("usage"),
        prompt_text=user_message + system_prompt,
        output_text=repaired_note,
        response=repair_response,
    )

    if repair_response.get("truncated_suspected"):
        return {
            "ran": True,
            "status": "skipped",
            "skip_reason": "empty_or_truncated_response",
            "note": note,
            "note_valid": False,
            "all_passed": False,
            "input_claims_count": len(claims),
            "remaining_blocking_count": len(fallback_blocking_entries),
            "remaining_blocking_claims": fallback_blocking_entries,
            "verify_blocking_vu": [],
            "verify_non_blocking_vu": [],
            "non_blocking_style_notes": [],
            "changed_lines": [],
            "targeted_slice_note": "",
            "repair_usage": repair_usage,
            "verify_usage": None,
            "verify_source": "",
            "source_block_densities": {},
            "stt_normalizations": [],
        }

    if not repaired_note.strip():
        return {
            "ran": True,
            "status": "skipped",
            "skip_reason": "empty_response",
            "note": note,
            "note_valid": False,
            "all_passed": False,
            "input_claims_count": len(claims),
            "remaining_blocking_count": len(fallback_blocking_entries),
            "remaining_blocking_claims": fallback_blocking_entries,
            "verify_blocking_vu": [],
            "verify_non_blocking_vu": [],
            "non_blocking_style_notes": [],
            "changed_lines": [],
            "targeted_slice_note": "",
            "repair_usage": repair_usage,
            "verify_usage": None,
            "verify_source": "",
            "source_block_densities": {},
            "stt_normalizations": [],
        }

    if has_no_topic_sentinel(repaired_note):
        return {
            "ran": True,
            "status": "rejected_no_topic",
            "note": note,
            "note_valid": False,
            "all_passed": False,
            "input_claims_count": len(claims),
            "remaining_blocking_count": len(fallback_blocking_entries),
            "remaining_blocking_claims": fallback_blocking_entries,
            "verify_blocking_vu": [],
            "verify_non_blocking_vu": [],
            "non_blocking_style_notes": [],
            "changed_lines": [],
            "targeted_slice_note": "",
            "repair_usage": repair_usage,
            "verify_usage": None,
            "verify_source": "",
            "source_block_densities": {},
            "stt_normalizations": [],
        }

    before_clean = strip_ai_supplement_boxes(note)
    after_clean = strip_ai_supplement_boxes(repaired_note)
    changed_lines = _extract_changed_note_lines(before_clean, after_clean)

    # 수리 후 변경된 줄 + 미수정 잔존 target 문장 + (source_quote 부재 항목 시) 끝줄 집약 줄만 대조한다.
    # 단, omission(누락 요약)이 1건이라도 포함되면 부분 슬라이스에서는 미수정 누락을 볼 수 없으므로 전체 노트로 대조한다.
    after_lines = after_clean.splitlines()
    after_compact = normalize_grounding_compact(after_clean)
    has_omission_claim = any(
        str(item.get("defect_type") or "").strip().lower() == "omission"
        for item in claims
    )
    if has_omission_claim:
        targeted_slice_note = after_clean
    else:
        selected_indices: set[int] = set()
        changed_stripped = {ln.strip() for ln in changed_lines if ln.strip()}
        for idx, line in enumerate(after_lines):
            if line.strip() in changed_stripped:
                selected_indices.add(idx)

        fallback_full_note = False
        line_compacts = [normalize_grounding_compact(ln) for ln in after_lines]
        offsets: list[tuple[int, int]] = []
        cursor = 0
        for lc in line_compacts:
            offsets.append((cursor, cursor + len(lc)))
            cursor += len(lc)
        joined_compact = "".join(line_compacts)

        for item in claims:
            claim_compact = normalize_grounding_compact(str(item.get("claim") or ""))
            if not claim_compact or claim_compact not in after_compact:
                continue
            matched_single = False
            for idx, line in enumerate(after_lines):
                if claim_compact in line_compacts[idx]:
                    selected_indices.add(idx)
                    matched_single = True
            if not matched_single:
                # 여러 줄에 걸친 미수정 claim이 중복 등장해도 모두 포함하도록 모든 매칭 구간을 순회한다.
                start = 0
                found_any = False
                while True:
                    pos = joined_compact.find(claim_compact, start)
                    if pos == -1:
                        break
                    found_any = True
                    end_pos = pos + len(claim_compact)
                    for idx, (s_off, e_off) in enumerate(offsets):
                        if e_off > pos and s_off < end_pos:
                            selected_indices.add(idx)
                    start = pos + 1
                if not found_any:
                    fallback_full_note = True

        if any(not str(item.get("source_quote") or "").strip() for item in claims):
            for idx, line in enumerate(after_lines):
                if "원문에서 다루지 않은 사항:" in line:
                    selected_indices.add(idx)

        selected_stripped = {
            after_lines[idx].strip() for idx in selected_indices if after_lines[idx].strip()
        }
        slice_lines = [
            after_lines[idx]
            for idx in sorted(selected_indices)
            if after_lines[idx].strip()
        ]
        for line in changed_lines:
            stripped = line.strip()
            if stripped and stripped not in selected_stripped:
                selected_stripped.add(stripped)
                slice_lines.append(line)

        if fallback_full_note or (not slice_lines and after_clean.strip()):
            targeted_slice_note = after_clean
        else:
            targeted_slice_note = (
                "[이번 패스 집중 감사 대상 구간 — 타깃 잔여 수리 문장만 검증]\n"
                + "\n".join(slice_lines)
            )

    verify_dropped: list[dict[str, Any]] = []
    try:
        verify_raw_findings, verify_usage, verify_source = _run_critic_pass_with_meta(
            transcript,
            targeted_slice_note,
            critic_fn,
            dropped_out=verify_dropped,
        )
    except Exception as exc:
        return {
            "ran": True,
            "status": "verify_error",
            "note": repaired_note,
            "note_valid": True,
            "all_passed": False,
            "input_claims_count": len(claims),
            "remaining_blocking_count": len(fallback_blocking_entries),
            "remaining_blocking_claims": fallback_blocking_entries,
            "verify_blocking_vu": [],
            "verify_non_blocking_vu": [],
            "non_blocking_style_notes": [],
            "changed_lines": changed_lines,
            "targeted_slice_note": targeted_slice_note,
            "repair_usage": repair_usage,
            "verify_usage": None,
            "verify_source": "",
            "verify_error": f"{type(exc).__name__}: {exc}",
            "source_block_densities": repaired_densities,
            "stt_normalizations": repaired_stt,
            "dropped_invalid_findings": verify_dropped,
        }

    # targeted_verify의 토큰 기록 이름을 일반 critic과 구분한다.
    verify_usage = PassUsage(
        pass_name="targeted_verify",
        usage=verify_usage.usage,
        estimated=verify_usage.estimated,
        estimated_tokens=verify_usage.estimated_tokens,
        premium=verify_usage.premium,
        role=verify_usage.role,
        requested_provider=verify_usage.requested_provider,
        requested_model=verify_usage.requested_model,
        actual_provider=verify_usage.actual_provider,
        actual_model=verify_usage.actual_model,
        billing_tier=verify_usage.billing_tier,
    )

    if verify_source == "exhausted_no_fallback":
        return {
            "ran": True,
            "status": "verify_exhausted",
            "note": repaired_note,
            "note_valid": True,
            "all_passed": False,
            "input_claims_count": len(claims),
            "remaining_blocking_count": len(fallback_blocking_entries),
            "remaining_blocking_claims": fallback_blocking_entries,
            "verify_blocking_vu": [],
            "verify_non_blocking_vu": [],
            "non_blocking_style_notes": [],
            "changed_lines": changed_lines,
            "targeted_slice_note": targeted_slice_note,
            "repair_usage": repair_usage,
            "verify_usage": verify_usage,
            "verify_source": verify_source,
            "source_block_densities": repaired_densities,
            "stt_normalizations": repaired_stt,
            "dropped_invalid_findings": verify_dropped,
        }

    if verify_raw_findings:
        if enable_grounded_critic_filter:
            verify_filter = filter_grounded_critic_findings(
                transcript,
                after_clean,
                verify_raw_findings,
                writer_source_sha256=eff_writer_sha,
                critic_source_sha256=eff_critic_sha,
            )
            verify_vu = [dict(item) for item in verify_filter["verified_ungrounded"]]
        else:
            verify_vu = [
                dict(cf)
                for cf in verify_raw_findings
                if _is_source_fidelity_critic_finding(cf)
                and str(cf.get("verdict") or "").lower() in _UNGROUNDED_VERDICTS
            ]
    else:
        verify_vu = []

    verify_blocking_vu = [
        item for item in verify_vu if _is_blocking_critic_finding(item)
    ]
    verify_non_blocking_vu = [
        item for item in verify_vu if not _is_blocking_critic_finding(item)
    ]
    non_blocking_notes = [
        _to_non_blocking_style_note(item) for item in verify_non_blocking_vu
    ]

    if not verify_blocking_vu:
        return {
            "ran": True,
            "status": "passed",
            "note": repaired_note,
            "note_valid": True,
            "all_passed": True,
            "input_claims_count": len(claims),
            "remaining_blocking_count": 0,
            "remaining_blocking_claims": [],
            "verify_blocking_vu": [],
            "verify_non_blocking_vu": verify_non_blocking_vu,
            "non_blocking_style_notes": non_blocking_notes,
            "changed_lines": changed_lines,
            "targeted_slice_note": targeted_slice_note,
            "repair_usage": repair_usage,
            "verify_usage": verify_usage,
            "verify_source": verify_source,
            "source_block_densities": repaired_densities,
            "stt_normalizations": repaired_stt,
            "dropped_invalid_findings": verify_dropped,
        }

    remaining_entries = [_to_semantic_claim_entry(item) for item in verify_blocking_vu]
    return {
        "ran": True,
        "status": "remaining_blocking",
        "note": repaired_note,
        "note_valid": True,
        "all_passed": False,
        "input_claims_count": len(claims),
        "remaining_blocking_count": len(remaining_entries),
        "remaining_blocking_claims": remaining_entries,
        "verify_blocking_vu": verify_blocking_vu,
        "verify_non_blocking_vu": verify_non_blocking_vu,
        "non_blocking_style_notes": non_blocking_notes,
        "changed_lines": changed_lines,
        "targeted_slice_note": targeted_slice_note,
        "repair_usage": repair_usage,
        "verify_usage": verify_usage,
        "verify_source": verify_source,
        "source_block_densities": repaired_densities,
        "stt_normalizations": repaired_stt,
        "dropped_invalid_findings": verify_dropped,
    }


def _run_repair_pass(
    transcript: str,
    note: str,
    gate_findings: list[Finding],
    critic_findings: list[dict],
    generate_fn: Callable[..., dict],
    *,
    prompts_dir: Path,
    source_contract_prompt: str | None = None,
    advisory_critic_findings: Sequence[Mapping[str, Any]] | None = None,
) -> tuple[str, PassUsage]:
    system_prompt = load_prompt(_REPAIR_PROMPT_NAME, prompts_dir=prompts_dir)
    if source_contract_prompt:
        system_prompt = f"{system_prompt}\n\n{source_contract_prompt}"
    findings_block = _render_findings_for_repair(gate_findings, critic_findings)
    advisory_lines = _render_critic_findings_lines(advisory_critic_findings or [])
    if not findings_block and advisory_lines:
        findings_block = (
            "(verified_ungrounded 단독 지적은 없으나, 원문 검증을 통과한 핵심 왜곡·오귀속 경고가 "
            "다수 밀집해 조건부 1회 수리를 실행합니다. 아래 [보조 수리 권고] 항목만 원문 근거 수준으로 "
            "외과적 수정하십시오.)"
        )

    user_message = (
        f"{transcript}\n\n---\n\n"
        f"[현재 노트]\n{note}\n\n---\n\n"
        f"[수리할 findings]\n{findings_block}"
    )
    if advisory_lines:
        advisory_block = "\n".join(advisory_lines)
        user_message = (
            f"{user_message}\n\n---\n\n"
            f"[보조 수리 권고 (verified_uncertain 중 핵심 왜곡·오귀속)]\n{advisory_block}"
        )

    response = generate_fn(user_message, system_prompt=system_prompt)
    repaired_note = _strip_fence(response.get("text", ""))
    usage = _record_usage(
        "repair",
        usage=response.get("usage"),
        prompt_text=user_message + system_prompt,
        output_text=repaired_note,
        response=response,
    )
    return repaired_note, usage


_LONG_DOC_SPLIT_SINGLE_SECTION_MIN_CHARS = 6_000
LONG_DOC_SPLIT_MIN_SOURCE_BYTES = 150_000
LONG_NOTE_SPLIT_MIN_SOURCE_BYTES = 100_000
# 100KB 4분할·비용 추정 경계와 10,000자 하한은 유지한 채 60KB~100KB 장문 노트의 1슬라이스 주의력 누락을 방지
LONG_NOTE_SPLIT_MID_SOURCE_BYTES = 60_000
LONG_NOTE_SPLIT_MIN_NOTE_CHARS = 10_000
LONG_NOTE_SPLIT_STANDALONE_MIN_CHARS = 14_000


class RepairSkippedError(RuntimeError):
    """수리 호출 직전에 허가·한도 사유로 수리를 생략하고 초안 노트를 보존하기 위한 신호."""

    def __init__(self, reason: str = "quota_exhausted") -> None:
        super().__init__(reason)
        self.reason = reason


def resolve_critic_split_plan(
    *,
    split_enabled: bool,
    source_bytes: int,
    note_chars: int,
    min_source_bytes: int = LONG_DOC_SPLIT_MIN_SOURCE_BYTES,
    min_source_bytes_2slice: int = LONG_NOTE_SPLIT_MIN_SOURCE_BYTES,
    min_note_chars_2slice: int = LONG_NOTE_SPLIT_MIN_NOTE_CHARS,
    min_note_chars_2slice_standalone: int = LONG_NOTE_SPLIT_STANDALONE_MIN_CHARS,
) -> tuple[bool, int, str]:
    """하네스 검수 분할 여부·최대 슬라이스 수(1·3·4)·사유 코드를 단일 정본으로 반환한다."""
    if not split_enabled:
        return False, 1, "none"
    use_mid_source_bytes = min_source_bytes_2slice == LONG_NOTE_SPLIT_MIN_SOURCE_BYTES
    if (
        (
            (
                source_bytes > min_source_bytes_2slice
                or (use_mid_source_bytes and source_bytes >= LONG_NOTE_SPLIT_MID_SOURCE_BYTES)
            )
            and note_chars >= min_note_chars_2slice
        )
        or note_chars >= min_note_chars_2slice_standalone
    ):
        return True, 4, "long_note_4slice"
    if source_bytes > min_source_bytes:
        return True, 3, "source_bytes_3slice"
    return False, 1, "none"
_LONG_DOC_CODE_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")


def _find_top_level_h2_offsets(note_text: str) -> list[int]:
    """코드 펜스 밖의 최상위 마크다운 헤딩(`## `) 시작 오프셋 목록을 반환한다."""
    offsets: list[int] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    pos = 0
    for line in note_text.splitlines(keepends=True):
        m = _LONG_DOC_CODE_FENCE_RE.match(line)
        if m:
            marker = m.group(1)
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len:
                in_fence = False
                fence_char = ""
                fence_len = 0
        elif not in_fence and line.startswith("## "):
            offsets.append(pos)
        pos += len(line)
    return offsets


def _partition_units_balanced(units: Sequence[str], target_slices: int) -> list[str]:
    """순서를 유지하면서 `units`를 최대 편차가 최소가 되도록 `target_slices`개 연속 슬라이스로 묶는다."""
    n = len(units)
    k = max(1, min(int(target_slices), n))
    if k == 1:
        return ["\n\n".join(units).strip()]

    prefix = [0]
    for unit in units:
        prefix.append(prefix[-1] + len(unit) + 2)
    total = prefix[n]

    if k == 2:
        best_i = 1
        best_score: tuple[int, int] | None = None
        for i in range(1, n):
            s1 = prefix[i]
            s2 = total - s1
            score = (abs(s1 - s2), max(s1, s2))
            if best_score is None or score < best_score:
                best_score = score
                best_i = i
        cuts = [0, best_i, n]
    elif k == 3:
        best_pair = (1, 2)
        best_score3: tuple[int, int] | None = None
        for i in range(1, n - 1):
            s1 = prefix[i]
            rem = total - s1
            mid_target = s1 + rem / 2.0
            pos = bisect_left(prefix, mid_target, i + 1, n - 1)
            for j in (pos - 1, pos):
                if not (i + 1 <= j <= n - 1):
                    continue
                s2 = prefix[j] - s1
                s3 = total - prefix[j]
                score3 = (max(s1, s2, s3) - min(s1, s2, s3), max(s1, s2, s3))
                if best_score3 is None or score3 < best_score3:
                    best_score3 = score3
                    best_pair = (i, j)
        cuts = [0, best_pair[0], best_pair[1], n]
    else:
        cuts = [0]
        cur = 0
        for remaining_slices in range(k, 1, -1):
            remaining_total = total - prefix[cur]
            target_len = remaining_total / remaining_slices
            max_end = n - (remaining_slices - 1)
            pos = bisect_left(prefix, prefix[cur] + target_len, cur + 1, max_end)
            best_end = max(cur + 1, min(pos, max_end))
            if pos - 1 >= cur + 1:
                cand_prev = pos - 1
                if abs((prefix[cand_prev] - prefix[cur]) - target_len) <= abs(
                    (prefix[best_end] - prefix[cur]) - target_len
                ):
                    best_end = cand_prev
            cuts.append(best_end)
            cur = best_end
        cuts.append(n)

    return ["\n\n".join(units[cuts[idx] : cuts[idx + 1]]).strip() for idx in range(k)]


def split_note_for_long_doc_critic(note_text: str, max_slices: int = 3) -> list[str]:
    """장문(`>150 KB`) 소스의 노트를 Critic 말단 주의력 저하 방지를 위해 균형 구간으로 분할한다.

    - 최상위 `## ` 섹션이 1개 이하이고 전체 길이가 6,000자 미만인 소형 노트는
      `[note_text]`(1슬라이스)를 조기 반환해 단일 Critic 호출 호환을 100% 보존한다.
    - 6,000자 이상 거대 블록은 `\n\n` 문단 경계로 세분화한 뒤 순서를 유지해
      `1..max_slices`개 균형 슬라이스로 패킹한다.
    """
    max_slices = max(1, int(max_slices))
    if not note_text or not note_text.strip() or max_slices == 1:
        return [note_text]

    heading_offsets = _find_top_level_h2_offsets(note_text)
    section_count = len(heading_offsets)
    # 호환성 조기 반환 가드: 단일/무헤딩 소형 노트는 무조건 1슬라이스 유지
    if section_count <= 1 and len(note_text) < _LONG_DOC_SPLIT_SINGLE_SECTION_MIN_CHARS:
        return [note_text]

    if section_count == 0:
        raw_sections = [note_text]
    else:
        raw_sections = []
        for idx in range(section_count):
            start = 0 if idx == 0 else heading_offsets[idx]
            end = heading_offsets[idx + 1] if idx + 1 < section_count else len(note_text)
            raw_sections.append(note_text[start:end])

    units: list[str] = []
    for sec in raw_sections:
        sec_stripped = sec.strip()
        if not sec_stripped:
            continue
        if len(sec_stripped) >= _LONG_DOC_SPLIT_SINGLE_SECTION_MIN_CHARS:
            paras = [p.strip() for p in re.split(r"\n{2,}", sec_stripped) if p.strip()]
            units.extend(paras)
        else:
            units.append(sec_stripped)

    if len(units) <= 1:
        return [note_text]

    return _partition_units_balanced(units, min(max_slices, len(units)))


def _is_promoted_blocking_critic_finding(item: Mapping[str, Any]) -> bool:
    return bool(
        item.get("causal_check_promoted") is True
        and _is_source_fidelity_critic_finding(item)
        and str(item.get("verdict") or "").strip().lower() in _UNGROUNDED_VERDICTS
        and _is_blocking_critic_finding(item)
    )


def _critic_finding_merge_priority(item: Mapping[str, Any]) -> tuple[int, int, int, int, int]:
    """분할 Critic 병합 우선순위: `ungrounded` > `uncertain` > 기타, 차단, 검증 신뢰도(검증됨 > 승격 > 미검증), 인용구 길이, claim 길이."""
    verdict = str(item.get("verdict") or "").strip().lower()
    if verdict in _UNGROUNDED_VERDICTS:
        verdict_rank = 2
    elif verdict == "uncertain":
        verdict_rank = 1
    else:
        verdict_rank = 0
    blocking_rank = 1 if _is_blocking_critic_finding(item) else 0
    grounding_status = str(item.get("grounding_status") or "").strip().lower()
    if grounding_status == "verified_ungrounded":
        trust_rank = 2
    elif _is_promoted_blocking_critic_finding(item):
        trust_rank = 1
    else:
        trust_rank = 0
    quote_text = str(item.get("source_quote") or "").strip() or str(
        item.get("anchor_quote") or ""
    ).strip()
    claim_len = len(normalize_grounding_compact(str(item.get("claim") or "")))
    return verdict_rank, blocking_rank, trust_rank, len(quote_text), claim_len


def _merge_dedup_critic_findings(
    findings: Sequence[Mapping[str, Any]],
    *,
    note_text: str | None = None,
) -> list[dict[str, Any]]:
    """분할 Critic 슬라이스별 finding을 `(lens, normalize_grounding_compact(claim), defect_type)` 및 원문 span 겹침으로 병합한다."""
    merged: list[dict[str, Any] | None] = []
    merged_spans: list[tuple[int, int] | None] = []
    merged_meta: list[tuple[str, bool, bool]] = []
    key_to_idx: dict[tuple[Any, ...], int] = {}
    note_index = _build_compact_with_offsets(note_text) if note_text is not None else None

    for idx, item in enumerate(findings):
        if not isinstance(item, Mapping):
            continue
        item_dict = dict(item)
        claim_text = str(item_dict.get("claim") or "")
        claim_compact = normalize_grounding_compact(claim_text)
        defect_type = str(item_dict.get("defect_type") or "").strip().lower()
        is_sf = _is_source_fidelity_critic_finding(item_dict)
        lens_key = "source_fidelity" if is_sf else _normalize_critic_lens(item_dict.get("lens"))
        dedup_key: tuple[Any, ...] = (
            (lens_key, claim_compact, defect_type)
            if claim_compact
            else (lens_key, "", defect_type, idx)
        )
        priority = _critic_finding_merge_priority(item_dict)
        is_promoted_blocking = _is_promoted_blocking_critic_finding(item_dict)
        item_span = (
            _find_claim_span_in_note(note_text, claim_text, _note_index=note_index)
            if (note_text is not None and note_index is not None and claim_compact)
            else None
        )

        target_idx = key_to_idx.get(dedup_key)
        extra_matches: list[int] = []
        if target_idx is None and item_span is not None and is_sf:
            matches: list[int] = []
            for m_idx, existing_span in enumerate(merged_spans):
                existing_item = merged[m_idx]
                if existing_item is None or existing_span is None:
                    continue
                existing_dt, existing_promoted, existing_is_sf = merged_meta[m_idx]
                if not existing_is_sf:
                    continue
                if (defect_type == "omission") != (existing_dt == "omission"):
                    continue
                same_family = (
                    existing_dt == defect_type
                    or is_promoted_blocking
                    or existing_promoted
                )
                if not same_family or not _spans_overlap_substantially(item_span, existing_span):
                    continue
                # 미검증 광범위 인용의 union halo 때문에 비겹침 승격 finding 둘이 합쳐지지 않도록 본인 span을 확인한다.
                if existing_promoted and is_promoted_blocking and note_text is not None:
                    existing_own_span = _find_claim_span_in_note(
                        note_text,
                        str(existing_item.get("claim") or ""),
                        _note_index=note_index,
                    )
                    if existing_own_span is not None and not _spans_overlap_substantially(
                        item_span, existing_own_span
                    ):
                        continue
                matches.append(m_idx)
            if matches:
                target_idx = matches[0]
                extra_matches = matches[1:]

        if target_idx is None:
            new_idx = len(merged)
            key_to_idx[dedup_key] = new_idx
            merged.append(item_dict)
            merged_spans.append(item_span)
            merged_meta.append((defect_type, is_promoted_blocking, is_sf))
        else:
            existing_item = merged[target_idx]
            assert existing_item is not None
            existing_priority = _critic_finding_merge_priority(existing_item)
            incoming_won = priority > existing_priority
            if incoming_won:
                merged[target_idx] = item_dict
                # 패배자·흡수 대상 span을 합치지 않고 승자 본인 span만 유지해 union halo 오염을 차단한다.
                merged_spans[target_idx] = item_span
                merged_meta[target_idx] = (defect_type, is_promoted_blocking, is_sf)
                key_to_idx[dedup_key] = target_idx
            if incoming_won and extra_matches:
                win_dt, win_promoted, win_is_sf = merged_meta[target_idx]
                for extra_idx in extra_matches:
                    extra_item = merged[extra_idx]
                    if extra_item is None:
                        continue
                    extra_dt, extra_promoted, extra_is_sf = merged_meta[extra_idx]
                    if not (win_is_sf and extra_is_sf):
                        continue
                    if (extra_dt == "omission") != (win_dt == "omission"):
                        continue
                    if extra_dt != win_dt and not extra_promoted and not win_promoted:
                        continue
                    win_item = merged[target_idx]
                    assert win_item is not None
                    if _critic_finding_merge_priority(extra_item) > _critic_finding_merge_priority(win_item):
                        continue
                    for k, mapped_idx in list(key_to_idx.items()):
                        if mapped_idx == extra_idx:
                            key_to_idx[k] = target_idx
                    merged[extra_idx] = None
                    merged_spans[extra_idx] = None
    return [m for m in merged if m is not None]


def _run_critic_pass_with_meta(
    transcript: str,
    note: str,
    critic_fn: Callable[[str, str], dict],
    *,
    dropped_out: list[dict[str, Any]] | None = None,
) -> tuple[list[dict], PassUsage, str]:
    critic_response = critic_fn(transcript, note)
    raw_findings = critic_response.get("findings", [])
    resp_dropped = critic_response.get("dropped_invalid_findings")
    if isinstance(resp_dropped, list) and dropped_out is not None:
        dropped_out.extend(dict(d) for d in resp_dropped if isinstance(d, Mapping))
    if not isinstance(raw_findings, list):
        raise ValueError("critic 응답 findings는 리스트여야 합니다")
    # 직접 주입된 critic_fn 등이 심은 내부 승격 플래그를 먼저 제거해 위조 우회를 차단한다.
    # 단, make_free_critic_fn이 이미 승격해 돌려준 빈 인용 pure_fabrication 항목이
    # 중복 방지(seen_claim_keys 완화)에 걸려 재승격이 막히지 않도록 분리한다.
    sanitized_findings: list[dict[str, Any]] = []
    base_for_promote: list[dict[str, Any]] = []
    stripped_flag_indices: set[int] = set()
    local_dropped: list[dict[str, Any]] = []
    for raw_idx, item in enumerate(raw_findings):
        if not isinstance(item, Mapping):
            local_dropped.append({"index": raw_idx, "reason": "not_dict"})
            continue
        item_copy = dict(item)
        was_promoted = item_copy.pop("causal_check_promoted", None) is True
        if was_promoted:
            stripped_flag_indices.add(len(sanitized_findings))
        sanitized_findings.append(item_copy)
        is_empty_promoted_pf = (
            was_promoted
            and str(item_copy.get("defect_type") or "").strip().lower() == "pure_fabrication"
            and not str(item_copy.get("source_quote") or "").strip()
            and not str(item_copy.get("anchor_quote") or "").strip()
        )
        if not is_empty_promoted_pf:
            base_for_promote.append(item_copy)
    if raw_findings and not sanitized_findings:
        if dropped_out is not None and local_dropped:
            dropped_out.extend(local_dropped)
        raise ValueError(
            f"critic findings {len(raw_findings)}건이 모두 비객체여서 검증에 실패했습니다: {local_dropped}"
        )
    if local_dropped:
        logger.warning(
            "critic 응답에서 비객체 finding %d건 제외(나머지 %d건 보존): %s",
            len(local_dropped),
            len(sanitized_findings),
            local_dropped,
        )
        if dropped_out is not None:
            dropped_out.extend(local_dropped)
    promoted_view = _promote_unsupported_causal_checks(
        transcript, note, base_for_promote, critic_response.get("causal_checks")
    )
    new_promoted = promoted_view[len(base_for_promote):]
    findings = [*sanitized_findings, *new_promoted]
    if stripped_flag_indices:
        # make_free_critic_fn이 이미 승격해 돌려준 동일 빈 인용 pure_fabrication 항목이
        # 재승격으로 중복·오탈락되지 않도록 정리한다(위조 항목은 재승격되지 않아 그대로 탈락).
        repromoted_claims = {
            normalize_grounding_compact(str(item.get("claim") or ""))
            for item in new_promoted
            if item.get("causal_check_promoted") is True
        }
        repromoted_claims.discard("")
        if repromoted_claims:
            findings = [
                item
                for idx, item in enumerate(findings)
                if not (
                    idx in stripped_flag_indices
                    and str(item.get("defect_type") or "").strip().lower() == "pure_fabrication"
                    and not str(item.get("source_quote") or "").strip()
                    and not str(item.get("anchor_quote") or "").strip()
                    and normalize_grounding_compact(str(item.get("claim") or "")) in repromoted_claims
                )
            ]
    source = str(critic_response.get("source") or "")
    usage_dict = critic_response.get("usage")
    premium = _is_premium_source(source)

    usage = _record_usage(
        "critic",
        usage=usage_dict,
        prompt_text=transcript + note,
        output_text=json.dumps(findings, ensure_ascii=False),
        premium=premium,
        response=critic_response,
        role="arbiter" if critic_response.get("role") == "arbiter" else "critic",
    )
    return findings, usage, source


def _run_critic_pass(
    transcript: str, note: str, critic_fn: Callable[[str, str], dict]
) -> tuple[list[dict], PassUsage]:
    findings, usage, _source = _run_critic_pass_with_meta(transcript, note, critic_fn)
    return findings, usage


def _run_critic_with_optional_split(
    critic_source_text: str,
    note_for_critic: str,
    critic_fn: Callable[[str, str], dict],
    *,
    split_enabled: bool,
    split_report_enabled: bool,
    report_when_single_slice: bool,
    min_source_bytes: int,
    min_source_bytes_2slice: int,
    min_note_chars_2slice: int,
    min_note_chars_2slice_standalone: int,
    dropped_out: list[dict[str, Any]] | None = None,
) -> tuple[list[dict], list[PassUsage], bool, str, dict[str, Any] | None]:
    """1차 `critic`과 `critic_recheck`가 공유하는 장문 분할 감사·중복 제거·소진 전파 헬퍼."""
    source_bytes = len(critic_source_text.encode("utf-8"))
    note_chars = len(note_for_critic)
    split_triggered, target_max_slices, split_trigger_reason = resolve_critic_split_plan(
        split_enabled=split_enabled,
        source_bytes=source_bytes,
        note_chars=note_chars,
        min_source_bytes=min_source_bytes,
        min_source_bytes_2slice=min_source_bytes_2slice,
        min_note_chars_2slice=min_note_chars_2slice,
        min_note_chars_2slice_standalone=min_note_chars_2slice_standalone,
    )
    slices = (
        split_note_for_long_doc_critic(note_for_critic, max_slices=target_max_slices)
        if split_triggered
        else [note_for_critic]
    )
    usages: list[PassUsage] = []
    partial_exhausted = False
    completed_slices = 0
    if len(slices) >= 2:
        collected_findings: list[dict] = []
        slice_sources: list[str] = []
        total_slices = len(slices)
        for idx, slice_text in enumerate(slices, start=1):
            slice_note = f"[이번 패스 집중 감사 대상 구간 {idx}/{total_slices}]\n{slice_text}"
            slice_dropped: list[dict[str, Any]] = []
            slice_findings, slice_usage, slice_source = _run_critic_pass_with_meta(
                critic_source_text, slice_note, critic_fn, dropped_out=slice_dropped
            )
            if slice_dropped and dropped_out is not None:
                for entry in slice_dropped:
                    tagged = dict(entry)
                    tagged.setdefault("slice_index", idx)
                    dropped_out.append(tagged)
            usages.append(slice_usage)
            if slice_source == "exhausted_no_fallback":
                partial_exhausted = True
                break
            completed_slices += 1
            if slice_source:
                slice_sources.append(slice_source)
            collected_findings.extend(slice_findings)
        raw_findings_before_dedup = len(collected_findings)
        raw_critic_findings = _merge_dedup_critic_findings(
            collected_findings, note_text=note_for_critic
        )
        merged_source = (
            "exhausted_no_fallback"
            if partial_exhausted
            else ",".join(dict.fromkeys(slice_sources))
        )
        split_report: dict[str, Any] | None = {
            "enabled": bool(split_report_enabled),
            "triggered": True,
            "trigger_reason": split_trigger_reason,
            "max_slices": target_max_slices,
            "min_source_bytes": int(min_source_bytes),
            "min_source_bytes_2slice": int(min_source_bytes_2slice),
            "min_note_chars_2slice": int(min_note_chars_2slice),
            "min_note_chars_2slice_standalone": int(min_note_chars_2slice_standalone),
            "source_bytes": source_bytes,
            "note_chars": note_chars,
            "slice_count": len(slices),
            "slice_chars": [len(s) for s in slices],
            "completed_slices": completed_slices,
            "partial_exhausted": partial_exhausted,
            "raw_findings_before_dedup": raw_findings_before_dedup,
            "raw_findings_after_dedup": len(raw_critic_findings),
        }
        return raw_critic_findings, usages, partial_exhausted, merged_source, split_report

    raw_critic_findings, critic_usage, single_source = _run_critic_pass_with_meta(
        critic_source_text, note_for_critic, critic_fn, dropped_out=dropped_out
    )
    usages.append(critic_usage)
    if single_source == "exhausted_no_fallback":
        partial_exhausted = True
    else:
        completed_slices = 1
    raw_findings_before_dedup = len(raw_critic_findings)
    split_report = None
    if report_when_single_slice:
        fallback_reason = (
            f"{split_trigger_reason}_single_slice_fallback"
            if split_triggered
            else "none"
        )
        split_report = {
            "enabled": split_enabled,
            "triggered": False,
            "trigger_reason": fallback_reason,
            "max_slices": target_max_slices,
            "min_source_bytes": int(min_source_bytes),
            "min_source_bytes_2slice": int(min_source_bytes_2slice),
            "min_note_chars_2slice": int(min_note_chars_2slice),
            "min_note_chars_2slice_standalone": int(min_note_chars_2slice_standalone),
            "source_bytes": source_bytes,
            "note_chars": note_chars,
            "slice_count": 1,
            "slice_chars": [note_chars],
            "completed_slices": completed_slices,
            "partial_exhausted": partial_exhausted,
            "raw_findings_before_dedup": raw_findings_before_dedup,
            "raw_findings_after_dedup": len(raw_critic_findings),
        }
    return raw_critic_findings, usages, partial_exhausted, single_source, split_report


def _extract_plan_topic_items(topics_list: list) -> list[tuple[str, list[str]]]:
    """topic마다 `(제목, key_numbers + proper_nouns)` 쌍을 뽑는다.

    plan은 topic별 수치·고유명사를 이미 내놓는데 게이트는 제목만 쓰고 이 둘을
    버려왔다. 완전성을 이름이 아니라 내용으로 재려면 이 값이 게이트까지 가야 한다.
    """
    out: list[tuple[str, list[str]]] = []
    for topic in topics_list:
        if not isinstance(topic, dict):
            continue
        title = str(topic.get("title") or "").strip()
        if not title:
            continue
        items = collect_plan_topic_keywords(topic)
        out.append((title, items))
    return out


def _extract_plan_topic_labels(topics_list: list) -> list[str]:
    """plan JSON의 topics 리스트에서 topic **라벨** 리스트를 뽑는다.

    반환 리스트 길이는 `len(topics_list)`와 **정확히 일치**한다(lockstep) —
    title이 없거나 비어 있거나 항목이 비-dict여도 drop하지 않고
    `(topic #N, 제목 없음)` placeholder를 부여한다. 그렇지 않으면
    `plan_topic_count`(전체 개수)와 이름 리스트 길이가 발산해, 하필 결측
    topic이 전부 title-less일 때 `check_completeness`가 missing==[]로
    카운트-only 폴백해 T3 수정이 무력화된다.

    placeholder를 실제로 커버 판정에 쓰면 우연 매칭 위험이 있으나,
    `_topic_covered`는 토큰 집합 기반이라 "제목 없음" placeholder는 실제
    노트 섹션 제목과 토큰이 거의 겹치지 않아 자연히 "누락"으로 표면화된다
    (원하는 동작 — 제목 없는 topic도 커버 여부를 사람이 확인하도록).
    """
    labels: list[str] = []
    divergence_seen = False
    for idx, topic in enumerate(topics_list):
        title = topic.get("title") if isinstance(topic, dict) else None
        if isinstance(title, str) and title.strip():
            labels.append(title.strip())
        else:
            divergence_seen = True
            labels.append(f"(topic #{idx + 1}, 제목 없음)")
    if divergence_seen:
        logger.info(
            "plan topics 중 title 누락 항목을 placeholder로 대체했습니다"
            "(count=%d, lockstep 유지) — repair 완전성 판정이 카운트-only로 "
            "폴백하지 않도록 함",
            len(topics_list),
        )
    return labels


def run_harness(
    transcript: str,
    generate_fn: Callable[..., dict],
    *,
    plan: bool = False,
    critic_fn: Callable[[str, str], dict] | None = None,
    repair_budget: int = 0,
    initial_note: str | None = None,
    plan_topic_count_override: int | None = None,
    plan_topics_override: list[str] | None = None,
    prompts_dir: Path = DEFAULT_PROMPTS_DIR,
    plan_prompt_override: str | None = None,
    synthesis_prompt_override: str | None = None,
    synthesis_with_plan_prompt_override: str | None = None,
    require_source_block_densities: bool = False,
    copy_quality_report_enabled: bool = True,
    sentence_quality_report_enabled: bool | None = None,
    source_contract_prompt: str | None = None,
    contract_findings_fn: Callable[[str], list[Finding]] | None = None,
    timeline_source: str | None = None,
    primary_source_text: str | None = None,
    enumeration_source_text: str | None = None,
    enable_grounded_critic_filter: bool = False,
    enable_long_doc_split_critic: bool = False,
    long_doc_split_min_source_bytes: int = LONG_DOC_SPLIT_MIN_SOURCE_BYTES,
    long_note_split_min_source_bytes: int = LONG_NOTE_SPLIT_MIN_SOURCE_BYTES,
    long_note_split_min_note_chars: int = LONG_NOTE_SPLIT_MIN_NOTE_CHARS,
    long_note_split_standalone_min_chars: int = LONG_NOTE_SPLIT_STANDALONE_MIN_CHARS,
    can_run_repair_fn: Callable[[list[Finding], list[dict]], bool] | None = None,
    repair_generate_fn: Callable[..., dict] | None = None,
    critic_source_override: str | None = None,
    recheck_critic_after_repair: bool = False,
    max_semantic_repair_rounds: int = 0,
    enable_targeted_residual_finalization: bool = False,
) -> HarnessResult:
    """전사(또는 기존 노트)로부터 계측형 하네스 전체 파이프를 실행한다.

    Args:
        transcript: 전사 원문.
        timeline_source: 합성 소스가 설명란 같은 다른 입력을 함께 실을 때의
            원래 전사. 타임스탬프 대조·구조 표지 계수·밀도 판정은 이것만 본다.
            None이면 `transcript` 전체가 전사다.
        generate_fn: `(prompt, *, system_prompt) -> dict` 콜러블(free_llm.generate
            형태 dict를 반환). plan/synthesis/repair 패스에서 재사용된다.
        plan: True면 Plan 패스를 먼저 실행하고 완전성 게이트의 하한 계약으로
            쓴다. `initial_note`가 주어지면 이 값과 무관하게 plan/synthesis는
            건너뛴다.
        critic_fn: `(transcript, note) -> dict` 콜러블. None이면 critic 패스
            생략.
        repair_budget: repair 재시도 예산(회). 트리거성 finding이 남아 있는데
            예산이 소진되면 `verified=False`로 전파.
        initial_note: 주어지면 plan+synthesis를 건너뛰고 이 노트로 게이트부터
            시작한다(V0+G/V2/V3처럼 기존 노트에서 파생하는 변형용).
        plan_topic_count_override: `initial_note` 경로에서 완전성 게이트가
            참조할 plan topics 수를 명시적으로 넘길 때 사용(예: V2/V3가
            V1의 저장된 plan JSON에서 topic 수를 로드해 넘기는 경우).
        plan_topics_override: `initial_note` 경로에서 완전성 게이트가 결측
            topic 이름을 계산할 때 참조할 plan topic 제목 리스트. `plan_topic_count_override`와 함께 쓰인다 —
            개수만 있고 이름이 없으면 게이트는 카운트 기반 detail로 폴백한다
            (`note_validate.check_completeness` 참조).
        prompts_dir: 프롬프트 파일을 찾을 루트 디렉토리(기본: 리포 `prompts/`).
        plan_prompt_override: 후보 계측에서 plan prompt만 바꿔 끼운다.
        synthesis_prompt_override: 계측에서 synthesis prompt 후보만 바꿔 끼운다.
            plan/critic/repair와 구조 profile은 `prompts_dir`의 프로덕션 계약을
            그대로 유지하므로 prompt A/B가 다른 하네스를 비교하지 않게 한다.
        synthesis_with_plan_prompt_override: 후보 plan schema에 맞춘 addendum만
            바꿔 끼운다. critic/repair와 구조 profile은 그대로 유지한다.
        require_source_block_densities: True면 합성 출력 첫 줄의 세 블록 등급
            표식을 요구하고 누락/형식 오류를 fail-closed한다.
        copy_quality_report_enabled: grammar/humanizer/source-fidelity
            세 report-only 축. 꺼도 노트·gate·repair·verified·coverage 입력은
            바뀌지 않는다.
        sentence_quality_report_enabled: 이전 호출자 호환 별칭. 명시하면
            `copy_quality_report_enabled`를 덮어쓰며 단일 축을 되살리지는 않는다.

    Returns:
        HarnessResult — 최종 노트(메타 헤더 미포함), 품질메타, findings,
        토큰 집계, verified bool.
    """
    if sentence_quality_report_enabled is not None:
        copy_quality_report_enabled = sentence_quality_report_enabled
    structure_profile = "functional"
    passes_run: list[str] = []
    pass_usages: list[PassUsage] = []
    writer_call_count = 0
    critic_call_count = 0
    plan_topic_count: int | None = plan_topic_count_override
    plan_topics: list[str] | None = plan_topics_override
    plan_topic_items: list[tuple[str, list[str]]] = []
    # §B — 라벨 나열(D1)이면 topic 1:1 섹션 계약을 적용하지 않는다.
    if timeline_source is None and enumeration_source_text is not None:
        structure_source = enumeration_source_text
    else:
        if timeline_source is not None:
            structure_base = strip_quoted_source_blocks(timeline_source)
            structure_isolated = False
        elif primary_source_text is not None:
            structure_base = primary_source_text
            structure_isolated = True
        else:
            structure_base = strip_quoted_source_blocks(transcript)
            structure_isolated = False
        structure_source = strip_supplementary_ocr_blocks(
            structure_base, primary_already_isolated=structure_isolated
        )
    enforce_topic_sections = classify_source_density(structure_source) != "D1"
    source_block_densities: dict[str, str] = {}
    stt_normalizations: list[dict[str, str]] = []
    writer_source_sha256 = hashlib.sha256(transcript.encode("utf-8")).hexdigest()
    critic_source_sha256: str | None = None

    def _build_no_topic_result(
        *,
        result_note: str,
        result_findings: Sequence[Finding],
        base_meta: Mapping[str, object],
        no_topic_reason: str,
        cur_repair_iterations: Sequence[dict[str, object]] = (),
        cur_grounding_flags: int = 0,
        cur_critic_findings: Sequence[dict] = (),
        cur_critic_source_sha256: str | None = None,
        cur_grounding_filter_report: dict[str, Any] | None = None,
        cur_critic_split_report: dict[str, Any] | None = None,
        cur_verified_ungrounded: Sequence[dict[str, Any]] = (),
        cur_verified_uncertain: Sequence[dict[str, Any]] = (),
        cur_rejected_critic: Sequence[dict[str, Any]] = (),
        cur_repair_skipped_reason: str | None = None,
        cur_critic_recheck: dict[str, Any] | None = None,
        cur_critic_recheck_history: Sequence[dict[str, Any]] = (),
        cur_critic_recheck_stop_reason: str | None = None,
        cur_non_blocking_style_notes: Sequence[dict[str, Any]] = (),
        cur_dropped_invalid_findings: Sequence[dict[str, Any]] = (),
    ) -> HarnessResult:
        meta_out: dict[str, object] = dict(base_meta)
        meta_out.update(
            {
                "no_topic": True,
                "no_topic_reason": no_topic_reason,
                "grounding_flags": cur_grounding_flags,
                "grounding_repair_attempted": 0,
                "writer_call_count": writer_call_count,
                "critic_call_count": critic_call_count,
                "repair_call_count": len(cur_repair_iterations),
                "grounding_advisory_repair_attempted": 0,
                "advisory_repair_findings_count": 0,
                "dense_uncertain_repair_triggered": False,
                "post_repair_residual_findings": [],
                "post_repair_residual_count": 0,
                "post_repair_residual_suspect_findings": [],
                "post_repair_residual_suspect_count": 0,
                "post_repair_source_quote_drops": [],
                "post_repair_source_quote_drop_count": 0,
                "critic_findings": list(cur_critic_findings),
                "passes_run": passes_run,
                "verified": False,
                "plan_topics": list(plan_topics) if plan_topics is not None else None,
                "source_block_densities": source_block_densities,
                "stt_normalizations": list(stt_normalizations),
                "repair_iterations": list(cur_repair_iterations),
                "writer_source_sha256": writer_source_sha256,
                "critic_source_sha256": cur_critic_source_sha256,
                "copy_quality_report_enabled": copy_quality_report_enabled,
                "coverage_input_sha256": coverage_input_sha256(result_note),
            }
        )
        if cur_grounding_filter_report is not None:
            meta_out["critic_grounding_filter"] = cur_grounding_filter_report
            meta_out["verified_ungrounded_findings"] = list(cur_verified_ungrounded)
            meta_out["verified_uncertain_findings"] = list(cur_verified_uncertain)
            meta_out["rejected_critic_findings"] = list(cur_rejected_critic)
        if cur_critic_split_report is not None:
            meta_out["critic_split"] = cur_critic_split_report
        if cur_critic_recheck is not None:
            meta_out["critic_recheck"] = cur_critic_recheck
            meta_out["critic_recheck_history"] = list(cur_critic_recheck_history)
        if cur_critic_recheck_stop_reason is not None:
            meta_out["critic_recheck_stop_reason"] = cur_critic_recheck_stop_reason
        if cur_non_blocking_style_notes:
            meta_out["non_blocking_style_notes"] = list(cur_non_blocking_style_notes)
        if cur_repair_skipped_reason is not None:
            meta_out["repair_skipped_reason"] = cur_repair_skipped_reason
        if cur_dropped_invalid_findings:
            meta_out["dropped_invalid_findings"] = list(cur_dropped_invalid_findings)
            meta_out["dropped_invalid_finding_count"] = len(cur_dropped_invalid_findings)
        return HarnessResult(
            note=result_note,
            meta=meta_out,
            findings=list(result_findings),
            tokens=_summarize_tokens(pass_usages),
            verified=False,
            passes_run=passes_run,
        )

    if initial_note is not None:
        note = initial_note
    else:
        plan_json: dict | None = None
        if plan:
            plan_json, plan_usage = _run_plan_pass(
                transcript,
                generate_fn,
                prompts_dir=prompts_dir,
                plan_prompt_override=plan_prompt_override,
                segment_source=timeline_source,
                primary_source_text=primary_source_text,
                enumeration_source_text=enumeration_source_text,
            )
            passes_run.append("plan")
            pass_usages.append(plan_usage)
            writer_call_count += 1
            topics_list = plan_json.get("topics", [])
            if not topics_list:
                plan_no_topic_reason = (
                    str(plan_json.get("no_topic_reason") or "").strip()
                    or "plan 단계에서 추출된 주제 없음"
                )
                sentinel_note = f"{NO_TOPIC_SENTINEL}\n사유: {plan_no_topic_reason}\n"
                return _build_no_topic_result(
                    result_note=sentinel_note,
                    result_findings=[Finding(kind="no_topic", detail=plan_no_topic_reason)],
                    base_meta={},
                    no_topic_reason=plan_no_topic_reason,
                )
            plan_topic_count = len(topics_list)
            # 기존 코드는 여기서
            # len()만 취하고 topics_list 자체를 버려 repair가 어느 topic이
            # 빠졌는지 알 방법이 없었다. title을 뽑아 완전성 게이트까지
            # 관통시킨다. title 없는 항목을 drop하면 count와 리스트
            # 길이가 발산해, 하필 결측 topic이 전부 title-less면 missing==[]로
            # 카운트-only 폴백해 수정이 무력화된다 — placeholder로 lockstep 유지.
            plan_topics = _extract_plan_topic_labels(topics_list)
            plan_topic_items = _extract_plan_topic_items(topics_list)

        note, synthesis_usage = _run_synthesis_pass(
            transcript,
            generate_fn,
            plan=plan_json,
            prompts_dir=prompts_dir,
            structure_profile=structure_profile,
            synthesis_prompt_override=synthesis_prompt_override,
            synthesis_with_plan_prompt_override=synthesis_with_plan_prompt_override,
            source_contract_prompt=source_contract_prompt,
        )
        passes_run.append("synthesis")
        pass_usages.append(synthesis_usage)
        writer_call_count += 1

    note, source_block_densities = extract_source_block_densities(note)
    note, stt_normalizations = extract_stt_normalizations(note)
    no_topic_early = has_no_topic_sentinel(note)
    if (not no_topic_early) and require_source_block_densities and set(source_block_densities) != {
        "body",
        "author_comments",
        "ocr",
    }:
        raise HarnessError(
            "text_post 합성 출력에 source-block-density 세 블록 등급이 "
            "없거나 형식이 올바르지 않습니다"
        )

    gate_result = run_gates(
        note,
        transcript,
        plan_topic_count=plan_topic_count,
        plan_topics=plan_topics,
        plan_topic_items=plan_topic_items,
        enforce_topic_sections=enforce_topic_sections,
        structure_profile=structure_profile,
        timeline_source=timeline_source,
        primary_source_text=primary_source_text,
        enumeration_source_text=enumeration_source_text,
    )
    passes_run.append("gate")
    note = gate_result.note
    if any(f.kind == "no_topic" for f in gate_result.findings):
        no_topic_reason = extract_no_topic_reason(note)
        return _build_no_topic_result(
            result_note=note,
            result_findings=gate_result.findings,
            base_meta=gate_result.meta,
            no_topic_reason=no_topic_reason,
        )

    contract_findings = contract_findings_fn(note) if contract_findings_fn else []
    gate_result.meta["source_contract_omissions"] = [finding.detail for finding in contract_findings]

    critic_findings: list[dict] = []
    critic_findings_for_copy_report: list[dict] = []
    critic_findings_count = 0
    grounding_filter_report: dict[str, Any] | None = None
    critic_split_report: dict[str, Any] | None = None
    critic_exhausted_no_fallback = False
    verified_ungrounded_findings: list[dict[str, Any]] = []
    verified_uncertain_findings: list[dict[str, Any]] = []
    rejected_critic_findings: list[dict[str, Any]] = []
    dropped_invalid_critic_findings: list[dict[str, Any]] = []
    if critic_fn is not None:
        critic_source_text = transcript if critic_source_override is None else critic_source_override
        critic_source_sha256 = hashlib.sha256(critic_source_text.encode("utf-8")).hexdigest()
        if writer_source_sha256 != critic_source_sha256:
            raise HarnessError(
                "Writer-Critic 입력 소스 SHA-256 불일치(fail-closed): "
                f"writer={writer_source_sha256} != critic={critic_source_sha256}"
            )
        note_for_critic = strip_ai_supplement_boxes(note)
        split_enabled = bool(enable_grounded_critic_filter and enable_long_doc_split_critic)
        (
            raw_critic_findings,
            critic_usages,
            critic_partial_exhausted,
            _critic_source,
            critic_split_report,
        ) = _run_critic_with_optional_split(
            critic_source_text,
            note_for_critic,
            critic_fn,
            split_enabled=split_enabled,
            split_report_enabled=bool(enable_long_doc_split_critic),
            report_when_single_slice=bool(enable_grounded_critic_filter or enable_long_doc_split_critic),
            min_source_bytes=long_doc_split_min_source_bytes,
            min_source_bytes_2slice=long_note_split_min_source_bytes,
            min_note_chars_2slice=long_note_split_min_note_chars,
            min_note_chars_2slice_standalone=long_note_split_standalone_min_chars,
            dropped_out=dropped_invalid_critic_findings,
        )
        pass_usages.extend(critic_usages)
        critic_call_count += len(critic_usages)
        if critic_partial_exhausted:
            critic_exhausted_no_fallback = True
        critic_findings_for_copy_report = list(raw_critic_findings)
        if enable_grounded_critic_filter:
            grounding_filter_report = filter_grounded_critic_findings(
                transcript,
                note_for_critic,
                raw_critic_findings,
                writer_source_sha256=writer_source_sha256,
                critic_source_sha256=critic_source_sha256,
            )
            verified_ungrounded_findings = [
                dict(item) for item in grounding_filter_report["verified_ungrounded"]
            ]
            verified_uncertain_findings = [
                dict(item) for item in grounding_filter_report["verified_uncertain"]
            ]
            rejected_critic_findings = [
                dict(item) for item in grounding_filter_report["rejected_unverified"]
            ]
            # Stage 2 ④: 오직 검증된 verified_ungrounded만 수리 트리거 및 verified 판정에 반영
            critic_findings = [dict(item) for item in verified_ungrounded_findings]
        else:
            critic_findings = [
                cf for cf in raw_critic_findings if _is_source_fidelity_critic_finding(cf)
            ]
        passes_run.append("critic")
        critic_findings_count = len(critic_findings)

    advisory_uncertain_findings: list[dict[str, Any]] = [
        dict(item)
        for item in verified_uncertain_findings
        if str(item.get("defect_type") or "").strip().lower() in _CORE_UNCERTAIN_DEFECT_TYPES
    ]
    dense_uncertain_repair_triggered = (
        enable_grounded_critic_filter
        and (not critic_exhausted_no_fallback)
        and len(verified_ungrounded_findings) == 0
        and len(verified_uncertain_findings) >= _DENSE_UNCERTAIN_MIN_TOTAL
        and len(advisory_uncertain_findings) >= _DENSE_UNCERTAIN_MIN_CORE
    )
    needs_dense_uncertain_repair = dense_uncertain_repair_triggered

    blocking_critic_findings = [
        cf for cf in critic_findings if _is_blocking_critic_finding(cf)
    ]
    non_blocking_critic_findings = [
        cf for cf in critic_findings if not _is_blocking_critic_finding(cf)
    ]
    findings = [*gate_result.findings, *contract_findings]
    has_no_topic_finding = any(f.kind == "no_topic" for f in findings)
    verified = (
        (not has_no_topic_finding)
        and (not critic_exhausted_no_fallback)
        and (not _repair_findings_trigger(findings, blocking_critic_findings))
        and (not needs_dense_uncertain_repair)
    )
    needs_style_note_repair = (
        bool(non_blocking_critic_findings)
        and (not has_no_topic_finding)
        and (not critic_exhausted_no_fallback)
    )

    remaining_budget = repair_budget
    total_repair_calls = 0
    critic_repair_attempted_count = 0
    advisory_repair_attempted_count = 0
    pending_advisory_findings = list(advisory_uncertain_findings)
    attempted_advisory_findings: list[dict[str, Any]] = []
    last_attempted_blocking_keys: set[str] = set()
    post_repair_residual_findings: list[dict[str, Any]] = []
    post_repair_residual_suspect_findings: list[dict[str, Any]] = []
    post_repair_source_quote_drops: list[dict[str, Any]] = []
    # 1회차 수리 직전 원본과 투입된 근거성 지적을 고정해 2회차 복원 여부를 검증한다.
    drop_check_baseline_note = note
    drop_check_findings: list[dict[str, Any]] = (
        [
            *[dict(item) for item in verified_ungrounded_findings],
            *[dict(item) for item in advisory_uncertain_findings],
        ]
        if enable_grounded_critic_filter
        else [dict(cf) for cf in critic_findings]
    )
    repair_skipped_reason: str | None = None
    # 회차마다 무엇이 남았는지 기록한다. 이게 없으면 "예산을 늘리면
    # 수렴하는가"를 물을 수가 없다 — 지금까지는 마지막 상태만 남고 과정이 버려졌다.
    repair_iterations: list[dict[str, object]] = []
    active_repair_generate_fn = repair_generate_fn or generate_fn
    while (
        (not verified or needs_style_note_repair)
        and remaining_budget > 0
        and not critic_exhausted_no_fallback
        and not has_no_topic_finding
    ):
        repair_check_critic_findings = (
            critic_findings if critic_findings else pending_advisory_findings
        )
        if can_run_repair_fn is not None and not can_run_repair_fn(
            findings, repair_check_critic_findings
        ):
            repair_skipped_reason = "quota_exhausted"
            break
        _repair_started = time.monotonic()
        _findings_before = sorted({f.kind for f in findings})
        try:
            note, repair_usage = _run_repair_pass(
                transcript,
                note,
                findings,
                critic_findings,
                active_repair_generate_fn,
                prompts_dir=prompts_dir,
                source_contract_prompt=source_contract_prompt,
                advisory_critic_findings=pending_advisory_findings,
            )
        except RepairSkippedError as exc:
            repair_skipped_reason = exc.reason
            break
        passes_run.append("repair")
        pass_usages.append(repair_usage)
        remaining_budget -= 1
        total_repair_calls += 1

        repaired_note, repaired_densities = extract_source_block_densities(note)
        repaired_note, repaired_stt_normalizations = extract_stt_normalizations(repaired_note)
        note = repaired_note
        if repaired_stt_normalizations:
            stt_normalizations = _merge_stt_normalizations(
                stt_normalizations, repaired_stt_normalizations
            )
        if repaired_densities and not has_no_topic_sentinel(note):
            if source_block_densities and repaired_densities != source_block_densities:
                raise HarnessError("repair가 source-block-density 판정을 바꿨습니다")
            source_block_densities = repaired_densities

        gate_result = run_gates(
            note,
            transcript,
            plan_topic_count=plan_topic_count,
            plan_topics=plan_topics,
            plan_topic_items=plan_topic_items,
            enforce_topic_sections=enforce_topic_sections,
            structure_profile=structure_profile,
            timeline_source=timeline_source,
            primary_source_text=primary_source_text,
            enumeration_source_text=enumeration_source_text,
        )
        passes_run.append("gate")
        note = gate_result.note
        if any(f.kind == "no_topic" for f in gate_result.findings):
            no_topic_reason = extract_no_topic_reason(note)
            repair_iterations.append({
                "iteration": len(repair_iterations) + 1,
                "before": _findings_before,
                "after": sorted({f.kind for f in gate_result.findings}),
                "after_detail": [f"{f.kind}: {f.detail[:120]}" for f in gate_result.findings],
                "post_repair_residual_count": 0,
                "post_repair_residual_suspect_count": 0,
                "post_repair_source_quote_drop_count": 0,
                "verified": False,
                "seconds": round(time.monotonic() - _repair_started, 1),
            })
            return _build_no_topic_result(
                result_note=note,
                result_findings=gate_result.findings,
                base_meta=gate_result.meta,
                no_topic_reason=no_topic_reason,
                cur_repair_iterations=repair_iterations,
                cur_grounding_flags=critic_findings_count,
                cur_critic_findings=critic_findings_for_copy_report,
                cur_critic_source_sha256=critic_source_sha256,
                cur_grounding_filter_report=grounding_filter_report,
                cur_critic_split_report=critic_split_report,
                cur_verified_ungrounded=verified_ungrounded_findings,
                cur_verified_uncertain=verified_uncertain_findings,
                cur_rejected_critic=rejected_critic_findings,
                cur_repair_skipped_reason=repair_skipped_reason,
                cur_dropped_invalid_findings=dropped_invalid_critic_findings,
            )
        contract_findings = contract_findings_fn(note) if contract_findings_fn else []
        gate_result.meta["source_contract_omissions"] = [
            finding.detail for finding in contract_findings
        ]
        if pending_advisory_findings:
            attempted_advisory_findings = list(pending_advisory_findings)
        residual_vu = (
            detect_post_repair_residual_claims(
                transcript,
                note,
                verified_ungrounded_findings,
            )
            if verified_ungrounded_findings
            else []
        )
        residual_adv = (
            detect_post_repair_residual_claims(
                transcript,
                note,
                attempted_advisory_findings,
                safe_advisory_only=True,
            )
            if attempted_advisory_findings
            else []
        )
        seen_residual_keys = {
            (r["match_kind"], r["target"], r["line"]) for r in residual_vu
        }
        vu_offset = len(verified_ungrounded_findings)
        all_residual_findings = list(residual_vu)
        for adv_item in residual_adv:
            rkey = (adv_item["match_kind"], adv_item["target"], adv_item["line"])
            if rkey in seen_residual_keys:
                continue
            seen_residual_keys.add(rkey)
            merged_adv = dict(adv_item)
            merged_adv["finding_index"] = vu_offset + int(adv_item["finding_index"])
            all_residual_findings.append(merged_adv)
        note_lines = note.splitlines()
        post_repair_residual_findings = []
        post_repair_residual_suspect_findings = []
        for item in all_residual_findings:
            line_idx = int(item.get("line") or 0) - 1
            raw_line = (
                note_lines[line_idx]
                if 0 <= line_idx < len(note_lines)
                else str(item.get("excerpt") or "")
            )
            if classify_post_repair_residual(item, raw_line=raw_line) == "suspect":
                post_repair_residual_suspect_findings.append(item)
            else:
                post_repair_residual_findings.append(item)
        residual_gate_findings = [
            Finding(
                kind="post_repair_residual",
                detail=(
                    f"[{item['section_kind']} L{item['line']}] "
                    f"{item['match_kind']}: {item['target']} — "
                    "지적된 원문 미존재 표기·주장이 수리 후에도 잔존합니다"
                ),
                context=str(item.get("excerpt") or ""),
            )
            for item in post_repair_residual_findings
        ] + [
            Finding(
                kind="post_repair_residual_suspect",
                detail=(
                    f"[{item['section_kind']} L{item['line']}] "
                    f"{item['match_kind']}: {item['target']} — "
                    "잠정 의심 잔존 후보(비차단 참고)"
                ),
                context=str(item.get("excerpt") or ""),
            )
            for item in post_repair_residual_suspect_findings
        ]
        post_repair_source_quote_drops = detect_post_repair_source_quote_drops(
            transcript,
            drop_check_baseline_note,
            note,
            drop_check_findings,
        )
        drop_gate_findings = [
            Finding(
                kind="post_repair_source_quote_drop",
                detail=(
                    "수리 후 원문 실재 사실이 삭제되었습니다 — 문장 전체를 지우지 말고 "
                    "올바른 주체·공동 조건·범위로 재배치·복원하십시오. "
                    f"유실 토큰: {', '.join(item['missing_tokens'])} / "
                    f"원문 인용: \"{item['source_quote'][:160]}\""
                ),
                context=str(item.get("claim") or "")[:160],
            )
            for item in post_repair_source_quote_drops
        ]
        findings = [
            *gate_result.findings,
            *contract_findings,
            *residual_gate_findings,
            *drop_gate_findings,
        ]

        # repair는 1회만 신뢰하고 critic은 재실행하지 않는다(모듈 docstring
        # "Critic 재실행 없음") — 게이트 트리거만으로 재판정한다. critic
        # findings는 repair 시도에 반영을 "시도"한 것이지 해소가 검증된 것이
        # 아니므로, 해소(resolved)가 아니라 시도(repair_attempted)로만 기록한다
        # (검증 없는 성공 신호 위장 방지).
        if critic_findings:
            critic_repair_attempted_count = len(critic_findings)
        if pending_advisory_findings:
            advisory_repair_attempted_count = len(pending_advisory_findings)
        last_attempted_blocking_keys |= {
            claim_key
            for item in (*critic_findings, *pending_advisory_findings)
            if _is_blocking_critic_finding(item)
            and (claim_key := normalize_grounding_compact(str(item.get("claim") or "")))
        }
        critic_findings = []
        pending_advisory_findings = []
        needs_dense_uncertain_repair = False
        needs_style_note_repair = False
        has_no_topic_finding = any(f.kind == "no_topic" for f in findings)
        verified = (not has_no_topic_finding) and (
            not _repair_findings_trigger(findings, critic_findings)
        )
        repair_iterations.append({
            "iteration": len(repair_iterations) + 1,
            "before": _findings_before,
            "after": sorted({f.kind for f in findings}),
            "after_detail": [f"{f.kind}: {f.detail[:120]}" for f in findings],
            "post_repair_residual_count": len(post_repair_residual_findings),
            "post_repair_residual_suspect_count": len(post_repair_residual_suspect_findings),
            "post_repair_source_quote_drop_count": len(post_repair_source_quote_drops),
            "verified": verified,
            "seconds": round(time.monotonic() - _repair_started, 1),
        })
        if (
            recheck_critic_after_repair
            and critic_fn is not None
            and (critic_repair_attempted_count > 0 or advisory_repair_attempted_count > 0)
        ):
            # 1차 critic 지적을 반영한 repair#1 직후에는 residual 등으로 repair#2를 먼저
            # 돌리지 않고 즉시 critic_recheck 루프로 넘긴다(재검수 회차는 max_semantic_repair_rounds 기준).
            break

    critic_recheck_report: dict[str, Any] | None = None
    critic_recheck_history: list[dict[str, Any]] = []
    critic_recheck_stop_reason: str | None = None
    targeted_finalization_report: dict[str, Any] | None = None
    unfixed_semantic_claims: list[dict[str, str]] = []
    non_blocking_style_notes: list[dict[str, Any]] = []
    any_critic_repair_attempted = (
        critic_repair_attempted_count > 0 or advisory_repair_attempted_count > 0
    )
    if (
        recheck_critic_after_repair
        and critic_fn is not None
        and any_critic_repair_attempted
        and not has_no_topic_finding
        and not critic_exhausted_no_fallback
    ):
        semantic_repair_round = 1
        effective_max_rounds = max(0, int(max_semantic_repair_rounds))
        is_final_recheck = effective_max_rounds == 0
        prev_recheck_blocking_vu: list[dict[str, Any]] = []
        prev_recheck_non_blocking_vu: list[dict[str, Any]] = []
        final_recheck_vu: list[dict[str, Any]] = []
        final_non_blocking_vu: list[dict[str, Any]] = []
        recheck_split_enabled = bool(enable_grounded_critic_filter and enable_long_doc_split_critic)

        while True:
            recheck_note_body = strip_ai_supplement_boxes(note)
            recheck_dropped: list[dict[str, Any]] = []
            (
                recheck_raw_findings,
                recheck_usages,
                recheck_partial_exhausted,
                recheck_source,
                recheck_split_report,
            ) = _run_critic_with_optional_split(
                critic_source_text,
                recheck_note_body,
                critic_fn,
                split_enabled=recheck_split_enabled,
                split_report_enabled=bool(enable_long_doc_split_critic),
                report_when_single_slice=bool(enable_grounded_critic_filter or enable_long_doc_split_critic),
                min_source_bytes=long_doc_split_min_source_bytes,
                min_source_bytes_2slice=long_note_split_min_source_bytes,
                min_note_chars_2slice=long_note_split_min_note_chars,
                min_note_chars_2slice_standalone=long_note_split_standalone_min_chars,
                dropped_out=recheck_dropped,
            )
            if recheck_dropped:
                for entry in recheck_dropped:
                    tagged = dict(entry)
                    tagged.setdefault("pass", "critic_recheck")
                    tagged.setdefault("round", semantic_repair_round)
                    dropped_invalid_critic_findings.append(tagged)
            passes_run.append("critic_recheck")
            pass_usages.extend(recheck_usages)
            critic_call_count += len(recheck_usages)
            if recheck_raw_findings:
                if enable_grounded_critic_filter:
                    recheck_filter = filter_grounded_critic_findings(
                        transcript,
                        recheck_note_body,
                        recheck_raw_findings,
                        writer_source_sha256=writer_source_sha256,
                        critic_source_sha256=critic_source_sha256,
                    )
                    recheck_vu = [dict(item) for item in recheck_filter["verified_ungrounded"]]
                    recheck_unc = [dict(item) for item in recheck_filter["verified_uncertain"]]
                    recheck_rej = [dict(item) for item in recheck_filter["rejected_unverified"]]
                else:
                    recheck_vu = [
                        dict(cf)
                        for cf in recheck_raw_findings
                        if _is_source_fidelity_critic_finding(cf)
                        and str(cf.get("verdict") or "").lower() in _UNGROUNDED_VERDICTS
                    ]
                    recheck_unc = []
                    recheck_rej = []
            else:
                recheck_vu = []
                recheck_unc = []
                recheck_rej = []

            recheck_blocking_vu = [
                item for item in recheck_vu if _is_blocking_critic_finding(item)
            ]
            recheck_non_blocking_vu = [
                item for item in recheck_vu if not _is_blocking_critic_finding(item)
            ]

            recheck_exhausted = bool(
                recheck_partial_exhausted or recheck_source == "exhausted_no_fallback"
            )
            if recheck_exhausted:
                critic_exhausted_no_fallback = True
                verified = False
            critic_recheck_report = {
                "round": semantic_repair_round,
                "ran": True,
                "source": recheck_source,
                "exhausted": recheck_exhausted,
                "is_final_recheck": is_final_recheck,
                "raw_findings_count": len(recheck_raw_findings),
                "verified_ungrounded_count": len(recheck_vu),
                "verified_blocking_ungrounded_count": len(recheck_blocking_vu),
                "non_blocking_style_notes_count": len(recheck_non_blocking_vu),
                "verified_uncertain_count": len(recheck_unc),
                "rejected_unverified_count": len(recheck_rej),
                "verified_ungrounded": recheck_vu,
                "verified_uncertain": recheck_unc,
                "rejected_unverified": recheck_rej,
            }
            if recheck_split_report is not None:
                critic_recheck_report["split"] = recheck_split_report

            history_entry: dict[str, Any] = {
                "round": semantic_repair_round,
                "ran": True,
                "source": recheck_source,
                "exhausted": recheck_exhausted,
                "is_final_recheck": is_final_recheck,
                "raw_findings_count": len(recheck_raw_findings),
                "verified_ungrounded_count": len(recheck_vu),
                "verified_blocking_ungrounded_count": len(recheck_blocking_vu),
                "non_blocking_style_notes_count": len(recheck_non_blocking_vu),
                "verified_uncertain_count": len(recheck_unc),
                "rejected_unverified_count": len(recheck_rej),
                "verified_ungrounded_claims": [
                    str(item.get("claim") or "").strip() for item in recheck_blocking_vu
                ],
            }
            if recheck_split_report is not None:
                history_entry["split"] = {
                    "triggered": bool(recheck_split_report.get("triggered")),
                    "slice_count": int(recheck_split_report.get("slice_count") or 1),
                    "partial_exhausted": bool(recheck_split_report.get("partial_exhausted")),
                }
            critic_recheck_history.append(history_entry)

            if recheck_exhausted:
                critic_recheck_stop_reason = "exhausted"
                final_recheck_vu = (
                    list(recheck_blocking_vu)
                    if recheck_blocking_vu
                    else list(prev_recheck_blocking_vu)
                )
                final_non_blocking_vu = (
                    list(recheck_non_blocking_vu)
                    if recheck_non_blocking_vu
                    else list(prev_recheck_non_blocking_vu)
                )
                break
            if has_no_topic_finding:
                critic_recheck_stop_reason = "no_topic"
                final_recheck_vu = list(recheck_blocking_vu)
                final_non_blocking_vu = list(recheck_non_blocking_vu)
                break
            if not recheck_blocking_vu:
                critic_recheck_stop_reason = "clean"
                final_recheck_vu = []
                final_non_blocking_vu = list(recheck_non_blocking_vu)
                break

            # 반복 문장 정지 조건: 앞선 회차들에서 수리를 시도한 blocking 문장(누적 시도 집합)이
            # 다시 지적됐을 때만 정지. 건수가 늘어나더라도 모두 새로 찾은 문장이면 계속 수리한다.
            repeated_blocking = any(
                (ck := normalize_grounding_compact(str(item.get("claim") or "")))
                and ck in last_attempted_blocking_keys
                for item in recheck_blocking_vu
            )
            if repeated_blocking:
                critic_recheck_stop_reason = "repeated_unfixed_claim"
                final_recheck_vu = list(recheck_blocking_vu)
                final_non_blocking_vu = list(recheck_non_blocking_vu)
                break
            if is_final_recheck:
                critic_recheck_stop_reason = "max_rounds_reached"
                final_recheck_vu = list(recheck_blocking_vu)
                final_non_blocking_vu = list(recheck_non_blocking_vu)
                break

            # 다음 회차 수리에는 blocking과 non-blocking 지적을 모두 넘겨 최대한 고친다.
            next_advisory = [
                dict(item)
                for item in recheck_unc
                if str(item.get("defect_type") or "").strip().lower() == "omission"
            ]
            if not next_advisory and len(recheck_unc) >= _DENSE_UNCERTAIN_MIN_TOTAL:
                core_recheck_unc = [
                    dict(item)
                    for item in recheck_unc
                    if str(item.get("defect_type") or "").strip().lower()
                    in _CORE_UNCERTAIN_DEFECT_TYPES
                ]
                if len(core_recheck_unc) >= _DENSE_UNCERTAIN_MIN_CORE:
                    next_advisory = core_recheck_unc

            non_residual_gate_findings = [
                f for f in findings if f.kind != "post_repair_residual"
            ]
            if can_run_repair_fn is not None and not can_run_repair_fn(
                non_residual_gate_findings, recheck_vu
            ):
                repair_skipped_reason = "quota_exhausted"
                critic_recheck_stop_reason = "quota_exhausted"
                final_recheck_vu = list(recheck_blocking_vu)
                final_non_blocking_vu = list(recheck_non_blocking_vu)
                break

            will_be_final_recheck = semantic_repair_round >= effective_max_rounds
            prev_recheck_blocking_vu = list(recheck_blocking_vu)
            prev_recheck_non_blocking_vu = list(recheck_non_blocking_vu)
            _repair_started = time.monotonic()
            _findings_before = sorted({f.kind for f in non_residual_gate_findings})
            try:
                note, repair_usage = _run_repair_pass(
                    transcript,
                    note,
                    non_residual_gate_findings,
                    recheck_vu,
                    active_repair_generate_fn,
                    prompts_dir=prompts_dir,
                    source_contract_prompt=source_contract_prompt,
                    advisory_critic_findings=next_advisory,
                )
            except RepairSkippedError as exc:
                repair_skipped_reason = exc.reason
                critic_recheck_stop_reason = exc.reason or "quota_exhausted"
                final_recheck_vu = list(recheck_blocking_vu)
                final_non_blocking_vu = list(recheck_non_blocking_vu)
                break
            last_attempted_blocking_keys |= {
                claim_key
                for item in (*recheck_vu, *next_advisory)
                if _is_blocking_critic_finding(item)
                and (claim_key := normalize_grounding_compact(str(item.get("claim") or "")))
            }
            semantic_repair_round += 1
            total_repair_calls += 1
            is_final_recheck = will_be_final_recheck
            passes_run.append("repair")
            pass_usages.append(repair_usage)
            critic_repair_attempted_count += len(recheck_vu)
            if next_advisory:
                advisory_repair_attempted_count += len(next_advisory)

            repaired_note, repaired_densities = extract_source_block_densities(note)
            repaired_note, repaired_stt_normalizations = extract_stt_normalizations(repaired_note)
            note = repaired_note
            if repaired_stt_normalizations:
                stt_normalizations = _merge_stt_normalizations(
                    stt_normalizations, repaired_stt_normalizations
                )
            if repaired_densities and not has_no_topic_sentinel(note):
                if source_block_densities and repaired_densities != source_block_densities:
                    raise HarnessError("repair가 source-block-density 판정을 바꿨습니다")
                source_block_densities = repaired_densities

            gate_result = run_gates(
                note,
                transcript,
                plan_topic_count=plan_topic_count,
                plan_topics=plan_topics,
                plan_topic_items=plan_topic_items,
                enforce_topic_sections=enforce_topic_sections,
                structure_profile=structure_profile,
                timeline_source=timeline_source,
                primary_source_text=primary_source_text,
                enumeration_source_text=enumeration_source_text,
            )
            passes_run.append("gate")
            note = gate_result.note
            if any(f.kind == "no_topic" for f in gate_result.findings):
                no_topic_reason = extract_no_topic_reason(note)
                repair_iterations.append({
                    "iteration": len(repair_iterations) + 1,
                    "before": _findings_before,
                    "after": sorted({f.kind for f in gate_result.findings}),
                    "after_detail": [f"{f.kind}: {f.detail[:120]}" for f in gate_result.findings],
                    "post_repair_residual_count": 0,
                    "post_repair_residual_suspect_count": 0,
                    "post_repair_source_quote_drop_count": 0,
                    "verified": False,
                    "seconds": round(time.monotonic() - _repair_started, 1),
                })
                if critic_recheck_report is not None:
                    critic_recheck_report["stop_reason"] = "no_topic"
                if critic_recheck_history:
                    critic_recheck_history[-1]["stop_reason"] = "no_topic"
                return _build_no_topic_result(
                    result_note=note,
                    result_findings=gate_result.findings,
                    base_meta=gate_result.meta,
                    no_topic_reason=no_topic_reason,
                    cur_repair_iterations=repair_iterations,
                    cur_grounding_flags=critic_findings_count,
                    cur_critic_findings=critic_findings_for_copy_report,
                    cur_critic_source_sha256=critic_source_sha256,
                    cur_grounding_filter_report=grounding_filter_report,
                    cur_critic_split_report=critic_split_report,
                    cur_verified_ungrounded=verified_ungrounded_findings,
                    cur_verified_uncertain=verified_uncertain_findings,
                    cur_rejected_critic=rejected_critic_findings,
                    cur_repair_skipped_reason=repair_skipped_reason,
                    cur_critic_recheck=critic_recheck_report,
                    cur_critic_recheck_history=critic_recheck_history,
                    cur_critic_recheck_stop_reason="no_topic",
                    cur_dropped_invalid_findings=dropped_invalid_critic_findings,
                )
            contract_findings = contract_findings_fn(note) if contract_findings_fn else []
            gate_result.meta["source_contract_omissions"] = [
                finding.detail for finding in contract_findings
            ]
            # 2차 이후 repair 직후 다음 critic_recheck가 exhausted될 때 직전 residual 증거가
            # 소실되지 않도록 post_repair_residual(_suspect)_findings를 덮어쓰지 않고 보존한다.
            post_repair_source_quote_drops = detect_post_repair_source_quote_drops(
                transcript,
                drop_check_baseline_note,
                note,
                recheck_vu,
            )
            drop_gate_findings = [
                Finding(
                    kind="post_repair_source_quote_drop",
                    detail=(
                        "수리 후 원문 실재 사실이 삭제되었습니다 — 문장 전체를 지우지 말고 "
                        "올바른 주체·공동 조건·범위로 재배치·복원하십시오. "
                        f"유실 토큰: {', '.join(item['missing_tokens'])} / "
                        f"원문 인용: \"{item['source_quote'][:160]}\""
                    ),
                    context=str(item.get("claim") or "")[:160],
                )
                for item in post_repair_source_quote_drops
            ]
            findings = [
                *gate_result.findings,
                *contract_findings,
                *drop_gate_findings,
            ]
            has_no_topic_finding = any(f.kind == "no_topic" for f in findings)
            verified = (not has_no_topic_finding) and (
                not _repair_findings_trigger(findings, [])
            )
            repair_iterations.append({
                "iteration": len(repair_iterations) + 1,
                "before": _findings_before,
                "after": sorted({f.kind for f in findings}),
                "after_detail": [f"{f.kind}: {f.detail[:120]}" for f in findings],
                "post_repair_residual_count": 0,
                "post_repair_residual_suspect_count": 0,
                "post_repair_source_quote_drop_count": len(post_repair_source_quote_drops),
                "verified": verified,
                "seconds": round(time.monotonic() - _repair_started, 1),
            })
            if has_no_topic_finding:
                critic_recheck_stop_reason = "no_topic"
                break

        if critic_recheck_report is not None and critic_recheck_stop_reason is not None:
            critic_recheck_report["stop_reason"] = critic_recheck_stop_reason
            if critic_recheck_history:
                critic_recheck_history[-1]["stop_reason"] = critic_recheck_stop_reason

        # 회차 소진·반복 문장 정지 시 남은 차단 문장만 최대 2회 타깃 수리 + 타깃 대조한다.
        if (
            enable_targeted_residual_finalization
            and critic_recheck_stop_reason in {"max_rounds_reached", "repeated_unfixed_claim"}
            and final_recheck_vu
            and active_repair_generate_fn is not None
            and critic_fn is not None
            and not critic_exhausted_no_fallback
            and not has_no_topic_finding
        ):
            max_targeted_passes = 2
            target_claim_keys: set[str] = {
                ck
                for item in final_recheck_vu
                if (ck := normalize_grounding_compact(str(item.get("claim") or "")))
            }
            non_residual_for_check = [
                f for f in findings if f.kind != "post_repair_residual"
            ]
            if can_run_repair_fn is not None and not can_run_repair_fn(
                non_residual_for_check, final_recheck_vu
            ):
                targeted_finalization_report = {
                    "ran": False,
                    "status": "skipped",
                    "all_passed": False,
                    "attempts": 0,
                    "max_attempts": max_targeted_passes,
                    "skip_reason": "quota_exhausted",
                    "input_claims_count": len(final_recheck_vu),
                    "remaining_blocking_count": len(final_recheck_vu),
                    "changed_lines": [],
                    "non_blocking_style_notes": [],
                }
            else:
                pending_targeted_claims = list(final_recheck_vu)
                all_drop_check_vu: list[Mapping[str, Any]] = list(final_recheck_vu)
                initial_input_claims_count = len(final_recheck_vu)
                targeted_attempts = 0
                targeted_ran = False
                last_targeted_res: dict[str, Any] = {}
                all_targeted_changed_lines: list[str] = []
                seen_changed_lines: set[str] = set()
                t_non_blocking_accum: list[Mapping[str, Any]] = []
                report_status = ""
                targeted_skip_reason = ""
                targeted_all_passed = False

                for attempt_idx in range(1, max_targeted_passes + 1):
                    if attempt_idx >= 2 and can_run_repair_fn is not None:
                        non_residual_for_check = [
                            f for f in findings if f.kind != "post_repair_residual"
                        ]
                        if not can_run_repair_fn(
                            non_residual_for_check, pending_targeted_claims
                        ):
                            targeted_skip_reason = "quota_exhausted"
                            verified = False
                            break

                    targeted_res = finalize_residual_claims_targeted(
                        transcript,
                        note,
                        pending_targeted_claims,
                        repair_generate_fn=active_repair_generate_fn,
                        critic_fn=critic_fn,
                        prompts_dir=prompts_dir,
                        source_contract_prompt=source_contract_prompt,
                        enable_grounded_critic_filter=enable_grounded_critic_filter,
                        writer_source_sha256=writer_source_sha256,
                        critic_source_sha256=critic_source_sha256 or writer_source_sha256,
                    )
                    t_status = str(targeted_res.get("status") or "")
                    # OB1-04: 2차 호출이 RepairSkippedError 등으로 미실행(ran=False, skipped)되면
                    # attempts 증가와 직전 결과/상태/verify_source 덮어쓰기를 막고 사유만 남긴다.
                    if attempt_idx >= 2 and not targeted_res.get("ran") and t_status == "skipped":
                        targeted_skip_reason = str(
                            targeted_res.get("skip_reason") or "quota_exhausted"
                        )
                        verified = False
                        break

                    for entry in targeted_res.get("dropped_invalid_findings") or []:
                        if isinstance(entry, Mapping):
                            tagged = dict(entry)
                            tagged.setdefault("pass", "targeted_verify")
                            tagged.setdefault("attempt", attempt_idx)
                            dropped_invalid_critic_findings.append(tagged)

                    for item in pending_targeted_claims:
                        ck = normalize_grounding_compact(str(item.get("claim") or ""))
                        if ck:
                            target_claim_keys.add(ck)
                    targeted_attempts = (
                        attempt_idx if targeted_res.get("ran") else attempt_idx - 1
                    )
                    last_targeted_res = targeted_res
                    targeted_ran = targeted_ran or bool(targeted_res.get("ran"))
                    if targeted_res.get("repair_usage") is not None:
                        passes_run.append("targeted_repair")
                        pass_usages.append(targeted_res["repair_usage"])
                        total_repair_calls += 1
                    if targeted_res.get("verify_usage") is not None:
                        passes_run.append("targeted_verify")
                        pass_usages.append(targeted_res["verify_usage"])
                        critic_call_count += 1

                    for ln in targeted_res.get("changed_lines") or []:
                        ln_s = str(ln)
                        if ln_s not in seen_changed_lines:
                            seen_changed_lines.add(ln_s)
                            all_targeted_changed_lines.append(ln_s)

                    t_non_blocking = list(
                        targeted_res.get("non_blocking_style_notes") or []
                    )
                    t_non_blocking_accum = _merge_non_blocking_style_notes(
                        t_non_blocking_accum,
                        t_non_blocking,
                    )
                    gate_clean_after_targeted = not _repair_findings_trigger(
                        [f for f in findings if f.kind != "post_repair_residual"], []
                    )
                    if targeted_res.get("note_valid") and t_status not in {
                        "skipped",
                        "rejected_no_topic",
                    }:
                        repaired_note = str(targeted_res["note"])
                        repaired_densities = dict(
                            targeted_res.get("source_block_densities") or {}
                        )
                        repaired_stt = list(targeted_res.get("stt_normalizations") or [])
                        note = repaired_note
                        if repaired_stt:
                            stt_normalizations = _merge_stt_normalizations(
                                stt_normalizations, repaired_stt
                            )
                        if repaired_densities and not has_no_topic_sentinel(note):
                            if source_block_densities and repaired_densities != source_block_densities:
                                raise HarnessError("repair가 source-block-density 판정을 바꿨습니다")
                            source_block_densities = repaired_densities
                        gate_result = run_gates(
                            note,
                            transcript,
                            plan_topic_count=plan_topic_count,
                            plan_topics=plan_topics,
                            plan_topic_items=plan_topic_items,
                            enforce_topic_sections=enforce_topic_sections,
                            structure_profile=structure_profile,
                            timeline_source=timeline_source,
                            primary_source_text=primary_source_text,
                            enumeration_source_text=enumeration_source_text,
                        )
                        passes_run.append("gate")
                        note = gate_result.note
                        contract_findings = (
                            contract_findings_fn(note) if contract_findings_fn else []
                        )
                        gate_result.meta["source_contract_omissions"] = [
                            finding.detail for finding in contract_findings
                        ]
                        merged_drop_check_findings: list[Mapping[str, Any]] = []
                        seen_drop_keys: set[tuple[str, str, str]] = set()
                        for item in (*drop_check_findings, *all_drop_check_vu):
                            if not isinstance(item, Mapping):
                                continue
                            dedup_key = (
                                normalize_grounding_compact(str(item.get("claim") or "")),
                                normalize_grounding_compact(str(item.get("source_quote") or "")),
                                str(item.get("defect_type") or "").strip().lower(),
                            )
                            if dedup_key in seen_drop_keys:
                                continue
                            seen_drop_keys.add(dedup_key)
                            merged_drop_check_findings.append(item)
                        post_repair_source_quote_drops = detect_post_repair_source_quote_drops(
                            transcript,
                            drop_check_baseline_note,
                            note,
                            merged_drop_check_findings,
                        )
                        drop_gate_findings = [
                            Finding(
                                kind="post_repair_source_quote_drop",
                                detail=(
                                    "수리 후 원문 실재 사실이 삭제되었습니다 — 문장 전체를 지우지 말고 "
                                    "올바른 주체·공동 조건·범위로 재배치·복원하십시오. "
                                    f"유실 토큰: {', '.join(item['missing_tokens'])} / "
                                    f"원문 인용: \"{item['source_quote'][:160]}\""
                                ),
                                context=str(item.get("claim") or "")[:160],
                            )
                            for item in post_repair_source_quote_drops
                        ]
                        findings = [*gate_result.findings, *contract_findings, *drop_gate_findings]
                        has_no_topic_finding = any(f.kind == "no_topic" for f in findings)
                        gate_clean_after_targeted = not _repair_findings_trigger(
                            [f for f in findings if f.kind != "post_repair_residual"], []
                        )

                    if t_status == "verify_exhausted":
                        critic_exhausted_no_fallback = True
                        verified = False
                        report_status = t_status
                        break
                    elif (
                        targeted_res.get("all_passed")
                        and not has_no_topic_finding
                        and gate_clean_after_targeted
                    ):
                        final_recheck_vu = []
                        # OB1-01: 이번 회차 t_non_blocking만 전달하고 target_claim_keys는 existing/incoming 모두 제외한다.
                        excl_keys = frozenset(target_claim_keys)
                        t_non_blocking_filtered = [
                            n
                            for n in t_non_blocking
                            if normalize_grounding_compact(str(n.get("claim") or ""))
                            not in excl_keys
                        ]
                        final_non_blocking_vu = _merge_non_blocking_style_notes(
                            final_non_blocking_vu,
                            t_non_blocking_filtered,
                            exclude_claim_keys=excl_keys,
                        )
                        t_non_blocking_accum = [
                            n
                            for n in t_non_blocking_accum
                            if normalize_grounding_compact(str(n.get("claim") or ""))
                            not in excl_keys
                        ]
                        critic_recheck_stop_reason = "targeted_finalized_clean"
                        if critic_recheck_report is not None:
                            critic_recheck_report["stop_reason"] = "targeted_finalized_clean"
                        if critic_recheck_history:
                            critic_recheck_history[-1]["stop_reason"] = "targeted_finalized_clean"
                        report_status = "passed"
                        targeted_all_passed = True
                        break
                    elif has_no_topic_finding:
                        # OB1-05: 타깃 대조 통과 뒤 no_topic으로 막힌 경우 4792671 계약과 동일하게 잔여 blocking은 0으로 맞춘다.
                        if t_status == "passed":
                            final_recheck_vu = []
                        verified = False
                        critic_recheck_stop_reason = "no_topic"
                        if critic_recheck_report is not None:
                            critic_recheck_report["stop_reason"] = "no_topic"
                        if critic_recheck_history:
                            critic_recheck_history[-1]["stop_reason"] = "no_topic"
                        report_status = "rejected_no_topic"
                        break
                    elif t_status == "remaining_blocking":
                        next_blocking = list(
                            targeted_res.get("verify_blocking_vu")
                            or targeted_res.get("remaining_blocking_claims")
                            or []
                        )
                        final_recheck_vu = next_blocking or final_recheck_vu
                        final_non_blocking_vu = _merge_non_blocking_style_notes(
                            final_non_blocking_vu,
                            t_non_blocking,
                        )
                        verified = False
                        report_status = "remaining_blocking"
                        if attempt_idx < max_targeted_passes and next_blocking:
                            all_drop_check_vu.extend(next_blocking)
                            pending_targeted_claims = next_blocking
                            continue
                        break
                    else:
                        if t_status == "passed":
                            final_recheck_vu = []
                        verified = False
                        report_status = (
                            "gate_failed"
                            if t_status == "passed" and not gate_clean_after_targeted
                            else t_status
                        )
                        if last_targeted_res.get("skip_reason"):
                            targeted_skip_reason = str(last_targeted_res["skip_reason"])
                        break

                targeted_finalization_report = {
                    "ran": targeted_ran,
                    "status": report_status,
                    "all_passed": targeted_all_passed,
                    "attempts": targeted_attempts,
                    "max_attempts": max_targeted_passes,
                    "input_claims_count": initial_input_claims_count,
                    "remaining_blocking_count": (
                        0
                        if (targeted_all_passed or str(last_targeted_res.get("status") or "") == "passed")
                        else len(final_recheck_vu)
                    ),
                    "changed_lines": all_targeted_changed_lines,
                    "non_blocking_style_notes": t_non_blocking_accum,
                }
                if targeted_skip_reason:
                    targeted_finalization_report["skip_reason"] = targeted_skip_reason
                if last_targeted_res.get("verify_source"):
                    targeted_finalization_report["verify_source"] = str(
                        last_targeted_res["verify_source"]
                    )
                if last_targeted_res.get("verify_error"):
                    targeted_finalization_report["verify_error"] = str(
                        last_targeted_res["verify_error"]
                    )

        for item in final_recheck_vu:
            unfixed_semantic_claims.append(_to_semantic_claim_entry(item))
        for item in final_non_blocking_vu:
            non_blocking_style_notes.append(_to_non_blocking_style_note(item))

    recheck_clean_completed = bool(
        recheck_critic_after_repair
        and critic_recheck_report is not None
        and critic_recheck_report.get("ran")
        and not critic_recheck_report.get("exhausted")
    )
    if recheck_clean_completed:
        # 최종 critic_recheck가 정상 완주했으면 unfixed_semantic_claims는 그 결과만 정본으로 삼고,
        # 부분문자열 기반 post_repair_residual 오탐으로 verified=False가 고착되지 않게 한다.
        non_residual_findings = [
            f for f in findings if f.kind != "post_repair_residual"
        ]
        verified = (
            (not has_no_topic_finding)
            and (not critic_exhausted_no_fallback)
            and (not _repair_findings_trigger(non_residual_findings, []))
            and (not unfixed_semantic_claims)
        )
    elif any_critic_repair_attempted and post_repair_residual_findings:
        combined_sources = [*verified_ungrounded_findings, *attempted_advisory_findings]
        seen_unfixed = {
            normalize_grounding_compact(item["claim"])
            for item in unfixed_semantic_claims
            if item.get("claim")
        }
        seen_style = {
            normalize_grounding_compact(item["claim"])
            for item in non_blocking_style_notes
            if item.get("claim")
        }
        for res_item in post_repair_residual_findings:
            res_idx = res_item.get("finding_index")
            origin_item = (
                combined_sources[res_idx]
                if isinstance(res_idx, int) and 0 <= res_idx < len(combined_sources)
                else res_item
            )
            claim_text = str(res_item.get("claim") or res_item.get("excerpt") or "").strip()
            claim_key = normalize_grounding_compact(claim_text)
            res_entry = {
                "claim": claim_text,
                "defect_type": str(
                    res_item.get("defect_type")
                    or res_item.get("match_kind")
                    or "post_repair_residual"
                ).strip(),
                "evidence": str(res_item.get("evidence") or "").strip(),
                "source_quote": str(res_item.get("source_quote") or "").strip(),
            }
            res_anchor_quote = str(res_item.get("anchor_quote") or "").strip()
            if res_anchor_quote:
                res_entry["anchor_quote"] = res_anchor_quote
            if not _is_blocking_critic_finding(origin_item):
                if claim_key and claim_key in seen_style:
                    continue
                if claim_key:
                    seen_style.add(claim_key)
                style_entry: dict[str, Any] = dict(res_entry)
                style_entry["blocking"] = False
                non_blocking_style_notes.append(style_entry)
                continue
            if claim_key and claim_key in seen_unfixed:
                continue
            if claim_key:
                seen_unfixed.add(claim_key)
            unfixed_semantic_claims.append(res_entry)
    elif (not any_critic_repair_attempted) and non_blocking_critic_findings:
        non_blocking_style_notes.extend(
            _to_non_blocking_style_note(item) for item in non_blocking_critic_findings
        )

    if unfixed_semantic_claims:
        verified = False

    tokens = _summarize_tokens(pass_usages)

    meta: dict[str, object] = dict(gate_result.meta)
    meta["grounding_flags"] = critic_findings_count
    meta["grounding_repair_attempted"] = critic_repair_attempted_count
    meta["writer_call_count"] = writer_call_count
    meta["critic_call_count"] = critic_call_count
    meta["repair_call_count"] = total_repair_calls
    meta["grounding_advisory_repair_attempted"] = advisory_repair_attempted_count
    meta["advisory_repair_findings_count"] = len(advisory_uncertain_findings)
    meta["dense_uncertain_repair_triggered"] = dense_uncertain_repair_triggered
    meta["post_repair_residual_findings"] = post_repair_residual_findings
    meta["post_repair_residual_count"] = len(post_repair_residual_findings)
    meta["post_repair_residual_suspect_findings"] = post_repair_residual_suspect_findings
    meta["post_repair_residual_suspect_count"] = len(post_repair_residual_suspect_findings)
    meta["post_repair_source_quote_drops"] = post_repair_source_quote_drops
    meta["post_repair_source_quote_drop_count"] = len(post_repair_source_quote_drops)
    # repair를 돌리지 않는 경로(전사)에서도 critic이 지적한 문장을
    # 버리지 않고 진단으로 남긴다.
    meta["critic_findings"] = list(critic_findings_for_copy_report)
    meta["passes_run"] = passes_run
    meta["verified"] = verified
    if critic_recheck_report is not None:
        meta["critic_recheck"] = critic_recheck_report
        meta["critic_recheck_history"] = critic_recheck_history
    if critic_recheck_stop_reason is not None:
        meta["critic_recheck_stop_reason"] = critic_recheck_stop_reason
    if targeted_finalization_report is not None:
        meta["targeted_residual_finalization"] = targeted_finalization_report
    if unfixed_semantic_claims:
        meta["critic_disposition"] = "unfixed_semantic_defect"
        meta["unfixed_semantic_claims"] = unfixed_semantic_claims
    if non_blocking_style_notes:
        meta["non_blocking_style_notes"] = non_blocking_style_notes
    # plan topic 라벨을 meta에 노출한다 — 평가 도구의
    # V1 분기가 이 이름을 v1_plan.json에 보존해 V2/V3가 plan_topics_override로
    # 재전달할 수 있게 한다(sweep 경로에서 T3 완전성 수정이 무력화되지 않도록).
    # plan을 돌리지 않은 경로(initial_note 등)에서는 None.
    meta["plan_topics"] = list(plan_topics) if plan_topics is not None else None
    meta["source_block_densities"] = source_block_densities
    meta["stt_normalizations"] = list(stt_normalizations)
    meta["repair_iterations"] = repair_iterations
    meta["writer_source_sha256"] = writer_source_sha256
    meta["critic_source_sha256"] = critic_source_sha256
    if grounding_filter_report is not None:
        meta["critic_grounding_filter"] = grounding_filter_report
        meta["verified_ungrounded_findings"] = verified_ungrounded_findings
        meta["verified_uncertain_findings"] = verified_uncertain_findings
        meta["rejected_critic_findings"] = rejected_critic_findings
    if critic_split_report is not None:
        meta["critic_split"] = critic_split_report
    if critic_fn is not None:
        meta["dropped_invalid_findings"] = dropped_invalid_critic_findings
        meta["dropped_invalid_finding_count"] = len(dropped_invalid_critic_findings)
    if repair_skipped_reason is not None:
        meta["repair_skipped_reason"] = repair_skipped_reason
    copy_report = (
        report_copy_quality(
            transcript,
            note,
            critic_findings=critic_findings_for_copy_report,
        )
        if copy_quality_report_enabled
        else report_copy_quality("", "")
    )
    copy_report["enabled"] = copy_quality_report_enabled
    meta["copy_quality_report"] = copy_report
    meta["copy_quality_report_enabled"] = copy_quality_report_enabled
    meta["coverage_input_sha256"] = coverage_input_sha256(note)

    return HarnessResult(
        note=note,
        meta=meta,
        findings=findings,
        tokens=tokens,
        verified=verified,
        passes_run=passes_run,
    )


def render_note_with_meta(result: HarnessResult) -> str:
    """`HarnessResult`로부터 단일 선두 HTML 주석 품질메타 헤더 + 노트 본문을 조립한다.

    `poc/prepare_blind_set.strip_provider_traces`의 `count=1` 선두 블록
    스트립과 호환되도록 헤더는 정확히 하나의 `<!-- ... -->` 블록이어야
    한다.
    """
    meta = result.meta
    completeness = meta.get("completeness")
    ts_total = meta.get("ts_total", 0)
    ts_verified = meta.get("ts_verified", 0)
    ts_removed = meta.get("ts_removed", 0)
    literal_artifacts = meta.get("literal_artifacts", "0/0")
    source_urls = meta.get("source_urls", "0/0")
    source_enumeration = meta.get("source_enumeration", "0/0")
    grounding_flags = meta.get("grounding_flags", 0)
    grounding_repair_attempted = meta.get("grounding_repair_attempted", 0)
    source_block_densities = meta.get("source_block_densities") or {}
    copy_quality_report = meta.get("copy_quality_report") or {}
    copy_lenses = copy_quality_report.get("lenses") or {}
    grammar_findings = (copy_lenses.get("grammar") or {}).get("findings") or []
    humanizer_findings = (copy_lenses.get("humanizer") or {}).get("findings") or []
    source_fidelity_findings = (copy_lenses.get("source_fidelity") or {}).get("findings") or []
    tokens = result.tokens

    lines = [
        "<!--",
        f"completeness: {completeness}",
        f"literal_artifacts: {literal_artifacts}",
        f"source_urls: {source_urls}",
        f"source_enumeration: {source_enumeration}",
        f"ts_verified: {ts_verified}/{ts_total} (removed: {ts_removed})",
        f"grounding_flags: {grounding_flags} (repair_attempted: {grounding_repair_attempted})",
        (
            "source_block_densities: "
            + ", ".join(
                f"{key}={source_block_densities[key]}"
                for key in ("body", "author_comments", "ocr")
                if key in source_block_densities
            )
        ),
        f"grammar_findings: {len(grammar_findings)} (report_only: True)",
        f"humanizer_findings: {len(humanizer_findings)} (report_only: True)",
        f"source_fidelity_findings: {len(source_fidelity_findings)} (report_only: True)",
        f"coverage_input_sha256: {meta.get('coverage_input_sha256')}",
        f"passes_run: {result.passes_run}",
        f"tokens_total_known: {tokens.get('total_known')}",
        f"tokens_free_total: {tokens.get('free_total')}",
        f"tokens_premium_total: {tokens.get('premium_total')}",
        f"verified: {result.verified}",
        "-->",
        "",
    ]
    return "\n".join(lines) + result.note


# ---------------------------------------------------------------------------
# 공용 팩토리 — generate_fn/critic_fn
# ---------------------------------------------------------------------------
#
# poc/run_sweep.py의 `_make_generate_fn`·`_make_free_critic_fn`을 그대로
# 이곳으로 승격했다 — note_pipe.py(프로덕션 CLI)와 run_sweep.py(PoC 러너)가
# 동일 래퍼를 공유한다. client 파라미터는 duck-type만 요구한다:
#   client.generate(prompt: str, *, system_prompt: str, stream: bool) -> dict
# free_llm.FreeLLMClient가 이 계약을 만족하지만, 이 모듈은 그 타입을 알지
# 못한다(임포트 없음) — 어떤 duck-type 호환 객체도 주입 가능하다.


def make_generate_fn(client: object) -> Callable[..., dict]:
    """`run_harness`가 기대하는 `(prompt, *, system_prompt) -> dict` 시그니처로
    duck-typed client.generate를 감싼다(스트리밍 고정 — LONG_FORM 원칙).

    truncation 하드-스톱: `HarnessResult`/`PassUsage`는 패스별
    `truncated_suspected`를 전파하지 않으므로, 이 래퍼 계층에서 응답의
    `truncated_suspected`가 참이면 즉시 `HarnessError`를 raise한다 — 부분
    산출을 다음 패스(synthesis→gate→critic→repair)로 조용히 흘려보내지
    않는다.
    """

    def _generate(prompt: str, *, system_prompt: str) -> dict:
        response = client.generate(prompt, system_prompt=system_prompt, stream=True)
        if response.get("truncated_suspected"):
            raise TruncationSuspectedError(
                "생성 응답이 잘린 정황(truncated_suspected=True)입니다 — "
                f"finish_reason={response.get('finish_reason')}. 부분 산출을 다음 "
                "패스로 넘기지 않고 즉시 중단합니다."
            )
        return response

    return _generate


def make_free_critic_fn(
    client: object,
    prompts_dir: Path = DEFAULT_PROMPTS_DIR,
    *,
    max_attempts: int = 4,
) -> Callable[[str, str], dict]:
    """V2(무료 비판)용 — critic.md를 system prompt로, 전사+노트를 user
    메시지로 보내 findings JSON을 파싱한다. 무료 critic의 일시적인 형식 편차는
    최대 4회까지 같은 고정 모델로 재시도한 뒤 하드 에러로 남긴다. truncation
    하드-스톱은 `make_generate_fn`과
    동일하게 이 래퍼에서 수행한다.

    반환 dict의 `model_reported`: 내부 `_critic`
    클로저는 raw client 응답을 `{"findings", "usage", "source"}`로 재조립해
    반환하는데, 여기서 raw 응답의 `model_reported`를 누락하면 note_pipe.py의
    `_wrap_critic_fn_capturing_model_reported`가 아무리 이 함수의 반환값에서
    `response.get("model_reported")`를 읽어도 항상 None이라 critic 경로의
    model_reported 캡처가 구조적으로 불가능해진다. 이 값을 그대로 전달해
    파이프 계층의 집계(`aggregate_model_reported`)가 critic 패스도 반영하게
    한다.

    `prompts_dir`: 기본값은 기존
    상수 `DEFAULT_PROMPTS_DIR`이므로 이 파라미터를 넘기지 않는 기존 호출자
    (transcript 경로)는 byte-identical로 동작한다. text_post 경로가
    `prompts/text`를 넘기면 이 팩토리가 `prompts/text/harness/critic.md`를
    로드한다 — 이 함수는 프롬프트 로딩 팩토리일 뿐 게이트/캘리브레이션
    로직이 아니므로, 경로 파라미터화가 다른 봉인된 불변식을 건드리지
    않는다.
    """
    system_prompt = load_prompt(_CRITIC_PROMPT_NAME, prompts_dir=prompts_dir)

    def _critic(transcript: str, note: str) -> dict:
        note_body = strip_ai_supplement_boxes(note)
        user_message = f"{transcript}\n\n---\n\n[노트]\n{note_body}"
        errors: list[str] = []
        last_error: Exception | None = None
        effective_max_attempts = max(1, int(max_attempts))
        for attempt in range(1, effective_max_attempts + 1):
            response = client.generate(user_message, system_prompt=system_prompt, stream=True)
            if response.get("truncated_suspected"):
                raise TruncationSuspectedError(
                    "critic 응답이 잘린 정황(truncated_suspected=True)입니다 — "
                    f"finish_reason={response.get('finish_reason')}. 부분 findings를 "
                    "신뢰하지 않고 즉시 중단합니다."
                )
            raw_text = response.get("text", "")
            try:
                parsed = json.loads(extract_json_object(raw_text))
                if not isinstance(parsed, dict) or not isinstance(parsed.get("findings"), list):
                    raise ValueError(
                        f"critic JSON 형상이 계약과 다릅니다(dict+findings 리스트 필요): "
                        f"{type(parsed).__name__}"
                    )
                dropped_invalid_findings: list[dict[str, Any]] = []
                validated_findings = _validate_free_critic_findings(
                    parsed.get("findings"),
                    dropped_out=dropped_invalid_findings,
                )
                if dropped_invalid_findings:
                    logger.warning(
                        "critic 응답에서 형식/필수 키 누락 finding %d건 제외(나머지 %d건 보존): %s",
                        len(dropped_invalid_findings),
                        len(validated_findings),
                        dropped_invalid_findings,
                    )
                raw_causal_checks = parsed.get("causal_checks")
                validated_findings = _promote_unsupported_causal_checks(
                    transcript,
                    note_body,
                    validated_findings,
                    raw_causal_checks,
                )
            except (json.JSONDecodeError, ValueError) as exc:
                last_error = exc
                errors.append(f"시도 {attempt}: {exc}")
                logger.warning(
                    "critic 패스 JSON 파싱/형상 실패(시도 %d/%d): %s",
                    attempt,
                    effective_max_attempts,
                    exc,
                )
                continue
            critic_result = {
                "findings": validated_findings,
                "dropped_invalid_findings": dropped_invalid_findings,
                "dropped_invalid_finding_count": len(dropped_invalid_findings),
                "usage": response.get("usage"),
                "source": response.get("route_source") or "free:nvidia_nim:deepseek-ai/deepseek-v4-pro",
                # FIX-B1: raw 응답의 model_reported를 보존해 note_pipe의
                # 캡처 래퍼(_wrap_critic_fn_capturing_model_reported)가
                # 실제로 값을 읽을 수 있게 한다.
                "model_reported": response.get("model_reported"),
                "finish_reason": response.get("finish_reason"),
                # provenance: free critic 응답을 재조립할 때 실제 route를
                # 버리지 않는다. note_pipe가 생성·critic 전체 응답의 실제
                # provider/model을 정직하게 집계한다.
                "provider": response.get("provider"),
                "model": response.get("model"),
                "requested_provider": response.get("requested_provider"),
                "requested_model": response.get("requested_model"),
                "billing_tier": response.get("billing_tier"),
                "role": response.get("role") or "critic",
            }
            if isinstance(raw_causal_checks, list):
                critic_result["causal_checks"] = raw_causal_checks
            return critic_result
        raise HarnessError(
            f"critic 패스 JSON 파싱이 재시도({effective_max_attempts - 1}회) 후에도 실패했습니다: "
            + " / ".join(errors)
        ) from last_error

    return _critic
