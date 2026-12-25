# Changelog

## 2026-12-25 — 브라우저 수집의 CPU를 줄인다

- 그림과 웹 글꼴을 Chromium 시작 옵션으로 끈다. 예전에는 요청을 하나씩 멈췄다 거절해 문서마다 그림 수만큼 프로세스 사이를 오갔다.
  서버로 가는 요청은 전과 같다(예전에도 그림은 나가지 않았다). CDP 차단은 media와, 옵션이 듣지 않을 때를 위해 남긴다.
- 지역을 고를 때 결과 문서의 본문을 세 번 옮기던 것을 한 번으로 줄였다.
- 자동 이동으로 앞 문서의 본문이 폐기되면 현재 문서를 확인하고 이어 간다. 예전에는 확인을 지나고도 본문을 다시 읽다 실패했다.
- 지역을 고른 뒤 차단 확인과 본문 받기를 합쳐 `timeout_ms`로 묶는다. 예전에는 차단 확인에 제한이 없었다. 오류는 같은 시간 초과다.
- 화면을 다루는 순서, 요청 수, 대기, 읽은 값은 그대로다. 끈 그림에서는 `load`와 `error` 이벤트가 나지 않는다.

## 2026-12-23 — 일부 시도만 읽은 지역 목록으로 수집하지 않는다

- 운영 transport 유가 수집에서 2026-10-25~12-20 사이 9회가 시도 16곳 중 앞의 9곳(154개 시군구)만 모으고도 정상
  완료했다. 로그를 확인한 2회는 처음 읽은 시도 선택 상자에 이미 9곳만 있었다(운영 로그의 `done=1/9`). 화면이 왜 9곳만
  보였는지는 확인하지 못했다. 예전 코드는 옵션이 하나라도 있으면 목록이 다 온 것으로 봤다.
- 시도 목록을 읽을 때 문서 완료와 `min_sido_count`(기본 16)개의 서로 다른 시도를 `timeout_ms`까지 기다리고, 끝내 모자라면
  `OpinetIncompleteRegionsError`(`OpinetServerError` 하위, `level`·`found`·`expected`)로 끝낸다. 가격 요청과
  체크포인트의 지역 목록 저장보다 먼저 실패한다.
- 모자랄 때 원인을 가를 상태를 WARNING 두 줄로 남긴다. `(page)`는 화면에서 읽은 시도 수·이름과 준비 상태·크기,
  `(server)`는 서버가 처음 보낸 문서의 시도 수·이름과 문서·선택 상자가 닫혔는지다. 받는 쪽이 줄을 1,000자로 잘라도
  두 목록이 남도록 줄마다 1,000자를 넘지 않는다. 로그인 없는 공개 화면이라 개인정보와 키는 없다.
- `min_sigungu_count`(기본 1)를 추가했다. 전국 수집을 하는 호출자가 시군구 수의 하한을 정할 수 있다.
- 시군구가 모자라면 시도별 시군구 수를 WARNING 한 줄로 남긴다.
- 시도가 모자란 예전 체크포인트는 진행분이든 완료분이든 이어받지 않고 버린다.
- 지역 목록에서 실패한 체크포인트는 시작 시각을 물려주지 않는다. 물려주면 `checkpoint_max_age`(12시간)가 처음 실패한
  때부터 흘러, 몇 시간 뒤의 정상 수집이 도중에 `Opinet checkpoint expired during collection`으로 버려진다.
- 시군구 목록은 원래 새 문서의 완료 또는 JSON 응답과의 일치를 확인하고, 탭은 목록이 아니라 고정된 두 개라
  같은 결함이 없다. 읍면동(`query_level="dong"`)은 읍면동이 없는 시군구와 구분할 수 없어 그대로 뒀다.

## 2026-12-02 — 원천 형식 변경 감지

