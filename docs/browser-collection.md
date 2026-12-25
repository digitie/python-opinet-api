# 지역별 웹 화면 수집기

## 2026-12-25 그림과 글꼴을 끄는 자리

그림과 웹 글꼴은 Chromium 시작 옵션(`_VISUAL_RESOURCE_ARGS`)으로 끈다. 요청이 생기지 않으므로 아래의 CDP 차단이 하나씩
거절할 것도, 문서 이동과 겹쳐 폐기되는 차단도 없다. CDP 차단은 media와, 옵션이 듣지 않는 브라우저를 위해 남긴다.
시군구 선택이 받은 결과 문서는 본문을 한 번만 옮긴다. 차단 확인이 본문을 끝까지 받았으면 다시 읽지 않는다.

화면을 거치지 않고 검색 문서를 직접 요청하는 방법은 쓰지 않는다. 서버 문서에 결과 행이 모두 있어 CPU는 더 줄지만, 사이트의
접속 대기열과 문서마다 주는 토큰을 건너뛰게 된다. 수집기는 화면의 스크립트가 하는 순서를 그대로 따른다.


## 2026-11-23 문서 이동이 폐기한 차단 대상

지역 검색·탭 전환은 문서 이동이다. 이동은 같은 문서의 이미지·글꼴 요청을 취소하는데, CDP
Fetch가 그 요청을 Request 단계에서 멈춰 둔 상태였다면 Chromium은 interception을 폐기하고 늦게
도착한 `Fetch.failRequest`를 `Invalid InterceptionId`로 거절한다. 요청은 전송되지 않았으므로 정책의
목적은 달성됐다. 이 한 가지만 실패로 세지 않고(INFO 로그에 횟수), session 분리·도메인 비활성 등
다른 protocol 오류는 여전히 첫 안전 경계에서 수집을 멈춘다. 실패 문장에는 고정 CDP 사유
(`reason=`)를 붙인다. 실제 Chromium 회귀 두 개가 각각 "이동은 계속 진행", "분리는 실패"를 검증한다.


## 2026-11-20 CDP 시각 자원 차단 수명

정책 종료는 먼저 새 callback 수신을 끝내고, 이미 생성된 차단 작업을 기다린 뒤
Fetch.disable과 detach를 수행한다. 순서를 반대로 하면 정상 완료 중에도 늦은
Fetch.failRequest가 "Fetch domain is not enabled"로 실패한다. 실제 Chromium에서
차단 전송만 지연하고 본문을 종료하는 회귀가 기존 코드에서는 실패하고 수정 후에는 통과한다.

실제 policy 실패는 숨기지 않는다. 내부 수집의 탐색 전·지역 처리 경계·완료 전에서
진행 중인 차단을 기존 5초 상한으로 확인하고, 실패하면 안전한 command/예외 클래스와
원래 cause를 전달한다. 검사가 실패한 지역은 완료 checkpoint로 저장하지 않는다.
전체 수집의 요청/시간 상한이나 무작위 지연은 늘리지 않는다. 공개 collect_page의 인자는 같다.

별도 실제 Chromium 회귀는 navigation으로 무효화된 ID와 강제 CDP detach를
숨기지 않고 탐색 전에 실패하는지, context 종료가 기존 취소·인증 오류를 보존하는지 확인한다.
과거 운영 run은 전체 지역 완료 후 resource policy 오류로 저장이 취소됐지만 내부 CDP
cause가 없어 같은 종료 경합이라고 단정하지 않는다. 운영 crawl이나 새 provider 요청은
이 변경의 로컬 검증에 포함하지 않았다. Invalid InterceptionId를 무조건 무시하는 우회도 없다.

## 2026-11-20 자동 POST 재사용의 조작 대기

시군구 선택의 main-frame POST가 지역·탭·검색 모드·필터 검증을 통과하면 해당 결과를
재사용한다. 이때 지역 선택 helper의 기존 0.15~0.85초 무작위 대기는 이미 적용됐으므로,
실제로 누르지 않는 조회 버튼용 추가 대기만 생략한다. 수동 조회 버튼을 누르는 fallback은
그대로 대기하며 DOM 완료·선택값·활성 탭·문서 전환 검증도 유지한다.

