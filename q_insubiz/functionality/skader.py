from __future__ import annotations

import logging
import re
from functools import wraps
from datetime import datetime
from typing import Any

from playwright.async_api import (
    APIRequestContext,
    Locator,
    Page,
    TimeoutError as PlaywrightTimeoutError,
)

from q_haderslev_vbo.playwright.playwright_run_recorder import (
    PlaywrightRunRecorder,
)
from q_insubiz.api.client import InsubizApiClient
from q_insubiz.models import (
    SendSkadeTilEasyResultat,
    SkadeStatus,
)
from q_insubiz.selectors import SkadeSelectors
from q_insubiz.utils import (
    normalize_columns,
    parse_excel_response,
)

logger = logging.getLogger(__name__)


class EasyValideringsFejl(RuntimeError):
    """En skade blev afvist af Insubiz' EASY-validering.

    Skaden er ikke sendt til EASY. Fejlen er en forretnings-/datafejl,
    ikke en fejl i browseren eller API-sessionen.
    """

    def __init__(self, *, skade_id: int, value: Any, text: str) -> None:
        self.skade_id = skade_id
        self.value = value
        self.text = text
        super().__init__(
            "EASY-valideringen afviste skaden. "
            f"Skade-id: {skade_id}. "
            f"Valideringskode: {value!r}. "
            f"Validering: {text!r}. "
            "SendIncidentToEasy blev ikke kaldt."
        )

TIMEOUT_MS = 15_000
UI_WAIT_MS = 1_500


async def _tag_fejlscreenshot(
    *,
    recorder: PlaywrightRunRecorder | None,
    page: Page | None,
    navn: str,
) -> None:
    """Tager et best-effort fejlscreenshot uden at skjule den oprindelige fejl."""
    if recorder is None or page is None or page.is_closed():
        return
    try:
        await recorder.screenshot(page, navn, always=True)
    except Exception as screenshot_error:  # noqa: BLE001
        logger.warning(
            "Fejlscreenshot kunne ikke gemmes. Navn: %s. Fejl: %s: %s.",
            navn,
            type(screenshot_error).__name__,
            screenshot_error,
        )


def _med_recorder_fejlscreenshot(navn: str):
    """Dekorerer en async UI-funktion med recorder-fejlscreenshot."""
    def decorator(function):
        @wraps(function)
        async def wrapper(*args, **kwargs):
            try:
                return await function(*args, **kwargs)
            except Exception:
                recorder = kwargs.get("recorder")
                page = kwargs.get("page")
                if page is None:
                    for value in (*args, *kwargs.values()):
                        if isinstance(value, Page):
                            page = value
                            break
                        if isinstance(value, Locator):
                            page = value.page
                            break
                await _tag_fejlscreenshot(
                    recorder=recorder,
                    page=page,
                    navn=navn,
                )
                raise
        return wrapper
    return decorator

UPDATE_INCIDENT_FIELDS_ENDPOINT = (
    "/IncidentHandling/UpdateIncidentFields"
)
EASY_NOTIFIER_CVR_FIELD = "easy.notifierCVRNumber"
HADERSLEV_KOMMUNE_CVR_NUMMER = "29189757"
MISSING_NOTIFIER_CVR_NUMBER = "MissingNotifierCVRNumber"

SKADER_LISTE_ENDPOINT = "/ImportExport/ExportIncidents"
GET_INCIDENT_BY_ID_ENDPOINT = "/IncidentHandling/GetIncidentById"
GET_DIRECTORY_ENDPOINT = "/IncidentHandling/getDirectory"
CREATE_COMMENT_ENDPOINT = "/IncidentHandling/CreateComment"
VALIDATE_INCIDENT_FOR_SEND_TO_EASY_ENDPOINT = (
    "/IncidentHandling/ValidateIncidentForSendToEasy"
)
SEND_INCIDENT_TO_EASY_ENDPOINT = "/IncidentHandling/SendIncidentToEasy"

EASY_STATUS_GODKENDT = "Godkendt hos EASY"
EASY_STATUS_AFSENDT_AFVENTER = "Afsendt til EASY, afventer"
EASY_STATUS_ALLEREDE_SENDT = frozenset(
    {
        " ".join(EASY_STATUS_GODKENDT.split()).casefold(),
        " ".join(EASY_STATUS_AFSENDT_AFVENTER.split()).casefold(),
    }
)

SKADER_LISTE_COLUMNS = [
    "Id",
    "IncidentNumberInternal",
    "IncidentType",
    "IncidentSubType",
    "IncidentStatus",
    "Created",
    "standardCase",
]