- 공식 API 5종(`avgAllPrice`·`lowTop10`·`aroundAll`·`detailById`(+`OIL_PRICE`)·`areaCode`)과 브라우저
  수집기 `searRgCircleAjax.do` 응답에 "모델 필드 → 원천 alias" 표를 두고, 응답의 모든 행에서 검증된
  필드의 키가 사라지면 `OpinetSchemaDriftError`(`OpinetServerError` 하위)로 실패한다. 값이 빈 것·일부 행만
  빠진 것·새 키 추가는 실패가 아니다. 오류에는 값 없이 필드·alias·처음 보는 키만 싣는다.
- 브라우저 화면(DOM) 경로는 결과 행이 있는데 아는 상세 링크 함수가 하나도 없으면 알린다(미검증이라
  경고). 예전에는 아무 기록 없이 모든 행을 건너뛰고 빈 지역으로 돌려줬다.
- `OpinetClient`·`OpinetBrowserCollector`·`parse_browser_response`에 `schema_drift="raise"|"warn"`을
  추가했다. 기본은 `"raise"`.
- 검증/미검증 구분: 실응답 표본이 없는 표(2026-12-02 현재 전부)는 `verified=False`라 필드가 사라져도
  `OpinetSchemaDriftWarning` 경고만 낸다(메시지 `[미검증]`, `unverified_fields`). transport 유가 수집이
  추측으로 멈추지 않게 한다. 승격 절차는 `src/opinet/_schema.py` 머리말.
- 모든 형식 변경을 logger `opinet`에 매번 남긴다(키 이름만, 기본 WARNING). 지역마다 부르는 브라우저
  `searRgCircleAjax.do` 표는 실응답 표본을 남길 때까지 미검증 필드만 사라진 경우 INFO로 남긴다.
- 한 지역(서울 종로구) 화면 조회 1회 실측: 시군구 조회는 `searRgSelect.do` HTML(DOM 경로)로만 응답했고
  JSON은 오지 않았다. 응답 형식·DOM 행 키(값 없음)를 `tests/fixtures/schema-drift/`에 남겼다.
- 미승인 키의 `RESULT.OIL: []`은 실제 0건과 구분할 수 없음을 문서화했다(`strict_empty` 기본값은 유지).


## 2026-11-23 — 문서 이동이 먼저 폐기한 시각 요청 차단은 실패로 세지 않는다

- 운영 transport(odroid) 유가 수집 2026-11-11~23 정기 run 36건 중 15건이 실패했고 그중 13건이
  `resource policy failed command=Fetch.failRequest cause=Error`였다. 13건 모두 LPG 탭 수집 중
  (지역 검색 이동이 반복되는 구간)에 났고, 2026-11-20 수정(#29) 뒤에도 계속됐다(예: 11-21 23:02 재개 run은 LPG 탭
  시작 18초 만에 실패). cause 클래스가 session 분리(`TargetClosedError`)가 아닌 일반 protocol `Error`이고,
  실제 Chromium 회귀에서 문서 이동이 만든 오류가 정확히 이 형태(`Invalid InterceptionId`)다.
- 문서 이동이 Request 단계에서 멈춘 이미지·글꼴 요청을 먼저 폐기하면 늦게 도착한
  `Fetch.failRequest`는 `Invalid InterceptionId`로 거절된다. 그 요청은 네트워크로 나가지 않았으므로
  차단 목적은 이미 달성됐다. 이 경우만 실패로 세지 않고 횟수를 INFO 로그로 남긴다.
- session 분리·`Fetch domain is not enabled`·그 밖의 protocol 오류는 지금처럼 첫 안전 경계에서 실패한다.
- 실패 문장에 고정 CDP 사유를 `reason=`으로 덧붙인다(URL·헤더·본문은 싣지 않는다). 이번 판정의
  근거가 추론이었으므로 다음 운영 실패는 사유를 직접 확인할 수 있게 한다.

## 2026-11-21 — 지정 지역 브라우저 조회