로컬 회귀는 주유소·LPG의 정상 자동 경로와 필터·탭·iframe·중복 필드·동일 선택의 수동
fallback을 확인한다. 230지역·2탭이 전부 자동 결과를 재사용한다면 평균 0.5초 대기
460회를 덜 수행하는 230초 모델이지만, 실제 전국 시간이나 장시간 수집의 원인 증거가 아니다.
동시성·요청 예산·단계별 timeout·8시간 수집 주기는 바꾸지 않는다.

체크포인트의 실제 SQLite BUSY/LOCKED(확장 코드 포함)는 `OpinetCheckpointBusyError`다.
`pending_snapshot()`도 같은 타입을 전달한다. 호출자는 다른 수집기가 진행 중임을 구분해
기존 저장 성공·예약을 유지할 수 있다. 디스크·I/O·형식 오류는 이 타입으로 바꾸지 않는다.

## 2026-10-24 수집 시간 단축

기본 화면 조작 간격은 매번 독립적으로 뽑는 **0.15~0.85초 무작위 대기**다.
기존 0.25~1.25초보다 평균 대기는 0.75초에서 0.50초로 줄지만 랜덤성은 유지한다.
지역 선택 AJAX 완료·선택값 일치·검색 응답 검증은 생략하지 않는다.
지역 선택은 헤더 수신뿐 아니라 응답 본문 완료까지 제한 시간 안에 기다린 뒤
하위 목록과 선택값을 확인한다. 빈 결과도 선택 지역·활성 탭이 맞아야 확정한다.

가격 파싱에 쓰지 않는 `image`·`font`·`media` 요청만 제외하고 문서·스크립트·스타일·
XHR·fetch는 유지한다. HTML은 문서 완료 뒤 읽어 `load` handler가 추가하는 결과도
포함한다. 이미지의 `alt` 등 DOM 속성은 보존한다. Chromium CDP `Fetch`에서 세 시각 자원
타입만 차단한다. HTTP 캐시를 비활성화하는 Playwright 요청 라우팅은 등록하지 않는다.
같은 페이지의 초기 GET·두 번의 form POST를 로컬 HTTP 서버로 검증해 JS·CSS는 각각
한 번만 다운로드하고 매 문서의 스크립트 실행·스타일·가격 fetch는 유지되는지 확인한다.
운영 전국 수집 시간은 실제 실행으로 별도 확인한다.

실제 공개 화면에서 시군구 선택이 이미 결과 문서 POST를 보낸다. 시군구 모드에서 해당
선택이 낸 main-frame 문서 응답의 지역·빈 읍면동·검색 모드·탭·빈 상호/주소 필터가 모두
일치할 때 이를 재사용해 조회 버튼의 중복 POST를 줄인다. 동일 지역 선택이나 필터 등
조건이 맞지 않으면 기존 조회 버튼으로 진행한다. 코드에서 form을 직접 제출하지 않는다.
활성 탭은 부모 `li.sel`과 `BTN_DIV`·`LPG_YN`도 함께 확인한다.

시도 선택은 공개 `sigunguGisAjax`의 `result` 배열과 `SIGUNGU_NM`을 읽고 화면 옵션의
값·이름·순서를 정확히 대조한다. 정상 빈 목록도 본문과 대조하므로 고정 대기 길이에
의존해 이전 목록을 읽지 않는다. 시군구 선택의 문서 이동은 새 문서 완료를 확인한다.
기존 전국 문서 조회량 약1150회에서 탐색·중복 버튼 조회를 줄인 약460회는 요청량 모델이며,
실제 시간 단축률은 아니다. 자동 조회의 시간은 `selection` 누적 시간에 포함된다.

전국 약230개 시군구·460회 검색의 30분 목표는 조작1150회 가정 시 랜덤 대기가 평균
약575초다. 시작·탐색 약120초를 더하면 나머지 지역 선택·응답·파싱 평균이 검색당
약2.4초 이하여야 한다. 이는 시간 예산이며 운영 실측
보장이 아니다. `selection`·`response`·`results` 누적 로그로 실제 병목을 확인한다.
실제 전국 수집을 30분 안에 완료하기 전에는 목표 달성으로 보고하지 않는다.

