"""Integrationstest af hele skadeoprettelsen i Insubiz.

Kør fra q-insubiz-roden:
    uv run python -m tests.test_opret_skade_hele_forloebet

Opretter en RIGTIG kladde, opdaterer felter/personer og uploader et lokalt
billede. Færdiggørelse kræver særskilt bekræftelse i terminalen.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path

from dotenv import load_dotenv
from q_insubiz.api_client import create_api_client
from q_insubiz.functionality.opret_skade import (
    faerdiggoer_skade,
    find_skadeparter,
    opdater_skadepart,
    opdater_skadekladde,
    opret_skadekladde,
    upload_skadebillede,
)

logger = logging.getLogger(__name__)
ROD = Path(__file__).resolve().parents[1]
load_dotenv(ROD / ".env")
BILLEDE = ROD / "Skærmbillede 2026-12-11 091505.png"


def json_indstilling(navn: str) -> dict:
    tekst = os.getenv(navn, "").strip()
    if not tekst:
        raise RuntimeError(f"Manglende {navn} i .env")
    data = json.loads(tekst)
    if not isinstance(data, dict):
        raise TypeError(f"{navn} skal være et JSON-objekt")
    return data


def paakraevet(navn: str) -> str:
    value = os.getenv(navn, "").strip()
    if not value:
        raise RuntimeError(f"Manglende {navn} i .env")
    return value


async def main() -> None:
    if not BILLEDE.is_file():
        raise FileNotFoundError(f"Testbilledet findes ikke: {BILLEDE}")

    # JSON-værdier skal komme fra Insubiz-opslag for det valgte testkøretøj.
    objekt = json_indstilling("INSUBIZ_TEST_OBJECT_JSON")
    type_data = json_indstilling("INSUBIZ_TEST_TYPE_JSON")
    undertype = json_indstilling("INSUBIZ_TEST_SUBTYPE_JSON")
    dato = paakraevet("INSUBIZ_TEST_SKADEDATO")
    tidspunkt = paakraevet("INSUBIZ_TEST_SKADESTIDSPUNKT")
    sted = paakraevet("INSUBIZ_TEST_SKADESTED")
    beskrivelse = paakraevet("INSUBIZ_TEST_BESKRIVELSE")
    omfang = paakraevet("INSUBIZ_TEST_OMFANG")
    parter = {
        "foerer": {"name": "test fører"},
        "modpart": {"name": "test modpart"},
    }

    if os.getenv("INSUBIZ_TEST_OPRET_KLADDE") != "JA":
        raise RuntimeError("Sæt INSUBIZ_TEST_OPRET_KLADDE=JA i .env for at oprette en rigtig kladde")

    print("ADVARSEL: Testen opretter og ændrer en rigtig Insubiz-kladde.")
    if input("Skriv OPRET for at fortsætte: ").strip() != "OPRET":
        print("Afbrudt uden API-ændringer.")
        return

    api_client = create_api_client(
        headless=os.getenv("HEADLESS", "true").lower() == "true",
        debug=True,
    )
    kladde_id = None
    try:
        kladde = await opret_skadekladde(
            api_client,
            objekt=objekt,
            type_data=type_data,
            undertype=undertype,
            skadedato=dato,
            skadestidspunkt=tidspunkt,
            skadested=sted,
        )
        kladde_id = kladde["id"]
        print(f"Kladde oprettet: {kladde_id}")

        kladde = await opdater_skadekladde(
            api_client,
            kladde_id=kladde_id,
            last_editing=kladde["lastEditing"],
            felter={
                "incidentDescription": beskrivelse,
                "incidentExtent": omfang,
            },
        )
        print("Skadefelter opdateret")

        skadeparter = find_skadeparter(kladde)
        for type_id, env_key in ((5, "foerer"), (6, "modpart"), (7, "vidne")):
            felter = parter.get(env_key)
            if not felter:
                continue
            part = skadeparter.get(type_id)
            if part is None:
                raise RuntimeError(f"Personpost med type {type_id} mangler")
            svar = await opdater_skadepart(
                api_client,
                kladde_id=kladde_id,
                personpost_id=part["id"],
                last_editing=part["lastEditing"],
                felter=felter,
            )
            print(f"Opdateret {env_key}: recordId={svar['id']}")

        await upload_skadebillede(
            api_client,
            kladde_id=kladde_id,
            filnavn=BILLEDE.name,
            filindhold=BILLEDE.read_bytes(),
        )
        print(f"Billedupload sendt: {BILLEDE.name}")
        print(f"Kontrollér nu kladde {kladde_id} og bilaget manuelt i Insubiz.")
        if input("Skriv FAERDIGGOER for at færdiggøre skaden: ").strip() != "FAERDIGGOER":
            print(f"Test stoppet. Kladden {kladde_id} er bevaret.")
            return

        resultat = await faerdiggoer_skade(api_client, kladde_id=kladde_id)
        print(f"Skade færdiggjort: {resultat['incidentNumberInternal']}")
    except Exception:
        logger.exception("Testen fejlede. Kontrollér Insubiz før et nyt forsøg. Kladde-ID: %s", kladde_id)
        raise
    finally:
        await api_client.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    asyncio.run(main())
