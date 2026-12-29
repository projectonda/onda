"""Configuration via pydantic-settings.

Every behavioral switch in Onda is a flag here, never an in-place edit
elsewhere — this is the ADD-ONLY discipline laid out in the v0.1 spec.

Environment variables use the prefix `ONDA_` (e.g. `ONDA_LLM_BACKEND=echo`),
or a per-call override via the `OndaSettings(...)` constructor for tests.
"""

from __future__ import annotations

from ipaddress import IPv4Address
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class OndaSettings(BaseSettings):
    """All knobs for an Onda node.

    Defaults reflect v0.1: encryption off, mDNS on, Ollama as the LLM backend.
    Tests override via `OndaSettings(llm_backend='echo', ...)`.
    """

    model_config = SettingsConfigDict(
        env_prefix="ONDA_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- Identity / storage ---------------------------------------------------

    name: str = Field(
        default="default",
        description="Human-friendly node name. Drives the on-disk directory at "
        "~/.onda/<name>/ and is broadcast as a DID label.",
    )
    home_dir: Path = Field(
        default_factory=lambda: Path.home() / ".onda",
        description="Root directory for all node state. One subdir per --name.",
    )

    # --- libp2p transport -----------------------------------------------------

    host: str = Field(default="0.0.0.0", description="Bind address for the libp2p host.")
    port: int = Field(default=9001, ge=1, le=65535, description="TCP port for libp2p.")
    bootstrap: list[str] = Field(
        default_factory=list,
        description="Multiaddrs to dial on startup, e.g. /ip4/127.0.0.1/tcp/9001/p2p/12D3...",
    )

    # --- Discovery ------------------------------------------------------------

    enable_mdns: bool = Field(
        default=True,
        description="Announce + browse on local mDNS. Disable for headless tests.",
    )
    mdns_service: str = Field(
        default="_onda._tcp.local.",
        description="Service type registered with Zeroconf. Don't change without "
        "coordinating across the network — peers using a different name won't see you.",
    )

    # --- Privacy --------------------------------------------------------------

    enable_encryption: bool = Field(
        default=False,
        description="Wrap payloads in NaCl box (X25519). Off by default in v0.1: "
        "libp2p already runs Noise underneath, and signatures provide integrity. "
        "Turn on when sending across an untrusted relay.",
    )

    # --- LLM ------------------------------------------------------------------

    llm_backend: Literal["ollama", "echo", "openai_compat"] = Field(
        default="ollama",
        description="`ollama` for real inference; `echo` is a deterministic stub "
        "used in tests so we don't require a running Ollama for CI; "
        "`openai_compat` (v0.3) talks to any OpenAI-compatible server "
        "(llama.cpp server, vLLM, LocalAI...) and only to local ones by default.",
    )
    ollama_url: str = Field(
        default="http://127.0.0.1:11434",
        description="URL of the local Ollama daemon.",
    )
    ollama_model: str = Field(
        default="llama3.2:3b",
        description="Model tag pulled into Ollama. The spec lists llama3.2:3b "
        "or mistral:7b — anything Ollama can serve will work.",
    )
    llm_timeout_s: float = Field(default=120.0, ge=1.0)
    ollama_num_ctx: int = Field(
        default=8192,
        ge=2048,
        le=262144,
        description="v0.3 (M3): context window asked of Ollama, in tokens, only "
        "with web_enabled. Ollama's own default varies with version and memory, "
        "and what does not fit is dropped without a word.",
    )

    # --- v0.3: OpenAI-compatible backend + local-endpoint guard --------------
    #
    # Endpoint tiers (src/onda/llm_guard.py): loopback is always allowed; a
    # private-LAN host (RFC 1918, fc00::/7, link-local, *.local) needs a
    # per-host confirmation stored in the profile DB; a public host needs
    # allow_remote_llm=True AND a confirmation. Alternative considered: a
    # single allow-list setting. Trade-off: a setting can be flipped without
    # the user ever seeing the warning, the confirmation records that they did.
    openai_compat_url: str = Field(
        default="http://127.0.0.1:8080/v1",
        description="Base URL of the OpenAI-compatible API (the part before "
        "/chat/completions). Default: llama.cpp server on this machine.",
    )
    openai_compat_model: str = Field(
        default="",
        description="Model name sent in the request. Empty = omitted (llama.cpp "
        "serves whatever model it loaded).",
    )
    openai_compat_api_key: SecretStr | None = Field(
        default=None,
        description="Bearer token, if the server wants one. Never logged.",
    )
    allow_remote_llm: bool = Field(
        default=False,
        description="Allow a PUBLIC LLM endpoint (prompts and memory leave the "
        "home network). Still requires a per-host confirmation.",
    )
    enforce_local_llm: bool = Field(
        default=False,
        description="Apply the endpoint guard to `ollama_url` too. Off in the "
        "library (v0.2 behavior unchanged), on in the Debian package.",
    )

    # End-to-end deadline for one peer request (envelope out + reply in).
    # Why a *second* timeout next to llm_timeout_s: that one governs the
    # responder's HTTP call to Ollama; this one governs the requester's wait
    # for the reply envelope over the p2p stream. On CPU-only inference with
    # 7B models the responder needs 90-180s, so the default outer guard of
    # 60s in the transport manager was closing the stream before the reply
    # came back. Keep it >= llm_timeout_s with headroom for network + framing.
    # Alternative considered: derive from llm_timeout_s automatically.
    # Trade-off: a single knob is convenient, but the two deadlines guard
    # different things (HTTP vs. p2p stream) — making them independent makes
    # tuning explicit and matches the ADD-ONLY discipline.
    peer_request_timeout_s: float = Field(default=600.0, ge=1.0)

    # --- Memory ---------------------------------------------------------------

    memory_max_chars: int = Field(
        default=8000,
        description="Hard cap on the total memory text we splice into the LLM "
        "prompt. v0.1 strategy is full-dump retrieval, so we cap to protect the "
        "context window. Increase for larger local models.",
    )

    # --- IPC (CLI <-> daemon) -------------------------------------------------

    ipc_socket_name: str = Field(
        default="ipc.sock",
        description="Filename of the unix socket inside the node's home dir.",
    )

    # --- v0.2 multi-transport (ADD-ONLY: defaults preserve v0.1 behavior) ----

    transport_mode: Literal["v1", "v2"] = Field(
        default="v1",
        description="Choose between the v0.1 single-libp2p path (v1, default) "
        "and the v0.2 multi-transport stack (v2). v0.1 callers see no change "
        "until they explicitly opt in.",
    )
    transport_priority: list[str] = Field(
        default_factory=lambda: ["internet", "lan", "wifi_direct", "bluetooth", "proximity"],
        description="Order in which transports are tried per recipient when "
        "multiple paths exist. v0.2 only.",
    )
    enable_internet: bool = Field(default=True)
    enable_lan: bool = Field(default=True)
    enable_bluetooth: bool = Field(default=False)
    enable_wifi_direct: bool = Field(default=False)
    enable_proximity: bool = Field(default=False)

    # Proximity tuning (ignored unless enable_proximity is True).
    proximity_ttl_seconds: int = Field(default=7 * 24 * 3600, ge=60)
    proximity_max_hops: int = Field(default=4, ge=1, le=32)
    proximity_max_mailbox_rows: int = Field(default=1000, ge=10)

    # --- v0.3: web UI (M2 web part; needs the `onda[web]` extra) -------------
    #
    # Off in the library (a v0.2 node opens no new port and creates no new
    # file); on in the Debian package. Plain HTTP on the LAN in v0.3: a known
    # limitation, see docs/v0.3-m2-web.md.
    web_enabled: bool = Field(
        default=False,
        description="Serve the web UI (setup, login). Requires `onda[web]`.",
    )
    web_host: str = Field(
        default="127.0.0.1",
        description="Bind address of the web UI. The .deb sets 0.0.0.0 (LAN).",
    )
    web_port: int = Field(
        default=7466,
        ge=1,
        le=65535,
        description="TCP port of the web UI. 7466 is unassigned at IANA; "
        "8080 is avoided (llama.cpp's default).",
    )
    web_allowed_hosts: list[str] = Field(
        default_factory=list,
        description="Extra Host header names the web UI accepts, besides IP "
        "literals, localhost and *.local (DNS-rebinding protection).",
    )
    web_session_ttl_s: int = Field(
        default=30 * 24 * 3600,
        ge=60,
        description="Absolute lifetime of a login session.",
    )
    web_session_idle_s: int = Field(
        default=7 * 24 * 3600,
        ge=60,
        description="A session unused for this long expires.",
    )

    # --- v0.3: minimal chat in the web UI (before the installer) ---------------
    #
    # Only used when web_enabled is on. One conversation, kept in the node's
    # RAM (nothing written to disk), no memory or profile in the prompt yet:
    # those arrive with M3. See docs/v0.3-chat.md.
    web_chat_enabled: bool = Field(
        default=True,
        description="Serve the chat page and /api/chat (only with web_enabled).",
    )
    web_chat_max_tokens: int = Field(
        default=1024,
        ge=16,
        le=32768,
        description="Maximum tokens of one chat answer.",
    )

    # --- v0.3: projects and memory in the web UI (M3) ---------------------------
    #
    # Only used when web_enabled is on. Adds tables to memory.sqlite, which
    # older versions still open. See docs/v0.3-m3.md.
    web_memory_enabled: bool = Field(
        default=True,
        description="Serve the pages on projects and on what Onda knows about "
        "its owner, and /api/memory (only with web_enabled).",
    )

    # --- The Piccione (v0.3): questions between paired nodes -----------------------
    # Off by default: only with this does the node open a port to the home
    # network for it. `host` and `enable_mdns` above belong to the older
    # transports and do not matter here. See docs/v0.3-pigeon.md.

    pigeon_enabled: bool = Field(
        default=False,
        description="Exchange questions with paired nodes on the home network "
        "(only with web_enabled: it is used from the page).",
    )
    pigeon_host: str = Field(
        default="0.0.0.0",
        description="IPv4 address the Piccione listens on; 0.0.0.0 = every network of this computer.",
    )
    pigeon_port: int = Field(default=7467, ge=1, le=65535, description="TCP port of the Piccione.")
    pigeon_max_waiting: int = Field(
        default=5,
        ge=1,
        description="Questions from one peer that can wait for the owner; more are dropped.",
    )

    @field_validator("pigeon_host")
    @classmethod
    def _pigeon_host_is_ipv4(cls, value: str) -> str:
        return str(IPv4Address(value))

    # --- Misc -----------------------------------------------------------------

    log_level: str = Field(default="INFO")

    # --- Computed paths -------------------------------------------------------

    @property
    def node_dir(self) -> Path:
        return self.home_dir / self.name

    @property
    def pigeon_path(self) -> Path:
        # v0.3, the Piccione: what other people wrote stays out of memory.sqlite.
        return self.node_dir / "pigeon.sqlite"

    @property
    def identity_path(self) -> Path:
        return self.node_dir / "identity.json"

    @property
    def memory_path(self) -> Path:
        return self.node_dir / "memory.sqlite"

    @property
    def proximity_mailbox_path(self) -> Path:
        return self.node_dir / "proximity_mailbox.sqlite"

    @property
    def profile_path(self) -> Path:
        # v0.3: first-boot interview answers + remote-LLM confirmations.
        return self.node_dir / "profile.sqlite"

    @property
    def auth_path(self) -> Path:
        # v0.3: web UI password hash, sessions and the one-time setup code.
        return self.node_dir / "auth.sqlite"

    @property
    def ipc_socket_path(self) -> Path:
        return self.node_dir / self.ipc_socket_name

    def ensure_dirs(self) -> None:
        """Create ~/.onda/<name>/. Safe to call repeatedly."""

        self.node_dir.mkdir(parents=True, exist_ok=True)