CDP 종료 정리는 최대5초다. 무응답이면 남은 소유 작업을 취소·회수하고 바깥의
context·browser 종료로 진행한다. 수집 취소가 리소스 차단 정리 때문에 무한 대기하지 않는다.
정리 실패는 원래 취소·인증·요청 제한 등 수집 오류를 덮지 않는다. 반복 수집기도 명시적
취소 후 일반 실패 대기로 돌아가지 않고 종료한다.

## 2026-12-23 지역 목록 완전성

전국 수집은 시도 목록이 `min_sido_count`(기본 16)개 이상일 때만 진행한다. `timeout_ms`까지 기다려도 모자라면
가격을 요청하지 않고 `OpinetIncompleteRegionsError`로 끝나며, 다음 실행은 지역 목록부터 다시 읽는다.
이때 `Opinet browser incomplete sido list (page)`와 `(server)` 경고가 화면과 서버 문서의 시도 수·이름을 따로 남긴다.
시도가 통합돼 실제로 줄면 이 값을 낮춘다. 시군구 하한이 필요하면 `min_sigungu_count`를 준다. 시군구는
통합·분구로 늘고 줄므로 라이브러리는 기본값을 두지 않는다.

## 2026-10-24 재개와 수집 비용

`OpinetBrowserCollector(checkpoint_path="/persistent/opinet.sqlite3")`는 지역별 정상 결과를
SQLite에 확정한다. 다음 실행은 저장된 지역 목록과 완료 지역을 읽고 미완료 지역부터
진행한다. 정상 빈 결과도 완료로 기록하고 요청 예산은 요청 전에 확정해 재기동으로
초기화하지 않는다. 같은 경로는 단일 작성자만 사용하며 프로세스 종료 시 잠금 DB의
잠금은 OS가 해제한다. 두 파일은 영속 디렉터리에 둔다. 디스크 부족·손상은 성공이 아니다.

전체 완료 뒤 `collect_once()`와 `pending_snapshot()`은 브라우저를 시작하지 않고 원래
`collected_at`의 같은 결과를 반환한다. 호출자는 DB commit 뒤
`collector.acknowledge_snapshot(snapshot)`을 호출한다. 저장 실패는 외부 재조회 없이
복구하고, commit 뒤 확인 기록 전 중단은 같은 결과를 멱등 저장해 복구한다. 미완료
결과는 완결 스냅샷으로 제공하지 않는다. 기본 유효기간은 시작부터 12시간이며
`checkpoint_max_age`로 최대 24시간까지 설정한다. 만료·조회 범위 변경·소비 완료 때
새 수집을 시작한다. 진행 중 만료도 거부해 오래된 결과를 최신으로 오인하지 않는다.

`sigungu`는 시도별 시군구 목록만 탐색한다. 읍면동 전체 탐색 후 시군구로 축약하던
불필요한 화면 전환을 제거했다. `snapshot.regions`와 `region_count`는 시군구 목록이며
`dong`에서는 기존 읍면동 목록을 유지한다. 주유소 지역 문맥과 실제 검색 범위는 같다.
지역 선택·검색·DOM 시간 초과와 HTTP 5xx는 새 검색 문서에서 탭·지역을 다시 선택해
한 번 재시도한다. 인증 거부·429·차단·파싱 오류는 그대로 실패한다. 아래 과거 설명 중
검색 응답만 재시도한다는 제한은 이 절로 대체한다.

`opinet.experimental.OpinetBrowserCollector`는 공식 open API에 포함되지 않은
실험 기능입니다. `https://www.opinet.co.kr/searRgSelect.do`의 공개 화면을
Playwright로 열고, 화면의 지역 선택과 조회 동작을 수행한 뒤
`searRgSelect.do` HTML 결과 또는 `searRgCircleAjax.do` JSON 결과를
typed dataclass로 변환합니다.