- 기존 시도·시군구 코드로 한 브라우저에서 필요한 지역과 탭만 조회하는 `open_region_search()`를 추가했다.


## 2026-11-20 — 시각 자원 차단의 종료 경합과 조기 실패

- 진행 중인 CDP 시각 자원 차단 명령을 먼저 회수한 뒤 Fetch를 끄고 detach한다.
  정상 본문 종료와 늦은 차단이 겹쳐 발생하는 "Fetch domain is not enabled" 오류를
  실제 Chromium 로컬 회귀로 재현하고 수정했다.
- 실제 차단 실패는 지역 탐색 전·지역 처리 경계·완료 전의 제한된 검사에서 원래 cause와 함께
  전달한다. 실패한 지역을 완료 checkpoint로 기록하거나 전체 수집 뒤에만 실패를 알리지 않는다.
- Image·Font·Media 차단, 문서/지역/탭/응답 검증, HTTP 캐시, 요청 예산·무작위 지연,
  기존 5초 정리 상한과 취소·인증 오류 보존은 유지한다. Protocol 오류를 무시하지 않는다.
- navigation 중 Invalid InterceptionId는 여전히 실패한다. 과거 운영 오류의 내부 CDP
  cause는 기록되지 않아 이 종료 경합과 동일한 원인인지, 전국 수집 시간이 개선됐는지는 미확정이다.

## 2026-11-20 — 자동 조회 재사용의 불필요한 버튼 대기 제거

- 검증된 시군구 자동 POST 결과를 재사용할 때 실제로 누르지 않는 조회 버튼용 대기를 생략한다.
  지역 선택의 무작위 대기는 유지하고 수동 조회·scope 불일치·동일 지역 선택 fallback은 기존 대기를 유지한다.
- DOM 완료·지역·탭·문서 전환 검증, 오류·재시도·취소와 체크포인트 계약은 유지한다.
  실제 전국 수집의 시간 단축은 미측정이며 장시간 수집의 전체 원인을 해결했다고 주장하지 않는다.

## 2026-10-24 — 시각 자원 차단 중 HTTP 캐시 유지

- 사용자 최종 요청에 따라 클릭·선택별 독립 무작위 지연을150~850ms(평균500ms)로 조정한다.
- CDP 정리를5초로 제한해 무응답이어도 수집 취소와 browser 종료가 진행되도록 한다.
- 정리 실패가 원래 취소·인증·요청 제한 오류를 덮지 않아 반복 수집기의 취소를 보존한다.
- Playwright 요청 라우팅 대신 Chromium CDP의 Image·Font·Media 요청만 차단해 JS·CSS 캐시를 유지한다.
- 초기 GET·반복 form POST에서도 스크립트·스타일·가격 fetch가 정상이고 JS·CSS 다운로드는
  한 번인지 실제 Chromium과 로컬 HTTP 서버로 검증한다. 전국30분 목표는 운영 미측정 상태다.

## 2026-10-24 — 체크포인트 작성자 경합 구분

- 실제 SQLite BUSY/LOCKED만 공개 `OpinetCheckpointBusyError`로 구분한다.
- 다른 수집기가 소유한 체크포인트와 디스크·I/O·형식 오류를 같은 상태로 숨기지 않는다.

## 2026-10-24 — 무작위 조작 대기와 HTML 결과 대기 단축

- 기본 클릭·선택 대기를 0.25~1.25초에서 0.15~0.85초로 줄이고 매 조작의 랜덤성을 유지한다.
- 시군구 선택이 이미 보낸 정상 조회 POST의 지역·탭·검색 모드·필터를 검증해 결과를
  재사용하고 중복 버튼 조회를 줄인다. 지역 AJAX 목록과 실제 옵션의 일치를 확인한다.
- image/font/media만 제외하고 HTML 문서 완료·선택 지역·활성 탭 검증을 유지해
  load handler의 동적 추가 행도 보존한다. 후속 보완에서 HTTP 캐시도 유지한다.
