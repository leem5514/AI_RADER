# AI Change Radar

AI 업계의 공식 변경사항(가격·지원 종료·API 변경·릴리스)과 동향을 매일 수집하고,
**LLM 은 사실만 추출, 중요도는 규칙이 매기고, 관련도는 사람 피드백으로 학습**하는 업무 자동화 시스템.

```
소스(RSS/API/페이지) ─▶ Scrapy(+Playwright) ─▶ 본문 정규화 ─▶ 스냅샷 diff
     ─▶ Claude(사실 추출, tool_use 강제) ─▶ 규칙 엔진(중요도 1~5) ─▶ Google Sheets
     ─▶ n8n ─▶ Discord 알림 / Gmail 주간 리포트 ─▶ 이모지 피드백 ─▶ 관련도 가중치
```

## 설계 원칙
| 원칙 | 구현 |
|---|---|
| LLM 은 점수를 직접 매기지 않는다 | Claude 는 `change_type`, `deadline`, `evidence` 등 사실만 추출. 점수는 `config/rules.yaml`. 단, 추출된 사실이 점수를 좌우하므로 아래 검증 게이트를 둔다 |
| 검증 안 된 출력은 긴급 알림이 되지 않는다 | 근거 문장·마감일(연·월·일 전체)을 원문과 대조. 공식(T1) + 검증 통과일 때만 `긴급`, 나머지 알림감은 `검토 필요` |
| 중요도와 관련도 분리 | 피드백은 관련도(층 가중치)만 조정. 중요도 5 는 무조건 알림 |
| 정중한 크롤링 | robots.txt 준수, 도메인당 동시 1개, AutoThrottle, 조건부 요청(ETag/Last-Modified) |
| 비용 가드레일 | 본문 길이 제한, 실행당 호출 수 제한, 월 예산 하드 리밋(초과 시 분석만 보류) |
| 개인 PC 운영 | 고정 시각 대신 따라잡기: 30분마다 확인, 마지막 성공 후 12시간 지났을 때만 실행 |

## 빠른 시작 (Windows + Docker Desktop)

1. **WSL2 메모리 제한** — `%USERPROFILE%\.wslconfig`
   ```ini
   [wsl2]
   memory=4GB
   ```
