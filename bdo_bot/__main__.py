"""Linha de comando do bot.

    python -m bdo_bot rodar [--meia-hora]     checagem normal (GitHub Actions a cada 30 min)
    python -m bdo_bot testar-fonte FONTE      reposta o post mais recente da FONTE no #bot-logs
    python -m bdo_bot testar-fonte FONTE --publicar   ...no canal de verdade
    python -m bdo_bot testar-vozes            manda um audio de cada voz no #bot-logs
    python -m bdo_bot testar-modelos          lista os modelos do Gemini que a chave acessa (#bot-logs)
    python -m bdo_bot glossario-inicial N     compara os ultimos N patches SA/SEA/KR e abre um PR de termos
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import timedelta
from pathlib import Path

from . import prompts
from .bot import Bot, agora_utc
from .discord import Discord
from .fontes import FONTES, URL_CLASSES, URL_LISTA_KR, Tipo, classificar, e_patch_kr, fontes_para_checar
from .formatos import COR, embeds_manual
from .github_pr import abrir_pr_glossario
from .glossario import Glossario, Termo
from .ia import MODELOS_PADRAO, MODELOS_PATCH_PADRAO, Gemini
from .integracoes import Audio, ItensArsha, Web, deve_avisar
from .paginas import ler_classes, ler_detalhe, ler_lista
from .texto import html_para_texto

RAIZ = Path(__file__).resolve().parent.parent
ARQ_ESTADO = RAIZ / "data" / "estado.json"
ARQ_GLOSSARIO = RAIZ / "data" / "glossario.json"
CACHE = RAIZ / ".cache" / "arsha"

VOZES = {"Francisca (feminina)": "pt-BR-FranciscaNeural", "Antonio (masculina)": "pt-BR-AntonioNeural"}

log = logging.getLogger("bdo_bot")


def _webhooks(env: str) -> list[str]:
    return [u.strip() for u in os.environ.get(env, "").splitlines() if u.strip()]


def _discord(tudo_nos_logs: bool = False) -> Discord:
    # cada canal publico posta no servidor do bot e, se configurado, direto na guild (*_GUILD)
    canais = {c: _webhooks(f"DISCORD_WEBHOOK_{c.upper()}") + _webhooks(f"DISCORD_WEBHOOK_{c.upper()}_GUILD")
              for c in ("patch", "eventos", "loja")}
    canais["logs"] = _webhooks("DISCORD_WEBHOOK_LOGS")
    if tudo_nos_logs:
        canais = {c: canais["logs"] for c in canais}
    return Discord(canais, token_bot=os.environ.get("DISCORD_BOT_TOKEN", ""))


def _gemini() -> Gemini:
    chave = os.environ.get("GEMINI_API_KEY", "")
    if not chave:
        sys.exit("GEMINI_API_KEY não configurada (rode scripts/configurar-segredos.ps1).")
    def lista(env: str) -> list[str]:
        return [m.strip() for m in os.environ.get(env, "").split(",") if m.strip()]

    return Gemini(chave, lista("GEMINI_MODELOS") or MODELOS_PADRAO,
                  modelos_patch=lista("GEMINI_MODELOS_PATCH") or MODELOS_PATCH_PADRAO)


def _estado() -> dict:
    return json.loads(ARQ_ESTADO.read_text(encoding="utf-8")) if ARQ_ESTADO.exists() else {}


def _salvar_estado(estado: dict) -> None:
    ARQ_ESTADO.parent.mkdir(parents=True, exist_ok=True)
    ARQ_ESTADO.write_text(json.dumps(estado, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")


def _montar_bot(estado: dict, discord: Discord) -> Bot:
    web = Web()
    gemini = _gemini()
    agora = agora_utc()
    voz = os.environ.get("TTS_VOZ") or VOZES["Francisca (feminina)"]
    return Bot(baixar=web.texto, baixar_bytes=web.bytes, ia=gemini, audio=Audio(voz, gemini), discord=discord,
               glossario=Glossario.carregar(ARQ_GLOSSARIO), itens=ItensArsha(CACHE, web.texto, agora),
               estado=estado, agora=agora)


def _avisar(discord: Discord, estado: dict, bot: Bot) -> None:
    for erro in bot.erros + discord.avisos:
        log.error(erro)
        if deve_avisar(estado, erro, bot.agora):
            try:
                discord.enviar("logs", [{"title": "⚠️ Problema no bot", "description": erro[:3900], "color": 0xE74C3C}])
            except Exception:  # noqa: BLE001 - sem #bot-logs, o erro fica no log do Actions
                log.exception("não consegui avisar no #bot-logs")


def _pr_termos(discord: Discord, termos: list[Termo], agora) -> bool:
    """Abre o PR com os termos. Devolve True se os termos podem ser dados como propostos."""
    if not termos:
        return True
    repo, token = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_TOKEN")
    if not (repo and token):
        log.info("termos novos (sem GitHub para abrir PR): %s", termos)
        return False
    url = abrir_pr_glossario(termos, repo, token, agora.strftime("%Y-%m-%d-%H%M"))
    if url:
        discord.enviar("logs", [{"title": f"📚 {len(termos)} termo(s) novo(s) para aprovar", "url": url,
                                 "description": f"Revise e aprove (Merge) aqui: {url}", "color": COR["lembrete"]}])
    return True


def rodar(meia_hora: bool) -> None:
    if not os.environ.get("GEMINI_API_KEY"):
        log.warning("GEMINI_API_KEY ainda não configurada; nada a fazer até as chaves serem coladas.")
        return
    estado = _estado()
    discord = _discord()
    bot = _montar_bot(estado, discord)
    fontes = fontes_para_checar(bot.agora, meia_hora)
    log.info("checando: %s", fontes or "(nenhuma fonte nesta meia hora; só lembretes)")
    bot.rodar(fontes)
    try:
        if _pr_termos(discord, bot.termos_novos, bot.agora):
            bot.confirmar_termos_propostos()
    except Exception as e:  # noqa: BLE001 - os termos serao sugeridos de novo no proximo patch
        bot.erros.append(f"não consegui abrir o PR do glossário: {e}")
    _avisar(discord, estado, bot)
    _salvar_estado(estado)


def testar_fonte(fontes: list[str], publicar: bool = False) -> None:
    """Processa de novo o post mais recente de cada fonte, na ordem dada e com o mesmo estado
    (ex.: sea e depois sa_atualizacao testa preview + comparacao). Nao mexe no estado salvo.
    Sem --publicar vai tudo para o #bot-logs; com --publicar vai para o canal de verdade."""
    discord = _discord(tudo_nos_logs=not publicar)
    web = Web()
    estado: dict = {"vistos": {}, "previews": []}
    for fonte in fontes:
        itens = ler_lista(FONTES[fonte].layout, web.texto(FONTES[fonte].url_lista) or "")
        alvo = next((i for i in itens if classificar(fonte, i.titulo) is not None), None)
        if alvo is None:
            sys.exit(f"não achei posts que o bot postaria em {fonte} (site em manutenção?)")
        log.info("testando %s com: %s", fonte, alvo.titulo)
        estado["vistos"][fonte] = [i.post_id for i in itens if i.post_id != alvo.post_id]
    bot = _montar_bot(estado, discord)
    bot.rodar(fontes)
    _avisar(discord, {}, bot)
    if bot.termos_novos:
        log.info("termos que seriam sugeridos: %s", bot.termos_novos)


