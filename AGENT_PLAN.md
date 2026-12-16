# 선율담 Agent 구현 계획

목표는 기존 GUI와 동일한 v3 프로젝트와 출력 엔진으로, AI가 사진 수와 무관하게 짧은 한 번의 요청으로 편집 가능한 영상과 MP4를 만들게 하는 것이다. 최초 설계와 실제 검증 결과를 구분해 기록한다.

## 1. CLI 기반

- Windows GUI 실행 파일을 유지하고 표준 입출력이 있는 syd.exe를 같은 폴더에 제공한다. 소스에서는 python agent_cli.py로 실행한다.
- skill, help, doctor, scan, create, inspect, validate, render, verify, open을 제공한다. GUI를 실행하지 않고 기존 editor_core, video_media, media_runtime, disk_cache, project_validation을 공유한다.
- 출력은 UTF-8 JSON 한 줄로 제한하고 오류는 코드와 복구 방법으로 전달한다. 원본을 변경하지 않고 기존 출력과 충돌하면 중단한다. 기본 작업 범위는 현재 폴더다.

## 2. 자동 영상 제작

- 사진과 영상은 자연 정렬한다. 음악 길이에 맞춰 구간을 자동 배분하고 프레임과 샘플 계산은 로컬에서 수행한다. 제목, 엔딩, 음악 페이드, 이미지 전환, 이동과 확대를 지원한다.
- music, slideshow, cinematic, shorts를 기본으로 하고 travel, lyrics, podcast, memorial, presentation, minimal은 기존 효과 조합으로 제공한다. 16:9와 9:16을 지원한다.
- create 한 번으로 프로젝트와 검증된 MP4를 만들거나 프로젝트만 저장하고 사람이 GUI로 이어 편집할 수 있다.

## 3. 적은 토큰으로 반복 편집

- 폴더 입력, 프리셋과 기본값을 우선한다. 매번 프로젝트 JSON이나 파일 목록을 전달하지 않는다. 작은 skill과 명령별 help로 필요한 설명만 읽는다.
- inspect는 요약을 기본으로 하고 상세 조회를 시간, 개수, 필드로 제한한다. apply는 JSON 작업 배열을 한 번에 검증하고 원자적으로 저장한다. edit는 간단한 변경용이다. 변경된 항목만 응답한다.
- preview로 대표 프레임 여러 개를 한 장에 배치한다. dry-run과 결과 검증, 응답 크기 회귀 검사를 제공한다.

## 4. 실용 기능

- SRT, LRC 가져오기, 시간 기반 가사·자막 배치, JSON 일괄 제작, 작업별 이력, 백그라운드 출력 및 상태 조회와 취소를 구현한다.
- 긴 작업을 폴링하는 대신 기본적으로 완료 시 한 번만 결과를 반환한다. 중복 출력과 이전 작업 덮어쓰기를 막는다.

## 5. Agent 연동

- SKILL.md와 필요한 경우에만 읽는 참고 문서를 배포한다. Codex와 Claude Code는 동일한 CLI를 사용할 수 있다.
- 선택적 stdio MCP는 같은 실행 함수를 사용한다. scan, create, inspect, apply, preview, render, status만 좁게 노출한다. 원격 연결, 임의 코드, 셸 명령 및 임의 FFmpeg 인자를 받지 않는다.
- 기존 회귀 검사와 실제 미디어 생성, 잘못된 입력, 범위 제한, 취소, 배포본, 응답 크기와 프로토콜을 검증한다. 모델별 토큰은 해당 토크나이저나 실제 사용량이 있을 때만 보고한다.

## 목표 사용법

~~~powershell
syd create --media ./photos --audio music.mp3 --preset cinematic --title "제주도 여행" --output trip.mp4
syd inspect trip.json
syd preview trip.json --sheet 6
syd apply trip.json --file changes.json
syd render trip.json --output revision.mp4 --verify
~~~

목표 토큰 예산은 스킬 1,000 이하, 요약 200 이하, 완료 응답 100 이하다. 이는 실제 측정값이 아니다. 사진 10장과 1,000장에 대한 요약 응답 차이가 목록 길이에 비례하지 않아야 한다.

## 구현 결과

- agent_cli.py와 project_service.py에서 공통 명령, v3 로딩·검증, 미디어 준비, 시트 미리보기, MP4 검사를 담당한다. GUI와 별도 콘솔 실행 파일은 desktop.spec의 단일 의존성 묶음을 공유한다.
- auto_compose.py의 프리셋 10개와 project_operations.py의 편집 작업을 사용한다. 프리셋은 별도 설정 파일을 로드하지 않는 내장 값이다. 사진 전용 프로젝트는 settings.still_timeline이 켜진 경우에만 이미지 끝으로 재생 길이를 정한다.
- agent_jobs.py에서 프로젝트별 이력, 출력 경합 방지, 로컬 백그라운드 작업과 취소를 처리한다. 장시간 작업은 render --background를 사용한다. 일괄 작업은 명령별로 성공과 실패를 격리한다.
- agent_mcp.py는 [MCP 2025-06-18 초기화](https://modelcontextprotocol.io/specification/2025-06-18/basic/lifecycle) 및 [도구 인터페이스](https://modelcontextprotocol.io/specification/2025-06-18/server/tools)를 사용하는 최소 stdio 어댑터다. 도구 7개만 제공하며 HTTP 서버와 모델 호출은 없다.
- [스킬](skills/seonyuldam/SKILL.md), [상세 사용법](skills/seonyuldam/references/usage.md), [회귀 테스트](tests/test_agent_cli.py)를 함께 제공한다. 모델에 전달되는 목록 대신 파일 개수와 필요한 결과만 반환하는 것을 기본값으로 사용한다.

### 응답 크기 측정

실제 64×36 PNG 10개 및 1,000개를 하드 링크로 만든 임시 폴더와 10장·1초짜리 trip.mp4에서 측정했다. ASCII 응답 한 줄을 대상으로 [OpenAI 공개 인코딩](https://github.com/openai/tiktoken/blob/main/tiktoken_ext/openai_public.py)의 o200k_base 사전 해시 확인 후 ASCII에 해당하는 분할 규칙과 BPE 병합을 로컬에서 적용했다. 줄바꿈, 도구 호출 포장, 요청, 이미지, 모델의 생성 토큰은 제외했다. 모델별 실제 과금량이 아니며 경로와 ID에 따라 달라진다.

|명령|UTF-8 바이트|o200k_base 토큰|
|---|---:|---:|
|skill|870|216|
|scan 10장|94|31|
|scan 1,000장|96|32|
|create 및 MP4 검증|166|57|
|inspect|124|47|
|verify|67|23|

실행 중에는 토큰 사전과 외부 API가 필요 없다. 테스트는 네트워크 없이 응답 바이트 상한과 사진 수가 증가할 때의 크기 차이를 검사한다.

## 완료 검증

Windows 로컬 회귀 테스트 203개가 통과했다. 소스 및 배포 실행 파일의 실제 MP4 생성, 백그라운드 출력 5회와 MCP 호출을 확인했다. [상세 검증 결과](VALIDATION.md)에 범위와 제약을 정리했다. Codex의 임시 MCP 설정 인식을 확인했으며 사용자 설정은 변경하지 않았다. Claude Code와 실시간 모델 세션 비용은 미검증이다.
