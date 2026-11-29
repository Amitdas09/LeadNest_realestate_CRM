"""Lead and chat search: name words, phone in any format, lead ID, property."""

import itertools

from app.services import importer, whatsapp, workers
from tests.helpers import HEADER, row, setup_mapped_form


def names(client, h, q, path="/api/v1/leads"):
    r = client.get(path, params={"q": q}, headers=h)
    assert r.status_code == 200, r.text
    return sorted(i["full_name"] for i in r.json()["items"])


def test_search_by_name_phone_lead_id_and_property(db, client, make_user, login, monkeypatch):
    monkeypatch.setattr(whatsapp, "send", lambda p, n=itertools.count(): f"wamid.{next(n)}")
    setup_mapped_form(db)
    importer.import_rows(db, [HEADER,
                              row("SH1001", phone="p:+918373040021", name="Amit Das"),
                              row("SH1002", phone="p:+919322042359", name="Sidharth Prabhugaonkar", email="sid@x.com")],
                         source_ref="t", triggered_by="t", force_batch=True)
    while workers.dispatch_one():
        pass
    h = login(make_user("admin"))
    both = ["Amit Das", "Sidharth Prabhugaonkar"]
    assert names(client, h, "amit") == ["Amit Das"]
    assert names(client, h, "das amit") == ["Amit Das"]                 # word order doesn't matter
    assert names(client, h, "  Amit   Das ") == ["Amit Das"]            # extra spaces
    for phone in ("8373040021", "+91 83730 40021", "08373040021", "918373040021", "83730-40021", "4002"):
        assert names(client, h, phone) == ["Amit Das"], phone
    assert names(client, h, "SH1002") == ["Sidharth Prabhugaonkar"]
    assert names(client, h, "sid@x") == ["Sidharth Prabhugaonkar"]
    assert names(client, h, "green meadows") == both                   # property name
    assert names(client, h, "amit 8373") == ["Amit Das"]               # name + phone together
    assert names(client, h, "zzz") == []
    assert names(client, h, "") == both
    assert names(client, h, "a%z") == [] and names(client, h, "%") == both   # % is not a wildcard
    # The chat list uses the same search.
    assert names(client, h, "9322 042359", "/api/v1/conversations") == ["Sidharth Prabhugaonkar"]
    assert names(client, h, "das", "/api/v1/conversations") == ["Amit Das"]