def testar_vozes() -> None:
    discord = _discord()
    gemini = _gemini()
    texto = ("Olá, aventureiros! Este é um teste de voz do bot de patches do Black Desert. "
             "O update desta semana traz a expansão de dificuldade do Abismo dos Imortais, "
             "melhorias para a Caçadora e um evento novo que termina na quarta-feira.")
    for nome, voz in VOZES.items():
        arquivo, dados = Audio(voz, gemini)(texto)
        discord.enviar("logs", [{"title": f"🔊 Teste de voz: {nome}",
                                 "description": f"Para usar esta voz, crie a variável `TTS_VOZ` = `{voz}`.",
                                 "color": COR["lembrete"]}], anexo=(arquivo, dados))


def glossario_inicial(semanas: int) -> None:
    """Compara os ultimos patches SA x SEA x KR e abre um PR com os termos encontrados."""
    web = Web()
    gemini = _gemini()
    discord = _discord()
    glossario = Glossario.carregar(ARQ_GLOSSARIO)
    sa = [i for i in ler_lista("sa", web.texto(FONTES["sa_atualizacao"].url_lista) or "")
          if classificar("sa_atualizacao", i.titulo) == Tipo.PATCH_SA][:semanas]
    sea = [i for i in ler_lista("pa", web.texto(FONTES["sea"].url_lista) or "")
           if classificar("sea", i.titulo) == Tipo.PREVIEW_SEA]
    kr = [i for i in ler_lista("sa", web.texto(URL_LISTA_KR) or "") if e_patch_kr(i.titulo)]

    def detalhe(layout, item):
        d = ler_detalhe(layout, web.texto(item.url) or "")
        return d, html_para_texto(d.corpo_html)

    sea_det = [detalhe("pa", i) for i in sea[: semanas + 2]]
    kr_det = [detalhe("sa", i) for i in kr[: semanas + 4]]
    todos: list[dict] = []
    # 1) classes: paginas oficiais das tres regioes, pareadas pelo id (sem IA)
    classes = {lingua: ler_classes(web.texto(url) or "") for lingua, url in URL_CLASSES.items()}
    if all(classes.values()):
        for cid, pt in classes["pt"].items():
            todos.append({"ko": classes["ko"].get(cid, ""), "en": classes["en"].get(cid, ""), "pt": pt,
                          "tipo": "classe", "evidencia": "páginas oficiais de classes (KR/NA/SA)"})
    else:
        log.warning("páginas de classes indisponíveis (manutenção?); classes ficam para a próxima")
    # 2) demais termos: mesmo patch em SA x SEA x KR, alinhado pela IA
    for item in sa:
        d_sa, t_sa = detalhe("sa", item)
        if not d_sa.publicado:
            continue

        def perto(lista, dias):
            # o maior post publicado ate N dias antes do SA (o patch completo, nao um hotfix)
            textos = [t for d, t in lista if d.publicado and timedelta(0) <= d_sa.publicado - d.publicado
                      <= timedelta(days=dias)]
            return max(textos, key=len, default="")

        t_sea, t_kr = perto(sea_det, 2), perto(kr_det, 4)
        if not t_sea:
            log.warning("sem SEA para %s", item.titulo)
            continue
        log.info("comparando %s", item.titulo)
        r = gemini.json(prompts.aprender_termos(t_sa, t_sea, t_kr, glossario.relevantes(t_sa)), prompts.SCHEMA_TERMOS, patch=True)
        for t in r.get("termos", []):
            t["evidencia"] = f"{item.titulo}: {t.get('evidencia', '')}"[:160]
        todos += r.get("termos", [])
    novos = glossario.novos(todos)
    log.info("%d termos novos", len(novos))
    _pr_termos(discord, novos, agora_utc())