## 설치

```bash
pip install -e ".[browser]"
playwright install chromium
```

## 기본 사용

```python
import asyncio

from opinet.experimental import OpinetBrowserCollector


async def save(snapshot):
    for station in snapshot.stations:
        print(
            station.name,
            station.address,
            station.price_by_product,
            station.is_illegal,
            station.is_self,
        )


async def main():
    collector = OpinetBrowserCollector(
        # 시군구별 조회가 기본값이다. 읍면동별 조회는 요청 수가 크게 늘어난다.
        query_level="sigungu",
        headless=True,
    )
    snapshot = await collector.collect_once()
    await save(snapshot)


asyncio.run(main())
```

`headless=False`로 바꾸면 브라우저 창을 표시할 수 있다. 기본 User-Agent와
Chromium 설정을 사용하며 PC 브라우저로 위장하기 위한 패치나 stealth 플러그인은
사용하지 않는다. Playwright bundled Chromium 대신 시스템에 설치된 Chrome을
사용하려면 호환성 선택지인 `browser_channel="chrome"`을 명시할 수 있다.
지역 선택 AJAX와 검색 응답이 완료되고 실제 DOM이 갱신된 뒤 다음 단계로 진행하며,
HTTP 오류·접근 거부·CAPTCHA 응답은 빈 결과로 바꾸지 않고 실패시킨다.
초기 화면이 같은 검색 문서로 자동 이동해 Chromium이 이전 응답 본문을 폐기하면,
현재 문서와 응답이 모두 오피넷 HTTPS의 정확한 `/searRgSelect.do` 경로와 같은 query인지
확인한 뒤 그 HTML에서 차단 여부를 검사한다. 대기 시간은 collector의 `timeout_ms`를 따른다.
외부 주소·다른 화면으로의 이동과 일반 네트워크 오류는 복구 대상으로 취급하지 않는다.
기본 `timeout_ms`는 60초다. 이는 지연된 화면 갱신을 기다리는 상한이며, 차단·CAPTCHA
응답에 대한 자동 재시도를 뜻하지 않는다. 더 짧거나 긴 제한이 필요한 호출자는
생성자 인자로 명시할 수 있다.

한 지역(시군구 또는 읍면동)의 '조회' 검색 응답이 시간 초과되면 검색 화면을 새로 열고
(`page.goto`, 출처·차단 검사 포함) 탭과 지역을 처음부터 다시 고른 뒤 그 지역만 **한 번** 다시
조회한다. 같은 화면에서 다시 조회하면 첫 시도의 늦은 응답이 두 번째 조회의 결과로 쓰일 수 있기
때문이다. 그래도 실패하면 전체 수집을 실패시킨다. 재시도 사이에도 화면 조작 간격
(`action_min_seconds`~`action_max_seconds`)을 지키며, 재시도 요청은
`max_search_requests` 상한에서 차감된다. 첫 조회분(`지역 수 × 2탭`)을 예약하고 남은
여유가 없으면 재시도하지 않고 `retry=budget-exhausted`로 실패한다. 지역 선택 단계의 시간 초과
(같은 화면에서 다시 고르면 이미 선택된 값으로 보고 응답 검증과 하위 목록 대기를 건너뛴다),
결과 DOM 대기 시간 초과(차단·빈 화면일 수 있다), HTTP 401/403/429, 차단·서비스 불가 화면,
파싱 오류는 재시도하지 않는다. 재시도로 성공한 조회는 `opinet.experimental.browser` 경고 로그와
`OpinetBrowserSnapshot.region_retry_count`로 확인한다.

