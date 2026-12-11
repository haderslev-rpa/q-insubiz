"""API-funktioner til oprettelse af skadekladder i Insubiz.

Modulet bruger en allerede autentificeret InsubizApiClient.
Det opretter ikke selv browser/session og gemmer ingen lokale filer.
Hvert kald ændrer data i Insubiz: brug kun på tilsigtede sager.
"""

from __future__ import annotations

import base64
import logging
from datetime import datetime, timezone
from typing import Any, Mapping

from q_insubiz.api.client import InsubizApiClient

logger = logging.getLogger(__name__)

CREATE_ENDPOINT = "/incidentCreate/createIncidentDraft"
UPDATE_ENDPOINT = "/incidentCreate/UpdateIncidentDraftFields"
CLAIM_PART_ENDPOINT = "/incidentCreate/UpdateClaimPartDraftFields"
UPLOAD_ENDPOINT = "/incidentCreate/uploadDocument"
FINALIZE_ENDPOINT = "/incidentCreate/finalizeIncidentDraft"


def _positivt_id(value: int, navn: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{navn} skal være et positivt heltal.")
    return value


def _objekt(response: Any, operation: str) -> dict[str, Any]:
    if not isinstance(response, dict):
        raise RuntimeError(f"{operation}: forventede JSON-objekt, fik {type(response).__name__}.")
    return response


def _felter(values: Mapping[str, Any]) -> list[dict[str, Any]]:
    if not values:
        raise ValueError("Mindst ét felt skal angives.")
    return [
        {"name": name, "value": value, "IsDynamic": False}
        for name, value in values.items()
    ]


def find_skadeparter(kladde: Mapping[str, Any]) -> dict[int, dict[str, Any]]:
    """Returnér personposter indekseret efter claimPartType.id (5, 6, 7)."""
    resultat: dict[int, dict[str, Any]] = {}
    for part in kladde.get("claimParties", []):
        part_type = part.get("claimPartType", {}).get("id")
        if part_type in (5, 6, 7):
            resultat[part_type] = part
    return resultat


async def opret_skadekladde(
    api_client: InsubizApiClient,
    *,
    objekt: dict[str, Any],
    type_data: dict[str, Any],
    undertype: dict[str, Any],
    skadedato: str,
    skadestidspunkt: str,
    skadested: str,
    skadegruppe_id: int = 2,
) -> dict[str, Any]:
    """Opret en NY kladde og returnér hele responsen med id og claimParties.

    objekt, type_data og undertype skal komme fra Insubiz' aktuelle
    opslag, ikke fra hardkodede eksempel-ID'er.
    """
    _positivt_id(skadegruppe_id, "skadegruppe_id")
    payload = {
        "object": objekt,
        "claimGroup": {"id": skadegruppe_id},
        "type": type_data,
        "subType": undertype,
        "incidentLocation": skadested,
        "incidentTime": skadestidspunkt,
        "incidentDate": skadedato,
        "draftFormClaimGroup": {"id": skadegruppe_id},
    }
    result = _objekt(
        await api_client.post(CREATE_ENDPOINT, json_body=payload),
        "Opret kladde",
    )
    _positivt_id(result.get("id"), "returneret kladde-id")
    if result.get("status", {}).get("text") != "Kladde":
        raise RuntimeError("Oprettelse returnerede ikke status 'Kladde'. Kontrollér sagen i Insubiz.")
    logger.info("Insubiz-kladde oprettet: %s", result["id"])
    return result


async def opdater_skadekladde(
    api_client: InsubizApiClient,
    *,
    kladde_id: int,
    last_editing: str,
    felter: Mapping[str, Any],
) -> dict[str, Any]:
    """Opdatér kladdens felter; returnér opdateret kladde inkl. lastEditing."""
    _positivt_id(kladde_id, "kladde_id")
    result = _objekt(
        await api_client.post(UPDATE_ENDPOINT, json_body={
            "recordId": kladde_id,
            "lastEditing": last_editing,
            "Fields": _felter(felter),
        }),
        "Opdatér kladde",
    )
    if result.get("id") != kladde_id or not result.get("lastEditing"):
        raise RuntimeError("Uventet opdateringsrespons. Kontrollér kladden i Insubiz.")
    return result


async def opdater_skadepart(
    api_client: InsubizApiClient,
    *,
    kladde_id: int,
    personpost_id: int,
    last_editing: str,
    felter: Mapping[str, Any],
) -> dict[str, Any]:
    """Opdatér fører/modpart/vidne og returnér ny lastEditing."""
    _positivt_id(kladde_id, "kladde_id")
    _positivt_id(personpost_id, "personpost_id")
    result = _objekt(
        await api_client.post(
            CLAIM_PART_ENDPOINT,
            params={"incidentId": kladde_id},
            json_body={
                "recordId": personpost_id,
                "lastEditing": last_editing,
                "Fields": _felter(felter),
            },
        ),
        "Opdatér skadepart",
    )
    if result.get("id") != personpost_id or not result.get("lastEditing"):
        raise RuntimeError("Uventet personrespons. Kontrollér posten i Insubiz.")
    return result


async def upload_skadebillede(
    api_client: InsubizApiClient,
    *,
    kladde_id: int,
    filnavn: str,
    filindhold: bytes,
    directory_id: int = 0,
) -> None:
    """Upload billedbytes fra hukommelsen; ingen lokal fil oprettes.

    API'et returnerede tom body i den observerede browser-request.
    Kontrollér bilaget i Insubiz før færdiggørelse.
    """
    _positivt_id(kladde_id, "kladde_id")
    if not filnavn.strip() or not filindhold:
        raise ValueError("filnavn og filindhold skal være udfyldt.")
    if isinstance(directory_id, bool) or not isinstance(directory_id, int) or directory_id < 0:
        raise ValueError("directory_id skal være 0 eller et positivt heltal.")
    nu = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    payload = {
        "Data": base64.b64encode(filindhold).decode("ascii"),
        "DirectoryId": directory_id,
        "Filename": filnavn,
        "IbFileInfo": {
            "fileCreated": nu,
            "FileChangedOn": nu,
            "FileLastWrittenOn": nu,
        },
        "ObjectId": kladde_id,
        "Title": filnavn,
    }
    response = await api_client.post(UPLOAD_ENDPOINT, json_body=payload)
    if response is not None:
        logger.info("Upload returnerede svar for kladde %s: %s", kladde_id, type(response).__name__)
    logger.info("Upload-request gennemført for kladde %s, fil %s", kladde_id, filnavn)


async def faerdiggoer_skade(
    api_client: InsubizApiClient,
    *,
    kladde_id: int,
) -> dict[str, Any]:
    """Færdiggør en rigtig skade. Returnér ID og skadenummer.

    Kald kun efter kontrol af alle felter og bilag. Kaldet er ikke
    idempotent; genkør ikke blindt efter netværksfejl.
    """
    _positivt_id(kladde_id, "kladde_id")
    result = _objekt(
        await api_client.post(
            FINALIZE_ENDPOINT,
            params={"incidentDraftId": kladde_id},
        ),
        "Færdiggør skade",
    )
    if result.get("id") != kladde_id or not result.get("incidentNumberInternal"):
        raise RuntimeError("Færdiggørelse er ikke bekræftet. Kontrollér sagen før genforsøg.")
    logger.info("Skade færdiggjort: %s", result["incidentNumberInternal"])
    return result


__all__ = [
    "find_skadeparter",
    "opret_skadekladde",
    "opdater_skadekladde",
    "opdater_skadepart",
    "upload_skadebillede",
    "faerdiggoer_skade",
]