def testar_webhooks() -> None:
    """Confere cada webhook sem postar nada nos canais publicos; o relatorio vai para o #bot-logs."""
    import httpx

    linhas = []
    for c in ("patch", "eventos", "loja"):
        for origem in ("", "_GUILD"):
            nome = f"DISCORD_WEBHOOK_{c.upper()}{origem}"
            for url in _webhooks(nome):
                try:
                    r = httpx.get(url, timeout=20)
                    info = r.json() if r.status_code == 200 else {}
                    linhas.append(f"{'✅' if info else '❌'} `{nome}`: webhook **{info.get('name', '?')}** "
                                  f"(canal <#{info.get('channel_id', '?')}>, servidor {info.get('guild_id', '?')})"
                                  if info else f"❌ `{nome}`: HTTP {r.status_code}")
                except httpx.HTTPError as e:
                    linhas.append(f"❌ `{nome}`: {e}")
    texto = "\n".join(linhas) or "nenhum webhook configurado"
    log.info("\n%s", texto)
    _discord().enviar("logs", [{"title": "🔌 Teste dos webhooks", "description": texto, "color": COR["lembrete"]}])


def testar_modelos() -> None:
    """Lista os modelos que a chave enxerga e testa um pedido curto em cada um que nao e Flash.
    O relatorio vai para o #bot-logs; nao posta nada nos canais publicos."""
    import httpx

    from .ia import API

    gemini = _gemini()
    r = httpx.get(API, params={"pageSize": 1000}, headers={"x-goog-api-key": gemini.chave}, timeout=30)
    r.raise_for_status()
    import re

    info = {m["name"].removeprefix("models/"): m for m in r.json().get("models", [])
            if "generateContent" in m.get("supportedGenerationMethods", [])}
    nomes = sorted(info)
    log.info("todos os modelos: %s", ", ".join(nomes))
    linhas = []
    for nome in nomes:
        if "flash" in nome or any(x in nome for x in ("tts", "image", "embedding", "gemma", "audio", "live")):
            continue
        resp = httpx.post(f"{API}/{nome}:generateContent", headers={"x-goog-api-key": gemini.chave}, timeout=120,
                          json={"contents": [{"role": "user", "parts": [{"text": "Responda ok."}]}]})
        if resp.status_code == 200:
            m = info[nome]
            linhas.append(f"✅ `{nome}`: {m.get('displayName', '')} — {(m.get('description') or '')[:120]}")
        else:
            limite = re.search(r"limit: (\d+)", resp.text)
            linhas.append(f"❌ `{nome}`: HTTP {resp.status_code}" + (f" (cota grátis: {limite.group(1)})" if limite else ""))
    texto = ("**Modelos não-Flash:**\n" + ("\n".join(linhas) or "nenhum") +
             f"\n\n**Todos ({len(nomes)}):** " + ", ".join(f"`{n}`" for n in nomes))[:3990]
    log.info("\n%s", texto)
    _discord().enviar("logs", [{"title": "🧠 Teste dos modelos do Gemini", "description": texto,
                                "color": COR["lembrete"]}])


