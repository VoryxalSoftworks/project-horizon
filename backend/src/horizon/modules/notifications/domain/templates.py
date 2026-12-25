"""The mail of each kind of notice, in Portuguese and English. Plain text: nothing in it is markup."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from horizon.modules.notifications.domain.notices import NoticeKind

MailLanguage = Literal["pt-BR", "en"]
DEFAULT_LANGUAGE: MailLanguage = "pt-BR"


@dataclass(frozen=True, slots=True)
class Template:
    subject: str
    body: str  # with {scope} and {link}


TEMPLATES: dict[NoticeKind, dict[MailLanguage, Template]] = {
    NoticeKind.RUN_COMPLETED: {
        "pt-BR": Template(
            "Sua previsão terminou",
            "Olá,\n\n"
            'A previsão do escopo "{scope}" terminou. Veja o resultado:\n\n'
            "{link}\n\n"
            "Você recebeu este e-mail porque iniciou ou agendou esta previsão no Horizon.\n",
        ),
        "en": Template(
            "Your forecast is ready",
            "Hello,\n\n"
            'The forecast of the scope "{scope}" has finished. See the result:\n\n'
            "{link}\n\n"
            "You received this e-mail because you started or scheduled this forecast in Horizon.\n",
        ),
    },
    NoticeKind.RUN_FAILED: {
        "pt-BR": Template(
            "Sua previsão falhou",
            "Olá,\n\n"
            'A previsão do escopo "{scope}" falhou e não tem resultado. Veja os detalhes:\n\n'
            "{link}\n\n"
            "Você recebeu este e-mail porque iniciou ou agendou esta previsão no Horizon.\n",
        ),
        "en": Template(
            "Your forecast failed",
            "Hello,\n\n"
            'The forecast of the scope "{scope}" failed and has no result. See the details:\n\n'
            "{link}\n\n"
            "You received this e-mail because you started or scheduled this forecast in Horizon.\n",
        ),
    },
}


def mail_language(chosen: str | None, invited: str | None) -> MailLanguage:
    """The language of a user's mail: the one they chose, else their invitation's, else Portuguese. Spanish, which the
    web app has and the mail does not, gets English."""
    language = chosen or invited
    if language is None:
        return DEFAULT_LANGUAGE
    return "pt-BR" if language == "pt-BR" else "en"
