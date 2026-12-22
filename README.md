# maintain-remote-control

Claude Code 대화형 세션의 Remote Control(`/remote-control`) 연결이 끊기면 다시 연결하는 Claude Code 플러그인이다. 전용 세션 하나가 감시 스크립트를 띄우고, Remote Control이 켜져 있는 모든 세션과 전용 세션 자신의 연결 상태를 5초마다 확인한다. 연결이 끊긴 뒤 대화 기록에 재연결 안내가 남으면, 스크립트가 그 세션이 도는 herdr pane, hc(herdr-core) 터미널, tmux pane의 입력창에 `/remote-control`을 입력한다.

## 설치

Claude Code에서 마켓플레이스를 추가하고 플러그인을 설치한다.

```
/plugin marketplace add jaeyoon-choi/maintain-remote-control
/plugin install maintain-remote-control@maintain-remote-control
```

Claude Code를 다시 시작하면 스킬이 쓰인다. 갱신은 `/plugin marketplace update maintain-remote-control` 다음에 `/plugin update maintain-remote-control@maintain-remote-control`로 한다.

스크립트를 고치며 쓰려면 마켓플레이스 대신 저장소를 `~/.claude/skills/maintain-remote-control`에 clone한다. Claude Code는 이 폴더를 `maintain-remote-control@skills-dir` 플러그인으로 자동으로 읽으므로, 고친 내용이 다음 세션부터 바로 반영된다. 두 방식을 함께 쓰면 같은 스킬이 두 번 뜨므로 하나만 쓴다.

## 사용

herdr pane, hc 터미널, tmux 창 가운데 한 곳에서 전용 세션을 띄운다. herdr 명령은 herdr 안에서만 동작하므로, herdr에서 도는 세션까지 다시 연결하려면 전용 세션도 herdr 안에 둔다. hc와 tmux는 어디서 띄워도 된다.

```
claude -n maintain-remote-control --remote-control maintain-remote-control
```

그 세션에서 `/maintain-remote-control:maintain-remote-control`을 입력하면 감시가 시작된다. 다른 세션이 감시를 맡고 있었으면 새 세션이 넘겨받고, 감시 목록은 그대로 이어진다. Remote Control이 켜져 있는 세션은 모두 감시하며, 꺼져 있는 세션을 연결하려면 전용 세션에 "X 세션도 유지해줘"라고 요청한다.

전용 세션의 백그라운드 작업으로 돌리면 그 세션이 다시 시작될 때 감시도 함께 꺼진다. 감시 스크립트를 systemd 사용자 서비스로 돌리면 이 문제가 없다. `python3 -I ~/.claude/skills/maintain-remote-control/skills/maintain-remote-control/scripts/rc_keeper.py --install-service`를 한 번 실행하며, 경로는 설치한 위치에 맞춘다. 서비스는 로그인할 때 자동으로 뜨고, Claude 세션이 다시 시작되거나 PC가 재부팅되어도 꺼지지 않는다. 이때 전용 세션은 감시 결과를 알려 주는 일만 한다.

## 필요한 것

| 도구 | 쓰는 곳 |
|---|---|
| Claude Code | 감시 대상인 대화형 세션. 연결 상태는 `~/.claude/sessions/*.json`의 `bridgeSessionId`에서 읽는다 |
| herdr, hc(herdr-core), tmux 중 하나 | 세션이 도는 pane 찾기, 화면 읽기, 키 입력. 중첩되어 있으면 Claude에 가장 가까운 쪽을 쓴다 |
| Python 3 | 감시 스크립트. 표준 라이브러리만 쓴다 |

## 구성

| 경로 | 내용 |
|---|---|
| `.claude-plugin/` | 플러그인 정보(`plugin.json`)와 마켓플레이스 정보(`marketplace.json`) |
| `skills/maintain-remote-control/SKILL.md` | 전용 세션의 시작 절차, 이벤트별 보고 규칙, 감지 방식 |
| `skills/maintain-remote-control/scripts/rc_keeper.py` | 감시 스크립트. `--status`, `--watch`, `--takeover`를 지원한다 |

## 알아 둘 것

- 상태와 이벤트 기록은 `~/.local/state/maintain-remote-control/`에 둔다. 사용자가 직접 끈 것으로 보이는 세션(끊김 안내 없이 꺼진 세션)은 다시 연결하지 않는다.
- `/remote-control`은 연결된 세션에서 입력하면 연결을 끊는 토글 명령이다. 그래서 스크립트는 입력 직전에 연결 상태를 다시 확인하고, 감시 스크립트는 한 번에 하나만 돈다.
- 스크립트는 입력창이 비어 있고 대화상자가 없을 때만 입력한다. 작성 중인 글이 있으면 기다린다.
- Claude Code 2.1.333에서 확인했다. 세션 상태 파일의 형식이나 입력창의 화면 모양이 바뀌면 스크립트는 입력하지 않고 대기 상태에 머문다.
