from bdo_bot.__main__ import _discord


def test_canal_posta_no_servidor_do_bot_e_na_guild(monkeypatch):
    monkeypatch.setenv("DISCORD_WEBHOOK_LOJA", "https://a")
    monkeypatch.setenv("DISCORD_WEBHOOK_LOJA_GUILD", "https://g")
    monkeypatch.setenv("DISCORD_WEBHOOK_LOGS", "https://logs")
    monkeypatch.setenv("DISCORD_WEBHOOK_LOGS_GUILD", "https://nao-usar")
    d = _discord()
    assert d.webhooks["loja"] == ["https://a", "https://g"]
    assert d.webhooks["logs"] == ["https://logs"]  # logs nunca vao para a guild
    assert _discord(tudo_nos_logs=True).webhooks["loja"] == ["https://logs"]  # testes nao vazam
