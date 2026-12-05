# Claude Code 브리지 (래퍼 서버)

외부에서 HTTPS로 온 개발 지시를 받아, 이 PC에서 `claude -p`(헤드리스)를 실행하고
결과(JSON + git diff)를 돌려주는 얇은 서버입니다. FastAPI 단일 파일.

- 전체 설명: `../세팅가이드.md`
- 인증: `BRIDGE_TOKEN`(호출자와 공유하는 Bearer 토큰) + Claude Code 자체 인증(구독 OAuth 토큰 또는 API 키)

## 실행 3단계

### 1. 설치

```powershell
cd downloads\claude-code-bridge\server
py -3.12 -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
```

### 2. 설정

`.env` 를 열어 최소 3개를 채웁니다.

```ini
BRIDGE_TOKEN=<python -c "import secrets;print(secrets.token_urlsafe(32))" 로 만든 값>
ALLOWED_REPOS=C:\work\my-app
CLAUDE_CODE_OAUTH_TOKEN=sk-ant-oat01-...
```

- `CLAUDE_CODE_OAUTH_TOKEN` 은 터미널에서 `claude setup-token` 을 실행해 브라우저 승인 후 받은 값입니다(구독 플랜, 1년 유효). API 키를 쓸 경우 `ANTHROPIC_API_KEY` 를 넣습니다.
- `claude` 가 PATH 에 없으면 `CLAUDE_BIN` 에 절대 경로를 넣습니다(`where claude` 로 확인).

### 3. 실행

```powershell
.venv\Scripts\python -m uvicorn main:app --host 127.0.0.1 --port 8787
```

다른 창에서 확인합니다.

```powershell
curl http://127.0.0.1:8787/health
curl -H "Authorization: Bearer $env:BRIDGE_TOKEN" http://127.0.0.1:8787/health/full
```

## 호출 예

```bash
curl -X POST https://<터널주소>/task \
  -H "Authorization: Bearer $BRIDGE_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "repo_path": "C:/work/my-app",
    "prompt": "app.py 의 calculate_average 빈 리스트 처리 버그를 고치고 pytest 를 돌려 결과를 알려줘",
    "max_turns": 15,
    "mode": "sync"
  }'
```

- `mode: "async"` 이면 `202 {"job_id": ...}` 를 바로 받고, `GET /task/{job_id}` 로 결과를 확인합니다(긴 작업 권장).
- 결과의 `git` 항목에 브랜치, `diff`, `diff_stat`, `untracked_files` 가 들어 있습니다.
- 서버는 작업마다 `agent/<job_id 앞 8자>` 브랜치를 새로 만들고, 작업 전 저장소가 깨끗하지 않으면 거부합니다.

## 상시 실행

- Windows: `nssm` 또는 작업 스케줄러. 예) `nssm install ClaudeBridge C:\...\server\.venv\Scripts\python.exe -m uvicorn main:app --host 127.0.0.1 --port 8787` (AppDirectory 를 server 폴더로).
- Linux: systemd 유닛 예시는 세팅가이드 7장.

## 로그

`LOG_DIR`(기본 `./logs`) 아래:
- `jobs/<job_id>.json` — 프롬프트·명령·출력·diff 전체(권한 0600)
- `days/<YYYY-MM-DD>.jsonl` — 요약

토큰·API 키로 보이는 문자열은 기록 전에 마스킹됩니다.
