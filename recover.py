"""Agent Recovery v0.1 - n8n 실패 실행을 중복 없이 복구하기

n8n 기본 Retry는 실패한 노드를 통째로 다시 실행해서,
  - 응답만 늦었고 실제로는 처리된 요청을 또 보내고 (실험 2)
  - 50건 중 49건이 이미 처리된 노드를 50건 전부 다시 보내요 (실험 3)

이 스크립트는 다시 보내기 전에 항목마다 "이미 처리됐는지" 상대 서비스에 먼저 물어보고,
안 된 것만 중복 방지 키(Idempotency-Key)를 붙여서 보내요.

사용법:
  python3 recover.py <실행ID>          # 복구 계획을 보여주고, y를 입력하면 실행
  python3 recover.py <실행ID> --yes    # 확인 없이 바로 실행
  python3 recover.py --list            # 최근 실패한 실행 목록

종료 코드: 0 = 모든 항목의 결과가 확인됨, 3 = 결과가 확인 안 된 항목이 남음 (사람 확인 필요)

필요한 것: 같은 폴더의 .env 파일에  N8N_API_KEY=...  (n8n 설정 > n8n API에서 만든 읽기 전용 키)

v0.1의 한계 (정직하게):
  - 실패한 노드가 HTTP Request 노드인 경우만 다뤄요.
  - 상대 서비스에 "이미 처리됐는지" 조회하는 기능이 있어야 해요. (여기서는 가짜 쇼핑몰의 /check)
  - 실패한 노드 다음에 이어지는 노드가 있으면 실행하지 않고 알려주기만 해요.
  - 요청 본문은 {{ JSON.stringify({ 키: $json.필드, 키: $('노드').item.json.필드 }) }} 형태만 이해해요.
"""
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).parent
N8N_URL = os.environ.get("N8N_URL", "http://127.0.0.1:5678")

# 요청 경로 → 조회할 때 쓰는 필드 (가짜 쇼핑몰 기준)
SERVICES_FILE = HERE / "services.json"


def load_services():
    """services.json: 어떤 주소로 보내는 요청을, 어떤 방법으로 '이미 처리됐는지' 확인할지 적어둔 설정"""
    if not SERVICES_FILE.exists():
        return []
    return json.loads(SERVICES_FILE.read_text(encoding="utf-8")).get("services", [])


def find_service(url):
    for svc in load_services():
        match = _env(svc["match"])  # 주소 자체가 비밀이면 ${이름}으로 .env에서 읽음
        if match and url.startswith(match):
            return svc
    return None


def _env(text):
    """설정 안의 ${이름}을 환경변수(.env 포함) 값으로 바꿈. 비밀값을 설정 파일에 적지 않기 위해."""
    def rep(m):
        return os.environ.get(m.group(1)) or read_env_file().get(m.group(1), "")
    return re.sub(r"\$\{(\w+)\}", rep, text)


def read_env_file():
    env = HERE / ".env"
    out = {}
    if env.exists():
        for line in env.read_text().splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip()
    return out


# ---------------- 기록에 비밀이 남지 않게 ----------------
# 확인 파일과 기록 파일은 실패를 조사하면서 남에게 공유될 수 있다 (Shem_Losdoc 지적).
# 그래서 쓰기 전에: .env에 있는 비밀 값은 ${이름}으로 바꾸고, 이름이 비밀처럼 보이는
# 헤더·주소 파라미터·본문 필드는 값을 [redacted]로 바꾼다. 중복 방지 키는 비밀이 아니라 남긴다.
REDACTED = "[redacted]"
_SECRET_NAMES = {"password", "passwd", "pass", "secret", "token", "auth", "authorization",
                 "proxy_authorization", "cookie", "set_cookie", "session", "credential", "credentials",
                 "api_key", "apikey", "x_api_key", "access_key", "secret_key", "private_key",
                 "client_secret", "access_token", "refresh_token", "id_token", "bearer",
                 "signature", "sig", "key"}


def _is_secret_name(name):
    n = re.sub(r"[^a-z0-9]+", "_", str(name).lower()).strip("_")
    if n == "idempotency_key":
        return False
    return n in _SECRET_NAMES or n.endswith(("_token", "_secret", "_password", "_api_key", "_apikey"))