HTTP 200이어도 `The service is not available.` 오류 HTML이면 즉시 실패한다.
탭 전환·지역 선택·검색의 응답 대기 실패는 `OpinetServerError`에 단계·지역 식별자와
최근 8개 요청/응답/전송 실패 이벤트를 남긴다. 지역 식별자는 숫자 지역 코드면 그대로,
오피넷 화면처럼 값이 지역 이름이면 한글 음절·숫자만 남겨 최대 12자로 자른 값을 쓴다
(예: `phase=search:station:region=경기도/용인시수지구:attempt=2`, 그 밖의 문자열은
`redacted`). 지역 조회 실패에는 `attempts=1|2`가 붙는다. 인증 URL의 query, 헤더, 본문,
원 예외 문자열은 포함하지 않는다. 진단 자체는 같은 화면 동작만 관찰하며 요청을 추가하지 않는다.
HTTP 401/403/429와 취소는 기존 예외 의미를 유지한다. 오류 화면 감지가 과거 모든
timeout 원인의 해결을 뜻하지는 않으며, 실제 수집 복구는 별도로 확인해야 한다.
현재 이 안전 진단 범위는 응답 대기 구간이다. 초기 navigation과 응답 이후 DOM/파싱
오류까지 같은 진단으로 정제한다는 보장은 없으며, 소비자는 기존 오류 마스킹도 유지해야 한다.

## 저장된 지역을 지정해 가격 조회

시도·시군구 코드가 이미 저장돼 있다면 `OpinetBrowserCollector.open_region_search()`로 한 브라우저에서 필요한 지역과 주유소·충전소 탭만 조회할 수 있습니다. 반환값은 기존 `BrowserStation`이며 조회 상한과 공개 화면 응답 검증을 적용합니다. 이 기능은 실험적 브라우저 수집기에 속합니다.

```python
async with collector.open_region_search() as search:
    stations = await search(region, "station")
```

`region`은 기존 수집 결과에서 보존한 시도·시군구 코드로 만든 `BrowserRegion`입니다. 충전소는 `"lpg"` 탭을 사용합니다. 해당 주유소만 갱신하는 호출자는 결과를 주유소 ID로 대조하고 공급자 가격 시각을 확인해야 합니다. 지역 지정 조회는 전체 수집 체크포인트와 독립적으로 동작합니다.

## 반복 수집과 부하 분산

기본 `OpinetBrowserThrottle`은 화면 조작 사이에 0.15~0.85초의 무작위 대기를
넣고, 전체 수집 사이에는 8시간의 대기를 선택한다. 최근 24시간 실행 횟수는
최대 3회로 제한한다. 이 지연은
사람인 것처럼 보이기 위한 기능이 아니라 요청과 화면 갱신을 한 시점에 몰리지
않게 하는 부하 분산 정책이다.

```python
import asyncio

from opinet.experimental import OpinetBrowserCollector, OpinetBrowserThrottle


async def save(snapshot):
    # 파일/DB 저장은 호출 애플리케이션이 담당한다.
    ...


async def main():
    collector = OpinetBrowserCollector(
        throttle=OpinetBrowserThrottle(
            action_min_seconds=0.5,
            action_max_seconds=2.0,
            max_runs_per_24h=3,
            max_search_requests=10_000,
        )
    )
    stop_event = asyncio.Event()
    await collector.run_forever(save, stop_event=stop_event)


asyncio.run(main())
```

`run_forever()`는 기본적으로 시작할 때 한 번 즉시 실행하고 이후 실행 전에
8시간을 기다린다. 최근 24시간에 3회 실행한 경우에는 다음 실행 가능 시각까지
추가로 기다린다. `stop_event.set()` 또는 `asyncio` 작업 취소로 중단할 수 있다.
한 실행은 `max_search_requests`를 넘는 지역 조회를 시작하지 않는다.
이 예산의 단위는 탭별 지역 조회 시도다. 재시도는 별도1회를 차감하며, 선택 AJAX나
필터 때문에 재사용하지 못한 자동 선택 POST까지 포함한 전체 HTTP 요청 수 상한은 아니다.
저장 실패나 일시적 네트워크 오류 후에도 다음 주기를 예약하려면 `on_error`에
호출 애플리케이션의 알림 함수를 전달한다. 기본값은 오류를 호출자에게 전파해
실패를 숨기지 않는다. `max_runs_per_24h`는 하나의 `run_forever()` 작업에
적용되므로, 여러 프로세스에서 동시에 수집을 시작하지 않도록 호출 애플리케이션에서
단일 실행과 마지막 성공 시각을 관리해야 한다.

