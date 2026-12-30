"""The real gspread client against a fake Google transport: checks requests, not Google itself."""

import json

import gspread
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from app import sheets
from app.config import get_settings


class Reply:
    ok, status_code = True, 200

    def __init__(self, body):
        self.body = body

    def json(self):
        return self.body


@pytest.fixture
def google(monkeypatch):
    pem = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    info = {
        "type": "service_account",
        "client_email": "bot@example.iam.gserviceaccount.com",
        "token_uri": "https://oauth2.googleapis.com/token",
        "private_key": pem.decode(),
    }
    monkeypatch.setattr(get_settings(), "google_service_account_json", json.dumps(info))
    monkeypatch.setattr(get_settings(), "google_sheet_id", "sheet-id")
    writes = []
    values = [["Company", "Website", *sheets.OUTPUTS], ["Acme", "acme.com"]]
    grid = {"rowCount": 100, "columnCount": 26}

    def request(self, method, url, params=None, data=None, json=None, **_):
        if url.endswith("values:batchUpdate"):
            writes.append(json)
            return Reply({})
        if "/values/" in url:
            return Reply({"values": values})
        tab = {"sheetId": 0, "title": "Sheet1", "index": 0, "gridProperties": grid}
        return Reply({"properties": {"title": "Test"}, "sheets": [{"properties": tab}]})

    monkeypatch.setattr(gspread.HTTPClient, "request", request)
    return writes


def test_verdict_is_written_as_plain_text_to_the_right_cells(google):
    sheet = sheets.GoogleSheet()
    assert [r.key for r in sheet.read()] == ["acme.com"]
    assert sheet.reconcile({"acme.com": {"Status": "Done", "Reasoning": "=IMPORTXML(1)"}}) == 2
    assert google[0]["valueInputOption"] == "RAW"
    cells = {d["range"].split("!")[-1]: d["values"] for d in google[0]["data"]}
    assert cells == {"C2": [["Done"]], "F2": [["=IMPORTXML(1)"]]}


def test_new_company_goes_on_the_next_row(google):
    assert sheets.GoogleSheet().add("Beta", "beta.com")
    cells = {d["range"].split("!")[-1]: d["values"] for d in google[0]["data"]}
    assert cells == {"A3": [["Beta"]], "B3": [["beta.com"]]}