def _env_secrets():
    """.env에 적힌 값들 (긴 값부터, 짧은 값은 흔한 문자열과 겹칠 수 있어 6자 이상만)"""
    vals = {}
    for k, v in read_env_file().items():
        v = os.environ.get(k) or v
        if v and len(v) >= 6:
            vals[v] = k
    return sorted(vals.items(), key=lambda kv: -len(kv[0]))


def _replace_env_values(text):
    text = str(text)
    for value, name in _env_secrets():
        text = text.replace(value, "${" + name + "}")
    return text


def redact_text(text):
    """자유 문장(에러 메시지 등): .env 값을 지우고, 안에 든 주소의 비밀 파라미터와 'token=...' 같은 쌍도 지움"""
    text = _replace_env_values(text)
    text = re.sub(r"https?://[^\s\"'<>]+", lambda m: redact_url(m.group(0)), text)
    return re.sub(r"\b([A-Za-z_][\w-]*)(\s*[=:]\s*)([^\s&,;\"']+)",
                  lambda m: m.group(1) + m.group(2) + REDACTED if _is_secret_name(m.group(1)) else m.group(0), text)


def redact_url(url):
    url = _replace_env_values(url)
    parts = urllib.parse.urlsplit(url)
    if not parts.query:
        return url
    q = [(k, REDACTED if _is_secret_name(k) else v)
         for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)]
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(q, safe="${}[]")))


