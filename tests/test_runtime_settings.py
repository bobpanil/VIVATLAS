import pytest

from vivatlas import runtime_settings as rs
from vivatlas.config import settings


@pytest.fixture
def session(make_session):
    with make_session() as s:
        yield s


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    monkeypatch.setattr(settings, "secret_key", "key-for-tests-door-long")


# --- raw access ---


def test_get_default_when_absent(session):
    assert rs.get(session, "no-such-key", "default-value") == "default-value"


def test_set_then_get(session):
    rs.set(session, "k", "v")
    assert rs.get(session, "k") == "v"


def test_set_updates_existing(session):
    rs.set(session, "k", "v1")
    rs.set(session, "k", "v2")
    assert rs.get(session, "k") == "v2"


def test_bool_roundtrip(session):
    rs.set_bool(session, "flag", True)
    assert rs.get_bool(session, "flag", default=False) is True
    rs.set_bool(session, "flag", False)
    assert rs.get_bool(session, "flag", default=True) is False


def test_int_default_on_garbage(session):
    rs.set(session, "port", "not a number")
    assert rs.get_int(session, "port", 587) == 587


def test_registration_open_default_true(session):
    assert rs.registration_open(session) is True


def test_site_url_strips_trailing_slash(session):
    rs.set(session, rs.SITE_URL, "https://x.example.com/")
    assert rs.site_url(session) == "https://x.example.com"


# --- SMTP ---


def _save(session, **over):
    base = dict(
        host="smtp.example.com",
        port=587,
        security_mode="starttls",
        username="user",
        from_addr="from@example.com",
        from_name="VIVATLAS",
        password="secret-mail-password",
    )
    base.update(over)
    rs.save_smtp(session, **base)


def test_smtp_password_encrypted_at_rest(session):
    _save(session)
    stored = rs.get(session, rs.SMTP_PASSWORD_ENC)
    assert stored
    assert "secret-mail-password" not in stored  # only ciphertext in the database
    assert rs.get_smtp(session).password == "secret-mail-password"


def test_smtp_blank_password_keeps_previous(session):
    _save(session, password="first-password")
    _save(session, port=465, username="other", password=None)  # everything but the password
    cfg = rs.get_smtp(session)
    assert cfg.password == "first-password"
    assert cfg.port == 465 and cfg.username == "other"


def test_smtp_password_does_not_follow_the_host(session):
    """The password was typed for one server. Pointing the settings at another one
    without typing a password must not send the old password there."""
    _save(session, password="first-password")
    assert rs.save_smtp(
        session, host="smtp.other.com", port=587, security_mode="starttls", username="user",
        from_addr="from@example.com", from_name="VIVATLAS", password=None,
    ) is True
    cfg = rs.get_smtp(session)
    assert cfg.host == "smtp.other.com" and cfg.password == ""

    _save(session, host="smtp.third.com", password="third-password")  # typed together: kept
    assert rs.get_smtp(session).password == "third-password"


# --- a token stays with the host it was typed for ---


@pytest.fixture
def config(session, monkeypatch):
    """save_config writes through to the global settings; keep that out of other tests."""
    for attr, _secret in rs._CONFIG_MAP.values():
        monkeypatch.setattr(settings, attr, "")
    monkeypatch.setattr(rs, "_env_defaults", {})
    return session


_GITEA_WITH_TOKEN = {rs.CFG_GITEA_URL: "https://git.example.com", rs.CFG_GITEA_TOKEN: "tok-1"}


def test_a_token_is_kept_while_the_address_stays_on_its_host(config):
    rs.save_config(config, _GITEA_WITH_TOKEN)
    assert settings.gitea_token == "tok-1"
    # Same host, another path or port: the token field left empty means "keep".
    assert rs.save_config(config, {rs.CFG_GITEA_URL: "https://git.example.com:3000/gitea",
                                   rs.CFG_GITEA_TOKEN: ""}) == []
    assert settings.gitea_token == "tok-1"
    # A save of the other tab does not touch it either.
    assert rs.save_config(config, {rs.CFG_LLM_MODEL: "m"}) == []
    assert settings.gitea_token == "tok-1"


@pytest.mark.parametrize(
    "new",
    ["https://evil.example", "http://git.example.com", "https://git.example.com.evil.example"],
)
def test_a_token_does_not_follow_the_address_to_another_host(config, new):
    rs.save_config(config, _GITEA_WITH_TOKEN)
    dropped = rs.save_config(config, {rs.CFG_GITEA_URL: new, rs.CFG_GITEA_TOKEN: ""})
    assert dropped == [rs.CFG_GITEA_TOKEN]
    assert settings.gitea_url == new and settings.gitea_token == ""
    # It stays dropped across a restart and later saves, until a token is typed.
    rs.apply_config_overrides(config)
    rs.save_config(config, {rs.CFG_GITEA_URL: new, rs.CFG_GITEA_TOKEN: ""})
    assert settings.gitea_token == ""
    rs.save_config(config, {rs.CFG_GITEA_URL: new, rs.CFG_GITEA_TOKEN: "tok-2"})
    assert settings.gitea_token == "tok-2"


def test_a_token_typed_with_the_new_address_is_saved(config):
    rs.save_config(config, _GITEA_WITH_TOKEN)
    assert rs.save_config(config, {rs.CFG_GITEA_URL: "https://other.example",
                                   rs.CFG_GITEA_TOKEN: "tok-2"}) == []
    assert settings.gitea_token == "tok-2"


def test_a_token_from_env_does_not_follow_the_address_either(config, monkeypatch):
    monkeypatch.setattr(rs, "_env_defaults", {rs.CFG_OLLAMA_URL: "https://ollama.com",
                                              rs.CFG_OLLAMA_KEY: "env-key"})
    rs.apply_config_overrides(config)
    assert settings.ollama_api_key == "env-key"
    dropped = rs.save_config(
        config, {rs.CFG_OLLAMA_URL: "https://evil.example", rs.CFG_OLLAMA_KEY: ""}
    )
    assert dropped == [rs.CFG_OLLAMA_KEY] and settings.ollama_api_key == ""
    # Clearing the address goes back to the one in .env. The key does not come back
    # by itself: it was dropped, and stays so until someone types one.
    rs.save_config(config, {rs.CFG_OLLAMA_URL: "", rs.CFG_OLLAMA_KEY: ""})
    assert settings.ollama_url == "https://ollama.com" and settings.ollama_api_key == ""


def test_smtp_security_sanitized(session):
    _save(session, security_mode="garbage")
    assert rs.get_smtp(session).security == "starttls"


def test_is_configured_needs_host_and_from(session):
    assert rs.get_smtp(session).is_configured is False
    rs.save_smtp(
        session, host="h", port=25, security_mode="none",
        username="", from_addr="", from_name="", password=None,
    )
    assert rs.get_smtp(session).is_configured is False  # no return address
    rs.save_smtp(
        session, host="h", port=25, security_mode="none",
        username="", from_addr="from@x", from_name="", password=None,
    )
    assert rs.get_smtp(session).is_configured is True


def test_effective_from_falls_back_to_username(session):
    rs.save_smtp(
        session, host="h", port=25, security_mode="none",
        username="login@x", from_addr="", from_name="", password=None,
    )
    assert rs.get_smtp(session).effective_from == "login@x"


def test_password_mask_hides_middle(session):
    _save(session, password="very-secret-password")
    mask = rs.smtp_password_mask(session)
    assert "very-secret-password" not in mask
    assert "•" in mask