async def SKADER_LISTE(
    api_client: InsubizApiClient,
    *,
    customer_id: int | None = None,
    customer_segmentation_1: int = -1,
    customer_segmentation_2: int = -1,
    claim_group_id: int = 0,
    status_id: int = -2,
    created_year_from: int = 0,
    created_year_to: int = 2026,
    incident_year_from: int = 2025,
    incident_year_to: int = 2026,
    show_tree_data: bool = False,
    columns: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Henter skader som en liste af dictionaries."""
    _validate_list_parameters(
        customer_id=customer_id,
        customer_segmentation_1=customer_segmentation_1,
        customer_segmentation_2=customer_segmentation_2,
        claim_group_id=claim_group_id,
        status_id=status_id,
        created_year_from=created_year_from,
        created_year_to=created_year_to,
        incident_year_from=incident_year_from,
        incident_year_to=incident_year_to,
        show_tree_data=show_tree_data,
    )
    selected_columns = normalize_columns(
        columns=columns,
        default_columns=SKADER_LISTE_COLUMNS,
    )
    params: dict[str, str | int] = {
        "customerId": "null" if customer_id is None else customer_id,
        "customersegmentation1": customer_segmentation_1,
        "customersegmentation2": customer_segmentation_2,
        "claimGroupId": claim_group_id,
        "statusId": status_id,
        "createdYearFrom": created_year_from,
        "createdYearTo": created_year_to,
        "incidentYearFrom": incident_year_from,
        "incidentYearTo": incident_year_to,
        "showTreeData": str(show_tree_data).lower(),
    }
    try:
        content, content_type = await api_client.download(
            endpoint=SKADER_LISTE_ENDPOINT,
            method="POST",
            params=params,
            json_body=selected_columns,
        )
    except Exception as error:
        logger.exception("Skadelisten kunne ikke hentes fra Insubiz.")
        raise RuntimeError(
            "Skadelisten kunne ikke hentes fra Insubiz."
        ) from error

    rows = parse_excel_response(
        content=content,
        content_type=content_type,
        resource_name="skadeeksport",
    )
    logger.info("Skadelisten blev hentet. Antal rækker: %s.", len(rows))
    return rows


async def hent_skade_via_id(
    api_client: InsubizApiClient,
    skade_id: int | str,
) -> dict[str, Any]:
    """Henter en skade via det interne Insubiz-id."""
    normalized_skade_id = _normalize_skade_id(skade_id)
    try:
        response = await api_client.get(
            endpoint=GET_INCIDENT_BY_ID_ENDPOINT,
            params={"id": normalized_skade_id},
        )
    except Exception as error:
        logger.exception(
            "Skaden kunne ikke hentes. Skade-id: %s.",
            normalized_skade_id,
        )
        raise RuntimeError(
            f"Skaden kunne ikke hentes fra Insubiz. "
            f"Skade-id: {normalized_skade_id}."
        ) from error

    if not isinstance(response, dict):
        raise TypeError(
            "GetIncidentById returnerede et uventet format: "
            f"{type(response).__name__}."
        )
    if not response:
        raise RuntimeError(
            "GetIncidentById returnerede et tomt svar. "
            f"Skade-id: {normalized_skade_id}."
        )
    return response


async def hent_skadens_dokumenter(
    api_client: InsubizApiClient,
    skade_id: int | str,
    *,
    directory_id: int | str = 0,
) -> list[dict[str, Any]] | dict[str, Any]:
    """Henter dokumenter og mapper fra fanen Dokumenter på en skade."""
    if api_client is None:
        raise TypeError("api_client må ikke være None.")

    normalized_skade_id = _normalize_skade_id(skade_id)

    if directory_id is None:
        raise ValueError("directory_id må ikke være None.")
    if isinstance(directory_id, bool):
        raise TypeError(
            "directory_id skal være et heltal og må ikke være bool."
        )
    if isinstance(directory_id, str) and not directory_id.strip():
        raise ValueError("directory_id må ikke være blank.")

    try:
        normalized_directory_id = int(directory_id)
    except (TypeError, ValueError) as error:
        raise ValueError(
            "directory_id skal være et heltal eller tekst med et heltal."
        ) from error

    if normalized_directory_id < 0:
        raise ValueError("directory_id må ikke være negativ.")

    try:
        response = await api_client.get(
            endpoint=GET_DIRECTORY_ENDPOINT,
            params={
                "IncidentId": normalized_skade_id,
                "directoryId": normalized_directory_id,
            },
        )
    except Exception as error:
        logger.exception(
            "Dokumenterne kunne ikke hentes fra Insubiz. "
            "Skade-id: %s. Directory-id: %s.",
            normalized_skade_id,
            normalized_directory_id,
        )
        raise RuntimeError(
            "Dokumenterne kunne ikke hentes fra Insubiz. "
            f"Skade-id: {normalized_skade_id}. "
            f"Directory-id: {normalized_directory_id}."
        ) from error

    if response is None:
        raise RuntimeError(
            "getDirectory returnerede intet svar. "
            f"Skade-id: {normalized_skade_id}. "
            f"Directory-id: {normalized_directory_id}."
        )

    if not isinstance(response, (list, dict)):
        raise TypeError(
            "getDirectory returnerede et uventet format. "
            "Forventede en liste eller dictionary, men modtog "
            f"{type(response).__name__}."
        )

    logger.info(
        "Dokumentmappen blev hentet fra Insubiz. "
        "Skade-id: %s. Directory-id: %s. Svartype: %s.",
        normalized_skade_id,
        normalized_directory_id,
        type(response).__name__,
    )

    return response


# Start: opret_kommentar_paa_skade
async def opret_kommentar_paa_skade(
    request_context: APIRequestContext,
    skade_id: int | str,
    *,
    titel: str,
    kommentartekst: str,
) -> dict[str, Any]:
    """Opret en kommentar med titel og tekst på en Insubiz-skade.

    request_context skal allerede være autentificeret.
    Almindelig tekst omdannes til sikker HTML, fordi det viste
    CreateComment-request bruger isHtml=true.

    Returnerer Insubiz' JSON-svar, herunder kommentarens id.
    """
    import html
    import json

    if request_context is None:
        raise TypeError("request_context må ikke være None.")

    normalized_skade_id = _normalize_skade_id(skade_id)
    normalized_titel = _normalize_required_text(
        name="titel",
        value=titel,
    )
    normalized_tekst = _normalize_required_text(
        name="kommentartekst",
        value=kommentartekst,
    )

    # Bevar linjeskift, men fortolk ikke brugerens tekst som HTML.
    html_tekst = "<p>" + html.escape(normalized_tekst).replace(
        "\n", "<br>"
    ) + "</p>"

    payload = {
        "title": normalized_titel,
        "body": html_tekst,
        "isHtml": True,
    }

    logger.info(
        "Opretter kommentar på skade-id %s.",
        normalized_skade_id,
    )

    try:
        response = await request_context.post(
            f"https://start.insubiz.dk{CREATE_COMMENT_ENDPOINT}",
            params={"IncidentId": normalized_skade_id},
            data=json.dumps(payload, ensure_ascii=False),
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            timeout=30_000,
        )
    except Exception as error:
        logger.exception(
            "CreateComment-kaldet fejlede. Skade-id: %s.",
            normalized_skade_id,
        )
        raise RuntimeError(
            "Kommentaren kunne ikke oprettes. "
            f"Skade-id: {normalized_skade_id}."
        ) from error

    if not response.ok:
        raise RuntimeError(
            "CreateComment returnerede en HTTP-fejl. "
            f"Skade-id: {normalized_skade_id}. "
            f"HTTP-status: {response.status}."
        )

    try:
        kommentar = await response.json()
    except Exception as error:
        raise RuntimeError(
            "CreateComment returnerede ikke gyldig JSON. "
            f"Skade-id: {normalized_skade_id}."
        ) from error

    if not isinstance(kommentar, dict):
        raise TypeError(
            "CreateComment returnerede ikke et JSON-objekt. "
            f"Skade-id: {normalized_skade_id}."
        )

    skade = kommentar.get("ibObject")
    if (
        not isinstance(skade, dict)
        or skade.get("id") != normalized_skade_id
    ):
        raise RuntimeError(
            "CreateComment-svaret matcher ikke det ønskede skade-id. "
            f"Skade-id: {normalized_skade_id}."
        )

    kommentar_id = kommentar.get("id")
    if (
        isinstance(kommentar_id, bool)
        or not isinstance(kommentar_id, int)
        or kommentar_id <= 0
    ):
        raise RuntimeError(
            "CreateComment-svaret mangler et gyldigt kommentar-id. "
            f"Skade-id: {normalized_skade_id}."
        )

    if kommentar.get("title") != normalized_titel:
        raise RuntimeError(
            "Kommentaren blev oprettet, men svarets titel matcher ikke. "
            f"Kommentar-id: {kommentar_id}."
        )

    svar_body = kommentar.get("body")
    if not isinstance(svar_body, str) or not svar_body.strip():
        raise RuntimeError(
            "Kommentaren blev oprettet, men svaret mangler tekst. "
            f"Kommentar-id: {kommentar_id}."
        )

    logger.info(
        "Kommentar %s oprettet på skade-id %s med titel og tekst.",
        kommentar_id,
        normalized_skade_id,
    )
    return kommentar
# Slut: opret_kommentar_paa_skade

async def opdater_skade_status(
    api_client: InsubizApiClient,
    *,
    skade_id: int | str,
    last_editing: str,
    status: SkadeStatus | int,
) -> Any:
    """Opdaterer skadestatus med en kendt lastEditing."""
    normalized_skade_id = _normalize_skade_id(skade_id)
    normalized_last_editing = _normalize_last_editing(
        last_editing=last_editing
    )
    normalized_status = _normalize_skade_status(status=status)
    payload = {
        "recordId": normalized_skade_id,
        "lastEditing": normalized_last_editing,
        "Fields": [{"name": "status.id", "value": int(normalized_status)}],
    }
    try:
        return await api_client.post(
            endpoint=UPDATE_INCIDENT_FIELDS_ENDPOINT,
            json_body=payload,
        )
    except Exception as error:
        logger.exception(
            "Skadestatus kunne ikke opdateres. Skade-id: %s. Status-id: %s.",
            normalized_skade_id,
            int(normalized_status),
        )
        raise RuntimeError(
            "Skadestatus kunne ikke opdateres. "
            f"Skade-id: {normalized_skade_id}."
        ) from error


async def opdater_skade_status_fra_seneste_data(
    api_client: InsubizApiClient,
    *,
    skade_id: int | str,
    status: SkadeStatus | int,
) -> Any:
    """Henter seneste lastEditing og opdaterer status."""
    skade = await hent_skade_via_id(
        api_client=api_client,
        skade_id=skade_id,
    )
    last_editing = skade.get("lastEditing")
    if not isinstance(last_editing, str) or not last_editing.strip():
        raise RuntimeError("Skadesvaret mangler en gyldig lastEditing.")
    return await opdater_skade_status(
        api_client=api_client,
        skade_id=skade_id,
        last_editing=last_editing,
        status=status,
    )

def _er_manglende_anmelder_cvr_response(
    *,
    response: dict[str, Any],
) -> bool:
    """Returnerer True ved EASY-fejlen MissingNotifierCVRNumber."""
    if not isinstance(response, dict):
        return False
    text_value = str(
        response.get("text")
        or response.get("message")
        or response.get("error")
        or ""
    ).strip()
    return text_value.casefold() == MISSING_NOTIFIER_CVR_NUMBER.casefold()


async def opdater_easy_anmelder_cvr_nummer(
    *,
    api_client: InsubizApiClient,
    skade_id: int | str,
    cvr_nummer: str = HADERSLEV_KOMMUNE_CVR_NUMMER,
) -> dict[str, Any]:
    """Indsætter anmelders CVR-nummer på en skade.

    Funktionen:

    1. Henter skaden for at få seneste lastEditing.
    2. Opdaterer feltet easy.notifierCVRNumber.
    3. Henter skaden igen som efterkontrol.
    4. Kalder EASY-valideringen igen.

    Funktionen sender ikke skaden til EASY. Den returnerer resultatet
    fra den efterfølgende EASY-validering, så den kaldende funktion
    først kan forsøge afsendelsen igen, når opdateringen er accepteret.

    Returnerer:
        Dictionaryen fra ValidateIncidentForSendToEasy.
    """
    if api_client is None:
        raise TypeError(
            "api_client må ikke være None."
        )

    normalized_skade_id = _normalize_skade_id(
        skade_id
    )

    if not isinstance(cvr_nummer, str):
        raise TypeError(
            "cvr_nummer skal være en tekstværdi. "
            f"Modtog: {type(cvr_nummer).__name__}."
        )

    normalized_cvr_nummer = "".join(
        character
        for character in cvr_nummer.strip()
        if character.isdigit()
    )

    if len(normalized_cvr_nummer) != 8:
        raise ValueError(
            "cvr_nummer skal indeholde præcis 8 cifre. "
            f"Modtog en værdi med "
            f"{len(normalized_cvr_nummer)} cifre."
        )

    # Hent altid skaden umiddelbart før opdateringen.
    # lastEditing fungerer som versionskontrol i Insubiz.
    incident_foer = await hent_skade_via_id(
        api_client=api_client,
        skade_id=normalized_skade_id,
    )

    last_editing_foer = incident_foer.get(
        "lastEditing"
    )

    if (
        not isinstance(last_editing_foer, str)
        or not last_editing_foer.strip()
    ):
        raise RuntimeError(
            "Skadesvaret mangler en gyldig lastEditing. "
            "CVR-nummeret bliver derfor ikke opdateret. "
            f"Skade-id: {normalized_skade_id}."
        )

    normalized_last_editing = (
        last_editing_foer.strip()
    )

    payload = {
        "recordId": normalized_skade_id,
        "lastEditing": normalized_last_editing,
        "Fields": [
            {
                "name": EASY_NOTIFIER_CVR_FIELD,
                "value": normalized_cvr_nummer,
                "IsDynamic": False,
            }
        ],
    }

    logger.warning(
        "EASY-valideringen mangler anmelders CVR-nummer. "
        "Opdaterer feltet i Insubiz. "
        "Skade-id: %s. Felt: %s. CVR fundet: %s.",
        normalized_skade_id,
        EASY_NOTIFIER_CVR_FIELD,
        bool(normalized_cvr_nummer),
    )

    try:
        update_response = await api_client.post(
            endpoint=UPDATE_INCIDENT_FIELDS_ENDPOINT,
            json_body=payload,
        )

    except Exception as error:
        logger.exception(
            "Anmelders CVR-nummer kunne ikke opdateres "
            "i Insubiz. Skade-id: %s.",
            normalized_skade_id,
        )

        raise RuntimeError(
            "Anmelders CVR-nummer kunne ikke opdateres "
            "i Insubiz. "
            f"Skade-id: {normalized_skade_id}. "
            f"Felt: {EASY_NOTIFIER_CVR_FIELD}. "
            "Underliggende fejl: "
            f"{type(error).__name__}: {error}"
        ) from error

    logger.info(
        "UpdateIncidentFields blev gennemført. "
        "Skade-id: %s. Response: %r.",
        normalized_skade_id,
        update_response,
    )

    # Hent skaden igen. Det kontrollerer, at serveren fortsat
    # kan levere skaden, og at versionsstemplet er blevet ændret.
    incident_efter = await hent_skade_via_id(
        api_client=api_client,
        skade_id=normalized_skade_id,
    )

    last_editing_efter = incident_efter.get(
        "lastEditing"
    )

    if (
        not isinstance(last_editing_efter, str)
        or not last_editing_efter.strip()
    ):
        raise RuntimeError(
            "Skaden blev hentet efter CVR-opdateringen, "
            "men skadesvaret mangler en gyldig lastEditing. "
            f"Skade-id: {normalized_skade_id}. "
            f"Update-response: {update_response!r}."
        )

    normalized_last_editing_efter = (
        last_editing_efter.strip()
    )

    if (
        normalized_last_editing_efter
        == normalized_last_editing
    ):
        raise RuntimeError(
            "UpdateIncidentFields returnerede uden transportfejl, "
            "men skadens lastEditing blev ikke ændret. "
            "CVR-opdateringen kan derfor ikke bekræftes. "
            f"Skade-id: {normalized_skade_id}. "
            f"lastEditing før: {normalized_last_editing!r}. "
            f"lastEditing efter: "
            f"{normalized_last_editing_efter!r}. "
            f"Update-response: {update_response!r}."
        )

    logger.info(
        "Anmelders CVR-opdatering blev bekræftet via "
        "ændret lastEditing. "
        "Skade-id: %s. "
        "lastEditing før: %s. "
        "lastEditing efter: %s.",
        normalized_skade_id,
        normalized_last_editing,
        normalized_last_editing_efter,
    )

    # Dette er den vigtigste forretningsmæssige efterkontrol.
    # Hvis MissingNotifierCVRNumber stadig returneres, rejser
    # valideringsfunktionen en fejl, og der sendes ikke til EASY.
    try:
        validation_response = (
            await valider_skade_foer_easy(
                api_client=api_client,
                skade_id=normalized_skade_id,
            )
        )

    except Exception as error:
        logger.exception(
            "CVR-nummeret blev opdateret, men skaden "
            "bestod ikke den efterfølgende EASY-validering. "
            "Skade-id: %s.",
            normalized_skade_id,
        )

        raise RuntimeError(
            "Anmelders CVR-nummer blev opdateret i Insubiz, "
            "men skaden bestod ikke den efterfølgende "
            "EASY-validering. "
            f"Skade-id: {normalized_skade_id}. "
            "Underliggende fejl: "
            f"{type(error).__name__}: {error}"
        ) from error

    if _er_manglende_anmelder_cvr_response(
        response=validation_response,
    ):
        raise RuntimeError(
            "Anmelders CVR-nummer blev opdateret, men "
            "EASY-valideringen returnerer stadig "
            f"{MISSING_NOTIFIER_CVR_NUMBER!r}. "
            f"Skade-id: {normalized_skade_id}. "
            f"Valideringsresponse: {validation_response!r}."
        )

    logger.info(
        "Anmelders CVR-nummer blev opdateret, og skaden "
        "bestod den efterfølgende EASY-validering. "
        "Skade-id: %s. Valideringsresponse: %r.",
        normalized_skade_id,
        validation_response,
    )

    return validation_response


async def send_skade_til_easy(
    api_client: InsubizApiClient,
    skade_id: int | str,
) -> SendSkadeTilEasyResultat:
    """Validerer skaden og sender den til EASY, hvis det er nødvendigt.

    Flowet følger Insubiz-brugerfladen:
    1. Hent skaden og kontrollér EASY-status.
    2. Kald ValidateIncidentForSendToEasy.
    3. Kald SendIncidentToEasy, hvis valideringen accepteres.
    4. Hent skaden igen og kontrollér EASY-status/reference.

    En serverfejl accepteres kun som gennemført afsendelse, hvis den
    efterfølgende kontrol viser en sendt EASY-status eller en reference.
    """
    normalized_skade_id = _normalize_skade_id(skade_id)
    incident_foer = await hent_skade_via_id(
        api_client=api_client,
        skade_id=normalized_skade_id,
    )
    easy_status_foer = _extract_easy_status_text(
        incident=incident_foer,
    )
    easy_reference_foer = _extract_easy_reference(
        incident=incident_foer,
    )
    logger.info(
        "Kontrollerer EASY-status før validering og afsendelse. "
        "Skade-id: %s. EASY-status: %r. "
        "EASY-reference fundet: %s.",
        normalized_skade_id,
        easy_status_foer,
        bool(easy_reference_foer),
    )
    if _er_allerede_sendt_til_easy(
        easy_status=easy_status_foer,
    ):
        return SendSkadeTilEasyResultat(
            skade_id=normalized_skade_id,
            easy_status_foer=easy_status_foer,
            easy_reference=easy_reference_foer,
            allerede_sendt=True,
            sendt_nu=False,
            besked=(
                "Skaden er allerede sendt til EASY. "
                f"Aktuel EASY-status: {easy_status_foer}."
            ),
            afsendelses_response=None,
        )

    validation_response = await valider_skade_foer_easy(
        api_client=api_client,
        skade_id=normalized_skade_id,
    )

    if _er_manglende_anmelder_cvr_response(
        response=validation_response,
    ):
        logger.warning(
            "EASY-valideringen returnerede %s. "
            "Indsætter Haderslev Kommunes CVR-nummer og "
            "validerer skaden igen. Skade-id: %s.",
            MISSING_NOTIFIER_CVR_NUMBER,
            normalized_skade_id,
        )
        validation_response = await opdater_easy_anmelder_cvr_nummer(
            api_client=api_client,
            skade_id=normalized_skade_id,
        )

    # CVR-reparationen kan have returneret en ny valideringsfejl.
    # Der må aldrig sendes, hvis valideringen fortsat afviser skaden.
    if _er_manglende_anmelder_cvr_response(response=validation_response):
        raise EasyValideringsFejl(
            skade_id=normalized_skade_id,
            value=validation_response.get("value"),
            text=str(validation_response.get("text") or MISSING_NOTIFIER_CVR_NUMBER),
        )
    _validate_easy_validation_response(
        response=validation_response,
        skade_id=normalized_skade_id,
    )

    logger.info(
        "EASY-valideringen blev accepteret. Skade-id: %s. Response: %r.",
        normalized_skade_id,
        validation_response,
    )
    try:
        response = await api_client.get(
            endpoint=SEND_INCIDENT_TO_EASY_ENDPOINT,
            params={"id": normalized_skade_id},
        )
    except Exception as send_error:  # noqa: BLE001
        return await _haandter_easy_sendefejl(
            api_client=api_client,
            skade_id=normalized_skade_id,
            easy_status_foer=easy_status_foer,
            easy_reference_foer=easy_reference_foer,
            validation_response=validation_response,
            send_error=send_error,
        )

    normalized_response = _normalize_send_response(response=response)
    _validate_send_response(
        response=normalized_response,
        skade_id=normalized_skade_id,
    )
    incident_efter = await hent_skade_via_id(
        api_client=api_client,
        skade_id=normalized_skade_id,
    )
    easy_status_efter = _extract_easy_status_text(
        incident=incident_efter,
    )
    easy_reference_efter = _extract_easy_reference(
        incident=incident_efter,
    )
    if not (
        _er_allerede_sendt_til_easy(easy_status=easy_status_efter)
        or bool(easy_reference_efter)
    ):
        raise RuntimeError(
            "SendIncidentToEasy returnerede uden fejl, men "
            "efterkontrollen viser ingen sendt status eller "
            "EASY-reference. "
            f"Skade-id: {normalized_skade_id}. "
            f"EASY-status før: {easy_status_foer!r}. "
            f"EASY-status efter: {easy_status_efter!r}. "
            f"EASY-reference efter: {easy_reference_efter!r}."
        )
    return SendSkadeTilEasyResultat(
        skade_id=normalized_skade_id,
        easy_status_foer=easy_status_foer,
        easy_reference=(easy_reference_efter or easy_reference_foer),
        allerede_sendt=False,
        sendt_nu=True,
        besked=(
            "SendIncidentToEasy blev gennemført. "
            f"EASY-status efter: {easy_status_efter!r}."
        ),
        afsendelses_response=normalized_response,
    )


async def valider_skade_foer_easy(
    api_client: InsubizApiClient,
    skade_id: int | str,
) -> dict[str, Any]:
    """Kalder Insubiz-valideringen før EASY-afsendelse."""
    normalized_skade_id = _normalize_skade_id(skade_id)
    try:
        response = await api_client.get(
            endpoint=VALIDATE_INCIDENT_FOR_SEND_TO_EASY_ENDPOINT,
            params={"id": normalized_skade_id},
        )
    except Exception as error:
        logger.exception(
            "EASY-valideringen fejlede. Skade-id: %s.",
            normalized_skade_id,
        )
        raise RuntimeError(
            "Skaden kunne ikke valideres før EASY-afsendelse. "
            f"Skade-id: {normalized_skade_id}. "
            f"Underliggende fejl: {type(error).__name__}: {error}"
        ) from error

    normalized_response = _normalize_easy_validation_response(
        response=response,
    )
    _validate_easy_validation_response(
        response=normalized_response,
        skade_id=normalized_skade_id,
    )
    return normalized_response


async def _haandter_easy_sendefejl(
    *,
    api_client: InsubizApiClient,
    skade_id: int,
    easy_status_foer: str,
    easy_reference_foer: str,
    validation_response: dict[str, Any],
    send_error: Exception,
) -> SendSkadeTilEasyResultat:
    """Efterkontrollerer skaden efter et mislykket EASY-sendekald."""
    logger.exception(
        "Afsendelse til EASY fejlede. Efterkontrollerer skaden. "
        "Skade-id: %s. EASY-status før: %r.",
        skade_id,
        easy_status_foer,
        exc_info=send_error,
    )
    try:
        incident_efter = await hent_skade_via_id(
            api_client=api_client,
            skade_id=skade_id,
        )
    except Exception as kontrol_error:  # noqa: BLE001
        raise RuntimeError(
            "Skaden kunne ikke sendes til EASY, og efterkontrollen "
            "kunne ikke hente skaden. "
            f"Skade-id: {skade_id}. "
            f"Valideringsresponse: {validation_response!r}. "
            f"Sendefejl: {type(send_error).__name__}: {send_error}. "
            "Efterkontrolfejl: "
            f"{type(kontrol_error).__name__}: {kontrol_error}"
        ) from send_error

    easy_status_efter = _extract_easy_status_text(
        incident=incident_efter,
    )
    easy_reference_efter = _extract_easy_reference(
        incident=incident_efter,
    )
    logger.info(
        "EASY-efterkontrol udført. Skade-id: %s. "
        "EASY-status før: %r. EASY-status efter: %r. "
        "EASY-reference efter fundet: %s.",
        skade_id,
        easy_status_foer,
        easy_status_efter,
        bool(easy_reference_efter),
    )
    if _er_allerede_sendt_til_easy(
        easy_status=easy_status_efter,
    ) or bool(easy_reference_efter):
        return SendSkadeTilEasyResultat(
            skade_id=skade_id,
            easy_status_foer=easy_status_foer,
            easy_reference=easy_reference_efter,
            allerede_sendt=False,
            sendt_nu=True,
            besked=(
                "Sendekaldet returnerede en fejl, men efterkontrollen "
                "viser, at skaden blev sendt til EASY. "
                f"EASY-status efter: {easy_status_efter!r}."
            ),
            afsendelses_response={
                "statusCode": None,
                "value": True,
                "text": (
                    "Efterkontrollen bekræftede EASY-afsendelsen "
                    "efter en serverfejl."
                ),
                "validationResponse": validation_response,
                "sendError": (
                    f"{type(send_error).__name__}: {send_error}"
                ),
            },
        )
    raise RuntimeError(
        "Skaden kunne ikke sendes til EASY, og efterkontrollen "
        "viser ingen sendt status eller EASY-reference. "
        f"Skade-id: {skade_id}. "
        f"EASY-status før: {easy_status_foer!r}. "
        f"EASY-status efter: {easy_status_efter!r}. "
        f"EASY-reference før: {easy_reference_foer!r}. "
        f"EASY-reference efter: {easy_reference_efter!r}. "
        f"Valideringsresponse: {validation_response!r}. "
        "Underliggende fejl: "
        f"{type(send_error).__name__}: {send_error}"
    ) from send_error


@_med_recorder_fejlscreenshot("fejl_klik_paa_skade")
async def klik_paa_skade(
    page: Page,
    *,
    recorder: PlaywrightRunRecorder | None = None,
) -> None:
    """Åbner Skade med kontrollerede fallbacks."""
    if page.is_closed():
        raise RuntimeError("Skade kunne ikke åbnes, fordi siden er lukket.")
    skade_link = (
        page.locator(SkadeSelectors.SKADE_MENU)
        .filter(has_text="Skade")
        .first
    )
    if await skade_link.count() == 0:
        skade_link = page.get_by_role(
            "link",
            name="Skade",
            exact=True,
        ).first
    await skade_link.wait_for(state="visible", timeout=TIMEOUT_MS)
    await skade_link.scroll_into_view_if_needed()
    try:
        await skade_link.click(timeout=5_000)
    except PlaywrightTimeoutError:
        await skade_link.click(force=True, timeout=5_000)
    await page.wait_for_timeout(UI_WAIT_MS)
    if "/incident/" not in page.url:
        await skade_link.evaluate("element => element.click()")
        await page.wait_for_timeout(UI_WAIT_MS)
    if "/incident/" not in page.url:
        href = await skade_link.get_attribute("href")
        await page.goto(
            f"https://start.insubiz.dk{href or '/incident/'}",
            wait_until="domcontentloaded",
            timeout=30_000,
        )
    await page.wait_for_url("**/incident/**", timeout=30_000)
    await page.wait_for_load_state("domcontentloaded")
    await page.wait_for_timeout(UI_WAIT_MS)




@_med_recorder_fejlscreenshot("fejl_opret_dokument_fra_skabelon")

async def opret_dokument_fra_skabelon(
    page: Page,
    *,
    recorder: PlaywrightRunRecorder | None = None,
) -> Locator:
    """Åbner og returnerer dokumentdialogen."""

    button = page.locator(
        SkadeSelectors.aabn_dokumentdialog
    ).first

    await button.wait_for(
        state="visible",
        timeout=TIMEOUT_MS,
    )

    if not await button.is_enabled():
        raise RuntimeError(
            "Knappen Opret dokument fra skabelon er ikke aktiveret."
        )

    await button.scroll_into_view_if_needed()
    await button.click()

    title = page.locator(
        SkadeSelectors.DOKUMENT_DIALOG_TITEL
    ).last

    await title.wait_for(
        state="visible",
        timeout=TIMEOUT_MS,
    )

    dialog = title.locator(
        "xpath=ancestor::*"
        "[contains(@class, 'v-overlay__content')]"
        "[1]"
    )

    await dialog.wait_for(
        state="visible",
        timeout=TIMEOUT_MS,
    )

    # Find dropdownen ud fra den aktuelle HTML.
    # Brug ikke det dynamiske Vuetify-id input-v-547.
    dropdown = dialog.locator(
        'input[role="combobox"][type="text"]'
    ).first

    await dropdown.wait_for(
        state="visible",
        timeout=TIMEOUT_MS,
    )

    logger.info(
        "Dialogen Opret dokument fra skabelon blev åbnet. "
        "Skabelon-dropdownen er synlig."
    )

    await page.wait_for_timeout(UI_WAIT_MS)

    return dialog

@_med_recorder_fejlscreenshot("fejl_vaelg_dokumentskabelon")
async def vaelg_dokumentskabelon(
    page: Page,
    dialog: Locator,
    skabelon_navn: str,
    *,
    recorder: PlaywrightRunRecorder | None = None,
) -> str:
    """Vælger og returnerer en dokumentskabelon."""
    normalized_name = _normalize_required_text(
        name="skabelon_navn",
        value=skabelon_navn,
    )

    # Find skabelonfeltet, ikke DOCX-formatfeltet.
    dropdown = dialog.locator(
        'input[role="combobox"][type="text"]:not([inputmode="none"])'
    )
    antal_dropdowns = await dropdown.count()
    if antal_dropdowns != 1:
        raise RuntimeError(
            "Skabelon-dropdownen kunne ikke findes entydigt. "
            f"Antal fundne dropdowns: {antal_dropdowns}."
        )
    await dropdown.wait_for(state="visible", timeout=TIMEOUT_MS)
    await dropdown.click()

    menu_id = await dropdown.get_attribute("aria-controls")
    if not menu_id:
        raise RuntimeError("Skabelon-dropdownen mangler aria-controls.")
    menu = page.locator(f'[id="{menu_id}"]')
    await menu.wait_for(state="visible", timeout=TIMEOUT_MS)

    valgmuligheder = menu.get_by_role("option").filter(
        has_text=normalized_name
    )
    antal_valg = await valgmuligheder.count()
    if antal_valg != 1:
        raise RuntimeError(
            f"Skabelonen {normalized_name!r} kunne ikke vælges entydigt. "
            f"Antal match: {antal_valg}."
        )
    await valgmuligheder.click()
    await menu.wait_for(state="hidden", timeout=TIMEOUT_MS)
    logger.info("Dokumentskabelonen blev valgt. Skabelon: %s.", normalized_name)
    return normalized_name


@_med_recorder_fejlscreenshot("fejl_vaelg_docx_format")
async def vaelg_docx_format(
    page: Page,
    dialog: Locator,
    *,
    recorder: PlaywrightRunRecorder | None = None,
) -> None:
    """Vælger og kontrollerer DOCX som dokumentformat.

    Funktionen ændrer kun dokumentformatet.
    Den vælger ikke dokumentskabelon og gemmer ikke dokumentet.

    Returnerer None, når DOCX er valgt og verificeret.
    """

    # --------------------------------------------------
    # FIND FILFORMAT-DROPDOWN
    # --------------------------------------------------

    format_felt = dialog.locator(
        'div.v-field__input:has(select option[value="docx"])'
    ).first

    await format_felt.wait_for(
        state="visible",
        timeout=TIMEOUT_MS,
    )

    dropdown = format_felt.locator(
        'input[role="combobox"][inputmode="none"]'
    ).first

    await dropdown.wait_for(
        state="visible",
        timeout=TIMEOUT_MS,
    )

    # --------------------------------------------------
    # KONTROLLER OM DOCX ALLEREDE ER VALGT
    # --------------------------------------------------

    valgt_format = format_felt.locator(
        ".v-select__selection"
    ).first

    await valgt_format.wait_for(
        state="visible",
        timeout=TIMEOUT_MS,
    )

    aktuelt_format = (
        await valgt_format.inner_text()
    ).strip()

    if aktuelt_format.casefold() == "docx":
        logger.info(
            "DOCX er allerede valgt som dokumentformat."
        )
        return

    # --------------------------------------------------
    # FIND MENUENS ID
    # --------------------------------------------------

    menu_id = await dropdown.get_attribute(
        "aria-controls"
    )

    if not menu_id:
        raise RuntimeError(
            "Filformat-dropdownen mangler aria-controls. "
            "DOCX-menuen kan ikke identificeres."
        )

# --------------------------------------------------
# ÅBN DROPDOWN
# --------------------------------------------------

    await format_felt.click()

    menu = page.locator(
        f'[id="{menu_id}"]'
    )

    await menu.wait_for(
        state="visible",
        timeout=TIMEOUT_MS,
    )

    # --------------------------------------------------
    # FIND DOCX I MENUEN
    # --------------------------------------------------

    docx_valg = menu.get_by_role(
        "option",
        name="DOCX",
        exact=True,
    )

    await docx_valg.wait_for(
        state="visible",
        timeout=TIMEOUT_MS,
    )

    # --------------------------------------------------
    # VÆLG DOCX
    # --------------------------------------------------

    await docx_valg.click()

    # --------------------------------------------------
    # KONTROLLER AT DOCX ER VALGT
    # --------------------------------------------------

    await page.wait_for_function(
        """element => {
            const text = element.textContent.trim().toUpperCase();
            return text === "DOCX";
        }""",
        arg=await valgt_format.element_handle(),
        timeout=TIMEOUT_MS,
    )

    logger.info(
        "Dokumentformatet blev ændret til DOCX og verificeret."
    )


@_med_recorder_fejlscreenshot("fejl_gem_dokument_fra_skabelon")
async def gem_dokument_fra_skabelon(
    page: Page,
    dialog: Locator,
    *,
    recorder: PlaywrightRunRecorder | None = None,
) -> None:
    """Gemmer dokumentet og venter på lukket dialog."""
    gem_knap = dialog.locator(SkadeSelectors.GEM_DOKUMENT_KNAP).first
    await gem_knap.wait_for(state="visible", timeout=TIMEOUT_MS)
    if not await gem_knap.is_enabled():
        raise RuntimeError("Knappen Gem er ikke aktiveret.")
    await gem_knap.click()
    await dialog.wait_for(state="hidden", timeout=30_000)
    await page.wait_for_timeout(UI_WAIT_MS)


@_med_recorder_fejlscreenshot("fejl_download_easy_rapport")
async def download_easy_rapport_og_gem_i_mappe(
    page: Page,
    *,
    recorder: PlaywrightRunRecorder | None = None,
) -> None:
    """Opretter Easy-rapport og gemmer den i mappen."""
    tre_prik_knapper = page.locator(
        SkadeSelectors.TRE_PRIK_MENU_KNAP
    )
    download_rapport: Locator | None = None
    for index in range(await tre_prik_knapper.count() - 1, -1, -1):
        button = tre_prik_knapper.nth(index)
        menu_id = await button.get_attribute("aria-controls")
        try:
            await button.scroll_into_view_if_needed()
            await button.evaluate("element => element.click()")
            await page.wait_for_timeout(UI_WAIT_MS)
            menu = (
                page.locator(f"#{menu_id}")
                if menu_id
                else page.locator(SkadeSelectors.AABEN_MENU)
                .filter(has_text="Download rapport")
                .last
            )
            await menu.wait_for(state="visible", timeout=3_000)
            candidate = menu.get_by_text(
                "Download rapport",
                exact=True,
            ).first
            if await candidate.count() and await candidate.is_visible():
                download_rapport = candidate
                break
        except PlaywrightTimeoutError as error:
            logger.debug(
                "Rapportmenuen kunne ikke anvendes for knap %s. "
                "Forsøger næste menu-knap.",
                index,
                exc_info=error,
            )
            continue

    if download_rapport is None:
        raise RuntimeError(
            "Menupunktet Download rapport blev ikke fundet."
        )
    await download_rapport.click()
    await page.wait_for_timeout(UI_WAIT_MS)
    dialog = (
        page.locator(SkadeSelectors.DOWNLOAD_RAPPORT_DIALOG)
        .filter(has_text="DOWNLOAD RAPPORT")
        .last
    )
    await dialog.wait_for(state="visible", timeout=TIMEOUT_MS)
    rapport_flise = dialog.locator(
        SkadeSelectors.EASY_RAPPORT_FLIS
    ).last
    await rapport_flise.wait_for(state="visible", timeout=TIMEOUT_MS)
    checkbox = rapport_flise.locator(
        SkadeSelectors.GEM_I_MAPPE_CHECKBOX
    ).first
    await checkbox.wait_for(state="attached", timeout=TIMEOUT_MS)
    if not await checkbox.is_checked():
        await rapport_flise.locator(
            SkadeSelectors.CHECKBOX_WRAPPER
        ).first.click(
            position={"x": 20, "y": 20},
            force=True,
        )
        await page.wait_for_function(
            "element => element.checked === true",
            arg=await checkbox.element_handle(),
            timeout=TIMEOUT_MS,
        )
    await page.wait_for_timeout(UI_WAIT_MS)
    await rapport_flise.click(
        position={"x": 220, "y": 35},
        force=True,
    )
    await page.wait_for_timeout(UI_WAIT_MS)


@_med_recorder_fejlscreenshot("fejl_send_digital_post")
async def send_digital_post(
    page: Page,
    *,
    cpr_nummer: str,
    dokumenttitel: str,
    forsendelsestype: str,
    hoveddokument_navn: str,
    bilag_navn: str,
    hoveddokument_id: int | None = None,
    bilag_id: int | None = None,
    hoveddokument_oprettet_af: str | None = None,
    bilag_oprettet_af: str | None = None,
    hoveddokument_oprettet: str | None = None,
    bilag_oprettet: str | None = None,
    test: bool = False,
    recorder: PlaywrightRunRecorder | None = None,
) -> dict[str, Any]:
    """Udfylder Digital Post, vedhæfter dokumenterne og sender.

    Når test er True, udfyldes og kontrolleres formularen,
    men Send-knappen bliver ikke klikket.

    Dokumentmetadata bruges til at skelne mellem flere dokumenter
    med samme titel.

    Args:
        page:
            Den aktive Playwright-side.

        cpr_nummer:
            Modtagerens CPR-nummer.

        dokumenttitel:
            Digital Post-forsendelsens titel.

        forsendelsestype:
            Forsendelsestypen i Digital Post-dialogen.

        hoveddokument_navn:
            Titlen på hoveddokumentet.

        bilag_navn:
            Titlen på bilaget.

        hoveddokument_id:
            Hoveddokumentets unikke Insubiz-id.

        bilag_id:
            Bilagets unikke Insubiz-id.

        hoveddokument_oprettet_af:
            Værdien fra hoveddokumentets createdBy.name.

        bilag_oprettet_af:
            Værdien fra bilagets createdBy.name.

        hoveddokument_oprettet:
            Hoveddokumentets created-tidspunkt fra Insubiz.

        bilag_oprettet:
            Bilagets created-tidspunkt fra Insubiz.

        test:
            Hvis True, klikkes der ikke på den afsluttende Send-knap.

        recorder:
            Valgfri recorder til fejlscreenshots.

    Returns:
        Et dictionary med de udfyldte værdier, de faktisk
        vedhæftede dokumentnavne og dokumentmetadata.
    """
    if not isinstance(test, bool):
        raise TypeError(
            "test skal være True eller False."
        )

    normalized_hoveddokument_id = (
        _normaliser_valgfrit_dokument_id(
            value=hoveddokument_id,
            field_name="hoveddokument_id",
        )
    )

    normalized_bilag_id = (
        _normaliser_valgfrit_dokument_id(
            value=bilag_id,
            field_name="bilag_id",
        )
    )

    normalized_hoveddokument_oprettet_af = (
        _normaliser_valgfri_dokumenttekst(
            value=hoveddokument_oprettet_af,
            field_name=(
                "hoveddokument_oprettet_af"
            ),
        )
    )

    normalized_bilag_oprettet_af = (
        _normaliser_valgfri_dokumenttekst(
            value=bilag_oprettet_af,
            field_name="bilag_oprettet_af",
        )
    )

    normalized_hoveddokument_oprettet = (
        _normaliser_valgfri_dokumenttekst(
            value=hoveddokument_oprettet,
            field_name=(
                "hoveddokument_oprettet"
            ),
        )
    )

    normalized_bilag_oprettet = (
        _normaliser_valgfri_dokumenttekst(
            value=bilag_oprettet,
            field_name="bilag_oprettet",
        )
    )

    values = {
        "cpr_nummer": _normalize_required_text(
            name="cpr_nummer",
            value=cpr_nummer,
        ),
        "dokumenttitel": _normalize_required_text(
            name="dokumenttitel",
            value=dokumenttitel,
        ),
        "forsendelsestype": (
            _normalize_required_text(
                name="forsendelsestype",
                value=forsendelsestype,
            )
        ),
        "hoveddokument": (
            _normalize_required_text(
                name="hoveddokument_navn",
                value=hoveddokument_navn,
            )
        ),
        "bilag": _normalize_required_text(
            name="bilag_navn",
            value=bilag_navn,
        ),
    }

    dialog = await _aabn_send_digital_post_dialog(
        page=page,
        recorder=recorder,
    )

    await _fill_and_verify(
        field=dialog.locator(
            SkadeSelectors.CPR_INPUT
        ).first,
        value=values["cpr_nummer"],
        field_name="CPR-nummer",
    )

    await _fill_and_verify(
        field=dialog.locator(
            SkadeSelectors.DOKUMENTTITEL_INPUT
        ).first,
        value=values["dokumenttitel"],
        field_name="dokumenttitel",
    )

    await _vaelg_forsendelsestype(
        page=page,
        dialog=dialog,
        forsendelsestype=(
            values["forsendelsestype"]
        ),
        recorder=recorder,
    )

    (
        hoved_rows,
        faktisk_hoveddokument,
    ) = await _aabn_og_vedhaeft_dokument(
        page=page,
        send_dialog=dialog,
        knap_selector=(
            SkadeSelectors.HOVEDDOKUMENT_KNAP
        ),
        dokument_navn=values["hoveddokument"],
        dokumenttype="hoveddokument",
        dokument_id=(
            normalized_hoveddokument_id
        ),
        oprettet_af=(
            normalized_hoveddokument_oprettet_af
        ),
        oprettet=(
            normalized_hoveddokument_oprettet
        ),
        recorder=recorder,
    )

    (
        bilag_rows,
        faktisk_bilag,
    ) = await _aabn_og_vedhaeft_dokument(
        page=page,
        send_dialog=dialog,
        knap_selector=SkadeSelectors.BILAG_KNAP,
        dokument_navn=values["bilag"],
        dokumenttype="bilag",
        dokument_id=normalized_bilag_id,
        oprettet_af=(
            normalized_bilag_oprettet_af
        ),
        oprettet=normalized_bilag_oprettet,
        recorder=recorder,
    )

    sendt = False

    if test:
        logger.info(
            "Digital Post er udfyldt i testtilstand. "
            "Send-knappen blev ikke klikket."
        )

    else:
        await _klik_send_digital_post(
            page=page,
            dialog=dialog,
            recorder=recorder,
        )

        sendt = True

    return {
        "dokumenttitel": (
            values["dokumenttitel"]
        ),
        "forsendelsestype": (
            values["forsendelsestype"]
        ),
        "hoveddokument": (
            values["hoveddokument"]
        ),
        "bilag": values["bilag"],
        "faktisk_hoveddokument": (
            faktisk_hoveddokument
        ),
        "faktisk_bilag": faktisk_bilag,
        "hoveddokumentvaelger_rækker": (
            hoved_rows
        ),
        "bilagsvaelger_rækker": (
            bilag_rows
        ),
        "hoveddokument_id": (
            normalized_hoveddokument_id
        ),
        "bilag_id": normalized_bilag_id,
        "hoveddokument_oprettet_af": (
            normalized_hoveddokument_oprettet_af
        ),
        "bilag_oprettet_af": (
            normalized_bilag_oprettet_af
        ),
        "hoveddokument_oprettet": (
            normalized_hoveddokument_oprettet
        ),
        "bilag_oprettet": (
            normalized_bilag_oprettet
        ),
        "test": test,
        "sendt": sendt,
    }


def _normaliser_valgfrit_dokument_id(
    *,
    value: int | None,
    field_name: str,
) -> int | None:
    """Validerer et valgfrit positivt dokument-id.

    Output:
        Returnerer det validerede heltal eller None.
    """
    if value is None:
        return None

    if isinstance(value, bool):
        raise TypeError(
            f"{field_name} må ikke være boolsk."
        )

    if not isinstance(value, int):
        raise TypeError(
            f"{field_name} skal være et heltal "
            "eller None. "
            f"Modtog: {type(value).__name__}."
        )

    if value <= 0:
        raise ValueError(
            f"{field_name} skal være større "
            "end 0. "
            f"Modtog: {value}."
        )

    return value


def _normaliser_valgfri_dokumenttekst(
    *,
    value: str | None,
    field_name: str,
) -> str | None:
    """Validerer valgfri dokumentmetadata som tekst.

    Output:
        Returnerer normaliseret tekst eller None.
    """
    if value is None:
        return None

    if not isinstance(value, str):
        raise TypeError(
            f"{field_name} skal være tekst "
            "eller None. "
            f"Modtog: {type(value).__name__}."
        )

    normalized_value = " ".join(
        value.strip().split()
    )

    if not normalized_value:
        raise ValueError(
            f"{field_name} må ikke være tom tekst."
        )

    return normalized_value

@_med_recorder_fejlscreenshot("fejl_aabn_send_digital_post_dialog")
async def _aabn_send_digital_post_dialog(
    *,
    page: Page,
    recorder: PlaywrightRunRecorder | None = None,
) -> Locator:
    button = page.locator(SkadeSelectors.SEND_DIGITAL_POST_KNAP).first
    await button.wait_for(state="visible", timeout=TIMEOUT_MS)
    await button.scroll_into_view_if_needed()
    try:
        await button.click(timeout=5_000)
    except PlaywrightTimeoutError:
        await button.click(force=True, timeout=5_000)
    title = page.locator(
        SkadeSelectors.SEND_DIGITAL_POST_TITEL
    ).last
    await title.wait_for(state="visible", timeout=TIMEOUT_MS)
    dialog = title.locator(
        "xpath=ancestor::*[contains(@class, 'v-overlay__content')][1]"
    )
    await dialog.wait_for(state="visible", timeout=TIMEOUT_MS)
    await page.wait_for_timeout(UI_WAIT_MS)
    return dialog


@_med_recorder_fejlscreenshot("fejl_vaelg_forsendelsestype")
async def _vaelg_forsendelsestype(
    *,
    page: Page,
    dialog: Locator,
    forsendelsestype: str,
    recorder: PlaywrightRunRecorder | None = None,
) -> None:
    """Åbner dokumenttype-dropdownen og vælger værdien."""
    wrapper = dialog.locator(
        SkadeSelectors.DOKUMENTTYPE_FIELD
    ).first
    input_field = dialog.locator(
        SkadeSelectors.DOKUMENTTYPE_INPUT
    ).first
    await wrapper.wait_for(state="visible", timeout=TIMEOUT_MS)
    await input_field.wait_for(state="visible", timeout=TIMEOUT_MS)
    menu_id = await input_field.get_attribute("aria-controls")
    await wrapper.click(force=True)
    await page.wait_for_timeout(UI_WAIT_MS)
    menu = (
        page.locator(f"#{menu_id}")
        if menu_id
        else page.locator(SkadeSelectors.DOKUMENTTYPE_MENU).last
    )
    await menu.wait_for(state="visible", timeout=TIMEOUT_MS)
    option = (
        menu.locator(SkadeSelectors.DOKUMENTTYPE_MENU_VALG)
        .filter(
            has_text=re.compile(
                rf"^\s*{re.escape(forsendelsestype)}\s*$",
                re.IGNORECASE,
            )
        )
        .first
    )
    await option.wait_for(state="visible", timeout=TIMEOUT_MS)
    await option.click()
    await page.wait_for_timeout(UI_WAIT_MS)
    selected_text = (await input_field.input_value()).strip()
    if selected_text.casefold() != forsendelsestype.casefold():
        raise RuntimeError(
            "Dokumenttypen blev ikke valgt korrekt. "
            f"Forventede: {forsendelsestype!r}. "
            f"Modtog: {selected_text!r}."
        )


@_med_recorder_fejlscreenshot("fejl_vedhaeft_dokument")
async def _aabn_og_vedhaeft_dokument(
    *,
    page: Page,
    send_dialog: Locator,
    knap_selector: str,
    dokument_navn: str,
    dokumenttype: str,
    dokument_id: int | None = None,
    oprettet_af: str | None = None,
    oprettet: str | None = None,
    recorder: PlaywrightRunRecorder | None = None,
) -> tuple[list[str], str]:
    """Vælger, vedhæfter og kontrollerer et dokument."""
    button = send_dialog.locator(
        knap_selector
    ).first

    await button.wait_for(
        state="visible",
        timeout=TIMEOUT_MS,
    )

    await button.scroll_into_view_if_needed()

    try:
        await button.click(
            timeout=5_000,
        )
    except PlaywrightTimeoutError:
        await button.click(
            force=True,
            timeout=5_000,
        )

    picker = page.locator(
        SkadeSelectors.DOKUMENTVAEGER
    ).last

    await picker.wait_for(
        state="visible",
        timeout=TIMEOUT_MS,
    )

    await page.wait_for_timeout(
        UI_WAIT_MS
    )

    rows = await hent_dokumentnavne(
        dokumentvaelger=picker,
    )

    faktisk_dokumentnavn = await marker_dokument(
        dokumentvaelger=picker,
        dokument_navn=dokument_navn,
        dokument_id=dokument_id,
        oprettet_af=oprettet_af,
        oprettet=oprettet,
    )

    picker_dialog = picker.locator(
        "xpath=ancestor::*"
        "[contains(@class, 'v-overlay__content')]"
        "[1]"
    )

    attach_button = picker_dialog.locator(
        SkadeSelectors.VEDHAEFT_KNAP
    ).first

    if await attach_button.count() == 0:
        attach_button = (
            picker_dialog.get_by_role(
                "button",
                name="Vedhæft",
                exact=True,
            ).first
        )

    await attach_button.wait_for(
        state="visible",
        timeout=TIMEOUT_MS,
    )

    await attach_button.scroll_into_view_if_needed()

    if not await attach_button.is_enabled():
        raise RuntimeError(
            f"Vedhæft for {dokumenttype} "
            "er ikke aktiveret."
        )

    try:
        await attach_button.click(
            timeout=3_000,
        )
    except PlaywrightTimeoutError:
        try:
            await attach_button.click(
                force=True,
                timeout=3_000,
            )
        except PlaywrightTimeoutError:
            await attach_button.evaluate(
                "element => element.click()"
            )

    try:
        await picker_dialog.wait_for(
            state="hidden",
            timeout=5_000,
        )
    except PlaywrightTimeoutError:
        if await attach_button.is_visible():
            await attach_button.evaluate(
                "element => element.click()"
            )

        await picker_dialog.wait_for(
            state="hidden",
            timeout=TIMEOUT_MS,
        )

    await page.locator(
        SkadeSelectors.SEND_DIGITAL_POST_TITEL
    ).last.wait_for(
        state="visible",
        timeout=TIMEOUT_MS,
    )

    await page.wait_for_timeout(
        UI_WAIT_MS
    )

    vedhaeftet_filnavn = (
        await _kontroller_vedhaeftet_chip(
            send_dialog=send_dialog,
            forventet_filnavn=(
                faktisk_dokumentnavn
            ),
        )
    )

    logger.info(
        "%s blev vedhæftet og bekræftet: %s.",
        dokumenttype.capitalize(),
        vedhaeftet_filnavn,
    )

    return rows, vedhaeftet_filnavn

async def _kontroller_vedhaeftet_chip(
    *,
    send_dialog: Locator,
    forventet_filnavn: str,
) -> str:
    """Kontrollerer filnavnet i den vedhæftede dokumentchip."""
    forventet_normaliseret = _normalize_document_name(
        forventet_filnavn,
        remove_extension=True,
    )
    chips = send_dialog.locator(
        SkadeSelectors.DOKUMENTCHIP_TEKST
    )
    await chips.first.wait_for(state="visible", timeout=TIMEOUT_MS)
    fundne_filnavne: list[str] = []
    for index in range(await chips.count()):
        chip_text = (await chips.nth(index).inner_text()).strip()
        if not chip_text:
            continue
        fundne_filnavne.append(chip_text)
        faktisk_normaliseret = _normalize_document_name(
            chip_text,
            remove_extension=True,
        )
        if faktisk_normaliseret == forventet_normaliseret:
            return chip_text
    raise RuntimeError(
        "Det korrekte dokument blev ikke vist som chip "
        "efter Vedhæft. "
        f"Forventede: {forventet_filnavn!r}. "
        f"Fundne chips: {fundne_filnavne!r}."
    )


@_med_recorder_fejlscreenshot("fejl_klik_send_digital_post")
async def _klik_send_digital_post(
    *,
    page: Page,
    dialog: Locator,
    recorder: PlaywrightRunRecorder | None = None,
) -> None:
    """Klikker på Send og venter på, at dialogen lukker."""
    send_button = dialog.locator(SkadeSelectors.SEND_KNAP).last
    if await send_button.count() == 0:
        send_button = dialog.get_by_role(
            "button",
            name="Send",
            exact=True,
        ).last
    await send_button.wait_for(state="visible", timeout=TIMEOUT_MS)
    await send_button.scroll_into_view_if_needed()
    if not await send_button.is_enabled():
        raise RuntimeError("Knappen Send er ikke aktiveret.")
    await send_button.click()
    await dialog.wait_for(state="hidden", timeout=30_000)
    await page.wait_for_timeout(UI_WAIT_MS)
    logger.info("Digital post blev sendt.")


async def hent_dokumentnavne(
    *,
    dokumentvaelger: Locator,
) -> list[str]:
    """Returnerer alle filnavne i dokumentvælgeren."""
    documents = dokumentvaelger.locator(
        SkadeSelectors.DOKUMENTNAVN
    )
    result: list[str] = []
    for index in range(await documents.count()):
        document = documents.nth(index)
        title = await document.get_attribute("title")
        text = (title or await document.inner_text()).strip()
        if text:
            result.append(text)
    return result


async def marker_dokument(
    *,
    dokumentvaelger: Locator,
    dokument_navn: str,
    dokument_id: int | None = None,
    oprettet_af: str | None = None,
    oprettet: str | None = None,
) -> str:
    """Finder og markerer ét entydigt dokument.

    Dokumentrækkerne filtreres i denne rækkefølge:

    1. Dokumenttitel.
    2. Dokument-id, hvis id'et findes i rækkens HTML.
    3. Oprettende bruger, hvis værdien er angivet.
    4. Oprettelsestidspunkt, hvis værdien er angivet.

    Funktionen vælger aldrig en tilfældig række. Hvis metadataene
    ikke kan reducere resultatet til præcis én række, stoppes der
    med en beskrivende fejl.
    """
    normalized_document_name = (
        _normalize_required_text(
            name="dokument_navn",
            value=dokument_navn,
        )
    )

    normalized_document_id = (
        _normaliser_valgfrit_dokument_id(
            value=dokument_id,
            field_name="dokument_id",
        )
    )

    normalized_oprettet_af = (
        _normaliser_valgfri_dokumenttekst(
            value=oprettet_af,
            field_name="oprettet_af",
        )
    )

    normalized_oprettet = (
        _normaliser_valgfri_dokumenttekst(
            value=oprettet,
            field_name="oprettet",
        )
    )

    documents = dokumentvaelger.locator(
        SkadeSelectors.DOKUMENTNAVN
    )

    await documents.first.wait_for(
        state="visible",
        timeout=TIMEOUT_MS,
    )

    kandidater: list[
        tuple[
            Locator,
            Locator,
            str,
            str,
            str,
        ]
    ] = []

    for index in range(
        await documents.count()
    ):
        document = documents.nth(index)

        if not await document.is_visible():
            continue

        title = await document.get_attribute(
            "title"
        )

        actual_name = (
            title
            or await document.inner_text()
        ).strip()

        if not actual_name:
            continue

        if not _dokumentnavn_matcher(
            faktisk_navn=actual_name,
            forventet_navn=(
                normalized_document_name
            ),
        ):
            continue

        row = document.locator(
            "xpath=ancestor::tr[1]"
        )

        await row.wait_for(
            state="visible",
            timeout=TIMEOUT_MS,
        )

        row_text = " ".join(
            (
                await row.inner_text()
            ).strip().split()
        )

        try:
            row_html = await row.evaluate(
                "element => element.outerHTML"
            )
        except Exception:
            row_html = ""

        kandidater.append(
            (
                document,
                row,
                actual_name,
                row_text,
                str(row_html),
            )
        )

    if not kandidater:
        tilgaengelige_dokumenter = (
            await hent_dokumentnavne(
                dokumentvaelger=dokumentvaelger,
            )
        )

        raise RuntimeError(
            f"Dokumentet "
            f"{normalized_document_name!r} "
            "blev ikke fundet. "
            "Tilgængelige dokumenter: "
            f"{tilgaengelige_dokumenter!r}."
        )

    oprindeligt_antal = len(
        kandidater
    )

    # Dokument-id bruges kun som filter, hvis id'et faktisk
    # kan findes i en eller flere af kandidaternes HTML.
    if normalized_document_id is not None:
        id_kandidater = [
            kandidat
            for kandidat in kandidater
            if _html_indeholder_dokument_id(
                html=kandidat[4],
                dokument_id=(
                    normalized_document_id
                ),
            )
        ]

        if id_kandidater:
            kandidater = id_kandidater

            logger.info(
                "Dokumentkandidater blev filtreret "
                "via dokument-id. "
                "Dokument-id: %s. "
                "Resterende kandidater: %s.",
                normalized_document_id,
                len(kandidater),
            )

    if (
        len(kandidater) > 1
        and normalized_oprettet_af is not None
    ):
        bruger_kandidater = [
            kandidat
            for kandidat in kandidater
            if _tekst_indeholder(
                tekst=kandidat[3],
                forventet=(
                    normalized_oprettet_af
                ),
            )
        ]

        if bruger_kandidater:
            kandidater = bruger_kandidater

            logger.info(
                "Dokumentkandidater blev filtreret "
                "via oprettende bruger. "
                "Oprettet af: %s. "
                "Resterende kandidater: %s.",
                normalized_oprettet_af,
                len(kandidater),
            )

    if (
        len(kandidater) > 1
        and normalized_oprettet is not None
    ):
        tidsvarianter = (
            _opret_dokumenttidspunkt_varianter(
                value=normalized_oprettet,
            )
        )

        tidspunkt_kandidater = [
            kandidat
            for kandidat in kandidater
            if any(
                _tekst_indeholder(
                    tekst=kandidat[3],
                    forventet=tidsvariant,
                )
                for tidsvariant in tidsvarianter
            )
        ]

        if tidspunkt_kandidater:
            kandidater = tidspunkt_kandidater

            logger.info(
                "Dokumentkandidater blev filtreret "
                "via oprettelsestidspunkt. "
                "API-tidspunkt: %s. "
                "Resterende kandidater: %s.",
                normalized_oprettet,
                len(kandidater),
            )

    if len(kandidater) != 1:
        raise RuntimeError(
            "Dokumentet kunne ikke vælges entydigt "
            "efter filtrering på titel og metadata. "
            f"Inputtitel: "
            f"{normalized_document_name!r}. "
            f"Dokument-id: "
            f"{normalized_document_id!r}. "
            f"Oprettet af: "
            f"{normalized_oprettet_af!r}. "
            f"Oprettet: "
            f"{normalized_oprettet!r}. "
            f"Antal titelmatches før filtrering: "
            f"{oprindeligt_antal}. "
            f"Antal kandidater efter filtrering: "
            f"{len(kandidater)}. "
            "Kandidatnavne: "
            f"{[
                kandidat[2]
                for kandidat in kandidater
            ]!r}."
        )

    (
        filename,
        row,
        actual_name,
        row_text,
        _,
    ) = kandidater[0]

    logger.info(
        "Dokumentrække blev valgt entydigt. "
        "Dokument: %s. "
        "Dokument-id: %r. "
        "Oprettet af: %r. "
        "Oprettet: %r.",
        actual_name,
        normalized_document_id,
        normalized_oprettet_af,
        normalized_oprettet,
    )

    control = row.locator(
        ".v-selection-control"
    ).first

    wrapper = row.locator(
        SkadeSelectors.CHECKBOX_WRAPPER
    ).first

    await control.wait_for(
        state="visible",
        timeout=TIMEOUT_MS,
    )

    await wrapper.wait_for(
        state="visible",
        timeout=TIMEOUT_MS,
    )

    marked_control = row.locator(
        ".v-selection-control"
        ".v-selection-control--dirty"
    )

    if await marked_control.count() == 0:
        await wrapper.click(
            timeout=TIMEOUT_MS,
        )

        try:
            await marked_control.wait_for(
                state="visible",
                timeout=TIMEOUT_MS,
            )

        except PlaywrightTimeoutError as error:
            raise RuntimeError(
                "Dokumentet blev fundet entydigt, "
                "men valgkontrollen viste ikke en "
                "bekræftet markering efter klik. "
                "Vedhæft er derfor ikke klikket. "
                f"Dokument: {actual_name!r}. "
                f"Dokument-id: "
                f"{normalized_document_id!r}."
            ) from error

    logger.info(
        "Synlig dokumentmarkering bekræftet. "
        "Dokument: %s. Dokument-id: %r.",
        actual_name,
        normalized_document_id,
    )

    return actual_name

def _dokumentnavn_matcher(
    *,
    faktisk_navn: str,
    forventet_navn: str,
) -> bool:
    """Kontrollerer dokumenttitel med og uden filendelse."""
    faktisk_fuldt_navn = (
        _normalize_document_name(
            faktisk_navn,
            remove_extension=False,
        )
    )

    forventet_fuldt_navn = (
        _normalize_document_name(
            forventet_navn,
            remove_extension=False,
        )
    )

    faktisk_titel = (
        _normalize_document_name(
            faktisk_navn,
            remove_extension=True,
        )
    )

    forventet_titel = (
        _normalize_document_name(
            forventet_navn,
            remove_extension=True,
        )
    )

    return (
        faktisk_fuldt_navn
        == forventet_fuldt_navn
        or faktisk_titel
        == forventet_titel
        or faktisk_titel.startswith(
            forventet_titel
        )
    )


def _html_indeholder_dokument_id(
    *,
    html: str,
    dokument_id: int,
) -> bool:
    """Finder dokument-id som en selvstændig værdi i HTML."""
    if not isinstance(html, str):
        return False

    pattern = re.compile(
        rf"(?<!\d)"
        rf"{re.escape(str(dokument_id))}"
        rf"(?!\d)"
    )

    return bool(
        pattern.search(html)
    )


def _tekst_indeholder(
    *,
    tekst: str,
    forventet: str,
) -> bool:
    """Sammenligner normaliseret rækketekst."""
    normaliseret_tekst = " ".join(
        str(tekst).strip().split()
    ).casefold()

    normaliseret_forventet = " ".join(
        str(forventet).strip().split()
    ).casefold()

    return (
        normaliseret_forventet
        in normaliseret_tekst
    )


def _opret_dokumenttidspunkt_varianter(
    *,
    value: str,
) -> tuple[str, ...]:
    """Konverterer API-tidspunktet til kendte UI-formater.

    Eksempel:

        2026-10-20T07:52:00

    bliver blandt andet til:

        20-10-2026 07:52
        20-10-2026 07:52:00
        20/10/2026 07:52
    """
    normalized_value = " ".join(
        value.strip().split()
    )

    iso_value = normalized_value

    if iso_value.endswith(
        ("Z", "z")
    ):
        iso_value = (
            iso_value[:-1]
            + "+00:00"
        )

    try:
        tidspunkt = datetime.fromisoformat(
            iso_value
        )

    except ValueError as error:
        raise ValueError(
            "Dokumentets oprettelsestidspunkt "
            "har et ugyldigt ISO-format. "
            f"Modtog: {value!r}."
        ) from error

    varianter = {
        normalized_value,
        tidspunkt.isoformat(),
        tidspunkt.strftime(
            "%d-%m-%Y %H:%M"
        ),
        tidspunkt.strftime(
            "%d-%m-%Y %H:%M:%S"
        ),
        tidspunkt.strftime(
            "%d/%m/%Y %H:%M"
        ),
        tidspunkt.strftime(
            "%d.%m.%Y %H:%M"
        ),
    }

    return tuple(
        sorted(
            varianter,
            key=len,
            reverse=True,
        )
    )

async def page_wait_for_checkbox(*, checkbox: Locator) -> None:
    """Venter på, at dokumentcheckboxen bliver markeret."""
    handle = await checkbox.element_handle()
    if handle is None:
        raise RuntimeError(
            "Checkbox-elementet kunne ikke aflæses."
        )
    await checkbox.page.wait_for_function(
        "element => element.checked === true",
        arg=handle,
        timeout=TIMEOUT_MS,
    )


async def _fill_and_verify(
    *,
    field: Locator,
    value: str,
    field_name: str,
) -> None:
    await field.wait_for(state="visible", timeout=TIMEOUT_MS)
    await field.fill(value)
    if (await field.input_value()).strip() != value:
        raise RuntimeError(
            f"{field_name} blev ikke indsat korrekt."
        )


def _find_document_match(
    *,
    documents: list[tuple[Locator, str]],
    requested_name: str,
) -> tuple[Locator, str] | None:
    requested_full = _normalize_document_name(
        requested_name,
        remove_extension=False,
    )
    requested_stem = _normalize_document_name(
        requested_name,
        remove_extension=True,
    )
    exact_full: list[tuple[Locator, str]] = []
    exact_stem: list[tuple[Locator, str]] = []
    prefixes: list[tuple[Locator, str]] = []
    for locator, actual_name in documents:
        actual_full = _normalize_document_name(
            actual_name,
            remove_extension=False,
        )
        actual_stem = _normalize_document_name(
            actual_name,
            remove_extension=True,
        )
        if actual_full == requested_full:
            exact_full.append((locator, actual_name))
        elif actual_stem == requested_stem:
            exact_stem.append((locator, actual_name))
        elif actual_stem.startswith(requested_stem):
            prefixes.append((locator, actual_name))
    for matches, match_type in (
        (exact_full, "fuldt filnavn"),
        (exact_stem, "titel uden filendelse"),
        (prefixes, "titelprefix"),
    ):
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise RuntimeError(
                "Dokumentnavnet gav flere matches via "
                f"{match_type}. Input: {requested_name!r}. "
                f"Matches: {[name for _, name in matches]!r}."
            )
    return None


def _normalize_document_name(
    value: str,
    *,
    remove_extension: bool,
) -> str:
    normalized = " ".join(value.strip().split()).casefold()
    if remove_extension:
        for extension in (
            ".pdf",
            ".docx",
            ".doc",
            ".xlsx",
            ".xls",
        ):
            if normalized.endswith(extension):
                normalized = normalized.removesuffix(
                    extension
                ).rstrip()
                break
    return normalized


def _extract_easy_object(
    *,
    incident: dict[str, Any],
) -> dict[str, Any]:
    """Returnerer det indlejrede EASY-objekt, hvis det findes."""
    if not isinstance(incident, dict):
        raise TypeError("incident skal være en dictionary.")
    easy = incident.get("easy")
    if easy is None:
        return {}
    if not isinstance(easy, dict):
        raise TypeError(
            "Feltet easy er ikke en dictionary. "
            f"Modtog: {type(easy).__name__}."
        )
    return easy


def _extract_easy_status_text(
    *,
    incident: dict[str, Any],
) -> str:
    """Henter EASY-status fra topniveau eller easy-objektet."""
    if not isinstance(incident, dict):
        raise TypeError("incident skal være en dictionary.")
    easy = _extract_easy_object(incident=incident)
    status = (
        incident.get("easyStatus")
        or incident.get("easy.status")
        or easy.get("easyStatus")
        or easy.get("status")
    )
    if status is None:
        return ""
    if isinstance(status, dict):
        return str(
            status.get("text")
            or status.get("name")
            or status.get("value")
            or ""
        ).strip()
    if isinstance(status, str):
        return status.strip()
    raise RuntimeError(
        "EASY-status havde et ugyldigt format. "
        f"Modtog: {type(status).__name__}. "
        f"Værdi: {status!r}."
    )


def _extract_easy_reference(
    *,
    incident: dict[str, Any],
) -> str:
    """Henter EASY-reference fra topniveau eller easy-objektet."""
    if not isinstance(incident, dict):
        raise TypeError("incident skal være en dictionary.")
    easy = _extract_easy_object(incident=incident)
    easy_reference = str(
        incident.get("easyRef")
        or incident.get("easy.ref")
        or easy.get("easyRef")
        or easy.get("ref")
        or ""
    ).strip()
    if easy_reference:
        return easy_reference
    claim_id = str(
        incident.get("easyClaimId")
        or incident.get("easy.claimId")
        or easy.get("easyClaimId")
        or easy.get("claimId")
        or ""
    ).strip()
    if claim_id in {"", "0", "None"}:
        return ""
    return claim_id


def _normalize_easy_status(value: str) -> str:
    """Normaliserer EASY-status til robust sammenligning."""
    return " ".join(str(value).strip().split()).casefold()


def _er_allerede_sendt_til_easy(
    *,
    easy_status: str,
) -> bool:
    """Kontrollerer om EASY-status forhindrer genafsendelse."""
    return (
        _normalize_easy_status(easy_status)
        in EASY_STATUS_ALLEREDE_SENDT
    )


def _normalize_easy_validation_response(
    *,
    response: Any,
) -> dict[str, Any]:
    """Normaliserer de kendte svarformer fra EASY-valideringen."""
    if isinstance(response, dict):
        return response
    if isinstance(response, bool):
        return {
            "isValid": response,
            "value": response,
            "text": "OK" if response else "False",
        }
    if isinstance(response, list):
        return {
            "isValid": len(response) == 0,
            "errors": response,
            "value": response,
            "text": "",
        }
    if isinstance(response, str):
        return {
            "isValid": None,
            "value": response,
            "text": response.strip(),
        }
    if response is None:
        return {
            "isValid": None,
            "value": None,
            "text": "",
        }
    return {
        "isValid": None,
        "value": response,
        "text": str(response),
    }


def _validate_easy_validation_response(
    *,
    response: dict[str, Any],
    skade_id: int,
) -> None:
    """Afviser kun valideringssvar, der eksplicit melder fejl."""
    explicit_validity = response.get("isValid")
    if explicit_validity is None:
        explicit_validity = response.get("valid")
    if explicit_validity is None:
        explicit_validity = response.get("success")
    value = response.get("value")
    errors = (
        response.get("errors")
        or response.get("validationErrors")
        or response.get("messages")
        or []
    )
    text = str(
        response.get("text")
        or response.get("message")
        or response.get("error")
        or ""
    ).strip()
    normalized_text = text.casefold()

    # Insubiz returnerer HTTP 200, selv når valideringen fejler.
    # 518 og 61 er observerede afvisninger og må ikke nå sendekaldet.
    # Kode 60 bevares som specialtilfælde, fordi eksisterende kode
    # forsøger at reparere anmelders CVR-nummer én gang.
    if (
        value in (518, 61, "518", "61")
        or normalized_text in {
            "missingeasyclaimpartjob",
            "mangler produktionsnummer (under arbejdsgiver)",
        }
    ):
        raise EasyValideringsFejl(
            skade_id=skade_id,
            value=value,
            text=text,
        )

    # Denne konkrete fejl håndteres én gang i send_skade_til_easy,
    # hvor CVR-feltet opdateres og valideringen gentages.
    if normalized_text == MISSING_NOTIFIER_CVR_NUMBER.casefold():
        return

    if explicit_validity is False or value is False:
        raise RuntimeError(
            "EASY-valideringen afviste skaden. "
            f"Skade-id: {skade_id}. Response: {response!r}."
        )
    if errors:
        raise RuntimeError(
            "EASY-valideringen returnerede valideringsfejl. "
            f"Skade-id: {skade_id}. Fejl: {errors!r}."
        )
    if any(
        word in normalized_text
        for word in (
            "error",
            "fejl",
            "failed",
            "mislykkedes",
            "invalid",
            "ugyldig",
        )
    ):
        raise RuntimeError(
            "EASY-valideringen returnerede en fejltekst. "
            f"Skade-id: {skade_id}. Response: {response!r}."
        )


def _normalize_send_response(*, response: Any) -> dict[str, Any]:
    if isinstance(response, dict):
        return response
    if isinstance(response, bool):
        return {
            "statusCode": 200,
            "value": response,
            "text": "OK" if response else "False",
        }
    if isinstance(response, str):
        return {
            "statusCode": 200,
            "value": None,
            "text": response.strip(),
        }
    if response is None:
        return {
            "statusCode": 200,
            "value": None,
            "text": "",
        }
    return {
        "statusCode": None,
        "value": response,
        "text": str(response),
    }


def _validate_send_response(
    *,
    response: dict[str, Any],
    skade_id: int,
) -> None:
    status_code = response.get("statusCode")
    value = response.get("value")
    text = str(response.get("text") or "").casefold()
    if status_code is not None and status_code != 200:
        raise RuntimeError(
            f"EASY-kald fejlede for skade {skade_id}: {response!r}."
        )
    if value is False:
        raise RuntimeError(
            f"EASY-kald returnerede False for skade {skade_id}."
        )
    if any(
        word in text
        for word in (
            "error",
            "fejl",
            "failed",
            "mislykkedes",
        )
    ):
        raise RuntimeError(
            f"EASY-kald returnerede fejl for skade "
            f"{skade_id}: {response!r}."
        )


def _normalize_skade_id(skade_id: int | str) -> int:
    if isinstance(skade_id, bool):
        raise TypeError("skade_id må ikke være boolsk.")
    value = str(skade_id).strip()
    if not value or not value.isdigit():
        raise ValueError("skade_id skal være numerisk.")
    result = int(value)
    if result <= 0:
        raise ValueError("skade_id skal være større end 0.")
    return result


def _normalize_skade_status(
    *,
    status: SkadeStatus | int,
) -> SkadeStatus:
    if isinstance(status, bool):
        raise TypeError("status må ikke være boolsk.")
    try:
        return SkadeStatus(status)
    except (TypeError, ValueError) as error:
        raise ValueError(
            "Status understøttes ikke. "
            f"Tilladte værdier: {[int(v) for v in SkadeStatus]}."
        ) from error


def _normalize_last_editing(
    *,
    last_editing: str,
) -> str:
    if not isinstance(last_editing, str):
        raise TypeError("last_editing skal være tekst.")
    value = last_editing.strip()
    if not value:
        raise ValueError("last_editing må ikke være tom.")
    try:
        datetime.fromisoformat(value)
    except ValueError as error:
        raise ValueError(
            "last_editing skal være et ISO-datoformat."
        ) from error
    return value


def _normalize_required_text(
    *,
    name: str,
    value: str,
) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} skal være tekst.")
    result = value.strip()
    if not result:
        raise ValueError(f"{name} må ikke være tom.")
    return result


def _validate_list_parameters(
    *,
    customer_id: int | None,
    customer_segmentation_1: int,
    customer_segmentation_2: int,
    claim_group_id: int,
    status_id: int,
    created_year_from: int,
    created_year_to: int,
    incident_year_from: int,
    incident_year_to: int,
    show_tree_data: bool,
) -> None:
    values = {
        "customer_segmentation_1": customer_segmentation_1,
        "customer_segmentation_2": customer_segmentation_2,
        "claim_group_id": claim_group_id,
        "status_id": status_id,
        "created_year_from": created_year_from,
        "created_year_to": created_year_to,
        "incident_year_from": incident_year_from,
        "incident_year_to": incident_year_to,
    }
    if customer_id is not None:
        values["customer_id"] = customer_id
    for name, value in values.items():
        if not isinstance(value, int) or isinstance(value, bool):
            raise TypeError(f"{name} skal være et heltal.")
    if not isinstance(show_tree_data, bool):
        raise TypeError("show_tree_data skal være boolsk.")
    if created_year_from > created_year_to:
        raise ValueError(
            "created_year_from må ikke være større "
            "end created_year_to."
        )
    if incident_year_from > incident_year_to:
        raise ValueError(
            "incident_year_from må ikke være større "
            "end incident_year_to."
        )


__all__ = [
    "CREATE_COMMENT_ENDPOINT",
    "EASY_NOTIFIER_CVR_FIELD",
    "HADERSLEV_KOMMUNE_CVR_NUMMER",
    "MISSING_NOTIFIER_CVR_NUMBER",
    "UPDATE_INCIDENT_FIELDS_ENDPOINT",
    "EASY_STATUS_AFSENDT_AFVENTER",
    "EASY_STATUS_GODKENDT",
    "SKADER_LISTE",
    "SendSkadeTilEasyResultat",
    "SkadeStatus",
    "download_easy_rapport_og_gem_i_mappe",
    "gem_dokument_fra_skabelon",
    "hent_dokumentnavne",
    "hent_skade_via_id",
    "hent_skadens_dokumenter",
    "klik_paa_skade",
    "marker_dokument",
    "opdater_easy_anmelder_cvr_nummer",
    "opdater_skade_status",
    "opdater_skade_status_fra_seneste_data",
    "opret_dokument_fra_skabelon",
    "opret_kommentar_paa_skade",
    "send_digital_post",
    "send_skade_til_easy",
    "vaelg_dokumentskabelon",
    "vaelg_docx_format",
    "valider_skade_foer_easy",
]
