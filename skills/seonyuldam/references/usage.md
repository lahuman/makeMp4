# 선율담 Agent 사용법

입력과 출력의 공통 상위 폴더에서 실행한다. 기본적으로 폴더 바로 아래의 지원 파일만 자연 정렬한다. --images는 사진만, --media는 사진과 영상을 함께 사용한다. 오디오는 --audio로 한 곡을 지정한다. 음악이 있으면 모든 화면을 균등 배치하며 짧은 영상은 반복하고 영상 자체의 소리는 끈다. 음악이 없으면 영상의 원래 길이와 소리를 사용하며 사진마다 --seconds(기본 4초)를 적용한다.

- music, slideshow, cinematic, shorts, travel, lyrics, podcast, memorial, presentation, minimal은 내장 전환·확대·음악 페이드 조합이다. shorts 또는 --portrait는 9:16이다. 이미지 전환은 인접한 사진에 적용한다.
- --subtitles는 UTF-8 SRT 또는 분:초 형식의 LRC를 읽는다. 마지막 LRC 문구는 영상 끝까지 표시한다. 가사를 추출하거나 음성을 인식하지 않는다.
- create에 프로젝트 이름을 생략하면 MP4 옆에 같은 이름의 JSON을 만든다. 기존 파일은 덮어쓰지 않는다. --dry-run은 프로젝트와 출력을 쓰지 않으며 미디어 분석 캐시가 생길 수 있다.
- validate는 입력 미디어와 길이를 검사한다. verify는 H.264, yuv420p, AAC 및 재생 길이를 확인한다. render는 추가로 프로젝트의 해상도와 프레임 수도 확인한 뒤 최종 파일을 게시한다.
- inspect --timeline --from 5 --to 15 --limit 5로 필요한 구간만 읽는다. scan --detail, history는 --offset과 --limit을 지원한다. --fields는 쉼표로 구분한 최상위 필드다.
- edit와 apply는 현재 JSON을 수정한다. inspect의 revision을 --revision으로 주면 이후 변경된 파일에 적용하지 않는다. 자막을 반복 추가하지 않도록 주의한다. 아래 작업 배열을 edits.json에 저장해 한 번에 적용할 수 있다.

~~~json
[{"op":"title","text":"여름 여행"},{"op":"volume","target":"music","gain":0.7},{"op":"fade","out":3},{"op":"transition","type":"dissolve","seconds":1},{"op":"text","start":0,"end":2,"text":"첫날"}]
~~~

- render --background는 job을 돌려준다. status ID, cancel ID, history project.json을 사용한다. 이력은 작업 폴더의 .syd에만 저장한다. 완료된 작업은 출력 파일을 보존한다.
- batch --file jobs.json은 명령별 문자열 배열을 순차 처리한다. 실패한 행은 0부터 시작하는 번호로 보고한다. 작업 간 롤백은 하지 않는다.

~~~json
[["create","--media","photos","--audio","one.mp3","-o","one.mp4"],["create","--media","photos","--audio","two.mp3","-o","two.mp4"]]
~~~

## Codex / Claude Code

스킬을 지원하는 에이전트에 seonyuldam 폴더를 등록하거나 CLI를 직접 실행한다. MCP 클라이언트를 쓸 경우 명령은 syd.exe의 절대 경로, 인자는 ["mcp"], 작업 폴더는 미디어 전용 디렉터리로 설정한다. 소스에서 실행하면 명령은 가상환경 Python, 인자는 ["/absolute/path/agent_cli.py","mcp"]다. 네트워크 서버는 필요 없다. video_apply의 operations는 파일 대신 JSON 배열을 직접 받는다. open, batch, cancel은 CLI에서만 제공한다.
