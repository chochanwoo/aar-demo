# 시연 서버 실행

GitHub Pages 방문자는 `index.html`에 등록한 터널 주소로 이동한다. 같은 컴퓨터에서 터널은 프록시(`127.0.0.1:8013`)에, 프록시는 AAR(`127.0.0.1:8012`)에 연결한다.

### AAR

기존 AAR의 가상환경, DB 경로, 모델 설정을 사용한다. AAR 실행 명령 앞에 환경변수 `AAR_QA_INTERP_BG=0`을 붙인다. 이미 실행 중이면 시연 작업이 끝난 뒤 이 설정으로 다시 시작한다.

```bash
AAR_QA_INTERP_BG=0 python run_server.py --host 127.0.0.1 --port 8012
```

이 설정은 구버전 질문 화면이 답변을 마친 뒤 별도 작업으로 AI 해석을 미리 생성하는 동작을 끈다. 사용자가 직접 요청하는 질문과 해석은 프록시를 통해 실행된다.

### 프록시

서버에 처음 받는 경우 `git clone https://github.com/chochanwoo/aar-demo.git ~/aar-demo`로 복제한다. 프록시는 Python 3.10 이상에서 실행할 수 있다. 아래 명령은 Python 3.12를 사용한다.

```bash
cd ~/aar-demo
git pull --ff-only
python3.12 -m venv _server/.venv
_server/.venv/bin/python -m pip install -r _server/requirements.txt
tmux new-session -d -s aar-proxy -c "$PWD" '_server/.venv/bin/python _server/proxy.py'
```

프록시는 새 AI 요청이 들어오면 이전 작업의 종료 여부를 확인한다. 질문, 사건 해석, AI 해석을 포함한 업로드는 한 번에 한 건만 접수한다. 작업 중에 들어온 요청에는 사용 중 안내(HTTP 429)를 즉시 돌려준다. 지도·테이블·저장된 해석 조회, AI 해석을 끈 업로드는 계속 이용할 수 있다. `curl -fsS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8013/`에서 `200`이 나오면 프록시를 통한 화면 연결을 확인한 것이다.

### Cloudflare Tunnel

터널용 tmux 창에서 아래 명령을 실행한다. 기존에 8012로 열었던 터널은 이 명령으로 교체한다.

```bash
cloudflared tunnel --url http://127.0.0.1:8013
```

터널용 세션을 처음 만들 때는 `tmux new-session -s aar-demo 'cloudflared tunnel --url http://127.0.0.1:8013'`으로 시작할 수 있다. 터널에 출력된 HTTPS 주소를 저장소 루트 `index.html`의 `<a id="aar" href="">` 안에 넣고 `main`에 반영한다. Quick Tunnel을 새로 만들면 이 주소도 갱신한다. [Cloudflare Quick Tunnels](https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/)

### 중단 후 복구

프록시는 현재 작업 ID를 `${XDG_STATE_HOME:-$HOME/.local/state}/aar-demo/aar-8012.json`에 보관한다. 작업 ID를 받은 뒤에는 브라우저를 닫거나 프록시를 재시작해도 다음 요청에서 같은 작업의 상태를 확인한다.

AAR에서 작업 상태를 조회할 수 없으면 새 AI 요청에는 상태 확인 안내(HTTP 503)를 표시하고, 다음 요청에서 다시 조회한다. 일반 조회는 계속 이용할 수 있다. 접수 응답 유실이나 업로드 데이터용 서버 교체로 작업 ID를 더 이상 추적할 수 없는 경우에는 AAR에서 기존 작업이 끝났는지 확인한 다음, 프록시를 종료하고 위 상태 파일을 다른 이름으로 옮긴 뒤 프록시를 다시 시작한다.
