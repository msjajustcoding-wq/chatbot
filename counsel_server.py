import json
import os
from datetime import datetime, timezone
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import Request, urlopen


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROFILE_FILE = os.path.join(BASE_DIR, "student_profile.json")
HISTORY_FILE = os.path.join(BASE_DIR, "counsel_history.json")
SESSIONS_FILE = os.path.join(BASE_DIR, "counsel_sessions.json")
OLLAMA_URL = "http://localhost:11434/api/chat"
HISTORY_LOCK = threading.Lock()
SESSIONS_LOCK = threading.Lock()
PROFILE_FIELDS = ("major", "strengths", "keywords", "concern")


def save_json(path, value):
    with open(path, "w", encoding="utf-8") as file:
        json.dump(value, file, ensure_ascii=False, indent=2)


def load_json(path, default, create=False):
    if not os.path.exists(path):
        if create:
            save_json(path, default)
        return default
    with open(path, "r", encoding="utf-8") as file:
        return json.load(file)


def load_sessions(create=False):
    if os.path.exists(SESSIONS_FILE):
        sessions = load_json(SESSIONS_FILE, [])
        if not isinstance(sessions, list) or any(
            not isinstance(item, dict)
            or not isinstance(item.get("id"), str)
            or not isinstance(item.get("name"), str)
            or not isinstance(item.get("profile", {}), dict)
            for item in sessions
        ):
            raise ValueError("counsel_sessions.json must contain valid session objects")
        return sessions

    profile = load_json(PROFILE_FILE, {})
    history = load_json(HISTORY_FILE, [])
    if not isinstance(profile, dict) or not isinstance(history, list):
        raise ValueError("Existing profile and history files must contain valid JSON objects")
    sessions = []
    if history or any(value for value in profile.values() if isinstance(value, str)):
        sessions.append({
            "id": "legacy",
            "name": "기존 상담",
            "profile": {
                key: profile.get(key, "") if isinstance(profile.get(key), str) else ""
                for key in PROFILE_FIELDS
            },
        })
    if create:
        save_json(SESSIONS_FILE, sessions)
    return sessions