2. **레포는 WSL 안에 클론** (`C:\` 경로는 마운트 I/O 가 느림)
   ```bash
   cd ~ && git clone <repo> ai-change-radar && cd ai-change-radar
   cp .env.example .env    # ANTHROPIC_API_KEY, SHEET_ID, RADAR_API_TOKEN, N8N_VERSION 입력
   ```
3. **Google 서비스 계정 키**를 `secrets/google-sa.json` 에 두고, 시트를 서비스 계정 이메일에 편집자로 공유
4. **소스 점검** (30분 작업을 자동화한 것)
   ```bash
   docker compose build
   docker compose run --rm radar-api python -m app.tools.check_sources
   ```
   `BLOCKED` / 봇 차단 의심 소스는 `config/sources.yaml` 에서 `enabled: false`. **우회하지 않는다.**
5. **기동**
   ```bash
   docker compose up -d
   TOKEN=$(grep ^RADAR_API_TOKEN .env | cut -d= -f2)
   curl -X POST -H "X-Radar-Token: $TOKEN" http://localhost:8000/run   # 첫 실행: 기준 스냅샷 + 2주 백필
   curl http://localhost:8000/runs/latest
   curl http://localhost:8000/ready
   ```
6. Docker Desktop → Settings → General → **Start Docker Desktop when you sign in** 체크
7. n8n 에서 radar-api 를 부를 때: HTTP Request 노드 URL `http://radar-api:8000/run?only_if_due=true`,
   인증은 **Header Auth credential** (`X-Radar-Token` = .env 의 토큰) 로 저장한다. 워크플로우에 토큰을 직접 쓰지 않는다.

## 실제 실행 스모크 테스트 (v1.2)
실제 키·실제 소스로 1회 돌려 보고서를 만든다. 운영 DB 와 분리된 `data/smoke/` 를 쓴다.
```bash
# .env 에 ANTHROPIC_API_KEY, RADAR_API_TOKEN, N8N_VERSION 필수 (compose 가 N8N_VERSION 없으면 거부)
docker compose build radar-api
docker compose run --rm radar-api python -m app.tools.smoke          # 예산 $0.30, 호출 25회, 백필 3일
cat data/smoke/report.md
```
- 상한 조정: `-e SMOKE_BUDGET_USD=0.5 -e SMOKE_MAX_CALLS=40` · 초기화: `--reset` · Sheets 포함: `--sheets`
- 페이지 감시는 첫 실행에서 기준 스냅샷만 남긴다. 변경 감지는 다음 날 한 번 더 실행해서 확인
- 실행 전 Anthropic 콘솔에서 월 사용 한도를 걸어 둘 것 (코드 상한과 별개의 최종 방어선)

## API
| 메서드 | 경로 | 설명 |
|---|---|---|
| GET | `/health` | 프로세스 생존 (Docker healthcheck) |
| GET | `/ready` | 실제로 일할 수 있는지: DB, 키 설정, 마지막 성공 시각, 연속 실패 소스 |
| POST | `/run?only_if_due=true` | `X-Radar-Token` 필수. 실행 시점이 됐을 때만 실행 (n8n 이 30분마다 호출). 강제 실행은 10분 쿨다운 |
| GET | `/runs/latest` | 최근 실행 결과: 수집 수, 변경 수, 실패 소스, LLM 비용, 경고 |
| GET | `/sources/status` | 소스별 마지막 성공 시각, 연속 실패 횟수 |

## 구조
```
config/
  sources.yaml        감시 소스 (tier, kind, render)
  taxonomy.yaml       층(분야) 7개 + 변경 유형 + 알림 기준 + AI 키워드 1차 필터
  rules.yaml          중요도 규칙 (점수 / 보너스 / 상한)
  prompt_extract.md   추출 프롬프트 (원문 보호 규칙 포함)
radar/
  app/collect/        RSS, HF Papers, HN 수집기 + Scrapy 실행기
  app/normalize.py    HTML → 본문 Markdown (selector 또는 trafilatura)
  app/diff.py         노이즈 제거 후 줄 단위 diff
  app/llm.py          Claude 호출 + 예산 가드
  app/scoring.py      규칙 엔진, 근거 검증
  app/pipeline.py     실행 오케스트레이션
  app/sheets.py       Sheets upsert (사람이 쓰는 열은 덮어쓰지 않음)
  crawler/            Scrapy 프로젝트 (fetch 스파이더, Playwright)
  tests/              네트워크 없는 파이프라인 테스트
```

## 보안·신뢰성 (v1.1)
| 위험 | 대응 |
|---|---|
| SSRF | http/https 만, 소스별 허용 도메인, 사설·루프백·링크로컬 IP 차단. Scrapy 미들웨어가 리다이렉트 포함 매 요청 재검사, Playwright 하위 요청은 사설 IP·이미지/폰트 차단 |
| 비밀 노출 | 크롤러 서브프로세스에는 PATH·프록시 등 허용 목록 환경변수만 전달 (API 키·토큰 없음). 컨테이너는 non-root(UID 1000) |
| 프롬프트 인젝션 | 본문을 `<document>` 경계 안에 넣고 지시문 무시 규칙 명시. 의심 문구는 표시만 하고, 실질 방어는 "공식 + 검증 통과일 때만 긴급" 게이트 |
| LLM 출력 오류 | Pydantic 으로 enum·날짜·boolean·길이 재검증. 잘린 응답 거부. 실패는 30분·60분 간격으로 최대 3회 재시도 |
| 데이터 유실 | 체크포인트와 항목 저장, 스냅샷과 변경 이벤트를 각각 한 트랜잭션으로. 직전 성공보다 48시간 앞부터 겹쳐 수집 |
| 출처 변질 | 출처는 `item_sources` 에 각자 보존, 등급 승격 없음. 공식 글이 나중에 오면 공식 본문으로 따로 분석 |
| 비용 | 호출 전 최대 비용(입력 추정 + 최대 출력)을 더해 월 예산 확인, 호출마다 `llm_usage` 에 즉시 기록 |
| CSRF·무단 실행 | `/run` 토큰 필수 (브라우저 단순 POST 는 커스텀 헤더를 못 붙임), 포트 127.0.0.1 바인딩 |
| 공급망 | Python 패키지 버전 고정, n8n 이미지 버전 `.env` 필수 |

**남은 위험 (v2)**: DNS 해석 후 응답이 바뀌는 DNS rebinding, Playwright 하위 요청의 호스트명 기반 사설망 접근은 완전히 막지 못한다 → 크롤러 컨테이너 분리 예정. 문서 하나에 변경이 여러 개면 하나로 요약되는 한계(1:N 추출)도 v2.

## 테스트
WSL 안에서 (네트워크·API 키 불필요, 수집기·Scrapy·Claude 는 가짜로 대체):
```bash
cd radar && python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt && python -m pytest -q
```

## 진행 상황
- [x] Day 1 — 수집(RSS/API/Scrapy/Playwright), 정규화·diff, Claude 추출, 규칙 점수, 중복 병합·재점수, 예산 가드, `/run` API, Sheets upsert
- [x] v1.3.3 — 조건부 요청 304(변경 없음)를 리다이렉트로 오인해 "too many redirects" 나던 버그 수정, 목록 밖 레이어는 other 로 낮춤, 보고서에 버전·페이지 변경 항목·원문 수집 대기 표시 (테스트 102개)
- [x] v1.3.2 — 분석 대기열 우선순위: 페이지 변경 → T1 → T2 → T3 (호출 상한에 걸려도 문서 변경이 뒤로 밀리지 않음) (테스트 100개)
- [x] v1.3.1 — 백포트 중복 유사도 비교, 논문 사건 1개, 이미 제거된 기능도 지원 종료 근거로 인정, 원문 수집 실패 이유 기록 (테스트 99개)
- [x] v1.3 — 실제 실행(2026-12-09) 결과 반영: 출처 성격(channel)별 점수(라이브러리 일반 기능 추가는 알림 없음), 보안은 자사 제품 패치만, 백포트 중복 사건 제거, 이동 태그·프리릴리스 건너뛰기, 문서당 의미 있는 변경 최대 3개, 🚨 breaking 표기 인식, 이전한 소스 주소 반영 (테스트 94개)
- [x] v1.2 — 사건 1:N(events) + 사건별 근거 검증(주장-근거 대조, 삭제 줄 제외), 분석·재시도를 수집 주기와 분리(maintenance 실행), 원문 수집 상태 영속화, 호출 시도 카운트·비용 예약/정산, 공통 HTTP 경로, 스모크 테스트 도구 (테스트 84개)
- [x] v1.1 핫픽스 — 외부 리뷰 반영: 유실 방지 트랜잭션, 검증 게이트, 출처 분리, 재시도, 출력 검증, 호출별 비용, SSRF 완화, 토큰 인증 (테스트 62개)
- [ ] Day 2 — n8n 워크플로우(30분 체크 · 금요일 리포트 · 마감 리마인더), Discord 봇(이모지 피드백 동기화), 관련도 가중치 학습, Gmail 주간 리포트
- [ ] 운영 1~2주 — 판정 일치율, 무시율, 수집 성공률, 비용 기록
