# Knowledge 시드 문서 (런북·정책)

RCA가 원인을 판단하고 조치를 고를 때 근거로 쓸 문서다. Knowledge가 읽어 절 단위로 나누고(`knowledge_agent/documents.py`), 6단계부터 청크·임베딩해 pgvector에 저장한다.

| 폴더 | doc_type | 내용 |
|---|---|---|
| `causes/` | `runbook_cause` | 원인 8종별 증상·판단 기준·확인 방법·조치 순서 |
| `actions/` | `runbook_action` | 1차 구현 조치 6종(A1·A3·A6·A7·A11·A12) 실행 방법·조건·부작용·롤백 |
| `policies/` | `policy` | SLO·장애 단계, 조치 자동 실행·승인 정책 |

내용은 RCA 규칙 파일(`agents/rca/rules/action_catalog.yaml`, `cause_rules.yaml`, `action_policy.yaml`)과 `common/policy.yaml`을 따른다. 규칙 파일이 바뀌면 원본을 따르고 이 문서들을 고친다.

## 메타데이터 (front matter)
파일 맨 위 `---` 사이에 YAML로 적는다. 검색 때 조건 필터와 가점에 쓴다.

| 키 | 필수 | 설명 |
|---|---|---|
| `doc_id` | ✓ | 고유 ID. `RB-CAUSE-<원인>`, `RB-ACTION-<조치>`, `RB-POLICY-<이름>` |
| `doc_type` | ✓ | `runbook_cause` · `runbook_action` · `policy` |
| `title` | ✓ | 문서 제목 |
| `causes` | | 관련 원인 코드 (원인 8종 안에서). 없으면 `[]` |
| `actions` | | 관련 조치 ID (`A1` 형식) |
| `ev_codes` | | 관련 증거 코드 (`EV-01` 형식) |
| `services` | | 특정 서비스 전용이면 서비스 이름. 모든 서비스에 적용되면 `[]` |
| `source` | | 내용 출처 (규칙 파일과 버전) |
| `version` | | 문서 버전 (정수) |
| `updated_at` | | 마지막 수정일 (YYYY-MM-DD) |
| `status` | | `draft` · `reviewed` |

## 본문 규칙
- `# 제목` 하나 아래에 `## 절`로 나눈다. 전처리는 `##` 절을 한 단위로 자른다.
- 증상 절에는 한국어 설명 옆에 영어 키워드를 괄호로 적는다. RCA query와 로그 문장이 섞여 오기 때문이다.
- 1차 미구현 조치는 "사람이 처리한다"고 적는다. 실행 명령을 지어내지 않는다.