def redact(obj):
    if isinstance(obj, dict):
        return {k: (REDACTED if _is_secret_name(k) else redact(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact(v) for v in obj]
    if isinstance(obj, str):
        return redact_text(obj)
    return obj


def job_key(ex_id, url, ident):
    """기록 파일 이름에도 주소가 들어가므로, 비밀을 지운 주소로 만든다"""
    return f"{ex_id}:{redact_url(url)}:{ident}"


def lookup(svc, ident):
    """True = 이미 처리됨, False = 없음, None = 확인 불가"""
    if not svc or not svc.get("lookup"):
        return None
    url = _env(svc["lookup"]).replace("{id}", urllib.parse.quote(str(ident), safe=""))
    headers = {k: _env(v) for k, v in (svc.get("headers") or {}).items()}
    code, res = http("GET", url, headers=headers)
    if code != 200:
        return None
    value = _dig(res, svc.get("exists", "exists"))
    if svc.get("found_if") == "any":
        # 조회 기능이 없는 서비스라도 목록·검색 기능은 있는 경우 (Packet_Exchange 제안):
        # 보낼 때 서비스가 저장하는 칸(참조번호·태그 등)에 항목 값을 넣어두고, 그걸로 검색한다.
        if not isinstance(value, list):
            return None                        # 목록이 아니면 판단하지 않음
        if svc.get("match"):                   # 검색이 대충 맞는 것도 돌려주는 서비스면, 정확히 같은 것만 인정
            value = [x for x in value if str(_dig(x, svc["match"])) == str(ident)]
        return len(value) > 0
    # true/false가 아니면({}·"false"·null 등) 판단하지 않고 '확인 불가'로 둔다
    return value if isinstance(value, bool) else None


def _dig(value, path):
    for part in (path or "").split("."):
        if part:
            value = value.get(part) if isinstance(value, dict) else None
    return value


def load_api_key():
    key = os.environ.get("N8N_API_KEY")
    env = HERE / ".env"
    if not key and env.exists():
        for line in env.read_text().splitlines():
            if line.strip().startswith("N8N_API_KEY="):
                key = line.split("=", 1)[1].strip()
    if not key:
        sys.exit("N8N_API_KEY가 없어요. 같은 폴더에 .env 파일을 만들고 N8N_API_KEY=키 를 적어주세요.")
    return key


def http(method, url, body=None, headers=None, timeout=15):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except json.JSONDecodeError:
            return e.code, {}


def n8n(path, key):
    code, data = http("GET", f"{N8N_URL}/api/v1{path}", headers={"X-N8N-API-KEY": key})
    if code != 200:
        sys.exit(f"n8n API 오류 {code}: {data}")
    return data


# ---------- n8n 표현식 아주 작은 해석기 ----------
PAIR = re.compile(r"(\w+)\s*:\s*(\$json\.(\w+)|\$\('([^']+)'\)\.item\.json\.(\w+))")


def build_body(expr, item, index, run_data):
    pairs = PAIR.findall(expr or "")
    if not pairs:
        raise ValueError(f"이 요청 본문 형식은 아직 이해하지 못해요: {expr}")
    body = {}
    for key, _, json_field, node, node_field in pairs:
        if json_field:
            body[key] = item.get(json_field)
        else:
            out = output_items(run_data, node)
            body[key] = (out[index] if index < len(out) else out[0])["json"].get(node_field)
    return body


def output_items(run_data, node):
    runs = run_data.get(node) or []
    for run in reversed(runs):
        main = (run.get("data") or {}).get("main") or []
        if main and main[0]:
            return main[0]
    return []


def seconds_since(iso):
    from datetime import datetime, timezone
    if not iso:
        return 0
    try:
        t = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        return (datetime.now(timezone.utc) - t).total_seconds()
    except ValueError:
        return 0


# ---------- 다시 보내도 되는지 판단 (v0.3) ----------
# community.n8n.io 피드백 반영:
#  - 타임아웃, 503, 타임아웃 직후의 "없음"은 '아무것도 안 써졌다'는 증거가 아니다.
#  - 늦게 반영되는 조회(eventual)에서는 기다린 뒤의 "없음"도 '아직 안 보임'일 뿐이다.
#  - 그래서 자동으로 다시 보내는 건 두 경우뿐:
#    (a) 조회가 바로 반영되는(strong) 서비스가 "없음"이라고 확인했을 때
#        (타임아웃이었다면 아직 처리 중일 수 있으니 settle_seconds가 지난 뒤)
#    (b) 처음 보낼 때부터 같은 중복 방지 키를 붙였을 때 (서비스가 두 번째를 무시함)
#  - 나머지는 사람에게 넘긴다.
LOOKUP_MODE = os.environ.get("LOOKUP_MODE", "eventual")   # strong: 기록이 즉시 조회됨 / eventual: 늦게 반영될 수 있음
SETTLE_SECONDS = int(os.environ.get("SETTLE_SECONDS", "30"))


def decide(failure, found, age_seconds, lookup_mode=None, settle=None, keyed_first_attempt=False,
           search_lookup=False, commit_deadline=None):
    """항목 하나를 어떻게 할지 정한다.

    failure: "rejected" (상대가 에러 응답을 줌, 예: 503) / "timeout" (응답을 못 받음) / "unknown"
    found:   조회 결과 True(있음) / False(없음) / None(조회 불가·이상한 응답)
    keyed_first_attempt: 처음 요청에도 같은 Idempotency-Key를 붙였는가
    search_lookup: 목록·검색으로 찾는 조회인가. 검색은 쓰기보다 늦게 색인되는 경우가 많아서,
                   '빈 결과'는 대기 시간이 지나기 전엔 503 뒤라도 '없음'으로 믿지 않는다 (Packet_Exchange 지적)
    commit_deadline: 상대 서비스가 '요청을 받은 지 이 초가 지나면 그 요청은 절대 처리되지 않는다'고
                     보장하는 시간 (예: 서버 쪽 실행 시간 제한). 없으면 None.

    조회가 바로 반영되는(strong) 서비스라도 '없음'은 '지금 안 보임'일 뿐, 원래 요청이 아직 처리 중이면
    나중에 기록될 수 있다 (epistemedeus 이슈 #1에서 재현). 그래서 대기 시간이 지났다는 것만으로는 다시
    보내지 않는다. 다시 보내도 되는 근거는 셋뿐: 처음부터 같은 중복 방지 키, 명확한 거절 응답,
    또는 상대 서비스가 보장하는 처리 한계 시간이 지났음.
    """
    lookup_mode = lookup_mode or LOOKUP_MODE
    settle = SETTLE_SECONDS if settle is None else settle
    if found is True:
        return "이미 처리됨"
    if keyed_first_attempt:
        return "다시 보내야 함"          # 서비스가 같은 키의 두 번째 요청을 무시해 줌
    if found is None:
        return "확인 불가"
    # 여기부터 조회 결과가 '없음'
    if lookup_mode == "strong":
        if failure == "rejected" and not search_lookup:
            return "다시 보내야 함"          # 명확한 거절 + 바로 반영되는 정확한 조회
        if age_seconds < settle:
            return "확인 대기"              # 타임아웃 직후엔 요청이 아직 처리 중일 수 있음
        if commit_deadline is not None and age_seconds >= max(settle, commit_deadline):
            return "다시 보내야 함"          # 원래 요청이 더는 처리될 수 없는 시점이 지남
        return "확인 불가"                  # 원래 요청이 아직 처리될 수 있음 → 사람에게
    # eventual: '없음'은 '아직 안 보임'일 수 있음
    if age_seconds < settle:
        return "확인 대기"
    return "확인 불가"                  # 기다려도 확신할 수 없음 → 사람에게


# ---------- 보내기 전 기록과 잠금 (체크포인트) ----------
# 같은 항목을 두 작업자가 동시에 보내지 않도록, 보내기 '전에' 파일을 원자적으로 만들어 잡는다.
# 보낸 뒤 기록하기 전에 멈추면 기록이 'sending'으로 남고, 다음에는 '확인 불가'로 사람에게 넘긴다.
STATE_DIR = HERE / ".ar_state" / "claims"


def _claim_path(job_key):
    safe = re.sub(r"[^A-Za-z0-9._@-]", "_", job_key)
    return STATE_DIR / f"{safe}.json"


def claim(job_key, worker="cli"):
    """이 항목을 내가 처리하겠다고 잡는다. 이미 누가 잡았거나 처리 기록이 있으면 False."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(_claim_path(job_key), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w") as f:
        json.dump({"job": job_key, "worker": worker, "state": "claimed"}, f)
    return True


def mark(job_key, state, **extra):
    p = _claim_path(job_key)
    rec = json.loads(p.read_text()) if p.exists() else {"job": job_key}
    rec.update(state=state, **extra)
    p.write_text(json.dumps(rec, ensure_ascii=False))


def claim_record(job_key):
    p = _claim_path(job_key)
    return json.loads(p.read_text()) if p.exists() else None


DECISIONS = {"sent": "사람이 직접 보냈거나 도착을 확인함", "skip": "사람이 보내지 않기로 함"}


def resolve(ex_id, ident, decision, note="", who=None):
    """사람이 확인 파일을 보고 내린 결정을 기록에 남긴다. 다음 실행은 이 항목을 다시 묻지도 보내지도 않는다.
    (BorkoB 질문: 손으로 다시 보낸 결정이 기록으로 돌아가는가?)"""
    if decision not in DECISIONS:
        raise ValueError(f"결정은 {', '.join(DECISIONS)} 중 하나여야 해요")
    review = REVIEW_DIR / f"{ex_id}.json"
    if not review.exists():
        raise FileNotFoundError(f"실행 {ex_id}의 확인 파일이 없어요 ({review}). 먼저 recover로 계획을 만드세요.")
    items = {str(x["id"]): x for x in json.loads(review.read_text())}
    if str(ident) not in items:
        raise KeyError(f"확인 파일에 {ident}가 없어요. 있는 항목: {', '.join(items)}")
    rec = items[str(ident)]
    job = rec.get("job") or job_key(ex_id, rec["first_attempt_request"]["url"], ident)   # 예전 확인 파일 호환
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    claim(job, worker="human")                  # 기록이 없으면 만든다 (이미 있으면 그대로 둠)
    mark(job, "resolved", resolution={
        "decision": decision, "meaning": DECISIONS[decision], "note": note,
        "by": who or os.environ.get("USER", "unknown"), "at": time.strftime("%Y-%m-%dT%H:%M:%S%z")})
    return job


def claim_state(job_key):
    p = _claim_path(job_key)
    return json.loads(p.read_text()).get("state") if p.exists() else None


def send_items(todo, plan, ex_id, worker="cli"):
    """잡기 → 'sending' 기록 → 보내기 → 결과 기록. 실제로 보낸 건수를 정직하게 돌려준다."""
    result = {"sent": 0, "failed": 0, "skipped_claimed": 0, "lines": []}
    for x in todo:
        job = job_key(ex_id, plan['url'], x['id'])
        if not claim(job, worker):
            result["skipped_claimed"] += 1
            result["lines"].append(f"{x['id']}: 다른 작업자가 이미 잡았거나 처리 기록이 있음 ({claim_state(job)}) → 건너뜀")
            continue
        headers = {"Content-Type": "application/json", "Idempotency-Key": x["key"]}
        # 보내기 '전에' 실제로 보낼 요청을 그대로 남긴다 (멈췄을 때 사람이 볼 것)
        mark(job, "sending", request={"method": plan["method"], "url": redact_url(plan["url"]),
                                      "headers": redact(headers), "body": redact(x["body"])},
             sending_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"))
        code, _ = http(plan["method"], plan["url"], body=x["body"], headers={"Idempotency-Key": x["key"]})
        if isinstance(code, int) and 200 <= code < 300:
            mark(job, "sent", code=code)
            result["sent"] += 1
            result["lines"].append(f"{x['id']}: 보냄")
        else:
            mark(job, "unknown", code=code)   # 응답이 실패여도 써졌을 수 있음 → 사람 확인
            result["failed"] += 1
            result["lines"].append(f"{x['id']}: 응답 {code} → 써졌는지 알 수 없음, 사람 확인 필요")
    return result


# ---------- 복구 계획 ----------
def make_plan(execution, workflow, min_age=0, ex_id=None):
    """판단 기준은 '실행 당시'의 워크플로 정의.

    실행 뒤에 누가 노드 주소를 바꾸면, 지금 정의로는 이미 해결된 항목을 새 주소로 다시
    보내자고 제안하게 된다 (sameday가 찾음). 그래서:
      - n8n이 실행에 당시 정의(workflowData)를 담아주면 (2.47.7+) 그걸 쓴다.
      - 없으면 지금 정의를 쓰되, 실행 시작 이후에 워크플로가 수정됐으면
        '다시 보내야 함'을 전부 '확인 불가'로 낮춰 사람에게 넘긴다. 추측으로 보내지 않는다.
    """
    snapshot = execution.get("workflowData")
    if snapshot and snapshot.get("nodes"):
        workflow, stale = snapshot, False
    else:
        started = execution.get("startedAt") or execution.get("createdAt") or ""
        updated = workflow.get("updatedAt") or ""
        stale = bool(started and updated and updated > started)
    rd = execution["data"]["resultData"]
    failed_name = rd.get("lastNodeExecuted")
    nodes = {n["name"]: n for n in workflow["nodes"]}
    node = nodes.get(failed_name)
    if not node or node["type"] != "n8n-nodes-base.httpRequest":
        sys.exit(f"v0.1은 HTTP Request 노드 실패만 다뤄요. 실패한 노드: {failed_name}")

    run = rd["runData"][failed_name][-1]
    parent = ((run.get("source") or [{}])[0] or {}).get("previousNode")
    items = output_items(rd["runData"], parent)
    p = node["parameters"]
    url = p["url"]
    parsed = urllib.parse.urlparse(url)
    svc = find_service(url)
    if not svc:
        sys.exit(f"이 주소({url})는 services.json에 없어서 처리 여부를 확인하는 방법을 몰라요.")
    field = svc["id_field"]
    mode = svc.get("lookup_mode", LOOKUP_MODE)
    settle = svc.get("settle_seconds", SETTLE_SECONDS)

    downstream = [c["node"] for outs in workflow["connections"].get(failed_name, {}).get("main", []) for c in outs]
    age = max(seconds_since(execution.get("stoppedAt")), min_age)
    # 노드 전체가 실패한 경우 n8n은 항목별 실패 이유를 남기지 않아서 "unknown"으로 본다
    failure = "unknown"
    plan = []
    for i, it in enumerate(items):
        body = build_body(p.get("jsonBody"), it["json"], i, rd["runData"])
        ident = body.get(field)
        found = lookup(svc, ident)
        status = decide(failure, found, age, lookup_mode=mode, settle=settle,
                        keyed_first_attempt=bool(svc.get("idempotent_first_attempt")),
                        search_lookup=svc.get("found_if") == "any",
                        commit_deadline=svc.get("commit_deadline_seconds"))
        # 이전 복구 시도의 기록이 남아 있으면(예: 'sending'에서 멈춤) 다시 보내지 않고 사람에게
        rec = claim_record(job_key(ex_id or execution.get('id'), url, ident))
        prior = rec.get("state") if rec else None
        if prior == "resolved":
            r = rec.get("resolution", {})
            status = "사람이 처리함"            # 사람의 결정이 조회 결과보다 우선: 다시 묻지도, 보내지도 않음
            note = f"{r.get('meaning')} ({r.get('by')}, {r.get('at')})" + (f": {r['note']}" if r.get("note") else "")
        elif prior and status != "이미 처리됨":
            status = "확인 불가"
            note = f"이전 복구 기록이 '{prior}' 상태로 남아 있음"
        elif status == "확인 불가" and found is None:
            note = "조회가 true/false로 답하지 않음 (오류·이상한 응답)"
        elif status == "확인 불가" and mode == "strong":
            note = ("조회상 없음, 하지만 원래 요청이 아직 처리될 수 있음 (서비스의 처리 한계 시간이 "
                    + ("정해지지 않음)" if svc.get("commit_deadline_seconds") is None
                       else f"{svc['commit_deadline_seconds']}초라 아직 안 지남)"))
        elif status == "확인 불가":
            note = f"조회상 없음, 하지만 늦게 반영되는 서비스라 {settle}초가 지나도 '안 써졌다'는 증거가 안 됨"
        else:
            note = None
        if stale and status in ("다시 보내야 함", "확인 대기"):
            status = "확인 불가"
            note = "실행이 끝난 뒤 워크플로가 수정됨. 실행 당시 정의를 알 수 없어서, 지금 정의로 다시 보내는 건 추측이라 사람에게 넘김"
        plan.append({"index": i, "id": ident, "body": body, "status": status, "note": note, "lookup": found,
                     "key": f"ar-{hashlib.sha256((parsed.netloc + parsed.path).encode()).hexdigest()[:12]}-{ident}"})
    return {"node": failed_name, "url": url, "method": p.get("method", "GET"), "field": field,
            "service": svc, "settle": settle,
            "error": (rd.get("error") or {}).get("message"), "plan": plan, "downstream": downstream}


REVIEW_DIR = HERE / ".ar_state" / "review"


def write_review(plan, ex_id):
    """사람에게 넘기는 항목마다, 판단에 필요한 걸 한 파일에 남긴다.

    주의: n8n은 실패한 노드가 실제로 보낸 바이트를 저장하지 않는다. 그래서 첫 시도의 요청은
    n8n 실행 기록(앞 노드 출력 + 노드 설정)으로 '다시 만든 것'이고, 그 사실을 파일에 적는다.
    복구 도구가 보낸 요청은 보내기 전에 claims 기록에 그대로 남긴다.
    """
    items = [x for x in plan["plan"] if x["status"] == "확인 불가"]
    if not items:
        return None
    REVIEW_DIR.mkdir(parents=True, exist_ok=True)
    out = []
    for x in items:
        job = job_key(ex_id, plan['url'], x['id'])
        p = _claim_path(job)
        out.append({
            "id_field": plan["field"], "id": x["id"],
            "why_not_sent": x.get("note"),
            "lookup_answer": x.get("lookup"),
            "n8n_error": redact_text(plan["error"]),
            "job": job,
            "first_attempt_request": {
                "method": plan["method"], "url": redact_url(plan["url"]), "body": redact(x["body"]),
                "source": "n8n이 저장하지 않아서 실행 기록으로 다시 만든 것 (보낸 바이트 그대로가 아님)",
            },
            "recovery_attempt": json.loads(p.read_text()) if p.exists() else None,
            "to_check": f"상대 서비스에서 {plan['field']}={x['id']}가 실제로 있는지 직접 확인",
        })
    path = REVIEW_DIR / f"{ex_id}.json"
    path.write_text(json.dumps(out, ensure_ascii=False, indent=2))
    return path


def show(plan):
    done = [x for x in plan["plan"] if x["status"] == "이미 처리됨"]
    todo = [x for x in plan["plan"] if x["status"] == "다시 보내야 함"]
    unknown = [x for x in plan["plan"] if x["status"] == "확인 불가"]
    waiting = [x for x in plan["plan"] if x["status"] == "확인 대기"]
    human = [x for x in plan["plan"] if x["status"] == "사람이 처리함"]
    print(f"\n실패한 노드: {plan['node']}  ({plan['method']} {plan['url']})")
    print(f"n8n 에러: {plan['error']}")
    print(f"항목 {len(plan['plan'])}개를 하나씩 조회한 결과:")
    print(f"  이미 처리됨     {len(done):>3}개  → 다시 보내지 않음")
    print(f"  다시 보내야 함  {len(todo):>3}개  → 보내기 전에 기록을 남기고 중복 방지 키를 붙여서 보냄")
    if unknown:
        print(f"  확인 불가       {len(unknown):>3}개  → 써졌는지 확신할 수 없어 보내지 않음 (사람이 확인 필요)")
    for x in unknown:
        print(f"    - {plan['field']}={x['id']}: {x.get('note')}")
    if human:
        print(f"  사람이 처리함   {len(human):>3}개  → 기록된 사람의 결정대로 둠 (다시 묻지 않음)")
    for x in human:
        print(f"    - {plan['field']}={x['id']}: {x.get('note')}")
    if waiting:
        print(f"  확인 대기       {len(waiting):>3}개  → 기록이 늦게 반영될 수 있어 {plan['settle']}초 뒤 다시 조회해야 함")
    for x in todo[:10]:
        print(f"    - {plan['field']}={x['id']}")
    print(f"\n참고: n8n 기본 Retry였다면 {len(plan['plan'])}건을 전부 다시 보냈을 거예요.")
    if plan["downstream"]:
        print(f"주의: 이 노드 다음에 {plan['downstream']} 노드가 있어요. v0.1은 거기까지 이어서 실행하지 않아요.")
    return todo


def run(todo, plan, ex_id):
    r = send_items(todo, plan, ex_id)
    for line in r["lines"]:
        print(f"  {line}")
    print(f"\n보낸 요청: {r['sent']}건 성공, {r['failed']}건 응답 실패, {r['skipped_claimed']}건 건너뜀 (이미 잡힌 항목)")
    print("실제로 중복이 없는지는 상대 서비스의 기록으로 확인하세요. 이 도구는 보낸 횟수만 셀 수 있어요.")
    return r


def list_failed(key):
    data = n8n("/executions?status=error&limit=10", key)
    print("최근 실패한 실행:")
    for e in data.get("data", []):
        print(f"  ID {e['id']:>4}  워크플로 {e['workflowId']}  {e.get('stoppedAt', '')}")


def main():
    args = sys.argv[1:]
    key = load_api_key()
    if not args or args[0] == "--list":
        return list_failed(key)
    ex_id = args[0]
    execution = n8n(f"/executions/{ex_id}?includeData=true", key)
    if execution.get("status") != "error":
        sys.exit(f"실행 {ex_id}는 실패한 실행이 아니에요 (상태: {execution.get('status')}).")
    workflow = n8n(f"/workflows/{execution['workflowId']}", key)
    plan = make_plan(execution, workflow, ex_id=ex_id)
    todo = show(plan)
    review = write_review(plan, ex_id)
    if review:
        print(f"사람 확인용 기록: {review}")
        print(f"확인한 뒤 결정을 남기세요: python3 ar.py resolve {ex_id} <항목값> --sent (보냈음/도착 확인) 또는 --skip (안 보냄)")
    # 실행 상태(초록불) 대신 '결과가 확인 안 된 항목 수'로 알린다 (Packet_Exchange 제안).
    # 0이 아니면 종료 코드 3 → 예약 작업이나 CI가 알아챌 수 있음
    unresolved = [x for x in plan["plan"] if x["status"] in ("확인 불가", "확인 대기")]
    if not todo:
        if unresolved:
            print(f"\n지금 자동으로 다시 보낼 건 없어요. {len(unresolved)}건은 결과가 확인되지 않았어요 (확인 대기 또는 사람 확인 필요).")
        else:
            print("\n다시 보낼 게 없어요. 모든 항목의 결과가 확인됐어요.")
        sys.exit(3 if unresolved else 0)
    if "--yes" not in args:
        if input("\n위 계획대로 보낼까요? (y/n) ").strip().lower() != "y":
            print("취소했어요. 아무것도 보내지 않았어요.")
            sys.exit(3)
    r = run(todo, plan, ex_id)
    left = len(unresolved) + r["failed"] + r["skipped_claimed"]   # 응답 실패·이미 잡힌 항목도 결과 미확인
    if left:
        print(f"\n결과가 확인되지 않은 항목: {left}건 (종료 코드 3)")
    sys.exit(3 if left else 0)


if __name__ == "__main__":
    main()