- 30분은 실제 전국 실행으로 검증할 목표이며 미검증 속도 향상률을 보장하지 않는다.

## 2026-10-24 — 지역 체크포인트와 저장 재개

- 선택적인 영속 체크포인트로 지역 목록·완료 결과·요청 예산을 보존하고 미완료 지역부터 재개한다.
- 완료 스냅샷을 원래 시각으로 재전달하고 DB commit 뒤 명시적으로 소비 완료를 기록한다.
- 시군구 조회의 읍면동 탐색을 제거한다. `regions` 개수는 실제 조회 단위를 따른다.
- 지역 선택·DOM 시간 초과와 HTTP 5xx도 새 문서에서 한 번 재시도한다.

## 2026-09-14 — async-only와 공통 TPS

OpinetClient를 native async 하나로 통합했다. 모든 조회·디버그에 await, 격자 순회에 async for를 사용한다. 공통 AsyncTokenBucket, max_rps/rate_limiter를 공개하고 재시도·리다이렉트마다 TPS를 적용한다. 동기 HTTP·Async 접두사·aio를 제거하고 비동기 VWorld 연동과 동시 디버그를 지원한다.

이 프로젝트의 주요 변경 사항을 기록합니다. 형식은 [Keep a Changelog](https://keepachangelog.com/ko/1.1.0/)를 따릅니다. 아직 PyPI에 배포되지 않았으므로 버전 태그 없이 모든 항목을 `[Unreleased]`에 시간순(최신 항목이 위)으로 기록합니다.

## [Unreleased]

- Python 기준을 3.12로 올렸다(`requires-python >=3.12`). 쓰는 앱이 모두 3.12다. CI도 3.12 하나로 돌린다. 공개 API와 해석 결과는 그대로다.

### Fixed
- 지역별 화면 수집에서 한 지역(시군구)의 '조회' 검색 응답이 시간 초과되면 검색 화면을 새로 열고
  탭·지역을 다시 고른 뒤 그 지역만 한 번 다시 조회한다(첫 시도의 늦은 응답을 쓰지 않는다). 재시도
  요청은 `max_search_requests` 상한에서 차감하며, 여유가 없으면 재시도하지 않는다. 지역 선택 단계·결과
  DOM 대기의 시간 초과, 인증 거부·429·차단 화면·파싱 오류는 재시도하지 않는다. 재시도로 성공한 조회는
  경고 로그와 `OpinetBrowserSnapshot.region_retry_count`로 드러난다.
- 지역 선택·검색 실패 진단이 한글 지역 이름을 모두 `target=non-numeric`으로 뭉개던 문제를
  고쳤다. 숫자 코드는 그대로, 이름은 한글 음절·숫자만 남겨 12자로 자른 시도/시군구 경로와
  `attempt`/`attempts`를 남긴다. 응답 이후 DOM 대기 시간 초과도 원 예외 문자열 없이 같은
  형식으로 정제한다(재시도는 하지 않는다).
- HTTP 200의 서비스 이용 불가 HTML을 정상 검색 화면으로 오인하지 않고 조기 실패시킨다.
  브라우저 응답 대기 오류는 단계와 최근 요청 종류로 진단하며 비밀 URL·본문은 기록하지 않는다.
- 서로 다른 검색지역의 같은 주유소 ID를 전역으로 병합해 유효 가격과 주유소/충전소
  출처가 후행 빈 값으로 소실되지 않도록 수정. 가격·갱신 시각은 같은 입력의 쌍으로
  선택하며 대표 지역은 최초 검색 문맥으로 명시.
- Playwright가 검색 화면 자동 이동 후 이전 응답 본문을 폐기한 경우 현재 오피넷 검색
  문서를 검증하도록 수정. 차단 화면·외부 이동·일반 네트워크 오류는 계속 실패 처리.
- README 라이선스 표기 오류(MIT → GPL-3.0-or-later)를 실제 `pyproject.toml`/`LICENSE` 값과 일치하도록 정정.

### Added
- 지역별 화면 수집(`OpinetBrowserCollector.collect_page`)이 단계별 진행을 `INFO` 로그로 남긴다:
  지역 탐색의 시도별 진행·완료(지역 수), 탭(주유소/충전소) 시작·끝, 탭 안의 시도 단위 진행
  (`done=i/N`, 누적 주유소 수, 재시도 수)과 탭·전체 경과 시간. 느린 호스트에서 어디서 시간이 드는지
  보기 위한 것이며 지역 식별자는 기존 진단과 같은 정제 규칙(`_region_label`)을 따른다.
- `opinet.experimental.OpinetBrowserCollector`: Playwright 기반 지역별 공개 화면 수집기. 시도·시군구·읍면동 목록, 주유소·충전소, 유종별 가격·갱신시각, 상표·부가정보·관찰 가능한 원시 응답 필드를 보존하며 요청 부하 분산용 무작위 화면 간격과 기본 8시간 수집 간격, 최근 24시간 최대 3회 실행 제한을 제공한다. 지역 AJAX/응답 상태 검증, 요청 상한, 접근 거부 감지, 리소스 정리와 실패 콜백을 포함한다.
- 서비스키 공백/개행 자동 제거와 `.env` 기본 로드, 공식 5개 API 카탈로그(`get_api_catalog_options()` 등), Streamlit Debug Trace 표시용 `DebugRun`, fixture 저장/replay 문서와 예제 앱(`examples/streamlit_debug_app.py`).
- `StationDetail.to_normalized()`와 `NormalizedFuelStationDetail`, `NormalizedFuelStationDetailPrice` DTO.
- PEP 561 `py.typed` marker와 package data 설정. wheel/sdist 설치 후 `import opinet`, downstream mypy smoke 테스트 추가.
- `opinet.normalized` Pydantic DTO 계층(`NormalizedFuelAverage`, `NormalizedFuelStation`, `NormalizedFuelRegionCode` 등), KST datetime helper, JSON-safe raw 변환 helper, 모델별 `to_normalized()`.
- 공용 normalized layer: `FuelType`/`ProductCode` 양방향 매핑, `Station` product/trade context, 좌표 tuple helper, `AreaCode` helper(`code_level`, `parent_sido_code`, `bjd_sido_prefix`), 읽기 전용 `raw` payload 보존.
- 공식 5개 엔드포인트 구현, fixture 기반 네트워크 없는 테스트 115개, mypy/coverage 검증, 반복 실수 방지 체크리스트.
- 응답 데이터 Python 네이티브 타입 변환(`date`/`time`/`float`/`bool`/enum), 시도코드 ↔ 법정동코드 매핑.
- `opinet-api.md` 초기 명세서 작성. 공식 사이트 기준 5개 API 검증, 시도코드/필드 의미 정정.

### Changed
- Playwright 공개 화면 수집기의 기본 `timeout_ms`를 30초에서 60초로 늘렸다. 지연된
  화면 응답을 기다리는 제한만 조정하며, 추가 요청·자동 재시도·접근 제한 우회는 하지 않는다.
- Playwright 지역별 화면 수집기의 기본 반복 주기를 8시간으로 조정하고, 하나의 반복 작업이 최근 24시간에 최대 3회만 실행되도록 제한.
- Windows/PowerShell 환경에서 `rg` 실행이 권한 문제로 실패할 때의 우회 명령(`git ls-files`, `Get-ChildItem -Recurse -File`, `Select-String`)을 문서화.
- 문서의 파일 위치 표기를 프로젝트 루트 기준 상대 경로로 고정하고, Python 내부 문서(docstring/주석)는 한글로 작성한다는 규칙을 추가.
