"""Deep Agents driver (LangChain SDK via uv): multi-provider, @before_model hook, ephemeral per-box UV_CACHE_DIR."""
from pathlib import Path

from .base import Endpoint, Login, cut, gateway_env, records, short

SDK = ("deepagents==0.7.30", "langchain-openai==1.8.5", "langchain-google-genai==4.5.2",
       "langgraph-checkpoint-sqlite==3.1.3")
SESSION = str(Path(__file__).with_name("deepagents_session.py"))


class DeepAgents:
    name = "deepagents"
    cli = "uv"
    install = ("pip install uv",)
    providers = ("anthropic", "openai", "google")
    login = None
    login_from = ""
    home = ".deepagents"
    conversations = "conversations"
    can_resume = True
    hooks = True
    takes_args = False
    sandboxed = {"UV_OFFLINE": "1"}

    def env(self, llm: Endpoint) -> dict[str, str]:
        # Ephemeral per-seat cache strictly inside the seat's isolated HOME (never shared host UV_CACHE_DIR).
        cache = Path.home() / ".cache" / "uv"
        return {**gateway_env(llm), "UV_CACHE_DIR": str(cache)}

    def prepare(self, work: str, llm: Endpoint, model: str | None = None,
                meta: dict | None = None, hooks_midturn: bool = False) -> None:
        home = Path.home() / self.home
        home.mkdir(parents=True, exist_ok=True)
        marker = home / "hooks_enabled"
        if hooks_midturn:
            marker.write_text("1\n")
        else:
            marker.unlink(missing_ok=True)

    def inbox(self, text: str) -> dict:
        return {"text": text}

    def command(self, prompt: str, resume: bool, model: str | None, args: list[str]) -> list[str]:
        return [
            "uv", "run", "-q", "--no-project", *(w for p in SDK for w in ("--with", p)),
            "python", SESSION, model or "", prompt, *(["--resume"] if resume else []),
        ]

    def signin(self, login: str) -> Login | None:
        return None

    def parse(self, lines):
        for e in records(lines):
            yield {k: cut(v) if k == "text" else short(v) if k == "input" else v for k, v in e.items()}
