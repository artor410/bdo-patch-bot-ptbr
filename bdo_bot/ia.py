"""Cliente minimo da API do Gemini (plano gratuito), com troca automatica de modelo."""

from __future__ import annotations

import base64
import json
import logging
import time

import httpx

log = logging.getLogger(__name__)

API = "https://generativelanguage.googleapis.com/v1beta/models"

# Do melhor para o mais "barato" em cota. Trocavel pela variavel GEMINI_MODELOS (separados por virgula).
MODELOS_PADRAO = ["gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
# Patches tentam estes antes (melhor traducao); se estiverem ocupados, caem nos MODELOS_PADRAO.
# Trocavel pela variavel GEMINI_MODELOS_PATCH.
MODELOS_PATCH_PADRAO = ["gemini-4-hydrogen"]
TENTATIVAS_PATCH = 4  # esperas de 20s, 40s e 60s entre elas
MODELOS_TTS_PADRAO = ["gemini-3.8-flash-tts", "gemini-3.8-flash-lite-tts"]


class IAIndisponivel(RuntimeError):
    pass


class Gemini:
    def __init__(self, chave: str, modelos: list[str] | None = None, http: httpx.Client | None = None,
                 espera: float = 20.0, modelos_patch: list[str] | None = None):
        self.chave = chave
        self.modelos = modelos or MODELOS_PADRAO
        self.modelos_patch = modelos_patch if modelos_patch is not None else []
        self.http = http or httpx.Client(timeout=300)
        self.espera = espera

    def _post(self, modelo: str, corpo: dict) -> dict:
        r = self.http.post(f"{API}/{modelo}:generateContent", json=corpo,
                           headers={"x-goog-api-key": self.chave})
        if r.status_code >= 400:
            raise httpx.HTTPStatusError(f"{modelo}: HTTP {r.status_code} {r.text[:300]}", request=r.request, response=r)
        return r.json()

    def _tentar(self, modelos: list[str], corpo: dict) -> dict:
        erros = []
        for modelo in modelos:
            # o modelo dos patches vive ocupado (503): insiste mais antes de cair no Flash
            tentativas = TENTATIVAS_PATCH if modelo in self.modelos_patch else 2
            for tentativa in range(tentativas):
                try:
                    return self._post(modelo, corpo)
                except (httpx.HTTPStatusError, httpx.TransportError) as e:
                    status = getattr(getattr(e, "response", None), "status_code", 0)
                    erros.append(str(e)[:200])
                    log.warning("Gemini %s falhou (%s)", modelo, str(e)[:200])
                    if status in (400, 401, 403, 404):
                        break  # pedido ou modelo invalido: tenta o proximo modelo
                    if tentativa < tentativas - 1 and self.espera:
                        time.sleep(self.espera * (tentativa + 1))
        raise IAIndisponivel("; ".join(erros) or "nenhum modelo configurado")

    def json(self, prompt: str, schema: dict, imagens: list[tuple[bytes, str]] | None = None,
             temperatura: float = 0.3, patch: bool = False) -> dict:
        partes: list[dict] = [{"text": prompt}]
        for dados, mime in imagens or []:
            partes.append({"inline_data": {"mime_type": mime, "data": base64.b64encode(dados).decode()}})
        corpo = {
            "contents": [{"role": "user", "parts": partes}],
            "generationConfig": {
                "responseMimeType": "application/json",
                "responseSchema": schema,
                "temperature": temperatura,
            },
        }
        modelos = [*self.modelos_patch, *self.modelos] if patch else self.modelos
        resposta = self._tentar(list(dict.fromkeys(modelos)), corpo)
        try:
            texto = "".join(p.get("text", "") for p in resposta["candidates"][0]["content"]["parts"])
            return json.loads(texto)
        except (KeyError, IndexError, json.JSONDecodeError) as e:
            raise IAIndisponivel(f"resposta inesperada do Gemini: {str(resposta)[:300]}") from e

    def fala(self, texto: str, voz: str, modelos: list[str] | None = None) -> bytes:
        """Texto -> audio PCM 16 bits 24 kHz mono (Gemini TTS). Devolve o WAV pronto."""
        corpo = {
            "contents": [{"parts": [{"text": texto}]}],
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voz}}},
            },
        }
        resposta = self._tentar(modelos or MODELOS_TTS_PADRAO, corpo)
        try:
            dados = resposta["candidates"][0]["content"]["parts"][0]["inlineData"]["data"]
        except (KeyError, IndexError) as e:
            raise IAIndisponivel("Gemini TTS nao devolveu audio") from e
        return pcm_para_wav(base64.b64decode(dados))


def pcm_para_wav(pcm: bytes, taxa: int = 24000) -> bytes:
    import struct

    cabecalho = b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVEfmt " + struct.pack(
        "<IHHIIHH", 16, 1, 1, taxa, taxa * 2, 2, 16) + b"data" + struct.pack("<I", len(pcm))
    return cabecalho + pcm
