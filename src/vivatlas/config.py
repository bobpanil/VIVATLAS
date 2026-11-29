"""Settings. Everything comes from environment variables or the .env file."""

from collections.abc import Iterable
from typing import Any

from pydantic_settings import BaseSettings, SettingsConfigDict

# Fields that must never be shown. An explicit list, not "everything with the word
# token in it": guessing by name will silently miss one day.
_SECRET_FIELDS = frozenset(
    {
        "gitea_token",
        "github_token",
        "google_api_key",
        "ollama_api_key",
        "secret_key",
        "demo_reviewer_password",
    }
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    def __repr_args__(self) -> Iterable[tuple[str | None, Any]]:
        """Don't show secrets even in an error message.

        Not cosmetic. A real case: a test failed on a line with settings, and
        pydantic dumped the whole Gitea token and Google key into the error text —
        in plain view, to the terminal and the log. Any exception, any debug
        line where the settings object shows up leaks keys.

        We fix it here instead of switching the fields to a "secret type": that type is
        always treated as non-empty, and nineteen checks of the form "if the token is set"
        would quietly become always true.
        """
        for name, value in super().__repr_args__():
            if name in _SECRET_FIELDS and value:
                yield name, "***hidden***"
            else:
                yield name, value

    database_url: str = "sqlite:///./vivatlas.db"

    # Empty by default, and that matters. This used to hold the address of a specific
    # server — and any fresh install would go off scanning someone else's Gitea,
    # just because the user never looked in .env. Someone else's address as the default
    # value isn't a trifle — it's someone else's traffic and someone else's load.
    gitea_url: str = ""
    gitea_token: str = ""

    # Needed not for access — the source repositories are public — but so GitHub
    # doesn't cap us at 60 requests per hour. Works without a token too: checking
    # all sources takes 2-3 requests.
    github_token: str = ""
    # Which GitHub account (user or organization) to catalogue: only its PUBLIC
    # repositories are read. A token alone isn't enough — GitHub has no
    # "everything visible" listing like Gitea, so we need to know whose repos to fetch.
    github_user: str = ""

    # Google AI Studio. Verified with live requests on 15.07.2026:
    #   pro (any)            — "quota exceeded", not available for free;
    #   gemini-3.5-flash     — steady 503, not served for free;
    #   gemini-2.5-flash     — 404, removed for new users;
    #   gemini-3.1-flash-lite — works, ~0.8s per request.
    # We don't use *-latest aliases: they silently move to a different model.
    google_api_key: str = ""
    llm_model: str = "gemini-3.1-flash-lite"
    # The model that DRAWS — a card picture for a project that offers none of its
    # own (no banner, no logo, no preview.svg). A Google image model needs billing
    # on the project (the free tier has no image quota; it answers 429 and drawing
    # waits). "pollinations:flux" uses Pollinations instead — free and keyless,
    # soft and generic pictures, the card's name and summary sent to them. Empty
    # means no drawing: such cards get the designed cover, which is also what any
    # drawer falls back to.
    image_model: str = "gemini-3.1-flash-lite-image"
    embedding_model: str = "gemini-embedding-2"
    embedding_dim: int = 1536

    # A second model, to spread the load. Writing descriptions and translating them is
    # ordinary text work that any capable model does, while embedding is not
    # interchangeable — every stored vector is 1536 numbers from the Google model above,
    # and one from elsewhere wouldn't sit in the same space. So text can move here and
    # Google's tight free quota is left for the part only it can do.
    #
    # "google" (default) keeps everything as it was. "ollama" sends the text work to
    # Ollama and falls back to Google whenever a reply comes back unusable, so a card is
    # never left undescribed. ollama_url points at the cloud by default; aim it at your
    # own server (http://host:11434) and schema enforcement starts working too.
    text_provider: str = "google"
    ollama_api_key: str = ""
    ollama_url: str = "https://ollama.com"
    ollama_model: str = "gpt-oss:120b"

    http_timeout_seconds: float = 30.0
    llm_timeout_seconds: float = 120.0

    # The public HTTPS base URL of this VIVATLAS (e.g. https://vivatlas.example.com),
    # no trailing slash. Only needed to let ChatGPT (or another MCP client) connect
    # over OAuth: it becomes the OAuth issuer/resource identifier, which must be a
    # stable absolute HTTPS URL known before the first request. Empty: there is no
    # remote MCP endpoint at all (it answers 404), only the local stdio one. Knowing
    # the address must never be enough to read the catalogue.
    public_url: str = ""

    # Extra addresses the remote MCP endpoint answers to, comma-separated, as the
    # Host header carries them: "nas.local:8710", "box.tailnet.ts.net:30171", or
    # "name:*" for any port. The MCP library refuses every Host it was not told
    # about (protection against DNS rebinding), and by default it knows only
    # localhost plus the host of PUBLIC_URL. Add a LAN or tailnet name here if
    # clients reach VIVATLAS by that name too.
    mcp_allowed_hosts: str = ""

    # Private addresses VIVATLAS may fetch from, comma-separated: host names
    # ("wiki.lan", "*.home.arpa"), addresses ("192.168.1.20") or networks
    # ("10.0.0.0/8"). Saved links, README pictures and pages are fetched only from
    # public addresses, so that "save this link" cannot be used to reach the router,
    # the NAS or a cloud metadata address (netguard.py). A Git host connected as a
    # source is always allowed for its own files and needs no entry here. Add one
    # only if people save links to pages on your own network and want their
    # captions and pictures read.
    fetch_allow_hosts: str = ""

    # Who is allowed to say "this request really arrived over https".
    #
    # Behind a proxy that terminates TLS (Cloudflare, Traefik, nginx) the request
    # reaches us as plain http on an internal address, so request.url.scheme is
    # http and every cookie we set goes out WITHOUT Secure — on a site the browser
    # reached over https. The proxy states the truth in X-Forwarded-Proto, but a
    # header anyone can send is only worth trusting from the proxy itself, so the
    # address it connects FROM has to be named here.
    #
    # In Docker that is usually the bridge gateway:
    #   docker exec <container> ip route | awk '/default/ {print $3}'
    # Comma-separated for several. "*" trusts whoever asks — safe ONLY when nothing
    # but the proxy can reach the port, which is not true if you also publish it on
    # a LAN. Empty keeps uvicorn's own default: loopback only.
    trusted_proxies: str = ""

    # The header that holds the visitor's real address, when the proxy sets one of
    # its own. Cloudflare APPENDS to an X-Forwarded-For the visitor already sent, so
    # the first entry there is whatever the visitor typed; CF-Connecting-IP is
    # Cloudflare's alone. Set "cf-connecting-ip" behind a Cloudflare Tunnel. When
    # set, a request without it counts as coming from the connection itself.
    # Empty: the first X-Forwarded-For entry, as before.
    client_ip_header: str = ""

    # How many repositories a scan builds at once. Each card is mostly waiting —
    # on a download and on the AI — so overlapping several fills that idle time and
    # is the difference between a scan taking minutes and taking an hour. The ceiling
    # is really the AI provider's per-minute quota; past it the extra workers just
    # trade places sleeping on 429s. 6 is a safe default for the free tier.
    scan_concurrency: int = 6

    # The free tier is limited by requests per minute. A pause between calls
    # is cheaper than catching a 429 and asking again.
    llm_delay_seconds: float = 1.0

    # The master key to the door. Everything derives from it: signatures for
    # password-reset links and encryption of other people's tokens. Get one: vivatlas secret
    #
    # Changing it means signing everyone out and losing the saved foreign
    # tokens: there'll be nothing left to decrypt them with. Not because it's poorly
    # made, but because the key is the very thing holding them together.
    secret_key: str = ""

    # A public sandbox (demo.py). Off on every real install. On, the server lets
    # anyone press "Try it" for a private account that is deleted after
    # DEMO_VISITOR_HOURS, nobody but the owner can share, and the account settings
    # that could lock others out (password, email, two-step, sources) are closed.
    demo_mode: bool = False
    # The owner of the starter catalogue. Made at startup with a random password
    # nobody is told, so /setup is never offered to the first passer-by.
    demo_owner_email: str = "owner@demo.invalid"
    # A fixed account for store reviewers (Mozilla), made at startup when both are
    # set. Its cards are cleared after DEMO_VISITOR_HOURS too; the account stays.
    demo_reviewer_email: str = ""
    demo_reviewer_password: str = ""
    demo_visitor_hours: int = 24
    # Cards a visitor may own, counting saves still in the queue.
    demo_max_saves: int = 20
    # Visitor accounts alive at once, and how many one address may start an hour.
    demo_max_visitors: int = 200
    demo_starts_per_hour: int = 5
    # Where the banner sends people who want their own.
    demo_get_url: str = "https://github.com/bobpanil/VIVATLAS"


settings = Settings()
