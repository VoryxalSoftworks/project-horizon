"""The mail of each kind of notice, in Portuguese and English. Plain text: nothing in it is markup."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Literal

from horizon.modules.notifications.domain.notices import OF_A_DAY, NoticeKind

MailLanguage = Literal["pt-BR", "en"]
DEFAULT_LANGUAGE: MailLanguage = "pt-BR"


@dataclass(frozen=True, slots=True)
class Template:
    subject: str
    body: str  # with {link} and, but for a comment and support access, {scope} (`shown`)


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
    # No run was made, and the mail does not say whose runs had the places.
    NoticeKind.SCHEDULE_MISSED: {
        "pt-BR": Template(
            "Sua previsão agendada não começou",
            "Olá,\n\n"
            'A previsão agendada do escopo "{scope}" não começou, porque o limite de previsões ao mesmo tempo da sua '
            "empresa estava ocupado até o horário seguinte do agendamento. O agendamento continua valendo. Veja as "
            "previsões:\n\n"
            "{link}\n\n"
            "Você recebeu este e-mail porque foi a última pessoa a salvar este agendamento no Horizon.\n",
        ),
        "en": Template(
            "Your scheduled forecast did not start",
            "Hello,\n\n"
            'The scheduled forecast of the scope "{scope}" did not start, because your company\'s limit of forecasts '
            "at the same time was taken until the schedule's next time. The schedule is still on. See the "
            "forecasts:\n\n"
            "{link}\n\n"
            "You received this e-mail because you were the last to save this schedule in Horizon.\n",
        ),
    },
    # Nothing of the comment: no text, product, number or name.
    NoticeKind.COMMENT_MENTION: {
        "pt-BR": Template(
            "Mencionaram você em um comentário",
            "Olá,\n\n"
            "Um colega mencionou você em um comentário sobre um plano. Entre no Horizon para ler:\n\n"
            "{link}\n\n"
            "Você escolhe quais avisos recebe por e-mail nas preferências do Horizon.\n",
        ),
        "en": Template(
            "You were mentioned in a comment",
            "Hello,\n\n"
            "A colleague mentioned you in a comment on a plan. Sign in to Horizon to read it:\n\n"
            "{link}\n\n"
            "You choose which notices you get by e-mail in Horizon's preferences.\n",
        ),
    },
    NoticeKind.COMMENT_REPLY: {
        "pt-BR": Template(
            "Novo comentário para você",
            "Olá,\n\n"
            "Um colega comentou em uma conversa ou em um ajuste seu, em um plano. Entre no Horizon para ler:\n\n"
            "{link}\n\n"
            "Você escolhe quais avisos recebe por e-mail nas preferências do Horizon.\n",
        ),
        "en": Template(
            "A new comment for you",
            "Hello,\n\n"
            "A colleague commented in a conversation or on an edit of yours, in a plan. Sign in to Horizon to read "
            "it:\n\n"
            "{link}\n\n"
            "You choose which notices you get by e-mail in Horizon's preferences.\n",
        ),
    },
    # Its scope is the last day. No provider, domain or application is named.
    NoticeKind.SSO_ENDING: {
        "pt-BR": Template(
            "O acesso da sua empresa ao Horizon precisa de atenção",
            "Olá,\n\n"
            "O certificado ou o segredo do cliente que liga o Horizon ao provedor de identidade da sua empresa vale "
            "até {scope}. Depois disso, as pessoas da empresa podem não conseguir entrar. Cadastre o novo antes "
            "desse dia:\n\n"
            "{link}\n\n"
            "Você recebeu este e-mail porque administra a sua empresa no Horizon.\n",
        ),
        "en": Template(
            "Your company's sign-in to Horizon needs attention",
            "Hello,\n\n"
            "The certificate or the client secret that connects Horizon to your company's identity provider is valid "
            "until {scope}. After that, the company's people may not be able to sign in. Enter the new one before that "
            "day:\n\n"
            "{link}\n\n"
            "You received this e-mail because you are an administrator of your company in Horizon.\n",
        ),
    },
    # Its scope is the last day too. The key is not named.
    NoticeKind.SCIM_KEY_ENDING: {
        "pt-BR": Template(
            "A chave do diretório da sua empresa no Horizon vai vencer",
            "Olá,\n\n"
            "A chave com que o diretório da sua empresa avisa o Horizon de quem entra e de quem sai vale até {scope}. "
            "Depois disso, quem sair da empresa continua com acesso ao Horizon. Crie outra chave e cadastre no "
            "diretório antes desse dia:\n\n"
            "{link}\n\n"
            "Você recebeu este e-mail porque administra a sua empresa no Horizon.\n",
        ),
        "en": Template(
            "The key of your company's directory in Horizon is about to end",
            "Hello,\n\n"
            "The key with which your company's directory tells Horizon who joins and who leaves is valid until "
            "{scope}. After that, whoever leaves the company keeps their access to Horizon. Make another key and set "
            "it in the directory before that day:\n\n"
            "{link}\n\n"
            "You received this e-mail because you are an administrator of your company in Horizon.\n",
        ),
    },
    # No reason, no person and no access: the screen has them, behind the sign-in.
    NoticeKind.SUPPORT_REQUESTED: {
        "pt-BR": Template(
            "O suporte do Horizon pede acesso aos dados da sua empresa",
            "Olá,\n\n"
            "A equipe do Horizon pediu para ver previsões, cargas de dados, planos, os números das previsões e dos "
            "planos, agendamentos, configurações e conexões da sua empresa, só para leitura e por no máximo 4 horas. "
            "Nada é mostrado antes que um administrador aprove. Veja o motivo e responda:\n\n"
            "{link}\n\n"
            "Você recebeu este e-mail porque administra a sua empresa no Horizon. Este aviso não pode ser desligado.\n",
        ),
        "en": Template(
            "Horizon support asks for access to your company's data",
            "Hello,\n\n"
            "The Horizon team asked to see your company's forecasts, data loads, plans, the numbers of forecasts and "
            "plans, schedules, settings and connections, read-only and for at most 4 hours. Nothing is shown before an "
            "administrator approves. See the reason and answer:\n\n"
            "{link}\n\n"
            "You received this e-mail because you are an administrator of your company in Horizon. This notice cannot "
            "be switched off.\n",
        ),
    },
    NoticeKind.SUPPORT_OPENED: {
        "pt-BR": Template(
            "O suporte do Horizon pode ver dados da sua empresa",
            "Olá,\n\n"
            "Um administrador da sua empresa aprovou o acesso da equipe do Horizon aos dados dela, só para leitura e "
            "por no máximo 4 horas. A tela mostra o que a aprovação cobre e o que foi consultado, e lá você pode "
            "encerrar o acesso:\n\n"
            "{link}\n\n"
            "Você recebeu este e-mail porque administra a sua empresa no Horizon. Este aviso não pode ser desligado.\n",
        ),
        "en": Template(
            "Horizon support can see data of your company",
            "Hello,\n\n"
            "An administrator of your company approved the Horizon team's access to its data, read-only and for at "
            "most 4 hours. The screen shows what the approval covers and what was looked at, and there you can end "
            "the access:\n\n"
            "{link}\n\n"
            "You received this e-mail because you are an administrator of your company in Horizon. This notice cannot "
            "be switched off.\n",
        ),
    },
    # No stage, task or name: the app has them, behind the sign-in.
    NoticeKind.DEADLINE_SOON: {
        "pt-BR": Template(
            "Um prazo seu termina em breve",
            "Olá,\n\n"
            'O prazo de um trabalho seu no ciclo de planejamento do escopo "{scope}" termina em até 24 horas. Entre no '
            "Horizon para concluir:\n\n"
            "{link}\n\n"
            "Você escolhe quais avisos recebe por e-mail nas preferências do Horizon.\n",
        ),
        "en": Template(
            "A deadline of yours is close",
            "Hello,\n\n"
            'The deadline of your work in the planning cycle of the scope "{scope}" is at most 24 hours away. Sign in '
            "to Horizon to finish it:\n\n"
            "{link}\n\n"
            "You choose which notices you get by e-mail in Horizon's preferences.\n",
        ),
    },
    NoticeKind.DEADLINE_PASSED: {
        "pt-BR": Template(
            "Um prazo seu terminou",
            "Olá,\n\n"
            'O prazo de um trabalho seu no ciclo de planejamento do escopo "{scope}" terminou, e o trabalho ainda está '
            "aberto. Entre no Horizon para concluir:\n\n"
            "{link}\n\n"
            "Você escolhe quais avisos recebe por e-mail nas preferências do Horizon.\n",
        ),
        "en": Template(
            "A deadline of yours has passed",
            "Hello,\n\n"
            'The deadline of your work in the planning cycle of the scope "{scope}" has passed, and the work is still '
            "open. Sign in to Horizon to finish it:\n\n"
            "{link}\n\n"
            "You choose which notices you get by e-mail in Horizon's preferences.\n",
        ),
    },
    # No item, no location and no number: the list has them, behind the sign-in.
    NoticeKind.URGENT_PURCHASES: {
        "pt-BR": Template(
            "Novas sugestões urgentes de compra",
            "Olá,\n\n"
            "O último cálculo de compras tem novas sugestões de itens abaixo do ponto de pedido. Veja a lista e "
            "decida:\n\n"
            "{link}\n\n"
            "Você recebeu este e-mail porque planeja os suprimentos da sua empresa no Horizon. Você escolhe quais "
            "avisos recebe por e-mail nas preferências do Horizon.\n",
        ),
        "en": Template(
            "New urgent purchase suggestions",
            "Hello,\n\n"
            "The last purchase calculation has new suggestions for items below their reorder point. See the list and "
            "decide:\n\n"
            "{link}\n\n"
            "You received this e-mail because you plan your company's supply in Horizon. You choose which notices you "
            "get by e-mail in Horizon's preferences.\n",
        ),
    },
}


def shown(kind: NoticeKind, scope: str, language: MailLanguage) -> str:
    """A notice's scope as the mail says it: the day, when it is one."""
    if kind not in OF_A_DAY:
        return scope
    day = date.fromisoformat(scope)
    return f"{day:%d/%m/%Y}" if language == "pt-BR" else f"{day:%B} {day.day}, {day.year}"


def mail_language(chosen: str | None, invited: str | None) -> MailLanguage:
    """The language of a user's mail: the one they chose, else their invitation's, else Portuguese. Spanish, which the
    web app has and the mail does not, gets English."""
    language = chosen or invited
    if language is None:
        return DEFAULT_LANGUAGE
    return "pt-BR" if language == "pt-BR" else "en"