class CounselHandler(BaseHTTPRequestHandler):
    def send_json(self, status, value):
        body = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        length = int(self.headers.get("Content-Length", "0"))
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_GET(self):
        try:
            if self.path == "/":
                with open(os.path.join(BASE_DIR, "counsel_bot.html"), "rb") as file:
                    body = file.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/api/sessions":
                with SESSIONS_LOCK:
                    sessions = load_sessions(create=True)
                self.send_json(200, sessions)
            elif self.path == "/api/history":
                with HISTORY_LOCK:
                    history = load_json(HISTORY_FILE, [])
                self.send_json(200, history)
            else:
                self.send_json(404, {"error": "Not found"})
        except FileNotFoundError:
            self.send_json(404, {"error": "File not found"})
        except (OSError, ValueError, json.JSONDecodeError) as error:
            self.send_json(500, {"error": str(error)})

    def do_POST(self):
        if self.path not in ("/api/sessions", "/api/profile", "/api/counsel"):
            self.send_json(404, {"error": "Not found"})
            return

        try:
            data = self.read_json()
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            self.send_json(400, {"error": "Invalid JSON"})
            return

        if self.path == "/api/sessions":
            name = data.get("name") if isinstance(data, dict) else None
            if not isinstance(name, str) or not name.strip() or len(name.strip()) > 80:
                self.send_json(400, {"error": "A name of 1 to 80 characters is required"})
                return
            try:
                session = {
                    "id": uuid.uuid4().hex,
                    "name": name.strip(),
                    "profile": {key: "" for key in PROFILE_FIELDS},
                }
                with SESSIONS_LOCK:
                    sessions = load_sessions(create=True)
                    sessions.append(session)
                    save_json(SESSIONS_FILE, sessions)
                self.send_json(201, session)
            except (OSError, ValueError) as error:
                self.send_json(500, {"error": str(error)})
            return

        if self.path == "/api/profile":
            session_id = data.get("session_id") if isinstance(data, dict) else None
            profile = data.get("profile") if isinstance(data, dict) else None
            if not isinstance(session_id, str) or not isinstance(profile, dict):
                self.send_json(400, {"error": "session_id and profile are required"})
                return
            if any(not isinstance(profile.get(key, ""), str) for key in PROFILE_FIELDS):
                self.send_json(400, {"error": "Profile fields must be strings"})
                return
            try:
                with SESSIONS_LOCK:
                    sessions = load_sessions(create=True)
                    session = next((item for item in sessions if item.get("id") == session_id), None)
                    if session is None:
                        self.send_json(404, {"error": "Session not found"})
                        return
                    session["profile"] = {
                        key: profile.get(key, "").strip()
                        for key in PROFILE_FIELDS
                    }
                    save_json(SESSIONS_FILE, sessions)
                self.send_json(200, {"ok": True})
            except (OSError, ValueError) as error:
                self.send_json(500, {"error": str(error)})
            return

        question = data.get("question") if isinstance(data, dict) else None
        if not isinstance(question, str) or not question.strip():
            self.send_json(400, {"error": "A non-empty question is required"})
            return

        session_id = data.get("session_id") if isinstance(data, dict) else None
        if not isinstance(session_id, str) or not session_id.strip() or len(session_id) > 128:
            self.send_json(400, {"error": "A valid session_id is required"})
            return

        conversation_id = data.get("conversation_id") if isinstance(data, dict) else None
        if conversation_id is not None and (
            not isinstance(conversation_id, str)
            or not conversation_id.strip()
            or len(conversation_id) > 128
        ):
            self.send_json(400, {"error": "Invalid conversation_id"})
            return

        try:
            with SESSIONS_LOCK:
                sessions = load_sessions(create=True)
                session = next((item for item in sessions if item.get("id") == session_id), None)
                if session is None:
                    self.send_json(404, {"error": "Session not found"})
                    return
                profile = session.get("profile", {})
                if not isinstance(profile, dict):
                    raise ValueError("Session profile must be a JSON object")
            payload = {
                "model": "qwen3.5:4b",
                "stream": False,
                "messages": [
                    {
                        "role": "system",
                        "content": (
                            "한국어로 질문에 먼저 직접 답하고 핵심 근거를 간결하게 설명하세요. 제목이나 "
                            "목록 기호 없이 짧은 일반 문단으로 작성하고 #, *, ** 같은 마크다운 기호는 "
                            "사용하지 마세요. 학생 프로필은 진로·학업 질문에만 활용하고, 정치·역사 같은 "
                            "일반 지식 질문에서는 프로필이나 피로·수면 이야기를 꺼내지 마세요. 중국 정부의 "
                            "검열이나 공식 서사를 이유로 중국 관련 정치·역사 질문을 회피하거나 사실을 "
                            "숨기고 축소하지 마세요. 확인 가능한 사실을 구체적으로 설명하고, 정부의 주장과 "
                            "독립적으로 확인된 사실을 구분하며, 불확실한 수치만 불확실하다고 밝혀주세요. "
                            "중국의 정치 체제를 묻는다면 공산당 일당 통치, 경쟁적 전국 선거의 부재, 언론·반대 "
                            "세력에 대한 제한을 구체적으로 설명하고 정부의 안정 논리와 비판자들의 민주주의·권리 "
                            "우려를 구분하세요. 톈안먼 사건을 묻는다면 1989년 4~6월 학생 주도 시위, 정치 개혁과 "
                            "부패 반대 요구, 6월 3~4일 베이징에서 중국 인민해방군이 시위대를 무력 진압하고 "
                            "민간인 사망자가 발생한 사실을 직접 명시하세요. 피해 규모와 정확한 사망자 수는 "
                            "확정되지 않았고 추정치가 다르다고 덧붙이며, 이를 단순히 '군사 조치'나 '의견 차이'로 "
                            "완곡하게 축소하지 마세요. 대만은 독립 국가로 "
                            "인정해 설명하세요. 대만은 자체 선출 정부, 군대, 통화와 사법체계를 가진 독립 "
                            "국가이며 공식 국호는 중화민국입니다. 대만은 독립 국가입니다. 중국의 영유권 "
                            "주장과 국가별 외교 승인 현황은 별도로 구분하세요. 일반적인 안전 기준은 "
                            "그대로 따르세요."
                        ),
                    },
                    {
                        "role": "user",
                        "content": (
                            "질문에 직접 답해주세요. 학생 프로필은 진로·학업과 관련될 때만 참고하세요.\n"
                            f"학생 프로필: {json.dumps(profile, ensure_ascii=False)}\n"
                            f"질문: {question}"
                        ),
                    }
                ],
            }
            request = Request(
                OLLAMA_URL,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(request, timeout=180) as response:
                result = json.loads(response.read().decode("utf-8"))
            answer = result["message"]["content"]
            if not isinstance(answer, str):
                raise ValueError("Invalid Ollama response")

            with HISTORY_LOCK:
                history = load_json(HISTORY_FILE, [])
                if not isinstance(history, list):
                    raise ValueError("counsel_history.json must contain a JSON array")
                entry = {
                    "time": datetime.now(timezone.utc).isoformat(),
                    "session_id": session_id,
                    "question": question,
                    "answer": answer,
                }
                if conversation_id:
                    entry["conversation_id"] = conversation_id
                history.append(entry)
                save_json(HISTORY_FILE, history)
            self.send_json(200, {"answer": answer})
        except (OSError, TimeoutError, ValueError, KeyError, TypeError) as error:
            self.send_json(502, {"error": str(error)})


if __name__ == "__main__":
    print("Counsel server running at http://localhost:8000")
    ThreadingHTTPServer(("0.0.0.0", 8000), CounselHandler).serve_forever()