def mensagem() -> None:
    """Mensagem manual do dono. Le tudo de variaveis de ambiente (nada passa pelo shell)."""
    canal = os.environ.get("MSG_CANAL", "")
    texto = os.environ.get("MSG_TEXTO", "")
    if canal not in ("patch", "eventos", "loja", "logs") or not texto.strip():
        sys.exit("canal inválido ou texto vazio")
    embeds = embeds_manual(os.environ.get("MSG_TITULO", ""), texto, os.environ.get("MSG_IMAGEM", ""))
    _discord().enviar(canal, embeds)
    log.info("mensagem enviada para %s", canal)


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    p = argparse.ArgumentParser(prog="bdo_bot")
    sub = p.add_subparsers(dest="comando", required=True)
    r = sub.add_parser("rodar")
    r.add_argument("--meia-hora", action="store_true")
    t = sub.add_parser("testar-fonte")
    t.add_argument("fonte", nargs="+", choices=list(FONTES))
    t.add_argument("--publicar", action="store_true")
    sub.add_parser("testar-vozes")
    sub.add_parser("mensagem")
    sub.add_parser("testar-webhooks")
    sub.add_parser("testar-modelos")
    g = sub.add_parser("glossario-inicial")
    g.add_argument("semanas", type=int, nargs="?", default=4)
    a = p.parse_args(argv)
    if a.comando == "rodar":
        rodar(a.meia_hora)
    elif a.comando == "testar-fonte":
        testar_fonte(a.fonte, a.publicar)
    elif a.comando == "testar-vozes":
        testar_vozes()
    elif a.comando == "testar-webhooks":
        testar_webhooks()
    elif a.comando == "testar-modelos":
        testar_modelos()
    elif a.comando == "mensagem":
        mensagem()
    else:
        glossario_inicial(a.semanas)


if __name__ == "__main__":
    main()