## 수집 범위

`OpinetBrowserSnapshot.regions`에는 시도·시군구·읍면동 선택값이 들어간다.
`stations`에는 주유소 탭과 충전소 탭의 결과를 합쳐 다음 정보가 포함된다.

- `B034_P`, `B027_P`, `D047_P`, `C004_P`, `K015_P` 가격과 각각의 갱신시각
- KATEC 원시 좌표와 변환된 WGS84 `lon`/`lat`
- `POLL_DIV_CD`/`POLL_DIV_NM`, 전화번호, 주소, 사업자번호, `CB_CD`
- `VLT_YN`, `SELF_DIV_CD`, `SEL24_YN`, `KPETRO_YN`, `KPETRO_DP_YN`
- `GOOD_OS_YN`, `GOOD_OS_YN5`, `RGN_FRCS_YN` (`RGN_FRCS_YN`은 HTML 경로에서
  provider가 제공하지 않으면 `None`)
- `CWSH_YN`, `MAINT_YN`, `CVS_YN`, `CS_YN`
- 할인·적립·사은/오픈행사·온라인행사·기타 안내 문자열
- 알 수 있는 새 provider 필드를 잃지 않도록 한 원시 JSON 매핑

같은 주유소가 유종별 목록이나 서로 다른 지역 검색에 반복되면 전역 `UNI_ID` 기준으로
하나로 합친다. ID가 없는 행만 지역·이름·좌표를 이용한 기존 fallback을 사용한다. 주유소와
충전소 탭에서 모두 반환된 겸업 시설은 `source_kinds`에 두 종류가 남고, 가격은
유종별로 병합된다.

가격은 빈 값으로 기존 유효 값을 덮지 않는다. 두 가격에 갱신 시각이 있으면 더 최신인
가격·시각 쌍을 선택하고, 한쪽만 시각이 있으면 그 유효 가격 쌍을 우선한다. 시각이 모두
없거나 같으면 먼저 읽은 유효 가격을 유지한다. 다른 가격의 갱신 시각만 복사하지 않는다.
`BrowserStation.region`은 최초 검색 선택값을 대표 문맥으로 유지하며 실제 소재지 또는
모든 검색지역 관계가 아니다. 실제 위치는 주소·좌표를 확인해야 한다. snapshot의 `regions`는
발견한 지역 목록이며 주유소별 지역 연결관계는 제공하지 않는다. 후속 저장/API의 지역 필터도
이 검색 문맥 의미를 보존해야 한다. 원시 `raw`는 기존처럼 최초 값 우선의 진단용 병합으로,
모든 입력 행의 완전한 감사 이력이 아니며 최종 가격은 typed `prices`를 사용한다.

`query_level="sigungu"`는 지역 목록은 읍면동까지 수집하되 주유소 조회는
시군구 단위로 실행한다. 모든 읍면동마다 별도 조회해야 하는 경우에만
`query_level="dong"`을 사용한다. 후자는 요청 수가 크게 증가하므로 운영 전
실제 반환 건수와 오피넷 이용 약관을 확인해야 한다.

## 제한사항

- 공식 API 계약이 아닌 공개 화면의 DOM, `searRgSelect.do` HTML, `searRgCircleAjax.do`
  응답에 의존한다.
- 화면 구조나 응답 필드가 바뀌면 fixture와 파서를 다시 검증해야 한다.
- CAPTCHA, 자동화 확인, 접근 거부 화면이 나타나면 우회하지 않고 실패한다.
- 운영 전 [오피넷 이용약관·저작권·공개 API 안내](https://www.opinet.co.kr/user/custapi/openApiInfo.do),
  robots 정책, 허용된 수집·보관·재배포 범위를 확인하고 필요한 승인과 출처 표시를 확보한다.
- 공식 API나 사전 협의된 데이터 제공 경로가 있으면 화면 수집보다 우선한다.
- 수집한 전화번호·사업자번호 등 공개 사업자 정보도 필요한 범위에서만 저장하고
  로그에 원문을 남기지 않는다.
