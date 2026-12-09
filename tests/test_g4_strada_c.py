# tests/test_g4_strada_c.py — strada C: una versione che rompe, servita accanto alla vecchia
"""Ogni test nomina la mutazione di scripts/rompi_versioni.py che lo fa cadere.

La versione 2 di get_account_balance rompe negli ARGOMENTI (`iban` al posto di `account_id`, e
deve essere un IBAN), non nella forma della risposta: un client fastmcp che chiede la 1 valida il
risultato con lo schema d'uscita della versione più alta, quindi le due forme devono restare uguali.
"""

import json
from datetime import date

import pytest

from evals import superficie
from liparibank_mcp import pubblico
from src.agents.mcp_http import collegati
from tests.conftest import CONTO_ALTRUI, CONTO_DI_MARCO
from tests.test_g1_langchain import banca
from tests.test_g4_pubblicare import RADICE, contenuto, server_mcp, token_mcp

__all__ = ["banca"]

NON_DISPONIBILE = "Non risulta nel portafoglio di questo operatore."


async def test_il_client_nuovo_chiede_il_saldo_con_l_iban() -> None:
    """Senza versione si chiama la 2: con l'IBAN, e con lo stesso muro della 1."""
    async with server_mcp() as (_, trasporto):
        async with collegati(trasporto(token_mcp())) as c:
            proprio = await c.call_tool("get_account_balance", {"iban": CONTO_DI_MARCO})
            altrui = await c.call_tool("get_account_balance", {"iban": CONTO_ALTRUI})
    assert contenuto(proprio) == [f"Saldo di {CONTO_DI_MARCO}: 48200.00 EUR"]
    assert contenuto(altrui) == [NON_DISPONIBILE]


async def test_un_codice_cliente_non_e_un_iban_nella_2_e_un_conto_altrui_nella_1() -> None:
    """V2 — il motivo del cambio. La 1 risponde «non risulta nel portafoglio», che fa pensare al
    conto di un altro operatore; la 2 dice che l'argomento non è un IBAN."""
    async with server_mcp() as (_, trasporto):
        async with collegati(trasporto(token_mcp())) as c:
            nuova = await c.call_tool(
                "get_account_balance", {"iban": "C-10234"}, raise_on_error=False
            )
            vecchia = await c.call_tool(
                "get_account_balance", {"account_id": "C-10234"}, version="1"
            )
    assert nuova.is_error and "iban" in contenuto(nuova)[0]
    assert contenuto(vecchia) == [NON_DISPONIBILE]  # l'ambiguità che la 2 toglie


async def test_il_client_vecchio_che_chiede_la_1_ottiene_la_1() -> None:
    """V4 — dopo aver letto l'elenco, come fa ogni client, chiede la 1 e la ottiene: stessi
    argomenti, stessa risposta. Funziona perché la forma della risposta non è cambiata."""
    async with server_mcp() as (_, trasporto):
        async with collegati(trasporto(token_mcp())) as c:
            [saldo] = [t for t in await c.list_tools() if t.name == "get_account_balance"]
            vecchia = await c.call_tool(
                "get_account_balance", {"account_id": CONTO_DI_MARCO}, version="1"
            )
    assert (saldo.meta or {})["fastmcp"]["versions"] == ["2", "1"]  # l'elenco dice che c'è
    assert set(saldo.input_schema["properties"]) == {"iban"}  # e mostra la più alta
    assert contenuto(vecchia) == [f"Saldo di {CONTO_DI_MARCO}: 48200.00 EUR"]


async def test_il_client_vecchio_che_non_dice_la_versione_si_rompe() -> None:
    """Il prezzo del cambio: chi chiamava senza versione ora riceve la 2, e i suoi argomenti non
    valgono più. È per questo che il server passa a 3.0.0 e la voce lo dichiara."""
    async with server_mcp() as (_, trasporto):
        async with collegati(trasporto(token_mcp())) as c:
            esito = await c.call_tool(
                "get_account_balance", {"account_id": CONTO_DI_MARCO}, raise_on_error=False
            )
    assert esito.is_error
    assert "48200" not in " ".join(contenuto(esito))  # nessun saldo per sbaglio


async def test_le_due_versioni_rispondono_nella_stessa_forma() -> None:
    """V1 — il presidio contro la trappola: argomenti diversi, schema d'uscita identico. Se la 2
    cambiasse forma, un client fastmcp che chiede la 1 la validerebbe con lo schema della 2."""
    mcp = pubblico.crea_server()
    saldi = {
        str(t.version): t
        for t in await mcp.local_provider.list_tools()
        if t.name == "get_account_balance"
    }
    assert set(saldi) == {"1", "2"}
    assert saldi["1"].output_schema == saldi["2"].output_schema
    assert set(saldi["1"].parameters["properties"]) == {"account_id"}
    assert set(saldi["2"].parameters["properties"]) == {"iban"}


async def test_la_convivenza_ha_una_data_e_la_voce_la_ripete() -> None:
    """V3 — la data sta sul tool, la voce la dichiara, e il test le lega: cambiarne una sola lo
    fa cadere. La data è futura, e la versione più alta non ne ha una."""
    voce = json.loads((RADICE / "registry" / "server.json").read_text(encoding="utf-8"))
    governo = voce["_meta"]["io.modelcontextprotocol.registry/publisher-provided"][
        "it.liparibank/governo"
    ]
    fatto = await pubblico.come_e_fatto(pubblico.crea_server())
    assert governo["dismissioni"] == fatto["dismissioni"]
    assert fatto["dismissioni"] == {"get_account_balance": {"1": pubblico.DISMISSIONE_SALDO_V1}}
    assert date.fromisoformat(pubblico.DISMISSIONE_SALDO_V1) > date.today()
    for nome, versioni in fatto["dismissioni"].items():
        assert fatto["versioni_servite"][nome][0] not in versioni  # la più alta non scade
    assert voce["version"] == fatto["version"] == "3.0.0"


def test_un_doppione_senza_versione_di_un_tool_versionato_ferma_l_avvio() -> None:
    """Una versione «senza numero» accanto alla 1 e alla 2 sarebbe una terza versione che nessun
    client sa chiedere: fastmcp non la registra, e l'avvio si ferma."""
    mcp = pubblico.crea_server()
    with pytest.raises(ValueError, match="Either version all components or none"):

        @mcp.tool(name="get_account_balance")
        def doppione(account_id: str) -> str:
            return account_id


async def test_la_superficie_mostra_le_due_versioni_del_saldo() -> None:
    righe = {(r.client_id, r.ruolo): r for r in await superficie.misura()}
    assert "get_account_balance v2/1" in righe["assistente-filiale", "operator"].tool
    # nessun altro vede il saldo: il cambio di versione non allarga la superficie
    altri = [r for k, r in righe.items() if k != ("assistente-filiale", "operator")]
    assert not any(t.startswith("get_account_balance") for r in altri for t in r.tool)
